import _thread
import ast
import dis
import io
import os
import signal
import subprocess
import sys
import threading
import time
import types

import pytest

import multiCMD
from conftest import os_threads, sigint_main_after
from multiCMD import AsyncExecutor, run_commands


@pytest.mark.slow
def test_executor_run_wait_results_codes():
	ex = AsyncExecutor(max_threads=2, timeout=0, quiet=True)
	ex.run_command(["echo", "a"])
	ex.run_commands([["echo", "b"], ["false"]])
	assert len(ex) == 3
	assert bool(ex)
	ex.wait(timeout=2)
	assert ex.get_return_codes() == [0, 0, 1]
	assert ex.get_results() == [["a"], ["b"], []]


def _meet(folder, n, peers=3):
	# makes its marker in folder, then waits up to 10 s for peers markers there: it exits 0 only if that many commands overlap
	script = ('touch "$1"; i=0; while [ "$(ls "$2" | wc -l)" -lt "$3" ] && [ "$i" -lt 200 ]; do sleep 0.05; i=$((i+1)); done; '
		'[ "$(ls "$2" | wc -l)" -ge "$3" ]')
	return ["sh", "-c", script, "sh", str(folder / str(n)), str(folder), str(peers)]


def _pair(folder, n):
	# _meet for two, then 0.3 s later at most two markers there ( its own removed as it ends )
	script = ('touch "$1"; i=0; while [ "$(ls "$2" | wc -l)" -lt 2 ] && [ "$i" -lt 200 ]; do sleep 0.05; i=$((i+1)); done; '
		'a=$(ls "$2" | wc -l); sleep 0.3; b=$(ls "$2" | wc -l); rm "$1"; [ "$a" -ge 2 ] && [ "$b" -le 2 ]')
	return ["sh", "-c", script, "sh", str(folder / str(n)), str(folder)]


def _at_most(folder, n, most):
	# makes its marker in folder, and exits 0 only if it sees at most most markers there as it starts and 0.3 s later ( its own
	# removed as it ends, so a command that starts once it has ended does not count it )
	script = ('touch "$1"; a=$(ls "$2" | wc -l); sleep 0.3; b=$(ls "$2" | wc -l); rm "$1"; '
		'[ "$a" -le "$3" ] && [ "$b" -le "$3" ]')
	return ["sh", "-c", script, "sh", str(folder / str(n)), str(folder), str(most)]


def _held(folder, poll=0.05):
	# holds its permit until folder/go exists ( made by the test ), for 10 s at most: it exits 0 only if the test made it.
	# It looks every poll seconds
	script = 'i=0; while [ ! -e "$1" ] && [ "$i" -lt "$3" ]; do sleep "$2"; i=$((i+1)); done; [ -e "$1" ]'
	return ["sh", "-c", script, "sh", str(folder / "go"), str(poll), str(int(10 / poll))]


def _started(task):
	deadline = time.monotonic() + 10
	while not task.start_time and time.monotonic() < deadline:
		time.sleep(0.005)
	assert task.start_time


def _all_exit_0(ex, count):
	try:
		assert ex.wait(timeout=30) == []
		assert ex.get_return_codes() == [0] * count
	finally:
		ex.stop(timeout=5)


def test_a_call_without_a_semaphore_takes_max_threads_0_as_all_at_once(tmp_path):
	# the executor's own semaphore holds max_threads; a call that brings none gets one the size of the call, for 0 ( a
	# semaphore of 0 would start nothing ). Started one at a time, the first two time out ( exit 1 )
	ex = AsyncExecutor(max_threads=1, quiet=True)
	ex.run_commands([_meet(tmp_path, n) for n in range(3)], max_threads=0, sem=None)
	_all_exit_0(ex, 3)


@pytest.mark.parametrize('max_threads', [0, -1])
def test_an_executor_made_with_max_threads_0_or_less_runs_every_command_at_once(tmp_path, max_threads):
	# as run_commands() and mcmd -m take 0 ( 1.72 made a semaphore of 0, which started nothing, and a negative one raised
	# ValueError ): no limit, in one call and across calls
	ex = AsyncExecutor(max_threads=max_threads, quiet=True)
	ex.run_commands([_meet(tmp_path, n) for n in range(2)])
	ex.run_command(_meet(tmp_path, 2))
	_all_exit_0(ex, 3)


@pytest.mark.slow
@pytest.mark.parametrize('where', ['the executor', 'a semaphore given to the call', 'no semaphore'])
@pytest.mark.parametrize('limit', [1, 2])
def test_a_calls_max_threads_limits_it_within_its_semaphore(tmp_path, where, limit):
	# a max_threads given to the call is its own limit, within the semaphore it uses ( 1.72 ignored it there: all three ran
	# at once ). With 2, the first two run together, and the third only once one of them has ended
	ex = AsyncExecutor(max_threads=3, quiet=True)
	given = {'the executor': {}, 'a semaphore given to the call': {'sem': threading.Semaphore(3)}, 'no semaphore': {'sem': None}}[where]
	if limit == 1:
		commands = [_at_most(tmp_path, n, 1) for n in range(3)]
	else:
		commands = [_pair(tmp_path, 0), _pair(tmp_path, 1), _at_most(tmp_path, 2, 2)]
	ex.run_commands(commands, max_threads=limit, **given)
	_all_exit_0(ex, 3)


@pytest.mark.slow
def test_a_calls_max_threads_never_raises_the_executors_limit(tmp_path):
	# 0 is no limit of the call's own, and a larger one is no more room: the executor's limit of 1 holds for each, so a
	# loop of run_command(..., max_threads=N) never runs more than the executor allows
	ex = AsyncExecutor(max_threads=1, quiet=True)
	ex.run_commands([_at_most(tmp_path, n, 1) for n in range(2)], max_threads=0)
	for n in range(2, 5):
		ex.run_command(_at_most(tmp_path, n, 1), max_threads=3)
	_all_exit_0(ex, 5)


def test_a_call_with_no_max_threads_of_its_own_runs_within_the_executors_semaphore_alone(tmp_path):
	# the object default ( 1 here ) sized no semaphore: the one given to the executor is the only limit
	ex = AsyncExecutor(semaphore=threading.Semaphore(3), quiet=True)
	ex.run_commands([_meet(tmp_path, n) for n in range(3)])
	_all_exit_0(ex, 3)


def test_a_call_of_more_commands_than_its_limit_runs_all_of_them(tmp_path):
	# each command that ends gives its slot of the call's limit back: the executor is busy when the call is queued, and the
	# call's third command starts only once its first or second has ended
	ex = AsyncExecutor(max_threads=1, quiet=True)
	ex.run_command(['sleep', '0.5'])
	ex.run_commands([['true']] * 3, max_threads=2)
	_all_exit_0(ex, 4)


@pytest.mark.parametrize('where', ['the executor', 'no semaphore'])
def test_a_call_held_back_by_its_limit_holds_back_no_other_call(tmp_path, where):
	# the call's first command waits for a file that a command of a later call makes, and its second waits for the first to
	# end ( its limit is 1 ). Commands that start in the order they were queued, the second waiting at the head of the queue
	# for the call's limit, never start the later call's: the first gives up after 10 s ( exit 1 ), and so does wait()
	ex = AsyncExecutor(max_threads=2, quiet=True)
	ex.run_commands([_held(tmp_path), ['true']], max_threads=1, **({} if where == 'the executor' else {'sem': None}))
	ex.run_command(['touch', str(tmp_path / 'go')])
	_all_exit_0(ex, 3)


@pytest.mark.parametrize('where', ['an executor of four', 'an executor with no semaphore'])
def test_calls_limited_to_one_run_side_by_side(tmp_path, where):
	# four calls of two commands, each limited to 1: the first commands wait for each other ( exit 1 after 10 s if one of
	# them is held back ), as 1.72 ran them under an executor of four ( 1.0 s for two sleeps of 0.5 s each; 2.5 s when the
	# second of a call holds the others back ). With no semaphore the calls are limited by the object default, 1
	if where == 'an executor of four':
		ex, given = AsyncExecutor(max_threads=4, quiet=True), {'max_threads': 1}
	else:
		ex, given = AsyncExecutor(max_threads=1, semaphore=None, quiet=True), {}
	for n in range(4):
		ex.run_commands([_meet(tmp_path, n, 4), ['true']], **given)
	_all_exit_0(ex, 8)


def test_a_call_with_no_semaphore_is_limited_by_the_object_default(tmp_path):
	ex = AsyncExecutor(max_threads=2, semaphore=None, quiet=True)
	ex.run_commands([_pair(tmp_path, 0), _pair(tmp_path, 1), _at_most(tmp_path, 2, 2)])
	_all_exit_0(ex, 3)


def test_a_command_waiting_for_its_calls_limit_takes_no_permit_of_the_executor(tmp_path):
	# the call's two commands each hold their permit until the test says so: the second waits for its call's slot, which the
	# dispatcher takes before any permit, so the semaphore of 2 has a permit to spare all the while
	shared = threading.Semaphore(2)
	ex = AsyncExecutor(semaphore=shared, quiet=True)
	first, second = ex.run_commands([_held(tmp_path), _held(tmp_path)], max_threads=1)
	_started(first)
	try:
		for _ in range(6):
			assert shared.acquire(blocking=False)
			shared.release()
			time.sleep(0.05)
		assert not second.start_time
	finally:
		(tmp_path / 'go').touch()
		_all_exit_0(ex, 2)


@pytest.mark.parametrize('where', ['the executor', 'no semaphore'])
def test_a_max_threads_of_none_given_to_a_call_is_not_given(tmp_path, where):
	# 1.72 ran it as if it had not been given, and it is no limit of the call's own: a call on the executor's semaphore of 2
	# runs two together; a call with no semaphore is limited by the object default ( 1 ), not unlimited
	if where == 'the executor':
		ex = AsyncExecutor(max_threads=2, quiet=True)
		ex.run_commands([_meet(tmp_path, n, 2) for n in range(2)], max_threads=None)
		_all_exit_0(ex, 2)
	else:
		ex = AsyncExecutor(max_threads=1, quiet=True)
		ex.run_commands([_at_most(tmp_path, n, 1) for n in range(3)], max_threads=None, sem=None)
		_all_exit_0(ex, 3)


@pytest.mark.parametrize('max_threads', [1.5, 2.5, float('nan')])
def test_a_max_threads_that_is_not_a_whole_number_is_a_type_error_wherever_it_is_read(max_threads):
	# a semaphore of 1.5 never blocks ( no limit, no error ); the module-level run_commands() refuses it with a TypeError.
	# The same here, in the constructor and in a call, and before anything is queued
	with pytest.raises(TypeError):
		AsyncExecutor(max_threads=max_threads)
	ex = AsyncExecutor(max_threads=3, quiet=True)
	for given in ({}, {'sem': None}, {'sem': threading.Semaphore(3)}):
		with pytest.raises(TypeError):
			ex.run_commands([['true']], max_threads=max_threads, **given)
	with pytest.raises(TypeError):
		AsyncExecutor(max_threads=max_threads, semaphore=None).run_commands([['true']])
	assert len(ex) == 0 and ex.runningThreads == []


def test_a_whole_float_is_a_count_as_it_was_in_a_semaphore(tmp_path):
	# 1.72 took 2.0 for 2 ( threading.Semaphore does ): only a float that is not whole is refused
	ex = AsyncExecutor(max_threads=2.0, quiet=True)
	ex.run_commands([_pair(tmp_path, 0), _pair(tmp_path, 1), _at_most(tmp_path, 2, 2)], max_threads=2.0)
	_all_exit_0(ex, 3)
	assert AsyncExecutor(max_threads=0.5).semaphore is None


@pytest.mark.parametrize('where', ['the object default', 'a call'])
def test_an_infinite_max_threads_is_no_limit(tmp_path, where):
	# as run_commands() and 1.72 read it ( a semaphore of inf never blocked ): all three commands run together
	inf = float('inf')
	if where == 'the object default':
		ex = AsyncExecutor(max_threads=inf, quiet=True)
		assert ex.semaphore is None
		ex.run_commands([_meet(tmp_path, n, 3) for n in range(3)])
	else:
		ex = AsyncExecutor(max_threads=1, semaphore=None, quiet=True)
		ex.run_commands([_meet(tmp_path, n, 3) for n in range(3)], max_threads=inf)
	_all_exit_0(ex, 3)


@pytest.mark.parametrize('max_threads', [None, 1.5])
def test_the_object_default_is_read_only_where_it_sizes_a_semaphore(max_threads):
	# 1.72 and before: a semaphore given to the executor is the limit instead, and the max_threads beside it is not read
	ex = AsyncExecutor(max_threads=max_threads, semaphore=threading.Semaphore(3), quiet=True)
	ex.run_command(['true'])
	ex.run_command(['true'], max_threads=None)
	assert ex.wait(timeout=10) == []
	assert ex.get_return_codes() == [0, 0]
	# it is read where it makes the semaphore: None ( and 1.5 ) is a TypeError there
	with pytest.raises(TypeError):
		AsyncExecutor(max_threads=max_threads)


def test_stop_ends_what_a_calls_limit_holds_back_with_the_call(tmp_path):
	# four commands in a call limited to 1, the first running: stop() kills it, and the three its limit held back end with it
	# ( skipped, keeping no environment ), with both permits of the semaphore back
	shared = threading.Semaphore(2)
	ex = AsyncExecutor(semaphore=shared, quiet=True)
	tasks = ex.run_commands([['sleep', '30']] * 4, max_threads=1, extra_env={'MCMD_X': '1'})
	_started(tasks[0])
	start = time.monotonic()
	ex.stop(timeout=10)
	assert time.monotonic() - start < 5
	assert ex.runningThreads == []
	assert tasks[0].returncode is not None
	assert [task.returncode for task in tasks[1:]] == [None] * 3
	assert all(task.thread is None and task._extra_env is None for task in tasks)
	assert shared.acquire(blocking=False) and shared.acquire(blocking=False)
	shared.release()
	shared.release()
	# and a call at the executor's full width runs
	later = ex.run_commands([_meet(tmp_path, n, 2) for n in range(2)])
	assert ex.wait(timeout=30) == []
	assert [task.returncode for task in later] == [0, 0]


def _taken(ex, task):
	'''Wait until the dispatcher has taken task off the queue ( with its call's slot ), up to 10 s'''
	deadline = time.monotonic() + 10
	while time.monotonic() < deadline:
		with ex._lock:
			if not any(entry[0] is task for call in ex._queue for entry in call.entries):
				return
		time.sleep(0.005)
	raise AssertionError('the dispatcher never took the command')


def test_a_command_stopped_while_it_waits_for_a_permit_gives_its_calls_slot_back(tmp_path):
	# the executor's one permit is held when the dispatcher takes the call's first command, with the call's one slot: stopping
	# it skips it and gives the slot back, but not a permit it never took, so the call's second starts only once the held one
	# ends, and the semaphore is whole again at the end
	ex = AsyncExecutor(max_threads=1, quiet=True)
	try:
		held = ex.run_command(_held(tmp_path))
		_started(held)
		first, second = ex.run_commands([['true']] * 2, max_threads=1)
		_taken(ex, first)
		first.stop = True
		# a permit given back that was never taken would let the second start beside the held one ( 0.3 s: a start takes ms )
		time.sleep(0.3)
		assert not second.start_time
		(tmp_path / 'go').touch()
		assert ex.wait(timeout=10) == []
		assert ex.get_return_codes() == [0, None, 0]
		assert ex.runningThreads == []
		assert ex.semaphore.acquire(blocking=False) and not ex.semaphore.acquire(blocking=False)
	finally:
		(tmp_path / 'go').touch()
		ex.stop(timeout=10)


@pytest.mark.parametrize('first, given', [(['false'], {}), (['mcmd-no-such-command'], {}), (['sleep', '5'], {'timeout': 0.3})],
	ids=['exits non-zero', 'not found', 'times out'])
def test_a_calls_next_command_starts_however_the_one_before_it_ended(first, given):
	ex = AsyncExecutor(max_threads=2, quiet=True)
	tasks = ex.run_commands([first, ['true'], ['true']], max_threads=1, **given)
	start = time.monotonic()
	assert ex.wait(timeout=30) == []
	assert time.monotonic() - start < 4
	assert tasks[0].returncode not in (0, None) and [task.returncode for task in tasks[1:]] == [0, 0]


def test_wait_with_a_timeout_leaves_what_a_calls_limit_holds_back_for_a_later_wait(tmp_path):
	ex = AsyncExecutor(max_threads=2, quiet=True)
	tasks = ex.run_commands([_held(tmp_path), ['true'], ['true']], max_threads=1)
	_started(tasks[0])
	start = time.monotonic()
	alive = ex.wait(timeout=0.3)
	assert time.monotonic() - start < 3 and alive
	assert [task.returncode for task in tasks] == [None, None, None]
	(tmp_path / 'go').touch()
	_all_exit_0(ex, 3)


def test_ctrl_c_during_wait_stops_a_call_held_back_by_its_limit_as_well():
	shared = threading.Semaphore(2)
	ex = AsyncExecutor(semaphore=shared, quiet=True)
	tasks = ex.run_commands([['sleep', '30']] * 3, max_threads=1)
	_started(tasks[0])
	with pytest.raises(KeyboardInterrupt), sigint_main_after(0.3):
		ex.wait()
	assert ex.runningThreads == []
	assert [task.returncode is None for task in tasks] == [False, True, True]
	assert shared.acquire(blocking=False) and shared.acquire(blocking=False)


def _count_starts(monkeypatch):
	'''Count the _Thread starts by the name of the target they run: {name: count}'''
	count = {}
	real_start = multiCMD._Thread.start
	def start(self):
		name = getattr(getattr(self, '_target', None), '__name__', '?')
		count[name] = count.get(name, 0) + 1
		return real_start(self)
	monkeypatch.setattr(multiCMD._Thread, 'start', start)
	return count


def test_a_limited_call_makes_one_dispatcher_start_and_one_start_per_command(monkeypatch):
	# the call's commands stay queued while its limit holds them back, so the one dispatcher run_commands() starts stays
	# until they have all started: a command's end starts no thread ( 1.73 started a dispatcher for each one's next )
	count = _count_starts(monkeypatch)
	ex = AsyncExecutor(max_threads=4, quiet=True)
	try:
		ex.run_commands([['true']] * 20, max_threads=1)
		assert ex.wait(timeout=30) == []
		assert ex.get_return_codes() == [0] * 20
		assert count == {'_dispatch': 1, '_run_executor_task': 20}
	finally:
		ex.stop(timeout=10)


def _dispatchers(ex):
	return [thread for thread in ex.runningThreads if getattr(thread, '_target', None) == ex._dispatch]


def test_the_dispatcher_stays_tracked_and_at_work_while_a_call_is_held_back_by_its_limit(tmp_path):
	# wait() and runningThreads see the dispatcher while the call's second command waits for its first to end
	ex = AsyncExecutor(max_threads=2, quiet=True)
	tasks = ex.run_commands([_held(tmp_path), ['true']], max_threads=1)
	try:
		_started(tasks[0])
		time.sleep(0.3)
		assert ex._dispatching and len(_dispatchers(ex)) == 1 and _dispatchers(ex)[0].is_alive()
		assert ex.wait(timeout=0.3) != [] and tasks[1].start_time is None
	finally:
		(tmp_path / 'go').touch()
		_all_exit_0(ex, 2)


@pytest.mark.parametrize('how', ['make', 'start'])
def test_a_limited_calls_command_whose_thread_cannot_be_made_or_started_fails_and_gives_its_slot_back(monkeypatch, capfd, how):
	# shown ( not quiet ): the failure is said on stderr, and the call's next command starts in its slot
	ex = AsyncExecutor(max_threads=2, quiet=False)
	(_fail_nth_make if how == 'make' else _fail_nth_start)(monkeypatch, multiCMD._run_executor_task, 1)
	tasks = ex.run_commands([['true']] * 3, max_threads=1)
	try:
		assert ex.wait(timeout=10) == []
		assert [task.returncode for task in tasks] == [-1, 0, 0]
		assert 'cannot start its thread' in tasks[0].stderr[0]
		assert 'cannot start its thread' in capfd.readouterr().err
	finally:
		ex.stop(timeout=10)


def test_stopped_commands_of_a_call_held_back_by_its_limit_leave_the_queue_while_its_first_still_runs(tmp_path):
	# they are skipped as the dispatcher next looks, whatever their call's limit: they lose their environments then, and the
	# dispatcher, with nothing left queued, ends before the first command does
	ex = AsyncExecutor(max_threads=2, quiet=True)
	tasks = ex.run_commands([_held(tmp_path), ['true'], ['true']], max_threads=1, env={'PATH': os.environ.get('PATH', os.defpath)},
		extra_env={'MCMD_X': '1'})
	try:
		_started(tasks[0])
		tasks[1].stop = tasks[2].stop = True
		deadline = time.monotonic() + 5
		while (ex._queue or ex._dispatching) and time.monotonic() < deadline:
			time.sleep(0.01)
		assert not ex._queue and not ex._dispatching and tasks[0].returncode is None
		assert all(task._extra_env is None and task._env is None for task in tasks[1:])
		(tmp_path / 'go').touch()
		assert ex.wait(timeout=10) == []
		assert [task.returncode for task in tasks] == [0, None, None]
	finally:
		(tmp_path / 'go').touch()
		ex.stop(timeout=10)


class _SlowWake:
	'''
	The executor's wake lock with each timed wait on it 50 times longer: only a wake ends one early. entered is set when the
	dispatcher first comes to wait on it
	'''
	def __init__(self, lock):
		self.lock = lock
		self.entered = threading.Event()

	def acquire(self, blocking=True, timeout=-1):
		self.entered.set()
		return self.lock.acquire(blocking, timeout * 50 if timeout > 0 else timeout)

	def release(self):
		self.lock.release()


@pytest.mark.parametrize('what', ['a command of the call ends', 'a call is queued'])
def test_the_dispatcher_waiting_for_calls_at_their_limit_is_woken(tmp_path, what):
	# the dispatcher looks again when a command of a call at its limit ends, and when a call is queued, not only at the end
	# of its step ( 5 s here )
	ex = AsyncExecutor(max_threads=3, quiet=True)
	ex._wake = _SlowWake(ex._wake)
	tasks = ex.run_commands([_held(tmp_path), ['true']], max_threads=1)
	try:
		_started(tasks[0])
		assert ex._wake.entered.wait(10)
		start = time.monotonic()
		if what == 'a call is queued':
			waited = ex.run_command(['true'])
		else:
			waited = tasks[1]
			(tmp_path / 'go').touch()
		while waited.returncode is None and time.monotonic() - start < 10:
			time.sleep(0.005)
		assert waited.returncode == 0 and time.monotonic() - start < 2.5
	finally:
		(tmp_path / 'go').touch()
		ex.stop(timeout=10)


class _GatedWake:
	'''
	The executor's wake lock with each timed wait on it held until the test opens its gate ( 10 s at most ): the dispatcher
	stays in its wait for as long as the test wants. entered is set when it first comes to wait on it
	'''
	def __init__(self, lock):
		self.lock = lock
		self.entered = threading.Event()
		self.gate = threading.Event()

	def acquire(self, blocking=True, timeout=-1):
		if blocking and timeout > 0:
			self.entered.set()
			self.gate.wait(10)
		return self.lock.acquire(blocking, timeout)

	def release(self):
		self.lock.release()


def test_a_cleanup_that_times_out_leaves_the_dispatcher_tracked_for_the_next_call(tmp_path):
	# the dispatcher is still in its step when cleanup(timeout=0) returns, and the next call is served by it: wait() waits for
	# that call's commands only if the executor still tracks the dispatcher ( cleanup() once cleared the tracked threads )
	ex = AsyncExecutor(max_threads=3, quiet=True)
	ex._wake = wake = _GatedWake(ex._wake)
	try:
		ex.run_commands([_held(tmp_path), ['true']], max_threads=1)
		assert wake.entered.wait(10)
		assert ex.cleanup(timeout=0) == []
		assert len(_dispatchers(ex)) == 1
		dispatcher = _dispatchers(ex)[0]
		later = ex.run_commands([['true']] * 2)
		# held by the gate, it is what wait() waits for
		assert dispatcher in ex.wait(timeout=0.2)
		wake.gate.set()
		assert ex.wait(timeout=10) == []
		assert [task.returncode for task in later] == [0, 0]
		assert ex.runningThreads == [] and not ex._queue and not ex._dispatching
	finally:
		wake.gate.set()
		(tmp_path / 'go').touch()
		ex.stop(timeout=10)


def test_a_command_a_timed_out_cleanup_did_not_wait_for_stays_in_wait_and_running_threads(monkeypatch):
	# the command's thread is still stopping it when cleanup(timeout=0) returns ( its kill waits for the test ): wait() and
	# runningThreads keep it until it ends, as they keep the dispatcher ( cleanup() once cleared every tracked thread )
	release = _slow_kill(monkeypatch)
	ex = AsyncExecutor(max_threads=1, quiet=True)
	task = ex.run_command(['sleep', '30'])
	try:
		_started(task)
		assert ex.cleanup(timeout=0) == []
		thread = task.thread
		assert thread is not None and thread in ex.runningThreads
		assert thread in ex.wait(timeout=0.2)
		release.set()
		assert ex.wait(timeout=10) == []
		assert ex.runningThreads == [] and task.returncode is not None
	finally:
		release.set()
		ex.stop(timeout=10)


@pytest.mark.slow
def test_executor_join_prints_errors(capsys):
	ex = AsyncExecutor(max_threads=1, quiet=True)
	ex.run_command(["false"])
	ex.join(timeout=2, print_error=True)
	captured = capsys.readouterr()
	assert "failed with return code" in captured.out


@pytest.mark.slow
def test_executor_stop_and_cleanup():
	ex = AsyncExecutor(max_threads=1, quiet=True)
	ex.run_command(["sleep", "5"])
	time.sleep(0.1)
	ex.stop(timeout=3)
	# stop signals task.stop; process should end
	assert all(not t.is_alive() for t in ex.tasks)
	ex.cleanup(timeout=1)
	assert list(ex) == []


@pytest.mark.slow
def test_join_threads_module_helper():
	tasks = run_commands(
		[["sleep", "0.3"]],
		wait_for_return=False,
		return_object=True,
		quiet=True,
	)
	assert tasks[0].returncode is None
	multiCMD.join_threads(timeout=2)
	assert tasks[0].returncode == 0


def _global_threads():
	return getattr(multiCMD, '__running_threads')


def _stack_mappings(size):
	count = 0
	with open('/proc/self/maps') as maps:
		for line in maps:
			fields = line.split()
			if len(fields) == 5 and fields[1] == 'rw-p':
				low, high = (int(x, 16) for x in fields[0].split('-'))
				count += high - low == size
	return count


def test_executor_queues_commands_instead_of_parking_threads(monkeypatch):
	ran = []
	run_task = multiCMD._run_executor_task
	monkeypatch.setattr(multiCMD, '_run_executor_task', lambda task, *args: (ran.append(task), run_task(task, *args)))
	gate = threading.Semaphore(0)
	baseline = os_threads()
	ex = AsyncExecutor(semaphore=gate, quiet=True, dry_run=True)
	start = time.monotonic()
	tasks = [ex.run_command(['true']) for _ in range(5000)]
	assert time.monotonic() - start < 5
	# no permit is free, so only the dispatcher exists and it waits for one
	assert os_threads() <= baseline + 1
	assert all(task.thread is None for task in tasks)
	for _ in range(len(tasks)):
		gate.release()
	ex.wait(timeout=-1)
	assert ex.runningThreads == []
	assert sorted(map(id, ran)) == sorted(map(id, tasks))
	assert all(task.thread is None and not task.is_alive() for task in tasks)


@pytest.mark.slow
def test_executor_thread_count_stays_bounded():
	baseline = os_threads()
	ex = AsyncExecutor(semaphore=threading.Semaphore(3), quiet=True)
	ex.run_commands([['sleep', '0.05']] * 60)
	peak = 0
	while ex.runningThreads:
		peak = max(peak, os_threads())
		time.sleep(0.005)
	# the dispatcher, plus a runner and two stream readers per running command, and the two readers of the command that ran
	# before it, which may still be leaving ( see test_pool_keeps_threads_bounded )
	assert peak - baseline <= 1 + 3 * 3 + 3 * 2
	assert ex.get_return_codes() == [0] * 60


@pytest.mark.slow
@pytest.mark.skipif(not os.path.exists('/proc/self/maps'), reason='needs /proc/self/maps')
def test_executor_releases_finished_thread_stacks():
	# a stack size nothing else uses, so these threads' stacks can be counted in /proc/self/maps
	stack = 8 * 1024 * 1024 + 3 * 4096
	old_stack = threading.stack_size(stack)
	try:
		ex = AsyncExecutor(semaphore=threading.Semaphore(6), quiet=True)
		for _ in range(1200):
			ex.run_command(['sleep', '0.01'])
		ex.wait(timeout=-1)
		# the executor and its tasks are still referenced: every finished thread must already be joined
		assert ex.get_return_codes() == [0] * 1200
		# glibc keeps a few freed stacks cached for reuse. The last commands' output readers may still be leaving ( done,
		# their last step not yet run ): a stack nobody frees stays for good, so a few seconds for theirs prove the same
		deadline = time.monotonic() + 5
		while _stack_mappings(stack) > 8 and time.monotonic() < deadline:
			time.sleep(0.05)
		assert _stack_mappings(stack) <= 8
	finally:
		threading.stack_size(old_stack)


def test_executor_threads_stay_out_of_global_set():
	ex = AsyncExecutor(max_threads=2, quiet=True)
	tasks = ex.run_commands([['sleep', '0.3'], ['sleep', '0.3']])
	# finished tasks drop their thread, so take the threads while the commands run
	deadline = time.monotonic() + 5
	while not all(task.thread for task in tasks) and time.monotonic() < deadline:
		time.sleep(0.01)
	threads = {task.thread for task in tasks}
	assert None not in threads
	assert not threads & set(_global_threads())
	ex.wait(timeout=-1)


def test_finished_fire_and_forget_threads_leave_global_set():
	tasks = run_commands([['true']] * 20, wait_for_return=False, return_object=True, quiet=True)
	for task in tasks:
		task.thread.join()
	run_commands([['true']], wait_for_return=False, quiet=True)
	assert not {task.thread for task in tasks} & set(_global_threads())


def test_finished_executor_tasks_release_their_threads():
	ex = AsyncExecutor(max_threads=4, quiet=True)
	tasks = ex.run_commands([['true']] * 20)
	ex.wait(timeout=-1)
	assert [task.returncode for task in tasks] == [0] * 20
	# a finished Thread object costs ~2 KB, kept for as long as the executor keeps the task
	assert all(task.thread is None and not task.is_alive() for task in tasks)


def test_stop_skips_queued_commands():
	ex = AsyncExecutor(semaphore=threading.Semaphore(0), quiet=True)
	tasks = ex.run_commands([['sleep', '5']] * 3)
	start = time.monotonic()
	ex.stop(timeout=2)
	assert time.monotonic() - start < 2
	assert ex.runningThreads == []
	assert all(task.thread is None and task.returncode is None for task in tasks)


def test_failed_thread_start_keeps_executor_usable(monkeypatch):
	ex = AsyncExecutor(max_threads=2, quiet=True)
	real_start = threading.Thread.start

	def fail_start(self):
		if getattr(self, '_target', None) is multiCMD._run_executor_task:
			raise RuntimeError("can't start new thread")
		real_start(self)
	monkeypatch.setattr(threading.Thread, 'start', fail_start)
	failed = ex.run_command(['true'])
	ex.wait(timeout=-1)
	assert ex.runningThreads == []
	assert failed.thread is None
	monkeypatch.setattr(threading.Thread, 'start', real_start)
	# the permit taken for the failed start was given back, and a new dispatcher picks up new work
	tasks = ex.run_commands([['true'], ['true']])
	ex.wait(timeout=-1)
	assert [task.returncode for task in tasks] == [0, 0]


def test_a_command_whose_thread_cannot_start_is_finalized_as_failed(monkeypatch, capsys):
	ex = AsyncExecutor(max_threads=1, quiet=True)
	real = ex._track
	def broken(thread):
		if thread.task is None:
			return real(thread)
		raise RuntimeError("can't start new thread")
	monkeypatch.setattr(ex, '_track', broken)
	task = ex.run_command(['true'])
	assert ex.wait(timeout=5) == []
	assert task.returncode == -1 and task._error and task._finalized and task.thread is None
	assert "cannot start its thread: can't start new thread" in task.stderr[0]
	ex.join()
	out = capsys.readouterr().out
	assert "Command: ['true'] failed with return code: -1" in out
	assert 'still running' not in out


@pytest.mark.slow
def test_join_waits_by_default(capsys):
	ex = AsyncExecutor(max_threads=2)
	ex.run_commands([['sleep', '0.5'], ['true']])
	start = time.monotonic()
	tasks = ex.join()
	assert time.monotonic() - start >= 0.4
	assert [task.returncode for task in tasks] == [0, 0]
	assert 'failed' not in capsys.readouterr().out


@pytest.mark.slow
def test_wait_timeout_is_one_overall_limit():
	ex = AsyncExecutor(max_threads=3)
	ex.run_commands([['sleep', '3']] * 3)
	start = time.monotonic()
	still_running = ex.wait(timeout=0.5)
	assert time.monotonic() - start < 1.2
	assert still_running
	ex.stop()


@pytest.mark.slow
def test_join_reports_failed_skipped_and_still_running(capsys):
	ex = AsyncExecutor(max_threads=1)
	ex.run_commands([['false']])
	ex.wait()
	running, queued = ex.run_commands([['sleep', '5'], ['true']])
	queued.stop = True
	ex.join(timeout=0.3)
	out = capsys.readouterr().out
	assert "Command: ['false'] failed with return code: 1" in out
	assert "Command: ['sleep', '5'] still running" in out
	assert "Command: ['true'] skipped: stopped before it started" in out
	ex.stop()


class _FinishingOnItsFirstRead(multiCMD.Task):
	'''A stopped command that ends, its thread joined and dropped by the dispatcher's reap, right after it is first read as not
	finalized'''
	@property
	def _finalized(self):
		done = self.__dict__['done']
		if not done:
			self.__dict__['done'] = True
			self.returncode = -15
			self.thread = None
		return done

	@_finalized.setter
	def _finalized(self, value):
		self.__dict__['done'] = value


def test_joins_report_calls_a_stopped_command_that_ends_as_it_is_read_still_running(capsys):
	# join()'s report reads _finalized, then stop and thread: a stopped command that ended between the reads, its thread joined and
	# dropped since ( thread goes back to None ), was printed as never started. start_time, which cannot change back, says it ran
	ex = AsyncExecutor(quiet=True)
	task = _FinishingOnItsFirstRead(['sleep', '30'])
	task.start_time, task.stop, task.thread = time.time(), True, object()
	ex.tasks.append(task)
	ex.join(timeout=0)
	out = capsys.readouterr().out
	# before ( v1.77 ): "Command: ['sleep', '30'] skipped: stopped before it started"
	assert "Command: ['sleep', '30'] still running" in out and 'skipped' not in out, out


@pytest.mark.slow
def test_ctrl_c_during_wait_stops_the_executors_commands():
	ex = AsyncExecutor(max_threads=1)
	task = ex.run_command(['sleep', '30'])
	timer = threading.Timer(0.5, _thread.interrupt_main)
	timer.start()
	start = time.monotonic()
	with pytest.raises(KeyboardInterrupt):
		ex.wait()
	assert time.monotonic() - start < 4
	assert task.returncode is not None


def test_executor_shell_prefix_and_color(capsys):
	ex = AsyncExecutor(max_threads=2, quiet=False, shell=True, prefix=True, color=True)
	ex.run_commands(['echo abc | tr a x', 'echo two'])
	ex.wait()
	out = capsys.readouterr().out
	assert '[1] ' in out and '[2] ' in out and 'xbc' in out
	assert '\x1b[38;2;' in out


def test_executor_dry_run_prints_the_quoted_command(capsys):
	ex = AsyncExecutor(quiet=False, dry_run=True)
	ex.run_command(['echo', 'a b'])
	ex.wait()
	assert capsys.readouterr().out == "echo 'a b'\n"


def _interrupt_join(thread):
	'''Make the next thread.join() raise KeyboardInterrupt, as a Ctrl-C landing in it would'''
	real_join = thread.join
	def interrupted_join(*args, **kwargs):
		thread.join = real_join
		raise KeyboardInterrupt
	thread.join = interrupted_join


def _wait_in_thread(ex, timeout):
	done = threading.Event()
	def waiter():
		ex.wait(timeout=timeout)
		done.set()
	threading.Thread(target=waiter, daemon=True).start()
	return done


def test_interrupted_reap_leaves_no_dead_thread_behind():
	ex = AsyncExecutor(max_threads=2, quiet=True)
	task = ex.run_command(['true'])
	# the task's own thread, not the dispatcher's ( which finishes first ): the join to interrupt is the one that reaps it
	deadline = time.monotonic() + 10
	while time.monotonic() < deadline:
		thread = task.thread
		if thread is not None and thread.done.is_set():
			break
		time.sleep(0.01)
	else:
		raise AssertionError('the task thread never finished')
	_interrupt_join(thread)
	with pytest.raises(KeyboardInterrupt):
		ex.runningThreads
	# the interrupted join left it tracked: the next call joins and forgets it
	assert thread not in ex.runningThreads
	assert task.thread is None and thread not in ex._threads
	done = _wait_in_thread(ex, 1)
	assert done.wait(2)


# a raise at a bytecode step before a C call is a SystemError on Python 3.7 - 3.10: whole lines there, and on 3.6
_BYTECODE_STEPS = sys.version_info >= (3, 11)


class _Enough(BaseException):
	'''What the step helper raises to end a call that would wait for good, once the steps it was given are spent'''


def _interrupted_at_step(call, at, where=None, describe=None, each=None, start=None, polls=None):
	'''
	call() with a KeyboardInterrupt raised before the at-th step ( a line; from Python 3.11 a bytecode too ) that multiCMD.py runs
	under it on this thread: a Ctrl-C at that step, forced. where ( a list ), if given, gets the ( function name, line ) it was
	raised at, or what describe( frame ) returns for the frame of that step; each( frame ), if given, is called at every step
	before it. Nothing is traced once it was raised: the handlers run as they would.
	With start ( a code object ), the steps are counted from that function's first one. With polls ( a number ), once a function
	calls _call_step ( a call's wait for its commands, once a poll ), only that function's own steps are counted, until it made
	that many of them and one more; then the call is ended with _Enough, which a stop handler takes as an interrupt
	@returns:
		bool | None: True if it was raised, False if the call has fewer steps, None if its polls were spent
	'''
	count = [0]
	fired = [False]
	counting = [start is None]
	# ( the function that polls, and its _call_step calls )
	poller, polled = [], [0]
	def local(frame, event, arg):
		if fired[0] or poller and frame is not poller[0]:
			return None
		if event == 'line' and _BYTECODE_STEPS:
			# from Python 3.12 a frame's opcode events start only once this is set while the frame has its tracer, not at
			# its call: set again at each line
			frame.f_trace_opcodes = True
		if event in ('line', 'opcode'):
			if polls is not None and polled[0] > polls:
				fired[0] = True
				raise _Enough
			count[0] += 1
			if count[0] == at:
				fired[0] = True
				if where is not None:
					where.append(describe(frame) if describe else (frame.f_code.co_name, frame.f_lineno))
				raise KeyboardInterrupt
			if each is not None:
				each(frame)
		return local
	def trace(frame, event, arg):
		if fired[0] or frame.f_code.co_filename != multiCMD.__file__:
			return None
		if not counting[0]:
			if frame.f_code is not start:
				return None
			counting[0] = True
		if polls is not None and frame.f_code.co_name == '_call_step':
			if not poller:
				poller.append(frame.f_back)
			if frame.f_back is poller[0]:
				polled[0] += 1
		if poller and frame is not poller[0]:
			return None
		if _BYTECODE_STEPS:
			frame.f_trace_opcodes = True
		return local
	old = sys.gettrace()
	sys.settrace(trace)
	try:
		call()
	except KeyboardInterrupt:
		return True
	except _Enough:
		return None
	finally:
		sys.settrace(old)
	assert count[0] < at
	return False


def _catches_an_interrupt(handler):
	'''Whether an except clause catches a KeyboardInterrupt: a bare except, BaseException or KeyboardInterrupt'''
	if handler.type is None:
		return True
	names = handler.type.elts if isinstance(handler.type, ast.Tuple) else [handler.type]
	return any(isinstance(name, ast.Name) and name.id in ('BaseException', 'KeyboardInterrupt') for name in names)


def _interrupt_handlers(names=None):
	'''
	The try statements of multiCMD.py whose handler catches an interrupt, in the functions named in names ( None: every function;
	a nested one is a function of its own ): { ( function name, its code's first line ): [ ( the try, the first line of its body,
	the line before its first handler ) ] }
	'''
	with open(multiCMD.__file__, 'rb') as f:
		module = ast.parse(f.read())
	found = {}
	for function in ast.walk(module):
		if not isinstance(function, ast.FunctionDef) or names is not None and function.name not in names:
			continue
		# ( a decorated function's code starts at its first decorator )
		first_line = min([function.lineno] + [decorator.lineno for decorator in function.decorator_list])
		nodes = list(function.body)
		while nodes:
			node = nodes.pop()
			if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Lambda)):
				continue
			if isinstance(node, ast.Try) and any(_catches_an_interrupt(handler) for handler in node.handlers):
				found.setdefault((function.name, first_line), []).append((node, node.body[0].lineno, node.handlers[0].lineno - 1))
			nodes.extend(ast.iter_child_nodes(node))
	return found


# the functions whose stop handler stops the commands a waiting call waits for, and the instructions that return
_WAITING_CALLS = ('wait', 'join', 'stop', 'join_threads', '_run_workers')
_RETURNS = ('RETURN_VALUE', 'RETURN_CONST')


def _step_place(frame, handlers):
	'''
	For the frame of a step: ( whether it is under a stop handler of handlers ( see _interrupt_handlers ): a frame of multiCMD.py on
	the stack is at a line of such a try's body; whether it is a return, from Python 3.11; where it is, as function:line )
	'''
	under = False
	walk = frame
	while walk is not None and not under:
		code = walk.f_code
		if code.co_filename == multiCMD.__file__:
			line = walk.f_lineno or 0
			under = any(first <= line <= last for _, first, last in handlers.get((code.co_name, code.co_firstlineno), ()))
		walk = walk.f_back
	returning = False
	if _BYTECODE_STEPS:
		code = frame.f_code.co_code
		name = dis.opname[code[frame.f_lasti]]
		# ( a function that ends returns None by a load of the constant, then RETURN_VALUE, on Python 3.11 and 3.14, and by
		# RETURN_CONST on 3.12 and 3.13 )
		returning = name in _RETURNS or name == 'LOAD_CONST' and dis.opname[code[frame.f_lasti + 2]] in _RETURNS
	return under, returning, f'{frame.f_code.co_name}:{frame.f_lineno or 0}'


def _until(condition):
	deadline = time.monotonic() + 10
	while not condition():
		assert time.monotonic() < deadline
		time.sleep(0.002)


def _spy_joins(monkeypatch):
	'''The _Thread objects whose join() is called, in the returned list ( join() itself is untouched )'''
	joined = []
	real = multiCMD._Thread.join
	def join(self, *args, **kwargs):
		joined.append(self)
		return real(self, *args, **kwargs)
	monkeypatch.setattr(multiCMD._Thread, 'join', join)
	return joined


def test_a_ctrl_c_at_any_step_of_the_reap_leaves_every_finished_thread_to_the_next_one(monkeypatch, tmp_path):
	# one run per step of runningThreads ( the reap and the joins under it ): whatever the step, the next call lists nothing
	# finished, forgets every finished thread and has it joined, and the tasks dropped their threads
	joined = _spy_joins(monkeypatch)
	at = 0
	while True:
		at += 1
		folder = tmp_path / str(at)
		folder.mkdir()
		ex = AsyncExecutor(max_threads=2, quiet=True)
		# the first command is held until the second has started: the dispatcher reaps before each start, and finds the first
		# not finished, so every run tracks three threads and every one of them is joined, cleared and forgotten by a call
		# under the trace ( the first command's too, which a dispatcher on a loaded host would otherwise have forgotten )
		tasks = ex.run_commands([_held(folder, 0.005), ['true']])
		_started(tasks[1])
		(folder / 'go').touch()
		# the dispatcher and the last command's thread at least are still tracked: nothing reaps after the last start
		_until(lambda: all(task.returncode == 0 for task in tasks) and all(thread.done.is_set() for thread in list(ex._threads)))
		threads = list(ex._threads)
		assert len(threads) == 3
		del joined[:]
		if not _interrupted_at_step(lambda: ex.runningThreads, at):
			break
		assert ex.runningThreads == [], at
		assert not ex._threads, at
		assert all(task.thread is None for task in tasks), at
		assert not any(threading.Thread.is_alive(thread) for thread in threads), at
		# ( a finished thread is forgotten only after it was joined: no join, and its stack stays mapped )
		assert all(thread in joined for thread in threads), at
	# ( the reap, the three joins and what they call: a count that shrinks means the trace no longer reaches them )
	assert at > 20


def test_a_ctrl_c_at_any_step_of_join_threads_leaves_every_finished_thread_to_the_next_one(monkeypatch):
	joined = _spy_joins(monkeypatch)
	at = 0
	while True:
		at += 1
		tasks = run_commands([['true'], ['true']], wait_for_return=False, return_object=True, quiet=True)
		threads = [task.thread for task in tasks]
		_until(lambda: all(thread.done.is_set() for thread in threads))
		del joined[:]
		try:
			if not _interrupted_at_step(multiCMD.join_threads, at):
				break
			multiCMD.join_threads()
			assert not _global_threads(), at
			assert not any(threading.Thread.is_alive(thread) for thread in threads), at
			assert all(thread in joined for thread in threads), at
		finally:
			for thread in threads:
				_global_threads().pop(thread, None)
	assert at > 20


def _quietly(call):
	'''call() with sys.stdout a throwaway buffer ( join()'s report goes there )'''
	def quiet():
		saved = sys.stdout
		sys.stdout = io.StringIO()
		try:
			call()
		finally:
			sys.stdout = saved
	return quiet


def _waiting_call(case, made):
	'''
	For a case of the step test, with its commands started: ( the call, the tasks it waits for that run, how to clean up, the
	step helper's options ). An executor's or the fire-and-forget threads' running command beside one that finished, two
	running ones for stop(), or a pool's three commands, two at a time, or a serial run's one, made by the call into made ( see
	the test )
	'''
	if case in ('pool', 'serial'):
		del made[:]
		def clean_up():
			# ( a pool left running by an interrupt that got past its handler: its workers end once their commands do )
			for task in made:
				task.stop = True
			multiCMD.kill_all()
			_until(lambda: not any(isinstance(thread, multiCMD._Thread) and thread.is_alive() for thread in threading.enumerate()))
		# its steps from the pool's first one, and once it polls, its poll's own steps until the third _call_step call ( polls=2 ) has
		# returned: the steps up to the first poll and two ways back of the loop, at a CI's cost
		if case == 'serial':
			return (lambda: run_commands([['sleep', '30']], quiet=True), made, clean_up,
				{'start': multiCMD._run_serial.__code__, 'polls': 2})
		return (lambda: run_commands([['sleep', '30']] * 3, max_threads=2, quiet=True), made, clean_up,
			{'start': multiCMD._run_pool.__code__, 'polls': 2})
	if case.startswith('join_threads'):
		finished, running = run_commands([['true'], ['sleep', '30']], wait_for_return=False, return_object=True, quiet=True)
		def clean_up():
			running.stop = True
			multiCMD.join_threads(timeout=10)
		try:
			_until(lambda: finished.thread.done.is_set())
			_started(running)
		except BaseException:
			clean_up()
			raise
		thread = running.thread
		if case == 'join_threads()':
			return lambda: multiCMD.join_threads(timeout=0), [running], clean_up, {}
		return lambda: multiCMD.join_threads([thread], timeout=0), [running], clean_up, {}
	ex = AsyncExecutor(max_threads=2, quiet=True)
	second = {'join()': ['false'], 'stop()': ['sleep', '30']}.get(case, ['true'])
	# the running command first: the dispatcher reaps before each start, so the one that finishes, started last, is still
	# tracked when the call is made, and every run takes the same steps ( a run with fewer would end the steps early )
	tasks = ex.run_commands([['sleep', '30'], second])
	running = tasks if case == 'stop()' else tasks[:1]
	try:
		for task in running:
			_started(task)
		# the dispatcher and the finished command's thread are done: the call's reaps join and forget them
		_until(lambda: all(task.returncode is not None for task in tasks if task not in running)
			and all(thread.done.is_set() for thread in list(ex._threads) if thread.task not in running))
		assert len(ex._threads) == 3
	except BaseException:
		ex.stop(timeout=10)
		raise
	thread = running[0].thread
	call = {
		'wait()': lambda: ex.wait(timeout=0),
		'wait(threads=)': lambda: ex.wait(timeout=0, threads=[thread]),
		'join()': _quietly(lambda: ex.join(timeout=0)),
		'stop()': lambda: ex.stop(timeout=0),
	}[case]
	return call, running, lambda: ex.stop(timeout=10), {}


@pytest.mark.parametrize('case', ['wait()', 'wait(threads=)', 'join()', 'stop()', 'join_threads()', 'join_threads(threads)', 'pool', 'serial'])
def test_a_ctrl_c_at_any_step_of_a_waiting_call_stops_every_command_from_its_stop_handler_on(monkeypatch, case):
	# one run per step of the call ( timeout=0 ), with a KeyboardInterrupt forced at that step. From the first step under the stop
	# handler of a waiting call to the call's return, the interrupt must come out with every command it waits for asked to stop
	# and ended. 1.77 printed join()'s report after the handler in wait() ( a Ctrl-C there left the commands running ), stop()
	# asked its commands one at a time before any handler, and from Python 3.11 its pool let one out of its handler at a step
	# its exception table leaves out ( the inner try's line as a worker starts, forced; from 3.12 the poll loop's way back,
	# where real signals got out too: 38 and 79 of 3,000 on 3.12 and 3.13 in 1.78's design check, 68 and 88 in its final
	# review, both sending real signals into 1.77's pool ); 1.76 read wait()'s answer after its handler. Before that first step
	# the call has done nothing that a Ctrl-C landing just before it would not ( a caller's list copied and checked ), and from
	# Python 3.11 a return is a Ctrl-C landing just after it: neither is asserted on, but no step may leave a part of the
	# commands asked to stop and the rest not, which a Ctrl-C before or after the call never does. Where a step is, not its
	# number, says what is asserted: the steps of a call vary a little from run to run
	handlers = _interrupt_handlers(_WAITING_CALLS)
	# the tasks a pool's or a serial call makes ( _build_tasks makes every call's )
	made = []
	if case in ('pool', 'serial'):
		real_build = multiCMD._build_tasks
		monkeypatch.setattr(multiCMD, '_build_tasks', lambda *args, **kwargs: (lambda tasks: (made.extend(tasks), tasks)[1])(
			real_build(*args, **kwargs)))
	def run(at):
		'''The call interrupted at step at: ( whether it was, ( under, returning, where ), whether a step under a handler came
		before it, whether all the commands were asked to stop and ended, whether only some were asked )'''
		call, running, clean_up, options = _waiting_call(case, made)
		entered = []
		def each(frame):
			if not entered and _step_place(frame, handlers)[0]:
				entered.append(True)
		try:
			where = []
			interrupted = _interrupted_at_step(call, at, where, lambda frame: _step_place(frame, handlers), each, **options)
			asked = [task.stop for task in running]
			stopped = all(asked) and all(task._finalized or task.start_time is None for task in running)
			return interrupted, where, bool(entered), stopped, any(asked) and not all(asked)
		finally:
			clean_up()
	at = under = 0
	while True:
		at += 1
		if multiCMD._display.lock.locked():
			# a forced Ctrl-C as the report takes the display's lock can leave it held ( docs/limitations.md ): a new one, or
			# the next run's report waits for good
			monkeypatch.setattr(multiCMD._display, 'lock', threading.Lock())
		interrupted, where, entered, stopped, partly = run(at)
		if not interrupted:
			# ( these two wait for good: their steps end with their polls, never with the call )
			assert (interrupted is None) == (case in ('pool', 'serial')), (case, at)
			break
		(on, returning, place), = where
		assert not partly, (case, at, place)
		if (on or entered) and not returning:
			assert stopped, (case, at, place, 'under a stop handler' if on else 'after one')
			under += 1
	# ( a count that shrinks means the trace no longer reaches the call's waits )
	assert under > 20 and at > 20


def test_the_stop_handler_of_each_waiting_call_and_of_the_exit_hook_holds_one_call():
	# the form since 1.78: a waiting call ( and the exit hook ) reads its arguments, then the try of its stop handler holds one
	# statement, the return of one call that does the rest ( the waits, the reads, the answer, the report, the loops ), and the
	# handler raises on. 1.75 to 1.77 each fixed a read left outside a handler, and 1.77's pool kept its loops under its try,
	# where from Python 3.12 an interrupt can find a way past the handler: a statement added under such a try brings that back
	names = _WAITING_CALLS + ('_kill_running_at_exit',)
	handlers = _interrupt_handlers(names)
	assert sorted(name for name, _ in handlers) == sorted(names)
	for (name, _), tries in handlers.items():
		assert len(tries) == 1, name
		(node, _, _), = tries
		assert len(node.body) == 1 and not node.orelse and not node.finalbody and len(node.handlers) == 1, name
		statement = node.body[0]
		assert isinstance(statement, ast.Return) and isinstance(statement.value, ast.Call), name
		assert not statement.value.keywords and all(isinstance(arg, ast.Name) for arg in statement.value.args), name
		last = node.handlers[0].body[-1]
		assert isinstance(last, ast.Raise) and last.exc is None, name


@pytest.mark.skipif(sys.version_info < (3, 11), reason='code objects have an exception table from Python 3.11')
def test_no_way_back_or_call_under_a_stop_handler_lies_outside_its_exception_table():
	# an interrupt that a signal raises at an instruction of a try's body that no exception table entry covers escapes the
	# handler. From Python 3.12 a loop's way back directly under a try can lie there ( our own measurement; see also CPython
	# issue 139622 ): 1.77's pool kept its poll loop under its try, and real signals got out of it on 3.12 and 3.13 ( 38 and 79
	# of 3,000 in 1.78's design check, 68 and 88 in its final review ). Python runs a signal's handler at a loop's
	# way back and at a call: each of them at a line of the body of a try whose handler catches an interrupt is covered.
	# _dispatch's try is left out: it runs on the dispatcher's thread, where Python raises no interrupt
	parse = getattr(dis, '_parse_exception_table', None)
	if parse is None:
		# ( a private name, that a Python past 3.14 may not have )
		assert sys.version_info >= (3, 15), 'dis._parse_exception_table is in Python 3.11 to 3.14'
		pytest.skip("this Python has no dis._parse_exception_table, which reads a code object's exception table")
	with open(multiCMD.__file__, 'rb') as f:
		todo = [compile(f.read(), multiCMD.__file__, 'exec', dont_inherit=True)]
	codes = {}
	while todo:
		code = todo.pop()
		codes[(code.co_name, code.co_firstlineno)] = code
		todo.extend(const for const in code.co_consts if isinstance(const, types.CodeType))
	holes, checked = [], 0
	for (name, first_line), tries in _interrupt_handlers().items():
		if name == '_dispatch':
			continue
		code = codes[(name, first_line)]
		entries = parse(code)
		for node, first, _ in tries:
			checked += 1
			for instruction in dis.get_instructions(code):
				line, op = instruction.positions.lineno, instruction.opname
				if line is None or not first <= line <= node.body[-1].end_lineno:
					continue
				if not ('BACKWARD' in op and 'NO_INTERRUPT' not in op or op.startswith('CALL')):
					continue
				if not any(entry.start <= instruction.offset < entry.end for entry in entries):
					holes.append(f'{name}, the try at line {node.lineno}: {op} at line {line}')
	# ( the tries were found: the waiting calls', the starts', the exit hook's )
	assert checked > 10
	assert not holes, holes


class _TrackedThreadsThatLetTheDispatcherFinish(dict):
	'''
	The executor's tracked threads ( a dict ), whose snapshot number at ( 1: the next ), copy(), taken from the thread named
	in armed_for, lets the dispatcher get its permit, start its command and end before it returns: what is built from that
	snapshot has not seen the command's thread. armed_for goes back to None once it has
	'''
	def __init__(self, permit):
		dict.__init__(self)
		self.permit = permit
		self.armed_for = None
		self.at = 1

	def copy(self):
		snapshot = dict(self)
		if self.armed_for == threading.get_ident():
			self.at -= 1
			if not self.at:
				self.armed_for = None
				self.permit.release()
				# the dispatcher is the tracked thread with no task: once it has ended, its command's thread is tracked
				_until(lambda: all(thread.done.is_set() for thread in list(self) if thread.task is None))
		return snapshot


@pytest.mark.parametrize('how', ['runningThreads', 'wait'])
def test_a_command_started_and_a_dispatcher_ended_during_a_reap_is_still_listed(how):
	# the dispatcher waits for a permit, and gets it right after the reap took its snapshot: it starts its command and ends,
	# and the reap forgets it. runningThreads came back empty then, and wait() returned with the command running
	permit = threading.Semaphore(0)
	ex = AsyncExecutor(semaphore=permit, quiet=True)
	ex._threads = _TrackedThreadsThatLetTheDispatcherFinish(permit)
	try:
		task = ex.run_command(['sleep', '0.3'])
		ex._threads.armed_for = threading.get_ident()
		if how == 'runningThreads':
			assert [thread.task for thread in ex.runningThreads] == [task]
		else:
			assert ex.wait(timeout=10) == []
			assert task.returncode == 0
	finally:
		ex.stop(timeout=5)


def test_wait_answers_from_its_read_whatever_the_dispatcher_does_after_it(tmp_path):
	# a dispatcher waiting for a permit gets it as wait( timeout=0 ) takes one of its reads of the tracked threads, each read
	# in turn: it starts its command and ends before that read returns. 1.75 listed the tracked threads once more after its
	# wait and kept the ones alive: armed on that last read, the answer had neither the dispatcher ( ended ) nor the
	# command's thread ( tracked after the read ), and was [] with the command running
	at = 0
	while True:
		at += 1
		folder = tmp_path / str(at)
		folder.mkdir()
		permit = threading.Semaphore(0)
		ex = AsyncExecutor(semaphore=permit, quiet=True)
		ex._threads = _TrackedThreadsThatLetTheDispatcherFinish(permit)
		try:
			task = ex.run_command(_held(folder))
			ex._threads.at, ex._threads.armed_for = at, threading.get_ident()
			running = ex.wait(timeout=0)
			if ex._threads.armed_for is not None:
				# wait( timeout=0 ) takes fewer reads: every one was armed
				break
			# the command cannot end before the test lets it ( and the answer may list the dispatcher, ended as it returned )
			assert running and task.returncode is None, at
			(folder / 'go').touch()
			assert ex.wait(timeout=10) == [] and task.returncode == 0, at
		finally:
			(folder / 'go').touch()
			permit.release()
			ex.stop(timeout=5)
	# ( the wait's own reads and the answer's: a count that shrinks means the arm no longer reaches the answer's )
	assert at > 2


def _in_a_forked_child(body):
	'''Whether body() returned True in a forked child, which has 10 s for it'''
	pid = os.fork()
	if pid == 0:
		status = 2
		try:
			status = 0 if body() else 1
		finally:
			os._exit(status)
	deadline = time.monotonic() + 10
	while time.monotonic() < deadline:
		done, status = os.waitpid(pid, os.WNOHANG)
		if done:
			return os.WIFEXITED(status) and os.WEXITSTATUS(status) == 0
		time.sleep(0.01)
	os.kill(pid, signal.SIGKILL)
	os.waitpid(pid, 0)
	return False


# ( os.fork() with threads running warns from 3.12 )
@pytest.mark.filterwarnings('ignore::DeprecationWarning')
@pytest.mark.skipif(not hasattr(os, 'fork'), reason='needs os.fork')
def test_a_forked_child_lists_none_of_its_parents_threads():
	ex = AsyncExecutor(max_threads=1, quiet=True)
	tasks = ex.run_commands([['sleep', '30'], ['true']])
	batch = run_commands([['sleep', '30']], wait_for_return=False, return_object=True, quiet=True)
	try:
		_until(lambda: tasks[0].thread is not None)
		def child():
			# the dispatcher and the running command's thread do not exist here, nor does the batch's
			listed = ex.runningThreads
			multiCMD.join_threads()
			return listed == [] and not ex._threads and ex.wait() == [] and not _global_threads()
		assert _in_a_forked_child(child)
		# the parent still has them
		assert len(ex.runningThreads) == 2 and batch[0].thread in _global_threads()
	finally:
		ex.stop()
		batch[0].stop = True
		multiCMD.join_threads(timeout=10)


def test_wait_deadline_returns_despite_stale_bookkeeping():
	ex = AsyncExecutor(max_threads=2, quiet=True)
	# a stale entry: tracked, not alive, and never done ( a thread never started stands for it ), so nothing ends it
	dead = multiCMD._Thread(lambda: None)
	ex._threads[dead] = None
	done = _wait_in_thread(ex, 1)
	assert done.wait(2)
	ex = AsyncExecutor(max_threads=2, quiet=True)
	ex._threads[dead] = None
	# bounded, so a wait that never returns fails here instead of hanging the run
	result = []
	done = threading.Event()
	def waiter():
		result.append(ex.wait())
		done.set()
	threading.Thread(target=waiter, daemon=True).start()
	assert done.wait(5) and not result[0]


def test_interrupted_module_reap_forgets_the_thread():
	task = multiCMD.run_command(['true'], wait_for_return=False, return_object=True, quiet=True)
	thread = task.thread
	_until(thread.done.is_set)
	_interrupt_join(thread)
	try:
		with pytest.raises(KeyboardInterrupt):
			multiCMD.join_threads()
		# the interrupted join left it tracked: the next call joins and forgets it
		multiCMD.join_threads()
		assert thread not in _global_threads() and not threading.Thread.is_alive(thread)
	finally:
		_global_threads().pop(thread, None)


def test_a_ctrl_c_as_join_threads_joins_a_finished_thread_stops_the_running_commands():
	# the joins of the threads that finished are part of the wait: a Ctrl-C in one of them stops the commands still running too
	# one batch: a later call would reap the finished thread, and there would be no join to interrupt
	finished, running = multiCMD.run_commands([['true'], ['sleep', '30']], wait_for_return=False, return_object=True, quiet=True)
	try:
		_until(finished.thread.done.is_set)
		_started(running)
		_interrupt_join(finished.thread)
		with pytest.raises(KeyboardInterrupt):
			multiCMD.join_threads()
		assert running.stop and running.returncode is not None
		multiCMD.join_threads()
		assert not _global_threads()
	finally:
		running.stop = True
		multiCMD.join_threads(timeout=10)
		for task in (finished, running):
			_global_threads().pop(task.thread, None)


# ---- an interrupted join ( Ctrl-C ) never makes a running thread look finished: CPython bpo-45274, 3.9.8 - 3.12

def _started_thread(task):
	deadline = time.monotonic() + 5
	while task.thread is None and time.monotonic() < deadline:
		time.sleep(0.01)
	return task.thread


def test_a_tasks_thread_shows_only_once_it_runs(monkeypatch):
	# task.thread is None until the command's thread runs: a thread still starting joins at once, before the command ran
	real = multiCMD._Thread.start
	reached, go = threading.Event(), threading.Event()
	def held(self):
		if self.task is not None:
			reached.set()
			go.wait(5)
		real(self)
	monkeypatch.setattr(multiCMD._Thread, 'start', held)
	ex = AsyncExecutor(max_threads=1, quiet=True)
	try:
		task = ex.run_command(['sleep', '0.3'])
		assert reached.wait(5)
		assert task.thread is None
		go.set()
		thread = _started_thread(task)
		thread.join()
		assert task.returncode == 0
	finally:
		go.set()
		ex.cleanup()


def test_sigint_helper_fails_a_call_that_returns_first_and_sends_nothing_later():
	start = time.monotonic()
	with pytest.raises(pytest.fail.Exception, match='returned before the SIGINT'):
		with sigint_main_after(0.3):
			pass
	# the timer is gone: no SIGINT lands after the block ( this sleep would take it )
	time.sleep(0.5)
	assert time.monotonic() - start < 0.3 + 0.5 + 0.2


def test_sigint_helper_fails_a_call_that_ends_before_every_sigint():
	with pytest.raises(pytest.fail.Exception, match='after 1 of the 2 SIGINTs'):
		with sigint_main_after(0.1, 0.5):
			time.sleep(5)
	time.sleep(0.6)


def test_sigint_helper_delivers_each_sigint():
	caught = []
	with pytest.raises(KeyboardInterrupt), sigint_main_after(0.1, 0.3):
		try:
			time.sleep(5)
		except KeyboardInterrupt:
			caught.append(time.monotonic())
		time.sleep(5)
	assert len(caught) == 1


def test_an_interrupted_join_does_not_make_a_running_thread_look_finished():
	release = threading.Event()
	thread = multiCMD._Thread(release.wait, (10,))
	thread.start()
	try:
		with pytest.raises(KeyboardInterrupt), sigint_main_after(0.2):
			thread.join()
		assert thread.is_alive()
		assert not multiCMD._join(thread, 0.2)
	finally:
		release.set()
	assert multiCMD._join(thread, 5)
	assert not thread.is_alive()


@pytest.mark.slow
def test_wait_and_stop_after_an_interrupted_join_still_wait_for_the_command():
	ex = AsyncExecutor(max_threads=1, quiet=True)
	task = ex.run_command(['sleep', '1'])
	thread = _started_thread(task)
	with pytest.raises(KeyboardInterrupt), sigint_main_after(0.2):
		thread.join()
	assert thread in ex.wait(timeout=0.1)
	assert task.is_alive() and task.returncode is None
	assert ex.wait() == []
	assert task.returncode == 0 and not task.is_alive()
	task = ex.run_command(['sleep', '30'])
	thread = _started_thread(task)
	with pytest.raises(KeyboardInterrupt), sigint_main_after(0.2):
		thread.join()
	ex.stop()
	assert task.returncode is not None and not task.is_alive()
	ex.cleanup()
	assert not thread.is_alive()


@pytest.mark.slow
def test_ctrl_c_in_join_threads_stops_the_commands_and_waits_for_them():
	# the command dies only to SIGKILL, a second after the stop: on 3.9.8 - 3.12 a wait that trusted Thread.join() would not wait
	task = multiCMD.run_command(['sh', '-c', 'trap "" INT TERM; sleep 30'], quiet=True, wait_for_return=False, return_object=True)
	with pytest.raises(KeyboardInterrupt), sigint_main_after(0.3):
		multiCMD.join_threads()
	assert task.stop and task.returncode is not None and not task.is_alive()
	assert not multiCMD._live_procs
	multiCMD.join_threads()
	assert task.thread not in _global_threads()


def _slow_kill(monkeypatch):
	'''Make every kill of a stopped command wait until the returned event is set ( at most 10 s )'''
	release = threading.Event()
	real = multiCMD._kill_commands
	def slow_kill(commands, first_signal, *args):
		release.wait(10)
		real(commands, first_signal, *args)
	monkeypatch.setattr(multiCMD, '_kill_commands', slow_kill)
	return release


@pytest.mark.parametrize('how', ['executor', 'executor, call limited to 1', 'join_threads', 'pool', 'serial'])
def test_a_second_ctrl_c_during_the_stop_gets_out_at_once(monkeypatch, how):
	release = _slow_kill(monkeypatch)
	ex = AsyncExecutor(max_threads=2, quiet=True)
	tasks = []
	try:
		if how.startswith('executor'):
			# ( a limited call: the commands its limit holds back are queued while the stop waits ) queued before the first
			# SIGINT is armed: on a loaded host it could land inside run_commands(), leaving tasks empty for the check below
			tasks = ex.run_commands([['sleep', '30']] * 3, **({'max_threads': 1} if 'limited' in how else {}))
		start = time.monotonic()
		with pytest.raises(KeyboardInterrupt) as info, sigint_main_after(0.3, 0.8):
			if how.startswith('executor'):
				ex.wait()
			elif how == 'join_threads':
				multiCMD.run_commands([['sleep', '30']] * 2, max_threads=2, quiet=True, wait_for_return=False)
				multiCMD.join_threads()
			else:
				multiCMD.run_commands([['sleep', '30']] * 2, max_threads=2 if how == 'pool' else 1, quiet=True)
		# not after the 5 s the stop may take ( nor 5 s more per press )
		assert time.monotonic() - start < 3
		assert isinstance(info.value.__context__, KeyboardInterrupt)
		if how == 'serial':
			# its thread goes on with the stop, and the command stays registered until it is dead
			assert len(multiCMD._live_procs) == 1
	finally:
		release.set()
		ex.stop(timeout=10)
		if 'limited' in how:
			# the call's other commands are skipped, never started
			assert ex.runningThreads == [] and [task.returncode for task in tasks[1:]] == [None, None]
		multiCMD.join_threads(timeout=10)
	# the pool's workers and the serial run's, which nothing here can join, finish the stop once released
	deadline = time.monotonic() + 10
	while multiCMD._live_procs and time.monotonic() < deadline:
		time.sleep(0.02)
	assert not multiCMD._live_procs


# ---- a _Thread counts as running from its start until it is done, and its join() joins it

def test_a_thread_that_cannot_start_is_not_alive_and_join_returns(monkeypatch):
	ran = []
	thread = multiCMD._Thread(ran.append, (1,))
	assert not thread.is_alive()
	def fail(self):
		raise RuntimeError("can't start new thread")
	monkeypatch.setattr(threading.Thread, 'start', fail)
	with pytest.raises(RuntimeError):
		thread.start()
	assert not thread.is_alive()
	thread.join()
	assert multiCMD._join(thread, 1) and ran == []


def test_join_threads_raises_for_a_thread_never_started():
	with pytest.raises(RuntimeError):
		multiCMD.join_threads(threads=[threading.Thread(target=print)])


# ---- a thread that cannot start, or whose start a Ctrl-C interrupts, leaves nothing behind

def _runs(thread):
	'''Whether the thread has started'''
	return thread._started.is_set()


def _wait_until_it_runs(thread):
	deadline = time.monotonic() + 5
	while not _runs(thread) and time.monotonic() < deadline:
		time.sleep(0.001)
	assert _runs(thread)


def _fail_nth_make(monkeypatch, target, n):
	'''Make the nth _Thread made to run target raise a MemoryError: there is no thread object to track, start or give up'''
	real_init = multiCMD._Thread.__init__
	count = [0]
	def init(self, thread_target, *args, **kwargs):
		if thread_target == target:
			count[0] += 1
			if count[0] == n:
				raise MemoryError('no memory for a thread object')
		real_init(self, thread_target, *args, **kwargs)
	monkeypatch.setattr(multiCMD._Thread, '__init__', init)


def _fail_nth_start(monkeypatch, target, n, exc=RuntimeError("can't start new thread"), after=False):
	'''
	Make the nth start() of a thread running target raise exc: before the thread starts, or after it started ( its
	_started is set, as Python does before it calls run() ). Every other start of such a thread returns only once it has
	started, so what ran before the nth does not depend on timing.
	'''
	real_start = multiCMD._Thread.start
	count = [0]
	def start(self):
		if getattr(self, '_target', None) == target:
			count[0] += 1
			if count[0] == n:
				if after:
					real_start(self)
					_wait_until_it_runs(self)
				raise exc
			real_start(self)
			_wait_until_it_runs(self)
			return
		real_start(self)
	monkeypatch.setattr(multiCMD._Thread, 'start', start)


def test_a_command_thread_that_cannot_start_fails_and_the_rest_still_run(monkeypatch, capfd):
	ex = AsyncExecutor(max_threads=1, quiet=True)
	_fail_nth_start(monkeypatch, multiCMD._run_executor_task, 1)
	tasks = ex.run_commands([['true'], ['true'], ['true']])
	assert ex.wait(timeout=10) == []
	assert [task.returncode for task in tasks] == [-1, 0, 0]
	assert tasks[0]._error and tasks[0].end_time is not None
	ex.join()
	out, err = capfd.readouterr()
	assert 'still running' not in out
	# quiet: no message, and no thread died with a traceback
	assert err == ''


def test_a_fire_and_forget_thread_that_cannot_start_fails_and_the_rest_still_run(monkeypatch, capfd):
	_fail_nth_start(monkeypatch, getattr(multiCMD, '__run_command'), 2)
	tasks = run_commands([['true']] * 3, quiet=True, wait_for_return=False, return_object=True)
	multiCMD.join_threads()
	assert [task.returncode for task in tasks] == [0, -1, 0]
	assert "cannot start its thread: can't start new thread" in tasks[1].stderr[0]
	assert not _global_threads()
	assert capfd.readouterr().err == ''
	# its task keeps the thread, done: a caller that joins task.thread ( statblk ) is not broken
	assert tasks[1].thread is not None and not tasks[1].thread.is_alive() and not tasks[1].is_alive()
	tasks[1].thread.join(1)


def test_a_fire_and_forget_task_whose_thread_cannot_start_can_still_be_joined(monkeypatch):
	# statblk: lsblk_result = run_command(..., wait_for_return=False, return_object=True); lsblk_result.thread.join(timeout)
	_fail_nth_start(monkeypatch, getattr(multiCMD, '__run_command'), 1)
	task = multiCMD.run_command(['true'], timeout=5, quiet=True, wait_for_return=False, return_object=True)
	start = time.monotonic()
	task.thread.join(1)
	assert time.monotonic() - start < 0.5
	assert not task.thread.is_alive() and task.returncode == -1


@pytest.mark.parametrize('after', [False, True], ids=['before-it-runs', 'once-it-runs'])
def test_ctrl_c_while_fire_and_forget_threads_start(monkeypatch, after):
	tasks = []
	real_build = multiCMD._build_tasks
	def build(*args, **kwargs):
		built = real_build(*args, **kwargs)
		tasks.extend(built)
		return built
	monkeypatch.setattr(multiCMD, '_build_tasks', build)
	# ( the first thread started before the second start fails, see _fail_nth_start )
	_fail_nth_start(monkeypatch, getattr(multiCMD, '__run_command'), 2, KeyboardInterrupt(), after)
	start = time.monotonic()
	with pytest.raises(KeyboardInterrupt):
		run_commands([['sleep', '30']] * 4, max_threads=0, quiet=True, wait_for_return=False)
	assert time.monotonic() - start < 4
	ran = 2 if after else 1
	# the ones that run are stopped ( killed, or skipped if they had not spawned yet ) before the call re-raises
	assert all(task.stop and _runs(task.thread) and not task.is_alive() for task in tasks[:ran])
	# the others never start: skipped, each with its thread done, which a join returns from at once
	assert all(task.stop and not _runs(task.thread) and not task.thread.is_alive() and task.returncode is None
		and task._extra_env is None for task in tasks[ran:])
	assert not _global_threads() or all(not thread.is_alive() for thread in _global_threads())
	assert not set(task.thread for task in tasks[ran:]) & set(_global_threads())
	assert not multiCMD._live_procs


def test_a_waiter_interrupted_while_it_holds_the_done_lock_blocks_nobody():
	# a KeyboardInterrupt right after a waiter took the done primitive's lock
	release = threading.Event()
	thread = multiCMD._Thread(release.wait, (10,))
	thread.start()
	done = thread.done
	if isinstance(done, threading.Event):
		# before ( 0e4d015 ): right after Condition.__enter__ took the Event's lock
		done._cond.acquire()
	release.set()
	if not isinstance(done, threading.Event):
		assert done.wait(5)
		# right after a waiter's acquire() got the wake lock, before it let it go
		assert done._wake.acquire(True, 1)
	joined = []
	joiner = threading.Thread(target=lambda: joined.append(multiCMD._join(thread, 5)), daemon=True)
	started = time.monotonic()
	joiner.start()
	joiner.join(10)
	# before: the worker's own done.set() blocked for good, and so did every join
	assert joined == [True] and time.monotonic() - started < 1
	assert not thread.is_alive() and done.wait(0.5)


def test_done_is_set_once_and_wakes_every_waiter():
	done = multiCMD._Done()
	assert not done.is_set() and not done.wait(0.05)
	woke = []
	waiters = [threading.Thread(target=lambda: woke.append(done.wait(5)), daemon=True) for _ in range(4)]
	for waiter in waiters:
		waiter.start()
	time.sleep(0.05)
	started = time.monotonic()
	done.set()
	done.set()
	for waiter in waiters:
		waiter.join(5)
	assert woke == [True] * 4 and time.monotonic() - started < 0.5
	assert done.is_set() and done.wait(0)


@pytest.mark.parametrize('version, may_hang', [((3, 9, 7), True), ((3, 9, 8), False), ((3, 10, 0), True), ((3, 10, 1), False), ((3, 13, 0), False)])
def test_join_may_hang_where_the_bpo_45274_fix_is_missing(version, may_hang):
	# the fix is in 3.9.8 and 3.10.1: 3.10.0 still leaves the tstate lock held
	code = ('import sys; sys.version_info = %r + ("final", 0); sys.path.insert(0, %r); import multiCMD; print(multiCMD._JOIN_MAY_HANG)'
		% (version, os.path.dirname(multiCMD.__file__)))
	out = subprocess.run([sys.executable, '-c', code], stdout=subprocess.PIPE, check=True, universal_newlines=True).stdout
	assert out.strip() == str(may_hang)


@pytest.mark.skipif(not multiCMD._JOIN_MAY_HANG, reason='the held tstate lock of bpo-45274 needs Python < 3.9.8 or 3.10.0')
def test_a_join_after_an_interrupted_one_left_the_tstate_lock_held_does_not_block():
	thread = multiCMD._Thread(time.sleep, (0.1,))
	thread.start()
	thread.done.wait(5)
	time.sleep(0.1)
	# the state a Thread.join() leaves when a Ctrl-C lands right after it took the lock
	thread._tstate_lock.acquire()
	try:
		joined = threading.Event()
		def joiner():
			multiCMD._join(thread, 0.5)
			thread.join()
			joined.set()
		threading.Thread(target=joiner, daemon=True).start()
		assert joined.wait(5)
		assert not thread.is_alive()
	finally:
		thread._tstate_lock.release()


@pytest.mark.parametrize('limit', [{}, {'max_threads': 1}], ids=['unlimited call', 'call limited to 1'])
@pytest.mark.parametrize('exc', [RuntimeError("can't start new thread"), KeyboardInterrupt()], ids=['start fails', 'Ctrl-C before it runs'])
def test_a_dispatcher_start_that_fails_or_is_interrupted_skips_its_call_and_the_next_call_runs(monkeypatch, capfd, exc, limit):
	# shown ( not quiet ): the call raises, its commands are skipped, not failed, and stay queued for the next dispatcher,
	# which drops them ( and their environments ) as it runs the next call's
	ex = AsyncExecutor(max_threads=1, quiet=False)
	_fail_nth_start(monkeypatch, ex._dispatch, 1, exc)
	try:
		with pytest.raises(type(exc)):
			ex.run_commands([['true']] * 3, env={'PATH': os.environ.get('PATH', os.defpath)}, extra_env={'MCMD_X': '1'}, **limit)
		assert not ex._dispatching and ex.runningThreads == []
		assert all(task.stop and task.thread is None and task.returncode is None for task in ex.tasks)
		ex.run_commands([['true']])
		assert ex.wait(timeout=10) == []
		assert [task.returncode for task in ex.tasks] == [None, None, None, 0]
		assert all(task._extra_env is None and task._env is None for task in ex.tasks)
		assert not ex._queue and not ex._dispatching
		assert 'cannot start its thread' not in capfd.readouterr().err
	finally:
		ex.stop(timeout=10)


@pytest.mark.parametrize('limit', [{}, {'max_threads': 1}], ids=['unlimited call', 'call limited to 1'])
def test_a_ctrl_c_once_the_dispatcher_runs_leaves_it_tracked_and_it_skips_the_call(monkeypatch, limit):
	# the Ctrl-C lands in run_commands() once the dispatcher it started runs ( every time: see _fail_nth_start ), which is
	# held at its first look: it stays tracked, so wait() waits for it, and once let go it skips the call and ends
	ex = AsyncExecutor(max_threads=1, quiet=True)
	gate = threading.Event()
	real_next = ex._next
	def held_next():
		gate.wait(10)
		return real_next()
	monkeypatch.setattr(ex, '_next', held_next)
	_fail_nth_start(monkeypatch, ex._dispatch, 1, KeyboardInterrupt(), after=True)
	try:
		with pytest.raises(KeyboardInterrupt):
			ex.run_commands([['true']] * 3, extra_env={'MCMD_X': '1'}, **limit)
		assert len(_dispatchers(ex)) == 1 and _dispatchers(ex)[0].is_alive()
		assert ex.wait(timeout=0.2) == _dispatchers(ex)
		# the call's commands were stopped by the call, not by the dispatcher once let go
		assert all(task.stop for task in ex.tasks)
	finally:
		gate.set()
		ex.stop(timeout=10)
	assert ex.runningThreads == [] and not ex._queue and not ex._dispatching
	assert [task.returncode for task in ex.tasks] == [None] * 3
	assert all(task.stop and task._extra_env is None for task in ex.tasks)


@pytest.mark.parametrize('exc', [RuntimeError("can't start new thread"), KeyboardInterrupt()], ids=['start fails', 'Ctrl-C before it runs'])
def test_a_call_another_thread_queues_while_a_dispatcher_start_fails_runs(monkeypatch, exc):
	# the main thread's run_commands() is starting its dispatcher, outside the executor's lock, when another thread queues
	# a call: that thread starts a dispatcher of its own ( nothing was claimed for the one that fails ), which runs its call
	ex = AsyncExecutor(max_threads=2, quiet=True)
	go, queued, waited, other = threading.Event(), threading.Event(), [], []
	def queue_other():
		go.wait(10)
		other.extend(ex.run_commands([['true'], ['true']]))
		queued.set()
	real_start = multiCMD._Thread.start
	def start(self):
		if getattr(self, '_target', None) == ex._dispatch and threading.current_thread() is threading.main_thread() and not go.is_set():
			go.set()
			waited.append(queued.wait(10))
			raise exc
		real_start(self)
	monkeypatch.setattr(multiCMD._Thread, 'start', start)
	thread = threading.Thread(target=queue_other, daemon=True)
	thread.start()
	try:
		with pytest.raises(type(exc)):
			ex.run_commands([['sleep', '0.3'], ['true'], ['true']])
		thread.join(10)
		assert waited == [True] and not thread.is_alive()
		assert ex.wait(timeout=10) == []
		assert [task.returncode for task in other] == [0, 0]
		assert not ex._queue and not ex._dispatching
	finally:
		go.set()
		queued.set()
		ex.stop(timeout=10)


def test_a_second_exception_while_a_failed_dispatcher_start_is_handled_leaves_the_next_call_working(monkeypatch):
	# a signal's exception lands as run_commands() handles the failed start ( in its _stop_tasks ): nothing was claimed, so
	# nothing is left set, and the next call starts a dispatcher ( 1.72 kept its claim and started nothing more )
	ex = AsyncExecutor(max_threads=1, quiet=True)
	_fail_nth_start(monkeypatch, ex._dispatch, 1)
	real_stop = multiCMD._stop_tasks
	def stop_once(tasks):
		monkeypatch.setattr(multiCMD, '_stop_tasks', real_stop)
		raise KeyboardInterrupt
	monkeypatch.setattr(multiCMD, '_stop_tasks', stop_once)
	try:
		with pytest.raises(KeyboardInterrupt):
			ex.run_command(['true'])
		later = ex.run_command(['true'])
		assert ex.wait(timeout=10) == []
		assert later.returncode == 0 and not ex._queue and not ex._dispatching
	finally:
		monkeypatch.setattr(multiCMD, '_stop_tasks', real_stop)
		ex.stop(timeout=10)


def test_a_second_dispatcher_beside_one_at_work_leaves_at_once(tmp_path):
	# two run_commands() that both find no dispatcher at work each start one ( the second is started here by hand ): the
	# second to look finds the first at work
	ex = AsyncExecutor(max_threads=2, quiet=True)
	tasks = ex.run_commands([_held(tmp_path), ['true']], max_threads=1)
	try:
		_started(tasks[0])
		assert ex._dispatching
		second = threading.Thread(target=ex._dispatch, daemon=True)
		second.start()
		second.join(2)
		assert not second.is_alive() and tasks[1].start_time is None
	finally:
		(tmp_path / 'go').touch()
		_all_exit_0(ex, 2)


def test_a_handler_that_calls_cleanup_as_run_commands_starts_the_dispatcher_returns(monkeypatch):
	# cleanup() from the thread that is in run_commands(), right before the dispatcher's start, as a signal handler on the
	# main thread would: the start is made outside the executor's lock, so cleanup() gets the lock and returns ( run in a
	# thread of its own, so a hang ends the test )
	ex = AsyncExecutor(max_threads=1, quiet=True)
	cleaned = []
	real_start = multiCMD._Thread.start
	def start(self):
		if getattr(self, '_target', None) == ex._dispatch and not cleaned:
			ex.cleanup(timeout=1)
			cleaned.append(True)
		real_start(self)
	monkeypatch.setattr(multiCMD._Thread, 'start', start)
	result = []
	caller = threading.Thread(target=lambda: result.append(ex.run_commands([['true']] * 2)), daemon=True)
	caller.start()
	caller.join(10)
	try:
		assert not caller.is_alive() and cleaned == [True]
		# cleaned up before they started: skipped
		assert [task.returncode for task in result[0]] == [None, None] and all(task.stop for task in result[0])
		# and the executor runs what comes next
		ex.run_command(['true'])
		assert ex.wait(timeout=10) == [] and ex.get_return_codes() == [0]
	finally:
		ex.stop(timeout=10)


@pytest.mark.parametrize('limit', [{}, {'max_threads': 1}], ids=['unlimited call', 'call limited to 1'])
@pytest.mark.parametrize('where', ['the dispatcher thread', 'the queue'])
def test_ctrl_c_while_run_commands_queues_or_makes_the_dispatcher(monkeypatch, where, limit):
	# a Ctrl-C while the dispatcher _Thread is made, or right after the commands are queued
	ex = AsyncExecutor(max_threads=1, quiet=True)
	armed = [True]
	if where == 'the dispatcher thread':
		real_init = multiCMD._Thread.__init__
		def init(self, target, args=(), task=None):
			if armed[0] and getattr(target, '__name__', '') == '_dispatch':
				armed[0] = False
				raise KeyboardInterrupt
			real_init(self, target, args, task)
		monkeypatch.setattr(multiCMD._Thread, '__init__', init)
	else:
		class Queue(type(ex._queue)):
			def append(self, item):
				super().append(item)
				if armed[0]:
					armed[0] = False
					raise KeyboardInterrupt
		ex._queue = Queue()
	with pytest.raises(KeyboardInterrupt):
		ex.run_commands([['true']] * 3, extra_env={'MCMD_X': '1'}, **limit)
	# before the fix _dispatching stayed True with no dispatcher: later calls only queued, wait() returned at once
	assert not ex._dispatching
	ex.run_commands([['true']])
	assert ex.wait(timeout=10) == []
	assert [task.returncode for task in ex.tasks] == [None, None, None, 0]
	assert all(task._extra_env is None for task in ex.tasks)


@pytest.mark.parametrize('limited', [False, True], ids=['unlimited call', 'call limited to 1'])
def test_a_command_thread_that_cannot_be_made_fails_and_gives_its_permit_back(monkeypatch, limited):
	# ( a call's own limit: the command that failed gives its slot back, as one that ended does )
	ex = AsyncExecutor(max_threads=1, quiet=True)
	armed = [True]
	real_init = multiCMD._Thread.__init__
	def init(self, *args, **kwargs):
		if armed[0] and getattr(args[0], '__name__', '') == '_run_executor_task':
			armed[0] = False
			raise MemoryError
		real_init(self, *args, **kwargs)
	monkeypatch.setattr(multiCMD._Thread, '__init__', init)
	try:
		tasks = ex.run_commands([['true'], ['true']], **({'max_threads': 1} if limited else {}))
		assert ex.wait(timeout=10) == []
		# with the one permit leaked the second command would wait for good
		assert [task.returncode for task in tasks] == [-1, 0]
		assert tasks[0]._finalized and 'MemoryError' in '\n'.join(tasks[0].stderr)
		ex.run_command(['true'])
		assert ex.wait(timeout=10) == []
		assert ex.tasks[-1].returncode == 0
	finally:
		ex.stop(timeout=10)


@pytest.mark.parametrize('quiet', [True, False])
def test_an_internal_error_fails_the_command_and_shows_only_when_not_quiet(monkeypatch, capfd, quiet):
	def broken(*args, **kwargs):
		raise ValueError('boom')
	monkeypatch.setattr(multiCMD, '_execute', broken)
	task = multiCMD.run_command(['true'], quiet=quiet, return_object=True)
	assert task.returncode == -1 and task._error and task._finalized and task.end_time is not None
	assert task.stderr[0] == 'boom' and any('ValueError: boom' in line for line in task.stderr)
	out, err = capfd.readouterr()
	if quiet:
		assert out == '' and err == ''
	else:
		assert "Error running command: ['true']\nboom\n" in err and 'boom' not in out


@pytest.mark.parametrize('quiet', [True, False])
def test_every_failure_message_shows_only_when_not_quiet(tmp_path, capfd, quiet):
	script = tmp_path / 'not-executable'
	script.write_text('#!/bin/sh\necho hi\n')
	tasks = run_commands([['mcmd-no-such-command-xyz'], [str(script)]], quiet=quiet, return_object=True)
	assert [task.returncode for task in tasks] == [127, 126]
	# the failure is on the task either way
	assert 'mcmd-no-such-command-xyz' in tasks[0].stderr[0] and 'Permission denied' in tasks[1].stderr[0]
	err = capfd.readouterr().err
	if quiet:
		assert err == ''
	else:
		assert 'Command path not found: mcmd-no-such-command-xyz' in err
		# through the exec wrapper ( Python < 3.11 ) the wrapper's exec is refused and it exits 126 itself: the
		# reason is the command's stderr, and multiCMD has nothing of its own to say
		assert (f'Command cannot be executed: {script}' in err) != multiCMD._uses_wrapper()


class _BrokenStderr:
	def write(self, text):
		raise BrokenPipeError(32, 'Broken pipe')

	def flush(self):
		raise BrokenPipeError(32, 'Broken pipe')


def test_a_failure_that_cannot_be_shown_is_still_recorded(monkeypatch):
	# a fire-and-forget thread that cannot start, its message on a stderr that cannot be written
	_fail_nth_start(monkeypatch, getattr(multiCMD, '__run_command'), 1)
	monkeypatch.setattr(sys, 'stderr', _BrokenStderr())
	tasks = run_commands([['true']] * 3, wait_for_return=False, return_object=True)
	multiCMD.join_threads()
	# before the fix the write error stopped the whole batch and escaped from run_commands()
	assert [task.returncode for task in tasks] == [-1, 0, 0]
	assert tasks[0]._finalized and "can't start new thread" in tasks[0].stderr[0]
	# the internal error path, and a command that is not found
	def broken(*args, **kwargs):
		raise ValueError('boom')
	monkeypatch.setattr(multiCMD, '_execute', broken)
	task = multiCMD.run_command(['true'], return_object=True)
	assert task.returncode == -1 and task._finalized and task.stderr[0] == 'boom'
	monkeypatch.undo()
	monkeypatch.setattr(sys, 'stderr', _BrokenStderr())
	assert multiCMD.run_command(['mcmd-no-such-command-xyz'], return_code_only=True) == 127


# ( os.fork() with threads running warns from 3.12: the child only calls join() and os._exit() )
@pytest.mark.filterwarnings('ignore::DeprecationWarning')
def test_a_thread_join_waits_on_its_done_flag_and_never_in_a_forked_child():
	# join() waits through _Done.wait(), and keeps only the fork check
	release = threading.Event()
	thread = multiCMD._Thread(release.wait, (10,))
	thread.start()
	try:
		started = time.monotonic()
		thread.join(0.3)
		assert thread.is_alive() and 0.25 < time.monotonic() - started < 1
		if hasattr(os, 'fork'):
			pid = os.fork()
			if pid == 0:
				# the thread does not exist here: join returns at once, without a timeout too
				began = time.monotonic()
				thread.join()
				os._exit(0 if time.monotonic() - began < 1 else 1)
			_, status = os.waitpid(pid, 0)
			assert os.WIFEXITED(status) and os.WEXITSTATUS(status) == 0
	finally:
		release.set()
	thread.join(5)
	assert not thread.is_alive() and not threading.Thread.is_alive(thread)
