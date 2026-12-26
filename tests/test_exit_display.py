'''
What a program shows as it exits: the exit hook shuts the display for the commands asked for before the exit, so that no
thread of theirs is inside a write to stdout as the interpreter finalizes ( one frozen there holds the stream's lock, and the
interpreter's last flush aborts the process ), and it ends the last line when the exit cut such a command short. What a later
`atexit` handler asks for shows only while the main thread waits for it, or when the main thread writes it itself ( a dry
run's lines, join()'s report ). Each case runs a program of its own.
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


def _run_program(code, args=(), slow=False, interrupt_at=None):
	'''
	One run of the program code ( python -c code PACKAGE_ROOT args... ): ( exit status, stdout, the end of stderr ), or None
	for a run that did not end within 60 s. Its stdout is read as it comes, or slowly ( slow: as below ). interrupt_at: the
	test sends the program SIGINT once stdout holds this whole line ( bytes; None: never )
	'''
	fd, write = os.pipe()
	try:
		if slow and sys.platform.startswith('linux'):
			# before the program can write: Linux 3.10 ( CentOS 7's ) refuses with EBUSY to make a pipe smaller than what it
			# holds
			import fcntl
			fcntl.fcntl(fd, _F_SETPIPE_SZ, _SLOW_CHUNK)
		proc = subprocess.Popen([sys.executable, '-c', code, str(PACKAGE_ROOT)] + list(args), stdout=write,
			stderr=subprocess.PIPE)
	except BaseException:
		os.close(fd)
		raise
	finally:
		os.close(write)
	try:
		data = bytearray()
		# ( 60 s: a run takes about 1 s; one that hangs gives no result, which the test counts )
		deadline = time.monotonic() + 60
		while True:
			left = deadline - time.monotonic()
			if left <= 0 or not select.select([fd], [], [], left)[0]:
				return None
			chunk = os.read(fd, _SLOW_CHUNK if slow else 65536)
			if not chunk:
				break
			data += chunk
			if interrupt_at is not None and b'\n' + interrupt_at + b'\n' in data[-len(chunk) - len(interrupt_at) - 2:]:
				proc.send_signal(signal.SIGINT)
				interrupt_at = None
			if slow:
				time.sleep(_SLOW_DELAY)
		proc.wait(30)
		return proc.returncode, bytes(data), proc.stderr.read().decode(errors='replace')[-300:]
	finally:
		if proc.poll() is None:
			proc.kill()
		proc.wait()
		os.close(fd)
		proc.stderr.close()


def _side_by_side(runs, *args, **kwargs):
	'''runs runs of _run_program( *args, **kwargs ) at once: their results, None for one that did not end'''
	results = [None] * runs
	def run(i):
		results[i] = _run_program(*args, **kwargs)
	threads = [threading.Thread(target=run, args=(i,)) for i in range(runs)]
	for thread in threads:
		thread.start()
	for thread in threads:
		thread.join()
	return results


def _run_read_slowly(results):
	'''One run of _FLOOD, its stdout read slowly: ( exit status, stdout's last byte, the end of stderr ) into results'''
	result = _run_program(_FLOOD, slow=True)
	if result is not None:
		code, out, err = result
		results.append((code, out[-1:], err))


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
command = ['sh', '-c', 'echo hello; exec sleep 30']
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

# ( exec: a bash that is /bin/sh and waits for a child can die of the stop's SIGTERM, 10 ms after its SIGINT )
_CLI_COMMAND = "sh -c 'echo hello; exec sleep 30'"


@pytest.mark.skipif(signal.getsignal(signal.SIGINT) == signal.SIG_IGN, reason='SIGINT is ignored here')
@pytest.mark.parametrize('case, tail', [
	# mcmd, one command, and two at once ( a pool ): the closing lines of what the Ctrl-C stopped, then mcmd's word
	('cli1', 'Process exited with return code -2\n\nInterrupted\n'),
	('cli2', 'Process exited with return code -2\n\nInterrupted\n'),
	# a program that lets the interrupt out: the traceback ( on stderr ) follows them
	('lib1', 'KeyboardInterrupt\n'),
	('lib2', 'KeyboardInterrupt\n'),
	# a program that catches it and prints a word of its own
	('libc', 'Process exited with return code -2\nstopped\n'),
])
def test_what_a_ctrl_c_leaves_on_the_screen(case, tail):
	# The exit adds no empty line after what the caller of a stopped command writes. Up to 1.84 a serial run's command left its
	# line open and showed no closing lines ( `hellostopped` ), where a pool's showed them. stdout and stderr on one pipe, as a
	# terminal shows them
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
		# the closing lines and then the traceback, with nothing between
		assert 'return code -2\nTraceback' in text, text[-300:]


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


# ---- a later atexit handler's commands show only while the main thread waits for them ( 1.83 )

# A whole line the command's escaped child prints ( 60 bytes )
_ESCAPED_LINE = b'0123456789' * 6

# late() runs after multiCMD's exit hook, as _LATE's does. Each mode is a way 1.82 left a thread other than the main one
# inside a write to stdout as the interpreter finalized, for a command the main thread asked for from late() ( the design
# check's table ); a command asked for before the exit prints meanwhile, as in _LATE
_LATE_SHAPES = r'''
import atexit, sys, time
mode = sys.argv[2]
FLOOD = ['sh', '-c', 'i=0; while [ $i -lt 20000 ]; do echo late-$i; i=$((i+1)); done']
# a command whose child, in a session of its own, so that the stop does not reach it, prints 400,000 whole lines ( SIGPIPE
# as the default ends it quietly once nobody reads )
ESCAPED = [sys.executable, '-c', 'import os, signal, sys, time\nif os.fork() == 0:\n\tos.setsid()\n'
	'\tsignal.signal(signal.SIGPIPE, signal.SIG_DFL)\n\tos.execvp("sh", ["sh", "-c", "yes " + sys.argv[1] + " | head -n 400000"])\n'
	'time.sleep(30)', sys.argv[-1]]
def late():
	if mode in ('nowait', 'nowait0'):
		multiCMD.run_commands([FLOOD], quiet=False, wait_for_return=False)
	elif mode == 'executor':
		multiCMD.AsyncExecutor(max_threads=2, quiet=False).run_commands([FLOOD])
	elif mode == 'ctrlc':
		# waited for, until the test's SIGINT stops it while the escaped child still prints: the program leaves as soon as
		# the call has raised
		try:
			multiCMD.run_command(ESCAPED, quiet=False)
		except KeyboardInterrupt:
			pass
	if mode in ('nowait', 'executor'):
		# the handler goes on with work of its own while their output is shown
		time.sleep(0.03)
atexit.register(late)
sys.path.insert(0, sys.argv[1])
import multiCMD
early = multiCMD.run_commands([['sh', '-c', 'while :; do echo early; sleep 0.002; done']], quiet=False,
	wait_for_return=False, return_object=True)
# the program exits once that command has printed ( 60 s: one that never prints does not leave it waiting for good )
deadline = time.monotonic() + 60
while not early[0].stdout and time.monotonic() < deadline:
	time.sleep(0.01)
'''


@pytest.mark.parametrize('mode, slow, runs', [
	# not waited for, the handler pausing 30 ms, stdout read slowly and as it comes
	('nowait', True, 4),
	('nowait', False, 16),
	# not waited for, no pause. Python 3.9.6 on macOS ( Xcode's ) dies of SIGSEGV in about 8% of such exits, the command's
	# threads starting as the interpreter finalizes, with 1.83 and 1.82 alike ( 3.11 and 3.12 there, and Linux, none ): an
	# open finding of 1.83's build
	pytest.param('nowait0', False, 24, marks=pytest.mark.skipif(sys.platform == 'darwin' and sys.version_info < (3, 10),
		reason='Python before 3.10 on macOS can crash as it exits while a thread starts a command ( 3.9.6 measured, 3.10 not )')),
	# an executor not waited for
	('executor', True, 4),
	# waited for, a Ctrl-C ends the call while the command's escaped child prints
	pytest.param('ctrlc', True, 3, marks=pytest.mark.skipif(signal.getsignal(signal.SIGINT) == signal.SIG_IGN,
		reason='SIGINT is ignored here')),
])
def test_commands_a_later_atexit_handler_asks_for_do_not_abort_the_exit(mode, slow, runs):
	# 1.83 shows such a call's commands only while the main thread waits in it: one not waited for runs quiet, and a waited
	# one shuts the display again as it ends. 1.82 aborted ( SIGABRT, return code -6 here: `_enter_buffered_busy` ) in these
	# runs, or left the last line open. The runs of a mode are made at once because fewer at once fail less, and their number
	# is counted from the share of runs 1.82 failed, so that it passes a mode by chance about 1 time in 400 or less ( the
	# shares and their runs: docs/lessons-full.md, 2026-12-14 )
	args = [mode] + ([_ESCAPED_LINE.decode()] if mode == 'ctrlc' else [])
	results = _side_by_side(runs, _LATE_SHAPES, args, slow=slow, interrupt_at=_ESCAPED_LINE if mode == 'ctrlc' else None)
	assert None not in results, results
	for code, out, err in results:
		assert code == 0, (code, err, out[-300:])
		# ( after a Ctrl-C the command's closing lines, or a last line of the child's that its reader held as they were written )
		assert out.endswith(b'\n') or mode == 'ctrlc' and out.endswith(b'\n' + _ESCAPED_LINE), out[-300:]
		assert mode != 'ctrlc' or b'\nProcess exited with return code ' in out, out[-300:]


# A later handler's calls that no longer show their commands live: an executor's, waited for or not ( a dry run through it
# included ), and commands not waited for that the handler joins itself. The main thread's report of the executor ( join() )
# still shows, and so do the lines of a dry run of run_commands(), which the main thread writes
_LATE_QUIET = r'''
import atexit, sys
def late():
	executor = multiCMD.AsyncExecutor(max_threads=2, quiet=False)
	executor.run_commands([['echo', 'late-x'], ['sh', '-c', 'echo late-y; exit 3']])
	executor.wait()
	multiCMD.run_commands([['echo', 'late-z']], quiet=False, wait_for_return=False)
	multiCMD.join_threads()
	executor.join()
	executor.run_commands([['echo', 'late-dry-exec']], dry_run=True)
	executor.wait()
	multiCMD.run_commands([['echo', 'late-dry']], quiet=False, dry_run=True, wait_for_return=False)
	print('done', flush=True)
atexit.register(late)
sys.path.insert(0, sys.argv[1])
import multiCMD
'''


def test_a_later_atexit_handlers_executor_and_joined_commands_show_nothing_live():
	# 1.82 showed all of them live ( and could abort the exit as they did: the test above ). They run as asked, and the report
	# and the lines of a dry run of run_commands() still show, as the main thread writes them
	result = _run_program(_LATE_QUIET)
	assert result is not None
	code, out, err = result
	out = out.decode(errors='replace')
	assert code == 0, err
	assert 'Running command' not in out and 'late-x' not in out and 'late-z' not in out and 'late-dry-exec' not in out, out
	assert 'failed with return code: 3\nStdout:\nlate-y\n' in out and '\necho late-dry\n' in out, out
	assert out.endswith('\ndone\n'), out


# A command's closing line held, on the thread that runs the command, until the exit hook has run ( released by a handler
# that runs after the hook ): the hook begins while the command's output is over and its closing lines are not yet written
_WINDOW = r'''
import atexit, sys, threading
held, release = threading.Event(), threading.Event()
atexit.register(release.set)
sys.path.insert(0, sys.argv[1])
import multiCMD
real_message = multiCMD._Display.message
dashes = []
def message(self, text, *args, **kwargs):
	if text.startswith('-' * 100) and threading.current_thread() is not threading.main_thread():
		dashes.append(text)
		# ( the header's line of dashes is the first, the closing one the second, which has its `Process exited` line in it )
		if len(dashes) == 2:
			held.set()
			release.wait(20)
	return real_message(self, text, *args, **kwargs)
multiCMD._Display.message = message
threading.Thread(target=multiCMD.run_command, args=(['echo', 'hi'],), kwargs={'quiet': False}, daemon=True).start()
held.wait(20)
'''


def test_an_exit_between_a_commands_output_and_its_closing_lines_ends_the_line():
	# 1.81 and 1.82 left stdout without a final newline here in 40 of 40 runs: the command had left the registries the hook
	# reads before its closing lines. 1.83 writes them before it leaves: the hook finds it, drops them and ends the line
	result = _run_program(_WINDOW)
	assert result is not None
	code, out, err = result
	assert code == 0, err
	assert out.endswith(b'\nhi\n') and b'Process exited' not in out, out


# A command from an object's __del__ as the interpreter finalizes, after every atexit handler ( what it needs is bound to the method, as
# the names of a module may be gone by then )
_FROM_A_DEL = r'''
import os, sys
sys.path.insert(0, sys.argv[1])
import multiCMD
class Cleanup:
	def __del__(self, run=multiCMD.run_commands, write=os.write, options=eval(sys.argv[2]), path=sys.argv[3]):
		tasks = run([['touch', path]] * 2, quiet=True, return_object=True, **options)
		write(1, repr([task.returncode for task in tasks]).encode())
keep = Cleanup()
'''


@pytest.mark.parametrize('options', [{}, {'max_threads': 2}, {'wait_for_return': False}], ids=['serial', 'pool', 'not waited for'])
def test_a_command_from_a_del_as_the_interpreter_ends_fails_and_the_program_ends(tmp_path, options):
	# no thread runs then: Python 3.12 and later refuse to start one, and before that the program waited for it for good
	result = _run_program(_FROM_A_DEL, (repr(options), str(tmp_path / 'ran')))
	assert result is not None, 'the program did not end'
	assert result[:2] == (0, b'[-1, -1]') and not (tmp_path / 'ran').exists(), result
