# multiCMD

Run many commands at the same time — from the shell or from Python.

`multiCMD` is a small, dependency-light helper (a single `multiCMD.py` module) for
launching and supervising multiple subprocesses concurrently. It streams each
command's output in real time (optionally colorized per command), captures
stdout/stderr/return codes, supports per-command inactivity timeouts, and can
expand range patterns like `host[1-10]` into many commands at once.

It works both as a command-line tool and as an importable wrapper around
`subprocess` for your own automation scripts.

## Features

- Run a batch of commands in parallel with a bounded pool of worker threads.
- Live output that stays readable in parallel runs: `[#]` prefixes, per-command colors on a terminal, and progress lines that redraw in place.
- Capture `stdout`, `stderr`, return code and timing per command via the `Task` object.
- Per-command **inactivity timeout** that kills the command and everything it started (see [Timeout semantics](#timeout-semantics)).
- Range/pattern expansion: `host[1-3]`, `[01-03]`, `[a-f]`, `[A-C]`, `[1-2,a-b]`, variables, and `{...}` expressions.
- Commands from files or stdin (`-f`), `{}` templates filled from a list (`-a`), a `--dry-run` preview, and an end-of-run summary.
- pty mode, so commands print live instead of in buffered bursts.
- Fire-and-forget async mode (`wait_for_return=False`) plus an `AsyncExecutor` for managing long-lived batches.
- Optional `sudo` wrapping, and an opt-in shell mode for pipes and redirects.
- No third-party runtime dependencies; requires Python >= 3.6.

## Install

```bash
pip install multiCMD
```

This installs the module and three equivalent commands:

```bash
mcmd
multiCMD
multicmd
```

You can also just drop `multiCMD.py` into your project and import it directly.

On a Mac, `pip` stops at an upgrade from, or an uninstall of, 1.83 and earlier with `No such file or directory: .../bin/multicmd`
([reported to pip](https://github.com/pypa/pip/issues/14550)).
Remove that file if it is still there and run the same command again, once: later releases have a wheel for macOS, with which both
go through. With `pipx`, uninstall and install again; `uv` needs none of this. On a case-sensitive volume that wheel has no
`multiCMD`: use `multicmd`.

## Command-line usage

```bash
$ mcmd -h
usage: mcmd [-h] [-p] [-t SECONDS] [-m max_threads] [--sudo] [-q] [-n]
            [--shell] [-e NAME=VALUE] [-f FILE] [-a FILE] [--summary |
            --no-summary] [--no-prefix] [--no-color] [--pty | --no-pty] [-V]
            [command ...]

Run multiple commands in parallel

positional arguments:
  command               commands to run ( with -a: templates, {} is replaced
                        by each input line )

options:
  -h, --help            show this help message and exit
  -p, --parse           Parse ranged input and expand them into multiple
                        commands
  -t, --timeout SECONDS
                        kill a command after SECONDS with no output at all ( 0
                        = never, the default )
  -m, --max_threads max_threads
                        maximum number of commands to run at once ( 0 = all,
                        as far as ulimit -n lets them )
  --sudo                use sudo for commands ( sudo -v asks first; they run
                        as sudo -n on a terminal, or where sudo -v failed )
  -q, --quiet           quiet mode: hide command output ( the summary still
                        shows )
  -n, --dry-run         print each command, quoted, instead of running it
  --shell               run each command through /bin/sh -c ( pipes, ;, > and
                        globs work )
  -e, --env NAME=VALUE  set NAME to VALUE in the environment of every command
                        ( repeatable ); NAME alone removes it
  -f, --file FILE       read commands from FILE, one per line ( - for stdin;
                        blank lines and # comments are skipped )
  -a, --arg-file FILE   run each command template once per line of FILE, with
                        {} replaced by the line ( - for stdin )
  --summary             list every command in the end-of-run summary (
                        default: only failed ones )
  --no-summary          do not print the end-of-run summary
  --no-prefix           do not prefix output lines with [#] when commands run
                        at once
  --no-color            do not color output lines per command
  --pty                 give commands a pseudo-terminal so they print live (
                        default when stdout is a terminal )
  --no-pty              give commands plain pipes
  -V, --version         show program's version number and exit

exit status:
  0      every command succeeded, or --dry-run
  N      one command: its own exit code ( killed by signal S: 128+S )
  N      several commands: how many failed, capped at 101
  2      usage error
  130    interrupted with Ctrl-C ( 128+S after SIGTERM / SIGHUP / SIGQUIT )
  141    stdout closed ( `mcmd ... | head` ): commands stopped, ended by SIGPIPE ( 1 on Windows )
```

### Examples

Run two commands sequentially (default `--max_threads 1`):

```bash
mcmd "echo hello" "echo world"
```

Run them concurrently:

```bash
mcmd -m 4 "echo hello" "echo world"
```

Expand a range into many commands and run 8 at a time:

```bash
mcmd -p -m 8 "ping -c1 192.168.1.[1-254]"
```

Kill any command that goes silent for more than 30 seconds (along with everything it started):

```bash
mcmd -t 30 -m 16 "long-running-task [1-100]"
```

Run with `sudo` (falls back gracefully if `sudo` is unavailable or you are already root):

```bash
mcmd --sudo "systemctl restart myservice"
```

`sudo -v` asks for the password first, on the terminal, when `mcmd` runs in its foreground. Each command then runs as
`sudo -n` wherever there is a terminal, so one that sudo would still ask a password for (`timestamp_timeout=0`, a
remembered password that ran out mid-run, a run in the background) fails at once with `sudo: a password is required`
instead of waiting at a prompt nobody can answer. With no terminal (cron, `ssh` without `-t`) `sudo -v` decides: where it
signs in (NOPASSWD for all, an askpass helper, a sign-in with no question) the commands run as plain `sudo`; where it
fails, as `sudo -n`, so on sudo 1.8.23, 1.9.5 and 1.9.16 pam_faillock counts at most one failed login per call (one `mcmd`
run, or one `run_commands` call: the one from `sudo -v`), and sudo 1.9.9 counts each command. Off POSIX there is no
`sudo -v`: the commands run as plain `sudo`. Where `sudo -v` signs in but a command needs a password
(every rule NOPASSWD and the command outside them), each refused command still counts one failed login, as before
([limitations](docs/limitations.md#where-sudo--v-needs-no-password-but-a-command-does-each-refused-command-counts-as-a-failed-login)).

On Linux with Python 3.11 or newer a timeout, a stop, a Ctrl-C or the end of the program also ends a command under `--sudo` with
its process group: where your signal does not reach it (on sudo 1.8.23, CentOS 7, none does), sudo sends it
(`sudo -n timeout 9 /bin/kill ...`, a line in its log). A stop of very many commands takes a while, as each needs a sudo of its
own: in 1.87, 300 on two cores of CentOS 7 held a Ctrl-C for 5 s where sudo refuses and 9 to 11 s where it allows, and the end of
the program for 9 to 12 s; where sudo refuses, 1.88 asks once more and takes somewhat longer
([limitations](docs/limitations.md#a-stop-of-very-many-commands-under---sudo-takes-seconds-longer)). What can still run on as
root: a command where sudo wants a password for that or your rules do not allow it, one on macOS or on Python before 3.11, a
shell's background job at a terminal where sudo runs with `use_pty`
([limitations](docs/limitations.md#a-stop-may-not-reach-a-command-under---sudo)), and on sudo 1.9.9 (Ubuntu 22.04) every one that
your own signal does not stop: nothing is sent through that sudo
([limitations](docs/limitations.md#on-sudo-199-a-password-sudos-refused-commands-count-as-failed-logins)). An `mcmd` that is root
stops them all: `sudo "$(command -v mcmd)" ...`.

Preview what a range expands to without running anything:

```bash
mcmd -n -p "ping -c1 192.168.1.[1-5]"
```

Run one command per host from a file, 16 at a time:

```bash
mcmd -m 16 -a hosts.txt "ssh {} uptime"
```

Run a list of jobs from stdin:

```bash
generate_jobs | mcmd -m 8 -f -
```

Use pipes and redirects:

```bash
mcmd --shell -m 4 "dmesg | tail -n 5" "journalctl -n 5 > /tmp/j.log"
```

> Each positional argument is one command. It is split into arguments with shell
> quoting rules (`shlex`), but not run through a shell unless you pass `--shell`.
> With `-m/--max_threads > 1`, at most that many commands run at once, each with up to two
> threads draining its output. `-m 0` (and `max_threads=0` in `run_commands`, the default of `ping()`) runs them all at
> once, as far as the open-file limit (`ulimit -n`) lets them: on pipes a running command holds two descriptors, so
> about 500 run at once under a limit of 1,024 (about 1,000 on a pty, which holds one), and the rest start as others end
> (stderr says so once, unless `-q`). A start that waits has no time limit of its own: it can wait as long as other commands
> of multiCMD's run, and a command runs until its output ends or its inactivity timeout (`-t`, `timeout=`) kills it (a
> background child that keeps the output open holds it); a stop or Ctrl-C ends the wait, and so does the program's exit,
> except that a call on a thread that is not a daemon holds the exit as any call that has not returned does (a Ctrl-C ends
> it). Raise `ulimit -n` to run more at once. When the limit is the process's own, a start fails (`Too many open files`)
> only when no other command is left to give descriptors back. With a Python before 3.14 on glibc where `_ctypes`
> or `libgcc_s.so.1` is missing, multiCMD cannot load that library at import, and a start that meets the limit fails at
> once, as in 1.80. Under a limit on processes (`ulimit -u`, a unit's TasksMax, a container) some commands of a very wide run
> can fail to start: give a smaller `-m`
> ([limitations](docs/limitations.md#very-many-commands-at-once-under-a-limit-on-processes-can-fail-to-start)).
> `stdin` is connected to `/dev/null` — multiCMD does not feed input to commands.

### Exit status

| Situation | Exit code |
|---|---|
| Every command succeeded, or `--dry-run` | `0` |
| Exactly one command (after `-p` expansion and input files) | its own exit code; killed by signal N → `128+N` |
| Several commands | the number that failed, capped at `101` |
| Usage error (bad option, unbalanced quote, no commands) | `2` |
| Ctrl-C | `130` (`128+N` after SIGTERM / SIGHUP / SIGQUIT, the last from `Ctrl-\`) |
| stdout has no reader (`mcmd ... \| head`) | ended by SIGPIPE, which a shell reports as `141`; `1` on Windows |
| stdout fails otherwise (a full disk; a terminal that hung up, on a job its hang-up does not signal) | the commands' own status, as if it had not: every command runs, and one line on stderr says the output was lost (unless stderr is the same dead target, as with `> log 2>&1` on a full disk: then the log just stops) |

A Ctrl-C, `Ctrl-\`, SIGTERM or SIGHUP stops the commands at once. Where a write to stdout is not through within 1 s after the
commands are stopped (a pager left on its first page, a reader that slow), `mcmd` ends without it, and that output is lost.

### Input files and templates

`-f FILE` reads one command per line (blank lines and `#` comments are skipped, a comment behind a command too, as in a
shell script).
`-a FILE` turns each positional command into a template and runs it once per line of
FILE, with `{}` replaced by the line; a template without `{}` gets the line as its
last argument. `-` reads stdin. The line always stays one argument, and with `-p` only
the template is range-expanded, never the line.

With `--shell`, an `-a` line is never pasted into the shell code: it is passed to
`/bin/sh -c` as `"$1"`, so `{}` may be written bare, as `"{}"` or as `'{}'`, and is one
argument either way. Only straight inside `$(( ))` it becomes a number, which mcmd reads itself and
writes in decimal: the line has to be a whole number, as `-3` or `0x1F`, and `08` and `010` are 8
and 10 (`seq -w`). Digits or a base next to the `{}` belong to its number (`{}000`, `10#{}`);
right behind a name, `$v` or `$( )` it is none (`${v}{}`). Where there is no whole number, the command
does not run, says so and exits 2. Whatever else reads the argument, or a piece of it, as code or as
a sum still does (`eval`, `sh -c`, a command for `ssh`, `let` and the shell's other arithmetic, a
`$( )` inside `$(( ))`): put only lines you trust there. A dry run shows this as
`/bin/sh -c 'echo "$1"' mcmd LINE`.

### Output in parallel runs

When more than one command can run at once, each output line starts with `[#]` (the
command's position, the same `#` the summary shows), and on a terminal each command
gets its own color. `--no-prefix` and `--no-color` (or the `NO_COLOR` environment
variable) turn them off. A command's `\r` progress line redraws in place; if another
command printed in between, the update starts a new line instead of overwriting it.

When the run ends with more than one command, mcmd prints a summary: a table of the
failed commands (all of them with `--summary`) and a tally line. `-q` hides command
output but keeps the summary; `--no-summary` hides it too.

### pty mode

Many programs buffer their output in 4–8 KB blocks when it goes to a pipe, so they
look stuck and then print in bursts. When mcmd's own output is a terminal (and `-q` is
not set), commands get a pseudo-terminal instead, so they print line by line.
stdout and stderr are then merged, programs may print colors and progress bars, and
`PAGER`/`GIT_PAGER` are set to `cat` so nothing waits for a keypress. Use `--no-pty` to
turn it off, or `--pty` to force it. In Python, pass `pty=True`. POSIX only.

## Range / pattern expansion (`-p` / `parse=True`)

When parsing is enabled, bracketed patterns are expanded into the cartesian
product of all options:

| Pattern              | Expands to                                  |
| -------------------- | ------------------------------------------- |
| `host[1-3]`          | `host1`, `host2`, `host3`                   |
| `host[01-03]`        | `host01`, `host02`, `host03` (zero-padded)  |
| `item[a-c]`          | `itema`, `itemb`, `itemc`                   |
| `v[a-f]`             | `va` … `vf` (hex range)                      |
| `x[1-2,a-b]`         | `x1`, `x2`, `xa`, `xb` (comma list)          |
| `[1-2]-[a-b]`        | `1-a`, `1-b`, `2-a`, `2-b` (multiple groups) |
| `host[A-C]`          | `hostA`, `hostB`, `hostC` (case kept)       |
| `n[08-0b]`           | `n08`, `n09`, `n0a`, `n0b` (hex, padded)    |
| `n[8-B]`             | `n8`, `n9`, `nA`, `nB` (a digit to A-F: hex) |
| `[web1\:8080]`       | `web1:8080` (`\:` is a literal colon)        |
| `[n:3]host[1-n]`     | `host1`, `host2`, `host3` (variables)        |
| `host[{2+3}]`        | `host5` (`{...}` is evaluated as Python)     |

Notes:

- Decimal padding follows the **shorter** endpoint, so `[0-10]` yields
  `0..10` (unpadded) while `[01-10]` yields `01..10`.
- A range counts up. What would count down stays as it is written: `run[10-5]` is `run10-5`, and `[db-1]` and `[1e-5]`, which
  read as hexadecimal, are `db-1` and `1e-5`.
- `name:value` inside brackets assigns a variable (the bracket itself produces
  no output) that later brackets can reference.
- Variables are shared by the commands of one call (one `mcmd` run, one `run_commands`
  call) and never leak into the next.
- `name:value` is an assignment only with exactly one `:` and a valid name before it;
  IPv6 addresses like `[fe80::1]` pass through, and `\:` gives a literal colon.
- `{expr}` is evaluated as a Python expression with the current variables in
  scope. Only use this with trusted input.

## Python API

```python
import multiCMD

# Run a single command, return its stdout lines
out = multiCMD.run_command(["echo", "hello"], quiet=True)
# -> ["hello"]

# Run several in parallel
results = multiCMD.run_commands(
    [["echo", "hello"], ["echo", "world"]],
    max_threads=4, quiet=True,
)
# -> [["hello"], ["world"]]
```

### Getting return codes and the full `Task`

```python
# Just the return code
rc = multiCMD.run_command(["false"], return_code_only=True, quiet=True)  # -> 1

# The full Task object (command, returncode, stdout, stderr)
task = multiCMD.run_command(["echo", "hi"], return_object=True, quiet=True)
print(task.returncode, task.stdout, task.stderr)  # 0 ['hi'] []
```

### Shell mode, prefixes, colors and pty

```python
multiCMD.run_command("dmesg | tail -n 3", shell=True)            # run through /bin/sh -c
multiCMD.run_commands(cmds, max_threads=8, prefix=True)           # [#] on each line
multiCMD.run_commands(cmds, max_threads=8, color=False)           # never color
multiCMD.run_command(["python3", "train.py"], pty=True)           # live output, stderr merged
```

### Environment per call

```python
multiCMD.run_command(["xfs_info", "/data"], extra_env={"LC_ALL": "C"})      # add / override variables
multiCMD.run_command(["env"], extra_env={"HTTP_PROXY": None})               # None removes one
multiCMD.run_command(["env"], env={"PATH": "/usr/bin", "HOME": "/tmp"})     # the whole environment, as subprocess's env
```

`env` is the whole environment of the command, as `subprocess`'s `env` ( names and values
are `str`; on POSIX `bytes` and `os.PathLike` work too ). `extra_env` is applied on top of the
inherited environment, or of `env` when both are given; a `None` value removes the variable,
and an empty `extra_env` is the same as none. "Inherited" is `os.environ` as the process holds
it when the command starts: a variable set behind Python's back ( `os.putenv`, `os.unsetenv`, a
C library's `setenv` ) reaches commands started without `env` / `extra_env`, not the ones
given them. An inherited variable with an empty name ( a corrupt `environ` entry such as `=x` ) is left out of the environment of a command given `env` / `extra_env`, and out of an `env` copied from `os.environ`; an empty name in `extra_env` is a `ValueError`. Names are case-insensitive on Windows, so `extra_env={"Path": ...}` replaces `PATH`
there. On POSIX a command is looked up in the `PATH` of the environment it gets, on every Python
version; Windows searches the calling process's `PATH` whatever the command's environment says.
Before Python 3.11 the launcher starts in this process's environment and is handed the command's on
top of it, so the two together must fit the system's argument limit ( `getconf ARG_MAX`; 2 MiB on Linux
with the default stack, 128 KiB for one string: before Python 3.11 an entry travels as `_MULTICMD_ENV_<i>=NAME=VALUE`, 15 bytes
plus the digits of `i` more than its `NAME=VALUE` ); one that does not fit fails with return
code 126, `Argument list too long`, on every Python.
On Python 3.7-3.10 a command started with
neither `env` nor `extra_env` still gets the `LC_CTYPE=C.UTF-8` that interpreter's locale coercion
sets in a C locale ( as before ); a command given one of them gets exactly the environment described.
Both are per command: they never change `os.environ` and never reach another command, so
concurrent commands each see their own. `AsyncExecutor` takes them too, as defaults a call
overrides. `sudo` resets the environment by default, so with `use_sudo` they may not reach the
command. On the command line: `mcmd -e LC_ALL=C -e UNSET_ME "cmd"`; `-n` shows them as
`env LC_ALL=C cmd` ( `env -i ...` for a whole environment ).

### Descriptors a command inherits

```python
fd = os.open("out/file", os.O_WRONLY)                                       # a file this process holds
multiCMD.run_command(["cp", "src/file", "/dev/fd/%d" % fd], pass_fds=(fd,))  # cp writes it through its own copy
```

`pass_fds` names descriptors the command inherits, at the same numbers, as `subprocess`'s `pass_fds`
( POSIX only ). It takes an int, an object with `fileno()`, or an iterable of either; the default
passes nothing, and every descriptor past 2 is closed in the command, as before. It is checked
before anything runs: a negative, `bool` or closed descriptor is a `ValueError`, and so are 0 to 2
(the command's own stdin, stdout and stderr) and any off POSIX. multiCMD neither closes nor
duplicates them, so keep them open until the command has started ( with `wait_for_return=False`
or `AsyncExecutor`, until its task's `start_time` is set ).
The command opens its own copy by name: `/dev/fd/N` ( on Linux `/proc/self/fd/N`, a new open of the
file; on macOS a `dup` that shares the offset and ignores the open's flags ). With `use_sudo`, sudo
closes descriptors past 2 unless its policy lets the caller keep them ( `sudo -C`,
`closefrom_override` ); with `shell=True` the shell inherits them too. `AsyncExecutor` takes it as a
default a call overrides. There is no command-line form: nothing on a command line holds a
descriptor.

`raise_error=True` raises `multiCMD.CommandError`; its `.tasks` holds the failed `Task`
objects and its message lists each one with its return code and last error line.
`Task` also records `start_time`, `end_time` and `duration`. With `dry_run=True` nothing
runs; each command is printed once, quoted so it can be pasted into a shell.
A command that is not found (return code 127), cannot be executed (126) or that multiCMD
itself could not run (-1, `task._error`) says why in its `task.stderr`; multiCMD also
prints a line saying so on stderr, unless `quiet=True`. Before Python 3.11 the exec of a
command given by its path, or of a file found in `PATH` that may not be executed, happens in
the launcher's process: it exits 127 / 126 with the reason as the command's own stderr, which
then shows with the command's output ( unless quiet ) instead of as a line of multiCMD's own.

### Asynchronous / fire-and-forget

Use `quiet=True` with `wait_for_return=False` to launch commands on daemon
threads. The returned `Task` objects are updated in place as commands finish:

```python
tasks = multiCMD.run_commands(
    [["sleep", "2"], ["sleep", "1"]],
    max_threads=2, quiet=True,
    wait_for_return=False, return_object=True,
)
# tasks[i].returncode is None until that command completes; tasks[i].thread.join(timeout)
# waits for one command ( a command whose thread could not start fails with -1, its thread already done )

# Later, block until everything launched this way has finished:
multiCMD.join_threads()
```

For managing larger or repeated batches, use `AsyncExecutor`:

```python
ex = multiCMD.AsyncExecutor(max_threads=8, timeout=30, quiet=True)
ex.run_command(["./worker", "--job", "1"])
ex.run_commands([["./worker", "--job", "2"], ["./worker", "--job", "3"]])
ex.join()                 # wait and print any failures
print(ex.get_return_codes())
print(ex.get_results())
```

`run_command(s)` returns right away and queues the commands. `wait()`, `join()` and
`stop()` wait until everything is done by default; a `timeout=` is one overall limit in
seconds (the constructor's `timeout` is only the per-command inactivity timeout). `wait()`
returns the threads still running; like `runningThreads`, it may list one that finished as it returned.
`AsyncExecutor` takes the same `shell`, `prefix`, `color` and `pty` options as
`run_commands`, as constructor defaults or per call. One dispatcher thread
starts each queued command only after taking a permit from the semaphore, so with a
limit the executor holds at most one thread per permit plus the dispatcher, however many
commands are queued. An executor given no semaphore, with `max_threads=0` (or less, or
`inf`), has no limit of its own, as for `run_commands`. A `max_threads` given to one call limits that
call within the semaphore it uses (the executor's, or a `sem` given to the call; with
`sem=None`, the call's own `max_threads`, or the executor's `max_threads` when it gives
none), never past it, and holds back no command of another call. A call's commands start
in their order. A `max_threads` below 1 (or `inf`) is no limit; any other value that is
not a whole number is a `TypeError`, in a call (`None` there means not given) and in a
constructor that makes the semaphore.
A command's `task.thread`
is `None` until it starts, and goes back to `None` once it has finished and the
executor has joined its thread, so a
large batch does not keep a `Thread` object per finished command. `stop()` skips
commands that have not started yet, and so does a Ctrl-C ( or an error ) that interrupts
`run_command(s)`, for that call's commands.

### Range expansion from Python

```python
multiCMD.run_commands([["echo", "[0-10]"]], quiet=True, parse=True)
# -> [["0"], ["1"], ..., ["10"]]
```

### Using sudo

```python
multiCMD.set_sudo(True)            # validates sudo is present and you aren't root
multiCMD.run_command(["systemctl", "restart", "nginx"])
# or per-call:
multiCMD.run_command(["id"], use_sudo=True)
```

If `sudo` is not on `PATH`, the request is ignored with a warning instead of failing. As root, `set_sudo(True)` (and so
`mcmd --sudo`) is ignored silently, but `use_sudo=True` on a call still runs `sudo`. On a terminal the commands run as
`sudo -n`, after a `sudo -v` that asks for the password in the terminal's foreground; with no terminal `sudo -v` decides
between plain `sudo` and `sudo -n` (as for `mcmd --sudo` above).

## Timeout semantics

`timeout` is an **inactivity timeout**, not a maximum total runtime. A command is
killed once it has produced **no output at all** on stdout or stderr for `timeout`
seconds. Any byte counts, including a progress line redrawn with `\r` and a partial
line without a newline. A command whose output waits to be read is not silent: a pager left on
its first page, a terminal held with Ctrl-S or a stopped `mcmd` does not time it out (not on Windows).

On timeout, the command **and everything it started** are killed, the task's return
code is set to `124`, and `Timeout!` is appended to its stderr. `timeout=0` (the
default, in the API and on the command line) disables it, and so does `None`.

## Process groups and signals

Every command runs in a process group of its own, so a timeout, `stop()` or Ctrl-C reaches the
whole process tree, not just the first process. On Python 3.11+ this uses `Popen(process_group=0)`;
older Pythons start the command through a tiny exec wrapper. A command that reads the terminal fails
at once instead of hanging: multiCMD blocks SIGTTIN/SIGTTOU for it, and `mcmd` also ignores them,
which every command inherits through any shell. A `sudo` of your own inside a command is the
exception: it stops, or under `mcmd` prints its prompt over and over, until a Ctrl-C. Use `--sudo` /
`use_sudo`, or run `sudo -v` first.

Signals sent to your program's group do not reach the commands, so multiCMD stops them itself. One
Ctrl-C (or a SIGTERM handler's `sys.exit()`) in a call waiting on the main thread, `join_threads()`
and `AsyncExecutor`'s `wait()`, `join()` and `stop()` included, stops its commands (`join_threads()` with no list:
those of the fire-and-forget threads tracked when the Ctrl-C lands; with a list, only those threads'), skips the
queued ones and re-raises, giving them up to 5 s to exit; a second Ctrl-C ends that wait at once. `mcmd` stops its
commands on SIGTERM / SIGHUP / SIGQUIT (unless started with them ignored, as under `nohup`), and when its stdout
has no reader (see [When stdout fails](#when-stdout-fails)). At interpreter exit
the commands still running are killed (a Ctrl-C while that waits for them kills them at once), and a command queued, or
waiting for descriptors, on one of multiCMD's threads fails (-1,
"not started: the interpreter is exiting") instead of outliving the program. Output of the commands asked for before the
exit shows while the exit hook stops them, and once the hook has run nothing more of it shows, what a finished command
left running included; when the hook cut such a command short (one starting, running or still being read), it ends the
last line with a newline (when the program wrote a line of its own after that command's, an empty line follows:
[limitations](docs/limitations.md#an-empty-line-after-the-programs-own-last-line-when-the-exit-cut-a-command-short)). A
command the exit cut or killed prints no failure line, no closing line of dashes and no
`Process exited` line; tasks record it all. A call made on the main thread from an `atexit` handler after the hook runs
as usual, and shows its commands while it waits for them; one it does not wait for (`wait_for_return=False`) runs
quiet, and so do an `AsyncExecutor`'s commands, waited for or not (its dry runs too). `join()`'s report and the lines of
`run_commands(dry_run=True)` still show. A command from a `__del__` that runs later still, as the interpreter ends, fails
(-1; an `AsyncExecutor`'s call raises `RuntimeError`): no thread starts then. On macOS with Python before 3.10, such an
`atexit` handler that starts a command without waiting and returns at once can end the program with SIGSEGV
([limitations](docs/limitations.md#on-macos-before-python-310-a-later-atexit-handlers-command-not-waited-for-can-end-the-program-with-sigsegv)).
A program that handles SIGTERM itself, or runs
multiCMD from its own threads (where Ctrl-C never arrives), can call `multiCMD.kill_all()` from its
handler. A command not seen to exit a second after SIGKILL is no longer tracked; its pid is named on
stderr, unless quiet. A child made by `os.fork()` stops none of its parent's commands, at its exit or with `kill_all()`;
it stops its own.

multiCMD never touches SIGINT's handler (`mcmd` sets its own SIGTERM / SIGHUP / SIGQUIT handlers, ignores SIGTTIN / SIGTTOU and sets
SIGCHLD back to its default, nothing else). A program whose parent ignores SIGCHLD does that last itself, or every command
exits 0 for it, as for `subprocess`: `signal.signal(signal.SIGCHLD, signal.SIG_DFL)`. What your handler raises while a call waits for its commands is handled as a Ctrl-C.

Python raises a Ctrl-C on the main thread only, and no command starts or runs there (but for a `sudo -v` or `-V` before `--sudo`
commands): a call made there runs its commands on threads of multiCMD's, one at a time too, and waits. So a Ctrl-C lands in the
wait, never in the middle of a start.

In the first milliseconds of a fire-and-forget batch (`wait_for_return=False`) a first Ctrl-C can be dropped, about 1 in 700
of those that land there on 3.12 and 3.14: Python ignores an exception raised in a weakref callback and prints "Exception
ignored", the program goes on, and the next Ctrl-C works.
For programs that use `AsyncExecutor` (no cas tool does): on Python 3.6-3.9 and 3.14 a Ctrl-C at one instruction of its
`run_commands()` or `cleanup()` can leave its lock held, which hangs that executor if the program keeps going; a `wait()` on
another thread can return before a command
another thread's `run_commands()` is still starting; a signal handler that calls the executor while its own thread is inside
it waits for good; a call's commands can wait behind an earlier call's command whose own semaphore is busy; and an executor
busy at a `fork()` runs nothing in the child.
These and the other known limits are in [docs/limitations.md](docs/limitations.md).

## When stdout fails

<!-- Each cell's tests ( tests/ ): mcmd, reader quit: test_cli_closed_stdout.py ( test_a_reader_that_quits_ends_the_cli_by_sigpipe_and_stops_its_commands,
test_a_reader_that_quits_while_the_commands_print_nothing_ends_the_cli_at_once ), test_cli_failed_stdout.py ( test_a_socket_its_peer_reset_ends_the_cli_by_sigpipe_and_stops_its_commands ).
Library, reader quit: test_reader_quit.py ( test_a_program_whose_reader_quit_stops_its_command_and_gets_broken_pipe_error, test_shown_calls_fanned_out_over_the_programs_threads_all_end,
test_a_shown_command_that_prints_nothing_runs_whoever_met_the_reader_quitting_first, test_the_last_words_of_a_command_that_then_ends_are_only_lost,
test_a_second_piece_of_output_at_half_the_window_is_still_last_words, test_a_second_piece_of_output_at_one_and_a_half_times_the_window_stops_the_call,
test_last_words_that_arrive_at_once_are_only_lost, test_a_call_of_commands_that_each_print_once_runs_them_all_and_returns,
test_output_without_line_ends_that_keeps_coming_stops_its_call, test_a_command_that_exits_and_leaves_a_follower_holding_its_output_stops_its_call,
test_a_shown_dry_run_whose_reader_quit_raises,
test_a_shown_dry_run_made_after_the_reader_quit_raises, test_output_shown_before_the_quit_does_not_count_against_the_last_words,
test_commands_nobody_waits_for_are_stopped_and_their_tasks_say_so, test_a_quiet_call_never_looks_at_stdout ).
mcmd, other failed write: test_cli_failed_stdout.py ( test_a_terminal_that_hung_up_loses_the_output_and_every_command_runs, test_a_full_disk_under_stdout_loses_the_output_and_every_command_runs ).
Library, other failed write: test_reader_quit.py ( test_any_other_failed_write_still_loses_only_the_output ), test_cli_failed_stdout.py ( test_the_library_runs_every_command_when_stdout_fails,
test_a_program_that_imports_multicmd_still_meets_the_failed_write_at_exit, test_a_sys_stdout_the_program_closed_loses_the_output_and_every_command_runs ).
Closed at start: test_cli_failed_stdout.py ( test_a_stdout_closed_at_start_drops_the_output_and_every_command_runs, test_the_library_runs_every_command_with_stdout_closed_at_start ). -->

| What happened to stdout | `mcmd` | A program that imports multiCMD |
|---|---|---|
| Its reader quit (`... \| head`, a socket its peer closed or reset) | Stops every command as a Ctrl-C does and ends by SIGPIPE (141; 1 on Windows), with nothing on stderr | A shown command whose output keeps coming after the quit is stopped, and so is the rest of its call: its queued commands are skipped and, if it waits, the call raises `BrokenPipeError`. A call whose commands print nothing more, or only their last words (all within 1 s), runs them all to their end, queued commands included. A quiet call never looks at stdout. A `sys.stdout` that the program puts in its place is written to again, and a call that shows there is not stopped for the first one's reader |
| Any other failed write (a terminal that hung up, a full disk; in a program, a `sys.stdout` it closed) | The output is dropped from then on, one line on stderr says so if stderr can still take it, every command runs, and the exit status is the commands' own | The same, and nothing is raised; a `sys.stdout` that the program puts in its place is written to again; the program's own writes still meet the error (a library does not redirect its caller's stdout) |
| Closed at start (`>&-`) | The output is dropped silently; every command runs | The same (`sys.stdout` is `None`) |

On Linux and macOS, with stdout on a pipe, `mcmd` asks the pipe as it waits, so a command that prints nothing more is
stopped too (`mcmd 'sleep 4' | head -2` ends at once); with any other stdout (a socket, as ksh93 on Linux builds its
pipelines), and on Windows, it learns that its reader quit from its next failed write. A run that must outlive its terminal
or its connection: `nohup mcmd -q ... > log 2>&1 &`. In a program, a cleanup that must run whatever stdout does passes
`quiet=True`. The exceptions, with their evidence, are in [docs/limitations.md](docs/limitations.md).

## Key functions and objects

```python
run_command(command, timeout=0, max_threads=1, quiet=False, dry_run=False,
            with_stdErr=False, return_code_only=False, return_object=False,
            wait_for_return=True, sem=None, use_sudo=..., raise_error=False,
            prefix=False, color=None, pty=False, shell=False, env=None, extra_env=None,
            pass_fds=())

run_commands(commands, timeout=0, max_threads=1, quiet=False, dry_run=False,
             with_stdErr=False, return_code_only=False, return_object=False,
             parse=False, wait_for_return=True, sem=None, use_sudo=...,
             raise_error=False, prefix=False, color=None, pty=False, shell=False,
             env=None, extra_env=None, pass_fds=())

ping(hosts, timeout=1, max_threads=0, ...)   # whether each answered: True, False, or None where it is not known
join_threads(threads=..., timeout=None)      # join fire-and-forget threads
kill_all(sig=None)                           # stop every running command and what it started
set_sudo(use_sudo)                           # enable/disable sudo globally

class Task:          # command, returncode, stdout, stderr, start_time, end_time, duration
class CommandError:  # raised by raise_error=True; .tasks = the failed Tasks
class AsyncExecutor: # run_command(s), wait, join, stop, cleanup, get_results, get_return_codes;
                     # takes the options above, env / extra_env / pass_fds as defaults a call overrides
```

The module also bundles a few terminal/formatting helpers used internally and
reusable on their own: `pretty_format_table`, `parseTable`, `print_progress_bar`,
`format_bytes`, `get_terminal_size`, `input_with_timeout_and_countdown` (its prompt goes to
stderr, once: `Please enter your selection [60 s, until 14:03:20]: `), and `slugify`.
A progress bar counts its blocks as one column each, so a terminal set to draw East Asian ambiguous-width
characters wide wraps it ([docs/limitations.md](docs/limitations.md)).

## Platform support

Linux and macOS are fully supported. Windows is best-effort and untested: commands run
and time out, but a timeout or stop only reaches the first process, pty mode is not
available, and shell mode needs command strings (`-a` with `--shell` is not supported).

## Development

Run the test suite with [pytest](https://pytest.org):

```bash
pip install pytest
pytest                 # full suite under tests/
pytest -m "not slow"   # skip intentional sleep-heavy cases
```

`test_expand_ranges_perf.py` is a manual performance microbenchmark and is not collected by pytest. So is
`test_watch_perf.py`, which compares how two versions of `multiCMD.py` wait for a running command
(`python3 test_watch_perf.py` with no arguments says how).
`scripts/realsudo.py` runs `--sudo` against real sudo (1.8.23, 1.9.5, 1.9.9, 1.9.16) in Docker, with pam_faillock on, and
prints a table of what each version of `multiCMD.py` given to it did (`python3 scripts/realsudo.py` says how).

## Upgrading to 1.88 from 1.87

- Changed, library: `input_with_timeout_and_countdown()` draws its prompt once and says until when it waits:
  `Please enter your selection [60 s, until 14:03:20]: ` (from a timeout of a day on, with the date). Up to 1.87 it drew the line
  again each second with the seconds left (`[59s]: `), putting the cursor back onto what you were typing. A log of stderr now
  holds the question once (1.87: once for each second); a program that waits for the text `[60s]: ` (`expect`) needs the new one.
  The answers are the same. After a Ctrl-Z and `fg` it is not drawn again, as with the shell's `read -p`.
- Fix: a stop under `--sudo` could, rarely, leave one of several hundred commands (likely a sudo that signalled late, on a very
  busy host): the SIGKILL is sent once more to what is still there. Where sudo refuses, that asks it once more for each command:
  one more line in its log and, with `Defaults noninteractive_auth`, one more failed login.
- Fix: with `pass_fds`, a command was refused with `descriptor N is not open`, and did not run, although the descriptor was open,
  where its file system could not answer for it (a FUSE or network mount, a file removed meanwhile); a share that is gone could
  hold the call up. Whether a descriptor is open is asked of the program itself now.

## Upgrading to 1.87 from 1.86

- Fix, on Linux with Python 3.11 or newer: with `--sudo` / `use_sudo`, a timeout, a stop or a Ctrl-C ends the command with its
  process group. Up to 1.86 it could run on as root: with sudo 1.8.23 (CentOS 7) always, with a newer one what a shell had started
  and a command that ignores SIGINT and SIGTERM. On sudo 1.9.9 (Ubuntu 22.04) nothing is sent through sudo, and those run on as
  before ([where it still can](#examples)).
- What a script may meet: a few more lines a stopped command in sudo's log. A background process that a finished `--sudo`
  command left with its output open is stopped by a timeout, a stop or a Ctrl-C now, as without sudo: one to keep sends its output
  elsewhere (`> /dev/null 2>&1`). On sudo 1.8.23 a command that the program did not wait for (`wait_for_return=False`) ends with
  the program now, as without sudo. And where sudo hangs (a directory server that does not answer), a Ctrl-C or a timeout can
  take 12 to 23 s (1.86: 3 s, and the command ran on). With `Defaults noninteractive_auth` each signal that sudo refuses counts as
  a failed login ([limitations](docs/limitations.md#on-sudo-199-a-password-sudos-refused-commands-count-as-failed-logins)).

## Upgrading to 1.86 from 1.85

- Two things a script may meet; otherwise nothing needs doing. `mcmd -a FILE ''`, as with an unset `"$CMD"`, is a usage error
  (2), where it ran each line of FILE as a program: write `'{}'` if that is meant. With `-p` / `parse=True`, a range from a digit
  to one of A-F is hexadecimal: `[0-F]` gives 16 names, before 42.
- Fix: after a Ctrl-C, `Ctrl-\`, SIGTERM or SIGHUP, where a write to stdout is not through within 1 s after the commands are
  stopped (a pager left on its first page, a reader that slow), `mcmd` ends without it, and that output is lost; up to 1.85 it
  waited for such a reader.
- Fix: a line that ends in CR CR LF (`ssh -tt`, `docker exec -t`, a serial console) is recorded and shown as its text, not empty.
- Fix: with `-p`, a comma inside `{...}` belongs to the expression: `host[{range(1,4)}]`.
- Fix: the summary names each command whole where stdout is no terminal; up to 1.85 it was cut to the width of stdin's terminal
  or `COLUMNS`, else at 240 columns.
- Fix, in the library: after a stdout whose reader quit, or that failed otherwise, output shows again on one that the program
  puts in its place (`contextlib.redirect_stdout`), and calls there are no longer stopped; up to 1.85 nothing later showed.
- Fix: once nothing is left of the process group of a command that has exited, a timeout or a stop no longer signals its number.
- On Linux a short command that prints nothing costs about a fifth less CPU time than in 1.85.

## Upgrading to 1.85 from 1.84

- Look at four things first; otherwise nothing needs doing. In an `-f` file run without `--shell`, a `#` that begins a word now
  starts a comment, as in a shell script (up to 1.84 it and the words behind it were arguments): quote one that begins an
  argument. With `-p` / `parse=True`, `host[1-0]` now runs on `host1-0`, before on `host`. With `--shell -a`, a `{}` inside
  `$(( ))` takes whole numbers only, no name and no sum, and none right behind a variable (`${v}{}`); a leading 0 no longer
  makes one octal (`010` is 10, before 8). And an `RLock` that the main thread holds, passed as `sem=`, now blocks its call.
- Fix: in a serial run (`run_command()`, or `run_commands()` with `max_threads=1`) a Ctrl-C, or what your own signal handler
  raises, no longer orphans, loses or jams a command: the main thread, where Python raises it, now only waits. It is raised
  after up to 5 s also where a command's exec hangs (a dead mount); up to 1.84, on Python 3.11 and later, it waited for the mount.
  Such a command is not stopped: it can still run once the mount answers. At a Ctrl-C a serial run also prints the closing
  lines of the command it stopped (`Process exited with return code -2`).
- Changed: while a serial call waits for your own busy `sem=`, a Ctrl-C is raised after up to 5 s (up to 1.84 at once), and a
  second one at once.
- For the fix, a serial call on the main thread starts one more thread a command: a `true` took 0.58 ms against 0.51 on a quiet host
  (Python 3.14), and where other programs keep every CPU busy a short command takes 1.2 to 1.6 times as long as before, up to 2.6
  times where four share each CPU. Pools, and calls on any other thread, cost what they did.
- Fix: after a SIGTERM or SIGHUP `mcmd` starts no queued command any more, and `Ctrl-\` stops its commands too (131). What they
  stop under `-m` shows no closing lines any more.
- Fix: `mcmd` sets a stdout or stderr that another program left non-blocking back to blocking instead of losing its output, sees
  its commands' failures under a parent that ignores SIGCHLD, and no longer keeps their output in memory.
- Fix: no `Timeout!` while a command's output waits to be read (a pager, Ctrl-S, a stopped `mcmd`); not on Windows.
- Fix: with `-p` / `parse=True`, a part of a bracket that names nothing (`[10-5]`; `[db-1]` and `[1e-5]`, which read as hexadecimal)
  stays in the word, without the brackets: `rm -rf run[10-5]` runs as `rm -rf run10-5`, up to 1.84 as `rm -rf run`.
- Fix: with `--shell -a`, the line stays one argument where `{}` stands inside `"$( ... )"` or backticks, and `$(( {} + 1 ))` works
  in every shell, with zero-padded lines too (`08` was an error). Changed: there the command of a line that is no whole number
  (`x`, `3.5`, `10-20`) fails (2) before it begins; up to 1.84 the shell read such text as a sum of its own. `$((` always begins a
  sum: write `$( (a; b) | c)` for a subshell.
- Fix: a line of an `-a` or `-f` file ends at a newline (or CR LF; at a carriage return only in a file with no newline at all), so
  a form feed or a carriage return inside a name of an `-a` list stays in it. A name that is not UTF-8 reaches the command as it is
  (up to 1.84 one could refuse the whole run), and a byte-order mark is not part of the first line.
- Fix: a stop gives all that a command started up to 1 s to end, not only the command itself, so it can take 1 s longer.
- Changed, in the library: `timeout=None` is no timeout, and one that is no number is refused; `ping()` is None, not True, where
  nothing is known (a dry run, a call that does not wait); a `Path` or bytes in a command's list is the path it stands for,
  and any other object what `str()` makes of it, not its `repr()`.
- Fix: a `CommandError` can be pickled, so one raised in a `multiprocessing.Pool` worker reaches the parent. Before Python
  3.11.4, a start that fails at the open-file limit leaves no descriptor open.
- Changed: before Python 3.12, a command run from a `__del__` as the interpreter ends does not run and fails (-1), as on later
  Pythons. Up to 1.84 the program hung there; only a serial call with a `timeout` came back, that much later (124), its command
  run. Use an `atexit` handler: it can run commands.

## Upgrading to 1.84 from 1.83

- Nothing needs doing on Linux and Windows: the code and the plain wheel are those of 1.83, but for the version.
- New: a second wheel, for macOS, without the command file `multiCMD`, so that `pip` can upgrade and uninstall multiCMD there. The
  name `multiCMD` goes on working on a Mac's usual disk; on a case-sensitive volume it is gone: use `multicmd`. On the usual disk
  `pip` stops once at the upgrade to 1.84 itself: see [Install](#install).
- On a Mac, `pip download multiCMD` fetches that wheel, which Linux refuses: for a Linux host, add
  `--only-binary=:all: --platform manylinux2014_x86_64`.

## Upgrading to 1.83 from 1.82

- Nothing needs doing.
- Fix: a program whose own `atexit` handler, running after multiCMD's (registered before it was imported), started
  commands without waiting for them could abort at its very end while their output was shown (exit status 134,
  `_enter_buffered_busy`; 1.81 the same), and so could one whose handler's waited call a Ctrl-C cut short while a child
  that escaped the stop still printed.
- Changed: at exit, commands such a handler starts without waiting (`wait_for_return=False`), or through an
  `AsyncExecutor` (waited for or not, its dry runs too), show nothing live; they run and record as before, and `join()`'s
  report and the lines of `run_commands(dry_run=True)` still show. A `run_commands()` call it waits for still shows its
  commands.
- Fix: an exit that began between the end of a shown command's output and its closing line could leave stdout without
  a final newline (1.81 the same); the exit now ends that line.
- Fix: a shown command's closing line of dashes and its `Process exited` line are written as one, so neither another
  command's output nor an exit that shuts the display can come between them (1.82 could leave the dashes alone at exit).

## Upgrading to 1.82 from 1.81

- Nothing needs doing.
- Fix: a program that exited while output of commands it asked for before the exit was still being shown (commands that
  had just ended, or what one left running) could abort at its very end (exit status 134, `_enter_buffered_busy`), most
  often behind a slow reader of its stdout. Once the exit hook has run, nothing more of their output is shown (1.81
  showed what their threads wrote until the interpreter froze them), what a finished command left running included, and
  when the exit cut one of them short its last line is ended with a newline. Commands that an `atexit` handler running
  after multiCMD's asks for are not covered: they show, and one not waited for can still abort the exit, as in 1.81
  (fixed in 1.83, see above).
- Changed: a program's own `atexit` handlers that run after multiCMD's (registered before it was imported) no longer see
  that earlier output among their own; commands they run show as before.
- Changed: the exit also ends the last line of a command still being read as it began (one whose background child
  still holds its output), where 1.81 ended it only after a kill.
- Changed: starts waiting behind another for descriptors no longer wake every 0.1 s (about 20 to 35 ms of CPU a second
  with 500 waiting): a stop, and the start ahead of them leaving, wake them.
- Changed: a call that stops because its shown command keeps printing into a stdout nobody reads (a program that imports
  multiCMD) stops its running commands at once, where 1.81 did within 0.1 s.

## Upgrading to 1.81 from 1.80

- Nothing needs doing.
- Fix: more commands started at once than the open-file limit (`ulimit -n`) allows (`-m 0`, `max_threads=0`, `ping()`,
  an executor with no limit) no longer fail with `Too many open files`: a start that finds no descriptor free waits until
  another command's output ends, and stderr says so once (unless quiet). About 500 run at once on pipes under a limit of
  1,024 (about 1,000 on a pty). A waiting start has no time limit of its own: it can wait as long as other commands of
  multiCMD's run (a stop or Ctrl-C ends it, and so does the exit, unless its call runs on a thread that is not a daemon:
  that holds the exit as any call that has not returned does). A start still fails at once when no other command of
  multiCMD's is left to give descriptors back.
- Fix: on Python 3.11+, a start that found no descriptor for `/dev/null` reported the command as not executable (126);
  it now waits, or fails with -1. A pty start waits too, where 1.80 fell back to pipes (`cannot open a pty`).
- Changed: once one of a command's output streams ends while it runs on, its wait takes short steps for about a second,
  then steps by the command's own age again (1.80 started over as for a new command: a command that had run a minute
  woke about 590 times a second after the close, back to about 10 over a minute).
- Fix: with every descriptor of the process taken (the program's own, or many commands' up to `ulimit -n`), a thread could
  abort the process (exit status 134, `libgcc_s.so.1 must be installed for pthread_exit to work`): at the end of any
  thread, also while the program runs, on Python 3.6 and 3.8, and for a daemon thread that woke as the program exited on
  3.9, 3.11 and 3.12 (measured on those; 3.13 and 3.14 did not abort). multiCMD now loads that library when it is imported
  (Linux, Python before 3.14). On glibc, where it cannot (a Python built without `_ctypes`, or no such library), the fix
  does not apply, and a start that finds no descriptor free fails at once, as in 1.80, instead of waiting (a thread still
  waiting as the program exits could abort it). Without glibc (musl, macOS) nothing needs loading, and starts wait.
- Changed: a command asked for before the program's exit began whose output ends after it began (one the exit cut or
  killed, or one whose background child still wrote to its output) prints no failure line, no closing line of dashes and no
  `Process exited with return code` line (1.80 printed them when the command's thread got that far); output it was already printing can still show, and when the exit killed commands it ends the last output line with a
  newline, as those lines did. Its task records the same as before.
- Known in 1.81, fixed in 1.82 (see above, for the commands asked for before the exit): a program that exits while output
  of commands it started is still being shown (commands that just ended, or what one left running) can abort at its very
  end (exit status 134, `_enter_buffered_busy`; 1.80 the same).

## Upgrading to 1.80 from 1.79

- Nothing needs doing.
- Changed: a running command's thread wakes far less often once the command has run a while. Its wait looks at the
  command in steps that grow with its age: 1.79's steps (at most 1.6 ms) for its first second, then a 600th of its age, at
  most 0.1 s; a stop and the end of the command's output wake it at once. A command that has run a minute wakes its thread
  about 10 times a second (1.79: about 590), for a small share of 1.79's CPU. After one of its output streams ends while it
  runs on, it is watched as a new command is: its steps start short again and grow back over a minute (never more wakeups
  than 1.79). In a command's first second it wakes as often as in 1.79 and takes more CPU, up to about 1.8 times; on a
  busy host, up to about 1.3 times for its first few seconds.
- Faster: the end of a command's output, most often its exit, is looked at once it happens: once a command has run a
  moment, its last output to the call's return took 0.1 to 0.6 ms, where 1.79 took 0.5 to 1.5 ms. A short command returns
  as fast as in 1.79, a stop (`task.stop = True`, `AsyncExecutor.stop()`) is found at once, where 1.79 found it at its next
  step (up to 1.6 ms later), and an inactivity timeout when it is due (unless the system clock is set back meanwhile, on
  Python before 3.11, built on glibc before 2.30, or on macOS before 3.14: then up to that much later, once;
  [limitations](docs/limitations.md#a-system-clock-set-back-during-a-wait-can-make-an-inactivity-timeout-late)).
- Changed: what wakes nothing is found at the wait's next step, at most 1.6 ms or a 600th of the command's age, whichever
  is more, and at most 0.1 s later (1.79: at most 1.6 ms): a command's exit while something it started still holds its output open, a stop that follows stdout's
  reader quitting, and `_thread.interrupt_main()`. A real Ctrl-C is as before (checked on Linux).
- `Task.stop` is now a property that keeps its value in the task's dict: reading and setting it, `vars()`, pickles and
  copies are as in 1.79. `del task.stop` raises `AttributeError` (1.79 deleted it), and a `Task` made without its
  `__init__` reads `stop` as `False` (1.79: `AttributeError`).

## Upgrading to 1.79 from 1.78

- Nothing needs doing: the library is unchanged but for its version.
- Fix, test suite: `test_sudo_validation_does_not_stop_on_a_tostop_terminal` hung on macOS (1.78's suite stopped there). It
  read its test terminal only after the program under test had ended, and on macOS a program that holds a terminal as its
  controlling terminal cannot end while what it wrote there is unread. It now reads the terminal while the program runs.

## Upgrading to 1.78 from 1.77

- Nothing needs doing.
- Fix, `AsyncExecutor`: a Ctrl-C as `join()` prints its report, once its wait is over, now stops the executor's commands,
  as one during the wait does (1.77 left them running), and so does a Ctrl-C as `stop()` asks them to stop (1.77 could
  leave some not asked). Each waiting call now does all its work under the handler that stops the commands.
- Fix: a Ctrl-C at one point of a pool run's wait (`max_threads` above 1, waiting) no longer gets past the handler that
  stops the commands (1.77, on Python 3.12 and 3.13: a few instructions every 0.1 s, where the commands were left running).
- Fix: `join()`'s report no longer calls a stopped command that finished as the report read it "skipped: stopped before
  it started"; it says "still running", as it was at the first read.
- Fix: a Ctrl-C while the exit hook waits for a command to end now kills the commands still running at once. 1.77 sent no
  SIGKILL after a Ctrl-C in that wait (1 s), so a command that ignores SIGTERM ran on after the program was gone.

## Upgrading to 1.77 from 1.76

- Nothing needs doing.
- Fix, `AsyncExecutor`: a Ctrl-C as `wait()` reads the threads for its answer, once its wait is over (after its
  `timeout`, say), now stops the executor's commands, as one during the wait does. 1.76 left them running.
- Known: a Ctrl-C as `join()` prints its report, once its wait is over, still leaves the commands running (1.76 the same;
  planned for 1.78, [docs/limitations.md](docs/limitations.md)).

## Upgrading to 1.76 from 1.75

- Nothing needs doing.
- Fix: a child made by `os.fork()` while commands ran, which ends with a normal exit (`sys.exit()`, or the end of its
  code) or calls `kill_all()`, no longer stops its parent's commands (1.75: they ended with -15). It still stops its own.
  Its exit no longer waits up to a second for a command its parent was starting at the fork.
- Fix, `AsyncExecutor`: `wait(timeout=0)` polled in a loop no longer returns `[]` while the last commands of its call have
  not finished. `wait()` may now list a thread that finished as it returned, as `runningThreads` does.
- Fix: a Ctrl-C as `join_threads()` begins (when no list is given), or after its `timeout`, now stops the commands it
  waits for, as one during the wait does. 1.75 left them running.

## Upgrading to 1.75 from 1.73

1.74 was not released: its changes are here.

- Nothing needs doing unless a program passes the module-level `run_command(s)` a `max_threads` that is a float above 1
  that is not whole (`1.5`, `2.5`) or `nan`, which now raises `TypeError` in every mode, or passes 0, 1 or 2 in `pass_fds`,
  or, after a `cleanup(timeout)` that timed out, calls `wait()` and relied on it returning at once, or reads
  `runningThreads` and relied on it being empty.
- Fix: the module-level `run_command(s)` reads `max_threads` as `AsyncExecutor` does, before anything runs (`sudo -v`
  included), whatever the number of commands and with `wait_for_return=False` too: `1.5`, `2.5`, `nan`, `None` or a
  string raise `TypeError`, `2.0` counts as 2, and below 1 or `inf` run all at once. 1.73 raised `TypeError` for a float
  above 1 (`2.0` too) only when it waited and had at least as many commands as the float, and otherwise ran them (`1.5`
  all at once with `wait_for_return=False`).
- Changed: `pass_fds` refuses 0, 1 and 2 with a `ValueError` naming the number. The command's own stdin, stdout and
  stderr take those numbers in the child, so a descriptor passed there was silently replaced.
- Changed, `AsyncExecutor`: a call held at its own `max_threads` waits, and `wait()` and `runningThreads` count it until
  its last command has started. A command its limit held back starts ahead of the calls queued after it once
  its slot frees (1.73: behind them). A thread that did not end within `cleanup(timeout)` stays in `wait()` and
  `runningThreads` until it does (1.73 forgot it).
- Fix, `AsyncExecutor`: a dispatcher start that fails or is interrupted fails only its own call, which raises with its
  commands skipped; they stay queued until the next call or `cleanup()`. 1.73 failed every other queued command with
  `cannot start its thread`. A signal handler may call `cleanup()` while `run_commands()` starts the dispatcher (1.73
  deadlocked).
- Fix: a Ctrl-C while multiCMD joins a finished thread leaves it to the next call, which joins and forgets it. 1.73 could
  keep such a thread, with its command's output, until the executor ended, or for good if it ran a fire-and-forget command.
- Fix: in a child forked while commands ran, `AsyncExecutor.runningThreads` and `join_threads()` hold none of the
  parent's threads. 1.73 listed the executor's, so a child that waited for `runningThreads` to be empty never ended.

## Upgrading to 1.73 from 1.72

- Nothing needs doing unless a program builds an `AsyncExecutor` with no `semaphore` argument and a `max_threads` of 0 or
  less, or above 1 that is not whole and not `inf` (`1.5`), or with `semaphore=None`, or gives `max_threads` to its
  `run_command(s)`. `mcmd` and the module-level `run_command(s)` are unchanged.
- Fix: `AsyncExecutor(max_threads=0)`, or a negative value, with no `semaphore` given, runs every command at once, as
  `run_commands(max_threads=0)` and `mcmd -m 0` do (1.72 started nothing, with no error, and `join()` never returned; a
  negative value raised `ValueError`).
- Changed: a `max_threads` given to an executor's `run_command(s)` limits that call within the semaphore it uses (the
  executor's, or a `sem` given to the call): it can lower the limit for the call, never raise it, and 0 or less adds none
  (1.72 ignored it there, so `max_threads=1` on an executor of four now runs that call one at a time). It holds back no
  command of another call. A call given a `sem` is limited by that one instead of the executor's, and `sem=None` by its
  `max_threads`, or the executor's when it gives none, as before; with `semaphore=None` on the executor the calls no longer
  wait for each other (1.72 made a call's limit hold up the calls queued after it).
- Changed: a `max_threads` given to an executor's call, or to its constructor when it makes the semaphore, that is not a
  whole number (`1.5`) raises `TypeError` (1.72 made a semaphore of it that never blocks); below 1 (`0.5` too) and `inf` are
  no limit. A string given to a call raises `TypeError` before anything runs, where 1.72 ignored it under the executor's
  semaphore. `None` given to a call is the same as not giving it (1.72 raised `TypeError` for it on a call with no
  semaphore).

## Upgrading to 1.72 from 1.71

- Nothing needs doing. Runs on a terminal, and runs whose `sudo -v` signs in (NOPASSWD for all, an askpass helper, a
  sign-in with no question), are unchanged.
- Fix: with no terminal (cron, `ssh` without `-t`, mssh), where `sudo -v` fails (a password sudo with nothing remembered),
  each command runs as `sudo -n`, so pam_faillock counts one failed login per call, `sudo -v`'s. 1.71 counted each command
  too: a call of three commands locked the account at `deny=3` (4 records on sudo 1.8.23, 3 on 1.9.5 and 1.9.16). A
  NOPASSWD rule for some commands still runs them. On sudo 1.9.9 (Ubuntu 22.04), which runs PAM for `sudo -n`, each still
  counts.
- Changed: there `Task.command` and the summary show `sudo -n`, and a refused command says `sudo: a password is required`
  (1.71: `a terminal is required to read the password ...`; on sudo 1.8.23 `no tty present and no askpass program
  specified`). `--dry-run` with no terminal shows plain `sudo`: `sudo -v` does not run in a dry run.
- Changed, Windows (off POSIX): no `sudo -v` runs; the commands stay plain `sudo` (1.70 and 1.71 ran a `sudo -v` there and
  ignored its exit).
- Known in 1.72, fixed in 1.73 (see above): `AsyncExecutor(max_threads=0)` starts no command, and a per-call
  `max_threads` is ignored while the executor's own semaphore is used (as in 1.70 and 1.71).

## Upgrading to 1.71 from 1.70

- Nothing needs doing for a run in the foreground of a terminal whose sudo remembers the password between commands (the
  default), for NOPASSWD rules, or with no terminal (cron, `ssh` without `-t`): those run as before.
- Fix: with `--sudo` / `use_sudo` on a terminal each command runs as `sudo -n`, so one that sudo would ask a password for
  at that moment (`timestamp_timeout=0`, or the remembered password ran out mid-run) fails at once with
  `sudo: a password is required`. 1.70 waited at sudo's prompt until a Ctrl-C (a password typed there showed on the
  screen), or under `mcmd` printed the prompt over and over, or failed after a failed login that pam_faillock counted.
  `Task.command` and `--dry-run` show the `-n`.
- Fix: `sudo -v` asks for the password only where multiCMD is in its terminal's foreground. In a background job
  (`mcmd --sudo ... &`), under another `mcmd`, or under a script's `timeout` (without `--foreground`) it runs as `sudo -n -v` and asks nothing, so a run with nothing
  remembered fails at once. 1.70 hung there (a program using the library as a background job stopped until `fg`), and a
  password typed at the prompt went to the shell. Run `sudo -v` first, or run in the foreground.
- Changed: on a terminal, a sudo that signs in with no question (an ssh agent through pam_ssh_agent_auth, Kerberos) and
  remembers nothing at that moment is refused where 1.70 ran the command: with `timestamp_timeout=0`, once the remembered
  sign-in ran out mid-run, and in the background or under another `mcmd` when no `sudo -v` ran first. Give the commands
  NOPASSWD. `Defaults noninteractive_auth` (sudo 1.9.10 and later) lets `sudo -n` sign in with no question, but then
  pam_faillock counts each refusal of a password sudo as a failed login; sudo 1.9.9 (Ubuntu 22.04) does both by default.

## Upgrading to 1.70 from 1.69

- Nothing needs doing. `mcmd` is unchanged.
- Changed, library: beside a `print_progress_bar()` bar of 10 cells, the prefix gives way from its end down to its first `|`
  followed by a blank before the percent goes, and what followed that `|` stays gone once the percent has gone (1.69
  dropped the percent first). At 132 columns hpcp's copy bar shows `16 Scheduled` and its percent where 1.69 showed
  `16 Scheduled 4.0 F/Job` and no percent (with typical strings). A prefix with no such `|` before its end gives way in
  1.69's order, with the room of the widest percent (the next point).
- Changed, library: what a bar keeps of its prefix and suffix, and whether it has a percent, hold as its percent grows, up
  to 999.9% (a wider one decides for itself; the bar's own length follows each frame's percent). The layout is decided with
  the widest percent (`|100.0% `, 8 cells; the frame's own is 6 at 0.1% to 9.9% and 7 to 99.9%), so the frame left on the
  screen at the total keeps what the frames before it showed: 1.69 showed hpcp's copy bar's percent at 99.9% and none at
  the total at 135 columns. The percent starts at 110 columns (the rate-limited line: 118).

## Upgrading to 1.69 from 1.68

- Nothing needs doing. `mcmd` is unchanged.
- Changed, library: a `print_progress_bar()` frame with a total keeps a bar of at least 10 cells (from 12 columns up; the first
  frame holds ` Calculating... ` or blanks in its place). Beside it the percent
  gives way first, then the prefix from its end down to its first field, then the suffix from its start (a first field
  wider than the room goes before it), a whole field at a time, so a number keeps its unit and its label
  (1.68 shrank the bar to two cells, then dropped the percent and the prefix whole). At 80 columns hpcp's copy bar shows its
  count and its time left (1.68: no count).
- Fix, library: the first frame at or past the total ends its line, so the program's next output does not join a count
  that stepped over its total (1.68 ended the line only at a frame equal to the total). A count that goes on past its
  total draws its later frames on the next line, and the last stays open: the next output joins it.
- Fix, library: a control character in a frame's prefix or suffix (a tab, a newline, an escape: a file name can hold one)
  is drawn as `?` (1.68: a newline started a row, so each frame scrolled, and a tab could wrap the frame). A prefix or
  suffix coloured with escape codes shows them as text (`?[32m`).

## Upgrading to 1.68 from 1.67

- Nothing needs doing.
- Fix: a terminal that reports no size (0 columns: a pty nobody sized, as `script` makes without a terminal of its own,
  some CI runners) does not know its size. `get_terminal_size()` gives `COLUMNS` / `LINES`, else 80x24,
  what other programs take such a terminal for (no terminal at all: 240x50, as before). A progress bar stays on one line,
  `mcmd`'s summary table has room, and a pty-mode command's window is 80x24, less the `[#]` prefix when commands run at
  once (1.67: each frame of a bar with a total took six lines, the table was cut to its headings' widths, and the window
  was 20 columns by 0 rows).
- Changed, library: a `print_progress_bar()` frame fits in one column less than the terminal, counted in display columns
  (a wide character takes two, an East Asian ambiguous character one), so it does not wrap and scroll a row per frame.
  Without a total, the prefix gives way first, from its start, then the end of the line, a whole field at a time, so a
  number keeps its label and its unit (`Size: 1.15 GiB` stays or goes whole). That frame is padded to one column less
  than the width (1.67: the full width, and never cut).
- Changed, library: the frame at the total is as wide as the frames before it (a full bar is one block wider), so the
  line keeps no character of the frame before it (`| 00:00:001` for `| 00:00:00`). On a pipe the 100% frame has one block
  more than 1.67's.
- Known, planned for 1.69 ([docs/limitations.md](docs/limitations.md)): a bar past its total never ends its line; a tab or
  newline in a frame's prefix or suffix breaks the frame over several lines; and a bar with a total drops its percent and
  prefix before it has a least width, so at 80 columns hpcp's copy bar shows no count (all three as in 1.67).

## Upgrading to 1.67 from 1.66

- Nothing needs doing. `mcmd` is unchanged.
- Fix, library: `format_bytes()` counts a size string in whole bytes: `'4.1G'` is 4100000000 (1.66: 4099999999, from a
  float). hpcp's size options (`-L`, `-F`, `-dis`, `-ddr`) take these values with 1.67.
- Fix, library: `format_bytes()` shows a size of 1000 Y or more in Y, as `'1000.00 Y'` or `'1024.00 Yi'` (1.66: `KeyError`),
  and `float('inf')` as `'inf Yi'` (1.66: it never returned).
- Packaging: built with setuptools 77 or later, the metadata names the license as `License-Expression: GPL-3.0-or-later`.

## Upgrading to 1.66 from 1.65

- Nothing needs doing for `mcmd`, which is unchanged, nor for hpcp 9.92, which checks its sizes itself. hpcp up to 9.91
  hands `-L`, `-F`, `-dis` and `-ddr` to `format_bytes()` as typed and takes its `0` as the size: with 1.66 a value
  with text after the size is `0`, so `-L 10MB/s` there is no limit and `-ddr 100G,50G` a 0-byte partition (1.65
  read 100 G). Upgrade hpcp to 9.92 before or with 1.66, as for 1.65.
- Changed, library: at a terminal `input_with_timeout_and_countdown()` returns when its timeout runs out, whatever was
  typed: text with no Enter (typed, then one Ctrl-D) is no answer, and a program that loaded `readline` waits no longer
  (1.65: it waited for the line to end). With `readline` loaded, only the terminal's own editing works at this prompt
  ([docs/limitations.md](docs/limitations.md)). A line ended before then, by Enter or by the end of the input, is the
  answer. `timeout` may be a float (1.65: `TypeError`). A stdin that is not a terminal is read as in 1.65: a pipe that
  sent part of a line still holds the call ([docs/limitations.md](docs/limitations.md)). On Windows a key pressed with
  no Enter still holds it ([docs/limitations.md](docs/limitations.md)). A program that read part of a line at a
  terminal itself keeps the rest of it ([docs/limitations.md](docs/limitations.md)).
- Changed, library: `format_bytes()` takes a string only when all of it is a size: text after the unit (`'5Gb/s'`, `'1e9'`,
  `'5 kB extra'`) or an `i` with no prefix (`'5 iB'`) gives `0` and the "Invalid size format" line, as an unknown unit does
  (1.65: it read the start). Blanks around the size are fine, now before it too. A unit after a number that ends in a point
  is read (`'5.G'`: 5 G; 1.65: 5). With `to_str` such a string comes back as given.

## Upgrading to 1.65 from 1.64

- Nothing needs doing for `mcmd`, which is unchanged. hpcp users upgrade hpcp to 9.92 before or with multiCMD 1.65: hpcp up
  to 9.91 takes the `0` below as a size where 1.64 stopped with a `TypeError`, and 9.92 refuses a size with a unit it cannot
  read before anything is touched.
- Changed, library: `format_bytes()` given a string with a unit it does not know (`'5 foo'`) returns `0` and writes the
  "Invalid size format" line to stderr, as for a string with no number (1.64: `None`). A program that cannot tell this `0`
  from a real one checks the string itself.
- Changed, library: `input_with_timeout_and_countdown()` counts an ended stdin (Ctrl-D, `/dev/null`), a closed one or none
  as no answer: it returns `None` when the countdown ends, never sooner (1.64: an exception). It goes on asking meanwhile,
  so Ctrl-C still aborts and a line typed before the end is taken. A program that caught `EOFError` to skip the prompt now
  waits the countdown out.
- Known, planned for 1.66 ([docs/limitations.md](docs/limitations.md)): Ctrl-D after a half-typed line stops the countdown
  until the line is ended, and `format_bytes()` ignores text after the size (`'5Gb/s'` is 5 G).

## Upgrading to 1.64 from 1.63

- Changed, library: once the reader of stdout quit, a shown command whose output keeps coming stops its call: the call's
  commands are stopped, its queued ones skipped and, if it waits, it raises `BrokenPipeError`, whenever it began (1.63: a
  write that found the reader gone stopped every shown call in flight, and every later call ran unseen, so a thread pool of
  shown calls under `prog | head` could run for ever). `mcmd` is unchanged.
- Changed, library: a call whose commands print nothing more, or only their last words (all within 1 s, on stdout and
  stderr), runs them all to their end, also when a command's own header met the closed pipe: a silent `umount` in a `finally`
  runs, `losetup --find --show` still hands over its device, and a call of commands that each print one line runs them all
  and returns (1.63: a call in flight was stopped and raised; a later one ran unseen). A command that prints nothing more is
  no longer stopped by another write's failure (docs/limitations.md).
- Changed, library: a shown dry run whose line finds the reader gone raises `BrokenPipeError` if it waits, whenever it began
  (1.63: a dry run made after the reader quit returned).
- hpcp 9.89 to 9.91 cloning a disk (`-dd`) with 1.64 installed beside them: when the reader quits, a delayed `e2fsck` that
  prints for longer than 1 s is cut, with the `tune2fs` queued after it, and its call raises before the loop devices are
  detached, where 1.63 ran it unseen; hpcp 9.92 runs its cleanup quiet.
- Changed: `input_with_timeout_and_countdown()` writes its prompt and countdown to stderr, after flushing stdout, and
  `format_bytes()` its error message (1.63: stdout, where a dead one raised `BrokenPipeError` and `> log` hid the prompt).
- Fix: a `sys.stdout` the program closed loses the output and every command runs (1.63: `ValueError`, and nothing ran), and
  `multiCMD.main()` called in a program leaves no stdout watch behind (1.63: its later quiet calls still asked the pipe).
- Fix: a usage error with a stderr that cannot be written ends 2 on Python 3.9 and 3.10 too (1.63: 1).

## Upgrading to 1.63 from 1.62

- Nothing needs doing to upgrade, except for three kinds of library program. One that catches `ConnectionResetError` from a
  shown call now gets `BrokenPipeError` for a reset socket (catch `OSError` or `BrokenPipeError`). One that relied on 1.62's
  error from every shown call made after the reader quit (a loop that catches per item, a thread pool) now has those calls
  run unseen: see the library bullet below. One that caught `OSError` from a shown call to learn that stdout failed (a full
  disk, a terminal that hung up) no longer gets it: the commands run, and one line on stderr says the output is dropped (1.62
  raised the error from a serial call and ran nothing, and a pool returned -1).
- Fix: a write to stdout that fails for another reason than a reader quitting no longer breaks the run. With a terminal that
  hung up on a job nobody signals (EIO: `setsid mcmd ...` or a `disown`ed job) or a full disk (ENOSPC), `mcmd`
  drops its output from then on, runs every command (running and queued, serial and with `-m`; their output is still read,
  so none blocks), says so in one line on stderr, if stderr can still take it (not with `> log 2>&1` on that disk: the log
  just stops), and exits with the commands' own status, `> log 2>&1` included. 1.62 printed
  tracebacks, did not start the queued commands, often lost the running ones (they died at their next line), and exited 120.
  `-h`, `-V` and `-n` to a full disk end 0 with that line, where 1.62 ended 120 with "Exception ignored". A job its
  terminal's hang-up signals (the foreground job; any job of bash or zsh) still gets SIGHUP when it hangs up, and stops
  (`129`), as before.
- Fix: a stderr that cannot be written (`mcmd ... 2>/dev/full`, or a pipe nobody reads) changes no exit status: its messages
  are dropped. 1.62 ended 120, from Python's flush at exit (`mcmd no-such-command 2>/dev/full` gave 120, not 127). On Python
  3.9 and 3.10 a usage error then ends 1, not 2 (1.62: 120).
- Fix: `mcmd ... 2>&-` (stderr closed at start) puts none of its messages, and no usage error, into stdout. 1.62 wrote them
  there (`Command path not found`, `mcmd: no commands to run`, argparse's usage), and a usage error ended 1 on Python 3.6 and
  3.9. In a program that imports multiCMD, its warnings and failure messages are dropped then, not written to stdout.
- Fix: `mcmd ... >&-` (stdout closed at start) drops the output silently and runs every command. 1.62 printed "Error running
  command" and a traceback, and a serial run did not start its commands. In a program that imports multiCMD, a `None`
  `sys.stdout` does the same: the output is dropped and the command runs, where 1.62 raised `AttributeError`, printed "Error
  running command" and did not run it (return code -1).
- Fix, Python 3.6 in a C locale (ASCII stdout): a command's non-ASCII output is shown with backslash escapes (`caf\xe9`).
  1.62 killed the thread that read the command's output with a `UnicodeEncodeError`.
- Fix: a socket its peer reset (ECONNRESET) is a reader that quit, as a closed pipe is: `mcmd` stops its commands and ends
  141 with nothing on stderr. 1.62 printed a traceback, or an "Error running command" line, for it.
- Changed, Windows: EINVAL from a write to stdout is a reader that quit only when stdout is a pipe. On any other stdout
  it loses the output as above, where 1.62 stopped the commands and exited 1 (Windows' C runtime gives EINVAL for other
  write errors too).
- Changed, library: a failed write of multiCMD's own output (not quiet) no longer raises in the thread that wrote, and
  `BrokenPipeError` now means a reader that quit, in every form. A reader that quit (EPIPE, ECONNRESET, on Windows EINVAL
  from a pipe) stops the calls that show their commands: they stop them, skip the queued ones, and a waiting
  `run_commands()` (`run_command()` too) raises `BrokenPipeError` once they are dead. 1.62 documented "`BrokenPipeError`;
  `OSError` EINVAL on Windows", and a reset socket gave `ConnectionResetError`: now it is one error, and `except OSError`
  catches it as before. Shown commands nobody waits for (an `AsyncExecutor` made with `quiet=False`,
  or `run_commands(..., wait_for_return=False)`; an `AsyncExecutor` is quiet by default, and is then never stopped) are stopped without an error.
  Calls made after multiCMD has found the reader gone run their commands unseen, without multiCMD's own stderr lines, where
  1.62 raised again and ran nothing (a cleanup still runs, unseen, once an earlier shown call has raised; one that must run
  whatever stdout does passes `quiet=True`). A shown call that starts after that runs its commands unseen to their end on any
  thread, so a fan-out over the program's own threads (a thread pool) under `prog | head` can keep running as long as a remaining
  call's command runs, where 1.62 raised in every call: run it as one call with `max_threads`, which stops as one
  (deferred to 1.64, docs/limitations.md). The library does not poll the pipe as `mcmd` does: a shown command that prints nothing more
  runs until its next line (docs/limitations.md; 1.62's was the same). Any other failed write only loses the output: dropped
  from then on, one line on stderr says so (`multiCMD: cannot write to stdout ...`), and every command runs. 1.62 raised the
  error in the thread that wrote: a command whose "Running command" line could not be written counted as failed (-1) without
  running, a reader that could not write a line died with a traceback, taking the command's output pipe with it, a pool
  worker left a traceback, and a serial call raised the error to the caller. `print_progress_bar()` and the report of
  `AsyncExecutor.join()` meet the same rule (1.62: `OSError` from a terminal that hung up). A program that imports
  multiCMD meets the error in its own next write to that stdout, and in Python's flush at exit, which still finds what the
  failed write left in `sys.stdout`'s buffer ("Exception ignored" and status 120, unless the program handles it).

## Upgrading to 1.62 from 1.61

- Nothing needs doing to upgrade, except for a run that must outlive whatever reads its stdout, such as
  `ssh host 'nohup mcmd -q "job" &'` (`nohup` redirects only a stdout that is a terminal, so the pipe to sshd stays): it
  now stops when that pipe's reader quits, where 1.61 ran it to its end. Send its stdout to a file or `/dev/null`:
  `nohup mcmd -q "job" > log 2>&1 &`.
- Fix: `mcmd` notices a reader that quit while its commands print nothing. When stdout is a pipe on Linux and macOS, the
  waits for the commands ask it each step (`poll()`: POLLERR on Linux, POLLHUP on macOS), so `mcmd 'sleep 4' | head -2`, and
  a `-q` run or one under `-t` whose reader quits, stop their commands at once and end 141, where 1.61 waited for the
  commands to end. Only a pipe is asked. With any other stdout (a file, `/dev/null`, a terminal, a socket) 1.62 asks nothing
  and, on Linux and macOS, does what 1.61 did. Windows has no such poll: it acts on a failed write there too.
- Fix, Windows: a closed stdout (`mcmd ... | head`) ends `mcmd` with exit status 1 and an empty stderr, as planned in 1.61.
  Windows reports a write to a pipe whose reader quit as `OSError` EINVAL, not `BrokenPipeError`, so 1.61 printed a traceback
  from each reader and exited 120 (seen on GitHub's windows-latest with Python 3.9, 3.12 and 3.14, in Git Bash and cmd pipes;
  once 127 with "Fatal Python error" on 3.14). `mcmd` takes EINVAL from a write to any stdout, not only a pipe, as a reader
  that quit. The library's functions treat that `OSError` as 1.61 did.
- Fix: `print_progress_bar` no longer raises `UnicodeEncodeError` on a stdout that cannot write its bar (Python 3.6 in a
  C locale, whose stdout is ASCII: hpcp's progress line), or a file name in its prefix (one that is not valid UTF-8, on a
  UTF-8 stdout). The bar's blocks are then drawn in ASCII (`.:-=+*%#`) and what else cannot be written becomes `?`. The
  same in 1.59 to 1.61.

## Upgrading to 1.61 from 1.60

- Nothing needs doing to upgrade.
- Fix: `mcmd ... | head` (a reader that quits early) ends quietly. It printed a traceback or an "Exception ignored" message
  and exited 120 (Python's status for a stdout it cannot flush), and the commands were left to run on: a quiet one,
  or one that ignores SIGPIPE, ran to its end or for ever, with `mcmd` waiting for it. Now `mcmd` stops the commands as a
  Ctrl-C does, and ends by SIGPIPE, as `yes | head` does: a shell reports 141, and stderr stays empty (exit status 1 on
  Windows, untested: a closed pipe may show there as an `OSError` that `mcmd` does not catch yet, planned for 1.62). It
  covers the commands' output, the summary, `--dry-run`, `-h` and `-V`. The library's functions treat a
  `BrokenPipeError` from `sys.stdout` as 1.60 did. A thread that finds stdout closed only says so, and the main thread's
  waits stop the commands at their next step (at most 0.1 s later), while a command not started yet is skipped;
  `mcmd` leaves SIGPIPE ignored, as Python does, so no signal handler's raise can land inside `Popen` or where Python
  drops it. `mcmd` learns that stdout has no reader only when a write to it fails: a command that prints nothing after
  the reader quit (`mcmd 'sleep 4' | head -2`, a `-q` run, one under `-t`) runs to its end first, as it did, and then
  `mcmd` ends 141. Planned for 1.62: asking the pipe instead of waiting for a write.
- Changed: a closed stderr with a working stdout can now end `mcmd` by SIGPIPE (141) when `mcmd` itself prints an error
  there; it ended 120 with 1.60. Measured: on 3.9 and 3.10 an unbalanced quote, a usage error and "no commands given" all
  end 141; on 3.12 and 3.14 only the unbalanced quote does, as argparse's own errors stay 120; on 3.6 nothing changes
  (all 120). The error of a command that cannot run ends as before on every Python.
- Fix, Python 3.6 to 3.10: a stop (a Ctrl-C, `stop()`, `kill_all(signal.SIGINT)`) that lands as a command starts no
  longer crashes the exec wrapper's Python. A stop sends SIGINT first, and a Python that SIGINT reaches while it
  initializes aborts with a core dump on 3.6 and 3.7 ("Fatal Python error: ... can't initialize sys standard streams")
  and exits 1 with that message on 3.8 to 3.10; a little later in its start it prints a `KeyboardInterrupt` traceback.
  Each landed in that command's stderr, and each core dump in the host's crash handler (systemd-coredump, apport, abrt).
  Aimed at random into 400 starts each with 1.60: 80 aborted on 3.6 (1.59 the same) and 63 on 3.7; 54, 41 and 42 exited
  with "Fatal Python error" on 3.8, 3.9 and 3.10; with 1.61 every one ended by SIGINT or ran to its end, without a
  word. It is not new: every version with the exec wrapper (1.52 on) had it. The wrapper now starts with SIGINT
  blocked and unblocks it once it has the command, so such a stop ends it by SIGINT, as it ends the command; a command
  still inherits SIGINT blocked from a calling thread that has it blocked. On GitHub's runners the core dumps of
  1.60's new stop test (5,000 stops in one process) each started an apport process, which drove the load to 250 and
  timed the 3.6 job out.
- Known: on Python 3.6 to 3.10 a Ctrl-C that arrives as a command starts waits for the exec wrapper's `Popen` (the fork,
  the exec of the Python binary, the read of its error pipe), normally about 1 ms (2 to 5 ms at p99), where 1.60 stopped
  at once. If the exec of the Python binary itself hangs (a venv on an NFS mount that stopped answering), Ctrl-C does
  nothing until the mount answers; 1.60 exited 130. See [docs/limitations.md](docs/limitations.md).
- Known: a Ctrl-C that lands in `Popen`'s cleanup (`Popen.__del__`) of a command that has finished, in a serial run, is
  dropped (12 of about 6,000 aimed Ctrl-Cs with 1.60, 3 with 1.61): Python prints "Exception ignored" and the run goes
  on; press it again. It is the dropped Ctrl-C of 1.60's note below, in serial runs too. See
  [docs/limitations.md](docs/limitations.md).

## Upgrading to 1.60 from 1.59

- Nothing needs doing to upgrade.
- Fix: a Ctrl-C, or what your own signal handler raises, can no longer hang the program in Python's thread-start lock.
  Python runs signal handlers on the main thread, and one that raised inside `threading.Thread.start()` there could
  leave `threading`'s `_active_limbo_lock`, or the new thread's `_started` Event, held: every later thread start then
  blocked, and on Python 3.6 the exit too. A serial run starts two output readers per command on the main thread, so a
  program stopped often met it: a probe that stops a serial `run_command(['true'])` at random, 20,000 times in one
  process, hung 6 of 6 runs with 1.59 on Python 3.14 (after 30 to 9,000 calls) and finished 3 of 3 with 1.60.
- Fix: what your own signal handler raises (an ordinary exception, a `TimeoutError` from SIGALRM) while a pool or a
  fire-and-forget batch starts its threads is raised as an interrupt, every command stopped. Before, it was taken for a
  thread that could not start, and lost. A few microseconds of each start remain (about 4 µs, before the helper that
  starts the thread exists), see [docs/limitations.md](docs/limitations.md).
- A command's output readers are now threads started with `_thread.start_new_thread`: they are not in
  `threading.enumerate()` or `threading.active_count()`, `threading.settrace()`, `setprofile()` and `excepthook` do not
  reach them, and an error in one is reported through `sys.unraisablehook` (from Python 3.8). A serial run is no slower:
  its median was 0 to 4 % below 1.59's, timed side by side on 3.6, 3.12 and 3.14.
- The threads multiCMD starts on the main thread (a pool's workers, fire-and-forget commands, an `AsyncExecutor`'s
  dispatcher) start through a helper thread, so no signal handler runs inside `threading`'s start: about 20 µs more per
  start on 3.12 and 3.14 and 10 µs on 3.6 with nothing else running (medians: 40 µs against 22 µs on 3.14; 61 µs
  against 34 µs on a host loaded past its cores). In a batch whose first commands already run, each hand-off to the
  helper waits for the GIL, and the main thread spends 0.1 to 0.35 ms more per start on 3.12 and 3.14 (0.35 to 1.1 ms
  on 3.6): 2.1 ms against 1.3 ms to start 8 workers on 3.14. The batch as a whole still ends sooner, and a pool is no
  slower for it: 200 `true`s on 16 workers took 35 ms against 47 ms with 1.59 on 3.14, as its readers no longer wait
  for `threading`'s start. A Ctrl-C that lands while such a thread starts is raised once the start is done (1 s at
  most), so multiCMD knows whether the thread runs.
- Known: in the first milliseconds of a fire-and-forget batch (`wait_for_return=False`) a first Ctrl-C is dropped about
  twice as often as with 1.59 (about 1 in 700 of those that land there, against 1 in 1,400; 1.59 also hung on 3.14
  there): Python prints "Exception ignored" and the program goes on, and the next Ctrl-C works. See
  [docs/limitations.md](docs/limitations.md).
- The embeddable copy for programs that paste multiCMD is now `multiCMD_min_zlib_a85.py`, in place of
  `multiCMD_min_lzma_a85.py`. It decodes with zlib, so it runs on a Python built without lzma, where the lzma one made
  the program fail to import unless its installed multiCMD was new enough. It is about 7 % larger. Its block may be
  pasted indented inside a `try`: ascii85 decoding ignores the added tabs.

## Upgrading to 1.59 from 1.58

- Nothing needs doing to upgrade.
- Fix, Python 3.6 to 3.10: a Ctrl-C, or what your own signal handler raises (a SIGTERM handler's `sys.exit()`),
  inside `Popen` as a serial run starts a command no longer leaves that command running, unknown to `kill_all()`
  and the exit hook. The exec wrapper now waits for one byte that multiCMD writes on a pipe once the command is
  registered; an interrupted start closes the pipe instead, and the wrapper exits 125 without running anything.
  The window was the whole fork and wait for the exec, about 2.5 ms per start of a large program on 3.6: hpcp's copy
  workers ran 66 such commands in 200 early stops on 3.6 and 33 in 200 on 3.10, and none with 1.59. On 3.11+ the
  window stays (about 50 µs per start; 3 in 200 in the same test), see [docs/limitations.md](docs/limitations.md).
- New: `pass_fds=` on `run_command`, `run_commands` and `AsyncExecutor` (a constructor default, overridden per call):
  descriptors a command inherits, at the same numbers, as `subprocess`'s `pass_fds` (POSIX only). The default passes
  nothing, as before. See "Descriptors a command inherits" above.

## Upgrading to 1.58 from 1.57

- The `multiCMD` command is now a script file, not an entry point, so `entry_points.txt` no longer has two names that differ only in case. All three commands still work the same way, except in the venv case below. From 1.58 on, stock pip 9 on EL7 and EL8 upgrades and uninstalls multiCMD without `configparser.DuplicateOptionError`.
- With pip 9, the pip of EL7 and EL8 (`pip3 --version`), upgrading from 1.57 or earlier and `pip3 uninstall multiCMD` of those releases stop with `configparser.DuplicateOptionError: ... option 'multicmd' in section 'console_scripts' already exists`, and nothing changes: the installed release keeps working. Run `pip3 install -U pip` once, then upgrade or uninstall.
- With `--user` the same happens, except that `pip3 install --user -U multiCMD` with no version does not stop: it installs the new release, which works, and leaves the old release's metadata behind. `pip3 list` then shows the old release after `pip3 uninstall multiCMD`, and the next uninstall stops with that error. To avoid this, run `pip3 install --user -U pip` once first. If it has already happened, run that, run `pip3 uninstall multiCMD` until it says multiCMD is not installed, and install again. From 1.58 on the same upgrade leaves the metadata too, but with no error: `pip3 uninstall multiCMD` takes one run per release left.
- Without `--user`, with multiCMD 1.57 or earlier installed, `pip3 install -U hpcp`, `statblk` or `statbtrfs` stops the same way once a newer multiCMD is out, because pip 9 upgrades dependencies too (up to hpcp 9.88, statblk 1.61 and statbtrfs 0.44: later ones require no multiCMD). `pip3 install -U --no-deps hpcp` gets past it.
- With pip 10 or later, in a venv whose path has a space or is too long for the kernel's `#!` line, the `multiCMD` spelling does not start (the error varies: "bad interpreter", `import: command not found`), because pip gives a script file a plain `#!` line: use `multicmd`. With pip 9 no spelling starts in such a venv, as in 1.57. uv and system or `--user` installs are not affected.
- An embedded copy made by the generator now falls back from any failure to import the installed multiCMD, not only the three errors it named.

## Upgrading to 1.57 from 1.56

- Faster command starts on Python 3.6 - 3.10: the wrapper that puts a command in its own process group
  imports only built-in modules, halving its CPU cost (about 7 ms to 3.5 ms per command on EL8's Python 3.6.8).
  Nothing else about starting a command changes.
- Fix: `AsyncExecutor`'s `task.thread` is set by the command's thread once it runs. Before, it was set just before
  the thread started, and a `task.thread.join()` in that gap returned at once, with the command not yet run.
  `task.thread` from `run_command(..., wait_for_return=False)` is unchanged.

## Upgrading to 1.56 from 1.55

- Fix: a command that times out while it redraws a `\r` progress line on stderr keeps its `Timeout!`
  line; 1.55 could replace it with the progress line, leaving return code 124 without the marker.
- Simpler interrupt handling, some 700 lines lighter. One Ctrl-C still stops every command.
  What changes is a few rare corners, each in [docs/limitations.md](docs/limitations.md):
  - two Ctrl-Cs microseconds apart can leave a command running, still registered, until `kill_all()`
    or the exit stops it; 1.55 stopped it at once;
  - a Ctrl-C can lose a serial run's starting command anywhere inside `Popen` (about 51 µs per start on
    Python 3.14), not only inside the fork (about 41 µs);
  - a Ctrl-C that leaves `Popen.poll()`'s lock held makes that command's stop about 2 s slower;
  - an ordinary exception your own signal handler raises as a serial run starts a command is recorded as
    a start failure (-1) and not raised, as in 1.54;
  - `join_threads()` on another thread can return before a batch that is still starting.
- `__running_threads_lock` and `_live_procs_lock`, unused since 1.55 and kept only for code that imported
  them, are gone.

## Upgrading to 1.55 from 1.54

- New: a per-call environment. `env=` (the whole environment, as `subprocess`'s) and `extra_env=`
  (added on top; a `None` value removes a variable) on `run_command`, `run_commands` and
  `AsyncExecutor` (constructor defaults, overridden per call), and `mcmd -e NAME=VALUE` / `-e NAME`;
  see [Environment per call](#environment-per-call).
- `quiet=True` now hides the lines about a command that could not be run: `Command path not found`
  (127), `Command cannot be executed` (126) and the error of a command multiCMD could not run (-1),
  which 1.54 printed even when quiet, partly on stdout. The reasons are still in `task.stderr`. Warnings
  about the run's setup (sudo not found or not usable, no pty) still print.
- A Ctrl-C in `join_threads()` stops the commands of the fire-and-forget threads tracked when it lands (with a
  list, only those threads'), skips the ones still queued, waits up to 5 s for them and re-raises; 1.54
  re-raised and left them running. A Ctrl-C that interrupts `AsyncExecutor.run_command(s)` skips that call's
  commands.
- A SIGTERM handler's `sys.exit()`, or whatever your own signal handler raises while a call waits for
  its commands, stops them and records them as stopped before it is raised on, as a Ctrl-C does; 1.54
  did that only for `KeyboardInterrupt`.
- A Ctrl-C while a command starts, times out or is stopped, or while multiCMD reads the output that
  a finished command's background processes still hold open, no longer leaves the command or those
  processes running unknown to `kill_all()` and the exit hook, or known to them but never signalled.
  A second Ctrl-C ends the wait for the commands at once; each is still sent SIGTERM, and `kill_all()`
  and the exit hook finish the kill. The limits below are the exceptions.
- Once the interpreter exits, a command queued on one of multiCMD's threads that has not started fails
  with -1 ("not started: the interpreter is exiting") instead of starting and outliving the program.
- A command not seen to exit a second after SIGKILL is no longer tracked, so later `kill_all()` calls and the
  exit do not wait for it again; its pid is named on stderr, unless quiet.
- Known limits: see [Process groups and signals](#process-groups-and-signals) and
  [docs/limitations.md](docs/limitations.md).

## License

GPLv3+ — see the package metadata. Authored by Yufei Pan (<pan@zopyr.us>).
