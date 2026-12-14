'''
What a program shows as it exits ( 1.82 ): the exit hook shuts the display for the commands asked for before the exit, so
that no thread of theirs is inside a write to stdout as the interpreter finalizes ( one frozen there holds the stream's lock,
and the interpreter's last flush aborts the process ), and it ends the last line when the exit cut such a command short.
Each case runs a program of its own.
'''
import os
import select
import signal
import subprocess
import sys
import threading
import time

import pytest

from conftest import MULTICMD_PY, PACKAGE_ROOT, pid_gone

pytestmark = pytest.mark.skipif(os.name != 'posix', reason='POSIX shells, pipes and signals')

# Linux's fcntl to set a pipe's size ( F_SETPIPE_SZ; Python 3.10 names it ): a small pipe keeps a writer inside its write
_F_SETPIPE_SZ = 1031


# ---- a stdout read slowly

# A finished command whose background child floods its output: the command has exited, so the exit hook kills nothing ( what
# it left running is left alone, by design ) while its output is still being shown, and the program leaves with the thread
# that shows it inside a write to a stdout the test reads slowly. 200,000 lines of 65 bytes are 13 MB: more than the slow
# reader takes in the run, so the flood lasts past the exit ( and ends with the program, by SIGPIPE )
_FLOOD = r'''
import sys, time
sys.path.insert(0, sys.argv[1])
import multiCMD
line = '0123456789' * 6 + '0123'
multiCMD.run_commands([['sh', '-c', '( yes %s | head -n 200000 ) &' % line]], quiet=False, wait_for_return=False)
# ( 0.5 s: the thread that shows the flood is writing well before then, a few ms after the start )
time.sleep(0.5)
'''

# How the test reads: 4 KB a millisecond, about 4 MB a second. A write of the 64 KB a reader takes at once then waits about
# 16 ms for room, so the thread that shows the flood is inside a write nearly all the time, and the exit hook's wait for the
# display's lock ( at most 1 s ) ends within one such write
_SLOW_CHUNK = 4096
_SLOW_DELAY = 0.001


def _run_read_slowly(results):
	'''One run of _FLOOD, its stdout read slowly: ( exit status, stdout's last byte, the end of stderr ) into results'''
	fd, write = os.pipe()
	try:
		if sys.platform.startswith('linux'):
			# before the program can write: Linux 3.10 ( CentOS 7's ) refuses with EBUSY to make a pipe smaller than what it
			# holds
			import fcntl
			fcntl.fcntl(fd, _F_SETPIPE_SZ, _SLOW_CHUNK)
		proc = subprocess.Popen([sys.executable, '-c', _FLOOD, str(PACKAGE_ROOT)], stdout=write, stderr=subprocess.PIPE)
	except BaseException:
		os.close(fd)
		raise
	finally:
		os.close(write)
	try:
		last = b''
		# ( 60 s: a run takes about 1 s; one that hangs puts no result in, which the test counts )
		deadline = time.monotonic() + 60
		while True:
			left = deadline - time.monotonic()
			if left <= 0 or not select.select([fd], [], [], left)[0]:
				return
			data = os.read(fd, _SLOW_CHUNK)
			if not data:
				break
			last = data[-1:]
			time.sleep(_SLOW_DELAY)
		proc.wait(30)
		results.append((proc.returncode, last, proc.stderr.read().decode(errors='replace')[-300:]))
	finally:
		if proc.poll() is None:
			proc.kill()
		proc.wait()
		os.close(fd)
		proc.stderr.close()


def test_an_exit_while_a_slow_stdout_is_written_to_neither_aborts_nor_leaves_the_last_line_open():
	# 1.81: the reader thread, frozen inside its write by the interpreter's finalization, held stdout's lock, and the
	# interpreter's last flush aborted the process ( SIGABRT, `_enter_buffered_busy` ); 1.81 ended the last line only when
	# it killed a command, so a run that did not abort ended mid-line. 1.81 aborted in 144 of 144 such runs ( Python 3.6,
	# 3.11 and 3.14, one at a time and six at once ): 3 runs, side by side, fail on it about surely, and give a rare abort
	# three chances to show
	results = []
	runs = [threading.Thread(target=_run_read_slowly, args=(results,)) for _ in range(3)]
	for run in runs:
		run.start()
	for run in runs:
		run.join()
	assert len(results) == 3
	assert [(code, last) for code, last, _ in results] == [(0, b'\n')] * 3, results


# A command still registered as the exit hook begins, outside any call ( as a second Ctrl-C leaves one: its call has
# returned ), under a line its output left open: the hook kills it and ends the line, as 1.81 did for what it killed
_REGISTERED = r'''
import subprocess, sys
sys.path.insert(0, sys.argv[1])
import multiCMD
multiCMD._display.lines(['hello'])
proc, pgid = multiCMD._spawn(['sleep', '30'], subprocess.DEVNULL, subprocess.DEVNULL)
multiCMD._register(proc, pgid)
print(proc.pid, file=sys.stderr, flush=True)
'''


def test_the_exit_ends_the_line_of_a_command_it_kills_that_no_call_holds():
	proc = subprocess.run([sys.executable, '-c', _REGISTERED, str(PACKAGE_ROOT)], stdout=subprocess.PIPE,
		stderr=subprocess.PIPE, universal_newlines=True, timeout=30)
	assert proc.returncode == 0, proc.stderr
	assert proc.stdout == '\nhello\n'
	assert pid_gone(proc.stderr.split()[0])


# The same, with a Ctrl-C landing in the hook's kill ( a second one, as the command is waited for ): the hook's own step is
# interrupted before it has stopped anything
_INTERRUPTED = _REGISTERED + r'''
def interrupted():
	raise KeyboardInterrupt
multiCMD._kill_registered = interrupted
'''


def test_an_interrupt_in_the_exit_hook_still_kills_the_command_and_ends_the_line():
	# the hook sends SIGKILL at once to what is still registered, ends the line ( the command it could not stop is cut short as
	# one it killed is ), and lets the interrupt out: the interpreter reports it on stderr, and the program leaves
	proc = subprocess.run([sys.executable, '-c', _INTERRUPTED, str(PACKAGE_ROOT)], stdout=subprocess.PIPE,
		stderr=subprocess.PIPE, universal_newlines=True, timeout=30)
	assert proc.stdout == '\nhello\n', proc.stderr
	assert 'KeyboardInterrupt' in proc.stderr, proc.stderr
	assert pid_gone(proc.stderr.split()[0])


# ---- a Ctrl-C

_LIB = r'''
import sys
sys.path.insert(0, sys.argv[1])
import multiCMD
case = sys.argv[2]
command = ['sh', '-c', 'echo hello; sleep 30']
try:
	if case == 'lib2':
		multiCMD.run_commands([command, command], quiet=False, max_threads=2)
	else:
		multiCMD.run_command(command, quiet=False)
except KeyboardInterrupt:
	if case != 'libc':
		raise
	print('stopped')
	sys.exit(1)
'''

_CLI_COMMAND = "sh -c 'echo hello; sleep 30'"


@pytest.mark.skipif(signal.getsignal(signal.SIGINT) == signal.SIG_IGN, reason='SIGINT is ignored here')
@pytest.mark.parametrize('case, tail', [
	# mcmd, one command ( on the main thread ), and two at once ( a pool, whose commands' closing lines show )
	('cli1', 'hello\nInterrupted\n'),
	('cli2', 'Process exited with return code -2\n\nInterrupted\n'),
	# a program that lets the interrupt out: the traceback ( on stderr ) follows the open line
	('lib1', 'KeyboardInterrupt\n'),
	('lib2', 'KeyboardInterrupt\n'),
	# a program that catches it and prints a word of its own on the open line
	('libc', 'hellostopped\n'),
])
def test_a_ctrl_c_leaves_the_screen_as_1_81_did(case, tail):
	# A command a Ctrl-C stopped leaves its line open, and its caller writes on: the exit adds no empty line after that ( an
	# exit that ended the line whenever it found one open did so in four of the design check's five cases ). The tails are
	# 1.81's. stdout and stderr on one pipe, as a terminal shows them
	if case.startswith('cli'):
		argv = [sys.executable, str(MULTICMD_PY)] + (['-m', '2', _CLI_COMMAND, _CLI_COMMAND] if case == 'cli2' else [_CLI_COMMAND])
	else:
		argv = [sys.executable, '-c', _LIB, str(PACKAGE_ROOT), case]
	read, write = os.pipe()
	proc = subprocess.Popen(argv, stdout=write, stderr=write)
	os.close(write)
	data = b''
	try:
		# each command's hello twice: its header names it, then it prints it
		want = 4 if case in ('cli2', 'lib2') else 2
		deadline = time.monotonic() + 20
		while data.count(b'hello') < want:
			assert time.monotonic() < deadline, data
			if select.select([read], [], [], 0.1)[0]:
				chunk = os.read(read, 65536)
				assert chunk, (proc.wait(), data)
				data += chunk
		# ( 0.3 s on: the interrupt lands in the call's wait, as a person's does )
		time.sleep(0.3)
		proc.send_signal(signal.SIGINT)
		# ( 30 s: the commands' own sleep; an interrupt that stops nothing fails here )
		deadline = time.monotonic() + 30
		while True:
			assert time.monotonic() < deadline, data
			if select.select([read], [], [], 0.1)[0]:
				chunk = os.read(read, 65536)
				if not chunk:
					break
				data += chunk
		proc.wait(10)
	finally:
		if proc.poll() is None:
			proc.kill()
			proc.wait()
		os.close(read)
	text = data.decode(errors='replace')
	assert proc.returncode != 0
	assert text.endswith(tail) and not text.endswith('\n\n'), text[-300:]
	if case == 'lib1':
		# the open line and then the traceback, with nothing between
		assert 'helloTraceback' in text, text[-300:]


# ---- commands run from an atexit handler that comes after multiCMD's

# Registered before multiCMD is imported, late() runs after multiCMD's exit hook. Meanwhile a command asked for before the
# exit goes on printing: one whose background child prints a line every 2 ms for about 4 s ( left alone by the hook ), and
# one that prints until the hook kills it
_LATE = r'''
import atexit, os, sys, time
def late():
	multiCMD.run_command(['echo', 'late-serial'], quiet=False)
	# ( 0.2 s: room for about a hundred of the background child's lines )
	time.sleep(0.2)
	multiCMD.run_commands([['echo', 'late-a'], ['echo', 'late-b']], max_threads=2, quiet=False)
atexit.register(late)
sys.path.insert(0, sys.argv[1])
import multiCMD
multiCMD.run_commands([['sh', '-c', 'while :; do echo early; sleep 0.002; done']], quiet=False, wait_for_return=False)
multiCMD.run_commands([['sh', '-c', '( i=0; while [ $i -lt 1500 ]; do echo left; sleep 0.002; i=$((i+1)); done ) &']],
	quiet=False, wait_for_return=False)
# the program exits once the test has read a line of each, and made go ( 60 s: a test that fails does not leave it waiting )
deadline = time.monotonic() + 60
while not os.path.exists(sys.argv[2]) and time.monotonic() < deadline:
	time.sleep(0.01)
'''


def test_commands_run_from_a_later_atexit_handler_show_and_earlier_ones_no_longer_do(tmp_path):
	# 1.81: the earlier commands' output went on among the later ones' ( in 18 to 20 of 20 runs without the handler's pause );
	# now it stops at multiCMD's hook, and what the handler runs shows whole
	go = tmp_path / 'go'
	proc = subprocess.Popen([sys.executable, '-c', _LATE, str(PACKAGE_ROOT), str(go)], stdout=subprocess.PIPE,
		stderr=subprocess.PIPE)
	try:
		fd = proc.stdout.fileno()
		data = b''
		# a whole line of each is shown ( the words are in the commands' headers too ): both are printing as the program goes
		# on to exit, with no clock in it
		deadline = time.monotonic() + 60
		while b'\nearly\n' not in data or b'\nleft\n' not in data:
			assert time.monotonic() < deadline, data
			if select.select([fd], [], [], 0.1)[0]:
				chunk = os.read(fd, 65536)
				assert chunk, (proc.wait(), data)
				data += chunk
		os.mkdir(go)
		rest, err = proc.communicate(timeout=60)
	finally:
		if proc.poll() is None:
			proc.kill()
			proc.wait()
		proc.stdout.close()
		proc.stderr.close()
	assert proc.returncode == 0, err
	out = (data + rest).decode(errors='replace')
	assert '\nearly\n' in out and '\nleft\n' in out
	late = out[out.index('late-serial'):]
	assert 'early' not in late and 'left' not in late, late
	for word in ('late-serial', 'late-a', 'late-b'):
		assert '\n' + word + '\n' in late, late
	assert late.count('Process exited with return code 0') == 3 and late.endswith('\n'), late
