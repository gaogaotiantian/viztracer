"""The skill consumes only public interfaces, and the rest of the repo never needs skills/."""

import re
import subprocess
from pathlib import Path

import pytest
from support import REPO, SKILL_DIR, SKILLS, VIZQUERY_FLAGS

# Text files of the installed skill. LICENSE.txt is the upstream license text.
SKILL_TEXT = [
    path
    for root in (SKILL_DIR, SKILLS / "tests" / "workloads")
    for path in root.rglob("*")
    if path.is_file()
    and path.name != "LICENSE.txt"
    and path.suffix in {".md", ".sql", ".py", ".sh"}
]
FORBIDDEN = {
    r"^\s*(import|from)\s+viztracer\.": "imports an internal module; use the public API",
    r"web_dist": "reaches into the package's web assets",
    r"site-packages": "hard-codes an install path",
    r"src/viztracer": "points into the source tree",
}
# viztracer.__all__: the documented Python API
PUBLIC_API = {
    "VizTracer",
    "get_tracer",
    "ignore_function",
    "log_only",
    "log_sparse",
    "trace_and_save",
}
DOCUMENTED_NON_VIZTRACER_FLAGS = {"--from"}  # uvx, documented in the setup check


def test_skill_text_never_imports_or_reaches_into_viztracer():
    problems = []
    for path in SKILL_TEXT:
        text = path.read_text(encoding="utf-8")
        for pattern, reason in FORBIDDEN.items():
            for match in re.finditer(pattern, text, re.M):
                line = text[: match.start()].count("\n") + 1
                problems.append(f"{path.relative_to(SKILLS)}:{line}: {reason}")
        for match in re.finditer(r"^\s*from\s+viztracer\s+import\s+(.+)$", text, re.M):
            names = {name.strip(" ()") for name in match.group(1).split(",")}
            if names - PUBLIC_API:
                line = text[: match.start()].count("\n") + 1
                problems.append(
                    f"{path.relative_to(SKILLS)}:{line}: imports {sorted(names - PUBLIC_API)},"
                    " which is not the public API"
                )
    assert not problems, "\n".join(problems)


def test_documented_flags_exist(viztracer):
    """Every --flag the skill documents is a real viztracer, vizcloud or vizquery flag."""
    vizcloud = str(Path(viztracer).with_name("vizcloud"))
    help_text = ""
    for cmd in ([viztracer], [vizcloud, "upload"], [vizcloud, "download"]):
        help_text += subprocess.run(
            [*cmd, "--help"], capture_output=True, text=True, check=True
        ).stdout
    known = set(re.findall(r"--[a-zA-Z][\w-]*", help_text)) | VIZQUERY_FLAGS
    documented = set()
    for path in SKILL_TEXT:
        if path.suffix == ".md":
            text = path.read_text(encoding="utf-8")
            documented |= set(re.findall(r"(?<![\w-])(--[a-zA-Z][\w-]*)", text))
    unknown = sorted(documented - known - DOCUMENTED_NON_VIZTRACER_FLAGS)
    assert not unknown, f"skill documents flags that no CLI lists: {unknown}"


def test_removing_skills_leaves_the_build_untouched():
    """No file outside skills/ mentions the skill, except the CI workflow and AGENTS.md."""
    allowed = {REPO / ".github" / "workflows" / "skills.yml", REPO / "AGENTS.md"}
    listing = subprocess.run(
        [
            "git",
            "-C",
            str(REPO),
            "ls-files",
            "--cached",
            "--others",
            "--exclude-standard",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    if listing.returncode != 0:
        pytest.skip("not a git checkout")
    tracked = listing.stdout.split()
    offenders = []
    for name in tracked:
        path = REPO / name
        if name.startswith("skills/") or path in allowed or not path.is_file():
            continue
        if (
            path.suffix
            in {".md", ".py", ".toml", ".yml", ".yaml", ".cfg", ".in", ".txt", ".ini"}
            or path.name == "Makefile"
        ):
            text = path.read_text(encoding="utf-8", errors="ignore")
            if re.search(r"\bskills/", text):
                offenders.append(name)
    assert not offenders, f"files outside skills/ reference it: {offenders}"
