import errno
import io
import os
import select
import signal
import sys
import time

import pytest

import multiCMD
from multiCMD import run_command, run_commands


def _reference_handle_stream(stream, target, pre='', post='', quiet=False):
	'''multiCMD 1.51's __handle_stream, verbatim: the behaviour the new reader must match'''
	def add_line(current_line,target, keepLastLine=True):
		if not keepLastLine:
			if not quiet:
				sys.stdout.write('\r')
			target.pop()
		else:
			if not quiet:
				sys.stdout.write('\n')
		current_line_str = current_line.decode('utf-8',errors='backslashreplace')
		target.append(current_line_str)
		if not quiet:
			sys.stdout.write(pre+current_line_str+post)
			sys.stdout.flush()
	current_line = bytearray()
	lastLineCommited = True
	for char in iter(lambda:stream.read(1), b''):
		if char == b'\n':
			if (not lastLineCommited) and current_line:
				add_line(current_line,target, keepLastLine=False)
			elif lastLineCommited:
				add_line(current_line,target, keepLastLine=True)
			current_line = bytearray()
			lastLineCommited = True
		elif char == b'\r':
			add_line(current_line,target, keepLastLine=lastLineCommited)
			current_line = bytearray()
			lastLineCommited = False
		else:
			current_line.extend(char)
	if current_line:
		add_line(current_line,target, keepLastLine=lastLineCommited)


class Chunked(io.RawIOBase):
	'''A raw stream that hands out data at most size bytes per read'''
	def __init__(self, data, size):
		self.data = data
		self.size = size

	def readable(self):
		return True

	def readinto(self, buffer):
		count = min(self.size, len(self.data), len(buffer))
		buffer[:count] = self.data[:count]
		self.data = self.data[count:]
		return count


CASES = [
	b'a\nb\n', b'x\r1\r2\r3\n', b'a\r\nb\r\n', b'\rp\n\n', b'no-newline', b'a\n\nb',
	b'p\rq', '✓ ok\n'.encode(), b'\n\n\n', b'p\r\n\nq\n', b'p\rq\nr\n',
	# invalid UTF-8, and one 200 KB line
	b'\xff\xfe bad utf8\n', b'x' * 200000 + b'\n',
]


def _run(reader, data, size, monkeypatch, quiet):
	shown = io.StringIO()
	monkeypatch.setattr(sys, 'stdout', shown)
	monkeypatch.setattr(multiCMD, '_display', multiCMD._Display())
	target = []
	stream = io.BufferedReader(Chunked(data, size))
	if reader is _reference_handle_stream:
		reader(stream, target, quiet=quiet)
	else:
		reader(stream, target, multiCMD.Task(['x']), quiet=quiet)
	return target, shown.getvalue()


@pytest.mark.parametrize('data', CASES, ids=range(len(CASES)))
@pytest.mark.parametrize('size', [1, 2, 3, 5, 65536])
def test_reader_matches_1_51(data, size, monkeypatch):
	assert _run(multiCMD._read_stream, data, size, monkeypatch, quiet=False) == \
		_run(_reference_handle_stream, data, size, monkeypatch, quiet=False)


@pytest.mark.parametrize('size', [1, 2, 3, 5, 65536])
@pytest.mark.parametrize('data, lines, shown', [
	(b'one\r\r\ntwo\r\r\n', ['one', 'two'], '\none\ntwo'), (b'50%\r\r100%\r\r\r\nend', ['100%', 'end'], '\n50%\r100%\nend'),
	(b'\r\rp\n\n', ['p', ''], '\n\rp\n'), (b'a\n\r\r\nb\r\r', ['a', '', 'b'], '\na\n\nb')])
def test_a_carriage_return_behind_another_leaves_the_line_as_it_is(data, lines, shown, size, monkeypatch):
	# as on a terminal: `ssh -t`, `docker exec -t` and serial consoles end their lines in \r\r\n. Up to 1.85 such a line was
	# recorded, and shown, empty
	assert _run(multiCMD._read_stream, data, size, monkeypatch, quiet=False) == (lines, shown)


def test_reader_quiet_shows_nothing(monkeypatch):
	target, shown = _run(multiCMD._read_stream, b'a\nb\n', 65536, monkeypatch, quiet=True)
	assert target == ['a', 'b']
	assert shown == ''


def test_reader_refreshes_activity_and_closes_stream():
	task = multiCMD.Task(['x'])
	assert task._last_output is None
	stream = io.BufferedReader(Chunked(b'abc', 2))
	multiCMD._read_stream(stream, task.stdout, task, quiet=True)
	assert isinstance(task._last_output, float)
	assert stream.closed
	assert task.stdout == ['abc']


def test_reader_records_nothing_once_finalized():
	task = multiCMD.Task(['x'])
	task._finalized = True
	multiCMD._read_stream(io.BufferedReader(Chunked(b'a\nb\n', 65536)), task.stdout, task, quiet=True)
	assert task.stdout == []


class MainReturnsMeanwhile(io.RawIOBase):
	'''A line redrawn with '\\r', whose first part is read under mcmd and the rest once its main() has returned'''
	parts = [b'10%\r', b'20%\r30%\n']

	def readable(self):
		return True

	def readinto(self, buffer):
		if not self.parts:
			return 0
		part, self.parts = self.parts[0], self.parts[1:]
		if not self.parts:
			multiCMD._display.cli = False
		buffer[:len(part)] = part
		return len(part)


def test_a_reader_that_outlives_mcmds_main_keeps_nothing_to_the_end(monkeypatch):
	# ( a second Ctrl-C, and a command slow to die ) asked at each line, the reader died of `pop from empty list` at the next one
	monkeypatch.setattr(multiCMD._display, 'cli', True)
	task = multiCMD.Task(['x'])
	multiCMD._read_stream(io.BufferedReader(MainReturnsMeanwhile()), task.stdout, task, quiet=True)
	assert not multiCMD._display.cli and task.stdout == []


class EioAfterData(io.RawIOBase):
	'''A pty master: data, then EIO once the command side is closed'''
	def __init__(self):
		self.sent = False

	def readable(self):
		return True

	def readinto(self, buffer):
		if self.sent:
			raise OSError(errno.EIO, 'Input/output error')
		self.sent = True
		buffer[:6] = b'done\nx'
		return 6


def test_reader_treats_eio_as_end_of_output():
	task = multiCMD.Task(['x'])
	multiCMD._read_stream(io.BufferedReader(EioAfterData()), task.stdout, task, quiet=True)
	assert task.stdout == ['done', 'x']


@pytest.fixture
def readers(monkeypatch):
	'''The streams whose reader thread was started, by their lists' index in ( stdout, stderr )'''
	started, start = [], multiCMD._BareThread.start
	def counted(self):
		if self._target is multiCMD._read_stream:
			_, target, task = self._args[:3]
			started.append([target is task.stdout, target is task.stderr].index(True))
		start(self)
	monkeypatch.setattr(multiCMD._BareThread, 'start', counted)
	return started


linux_only = pytest.mark.skipif(not sys.platform.startswith('linux'), reason='elsewhere both readers start with the command')


class _Epoll:
	'''select.epoll(), for a test that steps in between ( the C type takes no attribute )'''
	real = getattr(select, 'epoll', None)

	def __init__(self):
		self.watch = _Epoll.real()
		self.register = self.watch.register

	def __enter__(self):
		return self

	def __exit__(self, *_):
		self.watch.close()


@linux_only
@pytest.mark.parametrize('pty', [False, True], ids=['pipes', 'pty'])
def test_a_command_that_prints_nothing_starts_no_reader(readers, pty):
	# hpcp runs one cp for each small file: 1.85 started two readers for each, a quarter of the CPU time that a `true` cost
	for command, status in [(['true'], 0), (['sh', '-c', 'exit 3'], 3)] * 10:
		readers.clear()
		task = run_command(command, quiet=True, pty=pty, return_object=True)
		# ( on a host short of CPU even a `true` can take the 0.1 s after which the readers start )
		assert task.returncode == status and (readers == [] or task.duration >= 0.1)


@linux_only
@pytest.mark.parametrize('script, out, err, started', [('echo out', ['out'], [], [0]), ('exec >&-; echo err >&2', [], ['err'], [1])], ids=['stdout', 'stderr'])
def test_a_reader_starts_for_the_stream_that_has_something_to_read(readers, script, out, err, started):
	task = run_command(['sh', '-c', script], quiet=True, return_object=True)
	assert (task.stdout, task.stderr) == (out, err) and (readers == started or task.duration >= 0.1)


def test_what_a_command_prints_as_it_ends_is_read_whole():
	# its last words and its end can come between two looks, whichever comes first
	tasks = run_commands([['sh', '-c', 'printf "a\nb"; printf c >&2']] * 300, max_threads=8, quiet=True, return_object=True)
	assert {(task.returncode, tuple(task.stdout), tuple(task.stderr)) for task in tasks} == {(0, ('a', 'b'), ('c',))}


def test_a_command_silent_at_first_is_read_later(readers):
	task = run_command(['sh', '-c', 'sleep 0.4; echo late; exec >&-; sleep 0.2; echo later >&2'], quiet=True, return_object=True)
	assert (task.returncode, task.stdout, task.stderr) == (0, ['late'], ['later'])
	assert sorted(readers) == [0, 1]


def test_a_command_that_leaves_its_output_to_another_is_read_to_the_end():
	# it has gone long before its output ends: nothing but its exit says so, and what holds the output is still read
	task = run_command(['sh', '-c', '(sleep 0.4; echo left) & exit 4'], quiet=True, return_object=True)
	assert (task.returncode, task.stdout) == (4, ['left'])


def test_a_short_timeout_and_an_early_stop_end_a_silent_command():
	# a timeout under 0.1 s starts the readers with it; a stop can come before there is any
	begun = time.monotonic()
	task = run_command(['sleep', '30'], timeout=0.03, quiet=True, return_object=True)
	assert (task.returncode, task.stderr) == (124, ['Timeout!'])
	task = run_commands([['sleep', '30']], quiet=True, wait_for_return=False, return_object=True)[0]
	# ( a command that could not start has a return code and no start time )
	while task.start_time is None and task.returncode is None:
		time.sleep(0.001)
	task.stop = True
	task.thread.join(10)
	# ( before Python 3.11 the wrapper starts with SIGINT blocked: a stop this early can end it by the SIGTERM that follows )
	assert task.returncode in (-signal.SIGINT, -signal.SIGTERM) and time.monotonic() - begun < 3


@linux_only
def test_a_command_that_takes_its_output_back_still_times_out(monkeypatch):
	# a script's `read x < /dev/stderr` takes its own prompt out of the pipe, here right after the first look that found it: a wait for
	# more of it there, before a reader was started, was one that no timeout and no stop ended
	taken = []
	class Watch(_Epoll):
		def poll(self, *args):
			ready = self.watch.poll(*args)
			if ready and not taken:
				taken.append(os.read(ready[0][0], 100))
			return ready
	monkeypatch.setattr(select, 'epoll', Watch)
	task = run_command(['sh', '-c', 'echo prompt; sleep 5'], timeout=1, quiet=True, return_object=True)
	# ( on a host short of CPU the readers can start first, after 0.1 s: then one of them has it )
	assert task.returncode == 124 and (taken == [b'prompt\n'] or task.stdout == ['prompt'])


@linux_only
@pytest.mark.parametrize('order', [('err', 'out'), ('out', 'err')], ids=['err first', 'out first'])
def test_the_stream_that_got_a_line_first_shows_it_first(monkeypatch, fake_clock, order):
	# both lines are there by the time the wait for them wakes, as with `echo err >&2; echo out` in one script: the reader of the first one
	# starts first ( poll() tells no order: with it stdout's always did, and out showed before err in most runs ), and the second one gives it up
	# to 2 ms to read ( these never do )
	pipes = {name: os.pipe() for name in ('out', 'err')}
	streams = {name: open(pipes[name][0], 'rb') for name in pipes}
	written, started = [], []
	class Watch(_Epoll):
		def poll(self, *args):
			if not written:
				for name in order:
					written.append(os.write(pipes[name][1], b'line\n'))
			return self.watch.poll(*args)
	class Reader:
		def __init__(self, name):
			self.start = lambda: started.append((name, len(fake_clock.slept)))
	class Process:
		poll = staticmethod(lambda: None)
	monkeypatch.setattr(select, 'epoll', Watch)
	try:
		multiCMD._start_readers(multiCMD.Task(['x']), Process, 0, [(streams[name], Reader(name)) for name in ('out', 'err')])
	finally:
		for name in pipes:
			streams[name].close()
			os.close(pipes[name][1])
	assert [name for name, _ in started] == list(order) and started[0][1] == 0 < started[1][1]


@linux_only
@pytest.mark.parametrize('epoll', ['no descriptor left', 'gone'])
def test_a_command_runs_where_its_output_cannot_be_watched(monkeypatch, epoll):
	def none_left():
		raise OSError(errno.EMFILE, os.strerror(errno.EMFILE))
	if epoll == 'gone':
		# ( as in a program that gevent or eventlet patched )
		monkeypatch.delattr(select, 'epoll')
	else:
		monkeypatch.setattr(select, 'epoll', none_left)
	task = run_command(['sh', '-c', 'echo out; echo err >&2'], quiet=True, return_object=True)
	assert (task.returncode, task.stdout, task.stderr) == (0, ['out'], ['err'])


@linux_only
def test_a_command_is_read_on_where_only_one_reader_found_a_thread(monkeypatch):
	# ( under a limit on processes ) stdout's reader started after 0.1 s of silence, stderr's never can: the watch goes on for stderr, and
	# still tells once of what stdout got
	start = multiCMD._BareThread.start
	def none_for_stderr(self):
		if self._target is multiCMD._read_stream and self._args[1] is self._args[2].stderr:
			raise RuntimeError("can't start new thread")
		start(self)
	monkeypatch.setattr(multiCMD._BareThread, 'start', none_for_stderr)
	task = run_command(['sh', '-c', 'sleep 0.3; echo a; sleep 0.1; echo b'], quiet=True, return_object=True)
	assert (task.returncode, task.stdout, task.stderr) == (0, ['a', 'b'], [])
