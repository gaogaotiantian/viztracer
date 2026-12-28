# VizTracer skills

Agent Skills for coding agents, following the open Agent Skills standard
(agentskills.io). Users install the skill with:

```sh
npx skills add gaogaotiantian/viztracer
```

The skills CLI (vercel-labs/skills) finds `skills/<name>/SKILL.md` and copies
only that directory. So `skills/viztracer/` is the only installed directory;
everything else here is for contributors.

## Layout

```
skills/
  README.md             this guide (not installed)
  viztracer/            the installed skill
    SKILL.md            how to use VizTracer, when to trace, golden rules, reporting
    workflows/          confirm.md (check one theory), debug.md (what happened),
                        profile.md (why slow), compare.md (before/after),
                        share.md (record elsewhere, show a run)
    references/         recording, overhead, trace model, querying, SQL cookbook, timeline
    scripts/            ready-to-run SQL (overview, self/total time, call counts,
                        threads, timeline waits/instants/gaps)
    LICENSE.txt         Apache-2.0
    NOTICE.md           Perfetto attribution, pinned upstream commit, adapted files
  tests/                not installed; pytest suite and known-answer workloads
    conftest.py         fixtures (viztracer and vizquery must be installed)
    support.py          shared paths and helpers
    workloads/          programs with known answers (hotspot, recursion, asyncio, ...)
    test_skill_format.py  frontmatter, size, license, link checks
    test_boundary.py      public-interface rule and removability of skills/
    test_scripts.py       scripts and SQL blocks run through vizquery; known answers
```

## Boundary rules

- The skill and the test workloads use only public interfaces: the
  `viztracer`, `vizviewer` and `vizquery` command lines, VizTracer's documented
  Python API (`from viztracer import ...`), and the trace JSON format. They
  never import internal modules (`viztracer.<module>`), never read the
  package's files, and never document a flag that the CLIs do not list.
  `test_boundary.py` enforces these.
- Nothing outside `skills/` depends on `skills/`, except
  `.github/workflows/skills.yml` and `AGENTS.md`. Deleting `skills/` must not
  change the build, the install, or the core tests.
- Only one `SKILL.md` may exist under `skills/`.
- Test files live under `skills/tests/` and are never installed with the skill.
- If the skill needs a change in core, list it as a maintainer task. Do not
  edit `src/`, `tests/`, or packaging from here.

## Running the tests

Build viztracer from this checkout into a virtual environment, then run pytest
from the repository root:

```sh
uv venv /tmp/skills-venv
uv pip install --python /tmp/skills-venv/bin/python . pytest pyyaml
/tmp/skills-venv/bin/python -m pytest skills/tests -q
```

Use a scratch directory outside the repository for venvs and traces. The tests
create their own traces in temporary directories.

Lint with the repository's ruff settings:

```sh
ruff check skills && ruff format --check skills
```

The tests need the `viztracer` and `vizquery` commands on PATH (or next to
the Python running pytest). They fail, rather than skip, when either is missing.
The trace processor binary that `vizquery` uses is downloaded on first use; that
needs network access and `curl`.

## Adding to the skill

- A new SQL script goes in `skills/viztracer/scripts/`. `test_scripts.py` runs
  every script on every known workload. Add an expected-answer test when the
  script's output matters.
- A new ```` ```sql ```` block in a reference is run automatically against three
  workloads. Keep each block runnable as written.
- A new workload goes in `skills/tests/workloads/` and must state its known
  answers in its docstring.
- Keep `SKILL.md` under 500 lines. Put detail in `references/`.

## Evals

Agent evals (does an agent pick the skill and reach the right answer on a
fixed workload?) are not written yet. They will live under `skills/tests/` too.

## Attribution

`viztracer/NOTICE.md` lists the Perfetto material this skill adapts, with the
pinned upstream commit. Keep the attribution comments in adapted files when
you edit them.
