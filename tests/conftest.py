import contextlib
import os
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

import multiCMD

PACKAGE_ROOT = Path(__file__).resolve().parents[1]
MULTICMD_PY = PACKAGE_ROOT / "multiCMD.py"

# the programs that the tests start write to a buffered stdout, whatever the runner's environment asks for: what an unbuffered one
# fails with, and when, is not the same
os.environ.pop('PYTHONUNBUFFERED', None)


@pytest.fixture(autouse=True)
def restore_module_globals():
	saved_use_sudo = multiCMD.USE_SUDO
	saved_sudo_path = multiCMD.SUDO_PATH
	yield
	multiCMD.USE_SUDO = saved_use_sudo
	multiCMD.SUDO_PATH = saved_sudo_path
	# ( a test that runs the exit hook leaves it set )
	multiCMD._exiting = False
	multiCMD.join_threads(timeout=2)


def run_cli(args, timeout=30, check=False, env=None):
	return subprocess.run(
		[sys.executable, str(MULTICMD_PY), *args],
		stdout=subprocess.PIPE,
		stderr=subprocess.PIPE,
		universal_newlines=True,
		timeout=timeout,
		check=check,
		env=env,
	)


def has_sudo_binary():
	return bool(multiCMD.SUDO_PATH)


def loopback_ping_works():
	try:
		r = subprocess.run(
			["ping", "-c", "1", "-W", "1", "127.0.0.1"],
			stdout=subprocess.PIPE,
			stderr=subprocess.PIPE,
			timeout=5,
		)
		return r.returncode == 0
	except (FileNotFoundError, subprocess.TimeoutExpired, OSError):
		return False


@pytest.fixture(params=['native', 'wrapper'])
def launcher(request, monkeypatch):
	'''Run a test once with Popen(process_group=0) ( Python 3.11+ ) and once with the exec wrapper'''
	if request.param == 'native':
		if sys.version_info < (3, 11):
			pytest.skip('Popen(process_group=) needs Python 3.11+')
		monkeypatch.setattr(multiCMD, '_HAS_PROCESS_GROUP', True)
	else:
		monkeypatch.setattr(multiCMD, '_HAS_PROCESS_GROUP', False)
	return request.param


@contextlib.contextmanager
def sigint_main_after(*delays):
	'''
	Send SIGINT to the main thread after each delay, in seconds from now: a real Ctrl-C, which interrupts a join()
	blocked in C ( _thread.interrupt_main() does not ). The body must end with the KeyboardInterrupt, raised on:
	on the way out no further SIGINT is sent ( one sent meanwhile is taken here, not by a later test or pytest ),
	and the test fails if the body returned first or ended before every SIGINT was sent.
	'''
	main = threading.main_thread().ident
	lock = threading.Lock()
	state = {'cancelled': False, 'sent': 0}
	cancelled = threading.Event()

	def send():
		start = time.monotonic()
		for delay in delays:
			if cancelled.wait(max(0, start + delay - time.monotonic())):
				return
			with lock:
				if state['cancelled']:
					return
				state['sent'] += 1
				signal.pthread_kill(main, signal.SIGINT)

	timer = threading.Thread(target=send, daemon=True)
	timer.start()
	outcome = 'returned'
	try:
		yield
	except KeyboardInterrupt:
		outcome = 'interrupted'
		raise
	finally:
		sent_by_then, stray = state['sent'], 0
		while True:
			try:
				with lock:
					state['cancelled'] = True
				cancelled.set()
				timer.join()
				break
			except KeyboardInterrupt:
				# sent while the body was ending: it is taken here
				stray += 1
		if outcome == 'returned':
			pytest.fail(f'the call returned before the SIGINT at {delays[sent_by_then] if sent_by_then < len(delays) else delays[-1]}s')
		if sent_by_then < len(delays) or stray:
			pytest.fail(f'the call ended after {sent_by_then} of the {len(delays)} SIGINTs ( at {delays}s )')


def os_threads():
	'''
	How many threads this process has: every OS thread on Linux ( /proc/self/task ), so a command's output readers, which
	threading does not list since 1.60, count; threading.active_count() elsewhere, which leaves them out
	'''
	if sys.platform.startswith('linux'):
		return len(os.listdir('/proc/self/task'))
	return threading.active_count()


def process_state(pid):
	'''The state letter of a process ( 'Z': a zombie ), '' when it is gone: from /proc, or from ps where there is none ( macOS )'''
	try:
		with open(f'/proc/{pid}/stat') as f:
			return f.read().rsplit(')', 1)[1].split()[0]
	except OSError:
		if os.path.isdir('/proc/self'):
			# there is a /proc, and no such process in it
			return ''
	out = subprocess.run(['ps', '-o', 'stat=', '-p', str(pid)], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
		universal_newlines=True).stdout.strip()
	return out[:1]


def checked_pid(pid):
	'''
	pid, which a test read from a file or a child's output and is about to signal ( or ask after, as pid_gone does ), as an int.
	One of 1 or less fails the test instead: os.kill( 0 ) reaches the test's own process group, -1 every process the test may
	signal, and 1 is init, which a kill would reach too; a check for 0 or -1 would pass as "gone" ( no process of that pid )
	'''
	pid = int(pid)
	assert pid > 1, f'not signalling pid {pid}: read from a file or a child, it names no single process the test started'
	return pid


def pid_gone(pid, wait=3.0):
	'''Whether a process has exited within wait seconds ( a zombie counts as exited ); pid as checked_pid takes it'''
	pid = checked_pid(pid)
	deadline = time.monotonic() + wait
	while True:
		try:
			os.kill(pid, 0)
		except ProcessLookupError:
			return True
		if process_state(pid) in ('', 'Z'):
			return True
		if time.monotonic() > deadline:
			return False
		time.sleep(0.05)


@pytest.fixture(autouse=True)
def fresh_display(monkeypatch):
	'''Every test starts with a display that has written nothing yet'''
	monkeypatch.setattr(multiCMD, '_display', multiCMD._Display())


class FakeClock:
	'''A clock for the countdown ( multiCMD.time ): it stands still but for the waits, so a mocked countdown runs at once and
	counts its seconds exactly. slept: every time.sleep(); waited: every select() wait, from fake_select'''
	def __init__(self):
		self.now = 1000.0
		self.slept = []
		self.waited = []

	def monotonic(self):
		return self.now

	def sleep(self, seconds):
		self.slept.append(seconds)
		self.now += seconds

	localtime = staticmethod(time.localtime)
	strftime = staticmethod(time.strftime)

	# the machine's clock, for the prompt's "until": it stands at 14:02:20 on 2026-12-28 in the zone the test runs in
	def time(self):
		return time.mktime((2026, 12, 28, 14, 2, 20, 0, 0, -1)) + self.now - 1000


@pytest.fixture
def fake_clock(monkeypatch):
	clock = FakeClock()
	monkeypatch.setattr(multiCMD, 'time', clock)
	return clock


def fake_select(clock, ready):
	'''A select() for the countdown on fake_clock: ready( clock ) says whether stdin is readable now; one that is not waits
	out its timeout on the clock'''
	def select(r, w, x, timeout=None):
		clock.waited.append(timeout)
		# a countdown that never ends fails here and does not hang the suite ( the longest one here asks 4,100 times )
		assert len(clock.waited) < 10000, "the countdown does not end"
		if ready(clock):
			return (list(r), [], [])
		clock.now += timeout
		return ([], [], [])
	return select
