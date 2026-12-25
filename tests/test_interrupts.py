'''
A Ctrl-C ( or what a program's signal handler raises ) while multiCMD starts, runs and stops commands: it is raised,
and the commands are stopped, or left registered for kill_all() and the exit hook
'''
import io
import os
import re
import signal
import subprocess
import sys
import threading
import time
import _thread

import pytest

import multiCMD
from conftest import PACKAGE_ROOT, checked_pid, pid_gone, sigint_main_after
from multiCMD import AsyncExecutor, run_commands


def _ctrl_c():
	'''A real Ctrl-C to the whole process ( any thread not blocking SIGINT may take it ), and time for it to land'''
	os.kill(os.getpid(), signal.SIGINT)
	deadline = time.monotonic() + 0.2
	while time.monotonic() < deadline:
		pass


# ---- a command interrupted as it starts is stopped

@pytest.mark.skipif(not sys.platform.startswith('linux'), reason='checks processes through /proc')
def test_a_ctrl_c_while_the_command_starts_still_stops_it(monkeypatch, tmp_path):
	pidfile = tmp_path / 'pid'
	real_spawn = multiCMD._spawn
	def spawn(*args, **kwargs):
		result = real_spawn(*args, **kwargs)
		deadline = time.monotonic() + 5
		while not pidfile.exists() and time.monotonic() < deadline:
			time.sleep(0.01)
		# lands once the command runs, before the spawn has even returned
		_ctrl_c()
		return result
	monkeypatch.setattr(multiCMD, '_spawn', spawn)
	with pytest.raises(KeyboardInterrupt):
		multiCMD.run_command(['sh', '-c', f'echo $$ > {pidfile}.tmp; mv {pidfile}.tmp {pidfile}; exec sleep 30'], quiet=True)
	# before ( 5f7468d ): the Ctrl-C lost the command, which ran on in its own process group, unknown to kill_all()
	assert pid_gone(int(pidfile.read_text()))
	assert not multiCMD._live_procs


def _children():
	'''The pids of this process's children, whichever of its threads started them'''
	pids = set()
	for tid in os.listdir('/proc/self/task'):
		try:
			with open(f'/proc/self/task/{tid}/children') as f:
				pids.update(int(pid) for pid in f.read().split())
		except OSError:
			pass
	return pids


def _zombie(pid):
	try:
		with open(f'/proc/{pid}/stat') as f:
			return f.read().rsplit(')', 1)[1].split()[0] == 'Z'
	except OSError:
		return True


def _describe(pid):
	'''A child left behind, for the failure message: its state, process group, command line, and whether it is registered'''
	try:
		with open(f'/proc/{pid}/stat') as f:
			fields = f.read().rsplit(')', 1)[1].split()
		with open(f'/proc/{pid}/cmdline', 'rb') as f:
			cmdline = f.read().replace(b'\0', b' ')[:80]
	except OSError as e:
		return (pid, repr(e))
	registered = [(proc.returncode, pgid) for proc, pgid in multiCMD._live_procs.copy().items() if proc.pid == pid]
	return (pid, 'state', fields[0], 'pgrp', fields[2], cmdline, 'registered', registered)


def _left_running(before, wait=6.0):
	'''
	The children started since before that still run after up to wait seconds, or that are dead but neither
	reaped nor registered ( kill_all() and the exit hook reap what is registered ). A command cut short as it starts
	is stopped within about 2 s ( the kill ); wait leaves room for load.
	'''
	deadline = time.monotonic() + wait
	while True:
		registered = {proc.pid for proc in multiCMD._live_procs.copy()}
		left = {pid for pid in _children() - before if not _zombie(pid) or pid not in registered}
		if not left or time.monotonic() > deadline:
			return left
		time.sleep(0.02)


@pytest.mark.skipif(not sys.platform.startswith('linux'), reason='checks processes through /proc')
def test_a_ctrl_c_while_the_command_starts_never_loses_it(launcher, monkeypatch, request):
	# a real SIGINT from another thread lands anywhere in the start ( 0 - 0.5 ms after the spawn begins ). Up to 1.84 a serial
	# run started its command on the main thread, where one that landed inside Popen, once it had forked, left the command
	# running, unknown to kill_all() ( Python 3.11+ ), or a zombie
	import random
	main = threading.main_thread().ident
	landed = []
	armed = [False]
	def handler(signum, frame):
		landed.append(True)
		if armed[0]:
			raise KeyboardInterrupt
	previous = signal.signal(signal.SIGINT, handler)
	request.addfinalizer(lambda: signal.signal(signal.SIGINT, previous))
	spawning = threading.Event()
	real_spawn = multiCMD._spawn
	def spawn(*args, **kwargs):
		spawning.set()
		return real_spawn(*args, **kwargs)
	monkeypatch.setattr(multiCMD, '_spawn', spawn)
	before = _children()
	lost = []
	request.addfinalizer(lambda: (multiCMD.kill_all(), multiCMD._live_procs.clear()))
	for _ in range(100):
		# ( a spawn takes some 50 - 150 us: the timer's own wake-up takes about as long )
		delay = random.choice([0, random.uniform(0, 0.0005)])
		spawning.clear()
		sent = []
		def send():
			try:
				spawning.wait(1)
				time.sleep(delay)
				signal.pthread_kill(main, signal.SIGINT)
			finally:
				sent.append(1)
		del landed[:]
		try:
			try:
				armed[0] = True
				# ( a bare thread: Thread.start() and join() on the main thread take threading's own locks, which a Ctrl-C
				# can leave held )
				_thread.start_new_thread(send, ())
				multiCMD.run_command(['sleep', '3'], quiet=True)
			finally:
				# a Ctrl-C from here on is only recorded; wait until it is sent and its handler has run
				armed[0] = False
				waited = time.monotonic() + 1
				while not sent or (not landed and time.monotonic() < waited):
					time.sleep(0.001)
		except KeyboardInterrupt:
			pass
		lost = sorted(_left_running(before))
		if lost:
			break
	described = [_describe(pid) for pid in lost]
	for pid in lost:
		for kill in (os.killpg, os.kill):
			try:
				kill(checked_pid(pid), signal.SIGKILL)
			except OSError:
				pass
	assert described == []


@pytest.mark.skipif(not hasattr(signal, 'pthread_kill'), reason='POSIX signals')
@pytest.mark.parametrize('how', ['pool', 'executor'])
def test_a_second_ctrl_c_right_after_the_first_finds_every_command_told_to_stop(monkeypatch, how):
	# the second one lands as the first command's wait is woken. Up to 1.84 the commands were told one by one, so the others
	# ran on, and the queued one started, unsupervised
	main = threading.main_thread().ident
	tasks = _builds(monkeypatch)
	real_wake = multiCMD._wake
	armed = [True]
	def wake(lock):
		if armed[0] and _thread.get_ident() == main and tasks and tasks[0].stop:
			armed[0] = False
			raise KeyboardInterrupt('the second one')
		real_wake(lock)
	monkeypatch.setattr(multiCMD, '_wake', wake)
	ex = AsyncExecutor(max_threads=2, quiet=True)
	commands = [['sleep', '30']] * 3
	def first():
		# once both commands are waited for, however long their starts take
		deadline = time.monotonic() + 20
		while len(multiCMD._watching) < 2 and time.monotonic() < deadline:
			time.sleep(0.01)
		signal.pthread_kill(main, signal.SIGINT)
	threading.Thread(target=first, daemon=True).start()
	try:
		with pytest.raises(KeyboardInterrupt, match='the second one'):
			if how == 'pool':
				run_commands(commands, max_threads=2, quiet=True)
			else:
				ex.run_commands(commands)
				ex.wait()
		assert not armed[0]
		assert [task.stop for task in tasks] == [True] * 3
		# nothing waits for them any more: each is found at its own wait's next step ( 0.1 s at most ), and killed
		deadline = time.monotonic() + 10
		while multiCMD._live_procs and time.monotonic() < deadline:
			time.sleep(0.02)
		assert not multiCMD._live_procs and tasks[2].start_time is None
	finally:
		for task in tasks:
			task.stop = True
		ex.stop(timeout=10)
		multiCMD.kill_all()


@pytest.mark.parametrize('how', ['serial', 'pool', 'fire-and-forget'])
def test_what_a_handler_raises_before_the_thread_exists_is_an_interrupt(monkeypatch, how):
	# ( about 4 us per start, before the C call that makes the thread ) an ordinary exception of a program's own handler. Up to
	# 1.84 it was taken for a thread that could not start: the pool ran its commands on the others, the batch recorded one
	# command as failed, and the program's timeout never fired
	kind = multiCMD._BareThread if how == 'serial' else multiCMD._Thread
	real_start = kind.start
	count = [0]
	def start(self):
		count[0] += 1
		if count[0] == (1 if how == 'serial' else 2):
			raise TimeoutError("the program's own timeout")
		real_start(self)
	monkeypatch.setattr(kind, 'start', start)
	tasks = _builds(monkeypatch)
	begun = time.monotonic()
	with pytest.raises(TimeoutError, match="the program's own timeout"):
		run_commands([['sleep', '5']] * 3, max_threads=1 if how == 'serial' else 3, quiet=True, wait_for_return=how != 'fire-and-forget')
	assert time.monotonic() - begun < 4 and not multiCMD._live_procs
	assert not any(task._error for task in tasks) and [task.start_time for task in tasks[1:]] == [None, None]


def test_a_handlers_runtime_error_as_a_commands_thread_starts_is_an_interrupt(monkeypatch):
	# a failed start raises RuntimeError too. One that a handler raises as the C call that made the thread returns finds the
	# thread there: it is raised on, and the command is stopped. ( Python calls a profile function right there )
	tasks = _builds(monkeypatch)
	start = multiCMD._BareThread.start.__code__
	def profile(frame, event, arg):
		if event == 'c_return' and frame.f_code is start and arg.__name__ in ('start_new_thread', 'extend'):
			sys.setprofile(None)
			raise RuntimeError("the program's own")
	sys.setprofile(profile)
	try:
		with pytest.raises(RuntimeError, match="the program's own"):
			run_commands([['sleep', '5']] * 2, quiet=True)
	finally:
		sys.setprofile(None)
	assert not multiCMD._live_procs and not any(task._error for task in tasks) and tasks[1].start_time is None


@pytest.mark.parametrize('how', ['serial', 'pool', 'executor'])
def test_a_stop_while_a_commands_header_is_written_starts_nothing(monkeypatch, tmp_path, how):
	# a stdout that takes nothing for a while ( a pager on its first page ) holds the header's write, and the stop comes there. Up
	# to 1.84 a pool's or an executor's command started all the same once the write went through
	tasks = _builds(monkeypatch)
	class Out(io.StringIO):
		def write(self, text):
			if 'Running command' in text:
				for task in tasks:
					task.stop = True
			return super().write(text)
	monkeypatch.setattr(sys, 'stdout', Out())
	command = ['touch', str(tmp_path / 'ran')]
	if how == 'executor':
		ex = AsyncExecutor(quiet=False)
		ex.run_command(command)
		ex.join()
		assert 'skipped' in sys.stdout.getvalue()
	else:
		run_commands([command] * 2, max_threads=1 if how == 'serial' else 2)
	assert [task.returncode for task in tasks] == [None] * len(tasks) and list(tmp_path.iterdir()) == []


@pytest.mark.slow
@pytest.mark.skipif(not hasattr(signal, 'pthread_kill'), reason='POSIX signals')
def test_a_ctrl_c_while_a_serial_call_waits_for_a_busy_sem_is_raised_and_nothing_starts(tmp_path):
	# the permit is waited for on the command's thread, which no Ctrl-C reaches: it is raised after 5 s, and that thread gives the
	# permit back once it gets it, with the command never started
	sem = threading.Semaphore(0)
	begun = time.monotonic()
	with pytest.raises(KeyboardInterrupt), sigint_main_after(0.2):
		multiCMD.run_command(['touch', str(tmp_path / 'ran')], sem=sem, quiet=True)
	assert time.monotonic() - begun < 9
	sem.release()
	time.sleep(0.3)
	assert sem.acquire(timeout=10) and list(tmp_path.iterdir()) == []


def test_no_command_starts_on_the_main_thread_and_one_of_another_thread_starts_right_there(monkeypatch):
	# no signal's handler runs on any other thread, so one more would guard nothing there
	where = []
	real_spawn = multiCMD._spawn
	monkeypatch.setattr(multiCMD, '_spawn', lambda *args, **kwargs: (where.append(_thread.get_ident()), real_spawn(*args, **kwargs))[1])
	assert run_commands([['true']] * 2, quiet=True, return_code_only=True) == [0, 0]
	assert threading.main_thread().ident not in where and len(where) == 2
	del where[:]
	callers, codes = [], []
	def call():
		callers.append(_thread.get_ident())
		codes.extend(run_commands([['true'], ['false']], quiet=True, return_code_only=True))
	thread = threading.Thread(target=call)
	thread.start()
	thread.join()
	assert codes == [0, 1] and where == callers * 2


@pytest.mark.skipif(not hasattr(signal, 'setitimer'), reason='POSIX signals')
def test_a_signal_handler_can_run_a_command_while_a_serial_call_waits():
	codes = []
	old = signal.signal(signal.SIGALRM, lambda signum, frame: codes.append(multiCMD.run_command(['sh', '-c', 'exit 3'], quiet=True,
		return_code_only=True)))
	signal.setitimer(signal.ITIMER_REAL, 0.3)
	try:
		assert run_commands([['sh', '-c', 'sleep 1; exit 4'], ['sh', '-c', 'exit 5']], quiet=True, return_code_only=True) == [4, 5]
	finally:
		signal.setitimer(signal.ITIMER_REAL, 0)
		signal.signal(signal.SIGALRM, old)
	assert codes == [3]


_HANDLER_IN_A_WRITE = r'''
import os, signal, sys
sys.path.insert(0, sys.argv[1])
import multiCMD
def handler(signum, frame):
	multiCMD.run_command(['touch', sys.argv[2]])
	os._exit(3)
signal.signal(signal.SIGTERM, handler)
print('ready', file=sys.stderr, flush=True)
sys.stdout.write('x' * 1000000)
sys.stdout.flush()
'''


@pytest.mark.skipif(not hasattr(signal, 'SIGTERM') or os.name == 'nt', reason='POSIX signals')
def test_a_handler_that_runs_a_shown_command_amid_a_stalled_write_to_stdout_does_not_hang(tmp_path):
	# the main thread is inside its own print to a pipe nobody reads, and holds stdout: a command's thread could never write its
	# header. Up to 1.84 the header's write raised in the handler, and the command never ran
	read, write = os.pipe()
	proc = subprocess.Popen([sys.executable, '-c', _HANDLER_IN_A_WRITE, str(PACKAGE_ROOT), str(tmp_path / 'ran')], stdout=write,
		stderr=subprocess.PIPE)
	os.close(write)
	try:
		assert proc.stderr.readline() == b'ready\n'
		time.sleep(0.5)
		proc.send_signal(signal.SIGTERM)
		assert proc.wait(20) == 3 and (tmp_path / 'ran').exists()
	finally:
		proc.kill()
		proc.communicate()
		os.close(read)


_ALARM_BEFORE_THE_HEADER = r'''
import functools, os, signal, sys
sys.path.insert(0, sys.argv[1])
import multiCMD
def handler(signum, frame):
	raise TimeoutError("the program's own")
signal.signal(signal.SIGALRM, handler if sys.argv[3] == 'real' else functools.partial(handler))
os.set_blocking(1, False)
try:
	while True:
		os.write(1, b'x' * 512)
except BlockingIOError:
	os.set_blocking(1, True)
class Tee:
	def __init__(self, stdout): self.stdout = stdout
	def write(self, text): return self.stdout.write(text)
	def flush(self): self.stdout.flush()
if sys.argv[3] == 'tee':
	sys.stdout = Tee(sys.stdout)
sys.stdout.write('a line of its own\n')
signal.setitimer(signal.ITIMER_REAL, 0.5)
try:
	multiCMD.run_command(['touch', sys.argv[2]])
except TimeoutError:
	os._exit(3)
os._exit(4)
'''


@pytest.mark.skipif(not hasattr(signal, 'setitimer'), reason='POSIX signals')
@pytest.mark.parametrize('stdout', ['real', 'tee'])
def test_what_a_handler_raises_while_a_call_waits_for_a_stalled_stdout_is_raised(tmp_path, stdout):
	# the call first writes out what the program left in stdout's buffer, to a pipe that nobody reads ( tee: through a stand-in of the
	# program's own, and its handler is a partial ). Up to 1.84 a TimeoutError there counted as stdout's own failure: the output was
	# dropped, the command ran, and the program's timeout was lost
	read, write = os.pipe()
	proc = subprocess.Popen([sys.executable, '-c', _ALARM_BEFORE_THE_HEADER, str(PACKAGE_ROOT), str(tmp_path / 'ran'), stdout], stdout=write,
		stderr=subprocess.PIPE)
	os.close(write)
	try:
		assert proc.wait(20) == 3 and not (tmp_path / 'ran').exists()
	finally:
		proc.kill()
		proc.communicate()
		os.close(read)


# ---- a thread that cannot start: the pool tries the next worker once

def _failing_worker_starts(monkeypatch, failing):
	'''Make the pool's worker starts whose 1-based number is in failing raise; returns the list of starts tried'''
	calls = []
	real_start = multiCMD._Thread.start
	def start(self):
		if getattr(self, '_target', None) is not None and self._target.__name__ == 'worker':
			calls.append(self)
			if len(calls) in failing:
				raise RuntimeError("can't start new thread")
		real_start(self)
	monkeypatch.setattr(multiCMD._Thread, 'start', start)
	return calls


def test_the_pool_runs_the_tasks_on_the_workers_that_start_when_the_first_cannot(monkeypatch, capfd):
	# a passing failure ( EAGAIN ) of the very first start
	calls = _failing_worker_starts(monkeypatch, {1})
	tasks = run_commands([['true']] * 4, max_threads=4, quiet=False, return_object=True)
	# before ( a96b922 ): no other worker was tried, and every task failed with -1
	assert len(calls) == 4
	assert [task.returncode for task in tasks] == [0] * 4
	assert "multiCMD: started 3 of 4 threads: can't start new thread" in capfd.readouterr().err


def test_the_pool_stops_starting_workers_after_two_in_a_row_cannot_start(monkeypatch, capfd):
	calls = _failing_worker_starts(monkeypatch, {2, 3, 4, 5})
	tasks = run_commands([['true']] * 6, max_threads=5, quiet=False, return_object=True)
	# before ( 5f7468d ): every one of the 5 workers was tried
	assert len(calls) == 3
	assert [task.returncode for task in tasks] == [0] * 6
	assert "multiCMD: started 1 of 5 threads: can't start new thread" in capfd.readouterr().err


def test_a_pool_that_cannot_start_two_workers_in_a_row_fails_every_task(monkeypatch):
	calls = _failing_worker_starts(monkeypatch, set(range(1, 10)))
	tasks = run_commands([['true']] * 4, max_threads=4, quiet=True, return_object=True)
	assert len(calls) == 2
	assert [task.returncode for task in tasks] == [-1] * 4 and all(task._error for task in tasks)


@pytest.mark.skipif(not hasattr(signal, 'pthread_kill'), reason='POSIX signals')
@pytest.mark.parametrize('how', ['pool', 'fire-and-forget'])
def test_what_a_handler_raises_while_a_thread_starts_is_an_interrupt(monkeypatch, request, how):
	# a program's own handler raising an ordinary exception ( TimeoutError from SIGALRM ) while the main thread waits for a
	# thread it starts: the thread runs, so this is an interrupt, raised on with every command stopped. Before, it was
	# taken for a thread that could not start: the pool said "started 3 of 4 threads" and ran its commands to the end, the
	# batch recorded one running command as failed, and the program's timeout never fired
	def handler(signum, frame):
		raise TimeoutError("the program's own timeout")
	previous = signal.signal(signal.SIGALRM, handler)
	request.addfinalizer(lambda: signal.signal(signal.SIGALRM, previous))
	main = threading.main_thread().ident
	real_helper = multiCMD._start_in_helper
	armed = [True]
	def slow_helper(*args):
		# the signal lands once the helper exists, while the main thread waits for it
		if armed[0]:
			armed[0] = False
			signal.pthread_kill(main, signal.SIGALRM)
		time.sleep(0.05)
		real_helper(*args)
	monkeypatch.setattr(multiCMD, '_start_in_helper', slow_helper)
	started = time.monotonic()
	with pytest.raises(TimeoutError):
		run_commands([['sleep', '5']] * 4, max_threads=4, quiet=True, wait_for_return=how == 'pool')
	multiCMD.join_threads(timeout=5)
	assert time.monotonic() - started < 4 and not multiCMD._live_procs


# ---- a normal run touches no signal state

def _normal_runs():
	'''A successful run through every API, the failure-free paths only'''
	assert multiCMD.run_command(['echo', 'a'], quiet=True) == ['a']
	assert multiCMD.run_command(['sh', '-c', 'echo $MCMD_X'], quiet=True, extra_env={'MCMD_X': 'x'}) == ['x']
	assert multiCMD.run_command('echo b | cat', quiet=True, shell=True) == ['b']
	if os.name != 'nt':
		assert multiCMD.run_command(['echo', 'c'], quiet=True, pty=True) == ['c']
	assert run_commands([['true']] * 4, max_threads=2, quiet=True, return_code_only=True) == [0] * 4
	assert run_commands([['true']] * 3, max_threads=0, quiet=True, return_code_only=True) == [0] * 3
	tasks = run_commands([['true']] * 3, quiet=True, wait_for_return=False, return_object=True)
	multiCMD.join_threads()
	assert [task.returncode for task in tasks] == [0] * 3
	ex = AsyncExecutor(max_threads=2, quiet=True)
	ex.run_commands([['true']] * 3)
	ex.wait()
	assert [task.returncode for task in ex.tasks] == [0] * 3
	ex.cleanup()
	# a timeout kills the command: still no signal handler set
	assert multiCMD.run_command(['sleep', '5'], quiet=True, timeout=0.3, return_code_only=True) == 124
	# nothing to run: statbtrfs.execute_commands([]) and hpcp do this
	assert run_commands([], max_threads=4, quiet=True) == [] and run_commands([], quiet=True) == []
	# the executor stopped, and cleaned up, while a command runs and others are queued
	for finish in ('stop', 'cleanup'):
		ex = AsyncExecutor(max_threads=1, quiet=True)
		ex.run_commands([['sleep', '5']] * 3)
		deadline = time.monotonic() + 5
		while not multiCMD._live_procs and time.monotonic() < deadline:
			time.sleep(0.01)
		getattr(ex, finish)()
		assert not multiCMD._live_procs


def test_a_normal_run_never_sets_a_signal_handler(monkeypatch):
	# a normal run sets no signal handler ( a design that held a Ctrl-C around every spawn swapped SIGINT's each time )
	calls = []
	real = signal.signal
	def record(signum, handler):
		calls.append((signum, handler))
		return real(signum, handler)
	monkeypatch.setattr(signal, 'signal', record)
	before = signal.getsignal(signal.SIGINT)
	_normal_runs()
	assert calls == []
	assert signal.getsignal(signal.SIGINT) is before


# ---- what a program's own signal handler raises while a serial run waits stops the run

class _Cancelled(Exception):
	'''What a program's own SIGINT handler raises instead of KeyboardInterrupt'''


@pytest.fixture
def cancelling_handler(request):
	'''A program's SIGINT handler that raises _Cancelled, an Exception; it counts the Ctrl-Cs it gets'''
	calls = []
	def handler(signum, frame):
		calls.append(signum)
		raise _Cancelled(len(calls))
	previous = signal.signal(signal.SIGINT, handler)
	request.addfinalizer(lambda: signal.signal(signal.SIGINT, previous))
	return calls


def _builds(monkeypatch):
	'''The tasks every run_commands() call builds, in a list'''
	tasks = []
	real_build = multiCMD._build_tasks
	monkeypatch.setattr(multiCMD, '_build_tasks', lambda *a, **k: (lambda built: (tasks.extend(built), built)[1])(real_build(*a, **k)))
	return tasks


@pytest.mark.skipif(not sys.platform.startswith('linux'), reason='checks processes through /proc')
@pytest.mark.parametrize('where', ['waiting', 'draining'])
def test_what_a_programs_handler_raises_into_a_serial_run_stops_the_run(monkeypatch, tmp_path, cancelling_handler, where):
	# a program's SIGINT handler that raises an Exception of its own while a serial run
	# waits for its command: _execute stopped the command, and __run_command's `except Exception` recorded the
	# handler's exception as multiCMD's own failure ( -1 ) and swallowed it, so the run went on with the next command
	tasks = _builds(monkeypatch)
	pidfile = tmp_path / 'pid'
	first = ['sleep', '30'] if where == 'waiting' else ['sh', '-c', f'sleep 30 & echo $! > {pidfile}; echo hi']
	main = threading.main_thread().ident
	timer = threading.Timer(0.5, signal.pthread_kill, (main, signal.SIGINT))
	timer.start()
	try:
		# before ( fc0c782 ): nothing raised, [-1, 0]
		with pytest.raises(_Cancelled):
			run_commands([first, ['true']], quiet=True)
	finally:
		timer.cancel()
	assert cancelling_handler == [signal.SIGINT]
	if where == 'waiting':
		# recorded as stopped ( killed by the kill sequence's SIGINT ), not as a failure of multiCMD's
		assert tasks[0].returncode == -signal.SIGINT and not tasks[0]._error
	else:
		# the command itself had exited; what held its output is stopped
		assert tasks[0].returncode == 0 and tasks[0].stdout == ['hi']
		pid = int(pidfile.read_text())
		gone = pid_gone(pid, wait=2)
		if not gone:
			os.kill(checked_pid(pid), signal.SIGKILL)
		assert gone
	# the next one never started
	assert tasks[0]._finalized and tasks[1].returncode is None and tasks[1].start_time is None and not tasks[1]._finalized
	assert not multiCMD._live_procs and not multiCMD._draining


# ---- an interrupt at each point where Python raises one, in turn ( see _interrupt_at )

def _interrupt_at(state, counted):
	'''
	A profile function ( for _hook ) that raises KeyboardInterrupt at the state['k']-th point counted(frame, event)
	accepts, counting from 0: a Python function's 'call' and 'return', and a C function's 'c_return'. From Python 3.11
	that is where Python raises a pending Ctrl-C ( and on a loop's way back ), so k from 0 up to the last point puts one
	at each in turn. A hook that raises is unset by Python: one per run, and it raises nothing more once it has. It sets
	state['n'] ( points counted so far ), state['where'] ( the one it raised at ) and state['injected']. Nothing is
	counted inside a finalizer or weakref callback ( a __del__ or a _remove further up the stack ): CPython drops what is
	raised there.
	'''
	state.update(n=0, where=None, injected=False)
	def excused(frame):
		if frame.f_code is _hook.__code__ or frame.f_code is _unhook.__code__:
			# ( the test's own: setting the hook, and unsetting it )
			return True
		while frame is not None:
			if frame.f_code.co_name in ('__del__', '_remove'):
				return True
			frame = frame.f_back
		return False
	def profile(frame, event, arg):
		if state['injected'] or event not in ('call', 'return', 'c_return') or not counted(frame, event) or excused(frame):
			return
		if state['n'] == state['k']:
			state['injected'] = True
			state['where'] = (event, frame.f_code.co_name, frame.f_lineno, getattr(arg, '__name__', None) if event == 'c_return' else None)
			raise KeyboardInterrupt('injected')
		state['n'] += 1
	return profile


# the profile function set before _hook set its own ( a coverage tool's ), which _unhook sets back
_BEFORE_HOOK = []


def _hook(hook):
	'''Set a profile function from _interrupt_at on this thread'''
	if not _BEFORE_HOOK:
		_BEFORE_HOOK.append(sys.getprofile())
	sys.setprofile(hook)


def _unhook():
	'''Unset _hook's profile function, setting back what was set before it; once it is unset, again does nothing'''
	if _BEFORE_HOOK:
		sys.setprofile(_BEFORE_HOOK.pop())


@pytest.mark.skipif(not sys.platform.startswith('linux'), reason='POSIX commands')
@pytest.mark.parametrize('command', [['true'], ['mcmd-no-such-command-xyz']], ids=['true', 'missing'])
def test_a_ctrl_c_at_any_point_of_a_serial_run_is_raised(command):
	# one KeyboardInterrupt at each call, return and C-call return of a serial run in
	# turn, in every frame of the main thread ( threading's too ): run_command() raises it every time, for a command that runs
	# and for one that is not found, and leaves nothing running: up to 1.84 the run's own steps were the main thread's, and
	# one between two of them left the command registered, not signalled
	def counted(frame, event):
		return True
	state = {'k': 0}
	returned, left = [], []
	while True:
		_hook(_interrupt_at(state, counted))
		try:
			multiCMD.run_command(command, quiet=True)
			if state['injected']:
				returned.append(state['where'])
		except KeyboardInterrupt:
			pass
		finally:
			_unhook()
		if multiCMD._live_procs:
			left.append(state['where'])
			multiCMD.kill_all(signal.SIGKILL)
		if not state['injected']:
			break
		state['k'] += 1
	assert returned == [] and left == []
	# ( the matrix went through the run: the call's arguments, the runner's start and the wait for it )
	assert state['k'] > 50


# ---- a Ctrl-C as a thread starts never leaves threading's own locks held ( 1.60 )

# a serial run_command(['true']) stopped at a random moment by a SIGALRM handler that raises KeyboardInterrupt, many times
# in one process; after each stop threading._active_limbo_lock must be free, and the next call must finish
STOP_PROBE = r'''
import _thread, os, random, signal, sys, threading, time, traceback
sys.path.insert(0, sys.argv[1])
import multiCMD
n = int(sys.argv[2])
done = [0]
def watchdog():
	# no call finished for 20 s is a hang: a call takes 0.2 - 5 ms, a stop at most 5 s. A bare thread, as it starts while
	# nothing is stopped yet
	last, since = -1, time.monotonic()
	while True:
		time.sleep(1)
		if done[0] != last:
			last, since = done[0], time.monotonic()
		elif time.monotonic() - since > 20:
			stack = sys._current_frames().get(threading.main_thread().ident)
			print('HANG after %d calls; the main thread:\n%s' % (done[0], ''.join(traceback.format_stack(stack))), flush=True)
			os._exit(3)
_thread.start_new_thread(watchdog, ())
armed = [False]
def handler(signum, frame):
	# ( one that the kernel hands to another thread can run on the main thread after the call: only while armed )
	if armed[0]:
		armed[0] = False
		raise KeyboardInterrupt
signal.signal(signal.SIGALRM, handler)
def reap_strays():
	# up to 1.84 a stop that landed as Popen's fork returned left a child that no Popen knew, a zombie until the probe exits: in
	# 5,000 stops one run reaped 770 ( 3.6 ), 782 ( 3.9 ), 1,821 ( 3.11 ), 1,822 ( 3.12 ) and 2,032 ( 3.14 ). Reaped, so that a
	# process limit does not end the probe before it tells their number
	count = 0
	while True:
		try:
			pid, _ = os.waitpid(-1, os.WNOHANG)
		except ChildProcessError:
			return count
		if not pid:
			return count
		count += 1
times = []
for _ in range(50):
	start = time.perf_counter()
	multiCMD.run_command(['true'], quiet=True)
	times.append(time.perf_counter() - start)
window = sorted(times)[len(times) // 2] * 1.5
stops = others = strays = 0
for i in range(n):
	try:
		try:
			armed[0] = True
			signal.setitimer(signal.ITIMER_REAL, random.uniform(1e-6, window))
			multiCMD.run_command(['true'], quiet=True)
			# the alarm lands here if it did not land in the call
			time.sleep(window)
		finally:
			armed[0] = False
			signal.setitimer(signal.ITIMER_REAL, 0)
	except KeyboardInterrupt:
		stops += 1
	except Exception as e:
		others += 1
		print('not a KeyboardInterrupt: %r' % (e,), flush=True)
	if not threading._active_limbo_lock.acquire(True, 2):
		print('LEAK: threading._active_limbo_lock held after %d calls' % (i + 1), flush=True)
		os._exit(2)
	threading._active_limbo_lock.release()
	strays += reap_strays()
	done[0] = i + 1
assert multiCMD.run_command(['true'], quiet=True, return_code_only=True) == 0
# ( Python 3.6 - 3.8 block-buffer a redirected stderr, where the stops that landed in a finalizer are told: a result line
# printed while a flush at 8 KB had left half a line there would land on the end of it, so the line is told after a flush )
sys.stderr.flush()
print('%d calls, %d stopped, %d other errors, %d strays reaped' % (n, stops, others, strays), flush=True)
'''


@pytest.mark.slow
@pytest.mark.skipif(not hasattr(signal, 'setitimer'), reason='POSIX timers')
def test_stops_in_serial_commands_never_jam_thread_starts(tmp_path):
	# ( seen in hpcp 9.87 ) a stop inside an output reader's Thread.start() on the main thread
	# left threading's _active_limbo_lock held, and every later thread start hung: up to 1.59 on 3.14 this probe hung in 6 of
	# 6 runs of 20,000 calls, after 30 to 9,000 calls. 3.6 never hung so in
	# 60,000 calls. 5,000 calls take about 75 s on 3.6 ( a call and the sleep after it ): 600 s leaves eight times that
	# under -n auto. No stop leaves a child behind: none lands inside Popen, which runs beside the main thread
	probe = tmp_path / 'probe.py'
	probe.write_text(STOP_PROBE)
	run = subprocess.run([sys.executable, '-I', str(probe), str(PACKAGE_ROOT), '5000'], stdout=subprocess.PIPE,
		stderr=subprocess.STDOUT, universal_newlines=True, timeout=600)
	# ( the probe flushes stderr before its result line: see there )
	assert run.returncode == 0 and re.search(r'^5000 calls, \d+ stopped, 0 other errors, 0 strays reaped$', run.stdout, re.M), run.stdout[-4000:]


def _dummy_threads():
	return {thread for thread in threading.enumerate() if isinstance(thread, threading._DummyThread)}


def test_a_main_thread_start_runs_in_a_helper(monkeypatch):
	# ( 1.60 ) from the main thread, where Python runs signal handlers, threading's own start runs on a helper thread; from
	# another thread it runs right there; and what it raises in the helper reaches the caller
	real_start = threading.Thread.start
	ran_on, fail = [], [None]
	def spy(self):
		ran_on.append(_thread.get_ident())
		if fail[0] is not None:
			raise fail[0]
		real_start(self)
	monkeypatch.setattr(threading.Thread, 'start', spy)
	dummies = _dummy_threads()
	main = threading.main_thread().ident
	thread = multiCMD._Thread(time.sleep, (0,))
	thread.start()
	assert multiCMD._join(thread, 5)
	assert ran_on[-1] != main and thread.done.flag
	# from another thread ( a bare one, whose own start is not what is checked; it waits on done, as Thread.join() would
	# make threading register it )
	started_by, finished = [], multiCMD._Done()
	def start_one():
		try:
			started_by.append(_thread.get_ident())
			inner = multiCMD._Thread(time.sleep, (0,))
			inner.start()
			inner.done.wait(5)
		finally:
			finished.set()
	_thread.start_new_thread(start_one, ())
	assert finished.wait(5)
	assert ran_on[-1] == started_by[0] != main
	# a thread that cannot start, from the main thread: the helper's error is raised in the caller
	fail[0] = RuntimeError("can't start new thread")
	thread = multiCMD._Thread(time.sleep, (0,))
	with pytest.raises(RuntimeError, match="can't start new thread"):
		thread.start()
	assert not thread._started.is_set() and not thread.is_alive()
	# the helper never makes threading register a thread of its own ( a _DummyThread )
	assert _dummy_threads() <= dummies


@pytest.mark.skipif(not hasattr(signal, 'pthread_kill'), reason='POSIX signals')
@pytest.mark.parametrize('what', ['a thread', 'the dispatcher'])
def test_an_interrupted_start_waits_for_its_helper(monkeypatch, request, what):
	# ( the 1.60 plan, G3 ) a Ctrl-C while the main thread waits for its helper to start a thread is raised once the start
	# is done ( _START_WAIT at most ), so _started says whether the thread runs. Without that wait it was still unset, and
	# an AsyncExecutor took a dispatcher that came up a moment later for one that never would: the next run_commands()
	# started a second one, which wait() then did not cover
	previous = signal.signal(signal.SIGINT, signal.default_int_handler)
	request.addfinalizer(lambda: signal.signal(signal.SIGINT, previous))
	main = threading.main_thread().ident
	real_helper = multiCMD._start_in_helper
	armed = [True]
	def slow_helper(*args):
		# the Ctrl-C lands once the helper exists, while the main thread waits for it
		if armed[0]:
			armed[0] = False
			signal.pthread_kill(main, signal.SIGINT)
		time.sleep(0.05)
		real_helper(*args)
	monkeypatch.setattr(multiCMD, '_start_in_helper', slow_helper)
	if what == 'a thread':
		release = threading.Event()
		thread = multiCMD._Thread(release.wait, (10,))
		with pytest.raises(KeyboardInterrupt):
			thread.start()
		# before: unset, though the thread came up a moment later
		assert thread._started.is_set() and thread.is_alive()
		release.set()
		assert multiCMD._join(thread, 5)
		return
	class Gate:
		'''A semaphore with no permit that records the threads waiting on it'''
		def __init__(self):
			self.waiting = set()
		def acquire(self, blocking=True, timeout=None):
			self.waiting.add(threading.current_thread())
			time.sleep(timeout or 0)
			return False
		def release(self):
			pass
	gate = Gate()
	ex = AsyncExecutor(semaphore=gate, quiet=True)
	dispatchers = []
	real_track = ex._track
	def track(thread):
		if thread._target == ex._dispatch:
			dispatchers.append(thread)
		real_track(thread)
	monkeypatch.setattr(ex, '_track', track)
	try:
		with pytest.raises(KeyboardInterrupt):
			ex.run_commands([['true']])
		# two commands: two dispatchers would each take one and wait for a permit
		ex.run_commands([['true'], ['true']])
		deadline = time.monotonic() + 5
		while not all(d._started.is_set() and (d.done.flag or d in gate.waiting) for d in dispatchers) and time.monotonic() < deadline:
			time.sleep(0.01)
		# before: two
		assert sum(d.is_alive() for d in dispatchers) == 1
	finally:
		ex.stop()
	assert not any(d.is_alive() for d in dispatchers)
