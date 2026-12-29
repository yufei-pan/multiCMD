'''
A write to stdout that fails ( 1.63's rule ). A reader that quit ( a pipe's poll answer, EPIPE, ECONNRESET; Windows' EINVAL on
a pipe ) stops the run, as test_cli_closed_stdout.py checks. Any other failure ( EIO from a terminal that hung up, ENOSPC
from a full disk ) loses the output and nothing else: every command runs, running and queued, serial and pooled; one line
on stderr says so; the exit status is the commands' own. 1.62 raised it where it happened: tracebacks, queued commands not
started, exit status 120.
'''
import errno
import os
import re
import select
import shlex
import signal
import socket
import subprocess
import sys
import time

import pytest

from conftest import MULTICMD_PY, pid_gone
from test_cli_closed_stdout import finish, kill_leftovers, pids_in, streaming_command, wait_for_pidfiles
import multiCMD

posix_only = pytest.mark.skipif(os.name != 'posix', reason='POSIX only')
has_dev_full = pytest.mark.skipif(not os.path.exists('/dev/full'), reason='needs /dev/full')

LOST = 'mcmd: cannot write to stdout'


def job(tmp_path, index, lines=10, status=0, wait=False):
	# writes its pid, with wait waits for the test's go file, prints for about lines * 50 ms, leaves done<index> and exits
	# with status
	pause = f'while [ ! -e {tmp_path}/go ]; do sleep 0.02; done; ' if wait else ''
	script = (f'echo $$ > {tmp_path}/pid{index}; {pause}i=0; while [ $i -lt {lines} ]; do echo x{index}; sleep 0.05; i=$((i+1)); done; '
		f'touch {tmp_path}/done{index}; exit {status}')
	return 'sh -c ' + shlex.quote(script)


def flood(tmp_path, index):
	# more output than any pipe or pty holds: it ends only if its reader keeps reading
	script = f'echo $$ > {tmp_path}/pid{index}; seq 1 200000; touch {tmp_path}/done{index}'
	return 'sh -c ' + shlex.quote(script)


def done(tmp_path):
	return sorted(int(path.name[4:]) for path in tmp_path.glob('done*'))


def lost_lines(err):
	'''The stderr lines, which must be the one line that says the output was lost'''
	return [line for line in err.splitlines() if line.strip()]


def read_until(fd, marker, timeout=20):
	data = b''
	deadline = time.monotonic() + timeout
	while marker not in data:
		left = deadline - time.monotonic()
		assert left > 0, 'no %r on the terminal' % marker
		if select.select([fd], [], [], left)[0]:
			try:
				chunk = os.read(fd, 65536)
			except OSError:
				break
			if not chunk:
				break
			data += chunk
	return data


def run_on_a_terminal_that_hangs_up(tmp_path, args, stderr_on_terminal=False):
	'''
	The CLI with a terminal for stdout ( and for stderr, if stderr_on_terminal: its stderr is then not read, and is '' ), in a
	session of its own ( `setsid mcmd ...`, or a job the hangup sends no SIGHUP ): the terminal hangs up ( its master closes )
	once the first command is running; its status and stderr
	The commands wait for the go file ( see job() ), which this creates once the terminal is gone, so that the first write
	after the hang-up is certain, however long the test took to close it.
	'''
	import pty
	master, slave = pty.openpty()
	try:
		proc = subprocess.Popen([sys.executable, str(MULTICMD_PY), *args], stdin=subprocess.DEVNULL, stdout=slave,
			stderr=slave if stderr_on_terminal else subprocess.PIPE, start_new_session=True)
		os.close(slave)
		slave = -1
		try:
			assert b'Running command' in read_until(master, b'Running command')
			wait_for_pidfiles(tmp_path, 1)
			os.close(master)
			master = -1
			(tmp_path / 'go').write_text('')
			return finish(proc)
		finally:
			if proc.poll() is None:
				proc.kill()
			kill_leftovers(pids_in(tmp_path))
	finally:
		for fd in (master, slave):
			if fd >= 0:
				os.close(fd)


@posix_only
@pytest.mark.parametrize('stderr', ['pipe', 'terminal'])
@pytest.mark.parametrize('options, kinds, status', [
	pytest.param([], ['job', 'job3'], 1, id='serial'),
	pytest.param(['-m', '2'], ['job', 'job', 'flood', 'job'], 0, id='pool'),
	pytest.param([], ['job3'], 3, id='one'),
	pytest.param(['--no-pty'], ['job', 'flood', 'job'], 0, id='no-pty'),
	pytest.param(['-m', '2', '--no-pty', '--summary'], ['job', 'job3', 'job'], 1, id='pool-no-pty'),
])
def test_a_terminal_that_hung_up_loses_the_output_and_every_command_runs(tmp_path, options, kinds, status, stderr):
	# stderr on the terminal too ( `mcmd ... > log 2>&1` on one ): the line that says the output was lost fails as well, and
	# must not end the run with 120 at exit
	commands = []
	for index, kind in enumerate(kinds, 1):
		if kind == 'flood':
			commands.append(flood(tmp_path, index))
		else:
			commands.append(job(tmp_path, index, status=3 if kind == 'job3' else 0, wait=True))
	got, err = run_on_a_terminal_that_hangs_up(tmp_path, options + commands, stderr_on_terminal=stderr == 'terminal')
	assert done(tmp_path) == list(range(1, len(kinds) + 1))
	assert got == status
	if stderr == 'pipe':
		assert len(lost_lines(err)) == 1 and LOST in err and '[Errno %d]' % errno.EIO in err


@posix_only
def test_a_quiet_run_on_a_terminal_that_hung_up_writes_nothing_and_says_nothing(tmp_path):
	# -q with one command writes nothing to stdout ( no header, no summary ): it meets no failed write
	import pty
	master, slave = pty.openpty()
	try:
		proc = subprocess.Popen([sys.executable, str(MULTICMD_PY), '-q', job(tmp_path, 1, status=4)], stdin=subprocess.DEVNULL,
			stdout=slave, stderr=subprocess.PIPE, start_new_session=True)
		os.close(slave)
		slave = -1
		try:
			wait_for_pidfiles(tmp_path, 1)
			os.close(master)
			master = -1
			got, err = finish(proc)
		finally:
			if proc.poll() is None:
				proc.kill()
			kill_leftovers(pids_in(tmp_path))
	finally:
		for fd in (master, slave):
			if fd >= 0:
				os.close(fd)
	assert (got, err) == (4, '')
	assert done(tmp_path) == [1]


def run_with_stdout(path, args, timeout=60, stderr_path=None):
	'''The CLI with stdout on path, and stderr on stderr_path or a pipe; its status and stderr ( '' for a stderr_path )'''
	with open(path, 'wb') as out:
		if stderr_path:
			with open(stderr_path, 'wb') as err:
				proc = subprocess.run([sys.executable, str(MULTICMD_PY), *args], stdin=subprocess.DEVNULL, stdout=out,
					stderr=err, universal_newlines=True, timeout=timeout)
		else:
			proc = subprocess.run([sys.executable, str(MULTICMD_PY), *args], stdin=subprocess.DEVNULL, stdout=out,
				stderr=subprocess.PIPE, universal_newlines=True, timeout=timeout)
	return proc.returncode, proc.stderr or ''


@has_dev_full
@posix_only
@pytest.mark.parametrize('options, count, failing, status', [
	pytest.param([], 3, 0, 0, id='serial'),
	pytest.param(['-m', '2'], 5, 2, 1, id='pool'),
	pytest.param(['--no-pty'], 1, 1, 3, id='one'),
])
def test_a_full_disk_under_stdout_loses_the_output_and_every_command_runs(tmp_path, options, count, failing, status):
	# ( /dev/full: every write fails with ENOSPC, as on a full disk; failing is the number of the command that exits 3 )
	commands = [job(tmp_path, i, lines=2, status=3 if i == failing else 0) for i in range(1, count + 1)]
	got, err = run_with_stdout('/dev/full', options + commands)
	assert done(tmp_path) == list(range(1, count + 1))
	assert got == status
	assert len(lost_lines(err)) == 1 and LOST in err and '[Errno %d]' % errno.ENOSPC in err


@has_dev_full
@posix_only
@pytest.mark.parametrize('options, count, failing, status', [
	pytest.param([], 3, 0, 0, id='serial'),
	pytest.param(['-m', '2'], 5, 2, 1, id='pool'),
	pytest.param(['-q', '-m', '2'], 4, 2, 1, id='quiet-pool'),
	pytest.param(['--no-pty'], 1, 1, 3, id='one'),
])
def test_a_full_disk_under_stdout_and_stderr_ends_with_the_commands_status(tmp_path, options, count, failing, status):
	# `mcmd ... > log 2>&1` on a full disk, which includes the README's `nohup mcmd -q ... > log 2>&1 &`: the line that says the
	# output was lost stays in stderr's buffer, and Python's flush at exit failed with it: status 120
	commands = [job(tmp_path, i, lines=2, status=3 if i == failing else 0) for i in range(1, count + 1)]
	got, _ = run_with_stdout('/dev/full', options + commands, stderr_path='/dev/full')
	assert done(tmp_path) == list(range(1, count + 1))
	assert got == status


@has_dev_full
@pytest.mark.parametrize('args', [['-h'], ['-V']], ids=['help', 'version'])
def test_a_full_disk_under_stdout_and_stderr_ends_0_for_help_and_version(args):
	assert run_with_stdout('/dev/full', args, stderr_path='/dev/full')[0] == 0


@posix_only
@pytest.mark.parametrize('dead', ['full', 'closed-pipe'])
@pytest.mark.parametrize('args, status', [
	pytest.param(['no-such-command-xyz'], 127, id='not-found'),
	pytest.param(['-f', os.devnull], 2, id='no-commands'),
	# the three usage errors: one parse_args() finds, two found after it ( 1.63 ended 1 on Python 3.9 and 3.10: argparse let
	# the OSError of its usage write through )
	pytest.param(['--bogus'], 2, id='usage-unknown-option'),
	pytest.param([], 2, id='usage-no-command'),
	pytest.param(['-e', '=x', 'true'], 2, id='usage-bad-env'),
])
def test_a_stderr_that_cannot_be_written_changes_no_exit_status(dead, args, status):
	# the message that cannot be written is dropped ( 1.62 and 1.63's first build: 120, from Python's flush at exit; or a traceback and 1 for
	# the usage error )
	if dead == 'full':
		if not os.path.exists('/dev/full'):
			pytest.skip('needs /dev/full')
		with open('/dev/full', 'wb') as full:
			proc = subprocess.run([sys.executable, str(MULTICMD_PY), *args], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
				stderr=full, timeout=60)
	else:
		read_end, write_end = os.pipe()
		os.close(read_end)
		try:
			proc = subprocess.run([sys.executable, str(MULTICMD_PY), *args], stdin=subprocess.DEVNULL,
				stdout=subprocess.DEVNULL, stderr=write_end, timeout=60)
		finally:
			os.close(write_end)
	assert proc.returncode == status


@posix_only
@pytest.mark.parametrize('options, count, failing, status', [
	pytest.param([], 2, 0, 0, id='serial'),
	pytest.param(['-m', '2'], 3, 2, 1, id='pool'),
	pytest.param(['-q', '-m', '2'], 3, 2, 1, id='quiet-pool'),
])
def test_a_stdout_closed_at_start_drops_the_output_and_every_command_runs(tmp_path, options, count, failing, status):
	# `mcmd ... >&-`: sys.stdout is None. 1.62 and 1.63's first build: "Error running command" and a traceback, the commands not run ( a
	# serial run ), or a traceback at the summary
	commands = [job(tmp_path, i, lines=2, status=3 if i == failing else 0) for i in range(1, count + 1)]
	proc = subprocess.run(['sh', '-c', 'exec "$@" >&-', 'sh', sys.executable, str(MULTICMD_PY), *options, *commands],
		stdin=subprocess.DEVNULL, stderr=subprocess.PIPE, universal_newlines=True, timeout=60)
	assert done(tmp_path) == list(range(1, count + 1))
	assert (proc.returncode, proc.stderr) == (status, '')


@posix_only
@pytest.mark.parametrize('args, status, empty', [
	pytest.param(['no-such-command-xyz'], 127, False, id='not-found'),
	pytest.param(['-f', os.devnull], 2, True, id='no-commands'),
	pytest.param(['--bogus'], 2, True, id='usage-error'),
])
def test_a_stderr_closed_at_start_gets_no_message_of_mcmds_in_stdout(tmp_path, args, status, empty):
	# `mcmd ... 2>&-`: sys.stderr is None, and print( file=None ) and argparse write to stdout instead. 1.62 and 1.63's first
	# build: "Command path not found", "mcmd: no commands to run" and argparse's usage in the file ( on 3.6 and 3.9 the usage
	# error ended 1: argparse's None.write )
	with open(tmp_path / 'out', 'wb') as out:
		proc = subprocess.run(['sh', '-c', 'exec "$@" 2>&-', 'sh', sys.executable, str(MULTICMD_PY), *args],
			stdin=subprocess.DEVNULL, stdout=out, timeout=60)
	text = (tmp_path / 'out').read_text()
	assert proc.returncode == status
	assert 'not found' not in text and 'no commands' not in text and 'usage' not in text
	if empty:
		assert text == ''
	else:
		# the run's own output is still there
		assert 'Running command: no-such-command-xyz' in text


@has_dev_full
@pytest.mark.parametrize('args', [['-h'], ['-V'], ['-n', '-p', 'echo x[1-3]']], ids=['help', 'version', 'dry-run'])
def test_a_full_disk_under_what_argparse_or_a_dry_run_writes_says_so_once(args):
	# argparse's own writes stay in Python's buffer until main()'s flush, which meets the same rule ( 1.62: 120 and
	# "Exception ignored" from Python's flush at exit )
	got, err = run_with_stdout('/dev/full', args)
	assert got == 0
	assert len(lost_lines(err)) == 1 and LOST in err


@posix_only
@pytest.mark.parametrize('kind', ['devnull', 'file'])
def test_a_stdout_that_works_changes_nothing(tmp_path, kind):
	path = os.devnull if kind == 'devnull' else str(tmp_path / 'out')
	got, err = run_with_stdout(path, ['-m', '2', job(tmp_path, 1, lines=1), job(tmp_path, 2, lines=1, status=5)])
	assert (got, err) == (1, '')
	if kind == 'file':
		assert (tmp_path / 'out').read_text().count('Running command') == 2


_STALLED = r'''
import fcntl, os, sys, threading, time
sys.path.insert(0, sys.argv[1])
import multiCMD
read, write = os.pipe()
# ( F_SETPIPE_SZ: 4 KB, so that little output fills it )
fcntl.fcntl(write, 1031, 4096)
sys.stdout = os.fdopen(write, 'w')
taken = []
def reader():
	# a pager left on its first page, a terminal held with Ctrl-S: nothing is read for three times the timeout, then all of it
	time.sleep(3)
	while True:
		data = os.read(read, 65536)
		if not data:
			return
		taken.append(len(data))
thread = threading.Thread(target=reader)
thread.start()
tasks = multiCMD.run_commands([sys.argv[2:]] * 2, timeout=1, max_threads=2, return_object=True)
sys.stdout.close()
thread.join()
sys.stdout = sys.__stdout__
print([task.returncode for task in tasks], [len(task.stdout) for task in tasks], sum(taken) > sum(len(task.stdout) for task in tasks) * 50)
'''


@pytest.mark.skipif(not sys.platform.startswith('linux'), reason='sets the size of a pipe')
@pytest.mark.parametrize('lines', [5000, 700], ids=['blocked in its own pipe', 'has exited'])
def test_a_stdout_that_stalls_is_not_the_commands_silence(lines):
	# up to 1.84 a command was killed as silent ( 124, `Timeout!` ) while multiCMD's own stdout took nothing for the length of the
	# timeout: its reader was held up in the display. 255 KB of output fill the command's own pipe ( 64 KB ), and it is held up
	# too; 36 KB fit there: it has exited, and what it printed is still to be shown
	proc = subprocess.run([sys.executable, '-c', _STALLED, str(MULTICMD_PY.parent), 'sh', '-c', 'yes %s | head -n %d' % ('x' * 50, lines)],
		stdout=subprocess.PIPE, stderr=subprocess.PIPE, universal_newlines=True, timeout=60)
	assert proc.stdout.strip() == '[0, 0] [%d, %d] True' % (lines, lines), (proc.stdout, proc.stderr)


@pytest.mark.skipif(not sys.platform.startswith('linux'), reason='sets the size of a pipe')
def test_a_command_that_is_silent_times_out_while_stdout_stalls():
	# one that prints nothing, beside one whose lines hold up the display: within its 1 s and the kill, not after the 3 s stall ( the
	# first of the two, so that it has begun by then )
	script = _STALLED.replace('[sys.argv[2:]] * 2', "[['sleep', '30'], sys.argv[2:]]")
	script = script.replace('print([', 'print(tasks[0].end_time - tasks[0].start_time < 2.5, [')
	proc = subprocess.run([sys.executable, '-c', script, str(MULTICMD_PY.parent),
		'sh', '-c', 'yes %s | head -n 700' % ('x' * 50)], stdout=subprocess.PIPE, stderr=subprocess.PIPE, universal_newlines=True, timeout=60)
	assert proc.stdout.strip() == 'True [124, 0] [0, 700] True', (proc.stdout, proc.stderr)


@posix_only
@pytest.mark.slow
def test_a_stop_and_a_continue_of_mcmd_is_not_the_commands_silence():
	# ( Ctrl-Z, then fg ) the commands are in groups of their own and print on, and mcmd finds their output when it goes on.
	# 1.84 took its own pause for their silence in 1 of 10 runs, whichever thread woke first: ten at once, three times
	command = "sh -c 'i=0; while [ $i -lt 40 ]; do echo $i; sleep 0.1; i=$((i+1)); done'"
	for _ in range(3):
		procs = [subprocess.Popen([sys.executable, str(MULTICMD_PY), '-q', '--no-pty', '-t', '2', command], stdout=subprocess.DEVNULL,
			stderr=subprocess.DEVNULL) for _ in range(10)]
		time.sleep(1)
		for proc in procs:
			proc.send_signal(signal.SIGSTOP)
		time.sleep(2.5)
		for proc in procs:
			proc.send_signal(signal.SIGCONT)
		assert [proc.wait(60) for proc in procs] == [0] * 10


@posix_only
def test_a_stdout_that_another_program_left_non_blocking_loses_nothing():
	# the flag is the pipe's own, set by a program that shared it before mcmd. Up to 1.84 the first write that found the pipe
	# full failed with EAGAIN, and the output was dropped from there on
	read, write = os.pipe()
	os.set_blocking(write, False)
	proc = subprocess.Popen([sys.executable, str(MULTICMD_PY), 'seq 1 200000'], stdin=subprocess.DEVNULL, stdout=write,
		stderr=subprocess.PIPE)
	os.close(write)
	try:
		with os.fdopen(read, 'rb') as out:
			assert select.select([out], [], [], 20)[0]
			# read only once it is full: seq prints 1.3 MB, a pipe holds 64 KB
			time.sleep(0.5)
			text = out.read()
		_, err = proc.communicate(timeout=30)
	finally:
		if proc.poll() is None:
			proc.kill()
			proc.communicate()
	assert (proc.returncode, err) == (0, b'')
	assert text.count(b'\n') > 200000 and b'\n200000\n' in text


@posix_only
def test_a_socket_its_peer_reset_ends_the_cli_by_sigpipe_and_stops_its_commands(tmp_path):
	# a TCP client that goes away with a reset ( SO_LINGER 0 ): the next write gets ECONNRESET, a reader that quit. 1.62 raised it
	# in the thread that wrote: a traceback on stderr
	server = socket.socket()
	server.bind(('127.0.0.1', 0))
	server.listen(1)
	client = socket.create_connection(server.getsockname())
	served, _ = server.accept()
	server.close()
	try:
		proc = subprocess.Popen([sys.executable, str(MULTICMD_PY), '-m', '2'] +
			[streaming_command(tmp_path, i) for i in range(1, 5)], stdin=subprocess.DEVNULL, stdout=served.fileno(),
			stderr=subprocess.PIPE)
		served.close()
		try:
			client.settimeout(20)
			data = b''
			while b'Running command' not in data:
				chunk = client.recv(65536)
				assert chunk, 'mcmd wrote nothing'
				data += chunk
			wait_for_pidfiles(tmp_path, 2)
			client.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, b'\x01\x00\x00\x00\x00\x00\x00\x00')
			client.close()
			status, err = finish(proc)
		finally:
			if proc.poll() is None:
				proc.kill()
			kill_leftovers(pids_in(tmp_path))
	finally:
		client.close()
		served.close()
	assert (status, err) == (-signal.SIGPIPE, '')
	assert len(pids_in(tmp_path)) == 2
	assert all(pid_gone(pid) for pid in pids_in(tmp_path))


@posix_only
def test_a_stdout_that_cannot_take_what_a_command_prints_loses_only_the_characters(tmp_path):
	# an ASCII stdout ( Python 3.6 in a C locale, and later ones with the coercion and the UTF-8 mode off ) gets the text with
	# backslash escapes: the reader thread used to die of the UnicodeEncodeError, and with it the command's pipe
	env = dict(os.environ, LC_ALL='C', PYTHONCOERCECLOCALE='0', PYTHONUTF8='0')
	env.pop('PYTHONIOENCODING', None)
	argv = [sys.executable, '-c', 'import sys; sys.stdout.buffer.write("caf\\u00e9\\n".encode()); sys.stdout.flush()']
	with open(tmp_path / 'out', 'wb') as out:
		proc = subprocess.run([sys.executable, str(MULTICMD_PY), ' '.join(shlex.quote(a) for a in argv)], stdin=subprocess.DEVNULL,
			stdout=out, stderr=subprocess.PIPE, env=env, timeout=60)
	assert (proc.returncode, proc.stderr) == (0, b'')
	assert b'caf\\xe9' in (tmp_path / 'out').read_bytes()


def test_the_exit_does_not_wait_for_a_display_lock_a_ctrl_c_left_held():
	# the approved limitation ( docs/limitations.md: a Ctrl-C as a lock is taken can leave it held ) promises the exit does not
	# hang: 1.63's first build flushed under that lock, and a run that returned 130 waited for ever
	code = ('import sys; sys.path.insert(0, %r); import multiCMD; multiCMD._display.lock.acquire(); '
		'multiCMD._run_cli = lambda: 130; sys.exit(multiCMD.main())' % str(MULTICMD_PY.parent))
	try:
		proc = subprocess.run([sys.executable, '-c', code], stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
			stderr=subprocess.PIPE, timeout=30)
	except subprocess.TimeoutExpired:
		pytest.fail('main() waited for a display lock nobody will release')
	assert (proc.returncode, proc.stderr) == (130, b'')


# in this process


class FailingStdout:
	'''A stdout on descriptor fd whose writes fail with error'''
	def __init__(self, fd, error):
		self.fd = fd
		self.error = error

	def fileno(self):
		return self.fd

	def write(self, text):
		raise self.error

	def flush(self):
		raise self.error


@pytest.mark.parametrize('error, reader_quit', [
	pytest.param(BrokenPipeError(errno.EPIPE, 'Broken pipe'), True, id='EPIPE'),
	pytest.param(ConnectionResetError(errno.ECONNRESET, 'Connection reset by peer'), True, id='ECONNRESET'),
	pytest.param(OSError(errno.EIO, 'Input/output error'), False, id='EIO'),
	pytest.param(OSError(errno.ENOSPC, 'No space left on device'), False, id='ENOSPC'),
	pytest.param(OSError(errno.EINVAL, 'Invalid argument'), False, id='EINVAL-posix'),
])
def test_what_a_reader_that_quit_is(monkeypatch, error, reader_quit):
	# ( POSIX: on Windows EINVAL is a reader that quit for a pipe, as the next test checks )
	monkeypatch.setattr(multiCMD, '_IS_POSIX', True)
	assert multiCMD._no_reader(error) is reader_quit


@pytest.mark.parametrize('kind', ['pipe', 'file'])
def test_windows_einval_is_a_reader_that_quit_on_a_pipe_only(tmp_path, monkeypatch, kind):
	monkeypatch.setattr(multiCMD, '_IS_POSIX', False)
	if kind == 'pipe':
		read_end, fd = os.pipe()
		os.close(read_end)
	else:
		fd = os.open(str(tmp_path / 'out'), os.O_WRONLY | os.O_CREAT)
	try:
		monkeypatch.setattr(sys, 'stdout', FailingStdout(fd, OSError(errno.EINVAL, 'Invalid argument')))
		assert multiCMD._no_reader(sys.stdout.error) is (kind == 'pipe')
	finally:
		monkeypatch.undo()
		os.close(fd)


def test_a_stderr_that_is_none_gets_no_message_in_stdout(monkeypatch, capsys):
	# print( file=None ) writes to stdout: a library program with stderr closed ( or pythonw ) found its warnings and
	# failure messages in the data stream. The library does not replace its caller's sys.stderr: it drops the message
	with monkeypatch.context() as patch:
		patch.setattr(sys, 'stderr', None)
		multiCMD._write_error('a warning')
		tasks = multiCMD.run_commands(['no-such-command-xyz'], return_object=True)
	out = capsys.readouterr().out
	assert tasks[0].returncode == 127
	assert 'a warning' not in out and 'not found' not in out
	assert 'Running command: no-such-command-xyz' in out


def test_a_lost_stdout_points_at_devnull_and_says_so_once(tmp_path, monkeypatch, capfd):
	# so that what the failed write left in Python's buffer goes nowhere at exit, instead of failing again ( status 120 ):
	# mcmd does it as main() returns
	path = tmp_path / 'out'
	fd = os.open(str(path), os.O_WRONLY | os.O_CREAT)
	try:
		monkeypatch.setattr(sys, 'stdout', FailingStdout(fd, OSError(errno.EIO, 'Input/output error')))
		def run():
			multiCMD._display.message('header')
			multiCMD._display.lines(['a', 'b'])
			return 3
		ended = []
		monkeypatch.setattr(multiCMD, '_run_cli', run)
		monkeypatch.setattr(multiCMD, '_watch_stdout', lambda: None)
		# ( replaced first: a main() that found the reader gone would end this test run by SIGPIPE )
		monkeypatch.setattr(multiCMD, '_end_by_closed_stdout', lambda: ended.append(True))
		assert multiCMD.main() == 3
		assert multiCMD._display.lost and not multiCMD._display.closed
		assert ended == []
		os.write(fd, b'after')
	finally:
		monkeypatch.undo()
		os.close(fd)
	assert path.read_bytes() == b''
	err = capfd.readouterr().err
	assert err.count(LOST) == 1 and len(lost_lines(err)) == 1


class WrappedFailingStdout(FailingStdout):
	'''The same with a flush() that goes by another name, as that of tempfile.NamedTemporaryFile's files does'''
	flush = lambda self: FailingStdout.flush(self)


@pytest.mark.parametrize('stdout, error', [
	pytest.param(FailingStdout, OSError(errno.EIO, 'Input/output error'), id='EIO'),
	# ( what paramiko's channel says once it is closed )
	pytest.param(FailingStdout, OSError('Socket is closed'), id='no errno'),
	pytest.param(WrappedFailingStdout, OSError(errno.ENOSPC, 'No space left on device'), id='wrapped flush'),
])
@pytest.mark.parametrize('kwargs', [{}, {'max_threads': 2}], ids=['serial', 'pool'])
def test_the_library_runs_every_command_when_stdout_fails(tmp_path, monkeypatch, capfd, kwargs, stdout, error):
	# a program that imports multiCMD, not quiet, on a stdout that fails ( hpcp's mkfs runs so ): 1.62 counted each command whose
	# header could not be written as failed ( -1 ) without running it, and a reader's failed line left a traceback
	fd = os.open(str(tmp_path / 'out'), os.O_WRONLY | os.O_CREAT)
	try:
		monkeypatch.setattr(sys, 'stdout', stdout(fd, error))
		tasks = multiCMD.run_commands([[sys.executable, '-c', 'print(%d)' % i] for i in range(4)], return_object=True, **kwargs)
	finally:
		monkeypatch.undo()
		os.close(fd)
	assert [(task.returncode, task.stdout) for task in tasks] == [(0, [str(i)]) for i in range(4)]
	err = capfd.readouterr().err
	assert err.count('multiCMD: cannot write to stdout') == 1 and len(lost_lines(err)) == 1


@pytest.mark.parametrize('call', ['bar', 'bar-fallback', 'join'])
def test_the_bar_and_the_failure_report_lose_the_output_when_stdout_fails(tmp_path, monkeypatch, capfd, call):
	# they wrote with a bare print() or sys.stdout.write(): a terminal that hung up raised OSError in the caller ( hpcp's bar )
	fd = os.open(str(tmp_path / 'out'), os.O_WRONLY | os.O_CREAT)
	try:
		monkeypatch.setattr(sys, 'stdout', FailingStdout(fd, OSError(errno.EIO, 'Input/output error')))
		if call == 'bar':
			for i in range(1, 4):
				multiCMD.print_progress_bar(i, 3)
		elif call == 'bar-fallback':
			# the plain line the bar falls back to when it cannot draw ( every fifth call )
			monkeypatch.setattr(multiCMD, 'get_terminal_size', lambda: 1 / 0)
			multiCMD.print_progress_bar(5, 10)
			multiCMD.print_progress_bar(10, 10)
		else:
			executor = multiCMD.AsyncExecutor(quiet=True)
			executor.run_command(['false'])
			executor.join()
			assert executor.get_return_codes() == [1]
	finally:
		monkeypatch.undo()
		os.close(fd)
	err = capfd.readouterr().err
	assert err.count('multiCMD: cannot write to stdout') == 1 and len(lost_lines(err)) == 1


@pytest.mark.parametrize('args, error', [
	(['--bogus'], 'unrecognized arguments: --bogus'),
	([], 'no commands given'),
	(['-e', '=x', 'true'], "-e/--env: invalid assignment '=x'"),
], ids=['unknown-option', 'no-command', 'bad-env'])
def test_a_usage_error_goes_through_the_stderr_door_and_ends_2(monkeypatch, args, error):
	# argparse wrote it to sys.stderr itself, and before Python 3.11 let a failed write end the run 1
	said = []
	monkeypatch.setattr(multiCMD, '_write_error', said.append)
	monkeypatch.setattr(sys, 'argv', ['mcmd'] + args)
	with pytest.raises(SystemExit) as ended:
		multiCMD._run_cli()
	assert ended.value.code == 2
	assert len(said) == 1
	# ( Python 3.14 colours the usage under FORCE_COLOR or PYTHON_COLORS=1 )
	text = re.sub(r'\x1b\[[0-9;]*m', '', said[0])
	assert text.startswith('usage: mcmd ')
	assert text.endswith('\nmcmd: error: ' + error)


@pytest.mark.parametrize('kwargs', [{}, {'max_threads': 2}], ids=['serial', 'pool'])
def test_the_library_runs_every_command_with_stdout_closed_at_start(monkeypatch, capfd, kwargs):
	# `prog >&-`: sys.stdout is None; the output is dropped silently
	with monkeypatch.context() as patch:
		patch.setattr(sys, 'stdout', None)
		codes = multiCMD.run_commands([[sys.executable, '-c', 'print(%d)' % i] for i in range(3)], return_code_only=True, **kwargs)
	assert codes == [0, 0, 0]
	assert capfd.readouterr().err == ''


@has_dev_full
def test_a_program_that_imports_multicmd_still_meets_the_failed_write_at_exit(tmp_path):
	# a library does not redirect its caller's stdout: what the failed write left in Python's buffer fails again at exit
	program = tmp_path / 'prog.py'
	program.write_text('import sys, multiCMD\nsys.stderr.write("CODES %s\\n" % multiCMD.run_commands([["true"]], return_code_only=True))\n')
	with open('/dev/full', 'w') as full:
		done = subprocess.run([sys.executable, str(program)], stdout=full, stderr=subprocess.PIPE,
			env=dict(os.environ, PYTHONPATH=str(MULTICMD_PY.parent)), timeout=20)
	err = done.stderr.decode()
	assert 'CODES [0]' in err and err.count('multiCMD: cannot write to stdout') == 1
	assert done.returncode == 120


# --- 1.64: no write of its own bypasses the two doors. Every write of multiCMD's own goes through the display's door ( stdout )
# or _write_error ( stderr )

def test_no_write_of_its_own_bypasses_the_two_doors():
	# 1.63 had four bare prints: format_bytes()'s two lines and the countdown prompt's two frames; 1.62 had 23, and
	# sys.stdout.write calls
	import ast
	tree = ast.parse(MULTICMD_PY.read_text(encoding='utf-8'))
	bare = []
	def visit(node, function):
		if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
			function = node.name
		if function != '_write_error':
			# print in any use: a call, or passed on as a value ( partial(print, ... ) )
			if isinstance(node, ast.Name) and node.id == 'print':
				bare.append((node.lineno, function, 'print'))
			# a write of its own to sys.stdout or sys.stderr ( the display writes through a local, in _Display._write )
			if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr in ('write', 'writelines') \
				and isinstance(node.func.value, ast.Attribute) and node.func.value.attr in ('stdout', 'stderr', '__stdout__', '__stderr__') \
				and isinstance(node.func.value.value, ast.Name) and node.func.value.value.id == 'sys':
				bare.append((node.lineno, function, 'sys.%s.write' % node.func.value.attr))
		for child in ast.iter_child_nodes(node):
			visit(child, function)
	visit(tree, None)
	assert bare == []


@pytest.mark.parametrize('kwargs, codes', [({}, [0]), ({'max_threads': 2}, [0, 0, 0, 0])], ids=['serial', 'pool'])
def test_a_sys_stdout_the_program_closed_loses_the_output_and_every_command_runs(tmp_path, monkeypatch, capfd, kwargs, codes):
	# 1.63 raised ValueError from a serial call without running its command, and a pool recorded -1 with a traceback
	closed = open(tmp_path / 'out', 'w')
	closed.close()
	commands = [['touch', str(tmp_path / ('ran%d' % i))] for i in range(len(codes))]
	with monkeypatch.context() as patch:
		patch.setattr(sys, 'stdout', closed)
		got = multiCMD.run_commands(commands, return_code_only=True, **kwargs)
		for i in range(1, 11):
			multiCMD.print_progress_bar(i, 10)
	assert got == codes
	assert all((tmp_path / ('ran%d' % i)).exists() for i in range(len(codes)))
	err = capfd.readouterr().err
	assert err.count('multiCMD: cannot write to stdout') == 1 and len(lost_lines(err)) == 1


def test_format_bytes_says_what_it_cannot_read_on_stderr(capsys):
	# 1.63 printed it to stdout, mixed into the data
	assert multiCMD.format_bytes('one gig', to_int=True) == 0
	out, err = capsys.readouterr()
	assert out == ''
	assert "Invalid size format" in err and 'Got: one gig' in err


@posix_only
def test_format_bytes_message_does_not_end_a_program_whose_reader_quit_with_120(tmp_path):
	# `prog | true`: 1.63's bare print waited in Python's buffer, and its flush at exit failed ( "Exception ignored", 120 )
	program = tmp_path / 'prog.py'
	program.write_text('import multiCMD\nmultiCMD.format_bytes("one gig", to_int=True)\n')
	read_end, write_end = os.pipe()
	os.close(read_end)
	try:
		done = subprocess.run([sys.executable, str(program)], stdout=write_end, stderr=subprocess.PIPE,
			env=dict(os.environ, PYTHONPATH=str(MULTICMD_PY.parent)), timeout=20)
	finally:
		os.close(write_end)
	assert done.returncode == 0
	assert b'Got: one gig' in done.stderr


@posix_only
@pytest.mark.parametrize('reader', ['quit', 'stays'])
def test_the_countdown_prompt_is_on_stderr_and_a_dead_stdout_raises_nothing(tmp_path, reader):
	# the person at the terminal answers it, not stdout's reader. 1.63 printed it to stdout: a dead one raised BrokenPipeError,
	# and `prog > log` hid the question and filled the log with its frames
	program = tmp_path / 'prog.py'
	program.write_text(
		'import os, sys, multiCMD\n'
		'print("Go on?")\n'
		'got = multiCMD.input_with_timeout_and_countdown(1, "Answer")\n'
		'sys.stderr.write("GOT %r\\n" % (got,))\n'
		'sys.stderr.flush()\n'
		'os._exit(0)\n')
	read_end, write_end = os.pipe()
	if reader == 'quit':
		os.close(read_end)
	# stdin: a pipe that stays open with nothing in it ( nobody answers )
	proc = subprocess.Popen([sys.executable, str(program)], stdin=subprocess.PIPE, stdout=write_end, stderr=subprocess.PIPE,
		env=dict(os.environ, PYTHONPATH=str(MULTICMD_PY.parent)))
	os.close(write_end)
	try:
		# ( its stderr is a few dozen bytes: it fits the pipe, and is read once the program has ended; a hang ends at the kill )
		proc.wait(20)
		err = proc.stderr.read().decode()
	finally:
		proc.stdin.close()
		if proc.poll() is None:
			proc.kill()
			proc.wait()
	assert 'GOT None\n' in err
	assert 'Answer [1 s, until ' in err
	if reader == 'stays':
		with os.fdopen(read_end) as out:
			assert out.read() == 'Go on?\n'
