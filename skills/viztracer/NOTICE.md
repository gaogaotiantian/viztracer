# Notices

This skill (`skills/viztracer/`) is licensed under the Apache License 2.0; see
[LICENSE.txt](LICENSE.txt).

## Perfetto

Parts of this skill are adapted from the Perfetto Agent Skill, `perfetto`,
published by the Perfetto project (google/perfetto) under the Apache License
2.0.

- Upstream: <https://github.com/google/perfetto>, path `ai/skills/perfetto/`
- Pinned commit: `c08bce1177386ac10290c1715df522d2528f3000`
- The trace processor binary is not redistributed by this skill. `vizquery`
  downloads it from Perfetto's prebuilt store at first use.

### Adapted files

| Upstream file (at the pinned commit) | Local file | Nature of the change |
| --- | --- | --- |
| `infra-references/querying.md` | `references/querying.md` | Rewritten for VizTracer traces: schema discovery and rules of thumb kept in substance; the standard-library module list, Android/GPU examples, and PerfettoSQL packaging advice removed; VizTracer slice shapes, `dur = -1`, `utid`/`upid` joins, and `ancestor_slice` patterns added. |
| `environment-references/cli.md` (session and query parts) | `references/querying.md` | Rewritten for `vizquery` (passthrough, `--format csv --no-agent`, `server unix --daemonize`, `--remote`, `server kill`, 30-minute idle timeout). Multi-trace and recording sections removed; the binary download note added. |
| `SKILL-template.md` and the generated `SKILL.md` "Reporting" section (ai-agents branch, `plugins/perfetto/skills/perfetto/SKILL.md`) | `SKILL.md` "Reporting" | Reused the principle of answering with trace numbers and the query that produced them, and separating measured facts from theories. Expanded to a VizTracer report structure. |

Not included from upstream: Android, GPU, and recording-config material,
the upstream skill generator, and the bundled `trace_processor` wrapper (the
user installs `vizquery` from `viztracer`).

Each adapted file keeps an attribution comment at the top.
