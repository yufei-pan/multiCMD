#!/usr/bin/env python3
'''
A manual benchmark ( not a unit test, and not collected by pytest ): how two versions of multiCMD.py wait for a running
command, side by side on this host.

	python3 test_watch_perf.py OLD_DIR NEW_DIR [WHAT ...]

OLD_DIR and NEW_DIR each hold a multiCMD.py ( e.g. `git show v1.79:multiCMD.py > old/multiCMD.py` ). WHAT is any of
short, end, stop, timeout, wakeups ( default: all ). short runs first, alone, with both versions loaded in one Python and
their calls taken in turn; the rest then run together, each version in a Python of its own and both at the same time, so
both meet the same load. It takes about 90 s, and prints, for each measurement, the median and the 95th percentile ( p95 )
in ms for each version, and the new median as a share of the old.

- short: run_command(['true']), one at a time, 6,000 calls taken in turn: the time of each call.
- end: a command prints `x` as it exits, at an age of 0, 0.3 ( 30 one at a time; 300 at 0 ), 2, 10 or 65 s ( 16 at once ):
  the time from its last output reaching multiCMD ( task._last_output ) to run_command returning.
- stop: 16 `sleep 600` at once, each stopped at an age of 0.3, 2, 10 or 65 s: the time from `task.stop = True` to its
  thread having finished ( the kill's own wait between signals, about 10 ms, is in it ).
- timeout: `sleep 600` with an inactivity timeout of 0.3, 2, 10 or 65 s, and one that prints every 0.2 s for 20 s and then
  has 0.5 s ( 16 each, all at once ): its lateness, the time from its last output to run_command returning, less the
  timeout ( the kill's wait is in it ).
- wakeups: 1, and 16 at once, `sleep 80` in a Python of their own: the voluntary context switches a second per command,
  of every thread but the main one ( /proc/self/task/*/status: Linux only ), and the CPU ms a second per command
  ( time.process_time() ), at the ages 0.2 - 1, 3 - 6, 20 - 25 and 62 - 72 s ( one value per window ).
'''
import importlib.util
import json
import os
import statistics
import subprocess
import sys
import threading
import time

AGES = (0.3, 2, 10, 65)
WAKE_WINDOWS = ((0.2, 1.0), (3, 6), (20, 25), (62, 72))


def _load(directory, name='multiCMD'):
	'''The multiCMD.py in directory, as a module of that name ( two versions can be loaded side by side )'''
	spec = importlib.util.spec_from_file_location(name, os.path.join(directory, 'multiCMD.py'))
	module = importlib.util.module_from_spec(spec)
	spec.loader.exec_module(module)
	return module


def _at_once(count, work):
	'''Run work( i ) on count threads at once; their results, in order'''
	results = [None] * count
	def run(i):
		results[i] = work(i)
	threads = [threading.Thread(target=run, args=(i,)) for i in range(count)]
	for thread in threads:
		thread.start()
	for thread in threads:
		thread.join()
	return results


def short(old, new):
	'''Both versions in one Python, a call of each in turn, the first of each pair changing every round'''
	took = ([], [])
	versions = (old, new)
	for round_ in range(10):
		order = (0, 1) if round_ % 2 == 0 else (1, 0)
		for _ in range(300):
			for k in order:
				start = time.monotonic()
				versions[k].run_command(['true'], quiet=True)
				took[k].append(time.monotonic() - start)
	return [{'short: run_command([true]) (6,000 in turn)': t} for t in took]


def _end_to_return(m, age):
	task = m.run_command(['sh', '-c', f'sleep {age}; printf x'], quiet=True, return_object=True)
	returned = time.monotonic()
	assert task.stdout == ['x'], task.stdout
	return returned - task._last_output


def end(m):
	out = {}
	out['end at age 0 (300, one at a time)'] = [_end_to_return(m, 0) for _ in range(300)]
	out['end at age 0.3 (30, one at a time)'] = [_end_to_return(m, 0.3) for _ in range(30)]
	groups = _at_once(3, lambda i: _at_once(16, lambda j: _end_to_return(m, (2, 10, 65)[i])))
	for age, took in zip((2, 10, 65), groups):
		out[f'end at age {age} (16 at once)'] = took
	return out


def _stops_at(m, age):
	tasks = m.run_commands([['sleep', '600']] * 16, max_threads=16, quiet=True, wait_for_return=False, return_object=True)
	time.sleep(age)
	took = []
	for task in tasks:
		asked = time.monotonic()
		task.stop = True
		task.thread.join()
		took.append(time.monotonic() - asked)
	return took


def stop(m):
	groups = _at_once(len(AGES), lambda i: _stops_at(m, AGES[i]))
	return {f'stop at age {age} (16)': took for age, took in zip(AGES, groups)}


def _lateness(m, command, timeout):
	task = m.run_command(command, timeout=timeout, quiet=True, return_object=True)
	returned = time.monotonic()
	assert task.returncode == 124, task.returncode
	return returned - task._last_output - timeout


def timeout(m):
	quiet = ['sleep', '600']
	printing = ['sh', '-c', 'i=0; while [ $i -lt 100 ]; do printf .; sleep 0.2; i=$((i+1)); done; exec sleep 600']
	cases = [(f'timeout {t} s (16)', quiet, t) for t in AGES] + [('timeout 0.5 s after 20 s of output (16)', printing, 0.5)]
	groups = _at_once(len(cases), lambda i: _at_once(16, lambda j: _lateness(m, cases[i][1], cases[i][2])))
	return {name: took for (name, _, _), took in zip(cases, groups)}


def _switches():
	'''Voluntary context switches of every thread of this process but the main one'''
	total = 0
	for tid in os.listdir('/proc/self/task'):
		if int(tid) == os.getpid():
			continue
		try:
			with open(f'/proc/self/task/{tid}/status') as f:
				for line in f:
					if line.startswith('voluntary_ctxt_switches:'):
						total += int(line.split()[1])
		except OSError:
			pass
	return total


def _wakeups(m, count):
	'''The commands' threads are the only ones but the main one here, and none ends before the last window does'''
	if not os.path.isdir('/proc/self/task'):
		return {}
	tasks = m.run_commands([['sleep', '80']] * count, max_threads=count, quiet=True, wait_for_return=False,
		return_object=True)
	start = time.monotonic()
	out = {}
	for begin, finish in WAKE_WINDOWS:
		time.sleep(max(0, start + begin - time.monotonic()))
		t0, s0, c0 = time.monotonic(), _switches(), time.process_time()
		time.sleep(max(0, start + finish - time.monotonic()))
		t1, s1, c1 = time.monotonic(), _switches(), time.process_time()
		span = t1 - t0
		out[f'wakeups/s per command, {count} at once, age {begin}-{finish} s'] = [(s1 - s0) / span / count]
		out[f'CPU ms/s per command, {count} at once, age {begin}-{finish} s'] = [(c1 - c0) / span / count * 1000]
	for task in tasks:
		task.stop = True
	m.join_threads()
	return out


MEASURES = {'end': end, 'stop': stop, 'timeout': timeout, 'wakeups1': lambda m: _wakeups(m, 1),
	'wakeups16': lambda m: _wakeups(m, 16)}


def _percentile(values, share):
	ordered = sorted(values)
	return ordered[min(len(ordered) - 1, int(round(share * (len(ordered) - 1))))]


def _run(args):
	proc = subprocess.Popen([sys.executable, os.path.abspath(__file__)] + args, stdout=subprocess.PIPE,
		universal_newlines=True)
	out, _ = proc.communicate()
	if proc.returncode != 0:
		sys.exit(f'{args} failed ({proc.returncode})')
	return json.loads(out.strip().splitlines()[-1])


def main():
	if len(sys.argv) >= 4 and sys.argv[1] == '--worker':
		m = _load(sys.argv[2])
		print(json.dumps([{'version': m.version, 'results': MEASURES[sys.argv[3]](m)}]))
		return
	if len(sys.argv) >= 4 and sys.argv[1] == '--pair':
		old, new = _load(sys.argv[2], 'multiCMD_old'), _load(sys.argv[3], 'multiCMD_new')
		print(json.dumps([{'version': m.version, 'results': r} for m, r in zip((old, new), short(old, new))]))
		return
	if len(sys.argv) < 3 or not all(os.path.isfile(os.path.join(d, 'multiCMD.py')) for d in sys.argv[1:3]):
		sys.exit(__doc__)
	old, new = sys.argv[1:3]
	what = sys.argv[3:] or ['short', 'end', 'stop', 'timeout', 'wakeups']
	pairs = []
	if 'short' in what:
		pairs.append(_run(['--pair', old, new]))
	rest = [w for w in what if w in MEASURES] + (['wakeups1', 'wakeups16'] if 'wakeups' in what else [])
	done = {}
	def work(w, d):
		done[w, d] = _run(['--worker', d, w])[0]
	threads = [threading.Thread(target=work, args=(w, d)) for w in rest for d in (old, new)]
	for thread in threads:
		thread.start()
	for thread in threads:
		thread.join()
	pairs += [[done[w, old], done[w, new]] for w in rest]
	print(f'Python {sys.version.split()[0]}; times in ms, median / p95 ( wakeups and CPU: one value per window )')
	for a, b in pairs:
		for name in a['results']:
			xa, xb = a['results'][name], b['results'][name]
			scale = 1 if name.startswith(('wakeups', 'CPU')) else 1000
			ma, mb = statistics.median(xa) * scale, statistics.median(xb) * scale
			pa, pb = _percentile(xa, 0.95) * scale, _percentile(xb, 0.95) * scale
			ratio = f'{mb / ma:.2f}x' if ma else '-'
			print(f'{name:<58} {a["version"]}: {ma:9.3f} / {pa:9.3f}   {b["version"]}: {mb:9.3f} / {pb:9.3f}   {ratio}')


if __name__ == '__main__':
	main()
