import os
import shlex
import shutil
import signal
import subprocess
import sys
import textwrap
import threading
import time

import pytest

import multiCMD
from conftest import PACKAGE_ROOT, pid_gone

pytestmark = pytest.mark.skipif(not sys.platform.startswith('linux'), reason='process groups are checked on Linux')


def test_spawn_puts_command_in_its_own_group(launcher):
	proc, pgid = multiCMD._spawn(['sh', '-c', 'ps -o pgid= -p $$'], subprocess.PIPE, subprocess.DEVNULL)
	out, _ = proc.communicate(timeout=10)
	assert pgid == proc.pid
	assert int(out) == proc.pid
	assert int(out) != os.getpgrp()


def test_spawn_missing_command_raises_file_not_found(launcher):
	with pytest.raises(FileNotFoundError):
		multiCMD._spawn(['no-such-command-xyz'], subprocess.PIPE, subprocess.PIPE)


def test_spawn_blocks_tty_signals_in_the_command(launcher):
	# read by the command itself: dash clears the mask before it execs what it runs
	proc, _ = multiCMD._spawn(['grep', 'SigBlk', '/proc/self/status'], subprocess.PIPE, subprocess.DEVNULL)
	out, _ = proc.communicate(timeout=10)
	blocked = int(out.split()[1], 16)
	assert blocked & (1 << (signal.SIGTTIN - 1))
	assert blocked & (1 << (signal.SIGTTOU - 1))
	# ( 1.61 ) the exec wrapper starts with SIGINT blocked too, and unblocks it before the command runs
	assert not blocked & (1 << (signal.SIGINT - 1))


def test_a_command_inherits_sigint_blocked_from_a_caller_that_blocks_it(launcher):
	before = signal.pthread_sigmask(signal.SIG_BLOCK, {signal.SIGINT})
	try:
		proc, _ = multiCMD._spawn(['grep', 'SigBlk', '/proc/self/status'], subprocess.PIPE, subprocess.DEVNULL)
		out, _ = proc.communicate(timeout=10)
		assert signal.SIGINT in signal.pthread_sigmask(signal.SIG_BLOCK, set())
	finally:
		signal.pthread_sigmask(signal.SIG_SETMASK, before)
	assert int(out.split()[1], 16) & (1 << (signal.SIGINT - 1))


def test_a_command_inherits_sigint_ignored_from_a_caller_that_ignores_it(launcher):
	# `mcmd ... &` in a non-interactive script: the shell ignores SIGINT for it, and so must the command. The exec wrapper
	# sets SIGINT back to its default for the command only where it is not ignored
	before = signal.signal(signal.SIGINT, signal.SIG_IGN)
	try:
		proc, _ = multiCMD._spawn(['grep', 'SigIgn', '/proc/self/status'], subprocess.PIPE, subprocess.DEVNULL)
		out, _ = proc.communicate(timeout=10)
	finally:
		signal.signal(signal.SIGINT, before)
	assert int(out.split()[1], 16) & (1 << (signal.SIGINT - 1))


def test_spawn_restores_the_callers_signal_mask(launcher):
	# ( not an empty one: under CentOS 7's bash a program can start with the terminal's three stop signals blocked )
	before = signal.pthread_sigmask(signal.SIG_BLOCK, set())
	proc, _ = multiCMD._spawn(['true'], subprocess.DEVNULL, subprocess.DEVNULL)
	proc.wait(timeout=10)
	assert signal.pthread_sigmask(signal.SIG_BLOCK, set()) == before


TTY_PROBE = textwrap.dedent(r"""
	import os, signal, subprocess, sys
	sys.path.insert(0, {root!r})
	import multiCMD
	multiCMD._HAS_PROCESS_GROUP = {native!r}
	# ( 2> comes second: bash reports the failed read, which is the point here, but a failed open still shows )
	proc, pgid = multiCMD._spawn(['sh', '-c', 'read x </dev/tty 2>/dev/null; echo rc=$?'], subprocess.PIPE, subprocess.STDOUT)
	try:
		print('RESULT', proc.communicate(timeout=5)[0].decode().strip())
	except subprocess.TimeoutExpired:
		# ( a group of 1 or less is no group of the command's: killpg would reach init's, or every process )
		assert pgid > 1, pgid
		os.killpg(pgid, signal.SIGKILL)
		print('RESULT STOPPED')
""")


@pytest.mark.skipif(shutil.which('script') is None, reason='needs util-linux script for a controlling terminal')
def test_reading_the_terminal_fails_instead_of_stopping(launcher, tmp_path):
	probe = tmp_path / 'probe.py'
	probe.write_text(TTY_PROBE.format(root=str(PACKAGE_ROOT), native=launcher == 'native'))
	command = f'{shlex.quote(sys.executable)} {shlex.quote(str(probe))}'
	result = subprocess.run(['script', '-qec', command, '/dev/null'],
		stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE, universal_newlines=True, timeout=60)
	assert 'RESULT rc=1' in result.stdout.replace('\r', '')


def _state(pid):
	try:
		with open(f'/proc/{pid}/stat') as f:
			return f.read().rsplit(')', 1)[1].split()[0]
	except OSError:
		return '?'


def test_kill_commands_reaches_grandchildren(launcher):
	proc, pgid = multiCMD._spawn(['sh', '-c', 'sleep 30 & echo $!; wait'], subprocess.PIPE, subprocess.DEVNULL)
	child = int(proc.stdout.readline())
	start = time.monotonic()
	multiCMD._kill_commands([(proc, pgid)], signal.SIGINT)
	assert proc.poll() is not None
	assert pid_gone(child)
	assert time.monotonic() - start < 3
	proc.stdout.close()


def test_kill_commands_continues_stopped_commands(launcher):
	proc, pgid = multiCMD._spawn(['sh', '-c', 'kill -STOP $$; sleep 30'], subprocess.DEVNULL, subprocess.DEVNULL)
	deadline = time.monotonic() + 5
	while _state(proc.pid) != 'T' and time.monotonic() < deadline:
		time.sleep(0.02)
	assert _state(proc.pid) == 'T'
	multiCMD._kill_commands([(proc, pgid)], signal.SIGINT)
	# by the signals that waited for the SIGCONT, not by the SIGKILL a second later
	assert proc.poll() in (-signal.SIGINT, -signal.SIGTERM)


@pytest.mark.slow
def test_a_stop_gives_what_a_shell_started_its_time_to_clean_up(tmp_path):
	# ( `rsync ... && echo ok` under a shell ) up to 1.84 the job was killed once its shell was gone, about 20 ms after the stop.
	# ( 3 s: `ready` starts the clock anew, once the job's trap is set, and two shells must start before )
	marker = tmp_path / 'cleaned'
	job = f"trap 'sleep 0.1; touch {marker}; exit' TERM INT; echo ready; while :; do sleep 0.02; done"
	task = multiCMD.run_command(['sh', '-c', 'sh -c "$1" & wait; :', 'sh', job], timeout=3, quiet=True, return_object=True)
	assert task.returncode == 124 and marker.exists()


@pytest.mark.skipif(signal.getsignal(signal.SIGINT) == signal.SIG_IGN, reason='SIGINT is ignored here')
@pytest.mark.parametrize('gap', [0.02, 0.3], ids=['before the stop is seen', 'as it is stopped'])
@pytest.mark.parametrize('options', [[], ['-m', '2', '--no-prefix']], ids=['serial', 'pool'])
def test_a_second_ctrl_c_leaves_nothing_of_a_command_that_has_exited(options, gap):
	# the command is gone, and what it left holds its output and ignores the stop's first signals. The second Ctrl-C ends the wait
	# for that stop, and mcmd: its exit hook stops it then ( 1.84 left it in some of these four ). ( `started`: a line ends as the next begins )
	command = "sh -c 'trap \"\" INT TERM; sleep 30 & echo $!; echo started'"
	proc = subprocess.Popen([sys.executable, multiCMD.__file__] + options + [command, 'sleep 30'][:1 + bool(options)], stdin=subprocess.DEVNULL,
		stdout=subprocess.PIPE, stderr=subprocess.PIPE, universal_newlines=True)
	left = next(int(line) for line in proc.stdout if line.strip().isdigit())
	time.sleep(0.3)
	proc.send_signal(signal.SIGINT)
	time.sleep(gap)
	proc.send_signal(signal.SIGINT)
	proc.communicate(timeout=30)
	assert proc.returncode == 130 and pid_gone(left)


def test_kill_commands_escalates_to_sigkill(launcher):
	proc, pgid = multiCMD._spawn(['sh', '-c', 'trap "" INT TERM; echo ready; while :; do sleep 0.1; done'],
		subprocess.PIPE, subprocess.DEVNULL)
	proc.stdout.readline()
	start = time.monotonic()
	multiCMD._kill_commands([(proc, pgid)], signal.SIGINT)
	elapsed = time.monotonic() - start
	assert proc.returncode == -signal.SIGKILL
	assert 0.9 < elapsed < 3
	proc.stdout.close()


def test_kill_all_stops_registered_commands():
	proc, pgid = multiCMD._spawn(['sh', '-c', 'sleep 30 & echo $!; wait'], subprocess.PIPE, subprocess.DEVNULL)
	multiCMD._register(proc, pgid)
	try:
		child = int(proc.stdout.readline())
		multiCMD.kill_all()
		assert proc.poll() is not None
		assert pid_gone(child)
	finally:
		multiCMD._unregister(proc)
		proc.stdout.close()


def test_kill_all_with_nothing_running_returns_at_once():
	start = time.monotonic()
	multiCMD.kill_all()
	assert time.monotonic() - start < 0.5


EXIT_PROBE = textwrap.dedent(r"""
	import subprocess, sys
	sys.path.insert(0, {root!r})
	import multiCMD
	proc, pgid = multiCMD._spawn(['sh', '-c', 'sleep 30 & echo $!; wait'], subprocess.PIPE, subprocess.DEVNULL)
	multiCMD._register(proc, pgid)
	print(proc.pid, proc.stdout.readline().decode().strip(), flush=True)
""")


def test_kill_all_runs_when_the_interpreter_exits(tmp_path):
	probe = tmp_path / 'probe.py'
	probe.write_text(EXIT_PROBE.format(root=str(PACKAGE_ROOT)))
	out = subprocess.run([sys.executable, str(probe)], stdout=subprocess.PIPE, stderr=subprocess.PIPE, universal_newlines=True, timeout=30).stdout
	leader, child = (int(pid) for pid in out.split())
	assert pid_gone(leader)
	assert pid_gone(child)


NEWLINE_PROBE = textwrap.dedent(r"""
	import sys, time
	sys.path.insert(0, {root!r})
	import multiCMD
	# a shown command that has printed one line and runs on; the program leaves once the line is on screen, and the exit hook
	# stops the command
	multiCMD.run_commands([['sh', '-c', 'echo hello; exec sleep 30']], quiet=False, wait_for_return=False)
	deadline = time.monotonic() + 30
	while multiCMD._display.at_line_start and time.monotonic() < deadline:
		time.sleep(0.005)
""")


def test_the_exit_ends_the_last_line_of_a_command_it_stopped_with_a_newline(tmp_path):
	# what a `while read` loop on the program's output needs: it drops a last line that has no newline. A command that ends once
	# the exit has begun gets no closing line ( see __run_command ), which used to end that line
	probe = tmp_path / 'probe.py'
	probe.write_text(NEWLINE_PROBE.format(root=str(PACKAGE_ROOT)))
	done = subprocess.run([sys.executable, str(probe)], stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=60)
	assert done.returncode == 0, done.stderr
	text = done.stdout.decode()
	# the last line is whole, and nothing follows it
	assert text.endswith('\nhello\n'), text
	assert 'Process exited' not in text and done.stderr == b''


FORK_PROBE = textwrap.dedent(r"""
	import os, sys, threading, time
	sys.path.insert(0, {root!r})
	import multiCMD
	how = sys.argv[1]
	if how == 'starting':
		# the parent's start is held after it counts as a start under way ( _starting ), until the child has exited; the exit
		# hook waits for such starts up to _EXIT_START_WAIT, made long enough to tell from an exit that does not wait
		multiCMD._EXIT_START_WAIT = 10
		held, go, real_spawn = threading.Event(), threading.Event(), multiCMD._spawn
		def spawn(*args, **kwargs):
			held.set()
			go.wait(30)
			return real_spawn(*args, **kwargs)
		multiCMD._spawn = spawn
	if how == 'draining':
		# the parent's command has exited, and a process it started holds its output open: it is being drained ( _draining ),
		# which kill_all() reaches too
		task = multiCMD.run_command(['sh', '-c', 'sleep 30 & echo $!'], quiet=True, wait_for_return=False, return_object=True)
		deadline = time.monotonic() + 10
		while not (multiCMD._draining and task.stdout) and time.monotonic() < deadline:
			time.sleep(0.005)
		background = int(task.stdout[0])
	else:
		# the parent's command, which runs for a second and exits 0 unless it is stopped
		task = multiCMD.run_command(['sleep', '1'], quiet=True, wait_for_return=False, return_object=True)
		if how == 'starting':
			held.wait(10)
		else:
			while not task.start_time:
				time.sleep(0.005)
	start = time.monotonic()
	pid = os.fork()
	if pid == 0:
		if how in ('kill_all', 'draining'):
			multiCMD.kill_all()
			os._exit(0)
		if how == 'own':
			# a command of the child's own, still running as it exits: that one is stopped
			own = multiCMD.run_command(['sh', '-c', 'echo $$; exec sleep 30'], quiet=True, wait_for_return=False, return_object=True)
			while not own.stdout:
				time.sleep(0.005)
			print('own', own.stdout[0], flush=True)
		# a normal exit: the exit hooks run
		sys.exit(0)
	_, status = os.waitpid(pid, 0)
	took = time.monotonic() - start
	if how == 'starting':
		go.set()
	if how == 'draining':
		# what the parent's command started is still running, as the child's kill_all() left it: it sent its signals
		# before it ended, so a process it reached is gone ( or a zombie, as nothing here reaps it ) within the wait
		deadline = time.monotonic() + 0.5
		while True:
			try:
				with open('/proc/%d/stat' % background) as stat:
					state = stat.read().rsplit(')', 1)[1].split()[0]
			except OSError:
				state = 'Z'
			if state == 'Z' or time.monotonic() > deadline:
				break
			time.sleep(0.01)
		print('background', 'gone' if state == 'Z' else 'running', flush=True)
		multiCMD.kill_all()
	multiCMD.join_threads(timeout=10)
	print('parent', status, round(took, 2), task.returncode, flush=True)
""")


@pytest.mark.parametrize('how', ['exit', 'kill_all', 'own', 'starting', 'draining'])
def test_a_forked_child_stops_none_of_its_parents_commands(tmp_path, how):
	# 1.75: the child inherited the registry of running commands, and its exit hook ( or kill_all() ) stopped the parent's
	# command ( -15 ); a start under way at the fork held the child's exit for the exit hook's wait; its kill_all() stopped
	# what a command that had exited left running, while it was drained. Its own commands are still stopped at its exit
	probe = tmp_path / 'probe.py'
	probe.write_text(FORK_PROBE.format(root=str(PACKAGE_ROOT)))
	run = subprocess.run([sys.executable, '-W', 'ignore::DeprecationWarning', str(probe), how], stdout=subprocess.PIPE,
		stderr=subprocess.PIPE, universal_newlines=True, timeout=60)
	lines = dict(line.split(' ', 1) for line in run.stdout.splitlines())
	status, took, returncode = lines['parent'].split()
	assert (status, returncode) == ('0', '0'), run.stdout + run.stderr
	# ( 1.75 with 'starting': 10 s, the exit hook's wait )
	assert float(took) < 5, run.stdout
	if how == 'own':
		assert pid_gone(int(lines['own']))
	if how == 'draining':
		assert lines['background'] == 'running', run.stdout
	assert run.stderr == ''


def test_spawn_restores_default_sigpipe_and_sigxfsz(launcher):
	# the exec wrapper is a Python interpreter, which ignores SIGPIPE and SIGXFSZ; commands must not inherit that
	proc, _ = multiCMD._spawn(['grep', 'SigIgn', '/proc/self/status'], subprocess.PIPE, subprocess.DEVNULL)
	out, _ = proc.communicate(timeout=10)
	ignored = int(out.split()[1], 16)
	assert not ignored & (1 << (signal.SIGPIPE - 1))
	assert not ignored & (1 << (signal.SIGXFSZ - 1))


def test_a_command_stopped_before_the_exec_wrapper_made_its_group_is_still_stopped(monkeypatch, tmp_path):
	# before 3.11 the group exists only once the wrapper's Python has called
	# setpgid: a kill right after the start found no group ( ESRCH, swallowed ), took the command for gone and
	# dropped it, and it then ran on, untracked. Here the wrapper takes 1.5 s to get there.
	monkeypatch.setattr(multiCMD, '_HAS_PROCESS_GROUP', False)
	monkeypatch.setattr(multiCMD, '_PGROUP_EXEC', 'import time\ntime.sleep(1.5)\n' + multiCMD._PGROUP_EXEC)
	marker = tmp_path / 'ran'
	proc, pgid = multiCMD._spawn(['sh', '-c', f'touch {marker}; exec sleep 30'], subprocess.DEVNULL, subprocess.DEVNULL)
	multiCMD._register(proc, pgid)
	try:
		multiCMD._kill_commands([(proc, pgid)], signal.SIGINT)
		multiCMD._unregister(proc)
		time.sleep(1)
		# before ( 0e4d015 ): still running, and the command ran once the wrapper got to it
		assert proc.poll() is not None and not marker.exists()
		assert proc not in multiCMD._live_procs
	finally:
		multiCMD._live_procs.pop(proc, None)
		try:
			os.killpg(proc.pid, signal.SIGKILL)
		except OSError:
			pass
		proc.wait(5)


def test_a_command_still_running_stays_registered():
	proc, pgid = multiCMD._spawn(['sleep', '30'], subprocess.DEVNULL, subprocess.DEVNULL)
	multiCMD._register(proc, pgid)
	try:
		multiCMD._unregister(proc)
		assert proc in multiCMD._live_procs
		multiCMD._kill_commands([(proc, pgid)], signal.SIGINT)
		multiCMD._unregister(proc)
		assert proc not in multiCMD._live_procs
	finally:
		multiCMD._live_procs.pop(proc, None)
		multiCMD._kill_commands([(proc, pgid)], signal.SIGKILL)


@pytest.mark.parametrize('quiet', [False, True])
def test_a_command_no_signal_stops_is_dropped_after_a_full_kill(monkeypatch, capfd, quiet):
	# a command in uninterruptible sleep, or not ours to signal ( EPERM, which _send
	# swallows ): here no signal is ever sent. It stayed registered for good, and every later kill_all() and the exit
	# waited their full 2 s for it
	proc, pgid = multiCMD._spawn(['sleep', '30'], subprocess.DEVNULL, subprocess.DEVNULL)
	multiCMD._register(proc, pgid)
	try:
		with monkeypatch.context() as m:
			m.setattr(multiCMD, '_send', lambda *args: None)
			if quiet:
				multiCMD._stop_command(proc, pgid, quiet=True)
			else:
				multiCMD.kill_all()
			assert proc.poll() is None
			# before ( fdc45b9 ): still registered
			assert proc not in multiCMD._live_procs
			started = time.monotonic()
			multiCMD.kill_all()
			multiCMD._kill_running_at_exit()
			assert time.monotonic() - started < 0.5
		err = capfd.readouterr().err
		assert err.count(f'pid {proc.pid} not seen to exit') == (0 if quiet else 1), err
	finally:
		multiCMD._live_procs.pop(proc, None)
		proc.kill()
		proc.wait(5)


@pytest.mark.skipif(not hasattr(signal, 'SIGKILL'), reason='POSIX signals')
def test_kill_all_says_nothing_of_a_command_a_quiet_run_started(monkeypatch, capfd):
	# kill_all() and the exit hook passed no quiet down, so a command no signal stops
	# was named on stderr even when every multiCMD call was quiet ( statblk at exit )
	ran = multiCMD.run_commands([['sleep', '30']], quiet=True, wait_for_return=False, return_object=True)
	deadline = time.monotonic() + 5
	while not multiCMD._live_procs and time.monotonic() < deadline:
		time.sleep(0.01)
	(proc, pgid), = multiCMD._live_procs.copy().items()
	try:
		with monkeypatch.context() as m:
			m.setattr(multiCMD, '_send', lambda *args: None)
			multiCMD.kill_all()
			assert proc not in multiCMD._live_procs and proc.poll() is None
		# before ( fc0c782 ): "multiCMD: pid N is still running after SIGKILL: no longer tracked"
		assert f'pid {proc.pid}' not in capfd.readouterr().err
	finally:
		proc.kill()
		multiCMD.join_threads(timeout=5)
	assert ran[0].returncode == -signal.SIGKILL


def test_every_registry_entry_holds_a_real_process_group_id_or_none(launcher, monkeypatch):
	# ( the incident of 2026-10-23: a prototype stored a "grouped" flag where the group id belongs, and killpg(True, sig)
	# is kill(-1, sig), every process the user may signal ) whatever multiCMD registers, as a command starts or drains,
	# holds the command's pid as its group id, or None
	seen = []
	class Watched(dict):
		def __setitem__(self, proc, pgid):
			seen.append((proc, pgid))
			super().__setitem__(proc, pgid)
	monkeypatch.setattr(multiCMD, '_live_procs', Watched())
	monkeypatch.setattr(multiCMD, '_draining', Watched())
	multiCMD.run_commands([['true'], ['sh', '-c', 'sleep 0.3 & echo a']], quiet=True)
	multiCMD.run_commands([['true']] * 3, max_threads=3, quiet=True)
	multiCMD.run_command(['sleep', '5'], timeout=0.2, quiet=True, pty=os.name != 'nt')
	multiCMD.run_commands([['true']] * 2, quiet=True, wait_for_return=False)
	multiCMD.join_threads()
	ex = multiCMD.AsyncExecutor(max_threads=2, quiet=True)
	ex.run_commands([['true']] * 2)
	ex.wait()
	assert len(seen) >= 10
	bad = [(proc.pid, pgid) for proc, pgid in seen if not (pgid is None or (type(pgid) is int and pgid > 1 and pgid == proc.pid))]
	assert bad == []
