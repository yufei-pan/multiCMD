import os
import re
import shlex
import subprocess
import sys

import pytest

from conftest import MULTICMD_PY, run_cli


def test_command_file_skips_blank_lines_and_comments(tmp_path):
	jobs = tmp_path / 'jobs.txt'
	jobs.write_text('echo one\n\n# a comment\n   # indented comment\necho two\n')
	assert run_cli(['-n', '-f', str(jobs)]).stdout.splitlines() == ['echo one', 'echo two']


@pytest.mark.parametrize('line, shown', [
	('rm -rf /scratch/a # old stuff', 'rm -rf /scratch/a'),
	("echo a\t# don't", 'echo a'),
	('echo a#b c#', "echo 'a#b' 'c#'"),
	("echo '# a' \"b # c\" 'x'#y", "echo '# a' 'b # c' 'x#y'"),
	('echo \\# a\\ #b "\\" # c" # d', "echo '#' 'a #b' '\" # c'"),
	('echo a\\\\ #b', "echo 'a\\'"),
	('echo $# #', "echo '$#'"),
])
def test_a_comment_behind_a_command_in_a_file_is_not_part_of_it(tmp_path, line, shown):
	# as in a shell script, whose words mcmd splits a line into. Up to 1.84 `rm -rf /scratch/a # old stuff` removed old and stuff too
	jobs = tmp_path / 'jobs.txt'
	jobs.write_text(line + '\n')
	proc = run_cli(['-n', '-f', str(jobs)])
	assert (proc.stdout, proc.stderr) == (shown + '\n', '')
	if os.name == 'posix':
		# the shell's own reading of the line
		words = subprocess.run(['sh', '-c', line.replace('echo', 'printf "<%s>"', 1).replace('rm', 'printf "<%s>"', 1)], stdout=subprocess.PIPE,
			universal_newlines=True).stdout
		mine = subprocess.run(['sh', '-c', shown.replace('echo', 'printf "<%s>"', 1).replace('rm', 'printf "<%s>"', 1)], stdout=subprocess.PIPE,
			universal_newlines=True).stdout
		assert words.replace('<0>', '<$#>') == mine


def test_a_comment_in_a_file_is_not_expanded_and_with_shell_it_is_the_shells(tmp_path):
	jobs = tmp_path / 'jobs.txt'
	jobs.write_text('echo a[1-2] # nodes [1-3]\n')
	assert run_cli(['-n', '-p', '-f', str(jobs)]).stdout.splitlines() == ['echo a1', 'echo a2']
	jobs.write_text('echo a # b\n')
	proc = run_cli(['--shell', '-f', str(jobs)])
	assert proc.returncode == 0 and '\na\n' in proc.stdout and "'echo a # b'\n" in proc.stdout


def test_command_file_from_stdin():
	proc = subprocess.run([sys.executable, str(MULTICMD_PY), '-n', '-f', '-'],
		input='echo a\necho b\n', stdout=subprocess.PIPE, stderr=subprocess.PIPE, universal_newlines=True, timeout=30)
	assert proc.stdout.splitlines() == ['echo a', 'echo b']


def test_positional_commands_come_before_file_commands(tmp_path):
	jobs = tmp_path / 'jobs.txt'
	jobs.write_text('echo file\n')
	assert run_cli(['-n', 'echo arg', '-f', str(jobs)]).stdout.splitlines() == ['echo arg', 'echo file']


def test_command_files_run(tmp_path):
	jobs = tmp_path / 'jobs.txt'
	jobs.write_text('echo one\necho two\n')
	proc = run_cli(['-f', str(jobs)])
	assert proc.returncode == 0
	assert 'one' in proc.stdout and 'two' in proc.stdout


def test_arg_file_fills_templates_one_argument_per_line(tmp_path):
	hosts = tmp_path / 'hosts.txt'
	hosts.write_text('web 1\nweb2\n\n')
	assert run_cli(['-n', '-a', str(hosts), 'ping -c1 {}']).stdout.splitlines() == ["ping -c1 'web 1'", 'ping -c1 web2']


def test_arg_file_without_placeholder_appends_the_line(tmp_path):
	hosts = tmp_path / 'hosts.txt'
	hosts.write_text('web1\nweb2\n')
	assert run_cli(['-n', '-a', str(hosts), 'echo']).stdout.splitlines() == ['echo web1', 'echo web2']


@pytest.mark.skipif(os.name != 'posix', reason='a program to run')
@pytest.mark.parametrize('shell', [[], ['--shell']], ids=['argv', 'shell'])
def test_an_empty_template_is_a_usage_error_and_runs_no_line(tmp_path, shell):
	# "$CMD" with CMD unset: up to 1.85 each line of the file was run as a program
	program = tmp_path / 'program'
	program.write_text('#!/bin/sh\ntouch "$0.ran"\n')
	program.chmod(0o755)
	names = tmp_path / 'names.txt'
	names.write_text(str(program) + '\n')
	for templates in (['']), (['  ']), (['echo', '']):
		proc = run_cli(shell + ['-a', str(names)] + templates)
		assert (proc.returncode, proc.stdout) == (2, '') and 'empty command' in proc.stderr
	assert not (tmp_path / 'program.ran').exists()
	# '{}' is no slip
	assert run_cli(shell + ['-a', str(names), '{}']).returncode == 0 and (tmp_path / 'program.ran').exists()


def test_arg_file_lines_are_not_range_expanded(tmp_path):
	values = tmp_path / 'values.txt'
	values.write_text('[1-2]\n')
	assert run_cli(['-n', '-p', '-a', str(values), 'echo x[1-2] {}']).stdout.splitlines() == \
		["echo x1 '[1-2]'", "echo x2 '[1-2]'"]


def test_arg_file_in_shell_mode_quotes_each_line(tmp_path):
	marker = tmp_path / 'pwned'
	values = tmp_path / 'values.txt'
	values.write_text(f'a; touch {marker}\n')
	proc = run_cli(['--shell', '-a', str(values), 'echo {}'])
	assert proc.returncode == 0
	assert not marker.exists()
	assert f'a; touch {marker}' in proc.stdout


def test_input_files_with_crlf_line_endings(tmp_path):
	hosts = tmp_path / 'hosts.txt'
	hosts.write_bytes(b'web1\r\nweb2\r\n')
	jobs = tmp_path / 'jobs.txt'
	jobs.write_bytes(b'echo a\r\n')
	assert run_cli(['-n', '-a', str(hosts), 'echo {}']).stdout.splitlines() == ['echo web1', 'echo web2']
	assert run_cli(['-n', '-f', str(jobs)]).stdout.splitlines() == ['echo a']


def _arguments_of(data, options, tmp_path):
	'''The arguments the commands get from data, given as a file and on stdin: ( options come before the input's name )'''
	path = tmp_path / 'input'
	path.write_bytes(data)
	show = [sys.executable, '-c', 'import os, sys; print([os.fsencode(arg) for arg in sys.argv[1:]])']
	got = []
	for name in (str(path), '-'):
		proc = subprocess.run([sys.executable, str(MULTICMD_PY), '--no-pty', *options, name] + ([' '.join(map(shlex.quote, show))] if options[-1] == '-a' else []),
			input=data, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=30, env=dict(os.environ, LC_ALL=os.environ.get('MCMD_TEST_LOCALE', 'C.UTF-8')))
		assert proc.returncode == 0, proc.stderr
		got.append(re.findall(r"^\[b.*\]$", proc.stdout.decode(errors='replace'), re.M))
	assert got[0] == got[1], got
	return [eval(line) for line in got[0]]


def test_an_input_line_ends_at_a_newline_and_nowhere_else(tmp_path):
	# up to 1.84 a line ended at a form feed, a lone carriage return, a line separator and six more: other names for the command
	names = ['form\x0cfeed', 'tab\x0b', 'nel\x85', 'sep\u2028x', 'lone\rcr', 'out', 'plain']
	data = '\n'.join(names).encode() + b'\n'
	assert _arguments_of(data, ['-a'], tmp_path) == [[name.encode()] for name in names]
	# with no newline at the end
	assert _arguments_of(data[:-1], ['-a'], tmp_path) == [[name.encode()] for name in names]


@pytest.mark.parametrize('data', [b'web1\r\nweb2\r\n', b'web1\r\nweb2', b'\xef\xbb\xbfweb1\r\nweb2\r\n', b'\xef\xbb\xbfweb1\nweb2\n',
	b'web1\rweb2\r', b'web1\r\nweb2\n', b'web1\nweb2\r\n', b'web1\r\n\nweb2\r\n\n'])
def test_the_line_ends_and_the_mark_of_a_file_from_windows_are_not_part_of_its_lines(tmp_path, data):
	# ( the last three: saved on Windows, then a line added on Linux, or the other way round )
	assert _arguments_of(data, ['-a'], tmp_path) == [[b'web1'], [b'web2']]


@pytest.mark.skipif(not sys.platform.startswith('linux'), reason='a name of any bytes')
@pytest.mark.parametrize('locale', ['C.UTF-8', 'C'])
def test_a_name_that_is_no_text_reaches_the_command_as_it_is(tmp_path, monkeypatch, locale):
	# up to 1.84 one such name in the list refused the whole run ( 2 ), and the message named no line
	monkeypatch.setenv('MCMD_TEST_LOCALE', locale)
	assert _arguments_of(b'ok1\ncaf\xe9\nok2\n', ['-a'], tmp_path) == [[b'ok1'], [b'caf\xe9'], [b'ok2']]


@pytest.mark.parametrize('locale', ['C.UTF-8', 'C'])
def test_a_byte_order_mark_does_not_hide_a_comment(tmp_path, locale):
	jobs = tmp_path / 'jobs.txt'
	jobs.write_bytes(b'\xef\xbb\xbf# a comment\necho one\n')
	proc = run_cli(['-n', '-f', str(jobs)], env=dict(os.environ, LC_ALL=locale))
	assert proc.stdout.splitlines() == ['echo one']


def test_both_inputs_from_stdin_is_a_usage_error():
	assert run_cli(['-f', '-', '-a', '-', 'echo {}']).returncode == 2


def test_arg_file_needs_a_template(tmp_path):
	hosts = tmp_path / 'hosts.txt'
	hosts.write_text('web1\n')
	assert run_cli(['-a', str(hosts)]).returncode == 2


def test_no_commands_is_a_usage_error():
	assert run_cli([]).returncode == 2


def test_empty_command_file_is_a_usage_error(tmp_path):
	jobs = tmp_path / 'jobs.txt'
	jobs.write_text('# nothing here\n\n')
	proc = run_cli(['-f', str(jobs)])
	assert proc.returncode == 2
	assert 'no commands to run' in proc.stderr


def test_missing_input_file_is_an_error(tmp_path):
	proc = run_cli(['-f', str(tmp_path / 'nope.txt')])
	assert proc.returncode == 2
	assert 'nope.txt' in proc.stderr


def test_arg_file_in_shell_mode_is_safe_when_the_template_quotes_the_placeholder(tmp_path):
	# shell-quoting the line only protects an unquoted {}; inside "..." or '...' it must still be data
	marker = tmp_path / 'pwned'
	values = tmp_path / 'values.txt'
	values.write_text(f"$(touch {marker})\nx'; touch {marker}; '\n")
	for template in ('echo "{}"', "echo '{}'", 'echo {}'):
		proc = run_cli(['--shell', '-a', str(values), template])
		assert proc.returncode == 0, template
		assert not marker.exists(), template
		assert f'$(touch {marker})' in proc.stdout, template
		assert f"x'; touch {marker}; '" in proc.stdout, template


def test_a_line_that_is_no_number_fails_only_its_own_command_where_a_template_counts_with_it(tmp_path):
	# as a list's header line; the lines around it run
	sizes = tmp_path / 'sizes.txt'
	sizes.write_text('SIZE\n3\n08\n0x10\n3.5\n')
	proc = run_cli(['--shell', '--no-pty', '-a', str(sizes), 'echo "n=$(( {} + 1 ))"; touch "%s/$(( {} ))"' % tmp_path])
	lines = proc.stdout.splitlines()
	assert proc.returncode == 2 and [line for line in lines if line.startswith('n=')] == ['n=4', 'n=9', 'n=17'], (proc.stdout, proc.stderr)
	assert [line.rpartition(': ')[2] for line in lines if line.startswith('not a whole number')] == ['SIZE', '3.5'], proc.stdout
	assert '5 commands: 3 succeeded, 2 failed' in lines
	assert sorted(path.name for path in tmp_path.iterdir()) == ['16', '3', '8', 'sizes.txt']
