# multiCMD: progress

Open work lives here and nowhere else (RULES, "Long work: the progress file"). Edit rows in place, in the commit that changes the work.

State at 2026-12-24: v1.84 is the latest release (2026-12-24); cas-toolbox 2026.52.1 pins 1.83. 1.85 is being built (below). The two wake-up rows relayed from a downstream tool were measured and closed with no change (chief's decision C818; docs/progress-closed.md), and an earlier 1.84 row closed as not an issue.

## Goal
- 2026-11-05, for every cas tool: "we improve the cas scripts iteratively. feel free to add scope / tasks if when doing some work, you noticed some other thing that can be improved with cas scripts." (the user; no goal for multiCMD alone is written in the repo)
- Picks quoted in the repo that shape the countdown: 2026-11-13 "Wait out the countdown" (`input_with_timeout_and_countdown()` gives its default when the countdown ends); 2026-11-14 "Terminal only (Recommended)" (it reads the descriptor itself only at a terminal) and "Read on up to a terminal's line length (Recommended)" (docs/lessons-full.md).

## Open work

### Full gate passed, waiting for a cas-toolbox roll-up to pin it
- **1.84's full gate.** State: passed 2026-12-24 at first runs, no RERUN or FAILED line: main's CI, the EL7 VM on 3.11, the Mac on 3.11 and 3.9.6 with a real upgrade there by three pips, `uv` and `pipx`, and hpcp, statblk and statbtrfs with 1.84 installed. A roll-up may pin 1.84; the row closes when one does. The record: docs/progress/multicmd-gates.md.

### multiCMD 1.85 (after 1.84)
- **A serial command runs beside the main thread,** the only one where Python raises a Ctrl-C, as a pool's commands do already: eight known limitations about a Ctrl-C at the wrong moment end or shrink, and the code that guards such moments can go. The price is one more thread start for each serial command: a measurement decides (the user's bar of 2026-12-09, "within the ball park to the previous timing"). State: measured and built (feat/185, 2fc8674, 2026-12-25): one short command takes 1.12 to 1.13 times 1.84's time on a quiet host and up to 1.6 times on an overloaded one, hpcp's copies of small files 1.03 to 1.05 times; four of the eight entries end and four shrink. Reviewed twice (2026-12-25), each mend in (feat/185r); how a `{}` inside `$(( ))` is read under `--shell -a` is settled now: mcmd checks the line itself; then the whole suites, the Mac, CentOS 7 and the release. From: chief's order of 2026-12-24 to read the limitations anew.
- **Smaller ones from the same reading:** `mcmd` no longer loses output on a stdout that another program left non-blocking; descriptors that a failed start leaves open on Python before 3.11.4; a Python without `_ctypes`; commands that still start after a SIGTERM under `mcmd -m N` (read, to be run); entries joined and corrected. State: built with it. From: the same.

- **What a fresh reader found in 1.84's run path** (2026-12-24, finished; another reads the rest: tables, bar, expansion). Nothing was run: each finding is run first, then mended. A command under `--sudo` may not be stopped by a user who is not root (a timeout, Ctrl-C); after a SIGTERM `mcmd -m N` still starts queued commands (the row above has it); the inactivity timeout counts while multiCMD's own stdout stands still; a `timeout` that is no number starts the command, kills it, then raises; a signal to a group that has ended; `ping()`'s answer without waiting. State: built for 1.85 (2026-12-25), in the same review; what is not small goes to the next version. From: the user, 2026-12-25, typed to chief: "for the reviews and unfinished works, I think we should still finish them."

### multiCMD 1.86 (after 1.85)
- **Three smaller ones from a second reading** (2026-12-25): the countdown prompt's redraw puts the cursor back onto typed text (mssh has the same line); `{}` inside `$( )` under `--shell -a`; the summary cuts commands at 240 columns in a log. State: not started; with them what 1.85 has no room for. From: the user, 2026-12-25, typed to chief: "for the reviews and unfinished works, I think we should still finish them."
- **A stop reaches a command under `--sudo` on CentOS 7:** sudo 1.8.23 runs as root wholly, so the kernel refuses the signals of a user who is not root (a timeout, a Ctrl-C), and the command runs on; sudo sends the signal itself, only where the kernel refused ours and only for multiCMD's own `--sudo` commands. State: written and measured (2026-12-25), to be reviewed by itself. From: a fresh reader, 2026-12-24, and the user's words of 2026-12-08: "I actually more lean toward kl unless the stop is easy to implement and unlikely to cause more trouble".
- **`mcmd` stays while nobody takes its stdout** after a Ctrl-C or SIGTERM (a pager left open): its commands stop at once, the program itself only once the pipe is read or closed. State: not started; a deferred entry comes with 1.85. From: its review, 2026-12-25, not asked.

### Standing rows
- **Deferred work** is in `docs/limitations.md` (entries of kind "deferred"); each names when it is revisited.
- **The embedded copies.** hpcp, statblk and statbtrfs paste `multiCMD_min_zlib_a85.py` from a release tag; each tool's own progress file has the row for taking a new version (checked 2026-12-24: all three embed 1.83; 1.84 is the same code, so none of them needs a new copy for it).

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
- Decided questions, and the Calls to confirm of 1.71, are in docs/progress/questions-decided.md (moved there word for word on 2026-12-19). None is open.
- **Calls to confirm from 1.84 (released 2026-12-24; no answer needed unless you would reverse one):**
  - (1) Decided by chief, not by you: a second wheel for macOS in this package and in cas-toolbox, multiSSH3 and TSVZ (C1263; to undo: "no second wheel for macOS"), and a release for it alone (C1268). On a Mac's case-sensitive volume the command `multiCMD` is gone with it; `multicmd` stays.
  - (2) On a Mac `pip` stops once more, at the upgrade to 1.84 itself: README says which file to remove. `uv` upgrades as it is.
  - (3) The script that uploads your packages has a new step for it, for any package with two command files that differ in case alone; the others go out byte for byte as before.
  - (4) Adding the wheel to the release 1.83 instead was first decided, then denied by the permission check, and was not tried another way.
- **Calls to confirm from 1.80 (released 2026-12-13; no answer needed unless you would reverse one):** (1) no pidfd, though the row and the request named it: the design check found an age-scaled step on a lock that a stop and the output's end release reaches your condition on every platform and Python (the pidfd needs Linux 5.3+ with Python 3.9+, one more descriptor per command, and still a wake for a stop). (2) A command's first second takes more CPU than in 1.79 (up to about 1.8 times; on a busy host up to about 1.3 times for its first few seconds), its wakeups the same; it evens out within seconds. (3) Found up to a step later than in 1.79 (at most a 600th of the command's age, at most 0.1 s): an exit while something the command started holds its output open, a stop after stdout's reader quits, `_thread.interrupt_main()`; a real Ctrl-C is as before (checked on Linux). (4) `Task.stop` is now a property: `del task.stop` raises and a `Task` made without `__init__` reads False; no lessons entry (reads, writes, `vars()`, pickles and copies are as in 1.79). (5) The clock behaviour is a known limitation by chief's decision C674; its scope also covers macOS before Python 3.14 (in the build's reading of CPython's source, missed by the question's text, the README line at the tag and the first draft of the notes; fixed in the published notes and on main). (6) The last wording fixes (03996ab, 790d17f) were made by the main session and checked with the suite, not re-read again; the notes were re-read once and its points applied.

## Closed
- Closed rows, one line each, newest first: docs/progress-closed.md.
