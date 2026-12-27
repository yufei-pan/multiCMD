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
	'f() { printf "<%s>" "$1"; }; f {}', 'echo "`(printf \\"<%s>\\" \\"{}\\")`"', 'x=$( (printf "<%s>" {}; :) | cat); echo "$x" $((1+2))',
	'printf "<%s>" "$(printf %s {})" $(( $(printf %s {} | wc -c) * (2+3) ))',
	# a comment, whose quotes and brackets are none ( up to 1.85 a later {} stayed text ), and a # that begins no word
	"# don't\nprintf '<%s>' {}", 'echo a;#"\nprintf "<%s>" {}', "echo `printf 'x' # it's` >/dev/null; printf '<%s>' {}",
	"printf '<%s>' a#'b {} c' {}", "printf '<%s>' \\ #'b {} c' {}", "printf '<%s>' $#'b {} c' {}",
	# a # where the shell has no comment: in ${v%% #*}, and right behind a $( ) or `...`
	'h={}; h=${h%% #*}; printf "<%s>" {}', 'h={}; h=${h%%[ #]*}; printf "<%s>" {}', 'printf "<%s>" $(echo a)#{} {}', 'printf "<%s>" `echo a`#{} {}',
	'h=${h#x #}; printf "%s" "\n<{}>"', 'printf "%s" $(echo a)#"\n<{}>"', 'printf "%s" `echo a`#"\n<{}>"',
	# and a line of a here-document that begins with one: it is text, and its {} is filled as the line reads
	'cat <<E\n# "<{}>"\nE', "cat <<E\n# $(printf '<%s>' '{}')\nE",
	# with a {} behind a # no comment is skipped, so that two quotes which paired up to 1.85 still do; a # inside a word is no such one
	"# it's\n# {} it's\nprintf '<%s>' {}", "v=; : ${#v} {}\n# don't\nprintf '<%s>' {}"]
# the same where a pattern's ) has no ( before it, or a comment a lone quote, inside "$( ... )": macOS's sh and bash ( 3.2 ) misread that themselves
_BARE_PATTERNS = ['echo "$(printf "<%s>" {} # it\'s\n)" {}', 'echo "$(case x in x) printf "<%s>" {};; esac) <{}>"',
	'x="$(case {} in "") ;; *) echo "$(case y in z) ;; y) printf "<%s>" "{}";; esac)";; esac)"; echo "$x" {}',
	'echo "$(echo in case of x; case x in x) echo y;; esac)" "<{}>"', 'echo "$(case "$(case {} in *) echo y;; esac)" in y) echo y;; esac)" "<{}>"']


def _ran(shell, template, line, cwd):
	# as mcmd --shell -a runs it, under this shell
	(_sh, *rest), = multiCMD._fill_templates([template], [line], shell=True)
	return subprocess.run(shell + rest, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, cwd=str(cwd), universal_newlines=True, timeout=30)


each_shell = pytest.mark.parametrize('shell', [pytest.param(shell, id=shell[0], marks=pytest.mark.skipif(shutil.which(shell[0]) is None, reason='no ' + shell[0]))
	for shell in (['dash'], ['bash', '--posix'], ['busybox', 'sh'], ['sh'])])


@each_shell
def test_a_line_stays_one_argument_wherever_its_placeholder_stands(tmp_path, shell):
	# up to 1.84 a {} inside "$( )" or backticks was split into words
	for name in ('a', 'b'):
		(tmp_path / name).touch()
	templates = _TEMPLATES + (_BARE_PATTERNS if _ran(shell, 'echo "$(case x in x) echo {};; esac)"', 'y', tmp_path).stdout == 'y\n' else [])
	lines = ['two  words', '*', "it's", 'a "b" c', 'a;b|c', '$HOME `id`', '-n', 'x)y(z']
	wrong = [(template, line) for template in templates for line in lines if f'<{line}>' not in _ran(shell, template, line, tmp_path).stdout]
	assert wrong == []
	# ( the line that begins with a #, with its {} bare: quoted, as up to 1.85 )
	assert _ran(shell, 'cat <<E\n# {}\nE', 'web 1', tmp_path).stdout == '# "web 1"\n'


# sums of a line and 1: one with a bracket of its own in quotes, the last three with quotes around the {}
_SUMS = ['echo "n=$(( {} + 1 ))"', 'echo n=$(( {} + 1 ))', 'echo "n=$(( ({} + 1) * 1 ))"', 'echo n=$(( $(echo ")" | wc -l) + {} )) end',
	'echo "n=$(( "{}" + 1 ))"', "echo n=$(( '{}' + 1 ))", 'echo "n=`echo $(( \\"{}\\" + 1 ))`"']


@each_shell
def test_inside_a_sum_a_line_is_a_whole_number_or_its_command_does_not_run(tmp_path, shell):
	# up to 1.84 dash and CentOS 7's bash took no {} there outside double quotes, any other text was a sum of its own, 08 an error and 010 8
	wrong = [(template, line) for template in _SUMS for line, answer in (('3', 4), ('-3', -2), ('+3', 4), (' 3 ', 4), ('3\t', 4), ('0x1F', 32), ('08', 9), ('-010', -9))
		if _ran(shell, template, line, tmp_path).stdout.split()[:1] != [f'n={answer}']]
	# never another number or a 0 in its place, and nothing of the template runs: an error inside the "$( )" alone would leave `rm -rf "/jobs/"`
	job = 'echo rm -rf "/jobs/$(printf %%06d $(( %s )))"'
	refused = [(template, '{}', line) for template in ['echo before; ' + template for template in _SUMS] + [job % '{}']
		for line in ('x', '3.5', '3 apples', '3[7]', '10-20', '2026-12-25', '1 2', '-', '--3', '0x', 'ff', '1_000', '3$', 'a\\tb')]
	refused += [(job % word, word, line) for word, line in (('10#{}', 'x'), ('10#{}', '3 4'), ('10#{}', ''), ('0x{}', 'x'), ('2#{}', '3'), ('1{}', '-3'), ('{}k', '8'), ('{}000', '-'), ('{}{}', '-3'))]
	# a sum on a here-document's line that begins with a #
	refused += [('cat <<E\n# $(( {} + 1 ))\nE', '{}', 'x')]
	refused += [('v=1; ' + job % '${v}{}', '}{}', '3'),('v=1; ' + job % '$v{}', '$v{}', '3'), ('v=1; ' + job % '0x{}$v', '0x{}$', '1F'), ('v=1; ' + job % '{}`echo 0`', '{}`', '0x1F')]
	for template, word, line in refused:
		proc = _ran(shell, template, line, tmp_path)
		if proc.returncode != 2 or proc.stdout != f'not a whole number, as {{}} inside $(( )) has to be: {word.replace("{}", line)}\n':
			wrong.append((template, line, proc.returncode, proc.stdout))
	# digits that the template writes next to a line's make one number with them, in every shell; total--3 is an error to bash, and a[0]--3 too
	sums = [('10#{} + 1', '08', 9), ('10#"{}"', '-3', -3), ('0x{}', 'fF', 255), ('16#{}', 'ff', 255), ('0{}', '644', 420), ('1{} - 100', '08', 8), ('{}00', '08', 800),
		('{}50', '0', 50), ('{}000', '3 ', 3000), ('{}00', '0x1F', 7936), ('0x{}00', '1F', 7936), ('16#{}00', 'ff', 65280), ('0{}0', '7', 56), ('{}#ff', '16', 255), ('{}0{}', '08', 8008),
		('v-{}', '-3', 3), ('v +{}', '+3', 3), ('{}-{}', '-3', 0), ('100 {}', '+5', 105), ('100 {}', '-0', 100), ('100 {}00', '+5', 600), ('v+{}', '+5', 5)] + ([('a[0]-{}', '-3', 3)] if shell[0] == 'bash' else [])
	wrong += [(template, line) for template, line, answer in sums if _ran(shell, 'echo $(( %s ))' % template, line, tmp_path).stdout != f'{answer}\n']
	# no blank before the number, which would be a part of a key or a pattern. ( bash has keys from version 4: a Mac's own is 3.2 )
	keys = shell[0] == 'bash' and _ran(shell, 'declare -A p && echo {}', 'y', tmp_path).stdout == 'y\n'
	wrong += [(template, line) for template, line, answer in [('v=1238; echo $(( ${v%{}} + 1 ))', '8', 124), ('v=00; echo $(( {}$v + {}${v} + 10#{}$(echo 0) ))', '08', 1680)] + ([('declare -A p; p[8]=80; echo $(( p[{}] + ${p[{}]} ))', '08', 160)] if keys else [])
		if _ran(shell, template, line, tmp_path).stdout != f'{answer}\n']
	# beside the sum the line stays as it is, and in a function, whose $1 is its own, the sum has the line's number too
	assert _ran(shell, 'f() { echo "$1" $(( {} + 1 )); }; f "{}"; f a', '08', tmp_path).stdout == '08 9\na 9\n'
	assert wrong == []


def test_only_the_digits_that_every_shell_reads_are_a_number_in_a_sum():
	# ( an Arabic-Indic, a fullwidth and a superscript digit: int() takes the first two )
	for line, number in (('3', '3'), ('\u0663', None), ('\uff13', None), ('\xb2', None), ('3\n', None)):
		assert multiCMD._whole_number('{}', line) == number, repr(line)


def test_shell_template_keeps_the_placeholder_out_of_the_shell_code():
	# ( but for a number inside $(( )): the pieces of the script around each, and the word it stands in )
	assert multiCMD._shell_template('echo $(({}+1)) {} $(( 10#{} ))') == (['echo $((', '+1)) "$1" $(( ', ' ))'], ['{}', '10#{}'])
	assert multiCMD._shell_template('echo $(( 10#"{}" + \'{}\' )) "{}"') == (['echo $(( ', ' + ', ' )) "$1"'], ['10#{}', '{}'])
	assert multiCMD._shell_template('echo $(( 0x{}00 - "{}"{} ))') == (['echo $(( ', ' - ', ' ))'], ['0x{}00', '{}{}'])
	assert multiCMD._shell_template('echo $(( $(wc -l < {}) + 1 )) "{}"') == (['echo $(( $(wc -l < "$1") + 1 )) "$1"'], [])
	assert multiCMD._shell_template('echo {}') == (['echo "$1"'], [])
	assert multiCMD._shell_template('echo "x{}y"') == (['echo "x$1y"'], [])
	assert multiCMD._shell_template("echo '{}'") == (["echo ''\"$1\"''"], [])
	assert multiCMD._shell_template('echo \\"{}') == (['echo \\""$1"'], [])
	assert multiCMD._shell_template('echo') == (['echo "$1"'], [])
	assert multiCMD._fill_templates(['echo {} $(( {} - 1 ))'], ['-08'], shell=True) == [['/bin/sh', '-c', 'echo "$1" $((  -8 - 1 ))', 'mcmd', '-08']]
