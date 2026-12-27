# AGENTS.md

**Core is maintainer-owned.** `src/`, `tests/`, `pyproject.toml`, packaging,
docs, and the other CI workflows are reviewed by the maintainer. Do not edit
them as part of skill work. If a skill needs a core change, write it as a
maintainer task in your reply or in an issue.

**`skills/` is AI-assisted.** Changes there may be drafted by an agent and
need maintainer review before merge. The skill and its tests must use only
public interfaces: the `viztracer`, `vizviewer` and `vizquery` command lines,
VizTracer's documented Python API, and the trace JSON format. Never use
internal modules or point at the package's files (for example `web_dist`).

**Removability.** Deleting `skills/` must not change the build, install, or
core tests. Only `.github/workflows/skills.yml` and this file may refer to
`skills/`.

**Running skill tests.** Build viztracer from the checkout into a scratch venv,
then `python -m pytest skills/tests -q`. Keep venvs and traces outside the
repository. Use a released CPython 3.11 or later (never 3.15.0a1). Lint with
`ruff check skills && ruff format --check skills`.

**No HTML.** Records are `.json` or `.json.gz`; the skill never recommends
`-o *.html`, which the CLI rejects.
