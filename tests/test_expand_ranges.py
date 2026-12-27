import pytest

from multiCMD import _expand_ranges, _expand_ranges_fast, run_commands


def test_alias_is_fast_implementation():
	assert _expand_ranges is _expand_ranges_fast


def test_numeric_alpha_and_comma():
	assert _expand_ranges("file[1-3].txt") == ["file1.txt", "file2.txt", "file3.txt"]
	assert _expand_ranges("file[a-c].txt") == ["filea.txt", "fileb.txt", "filec.txt"]
	assert _expand_ranges("file[1-2,a-b].txt") == [
		"file1.txt", "file2.txt", "filea.txt", "fileb.txt"
	]
	assert _expand_ranges("file[1-3,5].txt") == [
		"file1.txt", "file2.txt", "file3.txt", "file5.txt"
	]


def test_zero_padding_shorter_endpoint_rule():
	assert _expand_ranges("file[01-03].txt") == [
		"file01.txt", "file02.txt", "file03.txt"
	]
	assert _expand_ranges("[0-10]") == [str(i) for i in range(11)]
	assert _expand_ranges("[01-10]") == [f"{i:02d}" for i in range(1, 11)]


def test_hex_style_alpha_range():
	assert _expand_ranges("v[a-f]") == [f"v{c}" for c in "abcdef"]


def test_multi_bracket_cartesian():
	assert _expand_ranges("[1-2]-[a-b]") == ["1-a", "1-b", "2-a", "2-b"]


def test_variable_assignment_and_reference():
	assert _expand_ranges("[n:3]host[1-n]") == ["host1", "host2", "host3"]


def test_brace_expression_eval():
	assert _expand_ranges("host[{2+3}]") == ["host5"]


def test_passthrough_without_brackets():
	assert _expand_ranges("plainhost") == ["plainhost"]
	assert _expand_ranges("") == [""]


def test_letter_ranges_keep_their_case():
	assert _expand_ranges('host[A-C]') == ['hostA', 'hostB', 'hostC']
	assert _expand_ranges('host[a-c]') == ['hosta', 'hostb', 'hostc']


def test_hex_ranges_keep_padding_and_case():
	assert _expand_ranges('n[08-0b]') == ['n08', 'n09', 'n0a', 'n0b']
	assert _expand_ranges('n[08-0B]') == ['n08', 'n09', 'n0A', 'n0B']
	assert _expand_ranges('[a-10]') == ['a', 'b', 'c', 'd', 'e', 'f', '10']


@pytest.mark.parametrize('text, expanded', [
	('ssh [db-1,db-2,web-1] uptime', ['ssh db-1 uptime', 'ssh db-2 uptime', 'ssh web-1 uptime']),
	('train --lr [1e-5,3e-4]', ['train --lr 1e-5', 'train --lr 3e-4']),
	('logs-[2024-11,2024-12].tgz', ['logs-2024-11.tgz', 'logs-2024-12.tgz']),
	('rm -rf /scratch/run[10-5]', ['rm -rf /scratch/run10-5']),
	('x[c-a]', ['xc-a']), ('x[A-c]', ['xA-c']), ('x[0f-0a]', ['x0f-0a']),
	('[n:0]host[1-n]', ['host1-n']), ('x[{()}]', ['x{()}']),
	('node[1-3,9-7]', ['node1', 'node2', 'node3', 'node9-7']),
])
def test_what_names_nothing_stays_as_it_is_written(text, expanded):
	# read as a range, its end comes before its start ( "db" is hex ). Up to 1.84 it was dropped, and the command ran on what was
	# left of the line: `rm -rf /scratch/run`, web-1 alone
	assert _expand_ranges(text) == expanded
	assert run_commands([['echo'] + text.split()], parse=True, quiet=True) == [[line] for line in expanded]


@pytest.mark.parametrize('text, expanded', [
	('host[{range(1,4)}]', ['host1', 'host2', 'host3']),
	('[n:{max(1,3)}]host[1-n]', ['host1', 'host2', 'host3']),
	('h[a,{max(1,4)}-{4+1},b]', ['ha', 'h4', 'h5', 'hb']),
	('h[{,}]', ['h{,}']), ('h[a,{b]', ['ha', 'h{b']),
])
def test_a_comma_inside_an_expression_is_the_expressions(text, expanded):
	# up to 1.85 it cut the expression in two: `host{range(1` and `host4)}`
	assert _expand_ranges(text) == expanded


@pytest.mark.parametrize('text, expanded', [('[0-F]', '0123456789ABCDEF'), ('[8-B]', '89AB'), ('[0-f]', '0123456789abcdef'),
	('[A-C]', 'ABC'), ('[y-B]', 'yzAB'), ('[8-b]', '89ab')])
def test_a_digit_to_an_upper_case_hex_digit_is_a_hex_range(text, expanded):
	# up to 1.85 [0-F] gave 42 names: the lower case letters lie between
	assert _expand_ranges(text) == list(expanded)


def test_range_with_an_empty_end_is_a_plain_token():
	assert _expand_ranges('[-5]') == ['-5']


def test_ipv6_addresses_pass_through():
	assert _expand_ranges('ping [fe80::1,fe80::2]') == ['ping fe80::1', 'ping fe80::2']


def test_escaped_colon_is_literal():
	assert _expand_ranges('curl [web1\\:8080,web2\\:8080]') == ['curl web1:8080', 'curl web2:8080']


def test_variables_do_not_leak_between_calls():
	assert _expand_ranges('[n:3]host[1-n]') == ['host1', 'host2', 'host3']
	assert _expand_ranges('disk[n]') == ['diskn']


def test_variables_are_shared_within_one_run_commands_call():
	assert run_commands(['echo [n:2]first', 'echo second[1-n]'], parse=True, quiet=True) == \
		[['first'], ['second1'], ['second2']]


def test_explicit_variables_dict_is_used():
	variables = {}
	_expand_ranges('[n:2]', variables)
	assert variables == {'n': '2'}
