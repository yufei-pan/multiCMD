'''
A start that meets the open-file limit ( 1.81 ): it waits until another command of multiCMD's gives descriptors back and
starts then, one waiter looking at a time ( _fd_gate ); with none to come it fails at once ( -1, never 126 ). Each case runs
real commands in a child Python under a low limit ( resource.setrlimit ), so the test process keeps its own.
'''
import errno
import json
import os
import select
import shlex
import signal
import subprocess
import sys
import time

import pytest

import multiCMD
from conftest import PACKAGE_ROOT, pid_gone

pytestmark = pytest.mark.skipif(os.name != 'posix', reason='setrlimit and the descriptors of a start: POSIX only')


def _glibc():
	try:
		return os.confstr('CS_GNU_LIBC_VERSION').startswith('glibc')
	except (AttributeError, OSError, ValueError):
		return False


# Where glibc needs libgcc_s.so.1 loaded ahead ( Python before 3.14 ) and multiCMD could not load it ( a Python built without
# _ctypes ), no start waits for descriptors: one that meets the limit fails at once, as in 1.80 ( see multiCMD's top ). The
# tests of the wait skip there; test_without_the_load_no_start_waits_for_descriptors runs its own case
needs_wait = pytest.mark.skipif(not multiCMD._STARTS_MAY_WAIT, reason='libgcc_s.so.1 cannot be loaded ahead here: no start waits')
# the tests of the load itself: only on glibc, and not on Python 3.14, where multiCMD loads nothing ahead ( its threads did not
# abort when it was tried )
on_glibc = pytest.mark.skipif(not _glibc(), reason='no glibc: no libgcc_s.so.1 is loaded for a thread')
before_3_14 = pytest.mark.skipif(sys.version_info >= (3, 14), reason='Python 3.14: multiCMD loads nothing ahead')

# The child's open-file limit: each running command holds 2 descriptors ( a pty's 1 ) and a start up to 9 for a moment, so
# about 25 commands run at once under it, after the child Python's own 3; 40 commands ( 80 on a pty ) cannot all fit
LIMIT = 64

_HEAD = r'''
import json, os, resource, subprocess, sys, threading, time
root, limit, args = sys.argv[1], int(sys.argv[2]), sys.argv[3:]
resource.setrlimit(resource.RLIMIT_NOFILE, (limit, resource.getrlimit(resource.RLIMIT_NOFILE)[1]))
if sys.version_info < (3, 11):
	# Popen before 3.11 keeps what its _get_handles opened before the pipe that failed ( 3.11 closes it ): closed here as
	# 3.11 does, so that what a case finds left open is multiCMD's own. The leak is Popen's, not multiCMD's: a start that
	# fails for good leaves at most one more of it than 1.80's did, and a run of many starts far fewer ( 3 to 4 left open
	# against 13 and 463 in 1,000 )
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
'''

_HELPERS = r'''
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
def _counting_await(task, *more):
	waits.append(task)
	return _await_descriptors(task, *more)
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


def run_child(body, *args, before='', limit=LIMIT, timeout=120, stdout=False):
	'''Run body in a child Python under the open-file limit; its last stdout line ( report() ), its stderr ( and, with stdout,
	its whole stdout as a third value )'''
	# ( 120 s: the slowest case takes about 2 s ( the file's 35 tests, 16 s, on a loaded host ): a child that hangs fails its test )
	proc = subprocess.run([sys.executable, '-c', _HEAD + before + _IMPORT + _HELPERS + body,
		str(PACKAGE_ROOT), str(limit)] + [str(arg) for arg in args], stdout=subprocess.PIPE, stderr=subprocess.PIPE,
		universal_newlines=True, timeout=timeout)
	assert proc.returncode == 0, proc.stderr
	# ( a loud call's display lines can follow the report, from a thread that ends after the program: it is the last JSON line )
	reports = [line for line in proc.stdout.splitlines() if line.startswith('{')]
	assert reports, ('the child printed no report', proc.stdout, proc.stderr)
	if stdout:
		return json.loads(reports[-1]), proc.stderr, proc.stdout
	return json.loads(reports[-1]), proc.stderr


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
# the commands that fit run until go exists, so the others meet the limit for sure. They go on a second after every command
# waits or runs, so that a start that gave up instead of waiting ( -1 ) would have done so by then
wait_until(lambda: len(set(waits) | set(multiCMD._executing.copy())) >= count)
time.sleep(1)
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


@needs_wait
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
	# quiet: neither the wait line nor the pty warning on stderr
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


@needs_wait
def test_mcmd_m_0_runs_more_commands_than_fit_and_says_once_that_they_wait(tmp_path):
	go = tmp_path / 'go'
	command = 'sh -c ' + shlex.quote(f'until [ -e {go} ]; do sleep 0.05; done')
	proc = start_cli(['-m', '0'] + [command] * 40)
	try:
		said = read_line_saying(proc.stderr, WAITS_SAID)
		# a second on, as the routes do: a start that gave up instead of waiting would have failed by then
		time.sleep(1)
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
			assert os.strerror(errno.EMFILE) in first_line, case
		elif pty == 'pty':
			# 1.80 fell back to pipes once a pty could not be opened for lack of descriptors
			assert on_pty, case
		# 0.01 s measured; a second is a wide allowance for a loaded host, against a wait of any length
		assert took < 1, case
		assert unchanged, case
	# room for nothing fails; room for a whole start, the wrapper's and a pty's included, runs: a bare name and a path alike
	assert [code for room, _, code, _, _, _, _ in out['results'] if room == 0] == [-1, -1]
	assert [code for room, _, code, _, _, _, _ in out['results'] if room == 12] == [0, 0]
	assert 'cannot open a pty' not in err and WAITS_SAID not in err


# Each of these threads ends with every descriptor taken: on Python 3.6 to 3.8, where a thread ends by pthread_exit, glibc then
# needs libgcc_s.so.1 and aborts the process unless multiCMD loaded it at import. So this passes there only with the load ( 1.80,
# which loads nothing, aborts ); a Python that cannot load it skips
_ALL_HELD = r'''
hold_all_but(0)
start = time.monotonic()
tasks = multiCMD.run_commands([['true']] * 3, max_threads=0, quiet=True, return_object=True)
report(codes=[task.returncode for task in tasks], lines=[task.stderr[0] for task in tasks], took=time.monotonic() - start)
'''


@pytest.mark.skipif(not multiCMD._STARTS_MAY_WAIT and sys.version_info < (3, 9),
	reason='a thread ends by pthread_exit here, and libgcc_s.so.1 cannot be loaded ahead: glibc aborts the process, as for 1.80')
def test_commands_on_threads_fail_at_once_when_the_program_holds_every_descriptor():
	out, _ = run_child(_ALL_HELD)
	assert out['codes'] == [-1] * 3
	assert all(os.strerror(errno.EMFILE) in line for line in out['lines'])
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
report(results=results)
'''


def test_a_look_for_free_descriptors_closes_what_it_opened_wherever_it_fails():
	out, _ = run_child(_LOOK)
	for wrapper, room, free, unchanged in out['results']:
		# A start holds 7 descriptors at most ( Popen's /dev/null, its two output pipes and its error pipe ) and the exec
		# wrapper's hand-over pipe 2 more: the look wants one descriptor more than that, 8 and 10. Literals, so that a wrong
		# _START_PIPES fails here and not only as a livelock of the starts under _ROOMS
		assert free == (room >= (10 if wrapper else 8)), (wrapper, room, free)
		assert unchanged, (wrapper, room)


def test_a_look_for_free_descriptors_lets_a_handler_exception_through(monkeypatch):
	# TimeoutError, the program's own timeout say, is an OSError: it is not a lack of descriptors
	def pipe():
		raise TimeoutError('the program own timeout')
	monkeypatch.setattr(os, 'pipe', pipe)
	with pytest.raises(TimeoutError):
		multiCMD._descriptors_free()


@pytest.mark.parametrize('error', [errno.EMFILE, errno.ENFILE])
def test_a_look_for_free_descriptors_finds_none_in_either_table(monkeypatch, error):
	def pipe():
		raise OSError(error, os.strerror(error))
	monkeypatch.setattr(os, 'pipe', pipe)
	assert not multiCMD._descriptors_free()


_HANDOVER = r'''
# the exec wrapper's hand-over pipe, where the program has closed 0, 1 and 2: the pipe's ends are numbered from 0, and the
# read end is moved up past 2 by a dup each, which meets the limit with only those three free
sys.stdout, sys.stderr = os.fdopen(os.dup(1), 'w'), os.fdopen(os.dup(2), 'w')
held = hold_all_but(0)
for fd in (0, 1, 2):
	os.close(fd)
before = open_fds()
try:
	multiCMD._handover_pipe()
except OSError as e:
	error = e.errno
else:
	error = None
report(error=error, left_open=sorted(set(open_fds()) - set(before)))
'''


def test_the_handover_pipe_leaves_nothing_open_when_it_meets_the_limit():
	out, _ = run_child(_HANDOVER)
	assert out['error'] == errno.EMFILE
	# 1.80: its two ends, and the ones it moved on from, stayed open
	assert out['left_open'] == []


_ENFILE = r'''
import errno
pty = args[0] == 'pty'
def the_system_table_is_full(*more, **kwargs):
	raise OSError(errno.ENFILE, os.strerror(errno.ENFILE))
os.pipe = os.openpty = the_system_table_is_full
start = time.monotonic()
task = multiCMD.run_command(['true'], quiet=False, return_object=True, pty=pty)
report(code=task.returncode, first=task.stderr[0], waited=len(waits), took=time.monotonic() - start)
'''


@pytest.mark.parametrize('pty', ['pipes', 'pty'])
def test_a_start_that_meets_the_systems_limit_fails_at_once_without_waiting(pty):
	# no wait can give back what other programs hold: -1 for the system's table as for the process's with nothing to wait for.
	# ( On a pty the failed look for room could not tell the two apart, and the start waited; 1.81's build )
	out, err = run_child(_ENFILE, pty)
	assert out['code'] == -1 and '[Errno 23]' in out['first']
	assert out['waited'] == 0
	# 0.01 s measured; a second is a wide allowance for a loaded host, against a wait of any length
	assert out['took'] < 1
	assert WAITS_SAID not in err


_FAILS_AT_ONCE = r'''
go = args[0]
sys.stderr.write('before\n')
sys.stderr.flush()
held = hold_all_but(0)
# nothing of multiCMD's runs: the start fails at once, -1
task = multiCMD.run_command(['true'], quiet=False, return_object=True)
for fd in held:
	os.close(fd)
codes = [task.returncode, len(waits)]
sys.stderr.write('after\n')
sys.stderr.flush()
thread = threading.Thread(target=multiCMD.run_commands, args=([blocked_until(go)] * 40,), kwargs={'max_threads': 0,
	'quiet': False}, daemon=True)
thread.start()
wait_until(lambda: len(waits) > 1)
os.mkdir(go)
thread.join()
report(first=codes)
'''


@needs_wait
def test_a_start_that_fails_at_once_does_not_say_that_commands_wait(tmp_path):
	out, err = run_child(_FAILS_AT_ONCE, tmp_path / 'go')
	# -1, after the one look ( the 1 ): it found nothing running to wait for and returned at once
	assert out['first'] == [-1, 1]
	said, later = err.split('after\n')
	# not before a start that waits for nothing ( 1.81's build said it, and the later wait that is real then said nothing )
	assert WAITS_SAID not in said
	assert later.count(WAITS_SAID) == 1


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


@needs_wait
def test_a_start_that_meets_the_limit_once_waits_and_runs():
	out, _ = run_child(_ONCE)
	# 1.80: those ten failed ( -1 )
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


@needs_wait
@pytest.mark.slow
def test_a_start_waits_behind_running_commands_and_the_main_thread_takes_no_gate():
	out, _ = run_child(_BEHIND)
	assert [code for code, _, _ in out['first']] == [0] * 5
	began, ended = min(start for _, start, _ in out['first']), max(end for _, _, end in out['first'])
	# 1.80: both -1 at once
	for code, start in (out['behind'], out['serial']):
		assert code == 0
		# started only once a running command's 1.5 s sleep was over ( its start_time follows its exec by a few ms, and a
		# loaded host may stretch that: 1 s still separates a wait from none ), and soon after the last one ended ( a step is
		# 2.5 ms at that age; a second is a wide allowance )
		assert began + 1.0 <= start < ended + 1
	# both starts waited ( one that looks again when a start on another thread took its room first waits once more: not pinned )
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


@needs_wait
@pytest.mark.parametrize('step', [None, 30], ids=['as shipped', 'a step of 30 s'])
def test_a_stop_ends_a_wait_for_descriptors_and_the_task_stays_unfinished(step):
	# with a step of 30 s ( _WATCH_STEP, the longest a look waits ): the one in line is woken by its stop, not found at a
	# step ( 1.81 found it only at its next 0.1 s step on the gate, here 30 s on ), and the one that looks takes the steps of
	# its age, a few ms
	body = _STOP if step is None else 'multiCMD._WATCH_STEP = %r\n' % step + _STOP
	out, _ = run_child(body)
	# the one queued behind the gate and the one that holds it: skipped as a stopped queued command is
	assert out['stopped'] == [[None, None, False]] * 2
	# woken by the stop, the one in line; found at its next step, 1.6 ms, the one that looks; a second is a wide allowance
	assert all(took < 1 for took in out['took']), out['took']
	assert out['gate_free']
	assert None not in out['first']


# The starts in line behind the one that looks wake for nothing but their turn and their stop ( 1.81: every 0.1 s, about
# 20 to 35 ms of CPU a second with 500 waiting ). A gate that counts each thread's tries at it stands in for multiCMD's own gate.
_IN_LINE = r'''
class CountingGate:
	"""multiCMD's gate, counting each thread's tries at it"""
	def __init__(self):
		self.lock = threading.Lock()
		self.tries = {}
	def acquire(self, blocking=True, timeout=-1):
		ident = threading.get_ident()
		self.tries[ident] = self.tries.get(ident, 0) + 1
		return self.lock.acquire(blocking, timeout)
	def release(self):
		self.lock.release()
	def locked(self):
		return self.lock.locked()
gate = multiCMD._fd_gate = CountingGate()
def switches(thread):
	"""How often the thread has blocked ( Linux: voluntary context switches ), None where that cannot be read"""
	try:
		with open('/proc/self/task/%d/status' % thread.native_id) as f:
			for line in f:
				if line.startswith('voluntary_ctxt_switches:'):
					return int(line.split()[1])
	except (AttributeError, OSError):
		return None
first = multiCMD.run_commands([['sleep', '30']] * 5, max_threads=0, quiet=True, return_object=True, wait_for_return=False)
wait_until(lambda: all(task.start_time for task in first))
held = hold_all_but(1)
looking = multiCMD.run_commands([['true']], quiet=True, return_object=True, wait_for_return=False)[0]
wait_until(lambda: gate.locked())
queued = multiCMD.run_commands([['true']], quiet=True, return_object=True, wait_for_return=False)[0]
wait_until(lambda: len(waits) == 2 and queued.thread.ident in gate.tries)
# ( it tried the gate, and goes on to wait for its turn within microseconds )
time.sleep(0.1)
tries, blocked = gate.tries[queued.thread.ident], switches(queued.thread)
# ( 1 s: ten of 1.81's 0.1 s steps )
time.sleep(1)
tries, blocked = gate.tries[queued.thread.ident] - tries, None if blocked is None else switches(queued.thread) - blocked
alive = queued.is_alive()
for task in [queued, looking] + first:
	task.stop = True
multiCMD.join_threads(timeout=10)
for fd in held:
	os.close(fd)
report(tries=tries, blocked=blocked, alive=alive, queued=[queued.returncode, queued.start_time])
'''


@needs_wait
def test_a_start_in_line_for_the_gate_wakes_for_nothing_while_it_waits():
	out, _ = run_child(_IN_LINE)
	assert out['alive'] and out['queued'] == [None, None]
	# 1.81: 10 tries in the second, one per step of 0.1 s
	assert out['tries'] == 0
	if out['blocked'] is not None:
		# the thread's own wake-ups ( Linux, Python 3.8+: its native id ). 1.81's were about 10 in the second; under 5 no
		# step of 0.1 s can give, and the rest leaves room for a wake the kernel makes of its own
		assert out['blocked'] < 5, out['blocked']


# A call whose shown command goes on printing once stdout's reader is gone stops ( _unread ): its start in line behind the gate
# looks at once. The main thread takes the gate here, so only that stop can end the start's wait; with a step of 30 s, 1.81
# found it only at its next step on the gate, 30 s on. Of the call's commands the printer and a blocker start first
# ( max_threads=2 ); the blocker ends once the main thread has taken the gate ( go exists then, no clock in it ), and the third
# starts, finds the gate held and queues
_UNREAD = r'''
multiCMD._WATCH_STEP = 30
read, write = os.pipe()
sys.stdout = os.fdopen(write, 'w')
tasks = multiCMD.run_commands([['sh', '-c', 'while :; do echo x; sleep 0.01; done'], blocked_until(args[0]), ['true']],
	max_threads=2, quiet=False, return_object=True, wait_for_return=False)
wait_until(lambda: tasks[0].start_time and tasks[1].start_time)
multiCMD._fd_gate.acquire()
os.mkdir(args[0])
wait_until(lambda: waits)
# the reader quits: the printer's next lines are lost, and a second on they stop its call
os.close(read)
wait_until(lambda: tasks[0]._unread)
stopped = time.monotonic()
tasks[2].thread.join(10)
took = time.monotonic() - stopped
multiCMD._fd_gate.release()
multiCMD.join_threads(timeout=10)
sys.stdout = sys.__stdout__
report(took=took, queued=[tasks[2].returncode, tasks[2].start_time], printer=tasks[0].returncode, waited=len(waits))
'''


@needs_wait
def test_a_call_that_stops_for_a_reader_gone_ends_its_starts_in_line_at_once(tmp_path):
	out, err = run_child(_UNREAD, tmp_path / 'go')
	assert out['waited'] == 1
	# skipped as a stopped queued command is; the printer was stopped
	assert out['queued'] == [None, None] and out['printer'] is not None
	# woken at the stop: milliseconds; a second is a wide allowance, and 1.81 took the 10 s the join allows
	assert out['took'] < 1, out['took']


_EXIT_BEFORE = r'''
import atexit
def after_the_exit_hook():
	# registered before multiCMD, so it runs after multiCMD's exit hook
	multiCMD.join_threads(timeout=10)
	report(waiting=[[task.returncode, task.start_time, any('the interpreter is exiting' in line for line in task.stderr)]
		for task in waiting], first=[task.returncode for task in first], ended=time.monotonic() - ending,
		ends=[task.end_time - exit_began for task in waiting])
atexit.register(after_the_exit_hook)
'''

# The commands ignore SIGTERM, so that the room the waits look for comes only with the hook's SIGKILL, a second on: what
# ends the waits sooner, and fails the starts, is the hook's own mark ( _cut_by_exit )
_EXIT = r'''
pids = args[0]
# loud: the five commands that run, and the two starts that wait, are shown
quiet = args[1:] != ['loud']
first = multiCMD.run_commands([['sh', '-c', 'trap "" TERM; echo $$ >> "$1"; while :; do sleep 0.05; done', 'sh', pids]] * 5,
	max_threads=0, quiet=quiet, return_object=True, wait_for_return=False)
def written():
	with open(pids) as f:
		return len(f.read().split())
wait_until(lambda: os.path.exists(pids) and written() == 5)
held = hold_all_but(1)
waiting = multiCMD.run_commands([['true']] * 2, max_threads=0, quiet=quiet, return_object=True, wait_for_return=False)
wait_until(lambda: len(waits) == 2)
ending = time.monotonic()
exit_began = time.time()
'''


@needs_wait
def test_the_exit_hook_ends_a_wait_for_descriptors(tmp_path):
	pids = tmp_path / 'pids'
	out, _ = run_child(_EXIT, pids, before=_EXIT_BEFORE)
	# never started: they fail with the hook's reason, as a start the hook keeps from running does
	assert out['waiting'] == [[-1, None, True]] * 2
	assert None not in out['first']
	# at the waits' next step, 0.1 s on ( 0.5 s is a wide allowance ), not when the hook's SIGKILL, a second on, gave room: a wait
	# that ignores the mark ends late. ( A start that ignores it itself runs once that room comes: the outcome above says so )
	assert all(0 <= ends < 0.5 for ends in out['ends']), out['ends']
	# the hook's kill, a second and a bit; a few seconds are a wide allowance
	assert out['ended'] < 5
	started = [int(pid) for pid in pids.read_text().split()]
	assert len(started) == 5 and all(pid_gone(pid) for pid in started)


# the whole table taken and a start waiting when the program ends. A daemon thread that is back in Python once the interpreter
# finalizes ends there on Python 3.9 to 3.12, and glibc loads libgcc_s.so.1 for it ( pthread_exit ), which takes a descriptor:
# without multiCMD's own load of it at import the process aborts ( exit status 134, 'libgcc_s.so.1 must be installed for
# pthread_exit to work' ); on 3.6 to 3.8 the first thread's end does the same, with no exit. The heap makes the interpreter's
# teardown long enough for the waiting thread to wake in it. No command runs here, only its entry in _executing, which is
# what makes a start wait: the hook has nothing to kill, and returns at once. The foreign start is on a thread that
# threading did not make ( _thread's own ), which no exit hook could join
_EXIT_WAITING = r'''
mode = args[0]
heap = [{'k': [i, str(i)]} for i in range(200000)]
# a loud start writes the line that commands wait ( _say_wait ) from its own thread: the program leaves once that write is
# through. A thread still inside a write to stderr when the interpreter finalizes holds the stream's lock, and the interpreter's
# last flush then aborts the process ( _enter_buffered_busy ), on a loaded host
written = []
write_error = multiCMD._write_error
def write_error_then_note(*more, **kwargs):
	write_error(*more, **kwargs)
	written.append(True)
multiCMD._write_error = write_error_then_note
multiCMD._executing[object()] = None
held = hold_all_but(0)
if mode == 'foreign':
	import _thread
	_thread.start_new_thread(multiCMD.run_command, (['true'],), {'quiet': False})
else:
	multiCMD.run_commands([['true']], max_threads=0, quiet=(mode == 'quiet'), wait_for_return=False)
wait_until(lambda: waits and (mode == 'quiet' or written))
report(waited=len(waits))
'''


@needs_wait
@pytest.mark.parametrize('mode', ['quiet', 'loud', 'foreign'])
def test_a_start_still_waiting_when_the_interpreter_exits_does_not_abort_it(mode):
	out, _ = run_child(_EXIT_WAITING, mode)
	assert out['waited'] == 1


_MAPPED = r'''
import sys
def mapped():
	with open('/proc/self/maps') as f:
		return 'libgcc_s' in f.read()
before = mapped()
sys.path.insert(0, sys.argv[1])
import multiCMD
print(before, mapped(), multiCMD._STARTS_MAY_WAIT)
'''


@on_glibc
@before_3_14
def test_importing_multicmd_loads_libgcc_s_while_a_descriptor_is_free():
	pytest.importorskip('_ctypes')
	proc = subprocess.run([sys.executable, '-I', '-c', _MAPPED, str(PACKAGE_ROOT)], stdout=subprocess.PIPE, universal_newlines=True,
		timeout=60)
	# loaded, so starts may wait
	assert proc.stdout.split() == ['False', 'True', 'True']


# _ctypes blocked before the import, as in a Python built without it: libgcc_s.so.1 is not loaded ahead, so no start may wait for
# descriptors. The program holds every descriptor and something that would give some back is under way ( a fake entry in
# _executing, as in the exit tests ): a start that waited would wait on, and abort the process as it exits ( 1.81's build did,
# in the thread cases ). Here a start fails at once, -1, as in 1.80
_NO_LOAD = r'''
mode = args[0]
multiCMD._executing[object()] = None
held = hold_all_but(0)
begun = time.monotonic()
tasks = []
if mode == 'serial':
	# ( a start that waits is ended by the alarm, which raises into it )
	import signal
	def handler(signum, frame):
		raise TimeoutError('the start waited')
	signal.signal(signal.SIGALRM, handler)
	signal.setitimer(signal.ITIMER_REAL, 5)
	try:
		tasks.append(multiCMD.run_command(['true'], quiet=True, return_object=True))
	except TimeoutError:
		pass
	signal.setitimer(signal.ITIMER_REAL, 0)
elif mode == 'thread':
	tasks = multiCMD.run_commands([['true']] * 3, max_threads=0, quiet=True, return_object=True, wait_for_return=False)
	wait_until(lambda: all(task.returncode is not None for task in tasks), 5)
	# ( their threads end before the program does )
	multiCMD.join_threads(timeout=5)
else:
	# a thread that threading did not make
	import _thread
	_thread.start_new_thread(lambda: tasks.append(multiCMD.run_command(['true'], quiet=True, return_object=True)), ())
	wait_until(lambda: tasks, 5)
report(may_wait=multiCMD._STARTS_MAY_WAIT, codes=[task.returncode for task in tasks], lines=[task.stderr[0] for task in tasks],
	waited=len(waits), took=time.monotonic() - begun)
'''


@on_glibc
@before_3_14
@pytest.mark.parametrize('mode', ['serial', 'thread', 'foreign'])
def test_without_the_load_no_start_waits_for_descriptors(mode):
	if mode != 'serial' and sys.version_info < (3, 9):
		pytest.skip('a thread ends by pthread_exit here: with every descriptor taken glibc aborts the process, as for 1.80')
	out, _ = run_child(_NO_LOAD, mode, before="sys.modules['_ctypes'] = None\n")
	assert out['may_wait'] is False
	assert out['codes'] == [-1] * (3 if mode == 'thread' else 1), out
	assert all(os.strerror(errno.EMFILE) in line for line in out['lines'])
	assert out['waited'] == 0
	# 0.01 s measured; a second is a wide allowance for a loaded host, against a wait of any length
	assert out['took'] < 1


_NO_LOAD_NEEDED = r'''
report(may_wait=multiCMD._STARTS_MAY_WAIT)
'''


@pytest.mark.skipif(_glibc() and sys.version_info < (3, 14), reason='glibc with a Python that needs libgcc_s.so.1 loaded ahead')
def test_where_no_load_is_needed_a_missing_ctypes_changes_nothing():
	# musl and macOS have no libgcc_s.so.1 to load for a thread's end, and Python 3.14 ends threads without pthread_exit
	out, _ = run_child(_NO_LOAD_NEEDED, before="sys.modules['_ctypes'] = None\n")
	assert out['may_wait'] is True


@needs_wait
def test_a_start_the_exit_cut_is_recorded_and_not_shown(tmp_path):
	# a daemon thread that writes to stderr or stdout as the interpreter finalizes is frozen holding the stream's lock, and the
	# interpreter's last flush aborts ( _enter_buffered_busy ): so nothing is shown of a command once the exit cut it, neither
	# the failure line nor the line that says it exited ( the two starts it cut and the five commands it killed )
	pids = tmp_path / 'pids'
	out, err, text = run_child(_EXIT, pids, 'loud', before=_EXIT_BEFORE, stdout=True)
	assert out['waiting'] == [[-1, None, True]] * 2
	assert 'the interpreter is exiting' not in err and 'Error running command' not in err
	# ( the five commands that run are shown: the check is not met for want of output )
	assert text.count('Running command:') >= 5
	assert 'Process exited' not in text


@pytest.mark.parametrize('exiting', [False, True])
def test_a_command_that_cannot_run_is_not_shown_once_the_exit_cut_it(monkeypatch, capfd, exiting):
	# the hook began just after the start's check: the failure is recorded as ever, and shown only when the exit has not begun
	# ( the False case shows the line is there to be left out )
	monkeypatch.setattr(multiCMD, '_exiting', False)
	spawn = multiCMD._spawn
	def spawn_after_the_exit_began(*args, **kwargs):
		multiCMD._exiting = exiting
		return spawn(*args, **kwargs)
	monkeypatch.setattr(multiCMD, '_spawn', spawn_after_the_exit_began)
	tasks = multiCMD.run_commands([['no-such-command-for-this-test']], quiet=False, return_object=True,
		wait_for_return=False)
	multiCMD.join_threads(timeout=10)
	assert [task.returncode for task in tasks] == [127]
	assert 'No such file' in tasks[0].stderr[0]
	assert ('Command path not found' in capfd.readouterr().err) == (not exiting)


@pytest.mark.parametrize('exiting', [False, True])
def test_the_pty_warning_is_not_written_for_a_command_the_exit_cut(monkeypatch, capfd, exiting):
	# the warning is a process's one, and is still to be said when it was left out
	monkeypatch.setattr(multiCMD, '_exiting', False)
	monkeypatch.setattr(multiCMD, '_PTY_WARNED', False)
	def no_pty():
		multiCMD._exiting = exiting
		raise OSError('out of ptys')
	monkeypatch.setattr(os, 'openpty', no_pty)
	multiCMD.run_commands([['true']], quiet=True, pty=True, wait_for_return=False)
	multiCMD.join_threads(timeout=10)
	assert ('cannot open a pty' in capfd.readouterr().err) == (not exiting)
	assert multiCMD._PTY_WARNED == (not exiting)


def test_a_wait_says_nothing_once_the_exit_has_begun(monkeypatch, capsys):
	# a thread that is inside a write to stderr when the interpreter finalizes aborts the process: the line that says that
	# commands wait is written from a waiting thread, so it is not written once the exit has begun ( and is still to be said:
	# the process has not said it )
	monkeypatch.setattr(multiCMD, '_FD_WAIT_SAID', {})
	monkeypatch.setattr(multiCMD, '_exiting', True)
	multiCMD._say_wait(False)
	assert capsys.readouterr().err == '' and not multiCMD._FD_WAIT_SAID
	monkeypatch.setattr(multiCMD, '_exiting', False)
	multiCMD._say_wait(False)
	assert WAITS_SAID in capsys.readouterr().err


# ---- a program's own handler exception

_ALARM = r'''
import signal
first = multiCMD.run_commands([['sleep', '2']] * 5, max_threads=0, quiet=True, return_object=True, wait_for_return=False)
wait_until(lambda: all(task.start_time for task in first))
held = hold_all_but(1)
def handler(signum, frame):
	raise TimeoutError('the program own timeout')
signal.signal(signal.SIGALRM, handler)
begun = time.monotonic()
signal.setitimer(signal.ITIMER_REAL, 0.3)
raised = result = None
try:
	task = multiCMD.run_command(['true'], quiet=True, return_object=True)
	result = [task.returncode, task.stderr[:1]]
	# the alarm lands here when the call took it
	time.sleep(1)
except TimeoutError as e:
	raised = [str(e), time.monotonic() - begun]
signal.setitimer(signal.ITIMER_REAL, 0)
for task in first:
	task.stop = True
multiCMD.join_threads(timeout=10)
for fd in held:
	os.close(fd)
report(result=result, raised=raised)
'''


@needs_wait
def test_a_programs_own_handler_exception_during_a_wait_for_descriptors_is_raised():
	# a serial run on the main thread waits for the room that another command gives back, with 1.7 s to go
	out, _ = run_child(_ALARM)
	# 1.81's build recorded it as the start's failure ( -1, with the message ), and the alarm was gone
	assert out['result'] is None, out
	message, took = out['raised']
	assert message == 'the program own timeout'
	# the alarm is set for 0.3 s and the start's steps are at most 0.1 s: raised by 0.4 s or so. 1.5 s is a wide allowance, and
	# under the 2 s the commands run: a start that went on waiting past the alarm would run once the room came, at about 2 s
	assert 0.3 <= took < 1.5


_JOIN = r'''
import contextlib, io
go = args[0]
executor = multiCMD.AsyncExecutor(max_threads=0, quiet=True)
tasks = executor.run_commands([blocked_until(go)] * 40)
# about 25 of the 40 fit. A start that meets the limit while the others' starts hold descriptors waits, and runs a moment later,
# as theirs end: it counts in waits all the same, and on a busy host, where the rest of the 40 have not begun to start yet, all
# of the first waits can be such starts by the time they are stopped ( waiting was 0 once in a loaded run, not reproduced;
# with the old condition, 5 distinct waits seen did not mean 5 still unstarted ). So the stop comes once 5 starts have waited
# for 0.3 s without running: of the 13 or so that do not fit ( measured, on Python 3.11 )
stuck = []
def five_are_stuck():
	first = [task for task in set(waits) if task.start_time is None]
	time.sleep(0.3)
	stuck[:] = [task for task in first if task.start_time is None]
	return len(stuck) >= 5
wait_until(five_are_stuck)
# the ones that wait are told first, while every running command still holds its descriptors: no room can come before they
# are, as it could when the stop reaches the running commands first. ( executor.stop() below stops the others )
for task in stuck:
	task.stop = True
executor.stop()
text = io.StringIO()
with contextlib.redirect_stdout(text):
	executor.join(print_error=True)
unstarted = [task for task in tasks if task.start_time is None and task.returncode is None]
report(skipped=text.getvalue().count('skipped: stopped before it started'), unstarted=len(unstarted),
	waiting=len([task for task in unstarted if task in waits]))
'''


@needs_wait
def test_join_reports_a_start_stopped_while_it_waited_as_skipped(tmp_path):
	out, _ = run_child(_JOIN, tmp_path / 'go')
	# some had met the limit and waited when the stop came ( 1.81's build said nothing of them, as it does of no other
	# command that did not run )
	assert out['waiting'] > 0, out
	assert out['skipped'] == out['unstarted'] > 0, out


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


@needs_wait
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


@needs_wait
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
		# the reader quits once a command has run, which is once its shell has written its pid: the line says that the commands
		# that fit were started, not that their shells have run, and the stop that follows the reader's quitting ends a shell
		# that has not. ( On a loaded host none had when the line came, one run in 400: 0 < len(pids) below then failed )
		deadline = time.monotonic() + 60
		while not any(path.read_text().strip() for path in tmp_path.glob('pid*')):
			assert time.monotonic() < deadline, 'no command wrote its pid'
			time.sleep(0.01)
		closed = time.monotonic()
		reader.close()
		# ( 30 s: far more than the 6 s asserted below, and under the commands' own sleep of 30 s, so that a hang fails here )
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


@needs_wait
@pytest.mark.skipif(not hasattr(os, 'fork'), reason='needs os.fork')
def test_a_forked_child_forgets_the_parents_wait_for_descriptors():
	out, _ = run_child(_FORK)
	assert out['child'] == 0
	# the parent's wait goes on
	assert out['still']


_FORK_SAID = r'''
import warnings
warnings.simplefilter('ignore', DeprecationWarning)
def batch(number):
	go = args[0] + str(number)
	thread = threading.Thread(target=multiCMD.run_commands, args=([blocked_until(go)] * 40,), kwargs={'max_threads': 0,
		'quiet': False}, daemon=True)
	thread.start()
	wait_until(lambda: waits)
	os.mkdir(go)
	thread.join()
batch(1)
sys.stderr.write('forking\n')
sys.stderr.flush()
pid = os.fork()
if pid == 0:
	del waits[:]
	batch(2)
	os._exit(0)
_, status = os.waitpid(pid, 0)
report(child=status)
'''


@needs_wait
@pytest.mark.skipif(not hasattr(os, 'fork'), reason='needs os.fork')
def test_a_forked_child_says_that_commands_wait_as_a_process_of_its_own(tmp_path):
	out, err = run_child(_FORK_SAID, tmp_path / 'go')
	assert out['child'] == 0
	# 1.81's build said it in the parent only
	line = 'multiCMD: too many open files: commands wait to start until others end (raise ulimit -n to run more at once)'
	assert err.splitlines() == [line, 'forking', line]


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


@needs_wait
def test_the_first_wait_in_a_process_that_is_not_quiet_says_so_once(tmp_path):
	_, err = run_child(_SAID, tmp_path / 'go')
	assert err.splitlines() == ['batch 1', 'batch 2', 'multiCMD: too many open files: commands wait to start until others '
		'end (raise ulimit -n to run more at once)', 'batch 3']


_TWICE = r'''
import errno
spawn = multiCMD._spawn
descriptors_free = multiCMD._descriptors_free
met = []
no_room_until = [0]
def spawn_meeting_the_limit_twice(argv, *more, **kwargs):
	# its first two starts meet the limit, as Popen meets it ( a fault put in here ), while another command runs, and the
	# look finds no room for 0.1 s after each: the start waits, as it does when the descriptors really are taken
	if argv[-1] == 'twice' and len(met) < 2:
		met.append(argv)
		no_room_until[0] = time.monotonic() + 0.1
		raise OSError(errno.EMFILE, os.strerror(errno.EMFILE))
	return spawn(argv, *more, **kwargs)
def descriptors_free_later(pipes=None):
	return time.monotonic() >= no_room_until[0] and descriptors_free(pipes)
multiCMD._spawn = spawn_meeting_the_limit_twice
multiCMD._descriptors_free = descriptors_free_later
# ( another command that runs for 2 s: the start's two waits take 0.2 s and its steps, so the command still runs when it
# looks the second time, with the start's own startup on a busy host to spare. With none left, the start fails at once )
first = multiCMD.run_commands([['sleep', '2']], quiet=True, return_object=True, wait_for_return=False)
wait_until(lambda: first[0].start_time)
tasks = first + multiCMD.run_commands([['sh', '-c', 'true', 'twice']], quiet=False, return_object=True)
multiCMD.join_threads()
# ( only this start's waits: a start that comes while another waits queues behind it, and counts as a wait too )
report(codes=[task.returncode for task in tasks], waited=len([task for task in waits if task.command[-1] == 'twice']))
'''


@needs_wait
def test_a_start_that_waits_twice_says_so_once():
	out, err = run_child(_TWICE)
	assert out['codes'] == [0, 0] and out['waited'] == 2
	assert err == 'multiCMD: too many open files: commands wait to start until others end (raise ulimit -n to run more at once)\n'
