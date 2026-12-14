# multiCMD 1.83: the row as it stood, and how it was built

The progress file's 1.83 row, moved here when 1.83 was released (2026-12-14). Open work is in docs/progress.md.

## The row
- **What the exit shows last** (deferred (1.83) from 1.82's final review: docs/limitations.md's entries "A later `atexit` handler's commands can abort the exit" and "The exit's last output line in two corners"): commands a program's own `atexit` handler running after multiCMD's asks for, and does not wait for, could still abort the exit; a command whose closing line was not yet written as the exit began could leave stdout without a final newline; an empty line could follow the program's own last line when a command was still being read. Planned: one design check on the part these share. From: deferrals, not asked.

## Design check (dc183, 2026-12-14)
- One rule: once the exit hook has run, a thread other than the main one shows a command only for a call the main thread made since then and is still waiting in. A call at exit not waited for runs quiet; a waited call at exit ends by shutting the display again; once shut, a write with no task from another thread is dropped. A command's closing lines are written before it leaves the registry the exit reads. No later hook exists (a handler registered from a running handler never runs), so the call itself is the last place to end the writes.
- Prototype: none of 360 exits aborted across five shapes where 1.82 aborted 13 to 33 of 40 each (no pause or slow reader is needed); the forced closing-line window ended with a newline in all 80.
- The empty line after the program's own last line cannot go without changing the display's line format: a question, decided as a known limitation (chief's decision C735).

## Build, review, fix round, re-reads
- Build b183 (feat/183 acb0e93): the waited path as `_run_waited` and `_end_call_at_exit` under one `try`/`finally`; tests for the five shapes run side by side, counts sized from 1.82's failure rates; the slow-stdout test sizes its pipe before the program writes (the EL7 race of 1.82's gate). Found on the Mac's Python 3.9.6: a later handler that starts a command without waiting and returns at once dies of SIGSEGV in about 8% of exits, 1.82 the same (a known limitation, chief's decision C734).
- Final review fr183 (the main review: release after one docs fix; four second opinions on slices and one on the whole diff): the closing-line pair written as two calls (1.82 the same); the main session's triage also asked to show an executor's dry-run line at exit again, which the fix round measured wrong (showing it aborted 113 to 132 of 300 exits; 1.82 105), so the code stayed quiet and the texts say so; test hardening; the open empty-line entry out of docs/limitations.md until answered; wording.
- Fix round f183a (836ae29): the closing pair as one write; tests; texts; the `_min` files regenerated.
- Re-review rr183 (the main review: release; three second opinions: wording; one proposal to write an executor's dry-run lines on the main thread, declined as new parts for a rare case). The main session applied the wording and the two approved known limitations (15a4e49), then the notes re-read's corrections (c1dea65, ae42bd7), without a further re-read. CI's command at 15a4e49: 3.14 1,353, 3.11 1,354, the 3.6 job 1,223, first runs.

## Calls to confirm
- At exit, calls a later handler makes without waiting, or through an `AsyncExecutor` (waited for or not, dry runs included), show nothing live, their stderr failure lines included; `join()`'s report and `run_commands(dry_run=True)`'s lines still show.
- Once shut, a write with no task from a thread other than the main one is dropped.
- The texts claim nothing about what shows after a Ctrl-C-cut waited call at exit beyond the slow-reader measurement: with a fast reader the build's probe output did not always end where the test expects (8 of 20 runs, no abort); a 1.84 row looks at it.
- No LESSONS.md line yet (the main session's call).
