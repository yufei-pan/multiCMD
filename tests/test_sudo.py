import errno
import os
import select
import signal
import subprocess
import sys
import threading
import time

import pytest

import multiCMD
from conftest import PACKAGE_ROOT, has_sudo_binary, pid_gone
from multiCMD import run_command, run_commands, set_sudo


def test_set_sudo_false():
	multiCMD.USE_SUDO = True
	set_sudo(False)
	assert multiCMD.USE_SUDO is False


def test_set_sudo_true_when_root():
	if os.geteuid() != 0:
		pytest.skip("requires root to exercise root-disables-sudo path")
	set_sudo(True)
	assert multiCMD.USE_SUDO is False


def test_set_sudo_true_without_sudo_binary(capsys):
	multiCMD.SUDO_PATH = None
	if os.geteuid() == 0:
		pytest.skip("root path short-circuits before SUDO_PATH check")
	set_sudo(True)
	assert multiCMD.USE_SUDO is False
	err = capsys.readouterr().err
	assert "sudo not found" in err


@pytest.mark.sudo
def test_set_sudo_true_non_root_with_binary():
	if os.geteuid() == 0 or not has_sudo_binary():
		pytest.skip("needs non-root and sudo in PATH")
	set_sudo(True)
	assert multiCMD.USE_SUDO is True


def test_use_sudo_none_path_does_not_crash():
	multiCMD.SUDO_PATH = None
	# Must not raise TypeError from Popen([None, ...])
	result = run_command(["echo", "ok"], quiet=True, use_sudo=True)
	assert result == ["ok"]


# 1.71: on a terminal a command's sudo runs as sudo -n ( it is never in the terminal's foreground ), and sudo -v asks only
# in the foreground. 1.72: with no terminal sudo -v decides: plain sudo where it signed in, sudo -n where it failed ( so
# on sudo 1.8.23, 1.9.5 and 1.9.16 pam_faillock counts one failed login per call, not one per command; 1.9.9 runs PAM for
# sudo -n too, and counts each ). None / True / False: _terminal()'s answers

@pytest.mark.parametrize('where, signed_in, prefix', [(None, True, ['/usr/bin/sudo']), (None, False, ['/usr/bin/sudo', '-n']),
	(True, True, ['/usr/bin/sudo', '-n']), (True, False, ['/usr/bin/sudo', '-n']),
	(False, True, ['/usr/bin/sudo', '-n']), (False, False, ['/usr/bin/sudo', '-n'])])
def test_sudo_prefix_is_sudo_n_on_a_terminal_or_once_sudo_v_failed(monkeypatch, where, signed_in, prefix):
	asked = []
	monkeypatch.setattr(multiCMD, 'SUDO_PATH', '/usr/bin/sudo')
	monkeypatch.setattr(multiCMD, '_terminal', lambda: where)
	monkeypatch.setattr(multiCMD, '_validate_sudo', lambda where: asked.append(where) or signed_in)
	tasks = multiCMD._build_tasks([['id', '-u'], 'echo hi'], use_sudo=True)
	assert [task.command for task in tasks] == [prefix + ['id', '-u'], prefix + ['echo', 'hi']]
	# sudo -v ran once, told where it runs
	assert asked == [where]
	# shell mode wraps the shell, and set_sudo's global takes the same prefix
	tasks = multiCMD._build_tasks(['echo hi'], use_sudo=True, shell=True)
	assert tasks[0].command == prefix + ['/bin/sh', '-c', 'echo hi']
	multiCMD.USE_SUDO = True
	tasks = multiCMD._build_tasks(['id'])
	assert tasks[0].command == prefix + ['id']
	assert asked == [where] * 3


def test_one_answer_of_the_terminal_decides_both_sudo_v_and_the_prefix(monkeypatch):
	# the terminal is asked once per call: were sudo -v told "none" ( so it may sign in for plain sudo ) and the prefix
	# decided on a second answer, the two could disagree
	answers = [None, True]
	asked = []
	monkeypatch.setattr(multiCMD, 'SUDO_PATH', '/usr/bin/sudo')
	monkeypatch.setattr(multiCMD, '_terminal', lambda: answers.pop(0))
	monkeypatch.setattr(multiCMD, '_validate_sudo', lambda where: asked.append(where) or True)
	tasks = multiCMD._build_tasks([['id']], use_sudo=True)
	assert (asked, tasks[0].command, answers) == ([None], ['/usr/bin/sudo', 'id'], [True])


def test_sudo_v_runs_once_the_arguments_are_checked(monkeypatch):
	# a call refused for its command, env, extra_env, pass_fds or max_threads runs nothing, sudo -v included ( on a terminal
	# it would ask for a password first )
	monkeypatch.setattr(multiCMD, 'SUDO_PATH', '/usr/bin/sudo')
	monkeypatch.setattr(multiCMD, '_terminal', lambda: None)
	def fail(where):
		raise AssertionError('sudo -v ran for a call that is refused')
	monkeypatch.setattr(multiCMD, '_validate_sudo', fail)
	with pytest.raises(ValueError):
		multiCMD.run_commands([['id']], use_sudo=True, extra_env={'': '1'})
	with pytest.raises(ValueError):
		multiCMD.run_commands([['id']], use_sudo=True, env={'A=B': '1'}, quiet=True)
	multiCMD.USE_SUDO = True
	with pytest.raises(ValueError, match='cannot parse command'):
		multiCMD.run_commands(["echo 'oops"], use_sudo=True, quiet=True)
	with pytest.raises(ValueError):
		multiCMD.AsyncExecutor().run_commands([['id']], pass_fds=(-1,))
	# a max_threads that is not a whole number ( None, a string as in 1.71; 1.5 and 2.5 from 1.74 ) raises before it too
	for max_threads in (None, '2', 1.5, 2.5):
		with pytest.raises(TypeError):
			multiCMD.run_commands([['id']], use_sudo=True, max_threads=max_threads, quiet=True)
	# the executor reads one given to the call ( None: not given ), and the object default only to make a semaphore for a call
	# that brings none; and one that is not a whole number is refused the same way
	for max_threads in ('2', 1.5):
		with pytest.raises(TypeError):
			multiCMD.AsyncExecutor().run_commands([['id']], max_threads=max_threads, sem=None, quiet=True)
		with pytest.raises(TypeError):
			multiCMD.AsyncExecutor().run_commands([['id']], max_threads=max_threads, quiet=True)
	with pytest.raises(TypeError):
		multiCMD.AsyncExecutor(max_threads=1.5, semaphore=None).run_commands([['id']], quiet=True)


@pytest.mark.parametrize('signed_in', [True, False])
def test_off_posix_sudo_stays_plain_and_runs_no_sudo_v(monkeypatch, signed_in):
	# Windows' own sudo takes neither -v nor -n ( 1.70 and 1.71 ran plain sudo there ): no sudo -v, whatever it would answer
	monkeypatch.setattr(multiCMD, '_IS_POSIX', False)
	monkeypatch.setattr(multiCMD, 'SUDO_PATH', 'C:/sudo.exe')
	asked = []
	monkeypatch.setattr(multiCMD, '_validate_sudo', lambda where: asked.append(where) or signed_in)
	assert multiCMD._build_tasks([['id']], use_sudo=True)[0].command == ['C:/sudo.exe', 'id']
	assert multiCMD._build_tasks([['id']], use_sudo=True, dry_run=True)[0].command == ['C:/sudo.exe', 'id']
	assert asked == []


def test_no_sudo_asks_nothing_of_the_terminal(monkeypatch):
	def fail():
		raise AssertionError('the terminal is looked at only for sudo')
	monkeypatch.setattr(multiCMD, '_terminal', fail)
	tasks = multiCMD._build_tasks(['id'])
	assert tasks[0].command == ['id']


# the background one writes its refusal nowhere ( stderr to /dev/null ): to the terminal, under `stty tostop`, it stops the
# process group; the others keep sudo's own stderr, which is what an operator reads of a failed sign-in. It answers
# whether sudo -v signed in, by its exit
@pytest.mark.parametrize('where, argv, kwargs', [(None, ['/usr/bin/sudo', '-v'], {}), (True, ['/usr/bin/sudo', '-v'], {}),
	(False, ['/usr/bin/sudo', '-n', '-v'], {'stderr': subprocess.DEVNULL})])
@pytest.mark.parametrize('returncode, signed_in', [(0, True), (1, False)])
def test_sudo_v_asks_only_in_the_terminals_foreground(monkeypatch, where, argv, kwargs, returncode, signed_in):
	calls = []
	monkeypatch.setattr(multiCMD, 'SUDO_PATH', '/usr/bin/sudo')
	def run(*args, **kwargs):
		calls.append((args, kwargs))
		return subprocess.CompletedProcess(args[0], returncode)
	monkeypatch.setattr(multiCMD.subprocess, 'run', run)
	assert multiCMD._validate_sudo(where) is signed_in
	assert calls == [((argv,), kwargs)]


def test_sudo_v_that_cannot_start_has_not_signed_in(monkeypatch, capsys):
	monkeypatch.setattr(multiCMD, 'SUDO_PATH', '/no/such/sudo')
	assert multiCMD._validate_sudo(None) is False
	assert 'sudo validation failed' in capsys.readouterr().err


# with no terminal ( cron, ssh without -t ), through the library, with a stand-in sudo that logs its arguments: where its
# sudo -v fails, each command runs as sudo -n; where it signs in, as plain sudo
_NO_TERMINAL_PROBE = r'''
import sys
sys.path.insert(0, sys.argv[1])
import multiCMD
multiCMD.SUDO_PATH = sys.argv[2]
tasks = multiCMD.run_commands([['id', '-u'], ['true']], quiet=True, use_sudo=True, return_object=True)
print(multiCMD._terminal(), [task.returncode for task in tasks])
'''


@pytest.mark.skipif(os.name != 'posix', reason='a controlling terminal is POSIX only')
@pytest.mark.parametrize('validates, expected', [(0, ['-v', '-V', 'id -u', 'true']), (1, ['-v', '-V', '-n id -u', '-n true'])])
def test_with_no_terminal_sudo_v_decides_the_prefix(tmp_path, validates, expected):
	log = tmp_path / 'sudo.log'
	sudo = tmp_path / 'sudo'
	sudo.write_text('#!/bin/sh\necho "$*" >> %s\n[ "$1" = -v ] && exit %d\nexit 0\n' % (log, validates))
	sudo.chmod(0o755)
	proc = subprocess.run([sys.executable, '-c', _NO_TERMINAL_PROBE, str(PACKAGE_ROOT), str(sudo)], stdin=subprocess.DEVNULL,
		stdout=subprocess.PIPE, stderr=subprocess.PIPE, start_new_session=True, universal_newlines=True, timeout=60)
	assert (proc.stdout, proc.stderr) == ('None [0, 0]\n', '')
	assert log.read_text().splitlines() == expected


def _refused(*args):
	raise PermissionError(errno.EPERM, os.strerror(errno.EPERM))


def _sudo_task():
	'''A task as `use_sudo` makes one'''
	task = multiCMD.Task(['sudo', 'x'])
	task._under_sudo = True
	return task


through_sudo = pytest.mark.skipif(os.name != 'posix' or not multiCMD._HAS_PROCESS_GROUP, reason='process groups are POSIX only, and Popen(process_group=) needs Python 3.11+')


@pytest.fixture
def sudo_log(monkeypatch, tmp_path):
	'''
	A sudo like 1.8.23 ( CentOS 7 ), which runs with no uid but root's: the kernel refuses every signal of the user's but SIGCONT. The
	stand-in notes each kill it runs, with the process group it runs in itself, in the log it returns. It is slow with a SIGINT, by the
	seconds in the environment's SLOW
	'''
	log, sudo = tmp_path / 'sudo.log', tmp_path / 'sudo'
	sudo.write_text('#!/bin/sh\n[ "$1" != -v ] || exit 0\nif [ "$2" != timeout ]; then\n\t[ "$1" != -n ] || shift\n\texec "$@"\nfi\n'
		'[ "$5" != -2 ] || sleep "${SLOW:-0}"\necho "$*, in group" $(ps -o pgid= -p $$) >> %s\nkill -s "${5#-}" -- "$7"\n' % log)
	sudo.chmod(0o755)
	real = os.killpg
	def killpg(pgid, sig):
		real(pgid, sig if sig == signal.SIGCONT else 0)
		if sig != signal.SIGCONT:
			_refused()
	monkeypatch.setattr(os, 'killpg', killpg)
	monkeypatch.setattr(multiCMD, 'SUDO_PATH', str(sudo))
	return log


@through_sudo
def test_where_no_signal_of_ours_reaches_sudo_it_sends_the_stops_itself(sudo_log):
	# up to 1.86 a stop gave up after 2 s, and the command ran on as root
	task = run_command(['sh', '-c', 'echo $$; exec sleep 30'], timeout=1, quiet=True, use_sudo=True, return_object=True)
	assert task.returncode == 124 and pid_gone(task.stdout[0])
	# each from the group it goes to: not from ours, the terminal's foreground, where several side by side left it raw ( Defaults use_pty )
	run_commands([['sleep', '30']] * 2, max_threads=2, quiet=True, use_sudo=True, wait_for_return=False)
	deadline = time.monotonic() + 20
	while len(multiCMD._live_procs) < 2 and time.monotonic() < deadline:
		time.sleep(0.01)
	groups = [proc.pid for proc in multiCMD._live_procs.copy()]
	multiCMD.kill_all()
	multiCMD.join_threads(timeout=10)
	asked = sudo_log.read_text().splitlines()
	assert not multiCMD._live_procs and len(groups) == 2
	# ( -15, not -s 15: after that the kill of procps, on Debian and Ubuntu, takes a group's number below 94 for a signal, and sends nothing )
	assert [group for group in groups if '-n timeout 9 /bin/kill -15 -- -%d, in group %d' % (group, group) not in asked] == [], asked


@through_sudo
def test_a_stop_through_sudo_reaches_what_its_command_left_running(sudo_log):
	# a shell starts a background job deaf to SIGINT, the first signal: that one ends the shell, and with it sudo, and the job ran on as root.
	# Here it is deaf to SIGTERM as well, so that the SIGKILL goes through sudo too
	task = run_command(['sh', '-c', 'trap "" TERM; sleep 30 & echo $!; wait'], timeout=1, quiet=True, use_sudo=True, return_object=True)
	assert task.returncode == 124 and pid_gone(task.stdout[0])


@through_sudo
@pytest.mark.parametrize('seconds, signals', [('1.5', ['-2', '-15']), ('30', ['-15'])], ids=['slow', 'hangs'])
def test_a_stop_waits_for_the_sudo_that_sends_a_signal_but_not_for_good(sudo_log, monkeypatch, seconds, signals):
	# the next signal goes out once this one has arrived; one that hangs ( a directory server that does not answer ) holds a stop up for 5 s
	monkeypatch.setenv('SLOW', seconds)
	begun = time.monotonic()
	# ( deaf to the SIGINT, so that there is somebody left for the SIGTERM )
	task = run_command(['sh', '-c', 'trap "" INT; sleep 30'], timeout=1, quiet=True, use_sudo=True, return_object=True)
	assert task.returncode == 124 and time.monotonic() - begun < 20
	assert [line.split()[4] for line in sudo_log.read_text().splitlines()] == signals


# what the sudo that sends a signal says ( `a password is required` ) and reads is not the program's
_ASIDE = r'''
import os, signal, subprocess, sys
sys.path.insert(0, sys.argv[1])
import multiCMD
def refused(pgid, sig):
	raise PermissionError
os.killpg, multiCMD.SUDO_PATH = refused, sys.argv[2]
proc = subprocess.Popen(['sleep', '30'], stdin=subprocess.DEVNULL, process_group=0)
proc._multicmd_task = multiCMD.Task(['sudo', 'x'])
proc._multicmd_task._under_sudo = True
try:
	multiCMD._send_all([(proc, proc.pid)], signal.SIGTERM, multiCMD.time.monotonic())
	print(os.read(0, 100).decode(), end='')
finally:
	proc.kill()
	proc.wait()
'''


@through_sudo
def test_the_sudo_that_sends_a_signal_neither_shows_nor_reads_anything(tmp_path):
	sudo = tmp_path / 'sudo'
	sudo.write_text('#!/bin/sh\necho out\necho err >&2\ncat > %s\nexit 1\n' % (tmp_path / 'read'))
	sudo.chmod(0o755)
	proc = subprocess.run([sys.executable, '-c', _ASIDE, str(PACKAGE_ROOT), str(sudo)], input='typed\n', stdout=subprocess.PIPE,
		stderr=subprocess.PIPE, universal_newlines=True, timeout=30)
	assert (proc.stdout, proc.stderr, (tmp_path / 'read').read_text()) == ('typed\n', '', '')


@through_sudo
def test_a_sigkill_that_reaches_sudo_alone_goes_to_its_command_through_sudo(monkeypatch, tmp_path):
	# a sudo newer than 1.8.23 keeps the user's uid: the kernel lets a signal of the user's reach it, and nothing else of its group. It hands
	# SIGINT and SIGTERM on, but a SIGKILL ends it without a word, and a command deaf to those two ran on as root
	sudo = tmp_path / 'sudo'
	sudo.write_text('#!/bin/sh\n[ "$1" != -v ] || exit 0\n[ "$1" != -n ] || shift\nif [ "$1" = timeout ]; then\n\tkill -s "${4#-}" -- "$6"\n\texit\nfi\ntrap : INT TERM\n"$@"\n')
	sudo.chmod(0o755)
	real = os.killpg
	monkeypatch.setattr(os, 'killpg', lambda pgid, sig: os.kill(pgid, sig) if sig else real(pgid, 0))
	monkeypatch.setattr(multiCMD, 'SUDO_PATH', str(sudo))
	task = run_command(['sh', '-c', 'trap "" INT TERM; echo $$; sleep 30; :'], timeout=1, quiet=True, use_sudo=True, return_object=True)
	assert task.returncode == 124 and pid_gone(task.stdout[0])


@through_sudo
def test_after_a_sigkill_sudo_is_asked_only_for_what_is_still_there_a_moment_later(monkeypatch):
	# a killed process is not gone as killpg() returns. Here the command goes at the first wait, and what it started at the next: sudo is
	# asked for neither. With use_pty its command ends with it like this, and a kill would signal nobody
	proc, pgid = multiCMD._spawn_process(['sh', '-c', 'sleep 30 & echo; wait'], subprocess.PIPE, subprocess.DEVNULL)
	proc._multicmd_task = _sudo_task()
	proc.stdout.readline()
	real_killpg, real_sleep, due, asked = os.killpg, time.sleep, [], []
	def killpg(pgid, sig):
		if sig != signal.SIGKILL:
			return real_killpg(pgid, sig)
		due[:] = [lambda: os.kill(pgid, sig), lambda: real_killpg(pgid, sig)]
	def sleep(seconds):
		if due:
			due.pop(0)()
		real_sleep(seconds)
	def popen(*args, **kwargs):
		asked.append(args)
		raise OSError(errno.EPERM, os.strerror(errno.EPERM))
	monkeypatch.setattr(os, 'killpg', killpg)
	monkeypatch.setattr(time, 'sleep', sleep)
	monkeypatch.setattr(subprocess, 'Popen', popen)
	try:
		multiCMD._send_all([(proc, pgid)], signal.SIGKILL, multiCMD.time.monotonic())
		assert not asked
	finally:
		try:
			real_killpg(pgid, signal.SIGKILL)
		except ProcessLookupError:
			pass
		proc.wait()
		proc.stdout.close()


@through_sudo
@pytest.mark.parametrize('lost', [0, 1])
def test_the_sigkill_of_an_interrupted_exit_goes_through_sudo_too(sudo_log, monkeypatch, lost):
	# a second Ctrl-C ends the exit hook's own stop: what is still registered gets a SIGKILL at once, and once more where the sudo that
	# sends it is ended before it has, as by a signal that the stop before had under way to their group. lost: how many of the sudos end so
	proc, pgid = multiCMD._spawn_process(['sleep', '30'], subprocess.DEVNULL, subprocess.DEVNULL)
	proc._multicmd_task = _sudo_task()
	multiCMD._register(proc, pgid)
	def interrupted():
		raise KeyboardInterrupt
	monkeypatch.setattr(multiCMD, '_kill_registered', interrupted)
	real, asked = subprocess.Popen, []
	def popen(args, **kwargs):
		asked.append(args)
		if len(asked) <= lost:
			return real(['sh', '-c', 'kill $$'], **kwargs)
		started = real(args, **kwargs)
		# ( a killed command can still be there when the sudo that killed it, in the same group, has ended )
		proc.wait(10)
		return started
	monkeypatch.setattr(subprocess, 'Popen', popen)
	send, signalled = multiCMD._send, []
	def noting(*command):
		signalled.append(command)
		return send(*command)
	monkeypatch.setattr(multiCMD, '_send', noting)
	try:
		with pytest.raises(KeyboardInterrupt):
			multiCMD._kill_running_at_exit()
		assert proc.wait(10) == -signal.SIGKILL
		assert (len(asked), len(signalled)) == (1 + lost, 1 + lost)
	finally:
		proc.kill()
		proc.wait()
		multiCMD._unregister(proc)


@through_sudo
def test_an_interrupted_exit_asks_no_second_sudo_where_the_first_hangs(sudo_log, monkeypatch):
	# a directory server that does not answer: the second SIGKILL would wait 5 s more for a sudo that hangs too
	proc, pgid = multiCMD._spawn_process(['sleep', '30'], subprocess.DEVNULL, subprocess.DEVNULL)
	proc._multicmd_task = _sudo_task()
	multiCMD._register(proc, pgid)
	def interrupted():
		raise KeyboardInterrupt
	monkeypatch.setattr(multiCMD, '_kill_registered', interrupted)
	real, sudos = subprocess.Popen, []
	def hangs(args, **kwargs):
		sudos.append(real(['sleep', '30'], **kwargs))
		return sudos[-1]
	monkeypatch.setattr(subprocess, 'Popen', hangs)
	try:
		with pytest.raises(KeyboardInterrupt):
			multiCMD._kill_running_at_exit()
		assert len(sudos) == 1
	finally:
		for started in sudos + [proc]:
			started.kill()
			started.wait()
		multiCMD._unregister(proc)


@pytest.mark.skipif(os.name != 'posix', reason='only a sudo makes that kill wait')
def test_an_interrupt_in_the_last_kill_of_an_interrupted_exit_leaves_the_display_shut(monkeypatch):
	# that kill waits for the sudos that send it, and one more Ctrl-C ends the wait: a command's output still being written then had the
	# interpreter abort ( Fatal Python error, 134 )
	def interrupted(*args):
		raise KeyboardInterrupt
	monkeypatch.setattr(multiCMD, '_kill_registered', interrupted)
	monkeypatch.setattr(multiCMD, '_send_all', interrupted)
	monkeypatch.setattr(multiCMD, '_display', multiCMD._Display())
	with pytest.raises(KeyboardInterrupt):
		multiCMD._kill_running_at_exit()
	assert multiCMD._display.shut


@through_sudo
@pytest.mark.parametrize('times, reaches', [(2, True), (10 ** 6, False)], ids=['for a moment', 'for good'])
def test_a_stop_that_finds_no_descriptor_for_its_sudo_tries_again_for_a_while(sudo_log, monkeypatch, times, reaches):
	# a Ctrl-C over hundreds of commands starts a sudo for each at one moment: under the usual open-file limit ( 1024 ) they took each other's
	# descriptors, and nearly all the commands ran on as root
	proc, pgid = multiCMD._spawn_process(['sleep', '30'], subprocess.DEVNULL, subprocess.DEVNULL)
	proc._multicmd_task = _sudo_task()
	real, tried = subprocess.Popen, []
	def popen(*args, **kwargs):
		tried.append(args)
		if len(tried) <= times:
			raise OSError(errno.EMFILE, os.strerror(errno.EMFILE))
		return real(*args, **kwargs)
	monkeypatch.setattr(subprocess, 'Popen', popen)
	begun = time.monotonic()
	try:
		multiCMD._send_all([(proc, pgid)], signal.SIGTERM, multiCMD.time.monotonic())
		assert time.monotonic() - begun < 20 and len(tried) >= 3
		assert (proc.wait(10) == -signal.SIGTERM) if reaches else (proc.poll() is None)
	finally:
		proc.kill()
		proc.wait()


def _started(count):
	'''Commands as `use_sudo` starts them, for a stop: ( Popen, process group id ) pairs'''
	commands = [multiCMD._spawn_process(['sleep', '30'], subprocess.PIPE, subprocess.DEVNULL) for _ in range(count)]
	for proc, _ in commands:
		proc._multicmd_task = _sudo_task()
	return commands


def _end(commands, killpg=os.killpg):
	for proc, pgid in commands:
		try:
			killpg(pgid, signal.SIGKILL)
		except ProcessLookupError:
			pass
		proc.wait()
		proc.stdout.close()


def _sudo_that(monkeypatch, tmp_path, script):
	'''A sudo that runs script for each kill it is asked for, noted in the log it returns; no signal of ours reaches a command'''
	log, sudo = tmp_path / 'sudo.log', tmp_path / 'sudo'
	sudo.write_text('#!/bin/sh\necho "$5 $7" >> %s\n%s\n' % (log, script))
	sudo.chmod(0o755)
	real = os.killpg
	def killpg(pgid, sig):
		real(pgid, 0)
		if sig:
			_refused()
	monkeypatch.setattr(os, 'killpg', killpg)
	monkeypatch.setattr(multiCMD, 'SUDO_PATH', str(sudo))
	return log


@through_sudo
def test_the_first_sudos_refusal_speaks_for_the_rest_of_the_stop(monkeypatch, tmp_path):
	# 1.87 asked three times for each command, 11 s for 300 on two cores, and each refusal can be a failed login
	log = _sudo_that(monkeypatch, tmp_path, 'exit 1')
	commands = _started(5)
	wait, waits = multiCMD._wait_all, []
	monkeypatch.setattr(multiCMD, '_wait_all', lambda commands, timeout, groups=False: waits.append(timeout) or wait(commands, timeout, groups))
	try:
		multiCMD._kill_commands(commands, signal.SIGINT, quiet=True)
		assert log.read_text() == '-2 -%d\n' % commands[0][1]
		# ( nor a wait for what our own SIGKILL may have ended, before sudo is asked )
		assert waits == [5, 1, 1]
		assert all(proc.poll() is None for proc, _ in commands)
		# nothing of it is kept: the next stop asks again ( the user can have run `sudo -v` meanwhile )
		multiCMD._kill_commands(commands[1:], signal.SIGTERM, quiet=True)
		assert log.read_text().splitlines()[1:] == ['-15 -%d' % commands[1][1]]
	finally:
		monkeypatch.undo()
		_end(commands)


@through_sudo
def test_one_refusal_speaks_for_the_stops_that_had_begun_side_by_side(monkeypatch, tmp_path):
	# a Ctrl-C over many commands is a stop for each, in the command's own thread. The first sudo is slow, so that all have begun
	log = _sudo_that(monkeypatch, tmp_path, 'sleep 2\nexit 1')
	commands = _started(8)
	stops = [threading.Thread(target=multiCMD._kill_commands, args=([command], signal.SIGINT, True)) for command in commands]
	try:
		for stop in stops:
			stop.start()
		for stop in stops:
			stop.join(30)
		assert len(log.read_text().splitlines()) == 1
	finally:
		monkeypatch.undo()
		_end(commands)


@through_sudo
def test_a_kill_that_finds_nobody_is_no_refusal(monkeypatch, tmp_path):
	# both end with 1. Here the first command ends as its sudo is asked, and the others are to be stopped all the same
	commands = _started(3)
	first = commands[0][0]
	real, killpg = subprocess.Popen, os.killpg
	log = _sudo_that(monkeypatch, tmp_path, 'kill -s KILL -- "$7"')
	def popen(args, **kwargs):
		if args[-1] == '-%d' % first.pid:
			# ( it has ended, and nobody has reaped it, before the kill looks )
			killpg(first.pid, signal.SIGKILL)
			os.waitid(os.P_PID, first.pid, os.WEXITED | os.WNOWAIT)
			return real(['sh', '-c', 'exit 1'])
		return real(args, **kwargs)
	monkeypatch.setattr(subprocess, 'Popen', popen)
	try:
		assert multiCMD._send_all(commands, signal.SIGTERM, time.monotonic()) is True
		assert [proc.wait(10) for proc, _ in commands] == [-signal.SIGKILL] * 3 and first.returncode == -signal.SIGKILL
		assert sorted(log.read_text().splitlines()) == sorted('-15 -%d' % pgid for _, pgid in commands[1:])
	finally:
		monkeypatch.undo()
		_end(commands)


@through_sudo
def test_where_the_first_sudo_hangs_the_others_are_asked_and_not_waited_for(monkeypatch, tmp_path):
	# as in 1.87 the signals go out once a directory server answers; the wait stays 5 s, not 5 s for the first and 5 s for the rest
	log = _sudo_that(monkeypatch, tmp_path, 'exec sleep 30')
	commands = _started(3)
	begun = time.monotonic()
	try:
		assert multiCMD._send_all(commands, signal.SIGTERM, begun) is False
		assert 5 <= time.monotonic() - begun < 9
		time.sleep(1)
		assert len(log.read_text().splitlines()) == 3
	finally:
		monkeypatch.undo()
		_end(commands)


@through_sudo
def test_a_sigkill_goes_out_again_where_its_sudo_was_ended_before_it_had_sent_it(monkeypatch, tmp_path):
	# a SIGTERM's sudo that took longer than its 5 s, on a busy host, signals its group then, and the SIGKILL's sudo is in it: one command of
	# 300 was left
	log = _sudo_that(monkeypatch, tmp_path, '[ "$5" = -9 ] || exit 0\n[ -e %s ] || { : > %s; kill -15 $$; }\nkill -s KILL -- "$7"' % ((tmp_path / 'lost',) * 2))
	commands = _started(1)
	try:
		multiCMD._kill_commands(commands, signal.SIGINT, quiet=True)
		assert commands[0][0].poll() == -signal.SIGKILL
		assert [line.split()[0] for line in log.read_text().splitlines()] == ['-2', '-15', '-18', '-9', '-9']
	finally:
		monkeypatch.undo()
		_end(commands)


@through_sudo
def test_a_stop_goes_on_where_the_first_ask_was_cut_short(monkeypatch, tmp_path):
	# a second Ctrl-C ends a stop as it waits for its first sudo: whoever waits for that answer waits 5 s at most, and nobody after them
	monkeypatch.setattr(multiCMD, '_first_ask', [time.monotonic(), 0, False])
	_sudo_that(monkeypatch, tmp_path, 'kill -s KILL -- "$7"')
	commands = _started(2)
	try:
		for command, least, most in ((commands[0], 4, 15), (commands[1], 0, 4)):
			begun = time.monotonic()
			multiCMD._send_all([command], signal.SIGTERM, begun)
			assert command[0].wait(10) == -signal.SIGKILL and least <= time.monotonic() - begun < most
	finally:
		monkeypatch.undo()
		_end(commands)


@through_sudo
def test_a_command_that_a_sigkill_ended_is_not_the_one_that_sudo_is_asked_for_first(monkeypatch, tmp_path):
	# with a newer sudo a SIGKILL is the first signal that sudo is asked for: of commands of which some end by ours, the first that does not
	log = _sudo_that(monkeypatch, tmp_path, 'exit 1')
	commands = _started(3)
	refusing = os.killpg
	def killpg(pgid, sig):
		# ( taken by the sudo of each, and the first command ends with its sudo )
		if not sig:
			refusing(pgid, 0)
		elif pgid == commands[0][1]:
			commands[0][0].kill()
	monkeypatch.setattr(os, 'killpg', killpg)
	try:
		multiCMD._send_all(commands, signal.SIGKILL, time.monotonic())
		assert log.read_text() == '-9 -%d\n' % commands[1][1]
	finally:
		monkeypatch.undo()
		_end(commands)


@through_sudo
def test_a_stop_looks_again_before_each_try_for_its_sudo(sudo_log, monkeypatch):
	# the command ends while no descriptor is free: what is left of it is a process not yet reaped, which holds the group but is nobody
	proc, pgid = multiCMD._spawn_process(['sleep', '30'], subprocess.DEVNULL, subprocess.DEVNULL)
	proc._multicmd_task = _sudo_task()
	tried = []
	def popen(*args, **kwargs):
		tried.append(args)
		proc.kill()
		time.sleep(0.2)
		raise OSError(errno.EMFILE, os.strerror(errno.EMFILE))
	monkeypatch.setattr(subprocess, 'Popen', popen)
	try:
		multiCMD._send_all([(proc, pgid)], signal.SIGTERM, multiCMD.time.monotonic())
		assert len(tried) == 1
	finally:
		proc.kill()
		proc.wait()


@through_sudo
def test_no_sudo_starts_for_a_group_of_another_session_or_one_that_has_gone(sudo_log, monkeypatch):
	# neither group can be joined, so no sudo starts
	other = subprocess.Popen(['sleep', '30'], start_new_session=True)
	gone = subprocess.Popen(['true'], process_group=0)
	gone.wait()
	try:
		other._multicmd_task = gone._multicmd_task = _sudo_task()
		monkeypatch.setattr(os, 'killpg', _refused)
		multiCMD._send_all([(other, other.pid), (gone, gone.pid)], signal.SIGTERM, multiCMD.time.monotonic())
		time.sleep(0.2)
		assert other.poll() is None and not sudo_log.exists()
	finally:
		other.kill()
		other.wait()


@pytest.mark.skipif(os.name != 'posix', reason='a stand-in for sudo that is a script')
@pytest.mark.parametrize('first_line, through', [('Sudo version 1.8.23', True), ('Sudo version 1.9.9', False), ('Sudo version 1.9.9p1', False),
	('1.9.9 sudo bertsioa', False), ('Sudo version 1.9.17p2', True)])
def test_no_signal_goes_through_sudo_1_9_9(monkeypatch, tmp_path, first_line, through):
	# each `sudo -n` that it refuses is a failed login: a Ctrl-C over a few commands locked the account ( pam_faillock )
	log, sudo = tmp_path / 'sudo.log', tmp_path / 'sudo'
	sudo.write_text('#!/bin/sh\necho "$*" >> %s\n[ "$1" != -V ] || echo "%s"\n' % (log, first_line))
	sudo.chmod(0o755)
	monkeypatch.setattr(multiCMD, 'SUDO_PATH', str(sudo))
	assert [multiCMD._build_tasks(['x'], use_sudo=True)[0]._under_sudo for _ in range(2)] == [through, through]
	# asked once for a program, not for each call
	assert log.read_text().splitlines().count('-V') == 1
	# one that cannot be asked gets none either
	assert multiCMD._refusals_count(str(tmp_path / 'none')) is True


@pytest.mark.skipif(os.name != 'posix', reason='a stand-in for sudo that is a script')
def test_a_dry_run_starts_no_sudo(monkeypatch, tmp_path):
	monkeypatch.setattr(multiCMD, 'SUDO_PATH', str(tmp_path / 'sudo'))
	monkeypatch.setattr(multiCMD.subprocess, 'run', lambda *args, **kwargs: pytest.fail('a dry run started %r' % (args,)))
	assert multiCMD._build_tasks(['x'], use_sudo=True, dry_run=True)[0]._under_sudo is False


@pytest.mark.skipif(os.name != 'posix', reason='process groups are POSIX only')
def test_sudo_is_asked_to_signal_only_the_group_of_what_it_was_started_for(monkeypatch):
	# a refusal, or a SIGKILL that something took, says nothing alone: what runs under no sudo of ours is not root's by our doing, a sudo
	# that the caller typed too
	monkeypatch.setattr(multiCMD, 'SUDO_PATH', '/usr/bin/sudo')
	monkeypatch.setattr(multiCMD, '_refusals_count', lambda sudo: False)
	monkeypatch.setattr(multiCMD, '_validate_sudo', lambda where: True)
	proc = subprocess.Popen(['sleep', '30'])
	try:
		for has_group, command, use_sudo, asked in ((True, 'x', True, True), (True, 'x', False, False), (True, '/usr/bin/sudo x', False, False), (False, 'x', True, False)):
			monkeypatch.setattr(multiCMD, '_HAS_PROCESS_GROUP', has_group)
			proc._multicmd_task, = multiCMD._build_tasks([command], use_sudo=use_sudo)
			for killpg, sig in ((_refused, signal.SIGTERM), (lambda pgid, sig: None, signal.SIGKILL)):
				monkeypatch.setattr(os, 'killpg', killpg)
				assert multiCMD._send(proc, proc.pid, sig) is asked
	finally:
		proc.kill()
		proc.wait()


@pytest.mark.parametrize('where', [True, False], ids=['foreground', 'background'])
def test_dry_run_shows_sudo_n_on_a_terminal(monkeypatch, capsys, where):
	monkeypatch.setattr(multiCMD, 'SUDO_PATH', '/usr/bin/sudo')
	monkeypatch.setattr(multiCMD, '_terminal', lambda: where)
	multiCMD.run_commands([['id']], dry_run=True, use_sudo=True)
	assert capsys.readouterr().out == '/usr/bin/sudo -n id\n'


class _FakeTty:
	'''os.open( '/dev/tty' ) and os.tcgetpgrp() for _terminal(): the descriptor is a real one ( /dev/null ), and closes are counted'''
	def __init__(self, monkeypatch, opens=True, pgrp=None, error=False):
		self.fds, self.closed = [], []
		real_open, real_close = os.open, os.close
		def fake_open(path, flags, *args):
			assert path == '/dev/tty' and flags & os.O_NOCTTY
			if not opens:
				raise OSError(6, 'No such device or address', path)
			fd = real_open(os.devnull, os.O_RDONLY)
			self.fds.append(fd)
			return fd
		def fake_close(fd):
			self.closed.append(fd)
			real_close(fd)
		def fake_tcgetpgrp(fd):
			assert fd in self.fds
			if error:
				raise OSError(25, 'Inappropriate ioctl for device')
			return os.getpgrp() if pgrp is None else pgrp
		monkeypatch.setattr(multiCMD.os, 'open', fake_open)
		monkeypatch.setattr(multiCMD.os, 'close', fake_close)
		monkeypatch.setattr(multiCMD.os, 'tcgetpgrp', fake_tcgetpgrp)


@pytest.mark.skipif(os.name != 'posix', reason='a controlling terminal is POSIX only')
@pytest.mark.parametrize('opens, pgrp, error, answer', [
	(False, None, False, None),
	(True, None, False, True),
	(True, -1, False, False),
	(True, None, True, False),
])
def test_terminal_answers(monkeypatch, opens, pgrp, error, answer):
	tty = _FakeTty(monkeypatch, opens=opens, pgrp=os.getpgrp() + 1 if pgrp == -1 else pgrp, error=error)
	assert multiCMD._terminal() is answer
	# the descriptor it opened is closed, whatever the answer
	assert tty.closed == tty.fds


def test_terminal_is_none_off_posix(monkeypatch):
	monkeypatch.setattr(multiCMD, '_IS_POSIX', False)
	monkeypatch.setattr(multiCMD.os, 'open', lambda *args: pytest.fail('/dev/tty is not opened off POSIX'))
	assert multiCMD._terminal() is None


# a session leader that takes the pty as its controlling terminal ( TIOCSCTTY ) is in its foreground, and so is a child
# left in its process group; a child moved to a process group of its own is not; and with no controlling terminal there
# is none
_TERMINAL_PROBE = r'''
import fcntl, os, sys, termios
sys.path.insert(0, sys.argv[1])
import multiCMD
if sys.argv[2] == 'tty':
	fcntl.ioctl(0, termios.TIOCSCTTY, 0)
print('leader', multiCMD._terminal(), flush=True)
for name in ('same group', 'own group'):
	pid = os.fork()
	if pid == 0:
		if name == 'own group':
			os.setpgid(0, 0)
		print(name, multiCMD._terminal(), flush=True)
		os._exit(0)
	os.waitpid(pid, 0)
'''


@pytest.mark.skipif(os.name != 'posix', reason='a controlling terminal is POSIX only')
@pytest.mark.parametrize('kind, expected', [('tty', 'leader True\nsame group True\nown group False\n'),
	('none', 'leader None\nsame group None\nown group None\n')])
def test_terminal_on_a_real_pty(kind, expected):
	import pty
	master, slave = pty.openpty()
	try:
		proc = subprocess.run([sys.executable, '-c', _TERMINAL_PROBE, str(PACKAGE_ROOT), kind], stdin=slave if kind == 'tty' else subprocess.DEVNULL,
			stdout=subprocess.PIPE, stderr=subprocess.PIPE, start_new_session=True, universal_newlines=True, timeout=60)
	finally:
		os.close(master)
		os.close(slave)
	assert proc.stderr == ''
	assert proc.stdout == expected


# a program using the library, with `stty tostop` on its terminal and nothing remembered by sudo: sudo's refusal, written to the
# terminal from a background process group, stopped the group ( SIGTTOU ) and the call waited. The stand-in sudo refuses
# as sudo does, on stderr. The probe is the terminal's session leader ( in its foreground ); the background run forks a child
# into a process group of its own, which makes the call and exits 0 when the refusal came back as the command's own
# stderr. LIMIT: the call takes milliseconds, so a regression waits the whole of it, 10 s, and the stopped group is killed
_TOSTOP_PROBE = r'''
import fcntl, os, signal, sys, termios, time
sys.path.insert(0, sys.argv[1])
import multiCMD
multiCMD.SUDO_PATH = sys.argv[3]
LIMIT = 10
fcntl.ioctl(0, termios.TIOCSCTTY, 0)

def call():
	task = multiCMD.run_command(['id'], quiet=True, use_sudo=True, return_object=True)
	return 0 if (task.returncode, task.stderr) == (1, ['sudo: a password is required']) else 3

if sys.argv[2] == 'foreground':
	print('foreground', call(), flush=True)
	sys.exit(0)
pid = os.fork()
if pid == 0:
	os.setpgid(0, 0)
	os._exit(call())
deadline = time.monotonic() + LIMIT
while time.monotonic() < deadline:
	done, status = os.waitpid(pid, os.WNOHANG)
	if done:
		print('background', os.WEXITSTATUS(status) if os.WIFEXITED(status) else 'signal %d' % os.WTERMSIG(status), flush=True)
		sys.exit(0)
	time.sleep(0.02)
os.killpg(pid, signal.SIGKILL)
os.waitpid(pid, 0)
print('background hung', flush=True)
'''


@pytest.mark.skipif(os.name != 'posix', reason='a controlling terminal is POSIX only')
@pytest.mark.parametrize('where', ['foreground', 'background'])
def test_sudo_validation_does_not_stop_on_a_tostop_terminal(tmp_path, where):
	import pty
	import termios
	sudo = tmp_path / 'sudo'
	sudo.write_text('#!/bin/sh\necho "sudo: a password is required" >&2\nexit 1\n')
	sudo.chmod(0o755)
	master, slave = pty.openpty()
	proc = None
	shown = b''

	def read_some(seconds):
		# what the probe wrote to its terminal ( a traceback, sudo's refusal, for a failure's message ); b'' when there is none
		try:
			if select.select([master], [], [], seconds)[0]:
				return os.read(master, 4096)
		except OSError:
			pass
		return b''

	try:
		attrs = termios.tcgetattr(slave)
		attrs[3] |= termios.TOSTOP
		termios.tcsetattr(slave, termios.TCSANOW, attrs)
		proc = subprocess.Popen([sys.executable, '-c', _TOSTOP_PROBE, str(PACKAGE_ROOT), where, str(sudo)], stdin=slave,
			stdout=subprocess.PIPE, stderr=slave, start_new_session=True, universal_newlines=True)
		# The terminal is read while the probe runs, not after it ends: on macOS a session leader that holds a terminal as
		# its controlling terminal cannot exit ( state "?Es", unkillable ) while what it wrote there is unread in the master,
		# and in the foreground run that is sudo's refusal; reading frees it at once. The call takes milliseconds ( the
		# background run's own LIMIT is 10 s; the foreground run has none but this ), so one that has not ended in 60 s is
		# hung: it is killed and read until it is gone ( 10 s more, which one that waits on unread output does not need ),
		# so that a failure fails and does not hang
		end = time.monotonic() + 60
		while proc.poll() is None and time.monotonic() < end:
			shown += read_some(0.05)
		hung = proc.poll() is None
		if hung:
			proc.kill()
			end = time.monotonic() + 10
			while proc.poll() is None and time.monotonic() < end:
				shown += read_some(0.05)
		data = read_some(0)
		while data:
			shown += data
			data = read_some(0)
		assert not hung, ('the probe did not end in 60 s', proc.poll(), shown)
		out = proc.stdout.read()
	finally:
		if proc is not None:
			if proc.poll() is None:
				proc.kill()
			proc.stdout.close()
		os.close(master)
		os.close(slave)
	assert out == where + ' 0\n', shown
