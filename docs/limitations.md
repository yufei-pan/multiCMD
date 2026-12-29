# Limitations

Approved known limitations and deferrals. Reviewers: read this first, and don't raise these again.

### pip 9 cannot upgrade from or uninstall 1.57 and earlier
- Kind: known limitation
- What the operator sees: With pip 9, the pip of EL7 and EL8 (`pip3 --version`), upgrading from 1.57 or earlier and `pip3 uninstall multiCMD` of those releases stop with `configparser.DuplicateOptionError: ... option 'multicmd' in section 'console_scripts' already exists`, and nothing changes: the installed release keeps working. Run `pip3 install -U pip` once, then upgrade or uninstall. With `--user` the same happens, except that `pip3 install --user -U multiCMD` with no version does not stop: it installs the new release, which works, and leaves the old release's metadata behind. `pip3 list` then shows the old release after `pip3 uninstall multiCMD`, and the next uninstall stops with that error. To avoid this, run `pip3 install --user -U pip` once first. If it has already happened, run that, run `pip3 uninstall multiCMD` until it says multiCMD is not installed, and install again.
- Why: pip 9 parses the installed release's `entry_points.txt` with a parser that folds case, and those releases list `multiCMD` and `multicmd`. Nothing in a new release can change the old metadata. 1.58 and later have no such pair.
- Revisit when: EL's stock pip stops being 9, or never.
- Approved: 2026-11-06, the user chose "Known limitation (Recommended)". The dependents' line (2026-11-06, the user chose "Extend it (Recommended)") went in 1.85: from hpcp 9.89, statblk 1.62 and statbtrfs 0.45 on they require no multiCMD.

### On a Mac, `pip` stops at an upgrade from, or an uninstall of, 1.83 and earlier
- Kind: known limitation
- What the operator sees: on a Mac's usual disk both end with `No such file or directory: .../bin/multicmd`, with pip 26.3 and later on every run; an older pip has removed the file by then, and a second run goes through. Remove the file if it is still there and run the same command again; with `pipx`, uninstall and install; `uv` upgrades as it is. From 1.84 on both go through.
- Why: those releases install `multicmd` and `multiCMD`, one file on such a disk, and pip's list of the installed files names it twice. Nothing in a new release can change the list of the installed one.
- Revisit when: pip takes such names for one, or never.
- Approved: chief's decision C1250, 2026-12-24 (not the user's words); C1263 of the same day, a second wheel for macOS, left this part of it.

### The `multiCMD` spelling in a venv with a space in its path
- Kind: known limitation
- What the operator sees: With pip 10 or later, in a venv whose path has a space or is too long for the kernel's `#!` line, the `multiCMD` spelling does not start (the error varies: "bad interpreter", `import: command not found`), because pip gives a script file a plain `#!` line: use `multicmd`. With pip 9 no spelling starts in such a venv, as in 1.57. uv and system or `--user` installs are not affected.
- Why: pip writes a plain `#!<python>` line into a script file and a `/bin/sh` wrapper only for an entry point. A launcher that delegates to the lowercase twin overwrites it on a case-insensitive disk under uv. One that execs `mcmd` or `mssh` works, but prints that name for `-V`, breaks `python3 $(which multiCMD)`, and TSVZ has no such sibling.
- Revisit when: someone hits it.
- Approved: 2026-11-06, the user chose "Known limitation (Recommended)".

### A second Ctrl-C microseconds after the first
- Kind: known limitation
- What the operator sees: the second of two interrupts (Ctrl-Cs, or a Ctrl-C and a signal handler's exception) lands
  before the one step that tells the call's commands to stop, a few microseconds after the first. The program that
  catches it and goes on then has them still running, registered, until `kill_all()` or its exit (what a finished command
  left running: until `kill_all()`), and a pool's or an executor's queued commands go on starting until the program exits or
  the executor's `stop()`. Of 4,000 pairs up to 0.3 ms apart, sent as a serial command started, 62 left it so on Python 3.14
  and 76 on 3.11 (1.85). One that lands any later only ends the wait for the stop (up to 5 s), which goes on without it;
  where the program then exits, its exit hook finishes the stop.
- Why: covering it took `_settle` and about 1,500 test lines, for a gap no person can double-tap into.
- Revisit when: someone hits it, for example a program that sends signals in bursts.
- Approved: 2026-10-23, the user chose "Simple design (Recommended)" and "Drop _settle (Recommended)", for a gap of a few
  microseconds; the same day "Accept both (Recommended)", for what a finished command left running, then on Python 3.6 - 3.10
  (and for a starting command that was not registered yet there, which is gone); narrowed since. On Python 3.11 and later,
  and for queued commands: chief's decision, 2026-12-25 (C1405), not the user's words.

### A `join_threads()` or an executor's `wait()` on another thread can return before commands still starting
- Kind: known limitation
- What the operator sees: while one thread is still inside `run_commands(..., wait_for_return=False)`, or inside an
  `AsyncExecutor`'s `run_commands()`, a `join_threads()` or that executor's `wait()` on a different thread can return before
  the commands whose threads have not started yet, which then run on. Once the call that starts them has returned,
  `join_threads()` waits for every fire-and-forget command and the executor's `wait()` for every one of its own, on any thread.
- Why: waiting for threads not started yet took the claim/abandon machinery (about 120 code lines and 370 test lines), and a
  join that races the call it waits for has to be ordered by the program in any case.
- Revisit when: a program needs to join on one thread while another starts commands.
- Approved: `join_threads()`: 2026-10-23, the user chose "Simplify, keep pool retry (Recommended)". The executor's `wait()`:
  chief's decision, 2026-11-30 (C318), not the user's words: option (a), a known limitation beside the approved
  `join_threads()` one.

### A Ctrl-C as a lock is taken or released on the main thread can leave it held
- Kind: known limitation
- What the operator sees: in a program that keeps going after it catches a Ctrl-C (an interactive prompt, say), on Python
  3.6 - 3.9 and 3.14, one that lands on one instruction of a `with lock:` on the main thread can leave that lock held.
  - In an `AsyncExecutor`'s `run_commands()` or `cleanup()`: its queued commands never start and a later `run_commands()` or
    `cleanup()` on it blocks, and so does `wait()` if its dispatcher was running.
  - As `run_commands(dry_run=True)` writes its lines, or in the report of an executor's `join()`: the live output's lock is
    held, the next call that is not quiet hangs at its first output line, and commands still running are no longer read.

  Nothing is orphaned, and the exit does not hang. Measured in 1.56 with real signals aimed at the executor's locked region:
  about 60% of those interrupts left the lock held on 3.14, 0.2 - 0.5% on 3.6 - 3.9, none on 3.10 and 3.12. No cas tool uses
  `AsyncExecutor`.
- Why: writing the acquire and `try` out by hand leaves the same gap on 3.14; only lock-free structures would
  close it, which is new machinery for a one-instruction window in a microsecond call.
- Revisit when: someone hits it, or CPython moves the signal check out of the gap.
- Approved: 2026-10-23, the user chose "Known limitation (Recommended)". Narrowed since: `run_command()` and `run_commands()`
  take no lock and no semaphore on the main thread while their commands run.

### A first Ctrl-C can be dropped in a fire-and-forget batch's start
- Kind: known limitation
- What the operator sees: in the first milliseconds of a fire-and-forget batch (`run_commands(...,
  wait_for_return=False)`), a first Ctrl-C can do nothing: Python prints "Exception ignored" with the
  `KeyboardInterrupt`'s traceback (naming `WeakSet.__init__.<locals>._remove`) on stderr, and the program goes on
  with every command still running. The next Ctrl-C works. CPython ignores an exception raised inside a weakref
  callback, and `threading` keeps every `Thread` in a `WeakSet` (`threading._dangling`), whose callback runs on the
  main thread when a finished thread is freed there. Measured in 1.60 with stops at random moments in the first 4 ms of
  an 8-command batch: 0.15 % dropped on 3.12 and 3.14 (15,000 stops each), 1 and 2 of 1,500 on 3.6 and 3.13, 53 of 1,500
  on the free-threaded 3.13t. Pools dropped none.
- Why: 1.60's helper that starts a thread allocates a few objects on the main thread at each start, so the cyclic garbage
  collection that frees finished fire-and-forget threads (each points at its `Task` and the `Task` at it) often runs
  there, with the `WeakSet` callbacks it sets off. Keeping that garbage off the main thread means breaking the documented
  `task.thread` link or allocating nothing there per start; neither is worth a loss of about 1 in 700 of the first Ctrl-Cs
  that land in those few ms, with the next one working.
- Revisit when: someone hits it, or CPython stops ignoring an exception in a weakref callback.
- Approved: 2026-11-11, the user chose "Release; note it (Recommended)".

### A handler's `RuntimeError` or `MemoryError` just before a command's thread exists counts as a failed start
- Kind: known limitation
- What the operator sees: a program's own signal handler raises a `RuntimeError` or a `MemoryError`, which is also what a thread
  that cannot start raises, in the microsecond before the C call that makes a command's thread. A serial call records the command
  as -1 and goes on with the next, a fire-and-forget batch records it and starts the others, and a pool loses a worker (it
  says "started 7 of 8 threads", and the rest run every command; a pool of one records its command as -1). The exception is not
  raised: 2 of 4,000 aimed at the first 1.5 ms of a serial call, on Python 3.11 and 3.14 each. Any other exception, and these
  once the call is made, is raised as an interrupt.
- Why: telling them apart took about 50 lines that read every installed handler and search the traceback for its code, with a
  blind spot of their own; none of our tools installs such a handler.
- Revisit when: someone hits it.
- Approved: 2026-10-23, the user asked "will this happen? what's the cost of keeping?", then chose "Drop it (Recommended)",
  for any exception in the some 100 µs of a serial start; 2026-11-11, "Fix now, note the rest (Recommended)", for one in the
  first few microseconds (about 4 µs) of a thread's start in a pool or a fire-and-forget batch. Narrowed in 1.85.

### A command whose exec hangs can still run after its stop
- Kind: known limitation
- What the operator sees: a command's exec hangs (its file is on a mount that stopped answering; before Python 3.11, the file of
  the Python that runs multiCMD), and a Ctrl-C, a signal to `mcmd` or the exit stops its call. The call ends: a Ctrl-C is
  raised after up to 5 s, a second one at once, and `mcmd` is gone a second after that: about 6 s after a first Ctrl-C or signal.
  The command is not stopped: once the mount answers it can still run, with nobody waiting for it. Up to 1.84 a serial call on
  Python 3.11 and later was deaf to a Ctrl-C until then.
- Why: `Popen` returns, and so tells the process's number, only once the exec is over; until then there is nothing to signal.
  Knowing it sooner takes a helper process of our own for each command.
- Revisit when: someone hits it, or Python tells the number before the exec is over.
- Approved: chief's decision C1358, 2026-12-25, not the user's words: a known limitation.

### A stop may not reach a command under `--sudo`
- Kind: known limitation
- What the operator sees: on Python before 3.11, and on macOS, a command under `--sudo` / `use_sudo` can run on as root after a
  timeout, a stop or a Ctrl-C: on sudo 1.8.23 (CentOS 7) every one, on newer sudo one that ignores SIGINT and SIGTERM, and what a
  shell had started. On any Python a shell's background job (`sh -c 'a & b'`) can run on at a terminal where sudo runs with
  `use_pty` (the default from sudo 1.9.14, and as Ubuntu 22.04 ships it). A command also runs on where sudo wants a password for
  the signal (a remembered one ran out, after 5 to 15 minutes) or your rules do not allow it: add, after your other rules,
  `youruser ALL=(root) NOPASSWD: /usr/bin/timeout 9 /bin/kill *` (it lets that user signal any process; a rule for `kill` does
  not match it, and one for `timeout` alone would run anything as root), or run `sudo -v` at that terminal before the stop
  (Ctrl-Z, `sudo -v`, `fg`). In `timeout 900 sh -c 'a & b'` the job `a` runs on: leave the inner `timeout` out and use `-t` (it
  counts the seconds without output, not the whole run). Several Ctrl-C can leave commands running, of several hundred nearly
  all: one is enough, also where it takes some seconds. On a very busy host a stop of several hundred commands can leave some
  running. An `mcmd` that is root stops them all: `sudo "$(command -v mcmd)" ...`.
- Why: sudo sends the signal from inside the command's process group, which takes `Popen(process_group=)` (Python 3.11) and
  `timeout` (not on macOS). With `use_pty` the command runs in a session of its own, where only what sudo hands on arrives. The
  signal needs the same right of sudo as a command does, `timeout` gives itself a process group, and a further Ctrl-C cuts the
  stop before it short.
- Revisit when: somebody meets it on one of these.
- Approved: the user, 2026-12-27: "Build it for 1.87 (Recommended)", of an option that read "That form alone, after a review of its
  own, security too. Two limits stay and are written down: Python before 3.11 and macOS, and a background job of a shell at a
  terminal where sudo runs with use_pty." The password, `timeout` and Ctrl-C cases: chief's decision C1729, 2026-12-28, not the user's
  words. The sentence on several Ctrl-C reworded in 1.88: chief's decision C1790, 2026-12-29. The one on a very busy host, in 1.89: chief's decision
  C1794, 2026-12-29; to undo: "a deferral: a stop that goes on until nobody is left".

### A stop of very many commands under `--sudo` takes seconds longer
- Kind: known limitation
- What the operator sees: a stop of several hundred commands under `--sudo` / `use_sudo` takes seconds longer than a stop of a
  few, and ends by itself. 300 commands on two cores of CentOS 7 (sudo 1.8.23), measured with 1.88: a Ctrl-C takes 5 s where sudo
  refuses the signal (now and then 10) and 6 to 10 s where it allows it, the end of the program 8 to 14 s. 1.86 took 3 s and 2 s, and all of them ran on.
- Why: each command needs a sudo of its own to signal it. A form in which the first refusal spoke for the rest was built and taken
  out before its release: a sudo that fails for a moment looked the same, and left every command running.
- Revisit when: somebody stops hundreds of commands so, often.
- Approved: 2026-12-29, chief's decision C1790 (not the user's words). The user did not ask for it. To undo: "the slow stop as a deferral".

### With `--shell -a`, a lone quote in a comment of the template keeps a later `{}` as it is
- Kind: known limitation
- What the operator sees: in a template of several lines with a comment that holds one quote (`# don't`), a `{}` behind it
  reaches the command as the text `"$1"`, not as the line. Leave the quote out of the comment.
- Why: what the shell takes for a comment cannot be told without reading the template as the shell does. A rule that skipped
  comments broke templates that work (`${v%% #*}`, a here-document's line that begins with `#`).
- Revisit when: somebody meets it.
- Approved: chief's decision C1564, 2026-12-26, not the user's words: a known limitation.

### Where stdout's pipe is not asked, a reader that quit is found only by a failed write
- Kind: known limitation
- What the operator sees: on Linux and macOS `mcmd` asks its stdout's pipe as it waits, so `mcmd 'sleep 3' | head -1` ends as
  its reader does. In three places nothing asks, and commands that print nothing more run on after the reader quit, until
  they print again or end:
  - `mcmd` run from ksh93 on Linux, which builds its pipelines from `socketpair()` (ksh 93u+m on Debian 13: 3.04 s for that
    line). bash, dash, zsh, mksh and busybox on Linux, and macOS's ksh, give a pipe; the ksh-20120801 of EL7 and EL8 is not
    checked.
  - `mcmd` on Windows, which ends 1 with an empty stderr once a write finds the reader gone.
  - A program that imports multiCMD, under `prog | head -1`. A shown command (not quiet) is stopped, and its call raises
    `BrokenPipeError`, only when its output keeps coming after the quit; one that prints nothing more (`tail -f` of a log that
    has gone idle, a `sleep`) runs until it does or ends, unless another command of its call goes on printing: a call stops as
    one. A call whose commands all print nothing returns normally. Output with no line end (`ping -f`, a `printf .` loop) is
    not written before its line ends, so by itself it does not find the reader gone.
- Why: a socket can answer the poll as if its reader had quit while it still reads (macOS), and a rule by platform and kind is
  what made the first poll stop jobs it should not. Windows has no cheap way to ask (`PeekNamedPipe` through `ctypes`, testable
  only on GitHub's Windows runner). The library does not ask a stdout it does not own (its own pipe poll was declined
  2026-11-12), and stopping a command on somebody else's failed write is the global flag whose timing caused 1.63's bugs.
- Revisit when: someone hits one of them, or ksh93 on Linux builds its pipelines from pipes.
- Approved: 2026-11-12, the user chose "Known limitation + README clause (Recommended)" for ksh93 and "Known limitation
  (Recommended)" for Windows and for the library (Windows not asked for by the user, found in 1.63). The library's part,
  2026-11-13: "Reword the KL (Recommended)" for 1.64's rule, and "Known limitation (Recommended)" for output with no line end;
  narrowed the same day (another write of multiCMD's that finds the reader gone stops it): the main session's call.

### With stdout and stderr on the same dead target, the line that says the output was lost is lost too
- Kind: known limitation
- What the operator sees: with `nohup mcmd -q ... > log 2>&1 &` on a full disk, or both streams on a terminal that hung up,
  the one line "output is dropped" goes to stderr, which is the target that failed, and is lost with the rest. The log just
  stops, with nothing in it that says why. Every command runs, and the exit status is the commands' own. The line is kept
  and written at exit if the target can take it by then (a full disk that has room again: checked on a 1 MB tmpfs, where a
  command freed the space and the line was the last one in the log).
- Why: stderr is the failed target, and the status stays the commands' own (the user's pick). `/dev/tty` is gone under cron,
  systemd or a closed terminal, and syslog would be a new part.
- Revisit when: someone needs to detect lost output from a script.
- Approved: 2026-11-12, the user chose "Known limitation (Recommended)".

### In a program that imports multiCMD, a non-blocking stdout counts as a failed write at the first EAGAIN
- Kind: known limitation
- What the operator sees: when another program left the stdout of a program that imports multiCMD `O_NONBLOCK` (a shared
  terminal, a pipe), a momentarily full pipe or terminal makes a write fail with EAGAIN (`[Errno 11] write could not complete
  without blocking`, as the stderr line quotes it). The output is dropped from then on, one line on stderr says so, every
  command runs, and the status is the commands' own. Since nothing is written to that stdout from then on, the program also
  never learns that its reader quit later: a shown command that never ends (`tail -f`) runs on after `prog | head` has quit,
  until it ends or the program is stopped. `mcmd` sets its own stdout and stderr back to blocking as it starts, so it meets
  this only when another program sets the flag while it runs.
- Why: a library does not change its caller's stdout, and a correct retry needs a write loop of its own on the descriptor (with
  a wait for POLLOUT): retrying through Python's stdout lost bytes once a single write passed its 8 KB buffer (78,560 of
  1,000,000 bytes with 20 KB writes, measured in 1.63). The `O_NONBLOCK` is another program's bug in the environment, and it
  breaks every other program that writes to that terminal.
- Revisit when: someone hits it.
- Approved: 2026-11-12, the user chose "Known limitation (Recommended)", for `mcmd` too. Widened 2026-11-12 (a reader that
  quits after the EAGAIN is not seen by the library): the user chose "Release, widen the KL (Recommended)"; the user did not ask
  for it, it was found in 1.63. Widened 2026-11-13 to `mcmd` on a socket stdout: the user chose "Approve the sentence
  (Recommended)". Narrowed since: `mcmd` sets its own to blocking.

### A program that read part of a line at a terminal itself keeps the rest of it
- Kind: known limitation
- What the operator sees: a program reads part of a line at a terminal itself (`sys.stdin.read(1)` of `abc`) and then
  calls `input_with_timeout_and_countdown()`. The rest (`bc`) stays in Python's buffer for the program, and the answer
  is the line typed at the prompt (1.65 took `'bc'` when stdout was not the terminal). A program that reads whole
  lines, or leaves stdin to the prompt, is not affected, nor is a stdin that is not a terminal.
- Why: at a terminal the call reads the descriptor itself to keep its timeout, and Python cannot be asked what its
  reader holds without a read that may wait for the rest of a line.
- Revisit when: someone hits it.
- Approved: 2026-11-13, the user chose "Known limitation (Recommended)" for the piped-stdin entry that this sentence was
  part of. Widened 2026-11-13: the user chose "Say it in the entry (Recommended)". Re-scoped 2026-11-14: the user chose
  "Terminal only (Recommended)"; the piped part went when a stdin that is not a terminal went back to Python's reader.

### A stdin that is not a terminal can hold the prompt past its timeout
- Kind: known limitation
- What the operator sees: a stdin that is not a terminal (a pipe, a file, a device) is read through Python's `input()`
  once it has something, as in 1.64 and 1.65. A pipe that sent part of a line and stays open holds
  `input_with_timeout_and_countdown()` past its timeout until the line ends or the pipe closes; an endless stdin with
  no newline (`/dev/zero`) is read until memory runs out; and Python reads ahead, so the lines after the answer are
  gone for another program that shares the pipe or file. At a terminal the call returns at its timeout whatever was
  typed.
- Why: only Python knows what its own reader already holds, and it cannot be asked without a read that may wait.
  Reading the descriptor beside it, as the first 1.66 builds did, gave a wrong answer in a new place each time it was
  fixed: a later line from a pipe the program had read from, the middle of a line from a file, a lost answer behind a
  `codecs` reader. hpcp asks only at a terminal.
- Revisit when: someone hits it.
- Approved: 2026-11-14, the user chose "Terminal only (Recommended)".

### A program that loaded readline has only the terminal's own editing at the prompt
- Kind: known limitation
- What the operator sees: in a program that loaded `readline` (it imported it, or created a `pdb.Pdb()`), the prompt of
  `input_with_timeout_and_countdown()` at a terminal has only the terminal's own editing (Backspace, Ctrl-U, Ctrl-W):
  `readline`'s arrow keys and history come in as text. `ab`, Left, `c`, Enter gives `'ab\x1b[Dc'` (1.65: `'acb'`). No cas
  tool loads `readline`.
- Why: `readline` edits only inside `input()`, which has no timeout: in 1.65 a half-typed line or a Ctrl-D there held the
  call past its end, against the user's pick that the default applies when the timeout runs out. Python's `readline`
  module has no read with a timeout.
- Revisit when: someone hits it.
- Approved: 2026-11-13, the user chose "Known limitation (Recommended)".

### On Windows, a key pressed with no Enter holds the prompt
- Kind: known limitation
- What the operator sees: on Windows, a key pressed with no Enter at the prompt of `input_with_timeout_and_countdown()`
  has the call wait past its timeout until Enter. A redirected stdin is not read there: only the
  console's keys are asked. The same in 1.64 and 1.65. Untested: there is no Windows host.
- Why: the Windows path asks `msvcrt.kbhit()` and then reads the line with `input()`, which has no timeout. Reading
  the keys one at a time means a line editor of our own (the echo, Backspace, two-part special keys, Ctrl-C and
  Ctrl-Z as characters), testable only on GitHub's Windows runner. cas runs on Linux HPC hosts.
- Revisit when: a Windows user hits it.
- Approved: 2026-11-13, the user chose "Known limitation (Recommended)".

### Bars on a terminal that draws East Asian ambiguous characters two columns wide
- Kind: known limitation
- What the operator sees: on a terminal set to draw East Asian "ambiguous" characters two columns wide (an option some CJK
  setups turn on; most terminals draw them narrow by default), a `print_progress_bar()` frame with a total is about twice as
  wide as counted and wraps, a row per update. The bar's blocks (U+2588 and the eighths) are ambiguous-width, and multiCMD
  counts them as one column each, as 1.67 did. Found by reading the code, not seen on such a terminal.
- Why: a program can only find out by drawing one and reading the cursor's position back from stdin, which the program may be
  reading itself. Guessing from a CJK locale would be wrong for most CJK terminals,
  which draw them narrow, and an ASCII bar would change every bar for everyone.
- Revisit when: someone sees it on a real terminal.
- Approved: 2026-11-23, chief's decision, not the user's words: option (1), a known limitation with one README line.

### A bar drawn on past its total leaves its last frame's line open
- Kind: known limitation
- What the operator sees: a program that draws several frames past a bar's total (99, then 101, 102 and 103 of 100) gets the
  first frame past the total's line ended (1.69); the later frames draw on the next line and the last stays open, so the
  program's next output joins it (`...|103.0% | next`). 1.68 drew them all on one row and joined it the same way, so 1.69
  adds one line, holding the 101% frame. A second bar of the same total whose first frame is already past it gets no line
  end, as in 1.68. No hpcp bar passes its total (hpcp 9.96's counters, read for 1.69).
- Why: only the caller knows which frame is its last; ending every frame at or past the total would scroll a line per frame
  for a program whose total is an estimate.
- Revisit when: a tool draws past its total in practice.
- Approved: 2026-11-23, chief's decision, not the user's words: option (1), a known limitation; the README's 1.69
  notes already say that only the first frame past the total ends its line.

### On a terminal, a sudo that signs in with no question is refused when it remembers nothing
- Kind: known limitation
- What the operator sees: with `--sudo` / `use_sudo` on a terminal, a sudo that authenticates with no question
  and no NOPASSWD rule (an ssh agent through pam_ssh_agent_auth, Kerberos) and remembers nothing at that moment
  refuses the command, `sudo: a password is required`, exit 1, where 1.70 ran it: with `timestamp_timeout=0`,
  every command; once the remembered sign-in ran out mid-run, from that command on; outside the terminal's
  foreground (`mcmd --sudo ... &`, under another `mcmd`, under a script's `timeout` without `--foreground`),
  when no `sudo -v` ran before in that terminal, from the first command. Runs with no terminal are not affected,
  nor sudo 1.9.9 (the entry below).
- Workaround: NOPASSWD for the commands; `sudo -v` first, in the foreground; `timeout --foreground` in a script.
- Why: telling "would ask" from "would not" takes running sudo without `-n`, and a sudo started where nobody can
  answer stops for good, floods its prompt or spins (1.70's hang); `sudo -S` from /dev/null signs in with no
  question, but pam_faillock counts each refusal as a failed login, where `-n` counts none.
- Revisit when: someone hits it.
- Approved: chief's decision, 2026-11-30 (C311), not the user's words: option (a), a known limitation, the same
  trade the user answered for statbtrfs on 2026-11-26 ("Known limitation, release (Recommended)").

### On sudo 1.9.9, a password sudo's refused commands count as failed logins
- Kind: known limitation
- What the operator sees: sudo 1.9.9 (Ubuntu 22.04) runs PAM for `sudo -n` (1.9.10 made that an option, off by
  default). With `--sudo` / `use_sudo` there, each command a password sudo refuses counts as a failed login
  where pam_faillock is on: on a terminal it fails after about 2 s (`mcmd --sudo a b c &` with nothing
  remembered leaves 3 records and locks the account at `deny=3`; 1.70: the hang, 1 record), and with no terminal
  one a command, as in 1.70 and 1.71 (3 for 3), where other sudo versions count one a run since 1.72. A sudo
  that signs in with no question is not refused there. No stop sends a signal through sudo on this version, as
  each refused one would be such a failed login: a shell's background job, and outside a terminal with `use_pty`
  a command that ignores SIGINT and SIGTERM, run on as root after a timeout, a stop or a Ctrl-C, as in 1.86, also
  where your rules would have let the signal through. A newer sudo with `Defaults noninteractive_auth` is asked,
  and counts each refusal: with the remembered password run out, a Ctrl-C over 5 such commands locked the account
  at `deny=4` (1.86: no failed login). The rule in "A stop may not reach a command under `--sudo`" prevents that.
- Why: it is what `sudo -n` does on that version; plain sudo is the hang on a terminal, and `sudo -S` is counted
  on every version.
- Revisit when: someone hits it.
- Approved: chief's decision, 2026-11-30 (C312), not the user's words: one known limitation for sudo 1.9.9, on a
  terminal or not. That no stop sends a signal through it, and the sentence on `noninteractive_auth`: chief's decision C1728,
  2026-12-28, not the user's words. To undo, the user says: "send the stop through sudo 1.9.9 too".

### A sudo of your own inside a command stops, or under `mcmd` repeats its prompt, until a Ctrl-C
- Kind: known limitation
- What the operator sees: `mcmd 'sudo id -u'` (the command's own sudo, not `--sudo`) with nothing remembered
  prints its password prompt over and over until a Ctrl-C; through the library such a sudo stops (state T) until
  a Ctrl-C. 1.70 the same. Use `--sudo` / `use_sudo`, or run `sudo -v` first.
- Why: multiCMD cannot know a command will start a sudo, and sudo answers the ignored SIGTTIN by asking again; a
  fix would be a workaround for one program.
- Revisit when: an operator needs a command's own sudo to work under multiCMD.
- Approved: chief's decision, 2026-11-30 (C314), not the user's words: a known limitation.

### Where `sudo -v` needs no password but a command does, each refused command counts as a failed login
- Kind: known limitation
- What the operator sees: with no terminal (cron, ssh, mssh), a user whose sudo rules are all NOPASSWD running
  `--sudo` with a command outside them, or a setup with `verifypw=any` or `never` beside a NOPASSWD rule: `sudo
  -v` signs in, so the commands run as plain sudo, and each one sudo refuses counts one failed login with
  pam_faillock, as in 1.70 and 1.71 (on sudo 1.8.23 and 1.9.5 a later command that runs clears the count).
- Why: only the command itself can show that it wants a password, and `sudo -n` for every command would refuse a
  sudo that signs in with no question, which works there.
- Revisit when: someone hits it.
- Approved: chief's decision, 2026-11-30 (C313), not the user's words: a known limitation.

### A fire-and-forget `run_commands()` given a shared semaphore ignores `max_threads`
- Kind: known limitation
- What the operator sees: a module-level `run_commands()` call that returns at once (`wait_for_return=False`)
  and is given a shared semaphore starts every command at once and lets the semaphore alone limit them: three
  `sleep 0.5` with `max_threads=1` and `sem=Semaphore(3)` take 0.5 s, where the same call that waits, or one
  with no `sem`, takes 1.5 s. 1.72 the same. The docstring says so.
- Why: that call cannot tell the default `max_threads=1` from a chosen 1, so honouring it would make every
  existing fire-and-forget call that shares a semaphore run one command at a time.
- Revisit when: a caller needs a per-call limit beside a shared semaphore without waiting (`AsyncExecutor` gives
  one).
- Approved: chief's decision, 2026-11-30 (C315), not the user's words: option (a), a known limitation with one
  docstring clause on `sem`.

### A signal handler that calls an executor while its own thread is inside that executor waits for good
- Kind: known limitation
- What the operator sees: a program whose own signal handler calls `cleanup()` or `run_commands()` of an
  `AsyncExecutor`, when the signal lands while the main thread is queueing commands in that executor or in its
  `cleanup()`, hangs there: the handler waits for the lock its own thread holds (1.72 and 1.73 the same).
  multiCMD's own handlers raise and never call the executor.
- Why: it needs the main thread never to take the lock (an inbox the dispatcher drains), new parts for every
  queued command; a re-entrant lock does not help, as `cleanup()` would then wait for a dispatcher that waits
  for the lock.
- Revisit when: a program's handler needs it.
- Approved: chief's decision, 2026-11-30 (C316), not the user's words: option (a), a known limitation.

### A call's commands wait while an earlier call's next command waits for its busy semaphore
- Kind: known limitation
- What the operator sees: on one `AsyncExecutor`, a call's commands wait while an earlier call's next command
  waits for its own busy semaphore, even when theirs is free: two calls each given a `sem` (a probe: 1.01 s
  where they could start at once); a call without `sem=` behind one given a `sem` (an executor of 4, call A with
  `sem=Semaphore(1)` running two `sleep 1`: call B starts at 1.00 s with three executor permits free); a `sem`
  or `sem=None` call behind one waiting for the executor's semaphore. 1.72 and 1.73 the same. Calls that all use
  the executor's semaphore wait only for it, and a call held at its own `max_threads` holds back no other call.
- Why: the one dispatcher waits on a command's permit; not waiting would mean polling a semaphore released from
  outside the executor, up to 0.1 s more for each start.
- Revisit when: an operator runs calls with separate semaphores on one executor and needs them side by side.
- Approved: chief's decision, 2026-11-30 (C317), not the user's words: option (a), a known limitation.

### An executor that was busy when the process forked runs nothing in the child
- Kind: known limitation
- What the operator sees: a program that forks while its `AsyncExecutor` has commands running or queued, and
  then calls `run_commands()` on that executor in the child, gets nothing run, and their return codes stay None:
  where commands were queued at the fork, `wait()` returns at once; where every permit was held by a running
  command and nothing was queued (the default `max_threads=1`, one command running), the child's dispatcher
  waits for a permit for good, so `wait()` without a timeout never returns. 1.73 the same. An executor idle at
  the fork works in the child.
- Why: the child inherits the dispatcher's flag, the queue, the lock and the permits held by threads that do not
  exist there; a reset needs a fork check at every entry and cannot restore a caller's own semaphore.
- Revisit when: a program needs an executor across a fork.
- Approved: chief's decision, 2026-11-30 (C319), not the user's words: option (a), a known limitation.

### A system clock set back during a wait can make an inactivity timeout late
- Kind: known limitation
- What the operator sees: from 1.80, a running command's thread waits each step on a timed lock. Where Python's timed lock
  waits count by the wall clock (every Python 3.6 to 3.10; 3.11 or later built on glibc before 2.30, as on CentOS 7 and
  Rocky 8; macOS before Python 3.14), a system clock stepped back by X while the thread waits one step makes that step X
  longer: an inactivity timeout (`timeout=`) fires up to X late, once, and so does the end of a command whose output
  stayed open after it exited. A stop and a normal end still wake the wait at once. Clocks kept by NTP or chrony are
  slewed, not stepped, in normal running. 1.79's own waits between steps (`_join`, the waits for a thread) already
  counted this way; its command wait did not. Read in CPython's source (3.6, 3.11 and 3.14); not run, as a container
  cannot set the clock.
- Why: the steps of plain sleep that a clock change does not touch would find a stop and the end of a command older than a
  second up to a 600th of its age later than 1.79 (at most 0.1 s; a stop on a 65 s command 72 ms instead of 11 ms).
- Revisit when: an operator reports a late timeout after a clock change, or Python on the sites' systems waits by the
  monotonic clock.
- Approved: chief's decision, 2026-12-13 (C674), not the user's words: option (A), a known limitation.

### On a Python without `_ctypes`, a start that meets the open-file limit fails at once, as in 1.80
- Kind: known limitation
- What the operator sees: from 1.81 a start that meets the open-file limit waits for descriptors, which on glibc with a
  Python before 3.14 needs `libgcc_s.so.1` loaded at import, through `_ctypes`. Where `_ctypes` or that library is
  missing (a Python built without the libffi headers lacks `_ctypes`; `python3 -c "import _ctypes"` with no output means
  it has it), no start waits: past the limit the extra commands fail at once with -1 and `Too many open files`, as in
  1.80 (measured on glibc 2.17, 2.31 and 2.41), and on Python 3.6 to 3.8 a thread that ends with every descriptor taken
  can abort the process, also as in 1.80 (from 1.85 also the thread of a serial call on the main thread). musl, macOS and Python 3.14 and later
  need no load, and starts wait.
- Why: the load needs `_ctypes` (or a C extension of our own, against the single-file rule), and waiting without the
  load aborted the process at exit in 236 of 240 exits, where 1.80 aborted none. `_imp.create_dynamic()` can load it too,
  tried for 1.85 and dropped: it takes a path, so it loads the system's own past `LD_LIBRARY_PATH`, and on a node with a newer
  gcc module a C++ extension imported later could then miss the symbol versions it needs.
- Revisit when: a site reports such a Python.
- Approved: chief's decision, 2026-12-13 (C695), not the user's words: option (A), a known limitation with the README
  sentence 1.81 has.

### Very many commands at once under a limit on processes can fail to start
- Kind: known limitation
- What the operator sees: under `ulimit -u`, a unit's TasksMax or a container's limit some commands of a very wide run fail at
  once with -1, `Resource temporarily unavailable` or `can't start new thread`. Of 500 `sleep 0.2` under a limit of 256, 20 to
  50 fail in most runs and about half in some, on a busy host; in 1.85 about half in most. On Linux none is stopped after its
  start for it but one that prints for the first time, or exits leaving something that holds its output open, while still no
  thread is to be had. Under `--sudo` the sudo that a stop starts for a command counts against the limit too: where none can
  start, the command runs on (of 193 commands under a tight limit about 140 did).
- Way out: `-m N` (`max_threads=N`): all 500 ran with 50.
- Why: the threads that wait count against the same limit, so waiting alone can stand still.
- Revisit when: somebody hits it and `-m N` does not help.
- Approved: chief's decision C1557, 2026-12-26 (not the user's words; to undo: "QM2 again"). Asked for: no. The sentence on
  `--sudo`: chief's decision C1729, 2026-12-28, not the user's words.

### An empty line after the program's own last line, when the exit cut a command short
- Kind: known limitation
- What the operator sees: when the exit cuts a shown command short (one starting, running or still being read as the
  hook began) and the program wrote its own last line after that command's line, the program's text lands on the
  command's open line (`firstlast`) and the exit adds one empty line after it. 1.81 did the same whenever it killed a
  running command; 1.82 and 1.83 also do it for a command still being read, where 1.81 left stdout without a final
  newline when the program wrote nothing (a `while read` loop drops such a last line).
- Why: the display writes each line newline first and cannot see what the program itself writes; only writing each line
  with its newline removes the open line, which changes every byte shown and the output after a Ctrl-C.
- Revisit when: an operator reports it, or the line format changes for another reason.
- Approved: chief's decision, 2026-12-14 (C735), not the user's words: option (A), a known limitation with one README
  line.

### On macOS before Python 3.10, a later atexit handler's command not waited for can end the program with SIGSEGV
- Kind: known limitation
- What the operator sees: on a Mac's Python 3.9.6 (the system's own `python3`), a program with an `atexit` handler
  registered before `import multiCMD` that starts a command with `wait_for_return=False` and returns at once dies of
  SIGSEGV in about 8 of 100 exits (1.83 8 of 96; 1.82 7 of 96, and 8 other aborts). Not seen on that Mac's Python 3.11,
  on Linux with Python 3.6 to 3.14, or when the command is started outside an `atexit` handler. The crash is
  in a thread with no Python state while the interpreter finalizes; 3.10 was not measured.
- Why: the crash is inside that Python's own finalization, which multiCMD cannot reach after its hook; Python 3.11 and
  later do not show it.
- Revisit when: a site reports it, or it shows on Python 3.10 or later.
- Approved: chief's decision, 2026-12-14 (C734), not the user's words: option (A), a known limitation for Python
  before 3.10 on macOS with one README line.
