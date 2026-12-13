'''
A start that meets the open-file limit ( 1.81 ): it waits until another command of multiCMD's gives descriptors back and
starts then, one waiter looking at a time ( _fd_gate ); with none to come it fails at once ( -1, never 126 ). Each case runs
real commands in a child Python under a low limit ( resource.setrlimit ), so the test process keeps its own.
'''
import json
import os
import select
import shlex
import signal
import subprocess
import sys
import time

import pytest

from conftest import PACKAGE_ROOT, pid_gone

pytestmark = pytest.mark.skipif(os.name != 'posix', reason='setrlimit and the descriptors of a start: POSIX only')

# The child's open-file limit: each running command holds 2 descriptors ( a pty's 1 ) and a start up to 9 for a moment, so
# about 25 commands run at once under it, after the child Python's own 3; 40 commands ( 80 on a pty ) cannot all fit
LIMIT = 64

_HEAD = r'''
import json, os, resource, subprocess, sys, threading, time
root, limit, args = sys.argv[1], int(sys.argv[2]), sys.argv[3:]
resource.setrlimit(resource.RLIMIT_NOFILE, (limit, resource.getrlimit(resource.RLIMIT_NOFILE)[1]))
if sys.version_info < (3, 11):
	# Popen before 3.11 keeps what its _get_handles opened before the pipe that failed ( 3.11 closes it ): closed here as
	# 3.11 does, so that what a case finds left open is multiCMD's own
	_get_handles = subprocess.Popen._get_handles
	def _closing_get_handles(self, stdin, stdout, stderr):
		try:
			return _get_handles(self, stdin, stdout, stderr)
		except OSError:
			tb = sys.exc_info()[2]
			while tb is not None and tb.tb_frame.f_code is not _get_handles.__code__:
				tb = tb.tb_next
			if tb is not None:
				names = {'p2c': stdin, 'c2p': stdout, 'err': stderr}
				fds = [tb.tb_frame.f_locals.get(name + end, -1) for name in names if names[name] == subprocess.PIPE
					for end in ('read', 'write')]
				fds.append(self.__dict__.pop('_devnull', -1))
				for fd in fds:
					if fd != -1:
						os.close(fd)
			raise
	subprocess.Popen._get_handles = _closing_get_handles
'''

_IMPORT = r'''
sys.path.insert(0, root)
import multiCMD
if sys.platform.startswith('linux'):
	# the first thread to end loads libgcc_s for glibc's pthread_exit ( Python 3.6 here ): a process with no descriptor free
	# for it then aborts, and one with a descriptor free holds it for a moment after the thread's join returned. Loaded here
	import ctypes
	try:
		ctypes.CDLL('libgcc_s.so.1')
	except OSError:
		pass

def open_fds():
	"""The open descriptors, by fstat: a listing of /proc/self/fd or /dev/fd needs one free"""
	fds = []
	for fd in range(limit):
		try:
			os.fstat(fd)
		except OSError:
			continue
		fds.append(fd)
	return fds

def hold_all_but(room):
	"""Open /dev/null until the limit, then close room of them: the ones held"""
	held = []
	try:
		while True:
			held.append(os.open(os.devnull, os.O_RDONLY))
	except OSError:
		pass
	for fd in held[len(held) - room:]:
		os.close(fd)
	return held[:len(held) - room]

# the starts that waited for descriptors
waits = []
_await_descriptors = multiCMD._await_descriptors
def _counting_await(task):
	waits.append(task)
	return _await_descriptors(task)
multiCMD._await_descriptors = _counting_await

def wait_until(condition, wait=60):
	deadline = time.monotonic() + wait
	while not condition():
		assert time.monotonic() < deadline, 'timed out'
		time.sleep(0.01)

def blocked_until(go):
	"""A command that runs until go exists. A case makes go a directory, which takes no descriptor: the commands may hold
	every one. ( A case's threads are daemons: one that fails ends its child, and the exit hook stops these )"""
	return ['sh', '-c', 'until [ -e "$1" ]; do sleep 0.05; done', 'sh', go]

def report(**fields):
	print(json.dumps(fields), flush=True)
'''


def run_child(body, *args, before='', limit=LIMIT, timeout=120):
	'''Run body in a child Python under the open-file limit; its last stdout line ( report() ), its stderr'''
	proc = subprocess.run([sys.executable, '-c', _HEAD + before + _IMPORT + body, str(PACKAGE_ROOT), str(limit)] +
		[str(arg) for arg in args], stdout=subprocess.PIPE, stderr=subprocess.PIPE, universal_newlines=True, timeout=timeout)
	assert proc.returncode == 0, proc.stderr
	return json.loads(proc.stdout.splitlines()[-1]), proc.stderr


WAITS_SAID = 'too many open files: commands wait to start'


# ---- more commands than fit, on each route

_ROUTES = r'''
go, route = args
count = 80 if route == 'pty' else 40
commands = [blocked_until(go)] * count
before = open_fds()
tasks = []
if route in ('wait', 'pty'):
	thread = threading.Thread(target=lambda: tasks.extend(multiCMD.run_commands(commands, max_threads=0, quiet=True,
		return_object=True, pty=route == 'pty')), daemon=True)
	thread.start()
elif route == 'fire-and-forget':
	tasks = multiCMD.run_commands(commands, max_threads=0, quiet=True, return_object=True, wait_for_return=False)
else:
	executor = multiCMD.AsyncExecutor(max_threads=0, quiet=True)
	tasks = executor.run_commands(commands)
# the commands that fit run until go exists, so the others meet the limit for sure
wait_until(lambda: waits)
os.mkdir(go)
if route in ('wait', 'pty'):
	thread.join()
elif route == 'fire-and-forget':
	multiCMD.join_threads()
else:
	executor.wait()
report(codes=[task.returncode for task in tasks], ptys=[task._pty for task in tasks], waited=len(waits),
	left_open=sorted(set(open_fds()) - set(before)), closed=sorted(set(before) - set(open_fds())))
'''


@pytest.mark.parametrize('route', ['wait', 'fire-and-forget', 'executor', 'pty'])
def test_more_commands_than_fit_all_run(tmp_path, route):
	# 1.80: the commands that met the limit failed at once ( -1, `Too many open files`; 126 on Python 3.11+ when it met
	# Popen's /dev/null ), and on a pty fell back to pipes with 'cannot open a pty'
	out, err = run_child(_ROUTES, tmp_path / 'go', route)
	count = 80 if route == 'pty' else 40
	assert out['codes'] == [0] * count, err
	assert out['waited'] > 0
	assert out['left_open'] == [] and out['closed'] == []
	if route == 'pty':
		assert out['ptys'] == [True] * count
	# quiet: nothing on stderr
	assert 'cannot open a pty' not in err and WAITS_SAID not in err


_CLI = r'''
import resource, sys
resource.setrlimit(resource.RLIMIT_NOFILE, (int(sys.argv[2]), resource.getrlimit(resource.RLIMIT_NOFILE)[1]))
sys.path.insert(0, sys.argv[1])
import multiCMD
sys.argv = ['mcmd'] + sys.argv[3:]
sys.exit(multiCMD.main())
'''


def start_cli(args, stdout=subprocess.PIPE):
	# ( unbuffered: what read_line_saying reads is all that has been read, so communicate() gets the rest )
	return subprocess.Popen([sys.executable, '-c', _CLI, str(PACKAGE_ROOT), str(LIMIT)] + args, stdin=subprocess.DEVNULL,
		stdout=stdout, stderr=subprocess.PIPE, bufsize=0)


def read_line_saying(stream, text, wait=60):
	'''Read stream's lines until one holds text, for up to wait seconds; the lines read'''
	lines, deadline = [], time.monotonic() + wait
	while not lines or text not in lines[-1]:
		left = deadline - time.monotonic()
		assert left > 0 and select.select([stream], [], [], left)[0], (text, lines)
		line = stream.readline().decode(errors='replace')
		assert line, ('ended before', text, lines)
		lines.append(line)
	return lines


def test_mcmd_m_0_runs_more_commands_than_fit_and_says_once_that_they_wait(tmp_path):
	go = tmp_path / 'go'
	command = 'sh -c ' + shlex.quote(f'until [ -e {go} ]; do sleep 0.05; done')
	proc = start_cli(['-m', '0'] + [command] * 40)
	try:
		said = read_line_saying(proc.stderr, WAITS_SAID)
		go.touch()
		out, err = proc.communicate(timeout=60)
	finally:
		go.touch()
		if proc.poll() is None:
			proc.kill()
			proc.communicate()
	stderr = ''.join(said) + err.decode(errors='replace')
	assert proc.returncode == 0, stderr
	assert out.decode().rstrip().endswith('40 commands: all succeeded')
	assert stderr == 'mcmd: too many open files: commands wait to start until others end (raise ulimit -n to run more at once)\n'


# ---- the program holds every descriptor, or nearly: a start that finds none fails at once

_ROOMS = r'''
launcher, pty = args[0], args[1] == 'pty'
multiCMD._HAS_PROCESS_GROUP = launcher == 'native'
import shutil
results = []
# room for nothing, for part of a start ( the pty, the hand-over pipe, /dev/null, the output pipes, Popen's error pipe ),
# and for a whole one
for room in range(0, 13):
	for command in (['true'], [shutil.which('true')]):
		held = hold_all_but(room)
		before = open_fds()
		start = time.monotonic()
		task = multiCMD.run_command(command, quiet=True, return_object=True, pty=pty)
		took = time.monotonic() - start
		after = open_fds()
		for fd in held:
			os.close(fd)
		results.append([room, command[0], task.returncode, (task.stderr or [''])[0], task._pty, took, after == before])
report(results=results)
'''


@pytest.mark.parametrize('pty', ['pipes', 'pty'])
@pytest.mark.parametrize('launcher', ['native', 'wrapper'])
def test_a_start_that_finds_no_descriptor_and_nothing_to_wait_for_fails_at_once(launcher, pty):
	if launcher == 'native' and sys.version_info < (3, 11):
		pytest.skip('Popen(process_group=) needs Python 3.11+')
	# a serial run, on the main thread, with no other command of multiCMD's: nothing would give a descriptor back
	out, err = run_child(_ROOMS, launcher, pty)
	for room, command, code, first_line, on_pty, took, unchanged in out['results']:
		case = (room, command, code, first_line)
		# 1.80: 126, 'Command cannot be executed', with no descriptor for Popen's /dev/null on Python 3.11+ ( and a later
		# PATH directory's file of that name tried meanwhile )
		assert code in (0, -1), case
		if code == -1:
			assert 'Too many open files' in first_line, case
		elif pty == 'pty':
			# 1.80 fell back to pipes once a pty could not be opened for lack of descriptors
			assert on_pty, case
		# 0.01 s measured; a second is a wide allowance for a loaded host, against a wait of any length
		assert took < 1, case
		assert unchanged, case
	codes = {room: code for room, _, code, _, _, _, _ in out['results']}
	# room for nothing fails; room for a whole start, the wrapper's and a pty's included, runs
	assert codes[0] == -1 and codes[12] == 0
	assert 'cannot open a pty' not in err and WAITS_SAID not in err


_ALL_HELD = r'''
hold_all_but(0)
start = time.monotonic()
tasks = multiCMD.run_commands([['true']] * 3, max_threads=0, quiet=True, return_object=True)
report(codes=[task.returncode for task in tasks], lines=[task.stderr[0] for task in tasks], took=time.monotonic() - start)
'''


def test_commands_on_threads_fail_at_once_when_the_program_holds_every_descriptor():
	out, _ = run_child(_ALL_HELD)
	assert out['codes'] == [-1] * 3
	assert all('Too many open files' in line for line in out['lines'])
	# 0.01 s measured; a second is a wide allowance for a loaded host
	assert out['took'] < 1


_LOOK = r'''
results = []
for wrapper in (False, True):
	multiCMD._HAS_PROCESS_GROUP = not wrapper
	for room in range(0, 14):
		held = hold_all_but(room)
		before = open_fds()
		free = multiCMD._descriptors_free()
		after = open_fds()
		for fd in held:
			os.close(fd)
		results.append([wrapper, room, free, after == before])
report(results=results, pipes=multiCMD._START_PIPES)
'''


def test_a_look_for_free_descriptors_closes_what_it_opened_wherever_it_fails():
	out, _ = run_child(_LOOK)
	for wrapper, room, free, unchanged in out['results']:
		# as many as one start opens at once: 4 pipes, and the exec wrapper's hand-over pipe
		assert free == (room >= 2 * (out['pipes'] + wrapper)), (wrapper, room, free)
		assert unchanged, (wrapper, room)


# ---- a start that meets the limit once, while others start

_ONCE = r'''
import errno
spawn = multiCMD._spawn
met = []
def spawn_meeting_the_limit(argv, *more, **kwargs):
	# every second command's first start meets the limit, as Popen meets it: a fault put in here, as the kernel's EMFILE
	# cannot be had on cue while the other commands give descriptors back ( holding every free one let some starts through )
	index = int(argv[-1])
	if index % 2 and index not in met:
		met.append(index)
		raise OSError(errno.EMFILE, os.strerror(errno.EMFILE))
	return spawn(argv, *more, **kwargs)
multiCMD._spawn = spawn_meeting_the_limit
before = open_fds()
commands = [['sh', '-c', 'sleep 0.3', 'sh', str(i)] for i in range(20)]
tasks = multiCMD.run_commands(commands, max_threads=0, quiet=True, return_object=True)
report(codes=[task.returncode for task in tasks], met=sorted(met), waited=len(set(waits)), waiting=[task.command[-1] for task in waits],
	left_open=sorted(set(open_fds()) - set(before)))
'''


def test_a_start_that_meets_the_limit_once_while_others_start_waits_and_runs():
	out, _ = run_child(_ONCE)
	# 1.80: those ten failed, and starts on other threads meanwhile ( 126 on Python 3.11+, from Popen's /dev/null; -1 before )
	assert out['codes'] == [0] * 20
	assert out['met'] == list(range(1, 20, 2))
	assert set(range(1, 20, 2)) <= {int(index) for index in out['waiting']}
	assert out['left_open'] == []


# ---- a wait behind running commands

_BEHIND = r'''
class RecordingGate:
	"""multiCMD's gate, recording which threads take it"""
	def __init__(self):
		self.lock = threading.Lock()
		self.main = self.others = 0
	def acquire(self, blocking=True, timeout=-1):
		if threading.current_thread() is threading.main_thread():
			self.main += 1
		else:
			self.others += 1
		return self.lock.acquire(blocking, timeout)
	def release(self):
		self.lock.release()
	def locked(self):
		return self.lock.locked()
gate = multiCMD._fd_gate = RecordingGate()
# five commands give back 10 descriptors as they end: room for a look ( 8, or 10 with the exec wrapper )
first = multiCMD.run_commands([['sleep', '1.5']] * 5, max_threads=0, quiet=True, return_object=True, wait_for_return=False)
wait_until(lambda: all(task.start_time for task in first))
held = hold_all_but(1)
# on a thread it meets the limit and holds the gate as it waits; the main thread's serial start then waits beside it
behind = multiCMD.run_commands([['true']], quiet=True, return_object=True, wait_for_return=False)[0]
wait_until(lambda: gate.locked())
serial = multiCMD.run_command(['true'], quiet=True, return_object=True)
multiCMD.join_threads()
for fd in held:
	os.close(fd)
report(first=[[task.returncode, task.start_time, task.end_time] for task in first], behind=[behind.returncode, behind.start_time],
	serial=[serial.returncode, serial.start_time], main=gate.main, others=gate.others, waited=len(waits))
'''


@pytest.mark.slow
def test_a_start_waits_behind_running_commands_and_the_main_thread_takes_no_gate():
	out, _ = run_child(_BEHIND)
	assert [code for code, _, _ in out['first']] == [0] * 5
	began, ended = min(start for _, start, _ in out['first']), max(end for _, _, end in out['first'])
	# 1.80: both -1 at once
	for code, start in (out['behind'], out['serial']):
		assert code == 0
		# started only once a running command's 1.5 s sleep was over ( 0.1 s for the moment between its exec and its
		# start_time ), and soon after the last one ended ( a step is 2.5 ms at that age; a second is a wide allowance )
		assert began + 1.4 <= start < ended + 1
	# ( a start whose look found room waits again when a start on another thread took that room first )
	assert out['waited'] >= 2
	# the main thread looks for itself: a Ctrl-C there could leave a lock held
	assert out['main'] == 0 and out['others'] >= 1


# ---- what ends a wait: a stop, the exit hook, the inactivity timeout, a reader that quit

_STOP = r'''
first = multiCMD.run_commands([['sleep', '30']] * 5, max_threads=0, quiet=True, return_object=True, wait_for_return=False)
wait_until(lambda: all(task.start_time for task in first))
held = hold_all_but(1)
looking = multiCMD.run_commands([['true']], quiet=True, return_object=True, wait_for_return=False)[0]
wait_until(lambda: multiCMD._fd_gate.locked())
queued = multiCMD.run_commands([['true']], quiet=True, return_object=True, wait_for_return=False)[0]
wait_until(lambda: len(waits) == 2)
took = []
for task in (queued, looking):
	asked = time.monotonic()
	task.stop = True
	task.thread.join(10)
	took.append(time.monotonic() - asked)
gate_free = not multiCMD._fd_gate.locked()
for task in first:
	task.stop = True
multiCMD.join_threads(timeout=10)
for fd in held:
	os.close(fd)
report(stopped=[[task.returncode, task.start_time, task.is_alive()] for task in (queued, looking)], took=took,
	gate_free=gate_free, first=[task.returncode for task in first])
'''


def test_a_stop_ends_a_wait_for_descriptors_and_the_task_stays_unfinished():
	out, _ = run_child(_STOP)
	# the one queued behind the gate and the one that holds it: skipped as a stopped queued command is
	assert out['stopped'] == [[None, None, False]] * 2
	# found at the next step: 0.1 s on the gate, 1.6 ms for the one that looks; a second is a wide allowance
	assert all(took < 1 for took in out['took']), out['took']
	assert out['gate_free']
	assert None not in out['first']


_EXIT_BEFORE = r'''
import atexit
def after_the_exit_hook():
	# registered before multiCMD, so it runs after multiCMD's exit hook
	multiCMD.join_threads(timeout=10)
	report(waiting=[[task.returncode, task.start_time, any('the interpreter is exiting' in line for line in task.stderr)]
		for task in waiting], first=[task.returncode for task in first], ended=time.monotonic() - ending)
atexit.register(after_the_exit_hook)
'''

_EXIT = r'''
pids = args[0]
first = multiCMD.run_commands([['sh', '-c', 'echo $$ >> "$1"; exec sleep 30', 'sh', pids]] * 5, max_threads=0, quiet=True,
	return_object=True, wait_for_return=False)
def written():
	with open(pids) as f:
		return len(f.read().split())
wait_until(lambda: os.path.exists(pids) and written() == 5)
held = hold_all_but(1)
waiting = multiCMD.run_commands([['true']] * 2, max_threads=0, quiet=True, return_object=True, wait_for_return=False)
wait_until(lambda: len(waits) == 2)
ending = time.monotonic()
'''


def test_the_exit_hook_ends_a_wait_for_descriptors(tmp_path):
	pids = tmp_path / 'pids'
	out, _ = run_child(_EXIT, pids, before=_EXIT_BEFORE)
	# never started: they fail with the hook's reason, as a start the hook keeps from running does
	assert out['waiting'] == [[-1, None, True]] * 2
	assert None not in out['first']
	# the hook's kill and the waits' next steps ( 0.1 s ); a few seconds are a wide allowance
	assert out['ended'] < 5
	started = [int(pid) for pid in pids.read_text().split()]
	assert len(started) == 5 and all(pid_gone(pid) for pid in started)


_TIMEOUT = r'''
go = args[0]
before = open_fds()
# each prints until go exists, then goes silent: an inactivity timeout of 1 s ends it a second later
command = ['sh', '-c', 'until [ -e "$1" ]; do echo .; sleep 0.05; done; exec sleep 600', 'sh', go]
tasks = []
thread = threading.Thread(target=lambda: tasks.extend(multiCMD.run_commands([command] * 40, max_threads=0, quiet=True,
	return_object=True, timeout=1)), daemon=True)
thread.start()
wait_until(lambda: waits)
os.mkdir(go)
silent = time.time()
thread.join()
report(codes=[task.returncode for task in tasks], waiters=[task.end_time - task.start_time for task in tasks
	if task.start_time > silent], waited=len(waits), left_open=sorted(set(open_fds()) - set(before)))
'''


@pytest.mark.slow
def test_an_inactivity_timeout_counts_from_the_commands_own_start_not_from_its_wait(tmp_path):
	out, _ = run_child(_TIMEOUT, tmp_path / 'go')
	# 1.80: the ones that met the limit failed, -1
	assert out['codes'] == [124] * 40
	assert out['waited'] > 0 and out['waiters']
	# the ones that waited for descriptors started once the first ones had timed out, and each ran its own second of
	# silence from its own start, not from the call's ( 0.99: a wall-clock start_time against the monotonic clock of the
	# timeout; the kill and the reap add milliseconds, 2 s is a wide allowance )
	assert all(0.99 <= ran < 3 for ran in out['waiters']), out['waiters']
	assert out['left_open'] == []


@pytest.mark.slow
def test_a_reader_that_quits_ends_the_waits_and_mcmd_by_sigpipe(tmp_path):
	commands = ['sh -c ' + shlex.quote(f'echo $$ > {tmp_path}/pid{i}; exec sleep 30') for i in range(40)]
	read_end, write_end = os.pipe()
	try:
		proc = start_cli(['-m', '0'] + commands, stdout=write_end)
	finally:
		os.close(write_end)
	reader = os.fdopen(read_end, 'rb')
	try:
		said = read_line_saying(proc.stderr, WAITS_SAID)
		closed = time.monotonic()
		reader.close()
		_, err = proc.communicate(timeout=30)
		took = time.monotonic() - closed
	finally:
		reader.close()
		if proc.poll() is None:
			proc.kill()
			proc.communicate()
	pids = [int(path.read_text()) for path in tmp_path.glob('pid*') if path.read_text().strip()]
	assert proc.returncode == -signal.SIGPIPE
	assert ''.join(said) + err.decode(errors='replace') == ('mcmd: too many open files: commands wait to start until others '
		'end (raise ulimit -n to run more at once)\n')
	# the stop takes about 10 ms ( SIGINT ends sleep ) and the waits look at their next step; 6 s as for a run that waits
	# for no descriptor ( tests/test_cli_closed_stdout.py )
	assert took < 6
	# the ones that waited never started
	assert 0 < len(pids) < 40 and all(pid_gone(pid) for pid in pids)


# ---- a fork

_FORK = r'''
import warnings
warnings.simplefilter('ignore', DeprecationWarning)
first = multiCMD.run_commands([['sleep', '30']] * 5, max_threads=0, quiet=True, return_object=True, wait_for_return=False)
wait_until(lambda: all(task.start_time for task in first))
held = hold_all_but(1)
waiting = multiCMD.run_commands([['true']], quiet=True, return_object=True, wait_for_return=False)[0]
wait_until(lambda: multiCMD._fd_gate.locked())
pid = os.fork()
if pid == 0:
	# the parent's start holds its gate and its commands are inside _execute: the child has neither
	fresh = not multiCMD._fd_gate.locked() and not multiCMD._executing and not multiCMD._starting
	for fd in held:
		os.close(fd)
	codes = multiCMD.run_commands([['true']] * 2, max_threads=0, quiet=True, return_code_only=True)
	os._exit(0 if fresh and codes == [0, 0] else 1)
_, status = os.waitpid(pid, 0)
still = multiCMD._fd_gate.locked() and waiting.is_alive()
waiting.stop = True
for task in first:
	task.stop = True
multiCMD.join_threads(timeout=10)
report(child=status, still=still)
'''


@pytest.mark.skipif(not hasattr(os, 'fork'), reason='needs os.fork')
def test_a_forked_child_forgets_the_parents_wait_for_descriptors():
	out, _ = run_child(_FORK)
	assert out['child'] == 0
	# the parent's wait goes on
	assert out['still']


# ---- the line on stderr

_SAID = r'''
def batch(quiet, number):
	go = args[0] + str(number)
	del waits[:]
	sys.stderr.write('batch %d\n' % number)
	sys.stderr.flush()
	thread = threading.Thread(target=multiCMD.run_commands, args=([blocked_until(go)] * 40,), kwargs={'max_threads': 0,
		'quiet': quiet}, daemon=True)
	thread.start()
	wait_until(lambda: waits)
	os.mkdir(go)
	thread.join()
batch(True, 1)
batch(False, 2)
batch(False, 3)
report()
'''


def test_the_first_wait_of_a_call_that_is_not_quiet_says_so_once(tmp_path):
	_, err = run_child(_SAID, tmp_path / 'go')
	assert err.splitlines() == ['batch 1', 'batch 2', 'multiCMD: too many open files: commands wait to start until others '
		'end (raise ulimit -n to run more at once)', 'batch 3']


_TWICE = r'''
import errno
spawn = multiCMD._spawn
met = []
def spawn_meeting_the_limit_twice(argv, *more, **kwargs):
	# its first two starts meet the limit, as Popen meets it ( a fault put in here ), while another command runs
	if argv[-1] == 'twice' and len(met) < 2:
		met.append(argv)
		raise OSError(errno.EMFILE, os.strerror(errno.EMFILE))
	return spawn(argv, *more, **kwargs)
multiCMD._spawn = spawn_meeting_the_limit_twice
tasks = multiCMD.run_commands([['sleep', '0.5'], ['sh', '-c', 'true', 'twice']], max_threads=0, quiet=False, return_object=True)
report(codes=[task.returncode for task in tasks], waited=len(waits))
'''


def test_a_start_that_waits_twice_says_so_once():
	# ( 1.81's build said it again: it asked whether the line was its own by its task, which waited again )
	out, err = run_child(_TWICE)
	assert out['codes'] == [0, 0] and out['waited'] == 2
	assert err == 'multiCMD: too many open files: commands wait to start until others end (raise ulimit -n to run more at once)\n'
