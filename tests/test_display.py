import contextlib
import errno
import io
import sys
import threading
import time

import pytest

import multiCMD
from multiCMD import run_command


@pytest.fixture
def out(capsys, monkeypatch):
	'''What the display wrote ( pytest re-installs its own sys.stdout after fixtures, so read it through capsys )'''
	monkeypatch.setattr(multiCMD, '_stdout_isatty', lambda: False)
	class Captured:
		def getvalue(self):
			return capsys.readouterr().out
	return Captured()


def test_lines_are_written_newline_first(out):
	display = multiCMD._Display()
	display.lines(['a', 'b'])
	assert out.getvalue() == '\na\nb'


def test_message_starts_on_its_own_line(out):
	display = multiCMD._Display()
	display.message('header')
	display.lines(['a'])
	display.message('footer')
	assert out.getvalue() == 'header\n\na\nfooter\n'


def test_shut_at_exit_ends_an_open_line_once_and_a_finished_one_not_at_all(out):
	# the exit hook's, when it cut a command short: the last line of that command has no closing line, and the output ends
	# with a newline. ( The lines here are the main thread's, which a shut display still shows )
	display = multiCMD._Display()
	display.shut_at_exit(True)
	display.lines(['a', 'b'], ends_with_cr=True)
	assert display.redrawable
	display.shut_at_exit(True)
	assert not display.redrawable
	display.shut_at_exit(True)
	display.message('footer')
	assert out.getvalue() == '\na\nb\nfooter\n'


def test_shut_at_exit_leaves_the_line_open_when_the_exit_cut_nothing_short(out):
	# a line a command a Ctrl-C stopped left open, its caller writing on ( a traceback, a word of its own ): as in 1.81, the
	# exit adds no newline of its own after what the caller wrote
	display = multiCMD._Display()
	display.lines(['hello'])
	display.shut_at_exit(False)
	assert out.getvalue() == '\nhello'
	assert not display.at_line_start and display.shut


def test_shut_at_exit_gives_up_on_a_lock_that_stays_held(out, monkeypatch):
	# a write stuck on a stdout nobody reads holds the lock: the exit does not wait for it for good ( 0.05 s here; the
	# lower bound leaves room for a clock that ticks coarser than the wait, the upper one for a loaded host )
	monkeypatch.setattr(multiCMD, '_EXIT_START_WAIT', 0.05)
	display = multiCMD._Display()
	display.lines(['a'])
	with display.lock:
		began = time.monotonic()
		display.shut_at_exit(True)
		assert 0.04 < time.monotonic() - began < 5
	assert out.getvalue() == '\na'
	assert not display.at_line_start


def test_a_shut_display_shows_nothing_more_of_a_command_asked_for_before_the_exit(out):
	# 1.81 aborted at exit when a thread showing a command's output was inside a write to stdout as the interpreter
	# finalized. Once the exit hook has shut the display, a thread other than the main one writes only for a command of a call
	# the main thread is still waiting in ( from an atexit handler after the hook: _at_exit ). A write about no command from
	# such a thread is dropped too ( 1.82 showed it ): one that forgot its task= must not be the write a thread is frozen in.
	# The main thread's writes still show
	display = multiCMD._Display()
	before, late = multiCMD.Task(['before']), multiCMD.Task(['late'])
	late._at_exit = True
	def writes():
		display.lines(['cut'], task=before)
		display.message('cut too', task=before)
		display.lines(['late'], task=late)
		display.message('late too', task=late)
		display.message('about no command')
	display.shut_at_exit(False)
	thread = threading.Thread(target=writes)
	thread.start()
	thread.join()
	display.lines(['main'], task=before)
	display.message('about no command, from the main thread')
	assert out.getvalue() == '\nlate\nlate too\n\nmain\nabout no command, from the main thread\n'


@pytest.mark.parametrize('max_threads', [1, 2])
def test_a_call_waited_in_once_the_exit_began_shows_its_commands_and_shuts_the_display_at_its_end(out, max_threads):
	# a call an atexit handler after the hook makes on the main thread and waits in shows its commands ( one at a time, and a
	# pool ); once it is over its commands are from before now, as those the hook found: a thread of theirs that a stop or an
	# interrupt gave up on shows nothing more ( 1.82 showed it until the interpreter froze the thread )
	multiCMD._exiting = True
	# ( the hook has shut the display by then; the call's own end shuts it again, which the count below sees )
	display = multiCMD._display
	display.shut_at_exit(False)
	shuts = []
	shut_at_exit = display.shut_at_exit
	def count_shuts(end_line):
		shuts.append(end_line)
		shut_at_exit(end_line)
	display.shut_at_exit = count_shuts
	late = [sys.executable, '-c']
	tasks = multiCMD.run_commands([late + ['print("late-a")'], late + ['print("late-b")']], quiet=False,
		max_threads=max_threads, return_object=True)
	assert [task._at_exit for task in tasks] == [False, False]
	assert shuts == [False]
	def write():
		multiCMD._display.lines(['given up on'], task=tasks[0])
	thread = threading.Thread(target=write)
	thread.start()
	thread.join()
	text = out.getvalue()
	assert '\nlate-a\n' in text and '\nlate-b\n' in text and text.count('Process exited with return code 0') == 2, text
	assert 'given up on' not in text and text.endswith('\n'), text


def test_a_commands_two_closing_lines_are_written_as_one_that_a_shut_display_cannot_split(out):
	# 1.82 ( and 1.83's first build ) wrote the closing line of dashes and the `Process exited` line in two calls:
	# an exit that shut the display
	# between them ( on the thread that runs the command ) left the dashes without the line that tells how the command ended.
	# Here the display is shut as soon as the closing line of dashes has been written
	display = multiCMD._display
	message = display.message
	dashes = []
	def message_then_shut(text, *args, **kwargs):
		message(text, *args, **kwargs)
		if text.startswith('-' * 100):
			dashes.append(text)
			# ( the header's line of dashes is the first, the closing one the second )
			if len(dashes) == 2:
				display.shut_at_exit(False)
	display.message = message_then_shut
	thread = threading.Thread(target=multiCMD.run_command, args=([sys.executable, '-c', 'print("hi")'],),
		kwargs={'quiet': False})
	thread.start()
	thread.join()
	text = out.getvalue()
	assert text.count('-' * 100) == 2 and text.endswith('\nhi\n' + '-' * 100 + '\nProcess exited with return code 0\n'), text


def test_a_dry_run_once_the_exit_began_shows_its_line_but_not_through_an_executor(out):
	# A dry run of run_commands() writes its lines on the calling thread, which the interpreter never freezes inside a write:
	# they show, also with wait_for_return=False. An executor's threads write their dry run's lines, as they write its commands'
	# output ( they can be inside the write as the interpreter finalizes: 1.82 aborted the exit so ), so a call an atexit
	# handler after the hook makes through one runs quiet whole, a dry run included
	multiCMD._exiting = True
	multiCMD._display.shut_at_exit(False)
	multiCMD.run_commands([['dry-main-x']], dry_run=True, wait_for_return=False, quiet=False)
	executor = multiCMD.AsyncExecutor(max_threads=1, quiet=False)
	executor.run_commands([['dry-exec-x']], dry_run=True)
	executor.run_commands([[sys.executable, '-c', 'print("live-exec-x")']])
	executor.wait()
	text = out.getvalue()
	assert text == 'dry-main-x\n', text


def test_the_reports_of_join_and_of_a_dry_run_meet_the_same_rule(out):
	# join()'s report of a command and a dry run's line are about their commands as a command's own lines are: a thread other
	# than the main one that reports once the exit hook has shut the display ( a daemon thread that was waiting for them )
	# shows nothing of commands asked for before the exit, and the main thread's reports still show ( 1.81 showed both
	# whatever the thread: the write the abort at exit needs )
	executor = multiCMD.AsyncExecutor(max_threads=1, quiet=True)
	executor.run_commands([[sys.executable, '-c', 'raise SystemExit(3)']])
	executor.wait()
	def report():
		executor.join()
		multiCMD.run_commands([['dry-run-line']], dry_run=True, quiet=False)
	multiCMD._display.shut_at_exit(False)
	thread = threading.Thread(target=report)
	thread.start()
	thread.join()
	assert out.getvalue() == ''
	report()
	text = out.getvalue()
	assert 'failed with return code: 3' in text and 'dry-run-line' in text, text


def test_redraw_overwrites_the_last_cr_line(out):
	display = multiCMD._Display()
	display.lines(['10%'], ends_with_cr=True)
	display.lines(['20%'], replace_first=True, ends_with_cr=True)
	assert out.getvalue() == '\n10%\r20%'


def test_redraw_after_a_normal_line_starts_a_new_line(out):
	display = multiCMD._Display()
	display.lines(['10%'], ('[1] ', '', ''), ends_with_cr=True)
	display.lines(['other'], ('[2] ', '', ''))
	display.lines(['20%'], ('[1] ', '', ''), replace_first=True, ends_with_cr=True)
	assert out.getvalue() == '\n[1] 10%\n[2] other\n[1] 20%'


def test_two_progress_bars_share_the_last_line(out):
	display = multiCMD._Display()
	display.lines(['10%'], ('[1] ', '', ''), ends_with_cr=True)
	display.lines(['5%'], ('[2] ', '', ''), ends_with_cr=True)
	display.lines(['11%'], ('[1] ', '', ''), replace_first=True, ends_with_cr=True)
	assert out.getvalue() == '\n[1] 10%\n[2] 5%\r[1] 11%'


def test_a_finished_progress_line_stays(out):
	display = multiCMD._Display()
	display.lines(['50%'], ends_with_cr=True)
	display.lines(['100%'], replace_first=True)
	display.lines(['next'], replace_first=True)
	assert out.getvalue() == '\n50%\r100%\nnext'


def test_settle_protects_a_crlf_line(out):
	display = multiCMD._Display()
	display.lines(['a'], ends_with_cr=True)
	display.settle()
	display.lines(['b'], replace_first=True)
	assert out.getvalue() == '\na\nb'


def test_redraw_clears_the_rest_of_the_line_on_a_terminal(out, monkeypatch):
	monkeypatch.setattr(multiCMD, '_stdout_isatty', lambda: True)
	display = multiCMD._Display()
	display.lines(['100%'], ends_with_cr=True)
	display.lines(['5%'], replace_first=True)
	assert out.getvalue() == '\n100%\r5%\x1b[K'


def test_decor_wraps_each_line(out):
	display = multiCMD._Display()
	display.lines(['a'], ('[1] ', '<', '>'))
	display.message('m', ('[1] ', '<', '>'))
	assert out.getvalue() == '\n[1] <a>\n[1] <m>\n'


def test_decor_prefix_is_right_aligned():
	assert multiCMD._decor(3, 2, True, False) == ('[ 3] ', '', '')
	assert multiCMD._decor(3, 0, True, False) == ('[3] ', '', '')
	assert multiCMD._decor(3, 2, False, False) == ('', '', '')


def test_decor_colors_are_deterministic_and_spread():
	colors = [multiCMD._decor(i, 0, False, True)[1] for i in range(1, 11)]
	assert all(color.startswith('\x1b[38;2;') for color in colors)
	assert colors == [multiCMD._decor(i, 0, False, True)[1] for i in range(1, 11)]
	assert len(set(colors)) == 10
	assert multiCMD._decor(1, 0, False, True)[2] == '\x1b[0m'


def test_resolve_color(monkeypatch):
	monkeypatch.delenv('NO_COLOR', raising=False)
	monkeypatch.setattr(multiCMD, '_stdout_isatty', lambda: True)
	assert multiCMD._resolve_color(None, True) is True
	assert multiCMD._resolve_color(None, False) is False
	assert multiCMD._resolve_color(False, True) is False
	assert multiCMD._resolve_color(True, False) is True
	monkeypatch.setenv('NO_COLOR', '1')
	assert multiCMD._resolve_color(None, True) is False
	monkeypatch.setenv('NO_COLOR', '')
	assert multiCMD._resolve_color(None, True) is True
	monkeypatch.setattr(multiCMD, '_stdout_isatty', lambda: False)
	assert multiCMD._resolve_color(None, True) is False


def test_quote_command():
	assert multiCMD._quote_command(['echo', 'a b', "it's"]) == "echo 'a b' 'it'\"'\"'s'"
	assert multiCMD._quote_command('echo hi') == 'echo hi'


class FailingStdout:
	'''A stdout every write and flush of which fails with error'''
	def __init__(self, error):
		self.error = error
		self.writes = 0

	def write(self, text):
		self.writes += 1
		raise self.error

	def flush(self):
		raise self.error


@pytest.mark.parametrize('error, flag', [
	(BrokenPipeError(errno.EPIPE, 'Broken pipe'), 'closed'),
	(ConnectionResetError(errno.ECONNRESET, 'Connection reset by peer'), 'closed'),
	(OSError(errno.EIO, 'Input/output error'), 'lost'),
	(OSError(errno.ENOSPC, 'No space left on device'), 'lost'),
], ids=['EPIPE', 'ECONNRESET', 'EIO', 'ENOSPC'])
def test_a_failed_write_is_classified_once_where_it_is_written(monkeypatch, capfd, error, flag):
	# for mcmd and for a program that imports multiCMD alike: a reader that quit closes the display ( the calls that show
	# commands stop them ), anything else loses the output, said once on stderr; neither raises in the thread that wrote,
	# and every later write is dropped. 1.62 raised it there: a command whose header failed did not run, a reader died
	stdout = FailingStdout(error)
	monkeypatch.setattr(sys, 'stdout', stdout)
	display = multiCMD._Display()
	display.message('header')
	display.lines(['a'])
	display.message('footer')
	display.flush()
	assert (display.closed, display.lost) == (flag == 'closed', flag == 'lost')
	assert stdout.writes == 1
	assert display.lock.acquire(False)
	err = capfd.readouterr().err
	if flag == 'closed':
		assert err == ''
	else:
		assert err.count('multiCMD: cannot write to stdout') == 1 and len(err.splitlines()) == 1


@pytest.mark.parametrize('error', [errno.EPIPE, errno.ENOSPC], ids=['EPIPE', 'ENOSPC'])
def test_a_stdout_that_failed_takes_no_output_from_the_next_one(monkeypatch, capfd, error):
	# a program whose stdout failed captures what a command shows ( contextlib.redirect_stdout ), or writes on to a log: up to 1.85
	# nothing of any later call showed there
	failing, healthy = FailingStdout(OSError(error, 'failed')), io.StringIO()
	monkeypatch.setattr(sys, 'stdout', failing)
	run_command(['echo', 'lost'])
	assert multiCMD._display.closed or multiCMD._display.lost
	with contextlib.redirect_stdout(healthy):
		# ( a call of its own, that prints for longer than a command's last words: it is not stopped for the reader of the other )
		task = run_command(['sh', '-c', 'echo shown; sleep 1.2; echo too; sleep 0.1; echo end'], return_object=True)
		assert not multiCMD._display.closed and not multiCMD._display.lost
	assert task.returncode == 0 and '\nshown\ntoo\nend\n' in healthy.getvalue()
	# back at the first: it is asked no more, and nothing is said twice
	run_command(['echo', 'lost'])
	assert failing.writes == 1 and capfd.readouterr().err.count('cannot write to stdout') == (error == errno.ENOSPC)


@pytest.mark.parametrize('error', [errno.EPIPE, errno.ENOSPC], ids=['EPIPE', 'ENOSPC'])
def test_a_failed_write_is_held_against_the_stream_that_failed(monkeypatch, capfd, error):
	# another thread puts its own stdout in place while a write waits in one that then fails: that one's output is not lost with it
	healthy = io.StringIO()
	class FailsOnceReplaced(FailingStdout):
		def write(self, text):
			monkeypatch.setattr(sys, 'stdout', healthy)
			super().write(text)
	monkeypatch.setattr(sys, 'stdout', FailsOnceReplaced(OSError(error, 'failed')))
	display = multiCMD._Display()
	display.message('lost')
	assert not display.closed and not display.lost
	display.message('shown')
	assert healthy.getvalue() == 'shown\n'


def test_flush_meets_the_same_rule(monkeypatch):
	# what argparse left in the buffer: main()'s final flush goes through the display
	class FlushFails:
		def write(self, text):
			pass

		def flush(self):
			raise OSError(errno.ENOSPC, 'No space left on device')
	monkeypatch.setattr(sys, 'stdout', FlushFails())
	display = multiCMD._Display()
	display.flush()
	assert display.lost and not display.closed
	assert display.lock.acquire(False)


def test_text_the_stdout_encoding_cannot_take_is_written_with_backslash_escapes(monkeypatch):
	# a command's output with an accent, on an ASCII stdout ( Python 3.6 in a C locale ): UnicodeEncodeError killed its reader
	raw = io.BytesIO()
	stdout = io.TextIOWrapper(raw, encoding='ascii', errors='strict', write_through=True)
	monkeypatch.setattr(sys, 'stdout', stdout)
	display = multiCMD._Display()
	display.message('header')
	display.lines(['caf\u00e9', 'plain'])
	assert raw.getvalue() == b'header\n\ncaf\\xe9\nplain'
	assert not display.lost


def test_a_stdout_that_is_none_drops_the_output_silently(monkeypatch, capfd):
	# `mcmd ... >&-` ( and pythonw ): print() ignores it, and so does the display, so every command runs
	monkeypatch.setattr(sys, 'stdout', None)
	display = multiCMD._Display()
	display.message('header')
	display.lines(['a'])
	display.flush()
	assert not display.lost and not display.closed
	assert capfd.readouterr() == ('', '')


def test_losing_the_output_twice_says_so_once(capfd):
	# two writers that both met the failure ( a bar frame racing a live line, in a library program ): the second finds the
	# output already lost, and says nothing
	display = multiCMD._Display()
	display.lose(OSError(errno.EIO, 'Input/output error'))
	display.lose(OSError(errno.ENOSPC, 'No space left on device'))
	err = capfd.readouterr().err
	assert display.lost
	assert err.count('multiCMD: cannot write to stdout') == 1 and '[Errno %d]' % errno.EIO in err and len(err.splitlines()) == 1
