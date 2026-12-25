import shutil
import subprocess

import pytest

import multiCMD
from multiCMD import run_command, run_commands


def test_string_commands_follow_shell_quoting():
	assert run_command("printf '%s|' 'a b'", quiet=True) == ['a b|']
	assert run_command('printf "%s|" "it\'s"', quiet=True) == ["it's|"]


def test_simple_strings_split_as_before():
	tasks = multiCMD._build_tasks(['lsblk -b -n -p -o NAME,SIZE -P', 'ping -c 1 host1'])
	assert [task.command for task in tasks] == [
		['lsblk', '-b', '-n', '-p', '-o', 'NAME,SIZE', '-P'],
		['ping', '-c', '1', 'host1'],
	]


def test_unbalanced_quote_fails_before_anything_runs(tmp_path):
	marker = tmp_path / 'ran'
	with pytest.raises(ValueError, match='cannot parse command'):
		run_commands([['touch', str(marker)], "echo 'oops"], quiet=True)
	assert not marker.exists()


def test_shell_mode_runs_pipelines():
	assert run_command('echo abc | tr a x', shell=True, quiet=True) == ['xbc']


def test_shell_mode_quotes_list_commands():
	assert run_command(['echo', 'a  b'], shell=True, quiet=True) == ['a  b']


def test_shell_mode_with_sudo_wraps_the_shell(monkeypatch):
	monkeypatch.setattr(multiCMD, 'SUDO_PATH', '/usr/bin/sudo')
	# ( no terminal: with one the prefix is sudo -n, see test_sudo.py )
	monkeypatch.setattr(multiCMD, '_terminal', lambda: None)
	monkeypatch.setattr(multiCMD, '_validate_sudo', lambda where: True)
	tasks = multiCMD._build_tasks(['echo hi'], use_sudo=True, shell=True)
	assert tasks[0].command == ['/usr/bin/sudo', '/bin/sh', '-c', 'echo hi']


def test_shell_mode_expands_ranges_first():
	assert run_commands(['echo x[1-2] | tr x y'], parse=True, shell=True, quiet=True) == [['y1'], ['y2']]


def test_shell_mode_refuses_argument_lists_for_cmd_exe(monkeypatch):
	# POSIX quoting means nothing to cmd.exe, so a list cannot be joined safely there
	monkeypatch.setattr(multiCMD, '_IS_POSIX', False)
	with pytest.raises(ValueError, match='POSIX shell'):
		multiCMD._shell_argv(['echo', 'a&calc'])
	assert multiCMD._shell_argv('echo hi')[-2:] == ['/c', 'echo hi']


# where a {} can stand in a shell template: each prints the line it gets between < and >
_TEMPLATES = ['printf "<%s>" {}', 'printf "<%s>" "{}"', "printf '<%s>' '{}'", 'echo "$(printf "<%s>" "{}")"', 'echo "$(printf "<%s>" {})"',
	"echo \"$(printf '<%s>' '{}')\"", 'echo "x$(printf "%s" "$(printf "<%s>" "{}")")y"', '(printf "<%s>" "{}")', 'x=$(printf "<%s>" "{}"); echo "$x"',
	'echo "(" "<{}>"', 'echo "a)b" "<{}>"', 'echo "$((1+2)) <{}>"', 'echo "`printf \\"<%s>\\" {}`"', 'echo "`printf \\"<%s>\\" \\"{}\\"`"',
	'echo `printf "<%s>" {}` >/dev/null; printf "<%s>" {}', 'echo "\\$( <{}>"', 'echo \\( "<{}>" \\)',
	'for i in $(echo 1); do printf "<%s>" "$(printf %s {})"; done', 'case x in x) printf "<%s>" {};; esac',
	'echo "$(case x in (x) printf "<%s>" {};; esac)"', '{ printf "<%s>" {}; } | cat', 'echo "$(printf "<%s>" {}; echo "$((2*3))")" {}',
	'f() { printf "<%s>" "$1"; }; f {}', 'echo "$(case x in x) printf "<%s>" {};; esac) <{}>"', 'echo "`(printf \\"<%s>\\" \\"{}\\")`"',
	'x="$(case {} in "") ;; *) echo "$(case y in z) ;; y) printf "<%s>" "{}";; esac)";; esac)"; echo "$x" {}']
# and inside $(( )), where the line is a number and dash and busybox take no quotes
_SUMS = ['echo "n=$(( {} + 1 ))"', 'echo n=$(( {} + 1 ))', 'echo "n=$(( ({} + 1) * 1 ))"', 'echo "n=$(( $(echo {}) + 1 ))"']


@pytest.mark.parametrize('shell', [['dash'], ['bash', '--posix'], ['busybox', 'sh'], ['sh']], ids=lambda shell: shell[0])
def test_a_line_stays_one_argument_wherever_its_placeholder_stands(tmp_path, shell):
	# up to 1.84 a {} inside "$( )" or backticks was split into words, and `$(( {} + 1 ))` failed outside quotes in dash
	if shutil.which(shell[0]) is None:
		pytest.skip('no ' + shell[0])
	for name in ('a', 'b'):
		(tmp_path / name).touch()
	def out(template, line):
		return subprocess.run(shell + ['-c', multiCMD._shell_template(template), 'mcmd', line], stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
			cwd=str(tmp_path), universal_newlines=True, timeout=30).stdout
	lines = ['two  words', '*', "it's", 'a "b" c', 'a;b|c', '$HOME `id`', '-n', 'x)y(z']
	wrong = [(template, line) for template in _TEMPLATES for line in lines if f'<{line}>' not in out(template, line)]
	wrong += [(template, '3') for template in _SUMS if out(template, '3') != 'n=4\n']
	assert wrong == []
	# there the line is a number, and what stands behind a [ is no part of one
	wrong = [template for template in _SUMS[:3] if out(template, '3[7]') != 'n=4\n']
	assert wrong == []


def test_shell_template_keeps_the_placeholder_out_of_the_shell_code():
	assert multiCMD._shell_template('echo {}') == 'echo "$1"'
	assert multiCMD._shell_template('echo "x{}y"') == 'echo "x$1y"'
	assert multiCMD._shell_template("echo '{}'") == "echo ''\"$1\"''"
	assert multiCMD._shell_template('echo \\"{}') == 'echo \\""$1"'
	assert multiCMD._shell_template('echo') == 'echo "$1"'
