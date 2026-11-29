import threading
import time

import pytest

from multiCMD import join_threads, run_commands


def test_batch_stdout():
	assert run_commands(
		[["echo", "hello"], ["echo", "world"]], quiet=True
	) == [["hello"], ["world"]]


def test_dry_run_and_return_codes():
	cmds = [["echo", "hello"], ["echo", "world"]]
	assert run_commands(cmds, dry_run=True, quiet=True) == [[], []]
	assert run_commands(cmds, return_code_only=True, quiet=True) == [0, 0]


def test_return_objects_preserve_order():
	tasks = run_commands(
		[["echo", "hello"], ["false"], ["echo", "world"]],
		return_object=True,
		quiet=True,
	)
	assert [t.returncode for t in tasks] == [0, 1, 0]
	assert tasks[0].stdout == ["hello"]
	assert tasks[2].stdout == ["world"]


def test_parse_expands_commands():
	result = run_commands([["echo", "[0-10]"]], quiet=True, parse=True)
	assert result == [[str(i)] for i in range(11)]


@pytest.mark.slow
def test_timeout_mixed_batch():
	result = run_commands(
		[["sleep", "2"], ["echo", "done"]],
		timeout=0.3,
		quiet=True,
		with_stdErr=True,
		max_threads=2,
	)
	assert "Timeout!" in "\n".join(result[0])
	assert result[1] == ["done"]


@pytest.mark.slow
def test_max_threads_scheduling():
	# Port of legacy test_run_commands_max_threads with slightly tighter sleeps.
	# With max_threads=2, only 2 of the 3 sleeps can run concurrently, so the
	# 3rd is queued behind the first 2 and won't start (let alone finish)
	# until one of them completes around t=0.6s.
	cmds = [["sleep", "0.6"], ["sleep", "0.6"], ["sleep", "0.6"]]
	tasks = run_commands(
		cmds,
		wait_for_return=False,
		timeout=0,
		quiet=True,
		return_object=True,
		max_threads=2,
	)
	time.sleep(0.2)
	alive = sum(1 for t in tasks if t.returncode is None)
	assert alive == 3

	# By ~0.8s, exactly 2 of the 3 sleeps have had time to finish (the ones
	# that started immediately); the 3rd was blocked until ~0.6s and is
	# still running. If max_threads were not enforced (e.g. unbounded),
	# all 3 would already be finished by this point.
	time.sleep(0.6)
	finished = sum(1 for t in tasks if t.returncode is not None)
	assert finished == 2

	deadline = time.time() + 3
	while any(t.returncode is None for t in tasks) and time.time() < deadline:
		time.sleep(0.05)
	assert [t.returncode for t in tasks] == [0, 0, 0]


@pytest.mark.slow
def test_max_threads_scheduling_wall_time():
	# Direct wall-time invariant: with max_threads=2, three 0.6s sleeps must
	# take noticeably longer than a single 0.6s batch (2 batches of work),
	# whereas with an unbounded/8-thread pool they'd all run concurrently
	# and finish in ~0.6s.
	cmds = [["sleep", "0.6"], ["sleep", "0.6"], ["sleep", "0.6"]]
	start = time.time()
	run_commands(
		cmds,
		wait_for_return=True,
		timeout=0,
		quiet=True,
		max_threads=2,
	)
	elapsed = time.time() - start
	assert elapsed >= 1.1


@pytest.mark.slow
def test_shared_semaphore_bounds_concurrency():
	sem = threading.Semaphore(1)
	# With sem=1, two 0.3s sleeps cannot overlap even if max_threads=2
	t0 = time.time()
	run_commands(
		[["sleep", "0.3"], ["sleep", "0.3"]],
		quiet=True,
		max_threads=2,
		sem=sem,
	)
	elapsed = time.time() - t0
	assert elapsed >= 0.55


def test_raise_error_batch():
	with pytest.raises(Exception, match="Commands failed"):
		run_commands([["true"], ["false"]], quiet=True, raise_error=True)


# ---- max_threads reads as AsyncExecutor reads it ( 1.74 ), whatever the number of commands, before anything runs

@pytest.mark.parametrize('wait', [True, False], ids=['waits', 'fire-and-forget'])
@pytest.mark.parametrize('count', [1, 2, 3])
@pytest.mark.parametrize('max_threads', [1.5, 2.5, float('nan'), None, '2'])
def test_a_max_threads_that_is_not_a_whole_number_is_a_type_error_before_anything_runs(tmp_path, max_threads, count, wait):
	# 1.73 raised for a float only where it counted its workers, when it waited and had at least as many commands as the
	# float, and ran the commands otherwise
	commands = [['touch', str(tmp_path / str(n))] for n in range(count)]
	with pytest.raises(TypeError):
		run_commands(commands, max_threads=max_threads, quiet=True, wait_for_return=wait)
	join_threads(timeout=5)
	assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize('wait', [True, False], ids=['waits', 'fire-and-forget'])
@pytest.mark.parametrize('count', [1, 2])
@pytest.mark.parametrize('max_threads', [2.0, 0.5, float('inf')])
def test_a_whole_float_one_below_1_or_inf_runs_every_command(max_threads, count, wait):
	tasks = run_commands([['true']] * count, max_threads=max_threads, quiet=True, wait_for_return=wait, return_object=True)
	join_threads(timeout=10)
	assert [task.returncode for task in tasks] == [0] * count


@pytest.mark.slow
@pytest.mark.parametrize('wait', [True, False], ids=['waits', 'fire-and-forget'])
@pytest.mark.parametrize('max_threads, most', [(2.0, 2), (0.5, 3), (float('inf'), 3)])
def test_a_whole_float_counts_as_its_int_and_one_below_1_or_inf_as_no_limit(tmp_path, max_threads, most, wait):
	# three commands, each counting the ones running half a second after it started
	script = 'touch "$1/$2"; sleep 0.5; ls "$1" | wc -l; rm "$1/$2"'
	commands = [['sh', '-c', script, 'sh', str(tmp_path), str(n)] for n in range(3)]
	tasks = run_commands(commands, max_threads=max_threads, quiet=True, wait_for_return=wait, return_object=True)
	join_threads(timeout=10)
	assert [task.returncode for task in tasks] == [0] * 3
	assert max(int(task.stdout[0]) for task in tasks) == most
