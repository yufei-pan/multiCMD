# multiCMD: progress

Open work lives here and nowhere else (RULES, "Long work: the progress file"). Edit rows in place, in the commit that changes the work.

State at 2026-12-25: v1.85 is the latest release (2026-12-25); cas-toolbox 2026.52.1 pins 1.83.

## Goal
- 2026-11-05, for every cas tool: "we improve the cas scripts iteratively. feel free to add scope / tasks if when doing some work, you noticed some other thing that can be improved with cas scripts." (the user; no goal for multiCMD alone is written in the repo)
- Picks quoted in the repo that shape the countdown: 2026-11-13 "Wait out the countdown" (`input_with_timeout_and_countdown()` gives its default when the countdown ends); 2026-11-14 "Terminal only (Recommended)" (it reads the descriptor itself only at a terminal) and "Read on up to a terminal's line length (Recommended)" (docs/lessons-full.md).

## Open work

### Full gate passed, waiting for a cas-toolbox roll-up to pin it
- **1.84's full gate.** State: passed 2026-12-24 at first runs, no RERUN or FAILED line: main's CI, the EL7 VM on 3.11, the Mac on 3.11 and 3.9.6 with a real upgrade there by three pips, `uv` and `pipx`, and hpcp, statblk and statbtrfs with 1.84 installed. A roll-up may pin 1.84; the row closes when one does. The record: docs/progress/multicmd-gates.md.
- **1.85's full gate.** State: begun 2026-12-25, the day of its release. Done, at first runs, on its code: the suites on 3.14, 3.11 and 3.6, CentOS 7 on 3.11 (1,457 passed), and statblk's and statbtrfs's suites with 1.85 installed. Main's CI for its push (run 51872372060) is green in every job at the first attempt. The Mac: 1,344 passed on 3.11 and 1,228 on 3.9.6, one failed on both, a fault of the test alone: one of its rows needs `declare -A`, which the bash 3.2 there does not have; the sum itself comes out right. The upgrade from PyPI there takes one run with `pip` and `uv`. Left: hpcp's suite with 1.85 installed, the upgrade from PyPI on Linux. If it ends by Sunday 2026-12-27, the week-53 roll-up pins 1.85; if not, 1.84. From: cas/CLAUDE.md's Monday roll-up rule.

### multiCMD 1.86 (after 1.85)
- **A test of 1.85 fails with bash before version 4** (a Mac's own): one row of `test_inside_a_sum_a_line_is_a_whole_number_or_its_command_does_not_run` uses `declare -A`; it is left out there. State: not started. From: the gate of 1.85, 2026-12-25, not asked.
- **Three smaller ones from a second reading** (2026-12-25): the countdown prompt's redraw puts the cursor back onto typed text (mssh has the same line); `{}` inside `$( )` under `--shell -a`; the summary cuts commands at 240 columns in a log. State: not started; with them what 1.85 has no room for. From: the user, 2026-12-25, typed to chief: "for the reviews and unfinished works, I think we should still finish them."
- **A stop reaches a command under `--sudo` on CentOS 7:** sudo 1.8.23 runs as root wholly, so the kernel refuses the signals of a user who is not root (a timeout, a Ctrl-C), and the command runs on; sudo sends the signal itself, only where the kernel refused ours and only for multiCMD's own `--sudo` commands. State: written and measured (2026-12-25), to be reviewed by itself. From: a fresh reader, 2026-12-24, and the user's words of 2026-12-08: "I actually more lean toward kl unless the stop is easy to implement and unlikely to cause more trouble".
- **`mcmd` stays while nobody takes its stdout** after a Ctrl-C or SIGTERM (a pager left open): its commands stop at once, the program itself only once the pipe is read or closed. State: not started; a deferred entry comes with 1.85. From: its review, 2026-12-25, not asked.
- **What other readers of 1.84 found and 1.85 still does** (each run on both, 2026-12-25): a line that ends in CR CR LF is recorded and shown empty (`ssh -t`, `docker exec -t`, a serial console); `{...}` in a range is cut at a comma inside it (`host[{range(1,4)}]`); after one stdout whose reader is gone, later calls on a healthy one show nothing; `[0-F]` gives 42 names, not 16; many at once under a limit on processes (`ulimit -u`, a unit's TasksMax, a container) fail at once where they could wait, as they do for descriptors; a timeout signals a command's old group id when the last process of the group ended after the command; `mcmd -a FILE ''` runs each line of FILE as a program; the reader of a `--shell -a` template takes an apostrophe in a comment for a quote, so that a later `{}` stays text. State: not started. From: the user, 2026-12-25, typed to chief: "for the reviews and unfinished works, I think we should still finish them."

### Standing rows
- **Deferred work** is in `docs/limitations.md` (entries of kind "deferred"); each names when it is revisited.
- **The embedded copies.** hpcp, statblk and statbtrfs paste `multiCMD_min_zlib_a85.py` from a release tag; each tool's own progress file has the row for taking a new version (2026-12-25: the released ones embed 1.83, whose code is that of 1.84; 1.85 is in statblk 1.73 and statbtrfs 0.55, which are ready, and goes into hpcp 10.06).

## Standing decisions
The user's rulings on how the cas repos are worked, one line each; a line changes only on the user's word. The cas monorepo's CLAUDE.md holds the same list, with how to reach the test machines.
- Deferrals (2026-11-05): "please do not ask me about features you think should defer to next version anymore. instead, note them down and after getting the current version done, start the next version right away. only ask me to approve things that are going into limitations that we do not have plans to fix it any time soon."
- The release gate (2026-11-09): "releasing a new version gate is only if it does not make an existing issue worse. even if the fix does not completely resolve the problem, if it makes the result more tolerable, we shall not gate it for release because there are still issues."
- Review before upload (2026-10-18): "commit and push is fine but when packaging, please follow the rule that need a code review before uvpack / upload to pypi".
- A test that passed only on a rerun (2026-11-06, "Green with a warning (Recommended)"): CI stays green with a warning, and "Before any upload, every such test still needs a written cause either way."
- Release pushes (2026-11-10, "Release OK covers it (Recommended)"): an OK for a release covers its push of main, the version tag and the GitHub release.
- Tests (2026-11-12, "Core per release, full at roll-up (Recommended)"): CI's own command on Python 3.14 and 3.11 in Docker before each release; the full gate (every Python in CI, macOS, EL7 on Python 3.11) before a Monday roll-up pin moves.
- CentOS 7 (2026-11-04): "for centos 7, which is already EOL, we only target all the last packages released for it. this also includes EPEL which is also in archive right now."
- EL8 (2026-11-05): "yes rocky 8 it is. let's also only test on them when you think test on real kernel is needed."
- macOS (2026-11-11): tests run on the user's own always-on Mac, as a standard user made for them, never with sudo.

## Questions waiting for the user
- Decided questions, and the Calls to confirm of 1.71, are in docs/progress/questions-decided.md (moved there word for word on 2026-12-19). QM1 of 1.85 was decided on 2026-12-25 (C1405), and two known limitations and prices of 1.85 (C1358, C1359). None is open.
- **Calls to confirm from 1.85 (released 2026-12-25; no answer needed unless you would reverse one):**
  - (1) A serial command runs beside the main thread, so that a Ctrl-C or a signal handler's exception no longer loses, orphans or jams it. The price, accepted by chief, not by you (C1359): one more thread a command, 0.58 ms against 0.51 for `true` on a quiet host, 1.2 to 1.6 times as long for short commands where other programs keep every CPU busy.
  - (2) Accepted by chief, not by you: a command whose exec hangs on a dead mount can still run once the mount answers (C1358); a second Ctrl-C microseconds after the first can still leave a command, on every Python and for queued commands (C1405; to undo: "close them in 1.86").
  - (3) With `mcmd --shell -a FILE`, a `{}` inside `$(( ))` takes whole numbers alone, which mcmd reads itself: `08` is 8 and `010` is 10, where 1.84 made it 8. The command of any other line fails alone (exit code 2). Refused too, though 1.84 counted them: `${v}{}` and `v{}` (a number right behind a variable), and a template that asks first whether the line is a number (`case {} in *[!0-9]*) ...`) and has a `{}` in a sum as well: its text lines fail in place of taking the other branch. This part took six rounds of review; the last design is simpler than the ones before it.
  - (4) In an `-f` file without `--shell` a `#` that begins a word starts a comment. A file with such a word as an argument needs quotes around it.
  - (5) With `-p`, `host[1-0]` runs on `host1-0`, where 1.84 ran on `host`: no counting down.
  - (6) For programs on Python before 3.12: a command from a `__del__` as Python ends fails at once. A serial one with a `timeout` ran in 1.84, though the program then hung for that long. None of your tools does it.
  - (7) A stop waits up to 1 s for all that a command started, so it can take a second longer.
  - (8) Reviews with fewer readers than the rule asks: one outside second opinion was out (its plan's limit).
  - (9) Agents' rule slips, nothing in the repo or on the host affected: foreground waits, `$(` inside double quotes, empty heredocs, a `sed -i` that named `/dev/null` and did not touch it (checked).
- **Calls to confirm from 1.84 (released 2026-12-24; no answer needed unless you would reverse one):**
  - (1) Decided by chief, not by you: a second wheel for macOS in this package and in cas-toolbox, multiSSH3 and TSVZ (C1263; to undo: "no second wheel for macOS"), and a release for it alone (C1268). On a Mac's case-sensitive volume the command `multiCMD` is gone with it; `multicmd` stays.
  - (2) On a Mac `pip` stops once more, at the upgrade to 1.84 itself: README says which file to remove. `uv` upgrades as it is.
  - (3) The script that uploads your packages has a new step for it, for any package with two command files that differ in case alone; the others go out byte for byte as before.
  - (4) Adding the wheel to the release 1.83 instead was first decided, then denied by the permission check, and was not tried another way.
- **Calls to confirm from 1.80 (released 2026-12-13; no answer needed unless you would reverse one):** (1) no pidfd, though the row and the request named it: the design check found an age-scaled step on a lock that a stop and the output's end release reaches your condition on every platform and Python (the pidfd needs Linux 5.3+ with Python 3.9+, one more descriptor per command, and still a wake for a stop). (2) A command's first second takes more CPU than in 1.79 (up to about 1.8 times; on a busy host up to about 1.3 times for its first few seconds), its wakeups the same; it evens out within seconds. (3) Found up to a step later than in 1.79 (at most a 600th of the command's age, at most 0.1 s): an exit while something the command started holds its output open, a stop after stdout's reader quits, `_thread.interrupt_main()`; a real Ctrl-C is as before (checked on Linux). (4) `Task.stop` is now a property: `del task.stop` raises and a `Task` made without `__init__` reads False; no lessons entry (reads, writes, `vars()`, pickles and copies are as in 1.79). (5) The clock behaviour is a known limitation by chief's decision C674; its scope also covers macOS before Python 3.14 (in the build's reading of CPython's source, missed by the question's text, the README line at the tag and the first draft of the notes; fixed in the published notes and on main). (6) The last wording fixes (03996ab, 790d17f) were made by the main session and checked with the suite, not re-read again; the notes were re-read once and its points applied.

## Closed
- Closed rows, one line each, newest first: docs/progress-closed.md.
