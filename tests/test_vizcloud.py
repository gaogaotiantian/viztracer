# Licensed under the Apache License: http://www.apache.org/licenses/LICENSE-2.0
# For details: https://github.com/gaogaotiantian/viztracer/blob/master/NOTICE.txt

import base64
import getpass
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
from datetime import datetime, timezone
from unittest import mock

import viztracer
from viztracer.cloud import (
    APIError,
    AuthenticationError,
    DownloadError,
    LimitError,
    TransportError,
    UnsupportedTraceError,
    VizCloud,
    VizCloudError,
    client,
    delete_token,
    load_token,
    save_token,
    scrub_trace,
)
from viztracer.cloud.cli import cloud_main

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


def make_report(version="2.0.0", **extra):
    app = "/home/alice/proj/app.py"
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
        self.page_size = 50
        self.device_replies = []
        self.stalled = threading.Event()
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

            def reply(self, status, body=b"", headers=None):
                data = body if isinstance(body, bytes) else json.dumps(body).encode()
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
                if planned in ("truncated", "stalled"):
                    data = service.files[path[4:]]
                    self.send_response(200)
                    self.send_header("Content-Length", str(len(data)))
                    self.end_headers()
                    self.wfile.write(data[:30])
                    if planned == "stalled":
                        service.stalled.wait(30)
                    self.close_connection = True
                    return None
                if planned is not None:
                    return self.reply(*planned)
                if path.startswith("/dl/"):
                    return self.download(path[4:])
                route = path.removeprefix("/api/v1")
                auth = self.headers.get("Authorization")
                scopes = None
                if auth is not None:
                    scopes = service.tokens.get(auth.removeprefix("Bearer "))
                    if scopes is None:
                        return self.error(401, "UNAUTHORIZED")
                if route.startswith("/device/"):
                    return self.device(route, auth, json.loads(body))
                if route == "/me":
                    return self.me(scopes)
                if route.startswith("/share/") and self.command == "GET":
                    return self.share(route.removeprefix("/share/"))
                if scopes is None:
                    return self.error(401, "UNAUTHORIZED")
                write = self.command != "GET" and not route.endswith("/ticket")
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
                    return self.reply(200, {"downloadUrl": url})
                if m.group(2) == "/share/rotate":
                    trace["shareUrl"] = f"{service.url}/s/{'n' * 22}"
                    return self.reply(200, {"shareUrl": trace["shareUrl"]})
                if self.command == "GET":
                    return self.reply(200, {"trace": trace, "viewCount": None})
                if self.command == "DELETE":
                    del service.traces[trace["id"]]
                    return self.reply(204)
                if self.command == "PATCH":
                    change = json.loads(body)
                    if change.pop("extendExpiry", False):
                        trace["expiresAt"] += 1000
                    trace.update(change)
                    if trace["visibility"] == "unlisted_link":
                        trace["shareUrl"] = f"{service.url}/s/{SHARE_TOKEN}"
                    return self.reply(200, {"trace": trace})
                return self.error(404, "NOT_FOUND")

            do_GET = do_PUT = do_POST = do_PATCH = do_DELETE = handle_one

            def device(self, route, auth, body):
                if auth is not None:
                    return self.error(403, "FORBIDDEN")
                if route == "/device/code":
                    return self.reply(
                        200,
                        {
                            "deviceCode": "d" * 40,
                            "userCode": "ABCDEFGH",
                            "verificationUri": f"{service.url}/device",
                            "expiresIn": 600,
                            "interval": 5,
                        },
                    )
                reply = service.device_replies.pop(0)
                if reply == "RATE_LIMITED":
                    headers = {"Retry-After": "60"}
                    return self.error(429, reply, {"scope": "device:poll"}, headers)
                if reply == "disconnect":
                    return self.reply(502, b"bad gateway")
                if reply == "complete":
                    return self.reply(200, {"status": reply, "secret": RW_TOKEN})
                return self.reply(200, {"status": reply})

            def me(self, scopes):
                token = None
                user = None
                if scopes is not None:
                    user = {"name": "Alice", "email": "alice@example.com"}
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
                service.requests[-1]["meta"] = meta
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
                self.reply(201, {"trace": service.traces[trace_id]})

            def list(self, params):
                items = sorted(service.traces.values(), key=lambda t: -t["createdAt"])
                if "tag" in params:
                    items = [t for t in items if params["tag"] in t["tags"]]
                start = int(params.get("cursor", 0))
                size = min(int(params["limit"]), service.page_size)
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
                    if trace["shareUrl"] == f"{service.url}/s/{token}":
                        url = f"{service.url}/dl/{trace['id']}"
                        public = {"id": trace["id"], "title": "../../evil"}
                        return self.reply(200, {"trace": public, "downloadUrl": url})
                self.error(404, "NOT_FOUND")

            def download(self, trace_id):
                self.reply(200, service.files[trace_id])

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

    def uploaded(self):
        """The last upload: the request, its metadata and the report in it."""
        request = [r for r in self.service.requests if "meta" in r][-1]
        report = json.loads(gzip.decompress(request["body"]))
        return request, request["meta"], report

    def cli(self, *argv, stdin="", tty=False):
        """Run the command in this process with controlled streams."""
        out, err = io.StringIO(), io.StringIO()
        out.buffer = io.BytesIO()
        out.isatty = err.isatty = lambda: tty
        fake_in = io.StringIO(stdin)
        fake_in.isatty = lambda: tty
        with mock.patch.multiple(
            sys, stdin=fake_in, stdout=out, stderr=err, argv=["vizcloud", *argv]
        ):
            try:
                code = cloud_main()
            except SystemExit as e:  # argparse
                code = e.code
        self.last_bytes = out.buffer.getvalue()
        return code, out.getvalue(), err.getvalue()


class TestSignIn(CloudTestCase):
    def test_addresses(self):
        for url, expected in {
            "https://VizTracer.dev/": "https://viztracer.dev",
            "http://localhost:8787": "http://localhost:8787",
            "http://[::1]:80": "http://[::1]",
            "https://viztracer.dev:443": "https://viztracer.dev",
        }.items():
            self.assertEqual(VizCloud(False, url).url, expected)
        for url in (
            "http://viztracer.dev",
            "http://localhost.evil.com",
            "https://user:pw@viztracer.dev",
            "https://viztracer.dev/api",
            "https://viztracer.dev?x=1",
            "ftp://viztracer.dev",
            "https://viztracer.dev:port",
            "viztracer.dev",
        ):
            with self.subTest(url=url), self.assertRaises(ValueError):
                VizCloud(False, url)
        # A token that is passed in is not sent to VIZTRACER_URL.
        self.assertEqual(VizCloud(RW_TOKEN).url, "https://viztracer.dev")
        self.assertEqual(VizCloud(False).url, self.service.url)

    def test_token_lookup(self):
        self.assertFalse(delete_token())
        with self.assertRaisesRegex(AuthenticationError, "No access token"):
            VizCloud().get("tr_1")
        self.assertIsNone(VizCloud().me().token)
        with self.assertRaisesRegex(ValueError, "empty"):
            VizCloud("")
        path = save_token(RO_TOKEN)
        if sys.platform != "win32":
            self.assertEqual(stat.S_IMODE(os.stat(path).st_mode), 0o600)
        cloud = VizCloud()
        self.assertEqual((cloud.token, cloud.token_source), (RO_TOKEN, "file"))
        # A token saved for one site is never used for another.
        self.assertIsNone(VizCloud(url="https://viztracer.dev").token)
        with mock.patch.dict(os.environ, {"VIZTRACER_TOKEN": RW_TOKEN}):
            cloud = VizCloud()
            self.assertEqual(
                (cloud.token, cloud.token_source), (RW_TOKEN, "environment")
            )
            self.assertIsNone(VizCloud(False).token)
        save_token(RW_TOKEN, "https://viztracer.dev")
        self.assertTrue(delete_token())
        self.assertEqual(load_token("https://viztracer.dev"), RW_TOKEN)
        with self.assertRaises(ValueError) as caught:
            VizCloud("vt_pat_secret\nline")
        self.assertNotIn("secret", str(caught.exception))

        # A damaged file is reported, never overwritten.
        for content in ("{", "[]", '{"https://viztracer.dev": "token"}'):
            with open(path, "w") as f:
                f.write(content)
            for function in (load_token, delete_token, lambda: save_token(RW_TOKEN)):
                with self.assertRaisesRegex(VizCloudError, "damaged"):
                    function()
        with open(path) as f:
            self.assertEqual(f.read(), content)
        os.unlink(path)
        with mock.patch("os.replace", side_effect=PermissionError):
            with self.assertRaises(PermissionError):
                save_token(RW_TOKEN)
        self.assertEqual(os.listdir(os.path.dirname(path)), [])
        if sys.platform != "win32":
            # A file that is kept elsewhere stays there.
            target = os.path.join(self.tmp, "elsewhere.json")
            os.symlink(target, path)
            save_token(RW_TOKEN)
            self.assertTrue(os.path.islink(path))
            self.assertEqual(stat.S_IMODE(os.stat(target).st_mode), 0o600)

    def test_token_only_goes_to_its_origin(self):
        other = FakeService()
        self.addCleanup(other.close)
        self.service.fail["GET /api/v1/me"] = (
            302,
            b"",
            {"Location": f"{other.url}/api/v1/me"},
        )
        with self.assertRaisesRegex(TransportError, "HTTP 302"):
            self.cloud.me()
        self.assertEqual(other.requests, [])
        # Download addresses are fetched without the token.
        self.cloud.download(self.service.add_trace(), self.tmp)
        download = self.service.requests[-1]
        self.assertTrue(download["path"].startswith("/dl/"))
        self.assertNotIn("authorization", download["headers"])
        for request in self.service.requests:
            self.assertNotIn("origin", request["headers"])
            self.assertEqual(
                request["headers"]["user-agent"], f"viztracer/{viztracer.__version__}"
            )

    def test_device_login(self):
        self.service.device_replies = [
            "authorization_pending",
            "slow_down",
            "RATE_LIMITED",
            "disconnect",
            "complete",
        ]
        # Works while another token is in use, which is not sent.
        login = self.cloud.device_login(name="my laptop")
        self.assertEqual(login.user_code, "ABCD-EFGH")
        self.assertEqual(login.verification_url, f"{self.service.url}/device")
        with mock.patch("time.sleep") as sleep:
            self.assertEqual(login.wait(), RW_TOKEN)
        waits = [call.args[0] for call in sleep.call_args_list]
        self.assertEqual(waits, [5, 5, 10, 60, 10, 10])
        polls = [r for r in self.service.requests if r["path"].endswith("/token")]
        self.assertEqual(
            json.loads(polls[0]["body"]), {"deviceCode": "d" * 40, "name": "my laptop"}
        )
        self.assertIsNone(load_token())

        for reply, message in {
            "access_denied": "denied",
            "expired_token": "expired",
            "invalid_grant": "expired",
        }.items():
            self.service.device_replies = [reply]
            with mock.patch("time.sleep"), self.subTest(reply=reply):
                with self.assertRaisesRegex(AuthenticationError, message) as caught:
                    self.cloud.device_login().wait()
                self.assertEqual(caught.exception.status, None)
        # An error that waiting cannot fix, and a service that stays away.
        poll = "POST /api/v1/device/token"
        error = {"error": {"code": "QUOTA_EXCEEDED", "message": "10 tokens"}}
        self.service.fail[poll] = (403, error, None)
        with mock.patch("time.sleep"), self.assertRaisesRegex(APIError, "10 tokens"):
            self.cloud.device_login().wait()
        self.service.fail[poll] = (502, b"", None)
        login = self.cloud.device_login()
        login.expires_at = datetime.now(timezone.utc)
        with self.assertRaisesRegex(AuthenticationError, "expired"):
            login.wait()


class TestUpload(CloudTestCase):
    def test_upload(self):
        phases = []
        trace = self.cloud.upload(
            self.write_report(),
            description=" d ",
            tags=["ci, nightly", "ci"],
            progress=lambda phase, done, total: phases.append((phase, done, total)),
        )
        request, meta, report = self.uploaded()
        self.assertEqual(report, make_report())
        self.assertEqual(
            meta,
            {
                "title": "result",
                "description": "d",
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
        headers, body = request["headers"], request["body"]
        self.assertEqual(headers["content-type"], "application/gzip")
        self.assertEqual(headers["authorization"], f"Bearer {RW_TOKEN}")
        self.assertEqual(headers["x-trace-sha256"], hashlib.sha256(body).hexdigest())
        self.assertEqual(
            list(dict.fromkeys(phase for phase, _, _ in phases)),
            ["reading", "compressing", "uploading"],
        )
        self.assertEqual(phases[-1], ("uploading", len(body), len(body)))
        self.assertEqual(trace.view_url, f"{self.service.url}/t/{trace.id}")
        self.assertEqual((trace.tags, trace.share_url), (("ci", "nightly"), None))
        self.assertTrue(trace.has_source_code)
        self.assertEqual(trace.created_at.tzinfo, timezone.utc)

        # A gzipped report is sent as it is.
        path = self.write_report("again.json.gz")
        self.cloud.upload(path)
        request, meta, _ = self.uploaded()
        with open(path, "rb") as f:
            self.assertEqual(request["body"], f.read())
        self.assertEqual(meta["title"], "again")

    def test_scrubbed_upload(self):
        self.cloud.upload(self.write_report(), strip_source=True, anonymize_paths=True)
        request, meta, report = self.uploaded()
        self.assertEqual((meta["hasSourceCode"], meta["isScrubbed"]), (False, True))
        self.assertEqual(report, scrub_trace(make_report()))
        self.assertTrue(gzip.decompress(request["body"]).startswith(b'{"traceEvents"'))

    def test_unsupported_reports(self):
        reports = {
            "old": make_report(version="1.1.1"),
            "no version": {"traceEvents": [], "metadata": {}},
            "no metadata": {"traceEvents": []},
            "old layout": make_report(file_info={"files": {"/a.py": ["x", 1]}}),
            "no events": {"metadata": {"viztracer_version": "2.0.0"}},
            "strange source": {
                "traceEvents": [],
                "metadata": {"viztracer_version": "2.0.0", "viztracer_file_info": [1]},
            },
            "strange events": {**make_report(), "traceEvents": [1]},
            "strange time": {**make_report(), "traceEvents": [{"ts": "x"}]},
            "not an object": [1],
        }
        for name, report in reports.items():
            with self.subTest(name), self.assertRaises(UnsupportedTraceError):
                self.cloud.upload(self.write_report(report=report))
        for content in (
            b"{",
            b"\xff\xfe",
            b"\x1f\x8bnot gzip",
            gzip.compress(b"{}")[:-4],
            # Source code that the check for it would not see.
            json.dumps(make_report())
            .replace('"functions"', '"files": {}, "functions"')
            .encode(),
        ):
            path = self.write_report()
            with open(path, "wb") as f:
                f.write(content)
            with self.subTest(content), self.assertRaises(UnsupportedTraceError):
                self.cloud.upload(path)
        self.cloud.upload(self.write_report(version="10.0.0.dev1"))
        # Plugins can add such events.
        events = [{"ph": "M", "name": "process_name"}, {"ts": None}]
        events += [{"tid": n} for n in range(100_001)]
        path = self.write_report(report={**make_report(), "traceEvents": events})
        self.cloud.upload(path, anonymize_paths=True)
        self.assertEqual(self.uploaded()[1]["summary"]["threadCount"], 100_000)

    def test_invalid_fields(self):
        path = self.write_report()
        for fields in (
            {"title": " "},
            {"title": "x" * 121},
            {"title": "\U0001f600" * 61},  # An emoji counts as two.
            {"description": "x" * 501},
            {"tags": "ci"},
            {"tags": ["x" * 25]},
            {"tags": [str(n) for n in range(11)]},
        ):
            with self.subTest(fields=fields), self.assertRaises(ValueError):
                self.cloud.upload(path, **fields)
        self.assertEqual(self.service.requests, [])
        self.cloud.upload(path, title="\U0001f600" * 60)
        self.cloud.upload(self.write_report("x" + "\U0001f600" * 60 + ".json"))
        self.assertEqual(self.uploaded()[1]["title"], "x" + "\U0001f600" * 59)

    def test_account_limits(self):
        path = self.write_report()
        for name, usage in {
            "maxRawBytes": None,
            "maxCompressedBytes": None,
            "maxTotalBytes": "usedBytes",
            "maxStoredTraces": "traceCount",
            "maxUploadsPerDay": "dailyUploadsUsed",
        }.items():
            self.service.limits = dict(LIMITS)
            self.service.usage = dict.fromkeys(self.service.usage, 0)
            if usage is None:
                self.service.limits[name] = 10
            else:
                self.service.usage[usage] = LIMITS[name]
            with self.subTest(name), self.assertRaises(LimitError) as caught:
                self.cloud.upload(path)
            self.assertEqual(caught.exception.limit, name)
        with self.assertRaisesRegex(AuthenticationError, "read-only"):
            VizCloud(RO_TOKEN, self.service.url).upload(path)
        self.assertEqual(self.service.traces, {})

    def test_errors(self):
        path = self.write_report()
        error = {
            "code": "RATE_LIMITED",
            "message": "Too many requests",
            "details": {"scope": "upload"},
            "requestId": "req_1",
        }
        uploads = "PUT /api/v1/uploads"
        self.service.fail[uploads] = (429, {"error": error}, {"Retry-After": "60"})
        with self.assertRaises(APIError) as caught:
            self.cloud.upload(path)
        e = caught.exception
        self.assertEqual((e.code, e.status, e.message), ("RATE_LIMITED", 429, str(e)))
        self.assertEqual((e.request_id, e.retry_after), ("req_1", 60))
        self.assertEqual(e.details, {"scope": "upload"})
        with self.assertRaises(AuthenticationError):
            VizCloud("vt_pat_wrong", self.service.url).upload(path)
        with self.assertRaises(AuthenticationError):
            VizCloud(RO_TOKEN, self.service.url).delete(self.service.add_trace())

        for status, reply, unknown in (
            (502, b"bad gateway", True),
            (413, b"too large", False),
            (500, {"error": {"code": "INTERNAL_ERROR", "message": "?"}}, True),
            (201, {"trace": {"id": "tr_1"}}, True),
            (201, {}, True),
            (201, b"not json", True),
            (201, b"[]", True),
        ):
            self.service.fail[uploads] = (status, reply, None)
            with self.subTest(reply), self.assertRaises(TransportError) as caught:
                self.cloud.upload(path)
            self.assertIs(caught.exception.outcome_unknown, unknown)
        self.service.fail["GET /api/v1/traces/tr_1"] = (200, {"trace": {}}, None)
        with self.assertRaisesRegex(TransportError, "unusable reply"):
            self.cloud.get("tr_1")
        for route, call in {
            "GET /api/v1/me": self.cloud.me,
            "GET /api/v1/traces": lambda: list(self.cloud.list()),
            "POST /api/v1/traces/tr_1/ticket": lambda: self.cloud.download("tr_1"),
            "POST /api/v1/device/code": self.cloud.device_login,
        }.items():
            self.service.fail[route] = (200, {}, None)
            with self.assertRaisesRegex(TransportError, "unusable reply"):
                call()
        with self.assertRaisesRegex(TransportError, "Could not reach"):
            VizCloud(RW_TOKEN, "http://127.0.0.1:1").me()


class TestDownload(CloudTestCase):
    def setUp(self):
        super().setUp()
        self.trace_id = self.service.add_trace()
        self.data = self.service.files[self.trace_id]

    def output(self, name):
        return os.path.join(self.tmp, name)

    def read(self, path):
        with open(path, "rb") as f:
            return f.read()

    def test_outputs(self):
        path = self.cloud.download(self.trace_id, self.tmp)
        self.assertEqual(path, self.output(f"{self.trace_id}.json.gz"))
        self.assertEqual(self.read(path), self.data)
        with self.assertRaises(FileExistsError):
            self.cloud.download(self.trace_id, self.tmp)
        self.cloud.download(self.trace_id, self.tmp, overwrite=True)
        self.assertEqual(self.read(path), self.data)
        with open(self.output("new"), "w"):
            pass  # Permissions are those of any new file.
        self.assertEqual(os.stat(path).st_mode, os.stat(self.output("new")).st_mode)
        with self.assertRaisesRegex(ValueError, "not a regular file"):
            self.cloud.download(self.trace_id, os.devnull, overwrite=True)
        # A file that appears during the download is kept.
        path = self.output("late.json.gz")
        with self.assertRaises(FileExistsError):
            self.cloud.download(
                self.trace_id, path, progress=lambda *_: open(path, "w").close()
            )
        self.assertEqual(os.path.getsize(path), 0)

        path = self.cloud.download(self.trace_id, self.output("a.json"))
        self.assertEqual(json.loads(self.read(path)), make_report())
        path = self.cloud.download(self.trace_id, self.tmp, decompress=True)
        self.assertTrue(path.endswith(f"{self.trace_id}.json"))
        # A gzip file can have several members.
        self.service.files[self.trace_id] = gzip.compress(b"[1") + gzip.compress(b"]")
        sink = io.BytesIO()
        self.assertIsNone(self.cloud.download(self.trace_id, sink, decompress=True))
        self.assertEqual(sink.getvalue(), b"[1]")

    def test_targets(self):
        shared = self.cloud.update(self.trace_id, visibility="unlisted_link")
        anonymous = VizCloud(False)
        path = anonymous.download(f"{shared.share_url}?from=chat", self.tmp)
        self.assertEqual(os.path.basename(path), f"{self.trace_id}.json.gz")
        # The token is not sent for a public link.
        self.cloud.download(shared.share_url, io.BytesIO())
        self.assertNotIn("authorization", self.service.requests[-2]["headers"])
        self.cloud.download(f"{shared.view_url}/", io.BytesIO())
        for target in (
            "result.json",
            f"https://viztracer.dev/t/{self.trace_id}",
            f"{self.service.url}/x/{self.trace_id}",
            "../me",
        ):
            with self.subTest(target), self.assertRaises(ValueError):
                self.cloud.download(target, self.tmp)

    def test_failures_leave_no_file(self):
        ticket = f"POST /api/v1/traces/{self.trace_id}/ticket"
        file = f"GET /dl/{self.trace_id}"
        for expected, key, reply in (
            (DownloadError, file, (403, b"expired", None)),
            (DownloadError, file, (404, b"gone", None)),
            (DownloadError, file, (200, b"not gzip", None)),
            (DownloadError, file, (200, b"", None)),
            (DownloadError, file, (200, self.data[:-9] + b"damaged!!", None)),
            (
                TransportError,
                ticket,
                (200, {"downloadUrl": "file:///etc/passwd"}, None),
            ),
            (
                TransportError,
                ticket,
                (200, {"downloadUrl": "http://127.0.0.1:1"}, None),
            ),
        ):
            self.service.fail = {key: reply}
            with self.subTest(reply=reply), self.assertRaises(expected):
                self.cloud.download(self.trace_id, self.output("a.json"))
        self.service.fail = {file: "truncated"}
        for name in ("a.json", "a.json.gz"):
            with self.assertRaisesRegex(TransportError, "before the end"):
                self.cloud.download(self.trace_id, self.output(name))
        self.service.fail = {file: "stalled"}
        self.cloud = VizCloud(RW_TOKEN, self.service.url, timeout=0.5)
        with self.assertRaisesRegex(TransportError, "timed out"):
            self.cloud.download(self.trace_id, self.output("a.json"))
        self.service.stalled.set()
        self.assertEqual(os.listdir(self.tmp), [])

        # Nor does a failed download replace a file.
        path = self.write_report("a.json")
        self.service.fail = {file: "truncated"}
        with self.assertRaises(TransportError):
            self.cloud.download(self.trace_id, path, overwrite=True)
        self.assertEqual(json.loads(self.read(path)), make_report())
        self.assertEqual(os.listdir(self.tmp), ["a.json"])

    def test_size_limit(self):
        self.assertEqual(client.MAX_DOWNLOAD_BYTES, 512 * 1024 * 1024)
        limit = 1024 * 1024
        patcher = mock.patch.object(client, "MAX_DOWNLOAD_BYTES", limit)
        patcher.start()
        self.addCleanup(patcher.stop)
        kept = self.write_report("kept.json")

        def refused(name, **kwargs):
            path = self.output(name)
            with self.assertRaisesRegex(DownloadError, r"larger than 1\.0 MiB"):
                self.cloud.download(self.trace_id, path, **kwargs)
            self.assertEqual(os.listdir(self.tmp), ["kept.json"])

        # A file as large as the limit is still a trace.
        self.service.files[self.trace_id] = gzip.compress(bytes(limit))
        path = self.cloud.download(self.trace_id, self.output("full.json"))
        self.assertEqual(os.path.getsize(path), limit)
        os.remove(path)
        # One member that expands to far more than it takes to send.
        bomb = gzip.compress(bytes(64 * limit))
        self.assertLess(len(bomb), limit // 8)
        self.service.files[self.trace_id] = bomb
        refused("bomb.json")
        refused(f"{self.trace_id}.json.gz", decompress=True)
        refused("kept.json", overwrite=True)
        self.assertEqual(json.loads(self.read(kept)), make_report())
        # It is stored in less than the limit, so it is saved as it is.
        path = self.cloud.download(self.trace_id, self.output("bomb.json.gz"))
        self.assertEqual(self.read(path), bomb)
        os.remove(path)
        # A file object gets no more than the limit.
        sink = io.BytesIO()
        with self.assertRaises(DownloadError):
            self.cloud.download(self.trace_id, sink, decompress=True)
        self.assertEqual(sink.getvalue(), bytes(limit))
        # Members that are each small enough count together.
        member = gzip.compress(bytes(limit // 2))
        self.service.files[self.trace_id] = member * 2
        path = self.cloud.download(self.trace_id, self.output("two.json"))
        self.assertEqual(os.path.getsize(path), limit)
        os.remove(path)
        self.service.files[self.trace_id] = member * 2 + gzip.compress(b"x")
        refused("members.json")
        self.service.files[self.trace_id] = member * 64
        refused("members.json")
        # The file as stored has the same limit.
        self.service.files[self.trace_id] = gzip.compress(os.urandom(limit))
        refused("stored.json.gz")


class TestManage(CloudTestCase):
    def test_list(self):
        for n in range(1, 6):
            self.service.add_trace(n, tags=["odd"] if n % 2 else [])
        self.service.page_size = 2
        self.assertEqual([t.title[-1] for t in self.cloud.list()], list("54321"))
        self.assertEqual([t.title[-1] for t in self.cloud.list(limit=3)], list("543"))
        self.assertEqual(list(self.cloud.list(limit=0)), [])
        self.assertEqual(len(list(self.cloud.list(tag="odd"))), 3)
        list(self.cloud.list(query="a b", visibility="private", sort="size_desc"))
        params = self.service.requests[-1]["params"]
        self.assertEqual((params["q"], params["visibility"]), ("a+b", "private"))
        self.assertEqual((params["sort"], params["limit"]), ("size_desc", "50"))
        for arguments in ({"sort": "size"}, {"visibility": "public"}, {"limit": -1}):
            with self.assertRaises(ValueError):
                self.cloud.list(**arguments)

    def test_get_update_delete(self):
        trace_id = self.service.add_trace()
        trace = self.cloud.get(trace_id)
        self.assertEqual((trace.id, trace.raw["title"]), (trace_id, "trace 1"))
        with self.assertRaises(ValueError):
            self.cloud.rotate_share_link("../me")
        updated = self.cloud.update(
            trace_id,
            title=" New ",
            description="",
            tags=[],
            visibility="unlisted_link",
            extend_expiry=True,
        )
        self.assertEqual(updated.title, "New")
        self.assertGreater(updated.expires_at, trace.expires_at)
        self.assertEqual(
            self.cloud.rotate_share_link(trace_id), self.cloud.get(trace_id).share_url
        )
        self.assertNotEqual(updated.share_url, self.cloud.get(trace_id).share_url)
        for fields in ({}, {"visibility": "public"}):
            with self.assertRaises(ValueError):
                self.cloud.update(trace_id, **fields)
        self.assertIsNone(self.cloud.delete(trace_id))
        with self.assertRaises(APIError) as caught:
            self.cloud.get(trace_id)
        self.assertEqual(caught.exception.code, "NOT_FOUND")

    def test_me(self):
        account = self.cloud.me()
        self.assertEqual(account.user["name"], "Alice")
        self.assertEqual(account.limits, LIMITS)
        self.assertEqual(account.token.scopes, ("traces:read", "traces:write"))
        self.assertEqual(account.token.expires_at.year, 2027)


class TestScrub(unittest.TestCase):
    """The cases of the website's own scrubber, so both give the same result."""

    def scrub(self, paths, **kwargs):
        """Scrub a report with one function in each path; return the new paths."""
        names = [f"load ({path}:{i})" for i, path in enumerate(paths)]
        report = {
            "traceEvents": [{"ph": "X", "ts": 1, "name": name} for name in names],
            "metadata": {
                "viztracer_version": "2.0.0",
                "viztracer_file_info": {
                    "files": {path: [f"source {i}", 1] for i, path in enumerate(paths)},
                    "functions": {
                        n: [p, i] for i, (n, p) in enumerate(zip(names, paths))
                    },
                },
            },
        }
        before = json.dumps(report)
        out = scrub_trace(report, strip_source=False, **kwargs)
        self.assertEqual(json.dumps(report), before)  # The input is untouched.
        self.assertEqual(scrub_trace(out, strip_source=False), out)
        info = out["metadata"]["viztracer_file_info"]
        result = []
        for i, event in enumerate(out["traceEvents"]):
            # Every event still leads to its own source.
            path, line = info["functions"][event["name"]]
            self.assertEqual(event["name"], f"load ({path}:{line})")
            self.assertEqual(info["files"][path], [f"source {i}", 1])
            result.append(path)
        return result

    def test_paths(self):
        # Two unrelated files, so that there is no common project folder.
        apart = ["/tmp/gen.py", "D:\\tool\\run.py"]
        for path, expected in {
            "C:\\Users\\Alice\\code\\a.py": "~/code\\a.py",
            "c:/users/alice/a.py": "~/a.py",
            "C:\\Users\\Alice\\Python312\\Lib\\json\\decoder.py": (
                "<python>/json\\decoder.py"
            ),
            "C:\\Users\\Alice\\venv\\Lib\\site-packages\\six.py": (
                "<site-packages>/six.py"
            ),
            "/mnt/c/Users/Alice/a.py": "~/a.py",
            "/Users/alice/a.py": "~/a.py",
            "/root/a.py": "~/a.py",
            "\\\\server\\share\\dir\\a.py": "<share>/dir\\a.py",
            "\\\\wsl$\\Ubuntu\\home\\alice\\a.py": "~/a.py",
            "\\\\server\\Lib\\home\\alice\\a.py": "~/a.py",
            "//home/share/Users/alice/a.py": "~/a.py",
            "//root/alice/a.py": "<share>/a.py",
            "home/alice/a.py": "home/alice/a.py",
            "<frozen os>": "<frozen os>",
        }.items():
            with self.subTest(path=path):
                self.assertEqual(self.scrub([*apart, path]), [*apart, expected])

    def test_projects(self):
        for paths, expected in (
            # Libraries do not count; each one gets its own name.
            (
                [
                    "/home/alice/proj (copy)/app.py",
                    "/home/alice/proj (copy)/a (b)/util.py",
                    "/home/alice/venv-a/lib/python3.12/site-packages/lib/core.py",
                    "/home/alice/venv-b/lib/python3.12/site-packages/lib/core.py",
                    "/home/alice/.pyenv/versions/3.12.1/lib/python3.12/json/decoder.py",
                    "/usr/lib/python3.12/json/decoder.py",
                ],
                [
                    "<project>/app.py",
                    "<project>/a (b)/util.py",
                    "<site-packages>/lib/core.py",
                    "<site-packages-2>/lib/core.py",
                    "<python>/json/decoder.py",
                    "<python-2>/json/decoder.py",
                ],
            ),
            # A folder above the home folders must not expose the user names.
            (
                [
                    "/mnt/c/Users/Alice/a.py",
                    "/mnt/c/Users/Bob/a.py",
                    "/mnt/c/work/a.py",
                ],
                ["~/a.py", "~-2/a.py", "<project>/work/a.py"],
            ),
            # A name from an earlier scrub cannot clash with a new one.
            (
                ["/home/alice/proj/a.py", "<project>/a.py"],
                ["<project>/a.py", "<project-2>/a.py"],
            ),
            (["/a.py"], ["/a.py"]),
        ):
            with self.subTest(paths=paths):
                self.assertEqual(self.scrub(paths), expected)

    def test_names_and_source(self):
        report = make_report()
        report["traceEvents"] += [
            {
                "ph": "X",
                "name": "wrap (/home/bob/a (b)/a.py:1) (/usr/lib/python3.12/os.py:7)",
            },
            {"ph": "i", "name": "print - see (/home/bob/a.py:3)"},
            {
                "ph": "X",
                "name": "f (/home/bob/a.py:x)",
                "args": {"name": "/home/bob/k"},
            },
        ]
        out = scrub_trace(report)
        self.assertEqual(
            [event["name"] for event in out["traceEvents"][1:]],
            [
                "main (<project>/app.py:4)",
                "len",
                "wrap (~/a (b)/a.py:1) (<python>/os.py:7)",
                "print - see (/home/bob/a.py:3)",
                "f (/home/bob/a.py:x)",
            ],
        )
        # With --report_endpoint, this is the path of the script.
        self.assertEqual(out["traceEvents"][0]["args"], {"name": "<project>/app.py"})
        self.assertEqual(out["traceEvents"][-1]["args"], {"name": "/home/bob/k"})
        self.assertEqual(
            out["metadata"]["viztracer_file_info"],
            {
                "files": {},
                "functions": {"main (<project>/app.py:4)": ["<project>/app.py", 4]},
            },
        )
        out = scrub_trace(report, anonymize_paths=False)
        self.assertEqual(out["traceEvents"], report["traceEvents"])
        self.assertEqual(out["metadata"]["viztracer_file_info"]["files"], {})
        # An event without a name is not given one.
        nameless = {"ph": "M", "pid": 1, "args": {"name": "/home/bob/k"}}
        out = scrub_trace({**report, "traceEvents": [nameless]})
        self.assertEqual(out["traceEvents"], [nameless])


class TestCommand(CloudTestCase):
    def setUp(self):
        super().setUp()
        save_token(RW_TOKEN)

    def test_subprocess(self):
        self.template(["vizcloud", "--version"], expected_output_file=None)
        self.template(["vizcloud"], expected_output_file=None, expected_stdout="upload")
        self.template(
            ["vizcloud", "auth"], expected_output_file=None, expected_stdout="login"
        )
        self.template(
            ["vizcloud", "upload", self.write_report()],
            expected_output_file=None,
            expected_stdout=re.escape(f"{self.service.url}/t/tr_"),
        )

    def test_device_login(self):
        delete_token()
        self.service.device_replies = ["complete"] * 4
        with mock.patch("time.sleep"), mock.patch("webbrowser.open") as browser:
            code, out, err = self.cli("auth", "login", "--web", stdin="y\n", tty=True)
            self.assertEqual((code, out), (0, ""), err)
            browser.assert_called_once_with(f"{self.service.url}/device")
            self.assertIn(
                f"{self.service.url}/device and enter the code ABCD-EFGH", err
            )
            self.assertIn("Sign in as alice@example.com? (If not,", err)
            self.assertNotIn(RW_TOKEN, err)
            self.assertEqual(load_token(), RW_TOKEN)

            # Someone else approved it.
            delete_token()
            # Nothing is requested if the token could not be saved.
            denied = PermissionError(13, "Permission denied", "the file")
            with mock.patch("os.replace", side_effect=denied):
                n = len(self.service.requests)
                code, _, err = self.cli("auth", "login", tty=True)
                self.assertEqual((code, len(self.service.requests)), (1, n))
                self.assertEqual(err, "vizcloud: Permission denied: the file\n")
            code, _, err = self.cli("auth", "login", stdin="\n", tty=True)
            self.assertEqual((code, load_token()), (1, None))
            self.assertIn("not signed in", err)
            # The code is needed even with --quiet.
            code, _, err = self.cli("auth", "login", "-q")
            self.assertEqual((code, load_token()), (0, RW_TOKEN))
            self.assertIn("ABCD-EFGH", err)
            self.assertIn("alice@example.com", err)
            self.assertNotIn("saved", err)
            browser.assert_called_once()
            with mock.patch("time.sleep", side_effect=KeyboardInterrupt):
                self.assertEqual(self.cli("auth", "login")[0], 130)

    def test_token_login_status_logout(self):
        delete_token()
        code, _, err = self.cli("auth", "status")
        self.assertEqual(code, 1)
        self.assertIn("vizcloud auth login", err)
        with_token = ("auth", "login", "--with-token")
        # In CI, a secret that is not set.
        code, _, err = self.cli(*with_token, stdin="\n")
        self.assertEqual((code, load_token()), (2, None))
        self.assertIn("no access token was given", err)
        code, _, err = self.cli(*with_token, stdin="vt_pat_wrong\n")
        self.assertEqual((code, load_token()), (1, None))
        self.assertIn("UNAUTHORIZED happened", err)
        with mock.patch("getpass.getpass", return_value=RW_TOKEN):
            self.assertEqual(self.cli(*with_token, tty=True)[0], 0)
        self.assertEqual(load_token(), RW_TOKEN)
        with mock.patch("getpass.getpass", side_effect=getpass.GetPassWarning):
            self.assertEqual(self.cli(*with_token, tty=True)[0], 2)
        code, _, err = self.cli(*with_token, stdin=f"{RO_TOKEN}\n")
        self.assertEqual((code, load_token()), (0, RO_TOKEN))
        self.assertRegex(err, "alice@example.com\n.*read only, expires 2027")

        code, out, _ = self.cli("auth", "status")
        self.assertEqual(code, 0)
        self.assertRegex(out, "Traces: +0 of 25\nStorage: 0 bytes of 500.0 MiB")
        out = json.loads(self.cli("auth", "status", "--json")[1])
        self.assertEqual((out["tokenSource"], out["user"]["name"]), ("file", "Alice"))
        with mock.patch.dict(os.environ, {"VIZTRACER_TOKEN": RW_TOKEN}):
            self.assertIn("is used", self.cli(*with_token, stdin=RO_TOKEN)[2])
            code, _, err = self.cli("auth", "logout")
        self.assertEqual((code, load_token()), (0, None))
        self.assertIn("still used", err)
        self.assertIn("no saved token", self.cli("auth", "logout")[2])

    def test_upload(self):
        good = self.write_report()
        old = self.write_report("old.json", version="1.0.0")
        code, out, err = self.cli("upload", old, f"{good}.missing", good, "--scrub")
        self.assertEqual(code, 1)
        self.assertRegex(out, rf"\A{re.escape(self.service.url)}/t/tr_\d+\n\Z")
        self.assertIn("old.json: Only reports from VizTracer 2.0.0", err)
        self.assertIn(".missing: No such file or directory\n", err)
        self.assertTrue(self.uploaded()[1]["isScrubbed"])

        # An error from the service would repeat, so it ends the batch.
        self.service.fail["PUT /api/v1/uploads"] = (502, b"", None)
        code, out, err = self.cli("upload", old, good, good, "--json")
        self.assertEqual(code, 1)
        self.assertEqual(
            [result["error"]["code"] for result in json.loads(out)],
            ["UnsupportedTraceError", "TransportError", "NotAttempted"],
        )
        self.assertIn("may still have been stored", err)
        self.service.fail.clear()

        # What was uploaded before Ctrl-C is not lost.
        upload = VizCloud.upload
        with mock.patch.object(VizCloud, "upload", autospec=True) as interrupted:
            interrupted.side_effect = [upload(self.cloud, good), KeyboardInterrupt]
            code, out, err = self.cli("upload", good, good, good, "--json")
        self.assertEqual(code, 130)
        results = json.loads(out)
        self.assertEqual([result["ok"] for result in results], [True, False, False])
        self.assertEqual(results[1]["error"]["code"], "Interrupted")
        self.assertIn("vizcloud list", err)

        with mock.patch("webbrowser.open") as browser:
            code, out, err = self.cli("upload", good, "-t", "T", "--web", tty=True)
        browser.assert_called_once_with(out.strip())
        self.assertEqual(self.uploaded()[1]["title"], "T")
        self.assertIn("Uploading... ", err)
        self.assertEqual(self.cli("upload", good, good, "-t", "T")[0], 2)
        self.assertEqual(self.cli("upload", good, "--tag", "x" * 25)[0], 2)
        self.assertEqual(self.cli("upload")[0], 2)

    def test_share(self):
        path = self.write_report()
        share = ("upload", path, "--share")
        link = f"{self.service.url}/s/{SHARE_TOKEN}\n"
        self.assertEqual(self.cli(*share, "--yes")[:2], (0, link))
        self.assertEqual(self.cli(*share, "--strip-source")[:2], (0, link))
        self.assertEqual(self.cli(*share, stdin="y\n", tty=True)[:2], (0, link))
        # Source code is not shared without a yes.
        code, out, err = self.cli(*share, stdin="\n", tty=True)
        self.assertEqual(code, 0)
        self.assertIn("/t/", out)
        code, out, err = self.cli(*share, "--json")
        self.assertEqual(code, 1)
        self.assertIn("--yes", err)
        self.assertNotIn("Anyone with the link", err)
        (result,) = json.loads(out)
        self.assertEqual((result["ok"], result["shareUrl"]), (True, None))
        self.assertEqual(result["shareError"]["code"], "NotConfirmed")

        n = len(self.service.traces) + 1
        self.service.fail[f"PATCH /api/v1/traces/tr_{n:016d}"] = (502, b"", None)
        code, out, err = self.cli(*share, "--yes")
        self.assertEqual(code, 1)
        self.assertIn("/t/", out)
        self.assertIn("sharing it failed", err)

    def test_download(self):
        trace_id = self.service.add_trace()
        path = os.path.join(self.tmp, "a.json")
        download = ("download", trace_id, "-o")
        self.assertEqual(self.cli(*download, path)[:2], (0, f"{path}\n"))
        code, _, err = self.cli(*download, path)
        self.assertEqual(code, 1)
        self.assertIn("--force", err)
        self.assertEqual(self.cli(*download, path, "--force")[0], 0)
        code, out, _ = self.cli(*download, "-", "--decompress")
        self.assertEqual((code, out), (0, ""))
        self.assertEqual(json.loads(self.last_bytes), make_report())
        self.assertEqual(self.cli(*download, "-", tty=True)[0], 2)
        # A share link works without a usable token.
        link = self.cloud.update(trace_id, visibility="unlisted_link").share_url
        with mock.patch.dict(os.environ, {"VIZTRACER_TOKEN": "a b"}):
            self.assertEqual(self.cli("download", link, "-o", path, "-f")[0], 0)
            self.assertEqual(self.cli("download", trace_id)[0], 2)
        with mock.patch.dict(os.environ, {"VIZTRACER_TOKEN": "vt_pat_wrong"}):
            self.assertIn("Check the VIZTRACER_TOKEN", self.cli("list")[2])
        code, _, err = self.cli(*download, os.path.join(self.tmp, "no", "a.json"))
        self.assertEqual(code, 1)
        self.assertRegex(err, r"The folder .*no does not exist\.\n")
        code, _, err = self.cli("download", "tr_0000000000000009")
        self.assertEqual(code, 1)
        self.assertIn("(request id: req_1)", err)
        # A file that expands past the limit is refused and not kept.
        self.service.files[trace_id] = gzip.compress(bytes(2 * 1024 * 1024))
        with mock.patch.object(client, "MAX_DOWNLOAD_BYTES", 1024 * 1024):
            code, out, err = self.cli(*download, path, "--force")
        self.assertEqual((code, out), (1, ""))
        self.assertIn("the trace is larger than 1.0 MiB", err)
        with open(path, "rb") as f:
            self.assertEqual(json.load(f), make_report())
        self.assertEqual(sorted(os.listdir(self.tmp)), ["a.json", "config"])

    def test_list(self):
        self.assertEqual(self.cli("list"), (0, "", "No traces found.\n"))
        self.assertEqual(self.cli("list", "-q"), (0, "", ""))
        self.assertEqual(self.cli("list", "--limit", "0")[0], 2)
        self.assertEqual(self.cli("list", "--limit", "25", "--all")[0], 2)
        title = "tab\there \x1b[31m" + "x" * 40
        self.service.add_trace(1, title=title, tags=["a", "b\nc"])
        self.service.add_trace(2)
        code, out, err = self.cli("ls")
        self.assertEqual((code, err), (0, ""))
        rows = [line.split("\t") for line in out.splitlines()]
        self.assertEqual(rows[0][:3], ["tr_0000000000000002", "trace 2", "2048"])
        self.assertEqual(rows[1][4:], ["private", "a,b c"])
        code, out, err = self.cli("list", "--limit", "1", "--json")
        self.assertEqual([t["title"] for t in json.loads(out)], ["trace 2"])
        self.assertIn("Showing the first 1", err)
        code, out, _ = self.cli("list", "--all", tty=True)
        self.assertRegex(out, "ID +TITLE +SIZE .*\ntr_0+2 +trace 2 +2.0 KiB ")
        self.assertNotIn("\x1b", out)
        self.assertEqual(len(out.splitlines()), 3)
        self.assertIn("a, b c\n", out)
        self.assertNotIn("\x1b", self.cli("list")[1])
        if sys.platform != "win32":  # vizcloud list | head
            reader, writer = os.pipe()
            os.close(reader)
            with open(writer, "w") as stdout:
                with mock.patch.multiple(sys, stdout=stdout, argv=["vizcloud", "ls"]):
                    self.assertEqual(cloud_main(), 1)
        self.assertIn("…", out)

        error = {"code": "RATE_LIMITED", "message": "Too many requests"}
        limited = (429, {"error": error}, {"Retry-After": "60"})
        self.service.fail["GET /api/v1/traces"] = limited
        code, _, err = self.cli("list")
        self.assertEqual(code, 1)
        self.assertIn("Too many requests\nTry again in 60 seconds.", err)


if __name__ == "__main__":
    unittest.main()
