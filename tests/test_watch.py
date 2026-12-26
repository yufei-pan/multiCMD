'''
A running command's wait ( _watch, 1.80 ): its steps grow with the command's age, and a stop and the end of its output wake it;
after such a wake ( 1.81 ) its steps are a new command's for about a second, then follow the command's age again
'''
import copy
import os
import pickle
import statistics
import sys
import threading
import time

import pytest

import multiCMD
from conftest import sigint_main_after
from multiCMD import Task, run_command, run_commands

linux_only = pytest.mark.skipif(not sys.platform.startswith('linux'), reason='reads /proc')

# 1.79's _watch steps: 100 ns doubling while under 1 ms, then 1.6384 ms for good
BACKOFF_179 = [1.0e-7 * 2 ** k for k in range(15)]
assert BACKOFF_179[13] < 0.001 <= BACKOFF_179[14]


class LateClock:
	'''
	A clock for _watch ( multiCMD.time ) that stands still but for its waits, and ends each wait late, as a real one does
	( Linux's default timer slack is 50 us ): a step of 0 still moves it, so a loop of them ends. waits: every wait asked for,
	as ( the clock when asked, its length )
	'''
	LATE = 50e-6

	def __init__(self):
		self.now = self.start = 1000.0
		self.waits = []

	def monotonic(self):
		return self.now

	def sleep(self, seconds):
		self.waits.append((self.now, seconds))
		self.now += seconds + self.LATE
		# a wait that never ends its loop fails here, and does not hang the suite
		assert len(self.waits) < 100000, 'the wait does not end'


class LateLock:
	'''
	The wait's lock on a LateClock: a try waits out its step, unless a wake ( a clock time in wakes ) comes before it ends;
	then it is taken at the wake, late as a real one is
	'''
	def __init__(self, clock, wakes=()):
		self.clock = clock
		self.wakes = sorted(wakes)

	def acquire(self, blocking=True, timeout=-1):
		assert blocking and timeout >= 0
		clock = self.clock
		if self.wakes and self.wakes[0] <= clock.now + timeout:
			clock.waits.append((clock.now, timeout))
			clock.now = max(clock.now, self.wakes.pop(0)) + clock.LATE
			return True
		clock.sleep(timeout)
		return False


class FakeProc:
	'''A command that exits at exits_at on the clock ( None: never )'''
	def __init__(self, clock, exits_at=None):
		self.clock, self.exits_at = clock, exits_at

	def poll(self):
		return 0 if self.exits_at is not None and self.clock.now >= self.exits_at else None


def _watch_179(task, proc, timeout, clock):
	'''1.79's _watch, as it was but for its clock'''
	sleep_time = 1.0e-7 # 100 nanoseconds
	while proc.poll() is None:  # while the process is still running
		if multiCMD._stops(task):
			return 'stop'
		if timeout > 0 and clock.monotonic() - task._last_output > timeout:
			return 'timeout'
		clock.sleep(sleep_time)
		# exponential backoff
		if sleep_time < 0.001:
			sleep_time *= 2
	return None


@pytest.fixture
def late_clock(monkeypatch):
	clock = LateClock()
	monkeypatch.setattr(multiCMD, 'time', clock)
	return clock


def _started_task(clock):
	task = Task(['x'])
	task._last_output = clock.now
	return task


# ---- the step rule

def test_the_step_is_179s_backoff_while_a_600th_of_the_age_is_shorter():
	for backoff in BACKOFF_179:
		for age in (0, 300 * backoff, 600 * backoff):
			assert multiCMD._watch_step(age, backoff) == backoff
	# so the backoff's last step, 1.6 ms, holds to 0.98 s ( the doubling steps come at ages far below 600 times theirs:
	# the clock test below follows them )
	last = BACKOFF_179[-1]
	assert 0.98 < 600 * last < 0.99
	for age in (0.5, 0.98):
		assert multiCMD._watch_step(age, last) == last
	# it doubles while under _WATCH_BACKOFF_END, from _WATCH_BACKOFF: 1.79's
	assert multiCMD._WATCH_BACKOFF == BACKOFF_179[0]
	assert BACKOFF_179[13] < multiCMD._WATCH_BACKOFF_END <= BACKOFF_179[14]


def test_past_the_first_second_the_step_is_a_600th_of_the_age_and_at_most_0_1_s():
	last = BACKOFF_179[-1]
	for age in (0.99, 1, 2, 10, 30, 59.9):
		assert multiCMD._watch_step(age, last) == pytest.approx(age / 600)
	for age in (60, 65, 600, 86400):
		assert multiCMD._watch_step(age, last) == 0.1


def test_the_step_never_runs_past_the_timeouts_time_left():
	last = BACKOFF_179[-1]
	assert multiCMD._watch_step(65, last, 0.03) == 0.03
	assert multiCMD._watch_step(65, last, 0) == 0
	assert multiCMD._watch_step(0, BACKOFF_179[0], 0) == 0
	# a timeout further off leaves the step as it is
	assert multiCMD._watch_step(65, last, 5) == 0.1
	assert multiCMD._watch_step(2, last, 5) == pytest.approx(2 / 600)


def test_a_command_watched_for_its_first_second_waits_179s_steps(late_clock):
	# both on the same late clock, until the command exits at 0.98 s: the same waits, and the exit found as late
	exits_at = late_clock.start + 0.98
	proc = FakeProc(late_clock, exits_at)
	assert multiCMD._watch_steps(_started_task(late_clock), proc, 0, LateLock(late_clock)) is None
	waits, found = [step for _, step in late_clock.waits], late_clock.now
	reference = LateClock()
	assert _watch_179(_started_task(reference), FakeProc(reference, exits_at), 0, reference) is None
	assert waits == [step for _, step in reference.waits]
	assert found == reference.now
	# ( past the 14 sleeps of the backoff's doubling, into the lock's steps )
	assert len(waits) > 500


def test_a_long_running_commands_steps_grow_to_0_1_s(late_clock):
	proc = FakeProc(late_clock, late_clock.start + 125)
	assert multiCMD._watch_steps(_started_task(late_clock), proc, 0, LateLock(late_clock)) is None
	for at, step in late_clock.waits:
		age = at - late_clock.start
		assert step <= max(BACKOFF_179[-1], age / 600) and step <= 0.1
	# from 60 s on a step is 0.1 s: 10 a second ( from 65 s to 125 s, each 0.1 s and the clock's lateness )
	late = [step for at, step in late_clock.waits if at - late_clock.start >= 65]
	assert set(late) == {0.1} and 595 <= len(late) <= 600
	# the exit is found at most a step later
	assert late_clock.now - proc.exits_at <= 0.1 + LateClock.LATE


def test_an_inactivity_timeout_is_found_when_it_is_due_not_a_step_later(monkeypatch):
	# output 40 s in, then none: a timeout of 30 s is due at 70 s, where a step is 0.1 s. The last whole step before the
	# due time leaves anything from 0 to 0.1 s of it, so the timeouts are 30 s and each hundredth of a second more: one that
	# fired when 0.05 s or less were left ( up to that much early ) fails for some of them, and one a step late for all
	for hundredths in range(10):
		clock = LateClock()
		monkeypatch.setattr(multiCMD, 'time', clock)
		task = _started_task(clock)
		task._last_output = clock.start + 40
		timeout = 30 + hundredths / 100
		due = task._last_output + timeout
		assert multiCMD._watch_steps(task, FakeProc(clock), timeout, LateLock(clock)) == 'timeout'
		assert 0 < clock.now - due <= 2 * LateClock.LATE, timeout


class HeldUpLock(LateLock):
	'''A LateLock whose try at 10 s on the clock ends 60 s late: the program was stopped, and continued'''
	def acquire(self, blocking=True, timeout=-1):
		if self.clock.now - self.clock.start >= 10 and not self.wakes:
			self.wakes = [float('inf')]
			self.clock.now += 60
		return super().acquire(blocking, timeout)


@pytest.mark.parametrize('case', ['read, not said', 'silent', 'exited'])
def test_a_look_that_comes_late_looks_once_more_before_a_timeout(monkeypatch, late_clock, case):
	# after a stop and a continue the wait can look before the reader that has taken the command's output from the pipe has said
	# so: nothing waits there, and the last output is a minute old
	task, slept = _started_task(late_clock), []
	real_sleep = late_clock.sleep
	proc = FakeProc(late_clock, late_clock.start + 80)
	def sleep(seconds):
		real_sleep(seconds)
		if seconds == multiCMD._WATCH_STEP and late_clock.now - late_clock.start > 60:
			slept.append(late_clock.now)
			if len(slept) == 1 and case == 'read, not said':
				task._last_output = late_clock.now
			if case == 'exited':
				proc.exits_at = late_clock.now
	monkeypatch.setattr(late_clock, 'sleep', sleep)
	outcome = multiCMD._watch_steps(task, proc, 30, HeldUpLock(late_clock))
	assert outcome == ('timeout' if case == 'silent' else None)
	if case == 'silent':
		# one step later than the look, not another 30 s
		assert late_clock.now - late_clock.start < 71


def test_output_that_its_reader_takes_as_the_wait_finds_it_is_no_silence(monkeypatch, late_clock):
	# after a stop and a continue too: the wait sees output in the pipe, and the next moment its reader has taken it, and not said so
	# yet. Asked twice, the second answer made a timeout of it
	task, answers = _started_task(late_clock), [True]
	late_clock.now += 60
	monkeypatch.setattr(multiCMD, '_output_waits', lambda streams: bool(answers) and answers.pop())
	assert not multiCMD._silent(task, 30, ())


@pytest.mark.parametrize('exits_after', [0.0005, 0.3], ids=['as-its-output-ends', 'after-its-output-ends'])
def test_a_wake_starts_the_backoff_again(late_clock, exits_after):
	# 70 s old, so a step is 0.1 s: its output ends ( the wake ) and it exits a moment later, or 0.3 s later. From the
	# wake it is watched as a new command is, and its exit is found within the backoff's steps
	woken = late_clock.start + 70
	proc = FakeProc(late_clock, woken + exits_after)
	assert multiCMD._watch_steps(_started_task(late_clock), proc, 0, LateLock(late_clock, [woken])) is None
	assert late_clock.now - proc.exits_at < 0.003
	steps = [step for at, step in late_clock.waits if at > woken]
	assert steps == [BACKOFF_179[min(i, 14)] for i in range(len(steps))]


@pytest.mark.parametrize('woken_after', [70, 2])
def test_after_a_wake_the_backoff_runs_its_course_then_the_steps_follow_the_commands_age(late_clock, woken_after):
	# the output ends ( the wake ) and the command runs on for 5 s: for about a second its steps are a new command's, so an
	# exit right after the output's end is found at once; then a 600th of the command's own age, not of the time since the
	# wake ( 1.80: about 590 wakeups a second after the wake, falling back to 10 over a minute )
	woken = late_clock.start + woken_after
	proc = FakeProc(late_clock, woken + 5)
	assert multiCMD._watch_steps(_started_task(late_clock), proc, 0, LateLock(late_clock, [woken])) is None
	after = [(at - woken, step, at - late_clock.start) for at, step in late_clock.waits if at > woken]
	# the backoff's last step, 1.6 ms, holds while a 600th of the time since the wake is shorter: to 0.983 s
	quick = [step for since, step, _ in after if since <= 0.98]
	assert quick == [BACKOFF_179[min(i, 14)] for i in range(len(quick))]
	assert len(quick) > 500
	late = [(step, age) for since, step, age in after if since >= 0.99]
	assert late and all(step == pytest.approx(min(0.1, age / 600)) for step, age in late)


def test_a_stop_is_looked_at_at_the_wake(late_clock):
	task = _started_task(late_clock)
	stop_at = late_clock.start + 70.05
	class StoppingLock(LateLock):
		def acquire(self, blocking=True, timeout=-1):
			woken = super().acquire(blocking, timeout)
			if woken:
				task.stop = True
			return woken
	assert multiCMD._watch_steps(task, FakeProc(late_clock), 0, StoppingLock(late_clock, [stop_at])) == 'stop'
	assert late_clock.now - stop_at < 2 * LateClock.LATE


# ---- what wakes it, with real commands

def _long_steps_after(age_from):
	'''
	The step rule with steps of 30 s on the lock once the command ( or its last wake ) is age_from seconds old: anything found
	in less was found by a wake, not by a step
	'''
	real = multiCMD._watch_step
	def step(age, backoff, left=None):
		if backoff >= multiCMD._WATCH_BACKOFF_END and age >= age_from:
			return 30 if left is None else min(30, left)
		return real(age, backoff, left)
	return step


def _wait_until(condition, wait=10):
	deadline = time.monotonic() + wait
	while not condition():
		assert time.monotonic() < deadline
		time.sleep(0.01)


def test_a_short_command_returns_in_milliseconds():
	# A short command must take what it did in 1.79, not a wait step more: the bound agreed for 1.80 is that a long command
	# may be found 0.1 s late but a short one may not go from 2 ms to 100 ms. This catches a slower start of the call, such
	# as a first step that sleeps as long as the cap ( every `true` would take 100 ms ); a first step on the lock is woken by
	# the output's end, and the step-rule tests above pin it. The median of 50 calls of `true` was 0.2 to 0.4 ms on Python
	# 3.11 and 3.14 and 4.9 to 5.9 ms on 3.6 ( the slowest of 20 rounds, with 16 busy loops beside it; 1.79 took as long
	# when run beside it ); on 3.6 with a fifth of a CPU it was 16.5 ms ( 1.79: 17.9 ms ). 25 ms is over four times the
	# slowest median on a CPU of its own, and a quarter of what a sleeping first step would give
	took = []
	for _ in range(50):
		start = time.monotonic()
		run_command(['true'], quiet=True)
		took.append(time.monotonic() - start)
	assert statistics.median(took) < 0.025, statistics.median(took)


@pytest.mark.slow
def test_a_stop_on_a_command_older_than_2_s_is_found_without_waiting_a_step(monkeypatch):
	# a step is 30 s from 2 s on, and the stop comes at 2.3 s: only its wake can end it in less
	monkeypatch.setattr(multiCMD, '_watch_step', _long_steps_after(2))
	task = run_commands([['sleep', '60']], quiet=True, wait_for_return=False, return_object=True)[0]
	try:
		_wait_until(lambda: task in multiCMD._watching)
		time.sleep(2.3)
		asked = time.monotonic()
		task.stop = True
		task.thread.join(10)
		# a step is 30 s here; the wake ends it in the kill's 10 ms ( under 0.02 s with 16 busy loops beside it ), so 1 s is
		# a wide allowance
		assert time.monotonic() - asked < 1
		assert not task.is_alive() and task.returncode is not None and task not in multiCMD._watching
	finally:
		task.stop = True
		multiCMD.join_threads(timeout=10)


@pytest.mark.slow
def test_the_end_of_its_output_wakes_the_wait(monkeypatch):
	# a step is 30 s from 1 s on: the command prints and exits at 1.5 s, and its output's end is its exit
	monkeypatch.setattr(multiCMD, '_watch_step', _long_steps_after(1))
	start = time.monotonic()
	task = run_command(['sh', '-c', 'sleep 1.5; printf x'], quiet=True, return_object=True)
	assert (task.returncode, task.stdout) == (0, ['x'])
	# found at 1.5 s ( under 1.52 s with 16 busy loops beside it ), not at the end of a 30 s step; 1 s is a wide allowance
	assert time.monotonic() - start < 2.5


@pytest.mark.slow
def test_an_output_that_ends_before_the_exit_starts_the_backoff_again(monkeypatch):
	# its output ends at 1.5 s and it exits at 2 s: watched from the wake as a new command, so its steps are short again
	monkeypatch.setattr(multiCMD, '_watch_step', _long_steps_after(1))
	start = time.monotonic()
	task = run_command(['sh', '-c', 'sleep 1.5; exec >&- 2>&-; sleep 0.5; exit 3'], quiet=True, return_object=True)
	took = time.monotonic() - start
	assert task.returncode == 3
	# found at 2 s ( under 2.02 s with 16 busy loops beside it ), not at the end of a 30 s step; 1 s is a wide allowance
	assert 1.9 < took < 3


@pytest.mark.slow
def test_an_exit_while_something_holds_its_output_open_is_found_at_its_step():
	# nothing wakes the wait here: the exit at 1.2 s is found at its step ( 2 ms at that age ), long before the output ends
	task = run_commands([['sh', '-c', 'sleep 2.5 & sleep 1.2; exit 3']], quiet=True, wait_for_return=False,
		return_object=True)[0]
	start = time.monotonic()
	try:
		_wait_until(lambda: task.returncode is not None)
		found = time.monotonic() - start
		assert task.returncode == 3 and task.is_alive()
		assert found < 2.2
		task.thread.join(10)
		assert not task.is_alive() and task.returncode == 3
	finally:
		task.stop = True
		multiCMD.join_threads(timeout=10)


def test_a_finished_or_interrupted_wait_leaves_nothing_in_watching():
	# ( an earlier test's command may still be watched on its thread )
	before = set(multiCMD._watching)
	task = run_command(['true'], quiet=True, return_object=True)
	assert task.returncode == 0 and task not in multiCMD._watching
	with pytest.raises(KeyboardInterrupt):
		with sigint_main_after(0.3):
			run_command(['sleep', '30'], quiet=True)
	assert set(multiCMD._watching) <= before


# ---- Task.stop, a property

KEYS_179 = ['command', 'returncode', 'stdout', 'stderr', 'thread', 'stop', 'start_time', 'end_time', '_last_output',
	'_finalized', '_pty', '_error', '_env', '_extra_env', '_pass_fds', '_at_exit', '_unread']

# pickle.dumps( a 1.79 Task(['echo', 'x']) with returncode 0, stdout ['x'] and stop True, 2 ), made by 1.79 on Python 3.6
PICKLE_179 = (b'\x80\x02cmultiCMD\nTask\nq\x00)\x81q\x01}q\x02(X\x07\x00\x00\x00commandq\x03]q\x04(X\x04\x00\x00\x00echoq\x05'
	b'X\x01\x00\x00\x00xq\x06eX\n\x00\x00\x00returncodeq\x07K\x00X\x06\x00\x00\x00stdoutq\x08]q\th\x06aX\x06\x00\x00\x00stderrq'
	b'\n]q\x0bX\x06\x00\x00\x00threadq\x0cNX\x04\x00\x00\x00stopq\r\x88X\n\x00\x00\x00start_timeq\x0eNX\x08\x00\x00\x00end_timeq'
	b'\x0fNX\x0c\x00\x00\x00_last_outputq\x10NX\n\x00\x00\x00_finalizedq\x11\x89X\x04\x00\x00\x00_ptyq\x12\x89X\x06\x00\x00\x00'
	b'_errorq\x13\x89X\x04\x00\x00\x00_envq\x14NX\n\x00\x00\x00_extra_envq\x15NX\t\x00\x00\x00_pass_fdsq\x16)X\x08\x00\x00\x00'
	b'_at_exitq\x17\x89X\x07\x00\x00\x00_unreadq\x18]q\x19ub.')


def test_a_tasks_stop_is_in_its_dict_as_in_179():
	task = Task(['true'])
	assert list(vars(task)) == KEYS_179 and vars(task)['stop'] is False and task.stop is False
	task.stop = True
	assert vars(task)['stop'] is True and task.stop is True
	# a write straight into the dict is read back too ( it wakes nothing: the wait finds it at its next step )
	task.__dict__['stop'] = False
	assert task.stop is False
	assert 'stop=False' in repr(task)


@pytest.mark.parametrize('protocol', range(pickle.HIGHEST_PROTOCOL + 1))
def test_a_task_pickles_and_copies_with_its_stop(protocol):
	task = Task(['echo', 'x'])
	task.returncode, task.stdout, task.stop = 0, ['x'], True
	back = pickle.loads(pickle.dumps(task, protocol))
	assert back.stop is True and vars(back) == vars(task) and list(vars(back)) == KEYS_179
	for clone in (copy.copy(back), copy.deepcopy(back)):
		assert clone.stop is True and vars(clone) == vars(task)
		clone.stop = False
		assert clone.stop is False and back.stop is True


def test_a_task_pickled_by_179_loads_with_its_stop():
	task = pickle.loads(PICKLE_179)
	assert task.stop is True and list(vars(task)) == KEYS_179
	assert (task.command, task.returncode, task.stdout) == (['echo', 'x'], 0, ['x'])
	task.stop = False
	assert vars(task)['stop'] is False


def test_a_task_never_initialised_reads_stop_as_false():
	assert Task.__new__(Task).stop is False


# ---- a fork

# ( os.fork() with threads running warns from 3.12: the child only reads a dict and exits )
@pytest.mark.filterwarnings('ignore::DeprecationWarning')
@pytest.mark.skipif(not hasattr(os, 'fork'), reason='needs os.fork')
def test_a_forked_child_forgets_its_parents_waits():
	task = run_commands([['sleep', '30']], quiet=True, wait_for_return=False, return_object=True)[0]
	try:
		_wait_until(lambda: task in multiCMD._watching)
		pid = os.fork()
		if pid == 0:
			os._exit(0 if not multiCMD._watching else 1)
		_, status = os.waitpid(pid, 0)
		assert os.WIFEXITED(status) and os.WEXITSTATUS(status) == 0
		# the parent still waits on it
		assert task in multiCMD._watching
	finally:
		task.stop = True
		multiCMD.join_threads(timeout=10)


# ---- the wakeups themselves

@pytest.mark.parametrize('age, step', [(0, 0.1), (59, 0.1), (120, 0.2), (300, 0.5), (3600, 1), (86400, 1)])
def test_the_step_of_the_caller_grows_with_its_waits_age_where_a_signal_ends_it(monkeypatch, age, step):
	monkeypatch.setattr(sys, 'platform', 'linux')
	assert multiCMD._call_step(age, True) == pytest.approx(step)
	# another thread has nothing to look for
	assert multiCMD._call_step(age, False) == 1
	# mcmd asks its stdout's pipe, and a signal's handler that runs only once the wait is over waits no longer than before
	monkeypatch.setattr(multiCMD._display, 'watch', object())
	assert multiCMD._call_step(age, True) == 0.1
	monkeypatch.setattr(multiCMD._display, 'watch', None)
	monkeypatch.setattr(sys, 'platform', 'darwin')
	assert multiCMD._call_step(age, True) == 0.1


@linux_only
@pytest.mark.parametrize('how', ['serial', 'pool'])
def test_a_ctrl_c_ends_the_callers_wait_whatever_its_step(monkeypatch, how):
	monkeypatch.setattr(multiCMD, '_call_step', lambda age, main: 30)
	begun = time.monotonic()
	with pytest.raises(KeyboardInterrupt), sigint_main_after(0.5):
		run_commands([['sleep', '30']] * 2, max_threads=1 if how == 'serial' else 2, quiet=True)
	assert time.monotonic() - begun < 5 and not multiCMD._live_procs


def _voluntary_switches(tid):
	with open(f'/proc/self/task/{tid}/status') as f:
		for line in f:
			if line.startswith('voluntary_ctxt_switches:'):
				return int(line.split()[1])
	raise AssertionError('no voluntary_ctxt_switches line')


def _wait_rate(monkeypatch, command, first, last):
	'''
	The wakeups a second of a command's _watch, on the thread the command runs on, and of the main thread's wait for that
	thread, from first to last seconds after the start: each wait that blocks is one voluntary context switch
	'''
	tids, samples = [os.getpid()], []
	real_watch = multiCMD._watch
	def watch(*args):
		# ( Python 3.6 and 3.7 have no get_native_id )
		tids.append(getattr(threading, 'get_native_id', lambda: int(os.path.basename(os.readlink('/proc/thread-self'))))())
		return real_watch(*args)
	monkeypatch.setattr(multiCMD, '_watch', watch)
	def sample():
		for at in (first, last):
			time.sleep(max(0, start + at - time.monotonic()))
			samples.append((time.monotonic(), [_voluntary_switches(tid) for tid in tids]))
	start = time.monotonic()
	sampler = threading.Thread(target=sample)
	sampler.start()
	assert run_command(command, quiet=True, return_code_only=True) == 0
	sampler.join()
	(t1, main1, watch1), (t2, main2, watch2) = [(at, *switches) for at, switches in samples]
	return (watch2 - watch1) / (t2 - t1), (main2 - main1) / (t2 - t1)


# ( Python 3.6 and 3.7 before Linux 3.17, CentOS 7's: a thread cannot tell its own number )
knows_its_tid = pytest.mark.skipif(not hasattr(threading, 'get_native_id') and not os.path.exists('/proc/thread-self'), reason='no thread number')


@linux_only
@knows_its_tid
@pytest.mark.slow
def test_a_long_running_command_wakes_its_wait_about_10_times_a_second(monkeypatch):
	# the 0.1 s cap is reached at 0.6 s here, not 60 s ( the rule's own steps are tested above ), so the count takes seconds
	monkeypatch.setattr(multiCMD, '_WATCH_SHARE', 6)
	rate, main = _wait_rate(monkeypatch, ['sleep', '3.5'], 1.0, 3.0)
	# 10 expected ( 1.79: about 590 ): 9.5 to 10.0 in 30 runs on Python 3.6, 3.11 and 3.14 with 16 busy loops beside the test.
	# At most 12: a wake may also wait for the GIL, as the sampler wakes, once more for each ( 1 a second over this window ).
	# At least 8: a cap of 0.15 s would give 6.7 ( 6.5 to 7.0 in 3 runs ), and a late wake adds a few ms to a step, not 25.
	# The caller's own steps grow on, a 6th of the wait's age here: 6 or 7 in these two seconds, 3.3 a second ( 10 to 20 with
	# steps of 0.1 s )
	assert 8 <= rate <= 12 and main <= 7, (rate, main)


@linux_only
@knows_its_tid
@pytest.mark.slow
def test_after_an_output_stream_ends_the_wait_wakes_10_times_a_second_again(monkeypatch):
	# the 0.1 s cap is reached at 2 s here, not 60 s, and the backoff after a wake ends 33 ms after it, not 0.98 s ( the
	# steps themselves are tested on the clock above ). The command closes its stderr at 2.5 s and runs on to 4.5 s: from
	# 0.2 to 1.2 s after the close its wait wakes 10 times a second, where 1.80 started its steps over from the close
	# ( a 20th of 0.2 to 1.2 s: about 36 wakeups in that second )
	monkeypatch.setattr(multiCMD, '_WATCH_SHARE', 20)
	rate, _ = _wait_rate(monkeypatch, ['sh', '-c', 'sleep 2.5; exec 2>&-; sleep 2'], 2.7, 3.7)
	# the bounds of the test above, for the same reasons
	assert 8 <= rate <= 12, rate
