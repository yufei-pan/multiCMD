import os
import subprocess
import sys

import pytest

import multiCMD
from conftest import PACKAGE_ROOT, has_sudo_binary
from multiCMD import run_command, set_sudo


def test_set_sudo_false():
	multiCMD.USE_SUDO = True
	set_sudo(False)
	assert multiCMD.USE_SUDO is False


def test_set_sudo_true_when_root():
	if os.geteuid() != 0:
		pytest.skip("requires root to exercise root-disables-sudo path")
	set_sudo(True)
	assert multiCMD.USE_SUDO is False


def test_set_sudo_true_without_sudo_binary(capsys):
	multiCMD.SUDO_PATH = None
	if os.geteuid() == 0:
		pytest.skip("root path short-circuits before SUDO_PATH check")
	set_sudo(True)
	assert multiCMD.USE_SUDO is False
	err = capsys.readouterr().err
	assert "sudo not found" in err


@pytest.mark.sudo
def test_set_sudo_true_non_root_with_binary():
	if os.geteuid() == 0 or not has_sudo_binary():
		pytest.skip("needs non-root and sudo in PATH")
	set_sudo(True)
	assert multiCMD.USE_SUDO is True


def test_use_sudo_none_path_does_not_crash():
	multiCMD.SUDO_PATH = None
	# Must not raise TypeError from Popen([None, ...])
	result = run_command(["echo", "ok"], quiet=True, use_sudo=True)
	assert result == ["ok"]


# 1.71: on a terminal a command's sudo runs as sudo -n ( it is never in the terminal's foreground ), and sudo -v asks only
# in the foreground; with no terminal both run as before. None / True / False: _terminal()'s answers

@pytest.mark.parametrize('where, prefix', [(None, ['/usr/bin/sudo']), (True, ['/usr/bin/sudo', '-n']),
	(False, ['/usr/bin/sudo', '-n'])])
def test_sudo_prefix_is_sudo_n_wherever_there_is_a_terminal(monkeypatch, where, prefix):
	monkeypatch.setattr(multiCMD, 'SUDO_PATH', '/usr/bin/sudo')
	monkeypatch.setattr(multiCMD, '_terminal', lambda: where)
	tasks, used = multiCMD._build_tasks([['id', '-u'], 'echo hi'], use_sudo=True)
	assert used is True
	assert [task.command for task in tasks] == [prefix + ['id', '-u'], prefix + ['echo', 'hi']]
	# shell mode wraps the shell, and set_sudo's global takes the same prefix
	tasks, _ = multiCMD._build_tasks(['echo hi'], use_sudo=True, shell=True)
	assert tasks[0].command == prefix + ['/bin/sh', '-c', 'echo hi']
	multiCMD.USE_SUDO = True
	tasks, _ = multiCMD._build_tasks(['id'])
	assert tasks[0].command == prefix + ['id']


def test_no_sudo_asks_nothing_of_the_terminal(monkeypatch):
	def fail():
		raise AssertionError('the terminal is looked at only for sudo')
	monkeypatch.setattr(multiCMD, '_terminal', fail)
	tasks, used = multiCMD._build_tasks(['id'])
	assert used is False and tasks[0].command == ['id']


@pytest.mark.parametrize('where, argv', [(None, ['/usr/bin/sudo', '-v']), (True, ['/usr/bin/sudo', '-v']),
	(False, ['/usr/bin/sudo', '-n', '-v'])])
def test_sudo_v_asks_only_in_the_terminals_foreground(monkeypatch, where, argv):
	calls = []
	monkeypatch.setattr(multiCMD, 'SUDO_PATH', '/usr/bin/sudo')
	monkeypatch.setattr(multiCMD, '_terminal', lambda: where)
	monkeypatch.setattr(multiCMD.subprocess, 'run', lambda *args, **kwargs: calls.append((args, kwargs)))
	multiCMD._validate_sudo()
	assert calls == [((argv,), {})]


def test_dry_run_shows_sudo_n_on_a_terminal(monkeypatch, capsys):
	monkeypatch.setattr(multiCMD, 'SUDO_PATH', '/usr/bin/sudo')
	monkeypatch.setattr(multiCMD, '_terminal', lambda: True)
	multiCMD.run_commands([['id']], dry_run=True, use_sudo=True)
	assert capsys.readouterr().out == '/usr/bin/sudo -n id\n'


class _FakeTty:
	'''os.open( '/dev/tty' ) and os.tcgetpgrp() for _terminal(): the descriptor is a real one ( /dev/null ), and closes are counted'''
	def __init__(self, monkeypatch, opens=True, pgrp=None, error=False):
		self.fds, self.closed = [], []
		real_open, real_close = os.open, os.close
		def fake_open(path, flags, *args):
			assert path == '/dev/tty' and flags & os.O_NOCTTY
			if not opens:
				raise OSError(6, 'No such device or address', path)
			fd = real_open(os.devnull, os.O_RDONLY)
			self.fds.append(fd)
			return fd
		def fake_close(fd):
			self.closed.append(fd)
			real_close(fd)
		def fake_tcgetpgrp(fd):
			assert fd in self.fds
			if error:
				raise OSError(25, 'Inappropriate ioctl for device')
			return os.getpgrp() if pgrp is None else pgrp
		monkeypatch.setattr(multiCMD.os, 'open', fake_open)
		monkeypatch.setattr(multiCMD.os, 'close', fake_close)
		monkeypatch.setattr(multiCMD.os, 'tcgetpgrp', fake_tcgetpgrp)


@pytest.mark.skipif(os.name != 'posix', reason='a controlling terminal is POSIX only')
@pytest.mark.parametrize('opens, pgrp, error, answer', [
	(False, None, False, None),
	(True, None, False, True),
	(True, -1, False, False),
	(True, None, True, False),
])
def test_terminal_answers(monkeypatch, opens, pgrp, error, answer):
	tty = _FakeTty(monkeypatch, opens=opens, pgrp=os.getpgrp() + 1 if pgrp == -1 else pgrp, error=error)
	assert multiCMD._terminal() is answer
	# the descriptor it opened is closed, whatever the answer
	assert tty.closed == tty.fds


def test_terminal_is_none_off_posix(monkeypatch):
	monkeypatch.setattr(multiCMD, '_IS_POSIX', False)
	monkeypatch.setattr(multiCMD.os, 'open', lambda *args: pytest.fail('/dev/tty is not opened off POSIX'))
	assert multiCMD._terminal() is None


# a session leader that takes the pty as its controlling terminal ( TIOCSCTTY ) is in its foreground, and so is a child
# left in its process group; a child moved to a process group of its own is not; and with no controlling terminal there
# is none
_TERMINAL_PROBE = r'''
import fcntl, os, sys, termios
sys.path.insert(0, sys.argv[1])
import multiCMD
if sys.argv[2] == 'tty':
	fcntl.ioctl(0, termios.TIOCSCTTY, 0)
print('leader', multiCMD._terminal(), flush=True)
for name in ('same group', 'own group'):
	pid = os.fork()
	if pid == 0:
		if name == 'own group':
			os.setpgid(0, 0)
		print(name, multiCMD._terminal(), flush=True)
		os._exit(0)
	os.waitpid(pid, 0)
'''


@pytest.mark.skipif(os.name != 'posix', reason='a controlling terminal is POSIX only')
@pytest.mark.parametrize('kind, expected', [('tty', 'leader True\nsame group True\nown group False\n'),
	('none', 'leader None\nsame group None\nown group None\n')])
def test_terminal_on_a_real_pty(kind, expected):
	import pty
	master, slave = pty.openpty()
	try:
		proc = subprocess.run([sys.executable, '-c', _TERMINAL_PROBE, str(PACKAGE_ROOT), kind], stdin=slave if kind == 'tty' else subprocess.DEVNULL,
			stdout=subprocess.PIPE, stderr=subprocess.PIPE, start_new_session=True, universal_newlines=True, timeout=60)
	finally:
		os.close(master)
		os.close(slave)
	assert proc.stderr == ''
	assert proc.stdout == expected
