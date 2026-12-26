import os
import sys
import time
from fractions import Fraction

import pytest

from multiCMD import AsyncExecutor, join_threads, run_command, run_commands


def test_echo_stdout_list():
	assert run_command(["echo", "hello"], quiet=True) == ["hello"]


def test_string_command_form():
	assert run_command("echo hello", quiet=True) == ["hello"]


def test_a_path_and_bytes_in_a_list_are_the_path_they_stand_for(tmp_path):
	# up to 1.84 the command got their repr: `rm -f` of a Path returned 0 and the file stayed
	kept, gone = tmp_path / 'kept', tmp_path / 'gone'
	kept.touch()
	gone.touch()
	assert run_command(['rm', '-f', gone], quiet=True, return_code_only=True) == 0
	assert [path.name for path in tmp_path.iterdir()] == ['kept']
	assert run_command(['ls', os.fsencode(str(kept)), kept], quiet=True) == [str(kept)] * 2
	assert run_command(['printf', '%s|', 1, 2.5, None, True, Fraction(1, 2)], quiet=True) == ['1|2.5|None|True|1/2|']


def test_dry_run_empty():
	assert run_command(["echo", "hello"], dry_run=True, quiet=True) == []


def test_return_code_only_success_and_failure():
	assert run_command(["echo", "hello"], return_code_only=True, quiet=True) == 0
	assert run_command(["false"], return_code_only=True, quiet=True) == 1


def test_return_object():
	task = run_command(["echo", "hello"], return_object=True, quiet=True)
	assert task.returncode == 0
	assert task.stdout == ["hello"]
	assert task.stderr == []


def test_with_stderr_merged():
	# python writes to stderr
	out = run_command(
		["python3", "-c", "import sys; sys.stderr.write('e\\n'); print('o')"],
		quiet=True,
		with_stdErr=True,
	)
	assert "o" in out
	assert "e" in out


@pytest.mark.slow
def test_timeout_silent_command():
	result = run_command(["sleep", "2"], timeout=0.3, quiet=True, with_stdErr=False)
	assert "Timeout!" not in result
	result = run_command(["sleep", "2"], timeout=0.3, quiet=True, with_stdErr=True)
	assert "Timeout!" in "\n".join(result)
	task = run_command(
		["sleep", "2"], timeout=0.3, quiet=True, return_object=True
	)
	assert task.returncode == 124
	assert task.stderr and task.stderr[-1].strip().startswith("Timeout!")


@pytest.mark.parametrize('how', ['serial', 'pool', 'fire-and-forget', 'executor'])
def test_a_timeout_that_is_no_number_is_refused_before_anything_runs_and_none_is_no_timeout(tmp_path, how):
	# up to 1.84 it was met at the first look at the running command: a serial call killed the command and raised TypeError, and a
	# pool's workers died of it one by one, with the call returning as usual
	def run(timeout):
		commands = [['touch', str(tmp_path / f'{timeout}{i}')] for i in range(3)]
		if how == 'executor':
			executor = AsyncExecutor(max_threads=2, timeout=timeout)
			tasks = executor.run_commands(commands)
			executor.wait()
		else:
			tasks = run_commands(commands, timeout=timeout, max_threads=2 if how == 'pool' else 1, quiet=True, return_object=True,
				wait_for_return=how != 'fire-and-forget')
			join_threads()
		return [task.returncode for task in tasks]
	for timeout, error in (('soon', ValueError), ([1], TypeError)):
		with pytest.raises(error):
			run(timeout)
	assert list(tmp_path.iterdir()) == []
	assert run(None) == run('5') == [0] * 3


@pytest.mark.slow
def test_timeout_returncode_preserved_after_sigint_handler_stderr():
	task = run_command(
		[
			"python3",
			"-c",
			"import signal, sys, time\n"
			"def handler(sig, frame):\n"
			"    sys.stderr.write('handled\\n')\n"
			"    sys.stderr.flush()\n"
			"    sys.exit(0)\n"
			"signal.signal(signal.SIGINT, handler)\n"
			# output restarts the inactivity timeout: it fires 0.3 s after the handler is in, however long two interpreter
			# starts take ( the exec wrapper's and this one's: over 0.3 s at load 200 on 32 cores, 2026-11-10 )
			"print('ready', flush=True)\n"
			"time.sleep(10)\n",
		],
		timeout=0.3,
		quiet=True,
		return_object=True,
	)
	assert task.returncode == 124
	assert "Timeout!" in task.stderr
	assert "handled" in task.stderr
	assert task.stderr[-1].strip() == "handled"


@pytest.mark.slow
@pytest.mark.parametrize("progress, expected", [
	# a progress line the command was redrawing when it stalled: the reader's last line replaces its own, not 'Timeout!'
	("\\r12345 bytes copied", ["12345 bytes copied", "Timeout!"]),
	("\\r1 bytes\\r12 bytes\\r123 bytes", ["123 bytes", "Timeout!"]),
	("line\\r12345 bytes copied", ["12345 bytes copied", "Timeout!"]),
	("\\r12345 bytes copied\\r", ["12345 bytes copied", "Timeout!"]),
])
def test_timeout_marker_kept_with_progress_line_on_stderr(progress, expected):
	task = run_command(
		["sh", "-c", "printf '%s' >&2; exec sleep 10" % progress],
		timeout=0.5,
		quiet=True,
		return_object=True,
	)
	assert task.returncode == 124
	assert "Timeout!" in task.stderr
	assert task.stderr == expected


@pytest.mark.slow
def test_timeout_marker_kept_while_something_that_escaped_the_kill_still_redraws():
	# a process in a group of its own keeps stderr open past the 1 s grace, redrawing a '\r' line after the timeout
	writer = ("import os, sys, time\nos.setpgid(0, 0)\ntime.sleep(0.8)\n"
		"for i in range(40):\n\tsys.stderr.write('\\r%d' % i)\n\tsys.stderr.flush()\n\ttime.sleep(0.05)\n")
	task = run_command(["sh", "-c", '"$0" -c "$1" & exec sleep 10', sys.executable, writer], timeout=0.5, quiet=True,
		return_object=True)
	# ( what it redrew before the task was finalized comes after the marker )
	assert task.returncode == 124
	assert task.stderr[0] == "Timeout!" and task.stderr.count("Timeout!") == 1


def test_progress_lines_on_stderr_recorded_as_before():
	task = run_command(
		["python3", "-c", "import sys\n"
			"sys.stderr.write('\\r1 bytes\\r12 bytes\\r123 bytes\\ndone\\n')\n"
			"sys.stderr.flush()\n"],
		quiet=True,
		return_object=True,
	)
	assert task.returncode == 0
	assert task.stderr == ["123 bytes", "done"]


@pytest.mark.slow
def test_wait_for_return_false():
	task = run_command(
		["sleep", "0.4"],
		wait_for_return=False,
		quiet=True,
		return_object=True,
	)
	assert task.returncode is None
	deadline = time.time() + 2
	while task.returncode is None and time.time() < deadline:
		time.sleep(0.05)
	assert task.returncode == 0


def test_raise_error_on_failure():
	with pytest.raises(Exception, match="Commands failed"):
		run_command(["false"], quiet=True, raise_error=True)
