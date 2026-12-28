# Workflow: verify a change (before and after)

Use this after a fix, or to compare two versions of a program. The answer is
the uninstrumented timing. The traces explain where any difference came from.
Do not claim an improvement from a trace alone.

## 1. Fix the workload and the environment

Use the exact command and input from the profile workflow. Run both versions
on the same machine, under the same load, with the same Python. Note the
interpreter version and any environment variables that change behavior.

## 2. Uninstrumented timing (primary evidence)

Run each version at least three times, alternating (before, after, before,
after, ...) so drift affects both sides equally:

```sh
for i in 1 2 3; do
  /usr/bin/time -p <command-before>   # read "real" (wall seconds)
  /usr/bin/time -p <command-after>
done
```

Report the median and the range for each. A difference smaller than the
spread is not a result. Say "no measurable change" in that case.

## 3. Trace both versions

Record both with the same options, into separate files:

```sh
WORK=$(mktemp -d /tmp/viztracer-compare-XXXX)
viztracer --quiet -o "$WORK/before.json" -- <script-before> <args>
viztracer --quiet -o "$WORK/after.json"  -- <script-after> <args>
```

Run [overview.sql](../scripts/overview.sql) on both. A trace with overflow or
open calls cannot be compared fairly; record it again with a narrower filter.

## 4. Explain the difference with two sessions

```sh
vizquery server unix --name "vt-before-$$" --daemonize "$WORK/before.json"
vizquery server unix --name "vt-after-$$"  --daemonize "$WORK/after.json"
```

Run the same scripts on both sessions, one at a time:

```sh
vizquery query --remote "vt-before-$$" --format csv --no-agent -f "$SKILL/scripts/top_self_time.sql"
vizquery query --remote "vt-after-$$"  --format csv --no-agent -f "$SKILL/scripts/top_self_time.sql"
```

Match functions by **qualname**, the part before ` (`, not by the full name.
Editing code shifts line numbers, so `file:line` changes even when the function
is the same. Check the call counts too: a function that was called 5,000 times
and now is called 50 times explains a different story than one whose duration
changed. A change that removes calls also removes their hook cost, so the trace
diff overstates the gain; the size of the gain comes from step 2
([overhead.md](../references/overhead.md#decision-guide)).

Kill both sessions when you finish:

```sh
vizquery server kill "vt-before-$$"
vizquery server kill "vt-after-$$"
```

## 5. Check for regressions elsewhere

A fix can move time rather than remove it. Compare the top ten self-time entries
of both traces. If a new function is at the top after the change, look at it
the same way as in the profile workflow.

## 6. Correctness

Run the project's own tests on the changed version, using the project's
documented command. Do not weaken or skip tests to get a result. If a test
fails, report the failure; do not present the change as verified.

## 7. Report

Give the user, in this order:

1. The uninstrumented before/after numbers (median and range, N runs each).
2. The trace evidence: the functions whose self time or call count changed, with
   the query output.
3. The test result.
4. What the numbers do not show (for example, a different input size, or a
   different machine).

Keep `before.json` and `after.json` with the commands that made them, so the
user or a reviewer can re-run the queries or open the traces in `vizviewer`
([share.md](share.md#3-show-a-run-or-prove-a-fix)).
