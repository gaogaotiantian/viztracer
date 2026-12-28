# Licensed under the Apache License: http://www.apache.org/licenses/LICENSE-2.0
# For details: https://github.com/gaogaotiantian/viztracer/blob/master/NOTICE.txt

import base64
import contextlib
import gzip
import hashlib
import http.server
import io
import json
import os
import re
import shutil
import stat
import sys
import tempfile
import threading
import unittest
from unittest import mock

import viztracer
from viztracer import cloud, cloud_cli
from viztracer.cloud import (
    APIError,
    AuthenticationError,
    DownloadError,
    LimitError,
    TransportError,
    UnsupportedTraceError,
    VizCloud,
    scrub_trace,
)

from .cmdline_tmpl import CmdlineTmpl

RW_TOKEN = "vt_pat_" + "w" * 43
RO_TOKEN = "vt_pat_" + "r" * 43
LIMITS = {
    "maxRawBytes": 200 * 1024 * 1024,
    "maxCompressedBytes": 25 * 1024 * 1024,
    "maxUploadsPerDay": 15,
    "maxStoredTraces": 25,
    "maxTotalBytes": 500 * 1024 * 1024,
    "retentionDays": 30,
}
SHARE_TOKEN = "s" * 22


def make_report(version="2.0.0", home="/home/alice/proj/", **extra):
    app = f"{home}app.py"
    name = f"main ({app}:4)"
    return {
        "traceEvents": [
            {
                "ph": "M",
                "pid": 1,
                "tid": 1,
                "name": "process_name",
                "args": {"name": app},
            },
            {"ph": "X", "pid": 1, "tid": 1, "ts": 1000, "dur": 3000, "name": name},
            {"ph": "X", "pid": 1, "tid": 2, "ts": 2000, "dur": 500, "name": "len"},
        ],
        "metadata": {
            "viztracer_version": version,
            "viztracer_overflow": False,
            "viztracer_file_info": {
                "files": {app: ["def main():\n    pass\n", 2]},
                "functions": {name: [app, 4]},
            },
        },
        **extra,
    }


class FakeService:
    """A local stand-in for viztracer.dev that records what it receives."""

    def __init__(self):
        self.tokens = {
            RW_TOKEN: ["traces:read", "traces:write"],
            RO_TOKEN: ["traces:read"],
        }
        self.limits = dict(LIMITS)
        self.usage = {"usedBytes": 0, "traceCount": 0, "dailyUploadsUsed": 0}
        self.traces = {}
        self.files = {}
        self.requests = []
        self.fail = {}  # "METHOD /path" -> (status, body, headers)
        self.download_failures = 0
        self.lose_patch_reply = False
        self.page_size = None
        handler = self._handler()
        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join()

    def add_trace(self, n=1, **fields):
        trace_id = f"tr_{n:016d}"
        self.traces[trace_id] = {
            "id": trace_id,
            "title": f"trace {n}",
            "description": "",
            "tags": [],
            "visibility": "private",
            "shareUrl": None,
            "compressedBytes": 2048,
            "hasSourceCode": False,
            "isScrubbed": False,
            "summary": {},
            "expiresAt": 1800000000000 + n,
            "createdAt": 1700000000000 + n,
            "updatedAt": 1700000000000 + n,
            **fields,
        }
        self.files[trace_id] = gzip.compress(json.dumps(make_report()).encode())
        return trace_id

    def _handler(service):
        class Handler(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *args):
                pass

            def reply(self, status, body=None, headers=None, raw=None):
                data = raw if raw is not None else b""
                if body is not None:
                    data = json.dumps(body).encode()
                self.send_response(status)
                for key, value in (headers or {}).items():
                    self.send_header(key, value)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def error(self, status, code, details=None, headers=None):
                error = {
                    "code": code,
                    "message": f"{code} happened",
                    "requestId": "req_1",
                }
                if details is not None:
                    error["details"] = details
                self.reply(status, {"error": error}, headers)

            def handle_one(self):
                length = int(self.headers.get("Content-Length") or 0)
                body = self.rfile.read(length)
                path, _, query = self.path.partition("?")
                params = dict(p.split("=", 1) for p in query.split("&") if "=" in p)
                service.requests.append(
                    {
                        "method": self.command,
                        "path": path,
                        "params": params,
                        "headers": {k.lower(): v for k, v in self.headers.items()},
                        "body": body,
                    }
                )
                planned = service.fail.get(f"{self.command} {path}")
                if planned is not None:
                    status, payload, headers = planned
                    if isinstance(payload, bytes):
                        return self.reply(status, raw=payload, headers=headers)
                    return self.reply(status, payload, headers)
                if path.startswith("/dl/"):
                    return self.download(path[4:])
                if not path.startswith("/api/v1/"):
                    return self.reply(404, raw=b"not found")
                route = path[len("/api/v1") :]
                auth = self.headers.get("Authorization")
                scopes = None
                if auth is not None:
                    scopes = service.tokens.get(auth.removeprefix("Bearer "))
                    if scopes is None:
                        return self.error(401, "UNAUTHORIZED")
                if route == "/me":
                    return self.me(scopes)
                m = re.fullmatch(r"/share/([^/]+)", route)
                if m and self.command == "GET":
                    return self.share(m.group(1))
                if scopes is None:
                    return self.error(401, "UNAUTHORIZED")
                write = self.command not in ("GET",) and not route.endswith("/ticket")
                if write and "traces:write" not in scopes:
                    return self.error(
                        403, "FORBIDDEN", {"requiredScope": "traces:write"}
                    )
                if route == "/uploads" and self.command == "PUT":
                    return self.upload(body)
                if route == "/traces" and self.command == "GET":
                    return self.list(params)
                m = re.fullmatch(r"/traces/([^/]+)(/ticket|/share/rotate)?", route)
                if m is None or m.group(1) not in service.traces:
                    return self.error(404, "NOT_FOUND")
                trace = service.traces[m.group(1)]
                if m.group(2) and (self.command != "POST" or body):
                    return self.error(400, "VALIDATION_ERROR")
                if m.group(2) == "/ticket":
                    url = f"{service.url}/dl/{trace['id']}"
                    return self.reply(
                        200, {"viewUrl": "x", "downloadUrl": url, "expiresAt": 1}
                    )
                if m.group(2) == "/share/rotate":
                    if trace["visibility"] != "unlisted_link":
                        return self.error(400, "VALIDATION_ERROR")
                    trace["shareUrl"] = f"{service.url}/s/{'n' * 22}"
                    return self.reply(200, {"shareUrl": trace["shareUrl"]})
                if self.command == "GET":
                    return self.reply(200, {"trace": trace, "viewCount": None})
                if self.command == "DELETE":
                    del service.traces[trace["id"]]
                    return self.reply(204)
                if self.command == "PATCH":
                    change = json.loads(body)
                    visibility = change.pop("visibility", trace["visibility"])
                    if change.pop("extendExpiry", False):
                        trace["expiresAt"] += 1000
                    trace.update(change, visibility=visibility)
                    trace["shareUrl"] = (
                        f"{service.url}/s/{SHARE_TOKEN}"
                        if visibility == "unlisted_link"
                        else None
                    )
                    if service.lose_patch_reply:
                        return self.reply(200, raw=b"lost on the way")
                    return self.reply(200, {"trace": trace})
                return self.error(404, "NOT_FOUND")

            do_GET = do_PUT = do_POST = do_PATCH = do_DELETE = handle_one

            def me(self, scopes):
                token = None
                user = None
                if scopes is not None:
                    user = {
                        "id": "u1",
                        "name": "Alice",
                        "email": "alice@example.com",
                        "status": "active",
                        "tier": "free",
                    }
                    token = {
                        "id": "tok_1",
                        "name": "My laptop",
                        "scopes": scopes,
                        "expiresAt": 1800000000000,
                    }
                self.reply(
                    200,
                    {
                        "user": user,
                        "limits": service.limits,
                        "usage": service.usage,
                        "token": token,
                    },
                )

            def upload(self, body):
                meta = self.headers["X-Trace-Meta"]
                meta = json.loads(
                    base64.urlsafe_b64decode(meta + "=" * (-len(meta) % 4))
                )
                n = len(service.traces) + 1
                trace_id = service.add_trace(
                    n,
                    title=meta["title"],
                    description=meta["description"],
                    tags=meta["tags"],
                    hasSourceCode=meta["hasSourceCode"],
                    isScrubbed=meta["isScrubbed"],
                    summary=meta["summary"],
                    compressedBytes=len(body),
                )
                service.files[trace_id] = body
                self.reply(
                    201,
                    {
                        "trace": service.traces[trace_id],
                        "viewUrl": f"{service.url}/t/{trace_id}",
                        "shareUrl": None,
                        "anonDeleteToken": None,
                    },
                )

            def list(self, params):
                items = sorted(service.traces.values(), key=lambda t: -t["createdAt"])
                if "tag" in params:
                    items = [t for t in items if params["tag"] in t["tags"]]
                start = int(params.get("cursor", 0))
                size = min(int(params["limit"]), service.page_size or 50)
                end = start + size
                self.reply(
                    200,
                    {
                        "items": items[start:end],
                        "nextCursor": str(end) if end < len(items) else None,
                    },
                )

            def share(self, token):
                for trace in service.traces.values():
                    if trace["shareUrl"] and trace["shareUrl"].endswith("/" + token):
                        url = f"{service.url}/dl/{trace['id']}"
                        public = {"id": trace["id"], "title": "../../evil"}
                        return self.reply(
                            200,
                            {
                                "trace": public,
                                "viewUrl": "x",
                                "downloadUrl": url,
                                "expiresAt": 1,
                            },
                        )
                self.error(404, "NOT_FOUND")

            def download(self, trace_id):
                if service.download_failures > 0:
                    service.download_failures -= 1
                    return self.reply(403, raw=b"ticket expired")
                if trace_id not in service.files:
                    return self.reply(404, raw=b"gone")
                self.reply(200, raw=service.files[trace_id])

        return Handler


class CloudTestCase(CmdlineTmpl):
    """Every test gets its own service, config folder and clean environment."""

    def setUp(self):
        super().setUp()
        self.service = FakeService()
        self.addCleanup(self.service.close)
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        env = {
            "XDG_CONFIG_HOME": os.path.join(self.tmp, "config"),
            "APPDATA": os.path.join(self.tmp, "config"),
            "VIZTRACER_URL": self.service.url,
        }
        patcher = mock.patch.dict(os.environ, env)
        patcher.start()
        self.addCleanup(patcher.stop)
        os.environ.pop("VIZTRACER_TOKEN", None)
        self.cloud = VizCloud(token=RW_TOKEN, url=self.service.url)

    def write_report(self, name="result.json", report=None, **kwargs):
        path = os.path.join(self.tmp, name)
        data = json.dumps(report or make_report(**kwargs)).encode()
        with open(path, "wb") as f:
            f.write(gzip.compress(data) if name.endswith(".gz") else data)
        return path

    def uploaded(self, index=-1):
        request = [r for r in self.service.requests if r["path"] == "/api/v1/uploads"][
            index
        ]
        meta = request["headers"]["x-trace-meta"]
        meta = json.loads(base64.urlsafe_b64decode(meta + "=" * (-len(meta) % 4)))
        return request, meta, json.loads(gzip.decompress(request["body"]))

    def cli(self, *argv, stdin="", tty=False):
        """Run the command in this process with controlled streams."""
        out, err = io.StringIO(), io.StringIO()
        out.buffer = io.BytesIO()
        out.isatty = err.isatty = lambda: tty
        fake_in = io.StringIO(stdin)
        fake_in.isatty = lambda: tty
        with mock.patch.multiple(sys, stdin=fake_in, stdout=out, stderr=err):
            code = cloud_cli.cloud_main(list(argv))
        self.last_bytes = out.buffer.getvalue()
        return code, out.getvalue(), err.getvalue()


class TestOrigin(CloudTestCase):
    def test_normalize(self):
        ok = {
            "https://viztracer.dev": "https://viztracer.dev",
            "https://VizTracer.dev:443/": "https://viztracer.dev",
            "http://localhost:8787": "http://localhost:8787",
            "http://[::1]:80": "http://[::1]",
        }
        for url, expected in ok.items():
            self.assertEqual(cloud._normalize_origin(url), expected)
        for url in (
            "http://viztracer.dev",
            "http://localhost.evil.com",
            "https://user:pw@viztracer.dev",
            "https://viztracer.dev/api",
            "https://viztracer.dev?x=1",
            "ftp://viztracer.dev",
            "viztracer.dev",
            "https://viztracer.dev:port",
        ):
            with self.subTest(url=url), self.assertRaises(ValueError):
                cloud._normalize_origin(url)

    def test_explicit_token_ignores_environment_url(self):
        self.assertEqual(VizCloud(token=RW_TOKEN).url, "https://viztracer.dev")
        self.assertEqual(VizCloud(token=False).url, self.service.url)

    def test_token_lookup(self):
        self.assertIsNone(VizCloud().token)
        with self.assertRaises(AuthenticationError):
            VizCloud().get("tr_0000000000000001")
        cloud.save_token(RO_TOKEN)
        self.assertEqual(
            (VizCloud().token, VizCloud().token_source), (RO_TOKEN, "file")
        )
        # A token saved for one site is never used for another.
        self.assertIsNone(VizCloud(url="https://viztracer.dev").token)
        with mock.patch.dict(os.environ, {"VIZTRACER_TOKEN": RW_TOKEN}):
            client = VizCloud()
            self.assertEqual(
                (client.token, client.token_source), (RW_TOKEN, "environment")
            )
            self.assertIsNone(VizCloud(token=False).token)
        self.assertTrue(cloud.delete_token())
        self.assertFalse(cloud.delete_token())
        with self.assertRaises(ValueError):
            cloud.save_token("not-a-token")
        with self.assertRaises(ValueError):
            VizCloud(token="vt_pat_bad\ntoken")

    @unittest.skipIf(sys.platform == "win32", "POSIX permissions")
    def test_credentials_are_private(self):
        path = cloud.save_token(RW_TOKEN)
        self.assertEqual(stat.S_IMODE(os.stat(path).st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(os.stat(os.path.dirname(path)).st_mode), 0o700)

    def test_token_only_goes_to_its_origin(self):
        other = FakeService()
        self.addCleanup(other.close)
        redirect = {"Location": f"{other.url}/api/v1/me"}
        self.service.fail["GET /api/v1/me"] = (302, b"", redirect)
        with self.assertRaises(TransportError):
            self.cloud.me()
        self.assertEqual(other.requests, [])
        # Download addresses are fetched without the token.
        trace_id = self.service.add_trace()
        self.cloud.download(trace_id, os.path.join(self.tmp, "a.json.gz"))
        download = self.service.requests[-1]
        self.assertTrue(download["path"].startswith("/dl/"))
        self.assertNotIn("authorization", download["headers"])
        for request in self.service.requests:
            self.assertNotIn("origin", request["headers"])
            self.assertEqual(
                request["headers"]["user-agent"], f"viztracer/{viztracer.__version__}"
            )


class TestUpload(CloudTestCase):
    def test_upload_json(self):
        phases = []
        path = self.write_report("my run.json")
        trace = self.cloud.upload(
            path,
            description=" a test ",
            tags=["ci, nightly", "ci"],
            progress=lambda phase, done, total: phases.append(phase),
        )
        request, meta, body = self.uploaded()
        headers = request["headers"]
        self.assertEqual(headers["content-type"], "application/gzip")
        self.assertEqual(headers["content-length"], str(len(request["body"])))
        self.assertNotIn("transfer-encoding", headers)
        self.assertEqual(
            headers["x-trace-sha256"], hashlib.sha256(request["body"]).hexdigest()
        )
        self.assertNotIn("=", headers["x-trace-meta"])
        self.assertEqual(headers["authorization"], f"Bearer {RW_TOKEN}")
        self.assertEqual(body, make_report())
        self.assertEqual(
            meta,
            {
                "title": "my run",
                "description": "a test",
                "tags": ["ci", "nightly"],
                "hasSourceCode": True,
                "isScrubbed": False,
                "summary": {
                    "eventCount": 3,
                    "durationMs": 3.0,
                    "processCount": 1,
                    "threadCount": 2,
                    "viztracerVersion": "2.0.0",
                    "overflow": False,
                },
            },
        )
        self.assertEqual(trace.title, "my run")
        self.assertEqual(trace.tags, ("ci", "nightly"))
        self.assertTrue(trace.has_source_code)
        self.assertEqual(trace.view_url, f"{self.service.url}/t/{trace.id}")
        self.assertIsNone(trace.share_url)
        self.assertEqual(trace.created_at.year, 2023)
        self.assertEqual(trace.raw["id"], trace.id)
        for phase in ("reading", "compressing", "uploading"):
            self.assertIn(phase, phases)

    def test_gzip_is_sent_unchanged(self):
        # VizTracer can write a gzip report under any name ending in .gz.
        path = self.write_report("result.gz")
        self.cloud.upload(path)
        request, meta, _ = self.uploaded()
        with open(path, "rb") as f:
            self.assertEqual(request["body"], f.read())
        self.assertEqual(meta["title"], "result.gz")

    def test_rewritten_when_the_service_could_not_recognize_it(self):
        report = {"padding": "x" * 5000, **make_report()}
        self.cloud.upload(self.write_report(report=report))
        request, meta, body = self.uploaded()
        self.assertIn(b'"traceEvents"', gzip.decompress(request["body"])[:20])
        self.assertEqual(body, report)
        self.assertFalse(meta["isScrubbed"])
        # A byte order mark is left out too.
        path = os.path.join(self.tmp, "bom.json")
        with open(path, "wb") as f:
            f.write(b"\xef\xbb\xbf" + json.dumps(make_report()).encode())
        self.cloud.upload(path)
        self.assertEqual(gzip.decompress(self.uploaded()[0]["body"])[:1], b"{")

    def test_scrub(self):
        self.cloud.upload(self.write_report(), strip_source=True)
        _, meta, body = self.uploaded()
        self.assertEqual((meta["hasSourceCode"], meta["isScrubbed"]), (False, True))
        info = body["metadata"]["viztracer_file_info"]
        self.assertEqual(info["files"], {})
        self.assertIn("main (/home/alice/proj/app.py:4)", info["functions"])

        self.cloud.upload(self.write_report(), anonymize_paths=True)
        request, meta, body = self.uploaded()
        self.assertEqual((meta["hasSourceCode"], meta["isScrubbed"]), (True, True))
        self.assertNotIn(b"alice", gzip.decompress(request["body"]))
        self.assertEqual(body["traceEvents"][1]["name"], "main (<project>/app.py:4)")

    def test_unsupported_reports(self):
        cases = {
            "old.json": make_report(version="1.1.1"),
            "rc.json": make_report(version="2.0.0rc1"),
            "noversion.json": {"traceEvents": []},
            "legacy.json": make_report(file_info={"files": {"/a.py": ["x", 1]}}),
            "legacy2.json": make_report(viztracer_metadata={}),
            "object.json": {
                "traceEvents": {},
                "metadata": {"viztracer_version": "2.0.0"},
            },
            "list.json": [1, 2],
        }
        for name, report in cases.items():
            with self.subTest(name=name), self.assertRaises(UnsupportedTraceError):
                self.cloud.upload(self.write_report(name, report))
        for name, content in {
            "bad.json": b"{not json",
            "bad.json.gz": b"\x1f\x8b not gzip",
        }.items():
            path = os.path.join(self.tmp, name)
            with open(path, "wb") as f:
                f.write(content)
            with self.subTest(name=name), self.assertRaises(UnsupportedTraceError):
                self.cloud.upload(path)
        with self.assertRaises(FileNotFoundError):
            self.cloud.upload(os.path.join(self.tmp, "missing.json"))
        # Nothing was sent for any of them.
        self.assertEqual(self.service.requests, [])

    def test_versions(self):
        supported = ["2.0.0", "v2.0.0", "2.0", "2", "2.0.1", "2.1.0rc1", "3.0.0.dev1"]
        supported += ["2.0.0.post1", "2.0.0+local", " 2.0.0 "]
        for version in supported:
            self.assertTrue(cloud._is_supported_version(version), version)
        for version in [
            "1.9.9",
            "2.0.0rc1",
            "2.0.0.dev1",
            "2.0.0-beta.2",
            "x",
            "",
            None,
            2,
        ]:
            self.assertFalse(cloud._is_supported_version(version), version)

    def test_decompression_is_bounded(self):
        path = os.path.join(self.tmp, "bomb.json.gz")
        with open(path, "wb") as f:
            f.write(gzip.compress(b" " * 4096))
        with mock.patch.object(cloud, "MAX_DECOMPRESSED_BYTES", 1024):
            with self.assertRaisesRegex(UnsupportedTraceError, "decompressed"):
                self.cloud.upload(path)

    def test_metadata_limits(self):
        path = self.write_report()
        emoji = "\N{GRINNING FACE}"  # Two UTF-16 units, as the website counts.
        bad = [
            {"title": "  "},
            {"title": "x" * 121},
            {"title": emoji * 61},
            {"description": "x" * 501},
            {"tags": ["x" * 25]},
            {"tags": [str(i) for i in range(11)]},
            {"tags": "ci"},
            {"tags": [1]},
        ]
        for kwargs in bad:
            with self.subTest(kwargs=kwargs), self.assertRaises(ValueError):
                self.cloud.upload(path, **kwargs)
        self.assertEqual(self.service.requests, [])
        self.cloud.upload(
            path,
            title=emoji * 60,
            description="x" * 500,
            tags=["x" * 24, *(str(i) for i in range(9))],
        )
        # A long file name is cut without splitting a character.
        self.assertEqual(
            cloud._default_title("a" * 119 + emoji + ".json.gz"), "a" * 119
        )
        self.assertEqual(cloud._default_title(" .JSON"), "trace")

    def test_account_limits(self):
        path = self.write_report()
        cases = [
            ("maxRawBytes", {"maxRawBytes": 10}, {}),
            ("maxCompressedBytes", {"maxCompressedBytes": 10}, {}),
            ("maxTotalBytes", {"maxTotalBytes": 100}, {"usedBytes": 99}),
            ("maxStoredTraces", {}, {"traceCount": 25}),
            ("maxUploadsPerDay", {}, {"dailyUploadsUsed": 15}),
        ]
        for name, limits, usage in cases:
            self.service.limits = {**LIMITS, **limits}
            self.service.usage = {
                "usedBytes": 0,
                "traceCount": 0,
                "dailyUploadsUsed": 0,
            }
            self.service.usage.update(usage)
            with self.subTest(name=name), self.assertRaises(LimitError) as cm:
                self.cloud.upload(path)
            self.assertEqual(cm.exception.limit, name)
            self.assertGreater(cm.exception.value, cm.exception.maximum)
        self.assertNotIn("PUT", [r["method"] for r in self.service.requests])
        # An account without a limit (null) is not held to one.
        self.service.limits = {**LIMITS, "maxStoredTraces": None, "maxTotalBytes": None}
        self.service.usage = {"usedBytes": 10**12, "traceCount": 10**6}
        self.cloud.upload(path)

    def test_read_only_token(self):
        client = VizCloud(token=RO_TOKEN, url=self.service.url)
        with self.assertRaises(AuthenticationError) as cm:
            client.upload(self.write_report())
        self.assertEqual(cm.exception.code, "FORBIDDEN")
        self.assertEqual(cm.exception.details, {"requiredScope": "traces:write"})
        self.assertNotIn("PUT", [r["method"] for r in self.service.requests])

    def test_errors(self):
        path = self.write_report()
        details = {"limit": "storage", "used": 5, "max": 5}
        error = {"code": "QUOTA_EXCEEDED", "message": "full", "details": details}
        error["requestId"] = "req_9"
        self.service.fail["PUT /api/v1/uploads"] = (403, {"error": error}, None)
        with self.assertRaises(APIError) as cm:
            self.cloud.upload(path)
        e = cm.exception
        self.assertEqual(
            (e.code, e.status, e.request_id), ("QUOTA_EXCEEDED", 403, "req_9")
        )
        self.assertEqual(e.details, details)

        error = {
            "code": "RATE_LIMITED",
            "message": "slow",
            "details": {"scope": "minute"},
        }
        planned = (429, {"error": error}, {"Retry-After": "7"})
        self.service.fail["PUT /api/v1/uploads"] = planned
        with self.assertRaises(APIError) as cm:
            self.cloud.upload(path)
        self.assertEqual(cm.exception.retry_after, 7)

        self.service.fail["PUT /api/v1/uploads"] = (
            502,
            b"<html>bad gateway</html>",
            None,
        )
        with self.assertRaisesRegex(TransportError, "HTTP 502"):
            self.cloud.upload(path)
        self.service.fail["PUT /api/v1/uploads"] = (200, b"not json", None)
        with self.assertRaises(TransportError) as cm:
            self.cloud.upload(path)
        self.assertTrue(cm.exception.outcome_unknown)

        with self.assertRaises(AuthenticationError) as cm:
            VizCloud(token="vt_pat_unknown", url=self.service.url).upload(path)
        self.assertEqual(cm.exception.status, 401)

    def test_unreachable(self):
        self.service.close()
        self.addCleanup(lambda: None)
        client = VizCloud(token=RW_TOKEN, url=self.service.url, timeout=5)
        with self.assertRaises(TransportError):
            client.me()
        # Closing twice in cleanup would raise; replace it.
        self.service.close = lambda: None


class TestDownload(CloudTestCase):
    def setUp(self):
        super().setUp()
        self.trace_id = self.service.add_trace()
        self.addCleanup(os.chdir, os.getcwd())
        os.chdir(self.tmp)

    def test_default_name_and_no_overwrite(self):
        path = self.cloud.download(self.trace_id)
        self.assertEqual(path, f"{self.trace_id}.json.gz")
        with gzip.open(path) as f:
            self.assertEqual(json.load(f), make_report())
        with self.assertRaises(FileExistsError):
            self.cloud.download(self.trace_id)
        with open(path, "wb") as f:
            f.write(b"old")
        self.cloud.download(self.trace_id, overwrite=True)
        self.assertGreater(os.path.getsize(path), 3)
        self.assertEqual(os.listdir(self.tmp), [path])  # No temporary files left.

    def test_outputs(self):
        os.mkdir("out")
        self.assertEqual(
            self.cloud.download(self.trace_id, "out"),
            os.path.join("out", f"{self.trace_id}.json.gz"),
        )
        self.cloud.download(self.trace_id, "plain.json")
        with open("plain.json") as f:
            self.assertEqual(json.load(f), make_report())
        self.assertEqual(
            self.cloud.download(self.trace_id, "out", decompress=True, overwrite=True),
            os.path.join("out", f"{self.trace_id}.json"),
        )
        stream = io.BytesIO()
        self.assertIsNone(self.cloud.download(self.trace_id, stream))
        self.assertEqual(stream.getvalue(), self.service.files[self.trace_id])
        stream = io.BytesIO()
        self.cloud.download(self.trace_id, stream, decompress=True)
        self.assertEqual(json.loads(stream.getvalue()), make_report())

    def test_targets(self):
        url = self.service.url
        self.cloud.download(f"{url}/t/{self.trace_id}", "a.json.gz")
        for target in (
            "nonsense",
            f"https://evil.example/t/{self.trace_id}",
            f"https://viztracer.dev/t/{self.trace_id}",
            f"{url}/x/{self.trace_id}",
            f"{url}/s/short",
            f"{url}/t/../../etc",
        ):
            with self.subTest(target=target), self.assertRaises(ValueError):
                self.cloud.download(target)
        with self.assertRaises(APIError) as cm:
            self.cloud.download("tr_9999999999999999")
        self.assertEqual(cm.exception.code, "NOT_FOUND")

    def test_share_link_needs_no_token(self):
        self.cloud.update(self.trace_id, visibility="unlisted_link")
        self.service.requests.clear()
        anonymous = VizCloud(token=False)
        link = f"{self.service.url}/s/{SHARE_TOKEN}"
        # The title of a shared trace is "../../evil"; the id names the file.
        self.assertEqual(anonymous.download(link), f"{self.trace_id}.json.gz")
        # Even a signed-in client does not send its token with a share link.
        self.cloud.download(link, "again.json.gz")
        for request in self.service.requests:
            self.assertNotIn("authorization", request["headers"])

    def test_expired_ticket_is_renewed_once(self):
        self.service.download_failures = 1
        self.cloud.download(self.trace_id, "a.json.gz")
        self.service.download_failures = 2
        with self.assertRaises(DownloadError) as cm:
            self.cloud.download(self.trace_id, "b.json.gz")
        self.assertEqual(cm.exception.status, 403)
        del self.service.files[self.trace_id]
        with self.assertRaisesRegex(DownloadError, "no longer exists"):
            self.cloud.download(self.trace_id, "b.json.gz")
        self.assertEqual(os.listdir(self.tmp), ["a.json.gz"])

    def test_bad_download_address(self):
        for url in ("file:///etc/passwd", "http://example.com/dl/x", "ftp://x/y", 5):
            body = {"viewUrl": "x", "downloadUrl": url, "expiresAt": 1}
            route = f"POST /api/v1/traces/{self.trace_id}/ticket"
            self.service.fail[route] = (200, body, None)
            with self.subTest(url=url), self.assertRaises(TransportError):
                self.cloud.download(self.trace_id, "x.json.gz")
        self.assertEqual(os.listdir(self.tmp), [])

    def test_corrupt_file(self):
        self.service.files[self.trace_id] = b"not gzip at all"
        with self.assertRaises(DownloadError):
            self.cloud.download(self.trace_id, "x.json")
        self.service.files[self.trace_id] = gzip.compress(b"{}" * 100)[:-12]
        with self.assertRaises(DownloadError):
            self.cloud.download(self.trace_id, "x.json")
        self.assertEqual(os.listdir(self.tmp), [])


class TestManage(CloudTestCase):
    def test_list(self):
        for n in range(1, 8):
            self.service.add_trace(n, tags=["ci"] if n % 2 else [])
        self.service.page_size = 3
        traces = list(self.cloud.list())
        self.assertEqual([t.id[-1] for t in traces], list("7654321"))
        self.assertEqual(len(list(self.cloud.list(limit=5))), 5)
        self.assertEqual(len(list(self.cloud.list(limit=0))), 0)
        self.assertEqual(len(list(self.cloud.list(tag=" ci "))), 4)
        params = self.service.requests[-1]["params"]
        self.assertEqual((params["tag"], params["sort"]), ("ci", "created_desc"))
        for kwargs in (
            {"sort": "newest"},
            {"visibility": "public"},
            {"query": "x" * 101},
            {"tag": "x" * 25},
            {"limit": -1},
        ):
            with self.subTest(kwargs=kwargs), self.assertRaises(ValueError):
                self.cloud.list(**kwargs)

    def test_list_stops_on_a_repeated_cursor(self):
        self.service.add_trace()
        body = {
            "items": [self.service.traces["tr_0000000000000001"]],
            "nextCursor": "1",
        }
        self.service.fail["GET /api/v1/traces"] = (200, body, None)
        self.assertEqual(len(list(self.cloud.list())), 2)

    def test_get_update_delete(self):
        trace_id = self.service.add_trace()
        self.assertEqual(self.cloud.get(trace_id).title, "trace 1")
        trace = self.cloud.update(trace_id, title=" new ", tags=["a,b"])
        self.assertEqual((trace.title, trace.tags), ("new", ("a", "b")))
        self.assertEqual(
            json.loads(self.service.requests[-1]["body"]),
            {
                "title": "new",
                "tags": ["a", "b"],
            },
        )
        shared = self.cloud.update(trace_id, visibility="unlisted_link")
        self.assertEqual(shared.share_url, f"{self.service.url}/s/{SHARE_TOKEN}")
        self.assertNotEqual(self.cloud.rotate_share_link(trace_id), shared.share_url)
        self.assertIsNone(self.cloud.update(trace_id, visibility="private").share_url)
        with self.assertRaises(ValueError):
            self.cloud.update(trace_id)
        with self.assertRaises(ValueError):
            self.cloud.update(trace_id, visibility="public")
        with self.assertRaises(ValueError):
            self.cloud.get("../me")
        self.assertIsNone(self.cloud.delete(trace_id))
        with self.assertRaises(APIError):
            self.cloud.get(trace_id)

    def test_me(self):
        account = self.cloud.me()
        self.assertEqual(account.user["name"], "Alice")
        self.assertEqual(account.token.scopes, ("traces:read", "traces:write"))
        self.assertEqual(account.token.expires_at.year, 2027)
        self.assertEqual(account.limits["maxStoredTraces"], 25)
        anonymous = VizCloud(token=False).me()
        self.assertIsNone(anonymous.user)
        self.assertIsNone(anonymous.token)


class TestScrub(unittest.TestCase):
    """The cases of the website's own scrubber, so both give the same result."""

    def test_path_rules(self):
        cases = [
            (None, "C:\\Users\\Alice\\code\\a.py", "~/code\\a.py"),
            (None, "c:/users/alice/a.py", "~/a.py"),
            (
                None,
                "C:\\Users\\Alice\\Python312\\Lib\\json\\decoder.py",
                "<python>/json\\decoder.py",
            ),
            (
                None,
                "C:\\Users\\Alice\\venv\\Lib\\site-packages\\six.py",
                "<site-packages>/six.py",
            ),
            (None, "/mnt/c/Users/Alice/a.py", "~/a.py"),
            (None, "/Users/alice/a.py", "~/a.py"),
            (None, "/root/a.py", "~/a.py"),
            (None, "\\\\server\\share\\dir\\a.py", "<share>/dir\\a.py"),
            (None, "\\\\wsl$\\Ubuntu\\home\\alice\\a.py", "~/a.py"),
            (None, "//home/share/Users/alice/a.py", "~/a.py"),
            (None, "//root/alice/a.py", "<share>/a.py"),
            (None, "home/alice/a.py", "home/alice/a.py"),
            # A project folder above the home folders must not expose the user name.
            ("C:\\Users\\", "C:\\Users\\Alice\\a.py", "~/a.py"),
            ("/mnt/c/", "/mnt/c/Users/Alice/a.py", "~/a.py"),
            ("/mnt/c/", "/mnt/c/work/a.py", "<project>/work/a.py"),
            ("\\\\?\\UNC\\server\\", "\\\\?\\UNC\\server\\alice\\a.py", "<share>/a.py"),
            (None, "\\\\server\\Lib\\home\\alice\\a.py", "~/a.py"),
            # A placeholder already in the input cannot clash with the project.
            ("/home/alice/proj/", "<project>/a.py", "<project-2>/a.py"),
        ]
        for project, path, expected in cases:
            with self.subTest(project=project, path=path):
                self.assertEqual(cloud._PathAnonymizer(project).rewrite(path), expected)

    def scrub(self, events, files=None, functions=None, **kwargs):
        metadata = {"viztracer_version": "2.0.0"}
        if files is not None:
            metadata["viztracer_file_info"] = {"files": files, "functions": functions}
        return scrub_trace({"traceEvents": events, "metadata": metadata}, **kwargs)

    def test_every_kind_of_path(self):
        home = "/home/alice/"
        app = f"{home}proj/app.py"
        libraries = [
            "<site-packages>/lib/core.py",
            "<site-packages-2>/lib/core.py",
            "<python>/json/decoder.py",
            "<python-2>/json/decoder.py",
            "<frozen os>",
        ]

        def run(extra):
            paths = [
                app,
                f"{home}proj/pkg/util.py",
                f"{home}venv-a/lib/python3.12/site-packages/lib/core.py",
                f"{home}venv-b/lib/python3.12/site-packages/lib/core.py",
                f"{home}.pyenv/versions/3.12.1/lib/python3.12/json/decoder.py",
                "/usr/lib/python3.12/json/decoder.py",
                "<frozen os>",
                *extra,
            ]
            names = [f"load ({path}:{i + 1})" for i, path in enumerate(paths)]
            events = [{"ph": "M", "pid": 1, "tid": 1, "name": "process_name"}]
            events[0]["args"] = {"name": app}
            events += [
                {"ph": "X", "ts": i, "dur": 1, "name": n} for i, n in enumerate(names)
            ]
            out = self.scrub(
                events,
                {path: [f"source {i}", 1] for i, path in enumerate(paths)},
                {name: [paths[i], i + 1] for i, name in enumerate(names)},
                strip_source=False,
            )
            self.assertNotRegex(json.dumps(out), "alice|bob")
            info = out["metadata"]["viztracer_file_info"]
            # Every event still leads to its own source.
            self.assertEqual(
                len({e["name"] for e in out["traceEvents"][1:]}), len(paths)
            )
            for i, event in enumerate(out["traceEvents"][1:]):
                path, line = info["functions"][event["name"]]
                self.assertEqual(event["name"], f"load ({path}:{line})")
                self.assertEqual(info["files"][path], [f"source {i}", 1])
            # Scrubbing a scrubbed trace changes nothing.
            self.assertEqual(scrub_trace(out, strip_source=False), out)
            locations = [
                info["functions"][e["name"]][0] for e in out["traceEvents"][1:]
            ]
            return [out["traceEvents"][0]["args"]["name"], *locations]

        self.assertEqual(
            run([]),
            [
                "<project>/app.py",
                "<project>/app.py",
                "<project>/pkg/util.py",
                *libraries,
            ],
        )
        # Files elsewhere leave no common project folder.
        self.assertEqual(
            run(["/home/bob/proj/app.py", "/tmp/gen.py", "/opt/tool/run.py"]),
            [
                "~/proj/app.py",
                "~/proj/app.py",
                "~/proj/pkg/util.py",
                *libraries,
                "~-2/proj/app.py",
                "/tmp/gen.py",
                "/opt/tool/run.py",
            ],
        )

    def test_names(self):
        out = self.scrub(
            [
                {
                    "ph": "M",
                    "args": {"name": "/home/alice/a.py"},
                    "name": "process_name",
                },
                {
                    "ph": "X",
                    "name": "wrap (/home/alice/a (b)/a.py:1) (/usr/lib/python3.12/os.py:7)",
                },
                {"ph": "X", "name": "\ufefff (/home/bob/a.py:1)"},
                {"ph": "X", "name": "wrap (/home/bob/a.py:7) (/home/bob/b.py:1)"},
                {"ph": "i", "name": "print - see (/home/bob/a.py:3)"},
                {
                    "ph": "X",
                    "name": "f (/home/bob/a.py:x)",
                    "args": {"name": "/home/bob/k"},
                },
                "not an event",
            ]
        )
        self.assertEqual(
            out["traceEvents"],
            [
                {"ph": "M", "args": {"name": "~/a.py"}, "name": "process_name"},
                {"ph": "X", "name": "wrap (~/a (b)/a.py:1) (<python>/os.py:7)"},
                {"ph": "X", "name": "\ufefff (<project>/a.py:1)"},
                {"ph": "X", "name": "wrap (<project>/a.py:7) (<project>/b.py:1)"},
                {"ph": "i", "name": "print - see (/home/bob/a.py:3)"},
                {
                    "ph": "X",
                    "name": "f (/home/bob/a.py:x)",
                    "args": {"name": "/home/bob/k"},
                },
                "not an event",
            ],
        )

    def test_project_detection(self):
        def project(*paths):
            events = [{"ph": "X", "name": f"f ({path}:1)"} for path in paths]
            return cloud._find_project({"traceEvents": events})

        prefix = "/home/test/project (copy)/"
        self.assertEqual(
            project(f"{prefix}unit.py", f"{prefix}a (b)/nested.py"), prefix
        )
        self.assertEqual(
            project(
                "\\\\server\\share\\proj\\a.py", "\\\\server\\share\\proj\\sub\\b.py"
            ),
            "\\\\server\\share\\proj\\",
        )
        self.assertIsNone(project("/tmp/a.py", "/opt/b.py"))
        self.assertIsNone(project("/a.py"))
        self.assertIsNone(project("/usr/lib/python3.12/os.py"))

    def test_free_form_names_and_source(self):
        name = "print - see (/home/alice/a.py:3)"
        files = {"/home/alice/a.py": ["src", 1]}
        functions = {name: ["/home/alice/a.py", 3]}
        events = [{"ph": "X", "name": name}]
        out = self.scrub(events, files, functions, strip_source=False)
        self.assertEqual(out["traceEvents"][0]["name"], name)
        info = out["metadata"]["viztracer_file_info"]
        self.assertEqual(info["functions"], {name: ["<project>/a.py", 3]})
        self.assertEqual(info["files"], {"<project>/a.py": ["src", 1]})

        original = {"traceEvents": events, "metadata": {"viztracer_version": "2.0.0"}}
        original["metadata"]["viztracer_file_info"] = {
            "files": files,
            "functions": functions,
        }
        before = json.dumps(original)
        out = scrub_trace(original, anonymize_paths=False)
        self.assertEqual(json.dumps(original), before)  # The input is untouched.
        info = out["metadata"]["viztracer_file_info"]
        self.assertEqual((info["files"], info["functions"]), ({}, functions))
        self.assertEqual(
            scrub_trace(original, strip_source=False, anonymize_paths=False), original
        )
        with self.assertRaises(UnsupportedTraceError):
            scrub_trace({"traceEvents": [], "metadata": {"viztracer_version": "1.0.0"}})

    def test_summary(self):
        events = [
            {"ph": "X", "pid": 1, "tid": 1, "ts": 5000, "dur": 1000},
            {"ph": "X", "pid": 1, "tid": 1, "ts": 1000},
            {"ph": "X", "pid": 2, "tid": 1, "ts": float("nan"), "dur": True},
            {"ph": "M", "pid": 2},
            ["an", "array"],
            3,
        ]
        metadata = {"viztracer_version": "2.0.0 beta!", "viztracer_overflow": True}
        self.assertEqual(
            cloud._summary({"traceEvents": events, "metadata": metadata}),
            {
                "eventCount": 5,
                "durationMs": 5.0,
                "processCount": 2,
                "threadCount": 2,
                "viztracerVersion": None,
                "overflow": True,
            },
        )
        empty = cloud._summary({"traceEvents": []})
        self.assertEqual((empty["durationMs"], empty["eventCount"]), (0, 0))
        long = [{"ts": 0, "dur": 1e15}]
        self.assertEqual(
            cloud._summary({"traceEvents": long})["durationMs"], 86_400_000
        )


class TestCommand(CloudTestCase):
    def setUp(self):
        super().setUp()
        cloud.save_token(RW_TOKEN)
        self.addCleanup(os.chdir, os.getcwd())
        os.chdir(self.tmp)

    def test_help_and_version(self):
        self.template(
            ["vizcloud"],
            script=None,
            expected_output_file=None,
            expected_stdout=r"(?s)usage: vizcloud.*auth login.*Examples:",
        )
        self.assertEqual(
            self.cli("--version")[1], f"vizcloud {viztracer.__version__}\n"
        )
        self.assertIn("usage: vizcloud auth", self.cli("auth")[1])
        for command in ("upload", "download", "list", "auth login"):
            with self.subTest(command=command), self.assertRaises(SystemExit):
                self.cli(*command.split(), "--help")
        code, out, err = self.cli("uplaod", "x.json")
        self.assertEqual((code, out), (2, ""))
        self.assertIn("Did you mean `upload`?", err)
        self.assertEqual(self.cli("auth", "logn")[0], 2)

    def test_subprocess(self):
        path = self.write_report()
        result = self.template(
            ["vizcloud", "upload", path, "--tag", "ci"],
            script=None,
            expected_output_file=None,
            expected_stdout=rf"^{re.escape(self.service.url)}/t/tr_\d+\s*$",
            expected_stderr="Uploaded .* as tr_",
        )
        self.assertNotIn(RW_TOKEN.encode(), result.stdout + result.stderr)
        result = self.template(
            ["vizcloud", "upload", "missing.json"],
            script=None,
            expected_output_file=None,
            success=False,
            expected_stderr="No such file: missing.json",
        )
        self.assertEqual(result.returncode, 1)

    def test_auth(self):
        cloud.delete_token()
        code, out, err = self.cli("auth", "status")
        self.assertEqual(code, 1)
        self.assertIn("vizcloud auth login", err)

        # Without a terminal the token has to be piped in.
        self.assertEqual(self.cli("auth", "login")[0], 2)
        code, _, err = self.cli("auth", "login", "--with-token", stdin="hello\n")
        self.assertEqual(code, 2)
        code, _, err = self.cli("auth", "login", "--with-token", stdin="vt_pat_wrong\n")
        self.assertEqual(code, 1)
        self.assertIn("missing, expired or deleted", err)
        self.assertIsNone(cloud.load_token())

        code, out, err = self.cli(
            "auth", "login", "--with-token", stdin=RW_TOKEN + "\n"
        )
        self.assertEqual((code, out), (0, ""))
        self.assertIn("Signed in", err)
        self.assertIn("read and write", err)
        self.assertNotIn(RW_TOKEN, err)
        self.assertEqual(cloud.load_token(), RW_TOKEN)

        code, out, _ = self.cli("auth", "status")
        self.assertEqual(code, 0)
        self.assertIn("Alice <alice@example.com>", out)
        self.assertIn("the saved sign-in", out)
        self.assertIn("0 of 25", out)
        self.assertNotIn(RW_TOKEN, out)
        status = json.loads(self.cli("auth", "status", "--json")[1])
        self.assertEqual(status["tokenSource"], "file")

        with mock.patch.dict(os.environ, {"VIZTRACER_TOKEN": RO_TOKEN}):
            self.assertIn("read only", self.cli("auth", "status")[1])
            self.assertIn("still set", self.cli("auth", "logout")[2])
        self.assertIsNone(cloud.load_token())
        self.assertIn("no saved token", self.cli("auth", "logout")[2])

    def test_interactive_login(self):
        cloud.delete_token()
        with (
            mock.patch("getpass.getpass", return_value=RW_TOKEN) as prompt,
            mock.patch("webbrowser.open") as browser,
        ):
            code, _, err = self.cli("auth", "login", "--web", tty=True)
        self.assertEqual(code, 0)
        prompt.assert_called_once()
        browser.assert_called_once_with(f"{self.service.url}/settings")
        self.assertIn(f"{self.service.url}/settings", err)
        self.assertEqual(cloud.load_token(), RW_TOKEN)

    def test_upload_batch(self):
        good = self.write_report("good.json")
        old = self.write_report("old.json", version="1.1.1")
        also = self.write_report("also.json.gz")
        code, out, err = self.cli("upload", good, old, also, "-q")
        self.assertEqual(code, 1)
        self.assertEqual(len(out.splitlines()), 2)
        self.assertRegex(
            err, r"skipped .*old\.json: Only reports from VizTracer 2\.0\.0"
        )
        self.assertNotIn("Uploaded", err)

        code, out, _ = self.cli("upload", good, old, "--json")
        results = json.loads(out)
        self.assertEqual([r["ok"] for r in results], [True, False])
        self.assertEqual(
            results[0]["viewUrl"], f"{self.service.url}/t/{results[0]['trace']['id']}"
        )
        self.assertEqual(results[1]["error"]["code"], "UnsupportedTraceError")

        self.assertEqual(self.cli("upload", good, also, "--title", "x")[0], 2)
        self.assertEqual(self.cli("upload", good, "--title", "x" * 121)[0], 2)
        self.assertEqual(self.cli("upload", good, "--tag", "x" * 25)[0], 2)

    def test_upload_stops_when_nothing_can_succeed(self):
        cloud.save_token(RO_TOKEN)
        a, b = self.write_report("a.json"), self.write_report("b.json")
        code, _, err = self.cli("upload", a, b)
        self.assertEqual(code, 1)
        self.assertIn("read-only", err)
        self.assertIn("/settings", err)
        self.assertNotIn("b.json", err)

    def test_share(self):
        path = self.write_report()
        # Source code and no terminal: not shared without --yes.
        code, out, err = self.cli("upload", path, "--share")
        self.assertEqual(code, 1)
        self.assertIn("pass --yes", err)
        self.assertEqual(
            list(self.service.traces.values())[-1]["visibility"], "private"
        )

        code, out, err = self.cli("upload", path, "--share", "--yes")
        self.assertEqual((code, out), (0, f"{self.service.url}/s/{SHARE_TOKEN}\n"))
        self.assertIn("visible to anyone with the link", err)

        code, out, err = self.cli("upload", path, "--share", "--scrub")
        self.assertEqual((code, out), (0, f"{self.service.url}/s/{SHARE_TOKEN}\n"))

        code, out, err = self.cli("upload", path, "--share", stdin="n\n", tty=True)
        self.assertEqual(code, 0)
        self.assertIn("stays private", err)
        self.assertIn("/t/tr_", out)
        code, out, err = self.cli("upload", path, "--share", stdin="y\n", tty=True)
        self.assertIn("/s/", out)

        trace_id = f"tr_{len(self.service.traces) + 1:016d}"
        error = {"error": {"code": "ACCOUNT_SUSPENDED", "message": "suspended"}}
        self.service.fail[f"PATCH /api/v1/traces/{trace_id}"] = (403, error, None)
        with mock.patch("webbrowser.open") as browser:
            code, out, err = self.cli("upload", path, "--share", "-y", "--web")
        self.assertEqual(code, 1)
        self.assertIn("Do not upload it again", err)
        self.assertEqual(out, f"{self.service.url}/t/{trace_id}\n")
        browser.assert_called_once_with(f"{self.service.url}/t/{trace_id}")

    def test_download(self):
        trace_id = self.service.add_trace()
        code, out, err = self.cli("download", trace_id)
        self.assertEqual((code, out), (0, f"{trace_id}.json.gz\n"))
        self.assertIn("vizviewer", err)
        code, _, err = self.cli("download", trace_id)
        self.assertEqual(code, 1)
        self.assertIn("--force", err)
        self.assertEqual(self.cli("download", trace_id, "--force", "-q")[0], 0)
        self.assertEqual(self.cli("download", trace_id, "-o", "x.json")[1], "x.json\n")

        code, out, _ = self.cli("download", trace_id, "-o", "-", "--decompress")
        self.assertEqual((code, out), (0, ""))
        self.assertEqual(json.loads(self.last_bytes), make_report())
        for extra in ([], ["--decompress"]):
            code, _, err = self.cli("download", trace_id, "-o", "-", *extra, tty=True)
            self.assertEqual(code, 2)
            self.assertIn("to the terminal", err)

        self.assertEqual(self.cli("download", "nonsense")[0], 2)
        code, _, err = self.cli("download", "tr_9999999999999999")
        self.assertEqual(code, 1)
        self.assertIn("No such trace", err)
        self.assertIn("req_1", err)

    def test_list(self):
        self.assertIn("No traces found", self.cli("list")[2])
        for n in range(1, 31):
            self.service.add_trace(n, title=f"run\t{n}\x1b[31m", tags=["ci"])
        code, out, err = self.cli("ls")
        lines = out.splitlines()
        self.assertEqual(len(lines), 25)
        fields = lines[0].split("\t")
        self.assertEqual(fields[0], "tr_0000000000000030")
        self.assertEqual(fields[1], "run 30 [31m")  # No control characters.
        self.assertEqual(fields[2], "2048")
        self.assertEqual(fields[4:], ["private", "ci"])
        self.assertIn("--all", err)
        self.assertEqual(len(self.cli("list", "--all")[1].splitlines()), 30)
        self.assertEqual(len(self.cli("list", "-L", "3")[1].splitlines()), 3)
        self.assertEqual(len(json.loads(self.cli("list", "--json", "-L", "2")[1])), 2)

        code, out, _ = self.cli("list", "-L", "2", tty=True)
        self.assertRegex(out, r"ID +TITLE +SIZE +CREATED +SHARED +TAGS")
        self.assertRegex(
            out, r"tr_0000000000000030 +run 30 \[31m +2\.0 KiB +2023-11-14 +- +ci"
        )
        self.assertEqual(self.cli("list", "-L", "0")[0], 2)
        self.assertEqual(self.cli("list", "--tag", "x" * 25)[0], 2)

    def test_errors_are_explained(self):
        path = self.write_report()
        error = {"code": "RATE_LIMITED", "message": "x", "details": {"scope": "m"}}
        planned = (429, {"error": error}, {"Retry-After": "30"})
        self.service.fail["PUT /api/v1/uploads"] = planned
        self.assertIn("Try again in 30 seconds", self.cli("upload", path)[2])
        error = {"code": "RATE_LIMITED", "message": "x"}
        self.service.fail["PUT /api/v1/uploads"] = (429, {"error": error}, None)
        self.assertIn("Today's upload limit", self.cli("upload", path)[2])
        self.service.fail["PUT /api/v1/uploads"] = (200, b"oops", None)
        self.assertIn("vizcloud list", self.cli("upload", path)[2])
        with mock.patch.dict(os.environ, {"VIZTRACER_URL": "http://example.com"}):
            code, _, err = self.cli("list")
        self.assertEqual(code, 2)
        self.assertIn("https", err)

    def test_progress_on_a_terminal(self):
        path = self.write_report()
        code, out, err = self.cli("upload", path, tty=True)
        self.assertEqual(code, 0)
        self.assertIn("Uploading 100%", err)
        self.assertRegex(out, r"^http\S+/t/tr_\d+\n$")


class TestReviewed(CloudTestCase):
    """Cases found in review."""

    def setUp(self):
        super().setUp()
        cloud.save_token(RW_TOKEN)
        self.addCleanup(os.chdir, os.getcwd())
        os.chdir(self.tmp)

    def test_gzip_members_and_trailing_data(self):
        trace_id = self.service.add_trace()
        first, second = b"x" * 65537, b"end"
        self.service.files[trace_id] = gzip.compress(first) + gzip.compress(second)
        stream = io.BytesIO()
        self.cloud.download(trace_id, stream, decompress=True)
        self.assertEqual(stream.getvalue(), first + second)
        for bad in (gzip.compress(first) + b"garbage", b"", gzip.compress(first)[:-1]):
            self.service.files[trace_id] = bad
            with self.subTest(size=len(bad)), self.assertRaises(DownloadError):
                self.cloud.download(trace_id, io.BytesIO(), decompress=True)

    def test_repeated_key_is_refused(self):
        # Python keeps the last value and the service reads the first, so the
        # source code below would be uploaded while reported as absent.
        text = (
            '{"traceEvents": [], "metadata": {"viztracer_version": "2.0.0",'
            ' "viztracer_file_info": {"files": {"s.py": ["SECRET", 1]}, "files": {}}}}'
        )
        path = os.path.join(self.tmp, "twice.json")
        with open(path, "w") as f:
            f.write(text)
        with self.assertRaisesRegex(UnsupportedTraceError, "same key twice"):
            self.cloud.upload(path)
        self.assertEqual(self.service.requests, [])

    def test_upload_reply_is_checked(self):
        path = self.write_report()
        item = dict(self.service.traces[self.service.add_trace()])
        del item["hasSourceCode"]
        self.service.fail["PUT /api/v1/uploads"] = (201, {"trace": item}, None)
        self.assertTrue(self.cloud.upload(path).has_source_code)
        for reply in ((201, {}, None), (201, b"", None), (504, b"<html>", None)):
            self.service.fail["PUT /api/v1/uploads"] = reply
            with self.subTest(reply=reply), self.assertRaises(TransportError) as cm:
                self.cloud.upload(path)
            self.assertTrue(cm.exception.outcome_unknown)
        # Outside an upload nothing is in doubt.
        self.service.fail["GET /api/v1/me"] = (504, b"<html>", None)
        with self.assertRaises(TransportError) as cm:
            self.cloud.me()
        self.assertFalse(cm.exception.outcome_unknown)

    def test_raw_limit_applies_before_scrubbing(self):
        report = make_report()
        files = report["metadata"]["viztracer_file_info"]["files"]
        files["/home/alice/proj/app.py"][0] = "x" * 5000
        path = self.write_report(report=report)
        self.service.limits = {**LIMITS, "maxRawBytes": 3000}
        with self.assertRaises(LimitError) as cm:
            self.cloud.upload(path, strip_source=True)
        self.assertEqual(cm.exception.limit, "maxRawBytes")

    def test_scrub_numbers_roots_in_file_order(self):
        out = scrub_trace(
            {
                "metadata": {
                    "viztracer_version": "2.0.0",
                    "viztracer_file_info": {
                        "files": {"/home/a/a.py": ["", 0]},
                        "functions": {"f (/home/c/c.py:1)": ["/home/d/d.py", 1]},
                    },
                },
                "traceEvents": [{"ph": "X", "name": "f (/home/b/b.py:1)"}],
            },
            strip_source=False,
        )
        info = out["metadata"]["viztracer_file_info"]
        self.assertEqual(list(info["files"]), ["~/a.py"])
        self.assertEqual(info["functions"], {"f (~-2/c.py:1)": ["~-3/d.py", 1]})
        self.assertEqual(out["traceEvents"][0]["name"], "f (~-4/b.py:1)")

    def test_number_too_large(self):
        report = make_report()
        report["traceEvents"][1]["dur"] = 10**400
        with self.assertRaisesRegex(UnsupportedTraceError, "too large"):
            self.cloud.upload(self.write_report(report=report))

    def test_damaged_credentials_are_not_overwritten(self):
        path = cloud._credentials_path()
        for content in ("{not json", "[1]"):
            with open(path, "w") as f:
                f.write(content)
            self.assertIsNone(cloud.load_token())
            for change in (lambda: cloud.save_token(RO_TOKEN), cloud.delete_token):
                with self.assertRaisesRegex(cloud.VizCloudError, "Fix or delete"):
                    change()
            with open(path) as f:
                self.assertEqual(f.read(), content)

    def test_read_only_token_everywhere(self):
        trace_id = self.service.add_trace()
        client = VizCloud(token=RO_TOKEN, url=self.service.url)
        for call in (
            lambda: client.update(trace_id, title="x"),
            lambda: client.delete(trace_id),
            lambda: client.rotate_share_link(trace_id),
        ):
            with self.assertRaises(AuthenticationError) as cm:
                call()
            self.assertEqual(cm.exception.code, "FORBIDDEN")

    def test_addresses_from_the_service(self):
        production = VizCloud(token=RW_TOKEN)
        production._check_download_url("https://viewer.viztracer.dev/dl/x")
        for url in ("http://127.0.0.1:1/dl/x", "http://localhost/dl/x"):
            with self.subTest(url=url), self.assertRaises(TransportError):
                production._check_download_url(url)
        for url in (
            "file:///etc/passwd",
            "C:\\x.exe",
            "javascript:x",
            "http://a.b/s/x",
            5,
        ):
            item = {"id": "tr_0000000000000001", "shareUrl": url}
            trace = cloud.Trace._from_item(item, self.service.url)
            self.assertIsNone(trace.share_url, url)

    def test_download_without_hard_links(self):
        trace_id = self.service.add_trace()
        with mock.patch("os.link", side_effect=OSError("not supported")):
            path = self.cloud.download(trace_id)
            if sys.platform != "win32":
                self.assertEqual(stat.S_IMODE(os.stat(path).st_mode), 0o600)
            with self.assertRaises(FileExistsError):
                self.cloud.download(trace_id)
            self.assertGreater(os.path.getsize(path), 0)
            os.remove(path)
            with mock.patch("shutil.copyfileobj", side_effect=OSError("disk full")):
                with self.assertRaisesRegex(OSError, "disk full"):
                    self.cloud.download(trace_id)
        self.assertEqual(os.listdir(self.tmp), ["config"])

    def test_extend_expiry(self):
        trace_id = self.service.add_trace()
        before = self.cloud.get(trace_id).expires_at
        self.assertGreater(
            self.cloud.update(trace_id, extend_expiry=True).expires_at, before
        )
        self.assertEqual(
            json.loads(self.service.requests[-1]["body"]), {"extendExpiry": True}
        )

    def test_share_reply_lost(self):
        path = self.write_report()
        self.service.lose_patch_reply = True
        # The link was made although the reply never arrived: say so.
        code, out, err = self.cli("upload", path, "--share", "--scrub")
        self.assertEqual((code, out), (0, f"{self.service.url}/s/{SHARE_TOKEN}\n"))
        # And when the state cannot be found out, do not call it private.
        trace_id = f"tr_{len(self.service.traces) + 1:016d}"
        self.service.fail[f"GET /api/v1/traces/{trace_id}"] = (500, b"", None)
        code, out, err = self.cli("upload", path, "--share", "--scrub", "--json")
        self.assertEqual(code, 1)
        self.assertIn("may or may not have a public link", err)
        self.assertNotIn("It is private", err)
        (result,) = json.loads(out)
        self.assertTrue(result["ok"])
        self.assertEqual(result["shareError"]["code"], "TransportError")

    def test_messages_cannot_drive_the_terminal(self):
        error = {
            "code": "NOPE",
            "message": "bad\x1b[2J\u2028thing",
            "requestId": "r\x07",
        }
        self.service.fail["GET /api/v1/traces"] = (400, {"error": error}, None)
        code, _, err = self.cli("list")
        self.assertEqual(code, 1)
        self.assertIn("bad [2J thing", err)
        self.assertNotRegex(err, "[\x1b\x07\u2028]")

    def test_with_token_on_a_terminal_is_hidden(self):
        cloud.delete_token()
        with mock.patch("getpass.getpass", return_value=RW_TOKEN) as prompt:
            code, _, _ = self.cli(
                "auth", "login", "--with-token", stdin="x\n", tty=True
            )
        self.assertEqual(code, 0)
        prompt.assert_called_once()

    def test_json_lists_every_file(self):
        cloud.save_token(RO_TOKEN)
        a, b = self.write_report("a.json"), self.write_report("b.json")
        code, out, _ = self.cli("upload", a, b, "--json")
        self.assertEqual(code, 1)
        results = json.loads(out)
        self.assertEqual([r["file"] for r in results], [a, b])
        self.assertEqual(results[1]["error"]["code"], "NotAttempted")

    def test_output_encoding(self):
        self.service.add_trace(title="\u4f60\u597d")
        with mock.patch.dict(os.environ, {"PYTHONIOENCODING": "ascii"}):
            self.template(
                ["vizcloud", "list"],
                script=None,
                expected_output_file=None,
                expected_stdout=r"\\u4f60\\u597d",
            )

    def test_malformed_source_section(self):
        # Source code in a shape the scrubber does not know must not get by.
        for info in ({"files": [["s.py", "SECRET"]]}, {"functions": 3}, ["x"], "x"):
            report = make_report()
            report["metadata"]["viztracer_file_info"] = info
            with self.subTest(info=info), self.assertRaises(UnsupportedTraceError):
                self.cloud.upload(self.write_report(report=report), strip_source=True)
        report = make_report()
        del report["metadata"]["viztracer_file_info"]
        self.assertFalse(
            self.cloud.upload(self.write_report(report=report)).has_source_code
        )

    def test_source_found_here_wins(self):
        item = dict(self.service.traces[self.service.add_trace()], hasSourceCode=False)
        self.service.fail["PUT /api/v1/uploads"] = (201, {"trace": item}, None)
        self.assertTrue(self.cloud.upload(self.write_report()).has_source_code)

    def test_malformed_trace_records(self):
        path = self.write_report()
        good = self.service.traces[self.service.add_trace()]
        for change in ({"id": ""}, {"id": "tr_\x1b[2Jxxxxxxxxxx"}, {"id": 5}):
            reply = (201, {"trace": {**good, **change}}, None)
            self.service.fail["PUT /api/v1/uploads"] = reply
            with self.subTest(change=change), self.assertRaises(TransportError) as cm:
                self.cloud.upload(path)
            self.assertTrue(cm.exception.outcome_unknown)
        reply = (201, {"trace": {**good, "compressedBytes": "many"}}, None)
        self.service.fail["PUT /api/v1/uploads"] = reply
        self.assertEqual(self.cloud.upload(path).compressed_bytes, 0)

    def test_rotated_link_is_checked(self):
        trace_id = self.service.add_trace()
        route = f"POST /api/v1/traces/{trace_id}/share/rotate"
        for url in (
            "file:///etc/passwd",
            None,
            "http://example.com/s/x",
            "https://a.b:bad/s/x",
        ):
            self.service.fail[route] = (200, {"shareUrl": url}, None)
            with self.subTest(url=url), self.assertRaises(TransportError):
                self.cloud.rotate_share_link(trace_id)

    def test_numbers_survive_rewriting(self):
        path = os.path.join(self.tmp, "big.json")
        text = json.dumps(make_report()).replace('"dur": 500', '"dur": 1e500')
        self.assertIn("1e500", text)
        with open(path, "w") as f:
            f.write(text)
        with self.assertRaisesRegex(UnsupportedTraceError, "too large"):
            self.cloud.upload(path, strip_source=True)
        # The literals Python itself writes are kept as they are.
        report = make_report()
        report["traceEvents"][2]["args"] = {"value": float("nan"), "top": float("inf")}
        self.cloud.upload(self.write_report(report=report), strip_source=True)
        body = gzip.decompress(self.uploaded()[0]["body"])
        self.assertIn(b'"value":NaN,"top":Infinity', body)

    def test_share_without_a_link(self):
        path = self.write_report()
        trace_id = f"tr_{len(self.service.traces) + 1:016d}"
        item = dict(
            self.service.add_trace(99) and self.service.traces["tr_0000000000000099"]
        )
        item.update(id=trace_id, visibility="unlisted_link", shareUrl="javascript:x")
        del self.service.traces["tr_0000000000000099"]
        reply = (200, {"trace": item}, None)
        self.service.fail[f"PATCH /api/v1/traces/{trace_id}"] = reply
        code, out, err = self.cli("upload", path, "--share", "--scrub")
        self.assertEqual(code, 1)
        self.assertIn("It has a public link", err)
        self.assertNotIn("It is private", err)
        self.assertIn("/t/", out)

    def test_json_without_a_token(self):
        cloud.delete_token()
        a, b = self.write_report("a.json"), self.write_report("b.json")
        code, out, err = self.cli("upload", a, b, "--json")
        self.assertEqual(code, 1)
        self.assertIn("vizcloud auth login", err)
        self.assertEqual(
            [r["error"]["code"] for r in json.loads(out)],
            ["UNAUTHORIZED", "NotAttempted"],
        )
        cloud.save_token(RW_TOKEN)
        self.service.usage["traceCount"] = 25
        codes = [
            r["error"]["code"]
            for r in json.loads(self.cli("upload", a, b, "--json")[1])
        ]
        self.assertEqual(codes, ["LimitError", "NotAttempted"])
