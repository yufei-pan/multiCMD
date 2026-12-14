# multiCMD 1.82: the rows as they stood, and how they were built

The progress file's 1.82 rows, moved here when 1.82 was released (2026-12-14). Open work is in docs/progress.md.

## The rows
- **Output still being shown when the program exits can abort it** (deferred (1.82) from 1.81's reviews): a program that exits while output of commands it started is still being shown, from commands the exit does not stop, could abort at its very end (status 134, `_enter_buffered_busy`; 1.81 4 of 180 exits in the probes, 1.80 3 of 90). Planned: a design check first (a bounded wait at exit for the threads still writing output, or a known limitation); the same check to decide whether the exit ends an open last line whenever it finds one. From: a deferral, not asked.
- **Starts waiting for descriptors wake every 0.1 s** (deferred (1.82) from 1.81's final review): about 42 ms of CPU a second with 500 waiting. Planned: wake the waiting starts at a command's end and at a stop. From: a deferral, not asked.
- **Test hardening** (a review of the tests' safety, 2026-12-13): the tests that signal a pid read from their own pid files refuse a pid of 1 or less. From: that review, ruled by the main session.

## Design check (dc182, 2026-12-14)
- The abort needs a thread other than the main one inside a write to stdout, holding the buffered writer's lock, as the interpreter sets its finalizing flag: that thread never runs again and the last flush aborts. The design: as the hook's last step it shuts the display for the commands asked for before the exit (a flag, then the display's lock for at most the 1 s the hook already has); `lines()` and `message()` drop, under the lock, a write for such a command on a thread that is not the main one. No wait for any thread, no new number. Not a bounded wait (a background child that writes for ever makes every exit wait the whole bound, and it needs a number with no base); not a write past `sys.stdout` (loses a program's redirect, encoding and order); not a known limitation (not needed).
- The exit's last line: ended when the exit cut a command short (one starting, running or still being read as the hook began, or an interrupt in the hook), not whenever open: "whenever open" added an empty line after a Ctrl-C in four of five cases (the main session's call, narrower than the row's words).
- Waking: the 0.1 s wake-ups were the queued starts', waiting for the start gate, not for descriptors; each now waits with no timer on a lock of its own, released by its own stop and by every start that leaves the line; the gate's holder keeps its timed looks, so descriptors given back by anything are found as before. Not "at a command's end" (the main session's call).
- Prototype: 0 of 2,640 exits aborted on the reviewers' probes and a slow reader's (1.81: 156 of 1,440), Python 3.6 to 3.14 and glibc 2.17, at 1.81's speed; waiting CPU about 35 ms a second in 1.81, under 1.

## Build, review, fix round, re-read
- Build b182 (feat/182 5d0ac9d): beyond the prototype, `_live_procs` in the exit's cut rule (the prototype left open the line of a command still registered after a second Ctrl-C, which 1.81 ended), and a call stopped by its reader (`_unread`) wakes its queued starts and its running commands' waits. CI's command 3.14 1,340, 3.11 1,341, the 3.6 job 1,210 at first runs; the new tests on the Mac's 3.9.6 and 3.11, three runs each.
- Final review fr182 (the main review: release after wording; five second opinions on slices and one on the whole diff): one code finding the main review missed and three second opinions measured: `AsyncExecutor._join`'s reports and the dry-run line passed no task, so a shut display did not drop them (1.81 the same); test margins of 0.3 s; the interrupt-in-hook branch untested; wording. Deferred to 1.83 (docs/limitations.md): a later `atexit` handler's commands can abort the exit (1.81 the same); two cosmetic corners of the exit's last line. Ruled not an issue: `settle()` not gated by the shut; the exit's up to 1 s more wait for the display's lock (bounded by the existing `_EXIT_START_WAIT`; such a stdout aborts anyway). Triage: the session's scratch notes (fr182/triage.md).
- Fix round f182a (f3c195e): `task=task` at the four calls; barrier waits for the two tests; a test of an interrupt in the hook; wording; the two 1.83 entries; the `_min` files regenerated. CI's command 3.14 1,342, 3.11 1,343, the 3.6 job 1,212 at first runs.
- Re-review rr182 (the main review: release, no findings; two second opinions: wording, applied by the main session in 917a9b6 and 5124f32 without a further re-read, a Call to confirm). CI's command at 917a9b6: 3.14 1,342, 3.11 1,343, first runs.
- Notes re-read n182 (two readers): corrections applied.

## Calls to confirm (from the build and the reviews)
- `_live_procs` in the exit's cut rule.
- A call stopped by its reader stops its running commands and its queued starts at once (1.81: within 0.1 s).
- What a program's own later `atexit` handlers see changed (docs/lessons-full.md, 2026-12-14).
- The exit also ends the last line of a command still being read as it began (1.81: only after a kill).
- No LESSONS.md line: the lesson stays in multiCMD's own lessons files until another repo meets it.
- The last wording (917a9b6, 5124f32) was the main session's, not re-read again.
