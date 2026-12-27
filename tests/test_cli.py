import os
import re
import shutil
import signal
import subprocess
import sys
import time

import pytest

from conftest import MULTICMD_PY, pid_gone, run_cli
import multiCMD


def test_version_flag():
	proc = run_cli(["-V"])
	assert proc.returncode == 0
	assert multiCMD.version in (proc.stdout + proc.stderr)


def test_help_flag():
	proc = run_cli(["-h"])
	assert proc.returncode == 0
	assert "max_threads" in proc.stdout


def test_two_echoes():
	proc = run_cli(["echo hello", "echo world"])
	assert proc.returncode == 0
	combined = proc.stdout + proc.stderr
	assert "hello" in combined
	assert "world" in combined


def test_parse_flag_expands():
	proc = run_cli(["-p", "echo [1-2]"])
	assert proc.returncode == 0
	combined = proc.stdout + proc.stderr
	assert "[1-2]" not in combined
	assert "Running command: echo 1" in combined
	assert "Running command: echo 2" in combined


def test_max_threads_and_timeout_smoke():
	proc = run_cli(["-q", "-m", "2", "-t", "5", "echo a", "echo b"], timeout=20)
	assert proc.returncode == 0


def test_sudo_flag_without_sudo_binary_does_not_crash(tmp_path):
	# a PATH that holds echo and no sudo: --sudo is ignored, with a note, and the command runs. The host's own sudo is
	# never run: it may refuse this user ( exit 1, and it reports the try ), as on a Mac's standard account
	env = None
	echo = shutil.which('echo')
	if os.name == 'posix' and echo:
		(tmp_path / 'echo').symlink_to(echo)
		env = dict(os.environ, PATH=str(tmp_path))
	proc = run_cli(["-q", "--sudo", "echo ok"], timeout=20, env=env)
	assert proc.returncode == 0
	assert "Traceback" not in (proc.stdout + proc.stderr)
	if env is not None and os.geteuid() != 0:
		# ( root needs no sudo, and is not told )
		assert 'sudo not found' in proc.stderr


def test_exit_status_single_command_passes_its_code_through():
	assert run_cli(['-q', 'false']).returncode == 1
	assert run_cli(['-q', "sh -c 'exit 3'"]).returncode == 3


@pytest.mark.slow
def test_exit_status_timeout_is_124():
	assert run_cli(['-q', '-t', '1', 'sleep 5']).returncode == 124


def test_exit_status_signal_death_is_128_plus_n():
	assert run_cli(['-q', "sh -c 'kill -TERM $$'"]).returncode == 128 + 15


def test_exit_status_counts_failed_commands():
	assert run_cli(['-q', 'true', 'false', "sh -c 'exit 3'"]).returncode == 2


@pytest.mark.skipif(not hasattr(signal, 'SIGCHLD'), reason='POSIX signals')
def test_a_parent_that_ignores_sigchld_changes_no_exit_status():
	# up to 1.84 each of these was 0: an ignored SIGCHLD passes through exec, and the kernel then drops a child's exit status
	for args, status in ((['false'], 1), (['sh -c "exit 7"'], 7), (['-m', '3', 'false', 'false', 'true'], 2)):
		proc = subprocess.run([sys.executable, '-c', 'import os, signal, sys; signal.signal(signal.SIGCHLD, signal.SIG_IGN); os.execv(sys.argv[1], sys.argv[1:])',
			sys.executable, str(MULTICMD_PY), '-q'] + args, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=30)
		assert proc.returncode == status, args


def test_mcmd_keeps_no_output_in_memory(monkeypatch, capfd):
	# it shows it and is done with it: up to 1.84 each line stayed in its task until mcmd ended ( 183 MB for 23 MB of output )
	made = []
	real = multiCMD.run_commands
	monkeypatch.setattr(multiCMD, 'run_commands', lambda *args, **kwargs: (made.extend(real(*args, **kwargs)), made)[1])
	monkeypatch.setattr(multiCMD, '_install_cli_signal_handlers', lambda: None)
	monkeypatch.setattr(sys, 'argv', ['mcmd', '--no-pty', "printf 'a\\nb\\rc\\n'", 'sh -c "echo d >&2; exit 3"'])
	assert multiCMD.main() == 1
	out = capfd.readouterr().out
	assert '\na' in out and '\rc' in out and '\nd' in out
	assert [(task.returncode, task.stdout, task.stderr) for task in made] == [(0, [], []), (3, [], [])]
	# a library's calls after it keep theirs
	assert real([['echo', 'x']], quiet=True) == [['x']]


@pytest.mark.slow
def test_exit_status_failure_count_is_capped_at_101():
	assert run_cli(['-q', '-m', '0', '-p', 'false [1-105]'], timeout=120).returncode == 101


def test_help_documents_timeout_default_and_exit_status():
	# argparse wraps help to the terminal width, so compare with the whitespace collapsed
	help_text = ' '.join(run_cli(['-h']).stdout.split())
	assert '0 = never' in help_text
	assert 'exit status' in help_text


def test_dry_run_prints_quoted_commands_even_when_quiet():
	proc = run_cli(['-n', '-q', '-p', 'echo host[1-2]', "echo 'a b'"])
	assert proc.returncode == 0
	assert proc.stdout.splitlines() == ['echo host1', 'echo host2', "echo 'a b'"]


def test_unbalanced_quote_is_a_usage_error():
	proc = run_cli(['-q', "echo 'oops"])
	assert proc.returncode == 2
	assert 'cannot parse command' in proc.stderr


def test_shell_flag_runs_pipelines():
	assert 'xbc' in run_cli(['--shell', 'echo abc | tr a x']).stdout


@pytest.mark.skipif(not sys.platform.startswith('linux'), reason='reads /proc')
def test_commands_started_through_a_shell_still_ignore_terminal_reads():
	# dash clears the blocked mask before it execs a command; an ignored SIGTTIN survives any shell
	out = run_cli(["sh -c 'sh -c \"grep SigIgn /proc/self/status\"'"]).stdout
	ignored = int(re.search(r'SigIgn:\s+([0-9a-f]+)', out).group(1), 16)
	assert ignored & (1 << (signal.SIGTTIN - 1))
	assert ignored & (1 << (signal.SIGTTOU - 1))


def _start_cli(*args):
	return subprocess.Popen([sys.executable, str(MULTICMD_PY), *args],
		stdout=subprocess.PIPE, stderr=subprocess.PIPE, universal_newlines=True)


def _read_pid(proc):
	"""The first output line that is only a number: the pid a test command printed"""
	for line in proc.stdout:
		if line.strip().isdigit():
			return int(line)
	raise AssertionError('the command printed no pid')


@pytest.mark.skipif(signal.getsignal(signal.SIGINT) == signal.SIG_IGN, reason='SIGINT is ignored here')
@pytest.mark.skipif(not sys.platform.startswith('linux'), reason='checks processes through /proc')
def test_ctrl_c_stops_the_commands():
	proc = _start_cli("sh -c 'sleep 30 & echo $!; echo started; wait'")
	child = _read_pid(proc)
	proc.send_signal(signal.SIGINT)
	assert proc.wait(timeout=10) == 130
	assert pid_gone(child)


@pytest.mark.skipif(not sys.platform.startswith('linux'), reason='checks processes through /proc')
def test_sigterm_stops_the_commands():
	proc = _start_cli("sh -c 'sleep 30 & echo $!; echo started; wait'")
	child = _read_pid(proc)
	proc.send_signal(signal.SIGTERM)
	assert proc.wait(timeout=10) == 128 + 15
	assert pid_gone(child)


@pytest.mark.skipif(not sys.platform.startswith('linux'), reason='checks processes through /proc')
@pytest.mark.parametrize('options, running', [([], 1), (['-m', '2'], 2)], ids=['serial', 'pool'])
@pytest.mark.parametrize('signame', ['SIGTERM', 'SIGHUP', 'SIGQUIT'])
def test_no_queued_command_starts_after_a_sigterm(tmp_path, options, running, signame):
	# as `timeout`, a scheduler or a service manager stops mcmd. The first command ignores the signal, so that its stop takes the
	# second until SIGKILL; under -m 2 the worker of the other one, which dies at once, went on to the queue meanwhile and ran
	# all of it ( 1.84 )
	if signal.getsignal(getattr(signal, signame)) == signal.SIG_IGN:
		pytest.skip('ignored here ( nohup, a job started with & ), and mcmd leaves it so')
	# ( about a minute, so that no failure of this test leaves it running )
	slow = f"sh -c 'trap \"\" INT TERM HUP QUIT; echo hello; echo $$ > {tmp_path}/pid1; i=0; while [ $i -lt 1200 ]; do sleep 0.05; i=$((i+1)); done'"
	quick = f"sh -c 'echo hello; echo $$ > {tmp_path}/pid2; exec sleep 30'"
	queued = [f'touch {tmp_path}/ran{i}' for i in range(3)]
	proc = _start_cli(*options, *[slow, quick][:running], *queued)
	pids = [tmp_path / f'pid{i + 1}' for i in range(running)]
	deadline = time.monotonic() + 20
	while not all(path.exists() and path.read_text().strip() for path in pids):
		assert time.monotonic() < deadline, 'the commands did not start'
		time.sleep(0.01)
	proc.send_signal(getattr(signal, signame))
	out, err = proc.communicate(timeout=30)
	assert proc.returncode == 128 + getattr(signal, signame)
	assert sorted(path.name for path in tmp_path.glob('ran*')) == []
	assert all(pid_gone(int(path.read_text())) for path in pids)
	# nothing of the queue is told either, and the last line ( hello ) is ended
	assert err == '' and 'touch' not in out and out.endswith('\n')


def _until_nobody_takes_more(pipe):
	# the pipe is full once what waits in it no longer grows
	import fcntl, struct, termios
	waiting, deadline = [0, -1], time.monotonic() + 20
	while waiting[-1] != waiting[-2] or waiting[-1] < 2048:
		assert time.monotonic() < deadline
		time.sleep(0.3)
		waiting.append(struct.unpack('i', fcntl.ioctl(pipe.fileno(), termios.FIONREAD, b'\0' * 4))[0])


@pytest.mark.skipif(signal.getsignal(signal.SIGINT) == signal.SIG_IGN, reason='SIGINT is ignored here')
@pytest.mark.skipif(not sys.platform.startswith('linux'), reason='asks a pipe how much waits in it')
@pytest.mark.parametrize('streams', ['stdout', 'both'])
def test_a_ctrl_c_ends_mcmd_while_nobody_takes_its_summary(streams):
	# the summary is written after every command has ended: up to 1.85 a Ctrl-C there ended in a traceback, and with 2>&1 mcmd stayed until
	# somebody read
	proc = subprocess.Popen([sys.executable, str(MULTICMD_PY), '-q', '-m', '8'] + ['false ' + 'a' * 1000] * 200,
		stdout=subprocess.PIPE, stderr=subprocess.STDOUT if streams == 'both' else subprocess.PIPE)
	try:
		_until_nobody_takes_more(proc.stdout)
		proc.send_signal(signal.SIGINT)
		assert proc.wait(timeout=20) == 130
		if streams == 'stdout':
			assert proc.stderr.read() == b'\nInterrupted\n'
	finally:
		proc.kill()
		proc.stdout.close()
		proc.wait()


@pytest.mark.slow
@pytest.mark.skipif(signal.getsignal(signal.SIGINT) == signal.SIG_IGN, reason='SIGINT is ignored here')
@pytest.mark.skipif(not sys.platform.startswith('linux'), reason='checks processes through /proc')
@pytest.mark.parametrize('signals, status, within', [(['SIGTERM'], 143, 10), (['SIGINT'], 130, 15), (['SIGINT'] * 3, 130, 7), (['SIGINT'] * 6, 130, 9)],
	ids=['SIGTERM', 'SIGINT', 'SIGINT-thrice', 'SIGINT-six-times'])
@pytest.mark.parametrize('streams', ['stdout', 'both'])
def test_a_stop_ends_mcmd_while_nobody_takes_its_stdout(tmp_path, signals, status, within, streams):
	# a pager left on its first page: up to 1.85 the commands were stopped at once, and mcmd itself stayed until somebody read, deaf to
	# every further Ctrl-C
	proc = subprocess.Popen([sys.executable, str(MULTICMD_PY), '-m', '2'] + [f"sh -c 'echo $$ > {tmp_path}/pid{i}; exec yes'" for i in (1, 2)],
		stdout=subprocess.PIPE, stderr=subprocess.STDOUT if streams == 'both' else subprocess.PIPE)
	try:
		_until_nobody_takes_more(proc.stdout)
		begun = time.monotonic()
		for signame in signals:
			proc.send_signal(getattr(signal, signame))
			time.sleep(0.5)
		assert proc.wait(timeout=20) == status and time.monotonic() - begun < within
		# ( the first can fill the pipe before the second has shown its header, and so started )
		pids = [int(path.read_text()) for path in tmp_path.glob('pid*')]
		assert pids and all(pid_gone(pid) for pid in pids)
		if streams == 'stdout' and signals == ['SIGINT']:
			assert proc.stderr.read() == b'\nInterrupted\n'
	finally:
		proc.kill()
		proc.stdout.close()
		proc.wait()


@pytest.mark.skipif(shutil.which('nohup') is None, reason='needs nohup')
def test_nohup_keeps_the_commands_running_after_a_hangup():
	# nohup leaves SIGHUP ignored; mcmd must not replace that with its kill-everything handler
	proc = subprocess.Popen(['nohup', sys.executable, str(MULTICMD_PY), "sh -c 'echo $$; echo started; sleep 2'"],
		stdout=subprocess.PIPE, stderr=subprocess.PIPE, universal_newlines=True)
	_read_pid(proc)
	proc.send_signal(signal.SIGHUP)
	assert proc.wait(timeout=10) == 0


@pytest.mark.skipif(signal.getsignal(signal.SIGINT) == signal.SIG_IGN, reason='SIGINT is ignored here')
def test_ctrl_c_in_a_sequential_run_skips_the_rest(tmp_path):
	marker = tmp_path / 'ran'
	proc = _start_cli("sh -c 'echo $$; echo started; sleep 30'", f'touch {marker}')
	_read_pid(proc)
	proc.send_signal(signal.SIGINT)
	assert proc.wait(timeout=10) == 130
	assert not marker.exists()


@pytest.mark.skipif(not sys.platform.startswith('linux'), reason='checks processes through /proc')
def test_sigterm_reaches_what_a_finished_command_left_running():
	proc = _start_cli("sh -c 'sleep 30 & echo $!; echo started'")
	child = _read_pid(proc)
	time.sleep(0.3)
	proc.send_signal(signal.SIGTERM)
	assert proc.wait(timeout=10) == 128 + 15
	assert pid_gone(child)
