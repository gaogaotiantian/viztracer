# Licensed under the Apache License: http://www.apache.org/licenses/LICENSE-2.0
# For details: https://github.com/gaogaotiantian/viztracer/blob/master/NOTICE.txt

import re
from collections.abc import Iterable


class PathAnonymizer:
    """Replace the identifying root of a path with a name such as <project>/.

    These are the rules of the website's uploader (`packages/scrubber` in the
    viztracer.dev repository); change them together.

    The mapping stays one-to-one, because the viewer finds the source of a
    function through these paths: each distinct root gets its own name,
    numbered by first appearance (<python>/, <python-2>/, ...).
    """

    ABSOLUTE = re.compile(r"/|\\\\|[A-Za-z]:[\\/]")
    PACKAGES = re.compile(r".*?[\\/](?:site|dist)-packages[\\/]", re.S)
    STDLIB = re.compile(
        r".*?[\\/](?:lib(?:64)?[\\/](?:python|pypy)[0-9][^\\/]*|Lib)[\\/]", re.S
    )
    # /home/X/, /Users/X/, /root/, C:\Users\X\, the same drive seen from WSL,
    # and homes on a network share.
    HOME = re.compile(
        r"(?:/var)?/(?:home|Users)/+[^/]+/|/root/"
        r"|(?:[A-Z]:|/(?:mnt/|cygdrive/)?[A-Z]"
        r"|[\\/]{2}(?:\?[\\/]UNC[\\/])?[^\\/]+(?:[\\/][^\\/]+)?)"
        r"[\\/]+(?:home|Users)[\\/]+[^\\/]+[\\/]",
        re.I | re.A,
    )
    SHARE = re.compile(r"[\\/]{2}(?:\?[\\/]UNC[\\/])?[^\\/]+[\\/][^\\/]+[\\/]", re.I)
    # The names given here, in a report that is scrubbed again.
    PLACEHOLDER = re.compile(
        r"(?:<(?P<kind>project|site-packages|python|share)(?:-[0-9]+)?>|~(?:-[0-9]+)?)/"
    )
    # `func (path:line)`. Function names and folders can contain "(" too.
    NAME = re.compile(r"(?!print - |logging - )(.*)(:[0-9]+\))", re.S)
    PATH_START = re.compile(
        rf"\((?={ABSOLUTE.pattern}|{PLACEHOLDER.pattern.replace('?P<kind>', '?:')})"
    )

    def __init__(self, names: Iterable[str], paths: Iterable[str]) -> None:
        """`names` and `paths` are all those in the report."""
        self._roots: dict[str, str] = {}
        self._counts: dict[str, int] = {}
        self._names: dict[str, str] = {}
        in_names = (self._split_name(name)[1][-1:] for name in names)
        self._project = self._find_project(
            {*paths, *(p for ps in in_names for p in ps)}
        )
        if self._project:
            self._replace(self._project, "project", len(self._project))

    def rewrite(self, path: str) -> str:
        if m := self.PLACEHOLDER.match(path):
            return self._replace(path, m["kind"] or "~", m.end())
        if not self.ABSOLUTE.match(path):
            return path
        home, share, packages, stdlib = (
            m.end() if (m := pattern.match(path)) else 0
            for pattern in (self.HOME, self.SHARE, self.PACKAGES, self.STDLIB)
        )
        project = len(self._project) if path.startswith(self._project) else 0
        # Any other root has to cover the home folder or share: a project at
        # /mnt/c/Users/ would leave the user name behind.
        required = max(home, share, 1)
        for kind, length in (
            ("project", project),
            ("site-packages", packages),
            ("python", stdlib),
        ):
            if length >= required:
                return self._replace(path, kind, length)
        if home:
            return self._replace(path, "~", home)
        return self._replace(path, "share", share) if share else path

    def rewrite_name(self, name: str) -> str:
        """Rewrite the paths in `func (path:line)`; other names stay as is."""
        result = self._names.get(name)
        if result is None:
            func, paths, line = self._split_name(name)
            result = func + "".join(f"({self.rewrite(p)}" for p in paths) + line
            self._names[name] = result
        return result

    def _split_name(self, name: str) -> tuple[str, list[str], str]:
        m = self.NAME.fullmatch(name)
        if m is None:
            return name, [], ""
        func, *paths = self.PATH_START.split(m[1])
        return func, paths, m[2]

    def _find_project(self, paths: set[str]) -> str:
        """The folder that all of the user's own files share, or ""."""
        own = [
            path
            for path in paths
            if self.ABSOLUTE.match(path)
            and not self.PACKAGES.match(path)
            and not self.STDLIB.match(path)
        ]
        # What the first and last in sorted order share, all of them share.
        common = ""
        for a, b in zip(min(own, default=""), max(own, default="")):
            if a != b:
                break
            common += a
        common = common[: max(common.rfind("/"), common.rfind("\\")) + 1]
        # "/" or a single top-level folder is not a project.
        return common if len(re.findall(r"[^\\/]+", common)) >= 2 else ""

    def _replace(self, path: str, kind: str, root_length: int) -> str:
        root = path[:root_length]
        if root not in self._roots:
            n = self._counts[kind] = self._counts.get(kind, 0) + 1
            label = kind if n == 1 else f"{kind}-{n}"
            self._roots[root] = f"{label}/" if kind == "~" else f"<{label}>/"
        return self._roots[root] + path[root_length:]
