#!/usr/bin/env python3
# /// script
# requires-python = ">=3.6"
# dependencies = []
# ///
#%% imports
import _thread
import argparse
import atexit
import collections
import collections.abc
import errno
import functools
import io
import itertools
import math
import operator
import os
import re
import select
import shlex
import shutil
import signal
import stat
import string
import subprocess
import sys
import threading
import time
import traceback
from pprint import pformat

# glibc loads libgcc_s.so.1 the first time a thread calls pthread_exit, and aborts the process when it cannot: with every
# descriptor of the process taken, as while starts wait for descriptors. Python 3.6 to 3.8 call it at every thread's end, and
# Python before 3.14 for a daemon thread that wakes once the interpreter finalizes ( 3.9 to 3.12 abort there ). Loaded here,
# while a descriptor is free, it is there for every thread, the program's own too. Through _ctypes, not ctypes: about 0.5 ms
# against 3 to 4. Where it is needed and cannot be loaded ( glibc, but no _ctypes or no such library ) no start waits for
# descriptors: one that meets the open-file limit fails at once, as in 1.80 ( see _start ), so that no thread of ours waits
# on when the program exits. Where it is not needed ( no glibc: musl, macOS ) starts wait for descriptors whether it loaded or not
_STARTS_MAY_WAIT = True
if sys.version_info < (3, 14) and sys.platform.startswith('linux'):
	try:
		import _ctypes
		_ctypes.dlopen('libgcc_s.so.1')
	except Exception:
		try:
			# ( glibc says so without ctypes, which may be what is missing )
			_STARTS_MAY_WAIT = not os.confstr('CS_GNU_LIBC_VERSION').startswith('glibc')
		except (AttributeError, OSError, ValueError):
			pass

#%% global vars
version = '1.87'
__version__ = version
COMMIT_DATE = '2026-12-28'
# fire-and-forget threads (run_commands with wait_for_return=False) that join_threads() waits on. multiCMD takes no
# lock for it: each update is one dict operation and each snapshot one dict.copy(), as for _live_procs below ( a dict used
# as an ordered set ). A finished one is found by its own done flag ( see _reap_done )
__running_threads = {}
# before 3.9.8, and on 3.10.0, a Thread.join() that a Ctrl-C interrupts right after it took the thread's tstate lock
# leaves the lock held, and every later Thread.join() without a timeout blocks for good ( bpo-45274, fixed in 3.9.8 and 3.10.1 )
_JOIN_MAY_HANG = sys.version_info < (3, 9, 8) or sys.version_info[:3] == (3, 10, 0)

# immutable helpers compiled once at import time
_BRACKET_RX   = re.compile(r'\[([^\]]+)\]')
_ALPHANUM     = string.digits + string.ascii_letters
_ALPHA_IDX    = {c: i for i, c in enumerate(_ALPHANUM)}
# a ':' not preceded by a backslash; '\:' is a literal colon inside [...]
_UNESCAPED_COLON_RX = re.compile(r'(?<!\\):')
# a ',' that separates two elements inside [...]: not one inside an {expression}
_COMMA_RX = re.compile(r',(?![^{}]*\})')

SUDO_PATH = shutil.which("sudo")
USE_SUDO = False
_IS_POSIX = os.name == 'posix'
# Popen(process_group=) exists from Python 3.11; older Pythons start commands through _PGROUP_EXEC
_HAS_PROCESS_GROUP = sys.version_info >= (3, 11)
# exec wrapper for Python < 3.11: joins a new process group, then becomes the command.
# Not preexec_fn, tried and measured ( it would save the wrapper's interpreter start ): on 3.6 the forked child frees
# the other threads' top frames, so the destructors of their locals run in the child and flush the buffers it
# duplicated, writing a caller's open file twice. On 3.7 - 3.10 preexec_fn runs the at-fork hooks, Python code in the
# parent: a Ctrl-C at the start of logging's _releaseLock can leave its lock held, and every later command started on
# another thread hangs on it.
# Not a new session ( setsid ) either: that would hide the terminal from sudo, and with it what sudo -v remembered for it.
# It runs in this process's own environment ( so it starts wherever this Python does, LD_LIBRARY_PATH and the
# like included ). It starts with SIGINT blocked, as a Python that a SIGINT reaches while it initializes aborts with a core
# dump ( 3.6, 3.7 ) or exits 1 with 'Fatal Python error' ( 3.8 - 3.10 ), and a stop sends SIGINT first: its second argument
# 'u' has it unblock SIGINT ( '-': the caller had it blocked, and so does the command ).
# Its first argument is '-' ( the command inherits the wrapper's environment as it is ) or N:
# the command's own environment is then the N NAME=VALUE entries in the wrapper's variables
# _MULTICMD_ENV_0 .. _MULTICMD_ENV_<N-1>, handed over by exec itself ( nothing can be cut short ), and it
# runs with exactly those, found in their PATH like Python 3.11+'s Popen does. A missing or malformed entry
# stops it with 126 before anything runs. Python 3.7-3.10 coerce a C locale for themselves and set LC_CTYPE
# in the wrapper's environment: only a command started with '-' inherits that ( as it always has ).
_ENV_VAR = '_MULTICMD_ENV_'
_PGROUP_EXEC = (
	# only built-in modules: `import os, signal` is half of what the wrapper costs ( signal pulls in enum, os the path
	# modules ), so the os helpers are spelled out for POSIX, the only place the wrapper runs
	"import posix,_signal,sys\n"
	# Python ignores SIGPIPE / SIGXFSZ at startup and an ignored signal survives exec; give the command the defaults
	"for n in ('SIGPIPE','SIGXFSZ'):\n"
	"\tif hasattr(_signal,n):_signal.signal(getattr(_signal,n),_signal.SIG_DFL)\n"
	"posix.setpgid(0,0)\n"
	"a=sys.argv\n"
	# 'u': SIGINT was blocked for the start only ( see _spawn_process ). A stop's SIGINT that came meanwhile ends the
	# wrapper now, as it would end the command; an ignored SIGINT stays ignored
	"if a[2]=='u':\n"
	"\tif _signal.getsignal(_signal.SIGINT)!=_signal.SIG_IGN:_signal.signal(_signal.SIGINT,_signal.SIG_DFL)\n"
	"\t_signal.pthread_sigmask(_signal.SIG_UNBLOCK,(_signal.SIGINT,))\n"
	"c=a[3]\n"
	"v=None\n"
	"if a[1]!='-':\n"
	"\ttry:\n"
	# read, not pop: the command is started with exactly the environment built here
	"\t\tv=dict(posix.environ[b'_MULTICMD_ENV_%d'%i].split(b'=',1) for i in range(int(a[1])))\n"
	"\texcept(KeyError,ValueError):\n"
	"\t\tsys.stderr.write('multiCMD: incomplete environment for %r\\n'%c);sys.exit(126)\n"
	"def x(f):\n"
	"\tif v is None:posix.execv(f,a[3:])\n"
	"\tposix.execve(f,a[3:],v)\n"
	"def g(f):\n"
	"\ttry:return posix.stat(f).st_mode&0o170000==0o100000\n"
	"\texcept(OSError,ValueError):return False\n"
	"try:\n"
	"\tif '/' in c:x(c)\n"
	# a bare name: try the regular files by that name in the PATH directories in turn ( see _spawn ); the first
	# failure other than ENOENT / ENOTDIR says why it cannot run, and without one it is not found
	"\tp=(posix.environ if v is None else v).get(b'PATH')\n"
	"\tr=None\n"
	"\tfor d in ("+repr(os.defpath)+" if p is None else p.decode(sys.getfilesystemencoding(),'surrogateescape')).split(':'):\n"
	"\t\td=d or '.'\n"
	"\t\tf=d+c if d.endswith('/') else d+'/'+c\n"
	"\t\tif g(f):\n"
	"\t\t\ttry:x(f)\n"
	"\t\t\texcept(FileNotFoundError,NotADirectoryError):pass\n"
	"\t\t\texcept OSError as e:r=r or e\n"
	"\traise r or FileNotFoundError(2,posix.strerror(2),c)\n"
	# a plain command reports as it always has; one with an environment as Popen does ( Python 3.11+: the error with the command as given )
	"except OSError as e:\n"
	"\tsys.stderr.write((str(e) if a[1]=='-' else str(OSError(e.errno,e.strerror,c)))+'\\n')\n"
	"\tsys.exit(127 if isinstance(e,FileNotFoundError) else 126)\n"
)
# blocked while a command starts and inherited by it: reading the terminal from a background
# process group then fails with EIO instead of the kernel stopping the command
_TTY_SIGNALS = {signal.SIGTTIN, signal.SIGTTOU} if _IS_POSIX else set()
# commands still running: Popen -> process group id ( None when the command has no group of its own )
_live_procs = {}
# commands that exited while something they started still holds their output open, and a waiting
# call is still reading it: Popen -> process group id. kill_all() reaches these, the exit hook does not
_draining = {}
# commands being waited for ( _watch ): Task -> the lock its wait steps on, which a stop and the end of its output release;
# and starts in line for the start gate ( _await_descriptors ): Task -> the lock it waits its turn on, which a stop releases.
# A call that stops for a reader gone ( Task._unread ) releases both kinds of its commands
_watching = {}
# multiCMD takes no lock for these: each update is one dict operation and each snapshot one dict.copy(), atomic
# with the GIL and under the dict's own lock without it. A `with lock:` on the main thread can be left holding the
# lock by a Ctrl-C landing at one instruction of the `with` ( Python 3.6 - 3.9 and 3.14 ), which would hang
# kill_all() and the exit hook.
# set once the "cannot use a pty" warning has been printed
_PTY_WARNED = False
# set by the exit hook, and by mcmd's signal handler before it stops the commands: from then on no command asked for before starts, and one
# that started meanwhile stops ( see _kill_running_at_exit and _cut_by_exit )
_exiting = False

#%% objects
class Task:
	'''
	One command and what came of it
	@attributes:
		command: The command ( a list of arguments, or a string in shell mode )
		returncode: Its exit status ( None until it has finished, and for a command that never ran: stopped before it
			started, or a dry run; 127 or 126 when it cannot run, -1 when multiCMD fails to start it, 124 after a timeout )
		stdout, stderr: Its output lines ( list[str]; one list, stdout, in pty mode )
		thread: The thread that runs it ( None for a serial run, and until it starts; a pool's or an executor's task has it
			only while it runs; one of run_commands( wait_for_return=False ) keeps it )
		stop: Set it to stop the command, or to keep it from starting. Kept in the object's dict, as a plain attribute is
			( vars(), pickles and copies are as for one ), and a property only so that setting it wakes the command's wait
			( _watch ); it cannot be deleted, and reads False when the dict has none ( a Task made without __init__ )
		start_time, end_time: When it started and finished ( time.time(); None until then ), and duration
	'''
	# whether sudo is to send a signal of ours that does not reach it ( see _send ): for what multiCMD put under sudo ( _build_tasks ), but
	# under sudo 1.9.9. Here, not in __init__: the dict of a task under none stays as it was
	_under_sudo = False

	def __init__(self, command):
		self.command = command
		self.returncode = None
		self.stdout = []
		self.stderr = []
		self.thread = None
		self.stop = False
		# wall-clock times the command started and finished ( None until then )
		self.start_time = None
		self.end_time = None
		# monotonic time of the latest output; drives the inactivity timeout
		self._last_output = None
		# set once the command is done with; readers still draining after a kill stop recording
		self._finalized = False
		# whether stdout and stderr were merged into one pty
		self._pty = False
		# whether multiCMD itself failed to run or reap the command ( returncode -1 is then not a SIGHUP death )
		self._error = False
		# this command's own environment ( see _check_env ): env replaces the inherited one, extra_env is applied on top
		self._env = None
		self._extra_env = None
		# the descriptors the command inherits, at the same numbers ( see _check_pass_fds ): a sorted tuple of ints
		self._pass_fds = ()
		# whether the main thread asked for it once the exit hook had begun ( an atexit handler's call: see _cut_by_exit ): cleared
		# where a call it waited in ends ( _end_call_at_exit ), and set for good for a call it did not wait in ( not waited for, an
		# executor's, a dry run ): no thread of those writes, they run quiet or the main thread writes their lines
		self._at_exit = False
		# not empty once a shown command of its call went on printing after stdout's reader quit ( _read_stream ): its waits and
		# starts ask it as they ask stop, so the call stops as one ( _build_tasks gives the tasks of a call one list )
		self._unread = []

	def __iter__(self):
		yield from (
			('command', self.command),
			('returncode', self.returncode),
			('stdout', self.stdout),
			('stderr', self.stderr)
		)

	def __repr__(self):
		return f"""Task(command={pformat(self.command)},
returncode={self.returncode!r},
stdout=
{pformat(self.stdout)},
stderr=
{pformat(self.stderr)},
stop={self.stop!r})"""

	def __str__(self):
		return pformat(dict(self))

	@property
	def stop(self):
		'''Whether the command is to stop, or not start ( see the class ); False for a Task that never set it'''
		return self.__dict__.get('stop', False)

	@stop.setter
	def stop(self, value):
		# under its own name in the object's dict, where a plain attribute is ( the store before the wake: _watch reads it )
		self.__dict__['stop'] = value
		if value:
			# its command's _watch, or its start in line for the start gate ( _await_descriptors ), looks now, not at its next step
			lock = _watching.get(self)
			if lock is not None:
				_wake(lock)

	def is_alive(self):
		return self.thread is not None and self.thread.is_alive()

	@property
	def duration(self):
		'''
		How long the command ran, in seconds ( None if it has not both started and finished )
		'''
		if self.start_time is None or self.end_time is None:
			return None
		return self.end_time - self.start_time

class CommandError(Exception):
	'''
	Raised by run_command / run_commands with raise_error=True when commands fail

	The message starts with "Commands failed" and lists each failed command with its return code
	and last error line.
	@attributes:
		tasks: The failed Task objects ( list[Task] )
	'''
	def __init__(self, tasks, total=None):
		self.tasks = list(tasks)
		self._total = total = len(self.tasks) if total is None else total
		lines = [f'Commands failed ({len(self.tasks)} of {total}):']
		for task in self.tasks:
			line = f'  [rc {task.returncode}] {_quote_command(task.command)}'
			last = _last_output_line(task)
			if last:
				line += ': ' + last
			lines.append(line)
		super().__init__('\n'.join(lines))

	def __reduce__(self):
		# ( an exception is unpickled from its message alone, which this one is not made from: a worker of a process pool that
		# raised it left the pool waiting for good )
		return type(self), (self.tasks, self._total)

class _Call:
	'''
	One run_commands() call of an AsyncExecutor, queued with the commands it has still to start ( internal )
	It stands in for the semaphore in each of its commands' threads: entering is free ( the dispatcher took what the
	command holds before it started it ), exiting gives it back. release() is the one place that gives it back, for the
	thread and for a command the dispatcher never started.
	@attributes:
		entries: The ( task, decor ) of the commands not started yet ( collections.deque; changed under the executor's lock )
		sem: The semaphore each command takes a permit from ( None: none )
		slots: The call's own limit, a slot for each command that runs ( threading.Semaphore | None: none )
		wake: The lock the executor's dispatcher waits on ( see _wake )
	'''
	__slots__ = ('entries', 'sem', 'slots', 'wake', 'timeout', 'quiet', 'dry_run', 'use_pty')

	def __init__(self, sem, slots, wake, timeout, quiet, dry_run, use_pty):
		self.entries = collections.deque()
		self.sem = sem
		self.slots = slots
		self.wake = wake
		self.timeout = timeout
		self.quiet = quiet
		self.dry_run = dry_run
		self.use_pty = use_pty

	def __enter__(self):
		return self

	def __exit__(self, *exc_info):
		self.release()
		return False

	def release(self, permit=True):
		'''Give back what a command held: its slot of the call's limit, and its permit if it had one yet'''
		try:
			if permit and self.sem is not None:
				self.sem.release()
		finally:
			if self.slots is not None:
				self.slots.release()
				# the dispatcher may be waiting for a slot: it looks again now
				_wake(self.wake)

def _wake(lock):
	'''
	Wake the thread that waits on lock with a timeout, or the next one to ( internal ): a bare lock held from the start, that
	the waiter tries to take for a step at a time and a waker releases. One C call each, so no interrupt can jam it ( see
	_Done ); releasing it twice is a RuntimeError, which only says a wake is already waiting
	'''
	try:
		lock.release()
	except RuntimeError:
		pass

class _Done:
	'''
	A flag that is set once, and that threads can wait for ( internal ): a threading.Event no interrupt can jam

	threading.Event waits and sets under a Condition, whose Python-level __enter__ takes its lock in C and
	returns: a KeyboardInterrupt landing in between ( on the main thread ) leaves that lock held for good, and
	every later set() or wait() then blocks ( seen on free-threaded 3.13t; the window exists on every CPython ).
	Here flag is the state, and the bare lock _wake is only there to wake waiters early: it is held from the
	start, and set() stores flag, then releases _wake, once ( setdefault() says which set() does: an unlocked lock
	cannot be released again ). A waiter never holds it with `with`: it tries to take it for one 0.1 s step at a
	time, lets it go at once when it got it, and looks at flag after every step. A lock a waiter was interrupted
	holding, or that a set() cut short never released, only costs the other waiters one step each.
	@attributes:
		flag: Whether it is set ( bool )
	'''
	def __init__(self):
		self.flag = False
		self._wake = threading.Lock()
		self._wake.acquire()
		# ( who releases _wake: the first set() to get there )
		self._released = {}

	def is_set(self):
		return self.flag

	def set(self):
		self.flag = True
		mine = object()
		if self._released.setdefault('by', mine) is mine:
			self._wake.release()

	def wait(self, timeout=None, longest=0.1):
		'''
		Wait until it is set, up to timeout seconds ( None: for as long as it takes ), in steps of at most longest seconds
		@returns:
			bool: Whether it is set
		'''
		deadline = None if timeout is None else time.monotonic() + timeout
		while not self.flag:
			step = longest if deadline is None else min(longest, deadline - time.monotonic())
			if step <= 0:
				return False
			if self._wake.acquire(True, step):
				# ( only to wake up: the next waiter gets it at once )
				self._wake.release()
		return True

# How long an interrupted _Thread.start waits for its helper to finish the start, so _started is right when the interrupt
# reaches the caller: a main-thread start through the helper took 40 us (median) and 74 us (p90) on Python 3.14, and 2 ms
# at 3.6's p90 on a host loaded past its 32 cores ( measured for 1.60 ); 1 s is the bound in which hpcp acts on a stop
# (_check_stop), so the wait never holds an interrupt longer than that.
_START_WAIT = 1
# what a thread's start raises when the thread cannot be made ( "can't start new thread", no memory for it ). Anything else that
# comes out of one is what a signal handler of the program's raised on the main thread: an interrupt
_CANNOT_START = (RuntimeError, MemoryError)

def _refuse_as_python_ends():
	'''
	What Python 3.12 and later answer a thread's start with as the interpreter finalizes ( from a __del__, after the atexit handlers ), on
	every Python ( internal ): before, the thread never ran, and the wait for it never ended
	'''
	if sys.is_finalizing():
		raise RuntimeError("can't create new thread at interpreter shutdown")

def _start_in_helper(thread, done, failed):
	'''threading.Thread.start( thread ) in a thread no signal handler runs in ( internal, see _Thread.start )'''
	try:
		threading.Thread.start(thread)
	except BaseException as e:
		failed.append(e)
	finally:
		done.set()

class _Thread(threading.Thread):
	'''
	A daemon thread that reports itself done, for every thread multiCMD starts and waits for but a serial run's and a
	command's output readers ( _BareThread ) ( internal )

	On Python 3.9.8 through 3.12 a Thread.join() that a KeyboardInterrupt interrupts leaves the thread flagged
	as stopped while it still runs ( CPython bpo-45274 ): Thread.is_alive() is then False and Thread.join()
	returns at once, for good. done is set by the thread itself once its target has returned or raised, and
	is_alive() and join() go by it, so they stay right on every Python, whatever join was interrupted before:
	- join(timeout) waits for done ( _Done.wait(), in 0.1 s steps, so a Ctrl-C reaches the waiting thread ), bounded
	  by timeout, and once done is set it joins the thread itself, which releases its stack ( from Python 3.13 a
	  finished thread nobody joined keeps its stack mapped for as long as the Thread object lives ), within
	  what is left of timeout: a thread whose target has finished is done, whether or not it has left yet;
	- is_alive() is True from its start until done is set. A thread that never started is not alive, and join()
	  returns at once for it.
	done is a _Done, not a threading.Event, so no interrupt can leave it blocking anyone.
	@attributes:
		task: The Task the thread runs ( None for a dispatcher or pool worker )
		done: Set once the target has returned or raised ( a _Done )
	'''
	def __init__(self, target, args=(), task=None):
		super().__init__(target=target, args=args, daemon=True)
		self.task = task
		self.done = _Done()
		# ( in a child forked meanwhile only the forking thread exists )
		self._pid = os.getpid()

	def start(self):
		'''
		threading.Thread.start(), from a helper thread when called on the main thread: Python runs a signal's handler only
		on the main thread, and one that raised inside start() there could leave threading's own locks held ( see
		_BareThread ). The helper is started by one C call, its ident stored by C ( list.extend over map ) before Python can
		raise, and the caller waits on a _Done. An interrupt there waits for the helper ( _START_WAIT at most ), then is
		raised: _started then says whether the thread runs. Off the main thread no handler runs, and start() is called
		directly.
		'''
		if _thread.get_ident() != threading.main_thread().ident:
			return super().start()
		_refuse_as_python_ends()
		done, failed, helper = _Done(), [], []
		try:
			helper.extend(map(_thread.start_new_thread, (_start_in_helper,), ((self, done, failed),)))
			done.wait()
		except BaseException:
			if helper:
				done.wait(_START_WAIT)
			raise
		if failed:
			raise failed[0]

	def run(self):
		try:
			super().run()
		finally:
			self.done.set()

	def is_alive(self):
		return self._started.is_set() and not self.done.flag and self._pid == os.getpid()

	def join(self, timeout=None):
		# ( in a child forked meanwhile the thread does not exist: nothing ever sets done there )
		if self._pid != os.getpid() or not self._started.is_set():
			return
		deadline = None if timeout is None else time.monotonic() + timeout
		if not self.done.wait(timeout):
			return
		left = None if deadline is None else max(0, deadline - time.monotonic())
		if _JOIN_MAY_HANG:
			# its target has finished, so it is only leaving: never block on a lock an interrupted join left held
			left = 1 if left is None else min(left, 1)
		super().join(left)

class _BareThread:
	'''
	A thread started by one C call, _thread.start_new_thread ( internal ): each command of a serial run on the main
	thread runs on one ( _run_serial ), and a command's output readers are two. Its start takes no threading lock in the calling thread and waits
	on nothing there: threading.Thread.start() takes _active_limbo_lock and waits on the new thread's _started Event, and a Ctrl-C that
	Python raised inside it on the main thread left either held, and every later thread start blocked. Nor is there a
	Thread object to free there, whose weakref callback would drop a Ctrl-C. ident holds its number once it is started, stored by C as
	in _Thread.start: whatever a signal's handler raises as the C call returns finds the thread started, as it is. done is a _Done ( no
	interrupt jams it ); is_alive() and join() go by the two. Not in threading.enumerate(), and
	threading's trace, profile and excepthook do not reach it: an exception its target raises is reported by Python's
	hook for a thread it started ( sys.unraisablehook from 3.8 ). Detached: its stack goes when it ends.
	'''
	__slots__ = ('_target', '_args', 'done', 'ident', '_pid')

	def __init__(self, target, args=()):
		self._target, self._args = target, args
		self.done, self.ident = _Done(), []
		# ( in a child forked meanwhile only the forking thread exists )
		self._pid = os.getpid()

	def start(self):
		_refuse_as_python_ends()
		self.ident.extend(map(_thread.start_new_thread, (self._run,), ((),)))

	def _run(self):
		try:
			self._target(*self._args)
		finally:
			self.done.set()

	def is_alive(self):
		return bool(self.ident) and not self.done.flag and self._pid == os.getpid()

	def join(self, timeout=None):
		if self._pid == os.getpid() and self.ident:
			self.done.wait(timeout)

def _any_alive(threads):
	'''
	Whether any of the threads is alive ( internal )
	'''
	for thread in threads:
		if thread.is_alive():
			return True
	return False

def _reap_done(tracked, clear=False):
	'''
	Join the threads of tracked ( a dict used as an ordered set of _Thread ) that have finished and forget them ( internal )
	Joining releases the thread's stack: a finished thread that is still referenced but never joined keeps its stack
	mapped. A finished thread is found by its own done flag and forgotten last, so every step can be done again: a Ctrl-C
	at any point leaves it to the next call. In a forked child the parent's threads do not exist: they are forgotten.
	@params:
		tracked: The tracked threads
		clear: Whether a finished thread's task drops it ( an executor's task has a thread only while it runs )
	@returns:
		list[_Thread]: The threads still tracked once the pass is done, in the order they were tracked: the ones that had
			not finished when it looked, and any tracked since ( one that finishes meanwhile is forgotten by the next call )
	'''
	pid = os.getpid()
	for thread in tracked.copy():
		if thread._pid == pid:
			if not thread.done.flag:
				continue
			thread.join()
			if clear and thread.task is not None and thread.task.thread is thread:
				# a finished Thread object costs ~2 KB, and the task outlives it in the executor's tasks
				thread.task.thread = None
		tracked.pop(thread, None)
	# not a list built during the pass: a dispatcher that starts its last command and ends while the pass joins the finished
	# threads is forgotten by it, and the command's thread, tracked after the pass took its snapshot, is the one left to list
	return list(tracked.copy())

def _check_started(threads):
	'''
	Raise RuntimeError, as Thread.join() does, for a thread never started that is not a _Thread ( internal ): the
	caller's error, told before a wait whose every exception is taken for an interrupt
	'''
	for thread in threads:
		if not isinstance(thread, _Thread) and thread.ident is None:
			raise RuntimeError('cannot join thread before it is started')

def _of_stdout(name):
	'''
	A flag of _Display's about the stdout it was set for ( internal; set with that stream, or with True for sys.stdout ): False
	for another that the program puts in its place ( contextlib.redirect_stdout ), and still set once the first is back
	'''
	def get(self):
		return self.__dict__.get(name) is not None and self.__dict__[name] is sys.stdout
	def put(self, value):
		self.__dict__[name] = sys.stdout if value is True else None if value is False else value
	return property(get, put)

class _Display:
	'''
	Writes multiCMD's live output to sys.stdout, one write per call under one lock ( internal )

	Command output lines are written newline-first, so the cursor stays at the end of the last
	line. redrawable is True when that last line ended with '\r': the next line that replaces a
	'\r' line, from any command, then overwrites it in place, and anything else starts a new line.

	When stdout fails ( the README's table ): a write that fails never raises, in the thread that wrote; it is classified here,
	once ( _no_reader ). A reader that quit sets closed, and every later write is dropped. Under mcmd every wait and every start
	then stops ( _reader_quit ). In a program that imports multiCMD a shown command whose output keeps coming once the reader is
	gone ( for over _LAST_WORDS ) stops its call, as SIGPIPE stops a command that writes to a closed pipe: its commands are
	stopped as a Ctrl-C stops them, the queued ones skipped, and a waiting run_commands raises BrokenPipeError ( _read_stream,
	Task._unread ); its last words are only lost. Any other failure ( EIO from a terminal that hung up, ENOSPC from a full
	disk ) loses the output ( lose ): every later write is dropped, one line on stderr says so, and the commands run on. Either
	way the failed write's bytes stay in sys.stdout's buffer, which Python's flush at exit finds again: mcmd ends by SIGPIPE or
	points the descriptor at os.devnull ( main ), a library does not redirect its caller's. A stdout that is None drops the
	output silently.
	At exit the hook shuts it ( shut_at_exit ): from then on a thread other than the main one shows a command only for a call
	the main thread made since ( an atexit handler's after the hook: Task._at_exit, cleared when a call it waits in ends );
	such a call it does not wait in runs quiet ( see run_commands ).
	What the main thread writes still shows.
	@attributes:
		cli: Whether this is mcmd's run ( set by main() for its run ): its rule is _reader_quit's, and it names itself on stderr
		closed: Whether stdout's reader quit, as a write or the watch found it; writes dropped ( this and lost: see _of_stdout )
		lost: Whether a write failed for another reason; writes dropped
		watch: A select.poll() with stdout's descriptor in it, that the main thread's waits ask whether the reader quit
			( see _reader_quit; the CLI's, from _watch_stdout ). None: only a write finds out
		shut: Whether the exit hook has shut it ( shut_at_exit ); the writes it drops then are _cut's
	'''
	closed, lost = _of_stdout('_closed'), _of_stdout('_lost')

	def __init__(self):
		self.lock = threading.Lock()
		self.redrawable = False
		self.at_line_start = True
		self.cli = False
		self.closed = False
		self.lost = False
		self.watch = None
		self.shut = False

	def _cut(self, task):
		'''
		Whether a write for task's command is dropped ( internal; asked with the lock held ): the exit hook has shut the display,
		the write is on a thread that is not the main one, and it is not for a command of a call the main thread is still
		waiting in ( task._at_exit, cleared when that call ends ): one asked for before the exit ( as _cut_by_exit ), or a write
		about no command ( task None ). A call the main thread did not wait in keeps task._at_exit set: none of its threads writes
		'''
		return self.shut and not (task is not None and task._at_exit) and _thread.get_ident() != threading.main_thread().ident

	def _write(self, text):
		'''
		Write text to stdout and flush it, with the lock held ( internal ): lines() and message() take it; the final flush of
		main() and print_progress_bar() do not, which a lock a Ctrl-C left held must not hang
		Text the stdout's encoding cannot take ( Python 3.6 in a C locale: ASCII ) is written with backslash escapes, as a
		command's undecodable bytes are read ( _read_stream ), so no reader dies of it
		'''
		stdout = sys.stdout
		if self.closed or self.lost or stdout is None:
			return
		try:
			try:
				stdout.write(text)
			except UnicodeEncodeError:
				encoding = getattr(stdout, 'encoding', None) or 'ascii'
				stdout.write(text.encode(encoding, 'backslashreplace').decode(encoding))
			stdout.flush()
		except (OSError, ValueError) as e:
			# ( ValueError: a sys.stdout the program closed, which loses the output as any other failed write )
			if isinstance(e, OSError) and _no_reader(e):
				# ( the stream that failed: another thread may have put its own in sys.stdout by now )
				self.closed = stdout
			else:
				self.lose(e, stdout)

	def lose(self, error, stdout=True):
		'''
		Drop every later write to stdout ( True: sys.stdout ), and say once on stderr that error lost the output ( internal )
		'''
		if self.lost:
			# another thread met the failure first ( a bar frame racing a live line ) and said so
			return
		self.lost = stdout
		_write_error(f'{"mcmd" if self.cli else "multiCMD"}: cannot write to stdout ({error}): its output is dropped from here on')

	def flush(self):
		'''
		Flush stdout as a write does, so that what another writer left in its buffer ( argparse; the countdown's caller ) meets the
		same rule ( internal )
		Without the lock: main() calls it at exit, where a lock a signal left held ( docs/limitations.md ) must not hang the exit,
		and input_with_timeout_and_countdown() before its prompt. A reader a stop gave up on may write meanwhile: at worst a
		second line on stderr says the output was lost.
		'''
		self._write('')

	def lines(self, texts, decor=('', '', ''), replace_first=False, ends_with_cr=False, task=None):
		'''
		Show consecutive output lines of one command
		@params:
			texts: The lines ( list[str] )
			decor: ( prefix, color start, color end ) for this command
			replace_first: Whether the first line replaces this command's previous '\r' line
			ends_with_cr: Whether the last line ended with '\r', so the next line may replace it
			task: The Task the lines are of ( None: none ): not shown once the exit hook has shut the display ( _cut: on a thread
				other than the main one, unless for a command of a call the main thread made since ( task._at_exit;
				one it does not wait in runs quiet ); the main thread's
				lines still show )
		'''
		prefix, start, end = decor
		with self.lock:
			if self._cut(task):
				return
			parts = []
			for i, text in enumerate(texts):
				if i == 0 and replace_first and self.redrawable:
					parts.append('\r' + prefix + start + text + end + ('\x1b[K' if _stdout_isatty() else ''))
				else:
					parts.append('\n' + prefix + start + text + end)
			self.redrawable = ends_with_cr
			self.at_line_start = False
			self._write(''.join(parts))

	def message(self, text, decor=('', '', ''), task=None):
		'''
		Show a status line ( or several, split on '\n' ) on lines of its own
		@params:
			text: The text
			decor: ( prefix, color start, color end ) for this command
			task: The Task the line is about ( None: none ): not shown once the exit hook has shut the display ( _cut: on a thread
				other than the main one, unless for a command of a call the main thread made since ( task._at_exit;
				one it does not wait in runs quiet ); the main thread's
				lines still show )
		'''
		prefix, start, end = decor
		with self.lock:
			if self._cut(task):
				return
			lead = '' if self.at_line_start else '\n'
			body = '\n'.join(prefix + start + line + end for line in text.split('\n'))
			self._write(lead + body + '\n')
			self.redrawable = False
			self.at_line_start = True

	def settle(self):
		'''
		Mark the last line as finished, so no redraw overwrites it ( a '\r\n' line ending )
		'''
		with self.lock:
			self.redrawable = False

	def shut_at_exit(self, end_line):
		'''
		The exit hook's last step ( internal ): show nothing more of a command asked for before the exit ( _cut ), and, when
		the exit cut such a command short or an interrupt landed in the hook ( end_line ), end the last line if it is still
		open, so the output ends with a newline. Also the end of a call the main thread waited in once the exit had begun
		( _end_call_at_exit ), with end_line False.
		Shut first: every thread that takes the lock from here on for such a command drops its write, so the lock comes as
		soon as the one write under way has left stdout. With the lock taken no thread of those commands is inside a write to
		stdout, and none enters one afterwards: none is there when the interpreter finalizes ( it would be frozen holding the
		stream's lock, and the interpreter's last flush would abort the process ).
		Waits for the lock for up to _EXIT_START_WAIT: a write stuck on a stdout nobody reads holds it, and must not hold up the
		exit ( the interpreter's flush then aborts as it always did ).
		'''
		self.shut = True
		if not self.lock.acquire(True, _EXIT_START_WAIT):
			return
		try:
			if end_line and not self.at_line_start:
				self.redrawable = False
				self.at_line_start = True
				self._write('\n')
		finally:
			self.lock.release()

_display = _Display()

def _no_reader(error):
	'''
	Whether an OSError from a write to stdout says its reader quit ( internal ), the one place that tells it from any other
	failure: BrokenPipeError ( EPIPE ), ConnectionResetError ( ECONNRESET: a socket its peer reset ), or on Windows EINVAL
	when stdout is a pipe, which Windows reports for a write to a pipe whose reader closed it ( seen with Python 3.9, 3.12
	and 3.14 ). Windows' C runtime gives EINVAL for other write errors too, so on any other stdout it is not one.
	'''
	if isinstance(error, (BrokenPipeError, ConnectionResetError)):
		return True
	return not _IS_POSIX and error.errno == errno.EINVAL and _stdout_is_pipe()

def _stdout_is_pipe():
	'''
	Whether stdout is a pipe, a named FIFO included ( internal ). On Windows os.fstat gives a pipe handle S_IFIFO.
	'''
	try:
		return stat.S_ISFIFO(os.fstat(sys.stdout.fileno()).st_mode)
	except (AttributeError, OSError, ValueError):
		return False

# what poll() reports for a pipe whose reader closed it: POLLERR on Linux, POLLHUP on macOS ( not POLLNVAL, which poll answers
# for a descriptor that is not open )
_READER_QUIT = getattr(select, 'POLLERR', 0) | getattr(select, 'POLLHUP', 0)

def _watch_stdout():
	'''
	A select.poll() that tells whether stdout's reader quit, for _Display.watch ( internal ); None unless stdout is a pipe
	( `mcmd ... | head`; a named FIFO too ) and select.poll exists ( not on Windows )
	Only a pipe is asked: POLLHUP is also what a terminal answers once it hung up, which a job left running on purpose
	( `mcmd ... &` then `exit` or `disown`, or `setsid mcmd ...` ) outlives, and what macOS answers for a socket whose peer only
	half-closed ( shutdown( SHUT_WR ), as socat or an HTTP/1.0 client does ) while it is still reading. For those, a write
	that fails still finds a reader that quit ( EPIPE, ECONNRESET ), and a terminal that hung up fails with EIO, which the run
	outlives without its output ( see _Display._write ).
	'''
	if not hasattr(select, 'poll') or not _stdout_is_pipe():
		return None
	watch = select.poll()
	watch.register(sys.stdout.fileno(), _READER_QUIT)
	return watch

def _reader_quit():
	'''
	Whether mcmd's reader quit ( internal ): its whole run ends with its reader, so every wait and every start asks, quiet or
	not. A write found it ( _Display.closed ) or, with stdout on a pipe, the poll the main thread asks here ( a poll object is
	one thread's ). A flag, not a raise: a raise through a wait can land in a __del__, where Python drops it. Always False in
	a program that imports multiCMD ( see _Display ).
	'''
	if not _display.cli:
		return False
	if not _display.closed and _display.watch is not None and _thread.get_ident() == threading.main_thread().ident:
		for _, events in _display.watch.poll(0):
			if events & _READER_QUIT:
				_display.closed = True
	return _display.closed

def _stops(task):
	'''Whether task's command is to stop, or not start: asked for ( stop ), its call stops ( _unread ), or mcmd's reader quit ( internal )'''
	return task.stop or task._unread or _reader_quit()

def _limit(max_threads):
	'''
	How many commands a max_threads lets run at once ( internal ): 0 for no limit, which is any value below 1 and float('inf'),
	else a whole number ( a float that is whole counts, as it did in a semaphore: 2.0 is 2 ). Any other value ( 1.5, nan, None, a
	string ) is a TypeError; AsyncExecutor and the module-level run_commands() read it this way
	'''
	if max_threads == float('inf'):
		return 0
	if isinstance(max_threads, float) and max_threads.is_integer():
		max_threads = int(max_threads)
	return 0 if max_threads < 1 else operator.index(max_threads)

class AsyncExecutor:
	def __init__(self, max_threads=1,semaphore=...,timeout=0,quiet=True,dry_run=False,parse=False,shell=False,prefix=False,color=None,pty=False,env=None,extra_env=None,pass_fds=()):
		'''
		AsyncExecutor class to run commands in parallel asynchronously

		Commands are queued and a dispatcher thread starts each one only after taking a permit
		from the semaphore, so with a limit the executor holds at most one thread per permit it uses plus the
		dispatcher, however many commands are queued. A command's task.thread is None until it
		starts, and goes back to None once it has finished and the executor has joined its thread,
		so finished tasks do not keep their Thread objects.
		@params:
			max_threads: The most commands that run at once ( int; 0 or less, or inf: no limit, as for run_commands: all at once as
				far as the open-file limit lets them ). With a semaphore
				given, that semaphore is the limit instead
			semaphore: The semaphore every call's commands take a permit from ( threading.Semaphore; None: none, so a call is
				limited only by its own max_threads )
			timeout: The inactivity timeout for each command, in seconds ( 0: none ). Not a limit for wait() / join()
			quiet: Whether to suppress output ( bool )
			dry_run: Whether to simulate running the commands ( bool )
			parse: Whether to parse ranged input ( bool )
			shell: Whether to run commands through the system shell ( bool )
			prefix: Whether to prefix output lines with [#] when commands can run at once ( bool )
			color: Whether to color output lines per command ( None: only on a terminal without NO_COLOR )
			pty: Whether commands write to a pseudo-terminal ( bool, POSIX only )
			env: The whole environment of each command, replacing the inherited one ( Mapping[str, str] | None: inherit ), as subprocess's env
			extra_env: Variables added to the inherited environment, or overriding it ( Mapping[str, str | None] | None ); a None value removes the variable
			pass_fds: Descriptors each command inherits, at the same numbers, as subprocess's pass_fds ( an int, an object with fileno(),
				or an iterable of either; POSIX only ). Keep them open until the command has started ( its task's start_time is set )
		'''
		self.max_threads = max_threads
		if semaphore is ...:
			# 0 or less is no limit: a semaphore of 0 would start nothing ( and a negative one is a ValueError )
			limit = _limit(max_threads)
			semaphore = threading.Semaphore(limit) if limit else None
		self.semaphore = semaphore
		self.tasks = []
		self.timeout = timeout
		self.quiet = quiet
		self.dry_run = dry_run
		self.parse = parse
		self.shell = shell
		self.prefix = prefix
		self.color = color
		self.pty = pty
		# plain dicts: a later change is checked and snapshotted by the next run_commands, never shared with queued commands
		env, extra = _check_env(env, 'env', drop_empty=True), _check_env(extra_env, 'extra_env', allow_none=True)
		self.env = None if env is None else env.copy()
		# an empty one ( which _check_env reduces to None ) stays a dict to add to, like env
		self.extra_env = None if extra_env is None else dict(extra or {})
		self.pass_fds = _check_pass_fds(pass_fds)
		# held while tasks, _queue and _dispatching change together
		self._lock = threading.Lock()
		# the calls that still have commands to start, in the order they were made: each a _Call.
		# Only the dispatcher takes a command or a call off it
		self._queue = collections.deque()
		# whether a dispatcher is at work: only the dispatcher sets and clears it, under the lock ( see _dispatch )
		self._dispatching = False
		# what the dispatcher waits on, a step at a time, when every queued call is at its own limit: released ( see _wake )
		# when a command of such a call ends and when a call is queued
		self._wake = threading.Lock()
		self._wake.acquire()
		# started threads not yet joined, in start order ( dict used as an ordered set; one dict operation each, no lock )
		self._threads = {}

	def __iter__(self):
		return iter(self.tasks)
	
	def __repr__(self):
		return f'AsyncExecutor(max_threads={self.max_threads}, semaphore={self.semaphore}, runningThreads={self.runningThreads}, tasks={self.tasks}, timeout={self.timeout}, quiet={self.quiet}, dry_run={self.dry_run}, parse={self.parse})'
	
	def __str__(self):
		return str(self.tasks)
	
	def __len__(self):
		return len(self.tasks)
	
	def __bool__(self):
		return bool(self.tasks)

	@property
	def runningThreads(self):
		'''
		The threads that have not finished yet: the dispatcher while commands are queued, and the started commands
		@returns:
			list[threading.Thread]: The unfinished threads ( one that finishes as the call returns may still be listed )
		'''
		return self._reap()

	def _reap(self):
		'''
		Join the threads that finished and forget them ( internal, see _reap_done )
		@returns:
			list[_Thread]: The threads still tracked after the pass, see _reap_done
		'''
		return _reap_done(self._threads, True)

	def _track(self, thread):
		'''
		Track a _Thread about to start until it has finished ( internal )
		Tracked before it starts, so no wait() misses it between its start and its tracking. Its task gets it from
		_run_executor_task: a task.thread still starting would look finished, as its join() returns at once.
		'''
		self._threads[thread] = None

	def _untrack(self, thread):
		'''
		Stop tracking a thread that never started, as it never finishes ( internal )
		'''
		self._threads.pop(thread, None)

	def _next(self):
		'''
		Take the next command that may start off the queue ( internal; under the lock ): the first one, in the order the calls
		were made, whose call is below its own limit. A slot of that limit is taken for it. Stopped commands met on the way are
		skipped, whatever their call's limit, and a call with none left leaves the queue.
		@returns:
			tuple | None: ( task, decor, call ), or None when every call left is at its limit
		'''
		found = None
		emptied = []
		for call in self._queue:
			entries = call.entries
			while entries and entries[0][0].stop:
				# never started: it keeps its place in the task list, not its environment
				task = entries.popleft()[0]
				task._env = task._extra_env = None
			if entries and (call.slots is None or call.slots.acquire(False)):
				found = entries.popleft() + (call,)
			if not entries:
				emptied.append(call)
			if found:
				break
		for call in emptied:
			self._queue.remove(call)
		return found

	def _dispatch(self):
		'''
		Start queued commands one permit at a time ( internal )
		A command whose thread cannot be made or started fails ( see _fail_task ), and the dispatcher goes on with the next one.
		It ends when nothing is queued: a call at its own limit keeps its other commands queued, so it stays until they started.
		Only the dispatcher itself sets and clears _dispatching, under the lock: one that finds another at work leaves at once.
		'''
		with self._lock:
			if self._dispatching:
				# another one is at work, and sees everything queued before it ends
				return
			self._dispatching = True
		try:
			while True:
				with self._lock:
					found = self._next()
					if found is None and not self._queue:
						self._dispatching = False
						break
				if found is None:
					# every call left is at its own limit: a command of theirs that ends, or a new call, wakes this ( a wake left
					# from before only makes it look once more ), and a stop is seen within a step
					self._wake.acquire(True, 0.1)
					continue
				task, decor, call = found
				# from here the slot, and then the permit, are the thread's once it runs, and given back if it never does
				acquired = call.sem is None
				given = False
				try:
					# wait for a permit, but give up on a command that gets stopped meanwhile
					while not task.stop and not acquired:
						acquired = call.sem.acquire(timeout=0.1)
					if task.stop:
						# never started: it keeps its place in the task list, not its environment
						task._env = task._extra_env = None
						continue
					thread = None
					try:
						self._reap()
						thread = _Thread(_run_executor_task, (task, call, call.timeout, call.quiet, call.dry_run, decor, call.use_pty), task)
						self._track(thread)
						thread.start()
						given = True
					except Exception as e:
						if thread is not None:
							self._untrack(thread)
						# ( given back here, once, before the failure is shown )
						given = True
						call.release()
						# it is off the queue and will never run: it failed, as a command multiCMD cannot start does
						_fail_task(task, f'cannot start its thread: {e}', e, call.quiet)
				finally:
					if not given:
						call.release(acquired)
		except BaseException:
			# let the next run_commands() start a new dispatcher for what is still queued
			with self._lock:
				self._dispatching = False
			raise

	def run_commands(self, commands, timeout=...,max_threads=...,quiet=...,dry_run=...,parse = ...,sem = ...,shell = ...,prefix = ...,color = ...,pty = ...,env = ...,extra_env = ...,pass_fds = ...):
		'''
		Run multiple commands in parallel asynchronously. Returns right away, the commands are queued
		@params:
			commands: A list of commands to run ( list[str] | list[list[str]] )
			timeout: The inactivity timeout for each command to override the object default
			max_threads: The most of the call's commands that run at once ( int; 0 or less, inf or None: no limit of its own ), within
				sem's limit: it can lower the executor's limit for the call, never raise it, and holds back no command of another
				call. With no semaphore ( sem=None, or an executor made with semaphore=None or max_threads 0 or less ) the call's
				limit is this, or the object default
			quiet: Whether to suppress output to override the object default
			dry_run: Whether to simulate running the commands to override the object default
			parse: Whether to parse ranged input to override the object default
			sem: The semaphore the call's commands take a permit from, to override the object default ( None: none )
			shell: Whether to run commands through the system shell to override the object default
			prefix: Whether to prefix output lines with [#] to override the object default
			color: Whether to color output lines to override the object default
			pty: Whether commands write to a pseudo-terminal to override the object default
			env: The whole environment of the commands to override the object default ( None: inherit )
			extra_env: Variables added to / overriding the environment, to override the object default ( None: none )
			pass_fds: Descriptors each command inherits, to override the object default ( see __init__; kept open until each command has started )
		@returns:
			list: The Task Object of the commands ( list[Task] )
		'''
		# ( read as run_commands() reads it: None is 0, and what is no number is refused before anything runs )
		timeout = float((self.timeout if timeout is ... else timeout) or 0)
		# a max_threads given to the call is a limit of the call's own ( None: not given ); without one, the object default is
		# the limit of a call that has no semaphore, and no limit of the call's own beside a semaphore
		own_limit = max_threads is not ... and max_threads is not None
		if not own_limit:
			max_threads = self.max_threads
		if quiet is ...:
			quiet = self.quiet
		if dry_run is ...:
			dry_run = self.dry_run
		if parse is ...:
			parse = self.parse
		if sem is ...:
			sem = self.semaphore
		if shell is ...:
			shell = self.shell
		if prefix is ...:
			prefix = self.prefix
		if color is ...:
			color = self.color
		if pty is ...:
			pty = self.pty
		if env is ...:
			env = self.env
		if extra_env is ...:
			extra_env = self.extra_env
		if pass_fds is ...:
			pass_fds = self.pass_fds
		# the call's own limit ( 0: none ): the max_threads it reads, given to it or the object default for a call that has no
		# semaphore. One of the wrong type is refused before _build_tasks runs sudo -v
		limit = _limit(max_threads) if own_limit or not sem else 0
		taskObjects = _build_tasks(commands, parse=parse, shell=shell, env=env, extra_env=extra_env, pass_fds=pass_fds,
			dry_run=dry_run)
		# a call with a limit below its number of commands holds a slot of it for each command that runs ( see _next )
		slots = threading.Semaphore(limit) if 0 < limit < len(taskObjects) else None
		# the executor's task list keeps growing, so commands count as concurrent whenever max_threads allows it
		concurrent = max_threads != 1
		use_color = _resolve_color(color, concurrent)
		use_pty = _resolve_pty(pty)
		self._reap()
		# the commands the main thread gives the executor once the exit has begun ( from an atexit handler after the hook ) run
		# quiet, a dry run's too, and also when it goes on to wait for them ( wait() ): nothing ends the writes of the executor's
		# threads where its wait ends, as it does a waited run_commands()'s ( _end_call_at_exit ), and a thread that writes a dry
		# run's line can be inside the write as the interpreter finalizes ( 1.82 aborted so ). run_commands( dry_run=True )
		# writes its lines on the main thread: they show. The main thread still writes join()'s report of the executor's commands
		quiet = quiet or bool(taskObjects and taskObjects[0]._at_exit)
		call = _Call(sem or None, slots, self._wake, timeout, quiet, dry_run, use_pty)
		dispatcher = None
		try:
			with self._lock:
				first = len(self.tasks) + 1
				call.entries.extend((task, _decor(first + i, 0, prefix and concurrent, use_color)) for i, task in enumerate(taskObjects))
				self.tasks.extend(taskObjects)
				if taskObjects:
					self._queue.append(call)
				# no dispatcher at work: this call starts one. Nothing is claimed for it, the dispatcher says itself that it
				# is at work ( see _dispatch ), so a start that fails or is interrupted leaves nothing to undo
				start_dispatcher = bool(self._queue) and not self._dispatching
			if start_dispatcher:
				dispatcher = _Thread(self._dispatch)
				self._track(dispatcher)
				dispatcher.start()
			else:
				# the dispatcher at work may be waiting for a call at its limit
				_wake(self._wake)
		except BaseException:
			# a Ctrl-C or a failure from here on: this call's commands are skipped, whoever would start them; a
			# dispatcher that started stays one, and without one the next run_commands() starts one for what is still queued
			if dispatcher is not None and not dispatcher._started.is_set():
				self._untrack(dispatcher)
			_stop_tasks(taskObjects)
			raise
		return taskObjects
	
	def run_command(self, command, timeout=...,max_threads=...,quiet=...,dry_run=...,parse = ...,sem = ...,shell = ...,prefix = ...,color = ...,pty = ...,env = ...,extra_env = ...,pass_fds = ...):
		'''
		Run a command in parallel asynchronously
		@params:
			command: The command to run ( str | list[str] )
			( the other parameters override the object defaults, as in run_commands )
		@returns:
			Task: The Task Object of the command
		'''
		return self.run_commands([command],timeout=timeout,max_threads=max_threads,quiet=quiet,dry_run=dry_run,parse=parse,sem=sem,shell=shell,prefix=prefix,color=color,pty=pty,env=env,extra_env=extra_env,pass_fds=pass_fds)[0]
	
	def wait(self, timeout=None, threads = ...):
		'''
		Wait for the commands to finish
		@params:
			timeout: The longest to wait in total, in seconds ( None or negative: until everything is done )
			threads: The threads to join, default to all running threads managed by this object,
				including the ones the dispatcher starts while waiting
		@returns:
			list[threading.Thread]: The threads that are still running ( one that finishes as the call returns may still be
				listed, as in runningThreads )
		A Ctrl-C ( or whatever a signal handler raises, as a SIGTERM handler's sys.exit() ) while it waits stops every
		command of the executor, queued ones skipped, waits up to 5 s for them ( a second Ctrl-C ends that wait at
		once ) and re-raises. A plain Thread never started is a RuntimeError, as for Thread.join(); one run_commands()
		could not start returns at once.
		'''
		if threads is not ...:
			threads = list(threads)
			_check_started(threads)
		# the stop handler's try holds one call, which does the rest ( the wait, the read of the threads, the answer ): nothing
		# else is under the try, where from Python 3.12 a loop's way back can lie outside the handler. Only the lines above ( a
		# caller's list copied and checked ) and the return come outside it: a Ctrl-C there leaves what one landing just before
		# or just after the call would. join(), stop(), join_threads(), the pool and the exit hook have the same form
		try:
			return self._wait(timeout, threads)
		except BaseException:
			# the commands run in process groups of their own, so the terminal's Ctrl-C did not reach them. Not wait(): a
			# second Ctrl-C must end this wait, not nest another one ( it is raised with the first as its __context__ )
			_stop_tasks(self.tasks)
			self._wait_until(time.monotonic() + 5)
			raise

	def _wait(self, timeout, threads=...):
		'''
		wait() once its arguments are read, with no stop handler of its own ( internal ): the wait, then the answer. Called
		under the handler of wait(), join() or stop(): a body calls bodies, never a public method, so handlers never nest
		'''
		self._wait_until(None if timeout is None or timeout < 0 else time.monotonic() + timeout, threads)
		# one read: the reap judged each thread done or not before its list was taken. Not is_alive() after it: a
		# dispatcher that tracks its last commands' threads after the list, starts them and ends would leave the answer
		# with neither. Only a thread that has not started is left out ( it has tracked nothing yet ). One that never
		# will, as an interrupt cut its start short before the helper thread that makes it existed ( see _Thread.start )
		# and a second cut its untracking short, would otherwise be listed for good
		return [thread for thread in self.runningThreads if thread._started.is_set()]

	def _wait_until(self, deadline, threads=...):
		'''
		Wait for the threads ( default: the executor's, including the ones the dispatcher starts meanwhile ) until deadline ( internal )
		'''
		joined = set()
		while True:
			pending = self.runningThreads if threads is ... else list(threads)
			for thread in pending:
				_join(thread, None if deadline is None else max(0, deadline - time.monotonic()))
			# once a pass finishes every thread, look again for commands the dispatcher started meanwhile;
			# stop when nothing new showed up ( a stale entry for a dead thread must not keep this looping ) or time is up
			if threads is not ... or not pending or _any_alive(pending) \
				or joined.issuperset(pending) or (deadline is not None and time.monotonic() >= deadline):
				return
			joined.update(pending)
	
	def stop(self,timeout=None):
		'''
		Stop all commands: running ones are killed with everything they started, queued ones are
		skipped ( they keep task.thread None and returncode None ). Then wait for them.
		@params:
			timeout: The longest to wait in total, in seconds ( None or negative: until everything is done )
		@returns:
			list[Task]: The list of tasks that are managed by this object
		A Ctrl-C ( or whatever a signal handler raises ) while it asks or waits stops every command of the executor,
		as in wait(), waits up to 5 s for them ( a second Ctrl-C ends that wait at once ) and re-raises.
		'''
		try:
			return self._stop(timeout)
		except BaseException:
			# ( as in wait() )
			_stop_tasks(self.tasks)
			self._wait_until(time.monotonic() + 5)
			raise

	def _stop(self, timeout):
		'''stop() with no stop handler of its own ( internal, see _wait ): every command asked to stop, then the wait'''
		_stop_tasks(self.tasks)
		self._wait(timeout)
		return self.tasks

	def cleanup(self,timeout=None):
		'''
		Cleanup the tasks. This calls stop() and forgets the tasks and what is still queued. A thread that did not end within
		timeout ( the dispatcher too ) stays in wait() and runningThreads until it does
		@params:
			timeout: The longest to wait in total, in seconds ( None or negative: until everything is done )
		@returns:
			list[Task]: The list of tasks that are managed by this object
		'''
		self.stop(timeout)
		with self._lock:
			# the stop may have returned first: what is still queued never starts, so it keeps no environment
			for call in self._queue:
				for entry in call.entries:
					entry[0]._env = entry[0]._extra_env = None
			self.tasks = []
			self._queue.clear()
		return self.tasks
	
	def join(self, timeout=None, threads = ..., print_error=True):
		'''
		Wait for the commands to finish and report the ones that did not succeed
		@params:
			timeout: The longest to wait in total, in seconds ( None or negative: until everything is done )
			threads: The threads to wait for, default to all running threads managed by this object
			print_error: Whether to print failed, skipped and still running commands
		@returns:
			list[Task]: The list of tasks that are managed by this object
		A Ctrl-C ( or whatever a signal handler raises ) while it waits or prints its report stops every command of the
		executor, as in wait(), waits up to 5 s for them ( a second Ctrl-C ends that wait at once ) and re-raises. A plain
		Thread never started is a RuntimeError, as for wait().
		'''
		if threads is not ...:
			threads = list(threads)
			_check_started(threads)
		try:
			return self._join(timeout, threads, print_error)
		except BaseException:
			# ( as in wait() )
			_stop_tasks(self.tasks)
			self._wait_until(time.monotonic() + 5)
			raise

	def _join(self, timeout, threads, print_error):
		'''join() once its arguments are read, with no stop handler of its own ( internal, see _wait ): the wait, then the report'''
		self._wait(timeout, threads)
		if print_error:
			for task in self.tasks:
				# ( through the display: a stdout that fails loses the report, it does not raise out of join; with the task, so
				# that a thread other than the main one that reports after the exit hook has shut the display shows nothing of
				# a command asked for before the exit, as the commands' own lines )
				if not task._finalized:
					# skipped only if it has no start time, which is set as the command starts ( just after its process is
					# registered ) and, once set, cannot change back, where thread goes back to None once a command has
					# finished and its thread is joined ( a stopped one that ended after the read above )
					if task.stop and task.thread is None and task.start_time is None:
						_display.message(f'Command: {task.command} skipped: stopped before it started', task=task)
					else:
						_display.message(f'Command: {task.command} still running', task=task)
				elif task.returncode not in (0, None):
					_display.message(f'Command: {task.command} failed with return code: {task.returncode}\n'
						'Stdout:\n' + '\n  '.join(task.stdout) + '\nStderr:\n' + '\n  '.join(task.stderr), task=task)
		return self.tasks
	
	def get_results(self, with_stdErr=False):
		'''
		Get the results of the tasks
		@params:
			with_stdErr: Whether to append the standard error output to the standard output	
		@returns:
			list[list[str]]: The output of the tasks ( list[list[str]] )
		'''
		if with_stdErr:
			return [task.stdout + task.stderr for task in self.tasks]
		else:
			return [task.stdout for task in self.tasks]
		
	def get_return_codes(self):
		'''
		Get the return codes of the tasks
		@params:
			None
		@returns:
			list[int]: The return codes of the tasks ( list[int] )
		'''
		return [task.returncode for task in self.tasks]

#%% helper functions
def __evaluate_value(expr, vars_,dereference=True):
	"""Evaluate an expression with variables."""
	if expr.startswith('{') and expr.endswith('}'):
		try:
			return eval(expr[1:-1], {}, vars_)
		except Exception:
			return expr
	elif dereference:
		return vars_.get(expr, expr)
	else:
		return expr

def _expand_piece(piece, vars_):
	"""
	Turn one comma-separated element from inside [...] into a list of strings, None for an assignment. What names nothing, as a
	range whose end comes before its start, stays the text it is: db-1, 1e-5 and 2024-11 are values, not ranges.
	"""
	piece = piece.strip()

	# variable assignment  foo:BAR  ( exactly one unescaped ':' with an identifier before it,
	# so IPv6 addresses pass through and '\:' gives a literal colon )
	parts = _UNESCAPED_COLON_RX.split(piece)
	if len(parts) == 2 and parts[0].isidentifier():
		vars_[parts[0]] = __evaluate_value(parts[1].strip().replace('\\:', ':'), vars_, dereference=False)
		return
	piece = piece.replace('\\:', ':')

	# explicit range  start-end
	if '-' in piece:
		start, _, end = (p.strip() for p in piece.partition('-'))

		start = str(__evaluate_value(start, vars_))
		end   = str(__evaluate_value(end,   vars_))

		if start.isdigit() and end.isdigit():
			pad = min(len(start), len(end))
			return [f"{i:0{pad}d}" for i in range(int(start), int(end) + 1)] or [piece]

		# single characters in 0-9a-zA-Z order, case kept ( before hex, so [A-C] stays upper case ); a digit to A-F is hex: [0-F]
		if start in _ALPHA_IDX and end in _ALPHA_IDX and not (start.isdigit() and end in 'ABCDEF'):
			return [_ALPHANUM[i] for i in range(_ALPHA_IDX[start], _ALPHA_IDX[end] + 1)] or [piece]

		# hex, zero-padded to the shorter end like decimal; upper case only when the input is
		if start and end and all(c in string.hexdigits for c in start + end):
			upper = ''.join(c for c in start + end if c.isalpha()).isupper()
			pad = min(len(start), len(end))
			return [format(i, f'0{pad}{"X" if upper else "x"}') for i in range(int(start, 16), int(end, 16) + 1)] or [piece]

	# plain token or ${var}
	value = __evaluate_value(piece, vars_)
	if isinstance(value, str):
		return [value]
	else:
		try:
			return [str(v) for v in value] or [piece]
		except Exception:
			return [str(value)] 

def _expand_ranges_fast(inStr, variables=None):
	'''
	Expand [...] ranges in a string into every combination
	@params:
		inStr: The string to expand
		variables: The range variables ( name:value assignments ) shared with the other expansions
			of the same batch; None gives this call its own
	@returns:
		list[str]: The expanded strings
	'''
	if variables is None:
		variables = {}
	segments = []
	pos = 0
	# split the template into literal pieces + expandable pieces
	for match in _BRACKET_RX.finditer(inStr):
		if match.start() > pos:
			segments.append([inStr[pos:match.start()]])
		choices = []
		inside = match.group(1)
		# ( not the pattern for a plain list: it looks to the list's end at each comma )
		for sub in _COMMA_RX.split(inside) if '{' in inside else inside.split(','):
			expandedPieces = _expand_piece(sub, variables)
			if expandedPieces:
				choices.extend(expandedPieces)
		if choices:
			segments.append(choices)
		pos = match.end()
	segments.append([inStr[pos:]])

	# cartesian product of all segments
	return [''.join(parts) for parts in itertools.product(*segments)]

# backwards-compatible alias for the pre-rename public name
_expand_ranges = _expand_ranges_fast

# a tool writes its last words ( `umount: X: No such file or directory`, dd's summary ) in a few writes microseconds apart,
# which can reach a reader as two or three reads. A process starved of CPU waited up to 0.5 s between two of them ( 18
# processes sharing a quarter CPU ), and this is twice that: 0 of 10 pooled calls of 16 and 32 Python commands raised there,
# where 0.2 s raised 3 and 4. What a command prints after this long once its first lost read means it goes on printing
# ( _read_stream ); a follower is stopped about this long after the reader quit
_LAST_WORDS = 1.0

def _read_stream(stream, target, task, decor=('', '', ''), quiet=False):
	'''
	Read one output stream of a command into target, showing complete lines live ( internal )

	A '\n' ends a line. A '\r' ends a line that the next line replaces, like a terminal does, both
	in target and on screen. Chunks without '\r' are split in one pass; chunks with '\r' are
	handled separator by separator. Every chunk refreshes task._last_output, which drives the
	inactivity timeout. Once the task is finalized the reader keeps draining but records nothing.
	Once multiCMD has found stdout's reader gone, what a stream gives within _LAST_WORDS of its next read is only lost ( a
	command's last words ), and output after that stops the task's call ( Task._unread ).
	The reader closes its stream when done, and then wakes the command's wait ( _watch ), as the end of the output most
	often means the command has exited. While it runs it is the only writer of target ( see _execute ).

	@params:
		stream: The binary stream to read ( a pipe, or a pty master )
		target: The list the lines go into ( task.stdout or task.stderr )
		task: The Task the stream belongs to
		decor: ( prefix, color start, color end ) for displayed lines
		quiet: Whether to skip showing the lines
	'''
	# mcmd only shows its commands' lines, and keeps none, however much they print ( asked once: a reader that a second Ctrl-C
	# leaves behind can outlive main() )
	keep = not _display.cli
	def emit(lines, replace_first, ends_with_cr):
		if task._finalized:
			return
		texts = [line.decode('utf-8', errors='backslashreplace') for line in lines]
		if keep:
			if replace_first:
				target.pop()
			target.extend(texts)
		if not quiet:
			_display.lines(texts, decor, replace_first, ends_with_cr, task)
	def settle():
		# a '\n' right after '\r' ( a CRLF ending ): the redrawn line is complete, nothing may overwrite it now
		if not quiet and not task._finalized:
			_display.settle()
	# when the first read of this stream came once stdout's reader had quit: what arrives within _LAST_WORDS of it is the
	# command's last words, only lost; output after that means it goes on printing, and stops its call
	lost_at = None
	# bytearray: a long line arriving in many small chunks grows in linear time
	current = bytearray()
	committed = True
	try:
		while True:
			try:
				chunk = stream.read1(65536)
			except OSError as e:
				# a pty master reports EIO once the command's side is closed
				if e.errno == errno.EIO:
					break
				raise
			if not chunk:
				break
			task._last_output = time.monotonic()
			if not quiet and _display.closed and not task._finalized:
				if lost_at is None:
					lost_at = task._last_output
				elif task._last_output - lost_at > _LAST_WORDS and not task._unread:
					task._unread.append(True)
					# its call stops ( _stops ): the waits of its commands, and its starts in line for the start gate, look now,
					# as at a stop ( Task.stop )
					for other, lock in _watching.copy().items():
						if other._unread is task._unread:
							_wake(lock)
			if b'\r' not in chunk:
				# fast path: split the whole chunk in one pass
				parts = chunk.split(b'\n')
				if len(parts) == 1:
					current += chunk
					continue
				parts[0] = bytes(current) + parts[0]
				current = bytearray(parts.pop())
				if committed:
					emit(parts, False, False)
				elif parts[0]:
					# completes the line that '\r' updates were redrawing
					emit(parts, True, False)
				else:
					settle()
					if len(parts) > 1:
						emit(parts[1:], False, False)
				committed = True
				continue
			# a chunk with '\r': handle it separator by separator
			pos = 0
			size = len(chunk)
			while pos < size:
				newline = chunk.find(b'\n', pos)
				carriage = chunk.find(b'\r', pos)
				end = newline if carriage < 0 or 0 <= newline < carriage else carriage
				if end < 0:
					current += chunk[pos:]
					break
				current += chunk[pos:end]
				if chunk[end] == 10:  # '\n'
					if not committed and current:
						emit([bytes(current)], True, False)
					elif committed:
						emit([bytes(current)], False, False)
					else:
						settle()
					committed = True
				elif current or committed:  # '\r'
					emit([bytes(current)], not committed, True)
					committed = False
				# ( else a '\r' right behind another: the line stays as it is, as on a terminal. `ssh -tt` ends its lines in \r\r\n )
				current = bytearray()
				pos = end + 1
		if current:
			emit([bytes(current)], not committed, False)
	finally:
		try:
			stream.close()
		except Exception:
			pass
		# the stream ended ( or its read failed ): the command has most likely exited, and its _watch looks now
		lock = _watching.get(task)
		if lock is not None:
			_wake(lock)

def int_to_color(hash_value, min_brightness=100,max_brightness=220):
	'''
	Deterministically map an integer to a readable RGB color.

	The three low bytes of the value seed the hue, then the color is scaled so
	its perceived brightness lands within [min_brightness, max_brightness].
	Brightness scales linearly with the RGB vector, so we can hit the target in
	one step. This avoids the previous approach of recursing on hash(str(...)),
	which was non-deterministic (str hashing is randomized per process) and
	could recurse deeply before finding an in-range color.

	@params:
		hash_value: The integer to map to a color
		min_brightness: The minimum perceived brightness (0-255)
		max_brightness: The maximum perceived brightness (0-255)

	@returns:
		(int,int,int): The RGB color
	'''
	def _brightness(r, g, b):
		return math.sqrt(0.299 * r**2 + 0.587 * g**2 + 0.114 * b**2)
	r = (hash_value >> 16) & 0xFF
	g = (hash_value >> 8) & 0xFF
	b = hash_value & 0xFF
	brightness = _brightness(r, g, b)
	if brightness == 0:
		# pure black has no hue to preserve; fall back to a neutral mid gray
		gray = int((min_brightness + max_brightness) / 2)
		return (gray, gray, gray)
	if brightness > max_brightness:
		scale = max_brightness / brightness
		r, g, b = r * scale, g * scale, b * scale
	elif brightness < min_brightness:
		scale = min_brightness / brightness
		r, g, b = min(255, r * scale), min(255, g * scale), min(255, b * scale)
		# Channels can clamp at 255 (e.g. a saturated blue can never reach the
		# target on its own because of blue's low luminance weight), so blend
		# toward white to make up the difference. Brightness rises monotonically
		# toward white (255,255,255), so a bounded binary search converges
		# without recursion.
		if _brightness(r, g, b) < min_brightness:
			lo, hi = 0.0, 1.0
			for _ in range(20):
				t = (lo + hi) / 2
				if _brightness(r + t * (255 - r), g + t * (255 - g), b + t * (255 - b)) < min_brightness:
					lo = t
				else:
					hi = t
			r, g, b = r + hi * (255 - r), g + hi * (255 - g), b + hi * (255 - b)
	return (min(255, round(r)), min(255, round(g)), min(255, round(b)))

def set_sudo(use_sudo):
	'''
	Set whether to use sudo for commands

	@params:
		use_sudo: Whether to use sudo ( on a terminal, or where sudo -v failed, the commands run as sudo -n: see run_commands )

	@returns:
		None
	'''
	global USE_SUDO
	global SUDO_PATH
	if not use_sudo:
		USE_SUDO = False
		return
	# os.geteuid() is POSIX only; on platforms without it we cannot be root.
	if getattr(os, 'geteuid', lambda: 1)() == 0:
		USE_SUDO = False
	elif SUDO_PATH:
		USE_SUDO = True
	else:
		_write_error("sudo not found in PATH, cannot use sudo. ignoring it...")
		USE_SUDO = False

class _ExecRefused(OSError):
	'''The system refused to execute the command ( ENOEXEC, E2BIG, ELOOP, ... ), as opposed to not finding it or not being allowed to ( internal )'''

# a start that fails with one of these met an open-file limit, the process's ( EMFILE ) or the system's ( ENFILE ): never the
# command's failure, whichever descriptor was being opened ( Popen's /dev/null too, which names its path )
_OUT_OF_DESCRIPTORS = (errno.EMFILE, errno.ENFILE)

def _uses_wrapper():
	'''Whether commands start through the exec wrapper _PGROUP_EXEC ( internal )'''
	# ( a frozen app's sys.executable is the app itself, not a Python that can run the wrapper )
	return _IS_POSIX and not _HAS_PROCESS_GROUP and bool(sys.executable) and not getattr(sys, 'frozen', False)

def _search_dirs(env):
	'''
	The directories a bare command name is looked up in, as os.get_exec_path() gives them, without calling it ( internal ):
	the PATH of the command's environment ( None: os.environ ) split on os.pathsep, os.defpath when it has none; an
	empty entry, and so an empty PATH, is the current directory ( see _file_named ). os.get_exec_path() takes
	warnings.catch_warnings() around the lookup, which is not thread-safe before Python 3.14: two starts at once could leave
	the program's warnings filters changed. env is always a str-keyed dict here ( see _child_env ), so its bytes and
	b'PATH' handling has nothing to do.
	'''
	path = (os.environ if env is None else env).get('PATH')
	return (os.defpath if path is None else path).split(os.pathsep)

def _file_named(command, dirs, start=0):
	'''
	The first regular file by that name in dirs[start:] ( internal ); '' is the current directory
	@returns:
		( int, str ) | ( None, None ): Its index in dirs and its path, or None without one
	'''
	for index in range(start, len(dirs)):
		path = os.path.join(dirs[index] or os.curdir, command)
		if os.path.isfile(path):
			return index, path
	return None, None

def _spawn(argv, stdout, stderr, env=None, explicit=False, pass_fds=()):
	'''
	Start a command in a process group of its own ( internal ); see _spawn_process for the arguments

	This is where a failure to start is told apart, as a shell does:
	- a command that is not found is FileNotFoundError ( 127 ), one that may not be executed PermissionError ( 126 );
	- a bare name ( no '/' ) is looked up in the directories of the PATH of the environment the command gets, as
	  os.get_exec_path() gives them ( no PATH: os.defpath; an empty entry, or an empty PATH, is the current
	  directory ), in order, trying only the regular files by that name ( a directory, a FIFO, or an entry that
	  cannot be searched holds none ). The first failure other than ENOENT / ENOTDIR decides ( EACCES is
	  PermissionError, ENOEXEC and the like _ExecRefused ); without one, or without any such file, the command is
	  not found, named as given. This is os.execvpe()'s rule, which reports the last error when no other decides,
	  but for the files it skips; it is not exactly any shell's: dash reports the last error other than ENOENT,
	  and both dash and bash run a file that fails with ENOEXEC as a shell script, which multiCMD does not
	  ( subprocess never did ): such a file cannot be executed ( 126 ). Like multiCMD, both search the current
	  directory for an empty PATH ( bash 5.2 and dash: `PATH= bash -c tool` runs ./tool ).
	  E2BIG ( the arguments and environment are too big ) does not depend on the file: it decides at once;
	- any other failure to exec the command ( ENOEXEC, E2BIG, ELOOP of its path, ... ) is _ExecRefused ( 126 );
	- a failure to start multiCMD's own launcher ( the exec wrapper's interpreter, fork, pipes, /dev/null ) is never
	  the command's: it stays an internal error whose message and traceback say what went wrong, and so does an
	  open-file limit met on the way ( _OUT_OF_DESCRIPTORS: the process's, EMFILE, makes the start wait for descriptors, see
	  _start; the system's, ENFILE, fails it ). Only E2BIG is the command's even then, as its arguments and environment
	  travel in the wrapper's.
	The exec wrapper applies the same rule in the command's process ( see _PGROUP_EXEC ). Popen ( Python 3.11+, or a
	frozen app ) would try every PATH entry and report one error from any of them, and look them up with
	os.get_exec_path() ( see _search_dirs ), so a bare name is looked up here, one regular file at a time, and Popen
	given its path ( executable ).
	'''
	command = argv[0]
	wrapped = _uses_wrapper()
	bare = _IS_POSIX and os.sep not in command
	if wrapped and bare and _file_named(command, _search_dirs(env))[1] is None:
		# the wrapper would only report a missing command through its exit code; fail like Popen does
		raise FileNotFoundError(errno.ENOENT, os.strerror(errno.ENOENT), command)
	if wrapped or not bare:
		try:
			return _spawn_process(argv, stdout, stderr, env, explicit, pass_fds=pass_fds)
		except OSError as e:
			if wrapped:
				if e.errno == errno.E2BIG:
					raise _ExecRefused(e.errno, e.strerror, command) from None
				if isinstance(e, (FileNotFoundError, PermissionError)):
					# it is the interpreter that is missing or may not run, not the command
					raise RuntimeError('cannot start the exec wrapper %r: %s' % (sys.executable, e)) from e
				raise
			if e.filename is None or e.errno in _OUT_OF_DESCRIPTORS or isinstance(e, (FileNotFoundError, PermissionError)):
				# not the command's exec that failed ( fork, pipes, no descriptor for /dev/null ... ), or one that says what it is
				raise
			raise _ExecRefused(e.errno, e.strerror, e.filename) from None
	failure = None
	dirs = _search_dirs(env)
	index = 0
	while True:
		index, path = _file_named(command, dirs, index)
		if path is None:
			break
		index += 1
		try:
			# ( one that can run by now just runs, as it would have a moment ago )
			return _spawn_process(argv, stdout, stderr, env, explicit, executable=path, pass_fds=pass_fds)
		except OSError as e:
			if e.filename is None or e.errno in _OUT_OF_DESCRIPTORS:
				# not this file's exec that failed: the next directory's would fail alike, or run a later file of that name
				raise
			if e.errno == errno.E2BIG:
				raise _ExecRefused(e.errno, e.strerror, command) from None
			if failure is None and not isinstance(e, (FileNotFoundError, NotADirectoryError)):
				failure = e
	if failure is None:
		raise FileNotFoundError(errno.ENOENT, os.strerror(errno.ENOENT), command)
	if isinstance(failure, PermissionError):
		raise PermissionError(failure.errno, failure.strerror, command)
	raise _ExecRefused(failure.errno, failure.strerror, command)

def _close_what_popen_left(error):
	'''
	Close what Popen before Python 3.11.4 leaves open when it finds no descriptor for its next pipe ( internal; one with an
	_on_error_fd_closer closes it itself ): /dev/null and the stdout pipe, which only the frame of its _get_handles that error
	came out of still names
	'''
	tb = error.__traceback__
	while tb is not None and not (tb.tb_frame.f_code.co_name == '_get_handles' and tb.tb_frame.f_globals is vars(subprocess)):
		tb = tb.tb_next
	if tb is not None:
		left = tb.tb_frame.f_locals
		fds = [left['self'].__dict__.pop('_devnull', -1)]
		if left['stdout'] == subprocess.PIPE:
			fds += [left['c2pread'], left['c2pwrite']]
		for fd in fds:
			if fd != -1:
				os.close(fd)

def _spawn_process(argv, stdout, stderr, env=None, explicit=False, executable=None, pass_fds=()):
	'''
	Start a command in a process group of its own ( internal )

	The group lets a timeout / stop / Ctrl-C reach everything the command starts. SIGTTIN and
	SIGTTOU are blocked while it starts and the command inherits that, so if it reads the
	terminal from its background group the read fails with EIO instead of the kernel stopping it.
	The calling thread's mask is set back as it was however the start ends.
	Python 3.11+ uses Popen(process_group=0); older Pythons run the command through the exec
	wrapper _PGROUP_EXEC, which also starts with SIGINT blocked, until it is about to run the command: a stop's
	SIGINT could otherwise reach its Python as it initializes. Windows gets a plain Popen.

	The wrapper itself always starts in this process's environment. A command given an environment of
	its own ( explicit ) gets it as reserved variables of the wrapper's, which the wrapper unpacks and
	passes to exec: it is encoded before anything starts and exec hands it over whole or not at all.
	The wrapper's environment is this process's plus the command's, so the command's environment and this
	process's own together must fit the system's limit ( ARG_MAX; on Linux 2 MiB for the default 8 MiB stack,
	and 128 KiB for one string; before 3.11 an entry travels as _MULTICMD_ENV_<i>=NAME=VALUE, so a NAME=VALUE entry may be
	15 bytes plus the digits of its number i shorter than that ); beyond it the command fails with 126
	'Argument list too long' ( on every Python ).

	@params:
		argv: The command ( list[str] )
		stdout: Where the command's stdout goes ( subprocess.PIPE or a file descriptor )
		stderr: Where the command's stderr goes
		env: The environment, None to inherit
		explicit: Whether env comes from the caller's env / extra_env ( the exec wrapper then looks the
			command up in env's PATH and hands env over whole ); otherwise env, if any, only adds to what
			is inherited and the wrapper just runs with it, as it always has
		executable: The file to run as the command, instead of looking argv[0] up ( Popen's executable; not with the wrapper )
		pass_fds: Descriptors the command inherits, at the same numbers ( Popen's pass_fds; POSIX only, see _check_pass_fds ).
			Before 3.11 Popen hands them to the exec wrapper, whose interpreter leaves them alone and whose execv keeps them

	@returns:
		( subprocess.Popen, int | None ): The process and its process group id ( None without a group of its own )
	'''
	kwargs = {'stdin': subprocess.DEVNULL, 'stdout': stdout, 'stderr': stderr, 'env': env}
	if pass_fds:
		kwargs['pass_fds'] = pass_fds
	if executable is not None:
		kwargs['executable'] = executable
	if not _IS_POSIX:
		return subprocess.Popen(argv, **kwargs), None
	wrapped = _uses_wrapper()
	if _HAS_PROCESS_GROUP:
		kwargs['process_group'] = 0
	elif wrapped:
		count = '-'
		if explicit:
			# the wrapper's environment is this process's, plus the command's entries
			entries = [os.fsencode(k) + b'=' + os.fsencode(v) for k, v in env.items()]
			kwargs['env'] = dict(_snapshot(os.environb, drop_empty=True))
			kwargs['env'].update((os.fsencode(_ENV_VAR + str(i)), entry) for i, entry in enumerate(entries))
			count = str(len(entries))
	# ( this thread's own mask. It is never the main one: no signal handler runs here, so no interrupt lands between these )
	old_mask = signal.pthread_sigmask(signal.SIG_BLOCK, _TTY_SIGNALS | {signal.SIGINT} if wrapped else _TTY_SIGNALS)
	try:
		if wrapped:
			# its Python starts with SIGINT blocked, and unblocks it ( 'u' ) unless the caller had it blocked ( see _PGROUP_EXEC )
			argv = [sys.executable, '-I', '-S', '-c', _PGROUP_EXEC, count, '-' if signal.SIGINT in old_mask else 'u'] + list(argv)
		proc = subprocess.Popen(argv, **kwargs)
	except OSError as e:
		if not hasattr(subprocess.Popen, '_on_error_fd_closer'):
			_close_what_popen_left(e)
		raise
	finally:
		signal.pthread_sigmask(signal.SIG_SETMASK, old_mask)
	return proc, proc.pid if wrapped or _HAS_PROCESS_GROUP else None

def _stdout_isatty():
	'''
	Whether sys.stdout is a terminal ( internal )
	'''
	try:
		return sys.stdout.isatty()
	except Exception:
		return False

def _quote_command(command):
	'''
	Join a command's arguments into one line a POSIX shell splits back the same way ( internal )
	@params:
		command: The command ( list[str] | str )
	@returns:
		str: The quoted command line
	'''
	if isinstance(command, str):
		return command
	return ' '.join(shlex.quote(str(arg)) for arg in command)

def _dry_run_line(task):
	'''
	The line a dry run shows for a task: the command, quoted, led by the environment it would start with ( internal )
	An environment of its own shows as `env -i NAME=VALUE ...`, extra variables as `env [-u NAME] NAME=VALUE ...`.
	'''
	line = _quote_command(task.command)
	if task._env is None and not task._extra_env:
		return line
	if task._env is not None:
		words = ['-i'] + [shlex.quote(f'{k}={v}') for k, v in _child_env(task).items()]
	else:
		words = ['-u ' + shlex.quote(k) for k, v in task._extra_env.items() if v is None]
		words += [shlex.quote(f'{k}={v}') for k, v in task._extra_env.items() if v is not None]
	return f'env {" ".join(words)} {line}'

def _last_output_line(task, limit=200):
	'''
	The last non-empty error line of a task, for messages ( internal )
	In pty mode stderr is merged into stdout, so stdout is used instead.
	@params:
		task: The Task
		limit: The longest line to return; longer ones are cut and end with '...'
	@returns:
		str: The line, or '' without one
	'''
	for line in reversed(task.stdout if task._pty else task.stderr):
		line = line.strip()
		if line:
			return line if len(line) <= limit else line[:limit - 3] + '...'
	return ''

def _decor(index, width, prefix, color):
	'''
	The ( prefix, color start, color end ) a command's displayed lines get ( internal )
	@params:
		index: The command's 1-based position in its batch
		width: The width to right-align the index to ( 0: no padding )
		prefix: Whether to show '[index] '
		color: Whether to color the lines
	@returns:
		( str, str, str ): The prefix text, the color start sequence and the color end sequence
	'''
	pre = '[%*d] ' % (width, index) if prefix else ''
	if not color:
		return (pre, '', '')
	# spread consecutive indexes across the color space; the same index always gets the same color
	r, g, b = int_to_color((index * 0x9E3779B1) & 0xFFFFFF)
	return (pre, f'\x1b[38;2;{r};{g};{b}m', '\x1b[0m')

def _resolve_color(color, concurrent):
	'''
	Whether displayed lines get colors ( internal )
	@params:
		color: True / False to force, None for auto: only for concurrent runs on a terminal without NO_COLOR
		concurrent: Whether more than one command can run at once
	@returns:
		bool: Whether to color
	'''
	if color is not None:
		return bool(color)
	return concurrent and _stdout_isatty() and not os.environ.get('NO_COLOR')

def _register(proc, pgid):
	'''
	Track a running command so kill_all() can reach it ( internal )
	'''
	_live_procs[proc] = pgid

def _unregister(proc):
	'''
	Stop tracking a command once it is reaped ( internal ); one still running ( a kill cut short did not reach it ) stays
	tracked, until a full kill sequence has been tried on it ( see _give_up_on )
	'''
	if proc.poll() is None:
		return
	_live_procs.pop(proc, None)

def _send(proc, pgid, sig):
	'''
	Send sig to a command's process group, or to the process alone without a group ( internal )
	Before Python 3.11 the exec wrapper's Python makes the group only once it runs: a command stopped right after
	it started may have no group yet, and then gets sig as a process, before it can become the command.
	@returns:
		bool: Whether sudo is to send it too ( see _send_all ): this user's signal does not reach all of a command that runs under it
	'''
	task = proc.__dict__.get('_multicmd_task')
	under_sudo = _HAS_PROCESS_GROUP and task is not None and task._under_sudo
	try:
		if pgid is not None:
			try:
				os.killpg(pgid, sig)
				# ( a sudo that takes a SIGKILL ends without a word to its command. Any other it hands on )
				return under_sudo and sig == signal.SIGKILL
			except ProcessLookupError:
				pass
		if proc.poll() is None:
			# ( send_signal() polls first, from Python 3.9 )
			proc.send_signal(sig)
	except PermissionError:
		# not ours to signal: sudo 1.8.23 ( CentOS 7 ), which runs with no uid but root's, or what a newer one that has ended left in its
		# group ( a shell's background job )
		return under_sudo
	except OSError:
		# already gone
		pass
	return False

# the latest sudo that a stop asked first ( see _send_all ): when it was asked, when it had answered ( 0: not yet ), and whether it refused. No
# lock: a thread that a Ctrl-C ends as it asks leaves nothing held, and what it left counts for 5 s only
_first_ask = [-math.inf, 0, False]

def _send_all(commands, sig, begun):
	'''
	Send sig to each of the commands ( internal ), and where this user's does not reach all of one under sudo ( see _send ) have a sudo send
	it too, one for each command. That is refused, and the command runs on, where sudo wants a password for it or its rules do not allow it.
	The first one goes alone: what is asked is the same for all but for the number, so where sudo refuses it, no other is started in the
	stops that have begun by then ( a Ctrl-C over 300 commands is 300 stops, each on its command's thread ). A later stop asks again.
	Where no descriptor is free for one it is tried again: a stop starts one for every command at the same moment. That and the wait
	for them to end take 5 s at most each, as long as a call waits for its stopped commands.
	After a SIGKILL sudo is asked only for a group that still has somebody 0.1 s on. Where sudo's command has a session of its own ( with
	use_pty ) it ends with its sudo: a kill would signal nobody, at the price of a line in sudo's log or a refusal.
	The sudo starts in the command's own process group. The kill has a group of its own, by `timeout` ( 9 s, which no kill takes; not 0, which
	BusyBox's takes for "at once" ): sudo hands on no signal that comes from its own group, and a command that left the group
	( `timeout 60 ...` does ) gets only what sudo hands on. docs/limitations.md has this line as a rule for sudoers, so it stays as it is, with
	the path of kill: `timeout` would look a bare name up in PATH, which can be the user's own.
	( Popen can join a group from Python 3.11 on, and macOS has no `timeout`: there the command runs on )

	@params:
		begun: When the stop that sends it began ( time.monotonic() )
	@returns:
		bool: Whether every sudo it started has ended
	'''
	global _first_ask
	asks = [command for command in commands if _send(*command, sig)]
	if asks and sig == signal.SIGKILL and not (_first_ask[2] and _first_ask[1] >= begun):
		# ( a killed process is gone within 1 ms, on a busy host within some more )
		_wait_all(asks, 0.1, True)
		asks = [command for command in asks if _still_there(*command)]
	if not asks:
		return True
	sudos, now, ask = [], time.monotonic(), _first_ask
	if ask[1] < begun and (ask[1] or ask[0] < now - 5):
		# none has answered since this stop began, and none is about to
		_first_ask = ask = [now, 0, False]
		first = asks.pop(0)
		sudos = _start_sudo(*first, sig)
		if _wait_all(sudos, 5):
			# ( refused: it ended with 1, as sudo does then, and somebody is still there: a kill by root that ends so has found nobody )
			ask[1:] = time.monotonic(), bool(sudos) and sudos[0][0].returncode == 1 and _still_there(*first)
	while not ask[1] and time.monotonic() < ask[0] + 5:
		time.sleep(0.05)
	if ask[2]:
		return True
	until = time.monotonic() + 5
	for proc, pgid in asks:
		sudos += _start_sudo(proc, pgid, sig, until)
	# ( no longer: a root sudo that hangs cannot be killed. Not less: the kill of one that is late, on a busy host, ends the sudo of the next signal,
	# which is in the same group, before it has sent it. Not again where the first hung for as long )
	return _wait_all(sudos, 5 if ask[1] else 0)

def _send_sigkill(commands, begun):
	'''
	SIGKILL to each of the commands ( internal; begun as for _send_all ), and once more to what is still there: a signal sent before it that
	comes late can end the sudo that sends this one, in the same group. Not where a sudo of the first is still there after its wait: it
	hangs, and so would the next, or it has its kill still to send
	'''
	if _send_all(commands, signal.SIGKILL, begun):
		_send_all([command for command in commands if _still_there(*command)], signal.SIGKILL, begun)

def _still_there(proc, pgid):
	'''Whether anybody is left of a command ( internal ). poll() first: it reaps the command, and a zombie alone is nobody'''
	return proc.poll() is None or _group_alive(proc, pgid)

def _start_sudo(proc, pgid, sig, until=None):
	'''
	Start the sudo that sends sig to a command's process group ( internal, see _send_all ), in that group; without a free descriptor
	it is tried again until then ( None: for 5 s )
	@returns:
		list: It, as _wait_all takes it: [( Popen, None )], or [] where the group has gone or no sudo can start
	'''
	until = until or time.monotonic() + 5
	# ( looked at before each try: a group that has gone gets no sudo )
	while _still_there(proc, pgid):
		try:
			# ( -15, not -s 15: after that the kill of procps, on Debian and Ubuntu, takes a group's number below 94 for a signal, and
			# sends nothing )
			return [(subprocess.Popen([SUDO_PATH, '-n', 'timeout', '9', '/bin/kill', '-%d' % sig, '--', '-%d' % pgid],
				process_group=pgid, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL), None)]
		except OSError as e:
			if e.errno not in _OUT_OF_DESCRIPTORS or time.monotonic() >= until:
				# ( the group has gone, or sudo cannot start )
				break
			time.sleep(0.05)
	return []

def _group_alive(proc, pgid):
	'''
	Whether anything in a command's process group is still running ( internal )
	A group that does not exist ( yet: see _send ) is gone only once the command itself is.
	'''
	if pgid is None:
		return proc.poll() is None
	try:
		os.killpg(pgid, 0)
	except ProcessLookupError:
		return proc.poll() is None
	except OSError:
		pass
	return True

def _wait_all(commands, timeout, groups=False):
	'''
	Wait up to timeout seconds in total for commands to exit, with groups for all that is in their process groups too ( internal )
	@returns:
		bool: Whether all of them exited
	'''
	deadline = time.monotonic() + timeout
	# ( Popen.wait()'s own loop )
	delay = 0.0005
	while True:
		for proc, pgid in commands:
			if proc.poll() is None or groups and _group_alive(proc, pgid):
				break
		else:
			return True
		remaining = deadline - time.monotonic()
		if remaining <= 0:
			return False
		delay = min(delay * 2, remaining, 0.05)
		time.sleep(delay)

def _give_up_on(commands, quiet=False):
	'''
	Stop tracking the commands not seen to exit after a full kill sequence ( internal; see _kill_commands )
	One no signal stops ( in uninterruptible sleep, or not ours to signal: EPERM ) would otherwise stay registered for
	good, and cost every later kill_all() and the exit their full 2 s. It is dropped, its pid named on stderr unless
	quiet or the run that started it was quiet ( see _execute: kill_all() and the exit hook know no quiet of their own ).
	Only running commands are given up on: a draining one ( see _execute ) has exited, and kill_all() only reaches
	what it left running.
	'''
	for proc, _ in commands:
		if proc.poll() is not None:
			continue
		_live_procs.pop(proc, None)
		if not quiet and not proc.__dict__.get('_multicmd_quiet'):
			# ( not seen: a Popen lock that a Ctrl-C in kill_all() left held hides an exit as well )
			_write_error(f'multiCMD: pid {proc.pid} not seen to exit 1 s after {"SIGKILL" if _IS_POSIX else "kill()"}: '
				'no longer tracked')

def _kill_commands(commands, first_signal, quiet=False):
	'''
	Stop commands and everything they started ( internal )

	POSIX: first_signal, 0.01s later SIGTERM and SIGCONT ( a stopped process acts on signals only
	once continued ), up to 1s for the commands and what they started to exit, then SIGKILL for any group that still has
	members and up to 1s more. Every signal goes to the whole process group, and each step goes to
	every command before waiting, so the total stays near 2s however many commands there are ( up to 5s more for each signal
	that sudo sends: see _send_all ).
	Windows: terminate(), up to 1s, kill(), up to 1s.
	A command not seen to exit after all that is no longer tracked ( see _give_up_on ), and one that is reaped leaves
	the registry, as its own call has it do once it is reaped ( one whose call has gone would otherwise cost every
	later kill_all() a look ).

	@params:
		commands: ( Popen, process group id | None ) pairs
		first_signal: The first signal to send ( POSIX only )
		quiet: Whether to say nothing of a command not seen to exit after all that
	'''
	commands = list(commands)
	if not commands:
		return
	if not _IS_POSIX:
		for proc, _ in commands:
			if proc.poll() is None:
				try:
					proc.terminate()
				except OSError:
					pass
		if not _wait_all(commands, 1):
			for proc, _ in commands:
				if proc.poll() is None:
					try:
						proc.kill()
					except OSError:
						pass
			if not _wait_all(commands, 1):
				_give_up_on(commands, quiet)
		for proc, _ in commands:
			_unregister(proc)
		return
	begun = time.monotonic()
	_send_all(commands, first_signal, begun)
	time.sleep(0.01)
	_send_all(commands, signal.SIGTERM, begun)
	_send_all(commands, signal.SIGCONT, begun)
	_wait_all(commands, 1, True)
	leftovers = [(proc, pgid) for proc, pgid in commands if _group_alive(proc, pgid)]
	_send_sigkill(leftovers, begun)
	if not _wait_all(leftovers, 1):
		_give_up_on(leftovers, quiet)
	for proc, _ in commands:
		_unregister(proc)

def kill_all(sig=None):
	'''
	Stop every command multiCMD started that is still running, and everything those commands started

	Commands run in process groups of their own, so signals sent to your program's group ( e.g. by
	`timeout`, or a closed terminal ) do not reach them. Call this from your own SIGTERM / SIGHUP
	handlers. A multiCMD call waiting on the main thread stops its own commands on Ctrl-C, but one
	waiting on another thread never sees the interrupt: a program that runs multiCMD from its own
	threads should call this from its KeyboardInterrupt handler. This also reaches what a finished
	command left running while a call is still reading its output. When the interpreter exits,
	multiCMD stops the commands still running itself. In a child that fork() made, the parent's
	commands are not this process's: neither this nor the child's exit stops them.

	@params:
		sig: The first signal to send ( default SIGTERM; POSIX only ), followed by SIGTERM and SIGKILL as needed

	@returns:
		None
	'''
	commands = list(_live_procs.copy().items()) + list(_draining.copy().items())
	_kill_commands(commands, signal.SIGTERM if sig is None else sig)

def _cut_by_exit(task):
	'''
	Whether the exit hook, or mcmd's signal handler, keeps task's command from running ( internal ): it has begun, and the command was
	asked for before it
	Daemon threads still run while the exit hook and the atexit handlers after it do ( multiCMD's own fire-and-forget, executor
	and pool threads whose caller gave up waiting, and a program's own daemon threads that call it ), and are frozen once they
	are done: a command they start then outlives the program. A thread that is not a daemon is joined before the hook runs
	( by threading, before any atexit handler ): its call has finished by then, or the exit waits for it as it waits for any
	call that has not returned ( a Ctrl-C ends that wait ). The main thread is the one exiting: a command it runs from an atexit handler or a
	weakref.finalize callback that runs after the hook ( registered before multiCMD was imported ) runs as it always has ( one from a
	__del__ later still fails: _refuse_as_python_ends ), and so do the other commands of a call it makes then ( it is waiting for them, unless it
	did not ask to: what it leaves running then is not stopped at exit, as before 1.55, and shows nothing, see
	_Display.shut_at_exit ).
	'''
	return _exiting and not task._at_exit

# commands between their start's check of _cut_by_exit and their registration: Task -> None ( see _kill_running_at_exit )
_starting = {}
# how long the exit hook waits for those to be registered, in seconds, and for the display's lock when it shuts the display
_EXIT_START_WAIT = 1.0

def _kill_running_at_exit():
	'''
	At interpreter exit, stop the commands that are still running ( internal )
	What a finished command left running in the background is left alone: a fire-and-forget
	command may start a long job on purpose ( `btrfs scrub start`, `nohup ...` ).
	Daemon threads still run meanwhile, so _exiting is set first: from then on such a thread starts no command asked
	for before it ( it fails, see __run_command and _cut_by_exit ), and one it registers meanwhile stops itself ( see
	_execute ). A start that passed that check just before is counted in _starting from before the check until its
	command is registered ( or it fails ): the hook waits for those, up to _EXIT_START_WAIT, so that its look at the
	registry sees their commands, and looks at the registry again after each kill, until nothing new is in it. A start
	that waits for descriptors ( _start ) is not counted meanwhile: the hook does not wait for it, and it fails ( 'not
	started: the interpreter is exiting' ) when its thread gets that far, if the interpreter lets it: the one at the gate
	at its next look, one in line for the gate when the line reaches it ( see _await_descriptors ). Beyond the starts
	under way the hook waits for no thread, as in 1.80: not for the threads of the commands it kills, nor for those of waiting
	starts. One that is back in Python as the interpreter finalizes ends or hangs there, which is safe with libgcc_s.so.1
	loaded ( at import, see the top ); on glibc, where that could not be loaded, no start waits ( _STARTS_MAY_WAIT ).
	Last, also after an interrupt, the hook shuts the display for the commands asked for before the exit
	( _Display.shut_at_exit ): nothing more of them is shown, and when it found one of them starting, running or still being
	read ( or an interrupt landed in it ), it ends the last line if that is open.
	An interrupt in the hook ( a Ctrl-C pressed again while it waits for a command to end ) sends SIGKILL ( on Windows
	kill() ) at once to every command still registered, and is raised on.
	'''
	global _exiting
	_exiting = True
	# the stop handler's try holds one call, as in AsyncExecutor.wait()
	try:
		return _kill_registered()
	except BaseException:
		# nothing stops the commands after the hook: what is still to be stopped is killed now, with no more waiting for it ( only the sudos
		# that send it are waited for, see _send_all )
		commands, begun = _killed_at_exit(), time.monotonic()
		try:
			if _IS_POSIX:
				_send_sigkill(commands, begun)
			else:
				for proc, _ in commands:
					if proc.poll() is None:
						try:
							proc.kill()
						except OSError:
							pass
		finally:
			# ( also when one more interrupt ends the wait for those sudos: a thread inside a write then has the interpreter abort )
			_display.shut_at_exit(True)
		raise

def _killed_at_exit():
	'''
	What the exit stops, as ( Popen, process group id ) pairs ( internal ): the commands still running, and what a finished one
	left running that its call was told to stop, where a second Ctrl-C ended the wait for that stop
	'''
	return list(_live_procs.copy().items()) + [command for command in _draining.copy().items() if _stops(command[0]._multicmd_task)]

def _kill_registered():
	'''The exit hook's work, with no stop handler of its own ( internal, see _kill_running_at_exit )'''
	# whether the exit cuts a command short: one starting, running or still being read as it begins ( _live_procs: one left
	# registered after a second Ctrl-C, which is in neither of the others and is killed below, as 1.81 ended the line for ).
	# The closing lines of such a command are not written ( see _closing_lines ), so its last output line would stay open: if
	# the exit cuts one, it ends that line. Where it cuts none, an open line stays as it is: a command a Ctrl-C stopped earlier
	# left it open, and its caller writes on
	cut = bool(_executing or _starting or _live_procs)
	# ( bounded: a start held up there, a write to a full stdout say, must not hold up the exit )
	deadline = time.monotonic() + _EXIT_START_WAIT
	while _starting and time.monotonic() < deadline:
		time.sleep(0.005)
	killed = set()
	while True:
		commands = [(proc, pgid) for proc, pgid in _killed_at_exit() if proc not in killed]
		if not commands:
			break
		killed.update(proc for proc, _ in commands)
		_kill_commands(commands, signal.SIGTERM)
	_display.shut_at_exit(cut)

atexit.register(_kill_running_at_exit)

def _forget_the_parents_commands():
	'''
	In a child that fork() made, before any of its own code runs ( internal ): the registered commands, the exited ones whose
	output is still being read ( _draining ), the starts under way and the waits ( _watching ) are its parent's, as the threads
	that run them stay there. Forgotten, so that neither the child's exit hook nor its kill_all() ( which reaches _draining too )
	stops them, and its exit does not wait for a start of its parent's. So are the commands inside _execute ( _executing ),
	which no start in the child waits for, and the child gets a gate of its own ( _fd_gate ) with an empty line for it
	( _fd_queue ), as a start of the parent's may hold the parent's. Whether the process has said that commands wait for
	descriptors ( _FD_WAIT_SAID ) is its own too: the child says it again at its first wait. The child's own commands are
	registered from then on as anywhere.
	'''
	global _fd_gate
	_live_procs.clear()
	_draining.clear()
	_starting.clear()
	_watching.clear()
	_executing.clear()
	_FD_WAIT_SAID.clear()
	_fd_gate = threading.Lock()
	_fd_queue.clear()

if hasattr(os, 'register_at_fork'):
	os.register_at_fork(after_in_child=_forget_the_parents_commands)
elif hasattr(os, 'fork') and hasattr(threading, '_after_fork'):
	# Python 3.6 has no os.register_at_fork, but os.fork() runs threading._after_fork() in the child once the process has
	# started a thread, as one that has run a command has ( its output readers ): the hook goes there, as TSVZ's does. 3.6 is
	# frozen, so this private name cannot change under it
	_threading_after_fork = threading._after_fork

	def _after_fork_36():
		try:
			_threading_after_fork()
		finally:
			_forget_the_parents_commands()
	threading._after_fork = _after_fork_36

def _resolve_pty(pty):
	'''
	Whether commands write to a pty: only on POSIX, with a one-time warning elsewhere ( internal )
	'''
	global _PTY_WARNED
	if not pty:
		return False
	if _IS_POSIX:
		return True
	if not _PTY_WARNED:
		_PTY_WARNED = True
		_write_error('multiCMD: pty mode needs a POSIX system, using pipes')
	return False

def _open_pty(reserved=0, task=None):
	'''
	Open a pseudo-terminal for a command's output ( internal )
	Output post-processing is off, so bytes arrive exactly as written ( no '\n' to '\r\n' ), and
	the window size is the real terminal's, less the reserved columns ( the [#] prefix ).
	The pty is only the command's output, never its controlling terminal.
	@params:
		reserved: Columns to take off the terminal width
		task: The Task the pty is for: the warning that none could be opened is not written once the exit has cut it ( None: it is )
	@returns:
		( int, int ) | ( None, None ): The master and slave file descriptors, or None when no pty can be opened
	@raises:
		OSError: EMFILE when no descriptor is free for it: the start waits for descriptors ( _start ), it does not fall back
			to pipes. ENFILE, the system's table full, as it is: the start fails ( -1 ), as one on pipes does
	'''
	global _PTY_WARNED
	try:
		# not pty.openpty(), which takes an EMFILE for 'out of pty devices'
		master, slave = os.openpty()
	except (AttributeError, OSError) as e:
		if isinstance(e, OSError) and e.errno == errno.ENFILE:
			# ( no wait can give back what other programs hold; the look below could not tell it from the process's own limit )
			raise
		if isinstance(e, OSError) and (e.errno == errno.EMFILE or not _descriptors_free(1)):
			# ( no descriptor free: glibc 2.17 to 2.31, CentOS 7's and Rocky 8's among them, then tries BSD ptys and reports
			# their ENOENT; 2.41 reports EMFILE )
			raise OSError(errno.EMFILE, os.strerror(errno.EMFILE)) from None
		# ( nothing for a command the exit cut, as for its failure line: see __run_command; the warning is still to be said )
		if not _PTY_WARNED and not (task is not None and _cut_by_exit(task)):
			_PTY_WARNED = True
			_write_error(f'multiCMD: cannot open a pty ({e}), using pipes')
		return None, None
	try:
		import fcntl
		import struct
		import termios
		attrs = termios.tcgetattr(slave)
		attrs[1] &= ~termios.OPOST
		termios.tcsetattr(slave, termios.TCSANOW, attrs)
		columns, rows = get_terminal_size()[:2]
		fcntl.ioctl(slave, termios.TIOCSWINSZ, struct.pack('HHHH', rows, max(columns - reserved, 20), 0, 0))
	except Exception:
		pass
	return master, slave

# _watch's first step, in seconds; it doubles while it is under _WATCH_BACKOFF_END, so the first steps are 100 ns, 200 ns ...
# 819 us ( 1.6 ms in all ), and then 1.6 ms: 1.79's steps, which a short command keeps
_WATCH_BACKOFF = 1.0e-7
_WATCH_BACKOFF_END = 0.001
# A step of _watch is at most this share of the command's age ( of the time since its last wake while the backoff that the
# wake started runs its course ), so what wakes nothing ( an exit while something the command started holds its output open,
# mcmd's reader quitting ) is found at most that much later: 60 s to 60.1 s, the bound agreed for 1.80
# ( 2026-12-09 ). It passes the 1.6 ms backoff at 0.98 s, so a command's first second, and the second after a wake, keep
# 1.79's steps
_WATCH_SHARE = 600
# and at most this long, in seconds ( 10 wakeups a second ): the step of _join and _Done.wait, and the 0.1 s of the same bound
_WATCH_STEP = 0.1

def _watch_step(age, backoff, left=None):
	'''
	How long _watch waits before it looks again, in seconds ( internal ): the larger of backoff ( 1.79's step ) and age /
	_WATCH_SHARE, at most _WATCH_STEP, and never past left
	@params:
		age: Seconds since the command started, or since its last wake while the backoff after it runs ( see _watch_steps )
		backoff: The backoff's step ( _WATCH_BACKOFF doubling to 1.6 ms )
		left: Seconds until the inactivity timeout is due ( None: no timeout )
	'''
	step = min(max(backoff, age / _WATCH_SHARE), _WATCH_STEP)
	return step if left is None else min(step, left)

def _output_waits(streams):
	'''
	Whether output of a command, or its end, waits to be read ( internal ): its reader is late, held up by a stdout that takes
	nothing for now, or this process was stopped for a while, and the command is not silent. False where it cannot be asked
	( Windows )
	'''
	if not hasattr(select, 'poll'):
		return False
	watch = select.poll()
	for stream, _ in streams:
		try:
			watch.register(stream.fileno(), select.POLLIN)
		except ValueError:
			# ( its reader has closed it )
			pass
	return any(events & (select.POLLIN | select.POLLHUP) for _, events in watch.poll(0))

def _silent(task, timeout, streams):
	'''
	Whether a command has been silent for its inactivity timeout, asked once nothing was read for that long ( internal ): not
	while its output, or the end of it, waits to be read ( the clock starts anew ), and where this look comes late itself, as
	after a stop and a continue of the program, only a step later: a reader may hold what it has just read and not said so yet
	'''
	# ( one answer: output found waiting is output, though its reader takes it the next moment and has not said so yet )
	waits = _output_waits(streams)
	if not waits and time.monotonic() - task._last_output > timeout + _WATCH_STEP:
		time.sleep(_WATCH_STEP)
		waits = _output_waits(streams)
	if waits:
		task._last_output = time.monotonic()
	return time.monotonic() - task._last_output > timeout

def _watch(task, proc, timeout, streams=()):
	'''
	Wait for a command to exit ( internal )
	Between its looks ( at the process, its stop flags and the inactivity timeout ) it waits a step that grows with the
	command's age ( _watch_step ): 1.79's backoff for its first second, then a 600th of its age, at most 0.1 s, so a
	command that runs long wakes this thread 10 times a second. Past the backoff's first steps, a step is a timed try on a
	bare lock held from the start ( kept in _watching while it runs ), which a stop ( Task.stop, and its call's _unread ) and
	the end of each output stream ( _read_stream ) release: those are looked at once they happen. The output ends a moment
	before the command can be reaped, so after a wake the backoff starts again, for about a second ( until a 600th of the
	time since the wake passes its 1.6 ms ), and then the steps grow with the command's own age again. What releases nothing
	( an exit while something the command started holds its output open, mcmd's reader quitting, _thread.interrupt_main() )
	is found at the next step, and a step never runs past the timeout.
	@params:
		task: The Task ( its stop flag and _last_output are watched )
		proc: The command's process
		timeout: Inactivity timeout in seconds ( 0: none )
		streams: Its output streams, asked before a timeout is one ( _silent )
	@returns:
		None | str: None when it exited, 'stop' when it is to stop ( _stops ), 'timeout' after timeout seconds without output
	'''
	wake = threading.Lock()
	wake.acquire()
	try:
		# ( before the first look at the stop flags: a stop asked for from here on releases it )
		_watching[task] = wake
		return _watch_steps(task, proc, timeout, wake, streams)
	finally:
		_watching.pop(task, None)

def _watch_steps(task, proc, timeout, wake, streams=()):
	'''
	_watch's loop, waiting on wake ( internal )
	'''
	began = woke = time.monotonic()
	backoff = _WATCH_BACKOFF
	while proc.poll() is None:  # while the process is still running
		if _stops(task):
			return 'stop'
		now = time.monotonic()
		left = None
		if timeout > 0:
			left = timeout - (now - task._last_output)
			if left < 0:
				# ( it may have exited in the meantime )
				if _silent(task, timeout, streams) and proc.poll() is None:
					return 'timeout'
				continue
		# after a wake the steps are a new command's while the backoff runs its course ( 0.98 s: until a 600th of the time
		# since the wake passes the backoff's last step ); then they grow with the command's own age again
		age = now - woke
		if age / _WATCH_SHARE > backoff >= _WATCH_BACKOFF_END:
			age = now - began
		step = _watch_step(age, backoff, left)
		if backoff < _WATCH_BACKOFF_END:
			# the first steps ( 1.6 ms in all ): too short to need a wake
			time.sleep(step)
			backoff *= 2
		elif wake.acquire(True, step):
			# woken ( a stop, or the end of an output stream: the command has most likely exited ): the backoff starts again
			woke, backoff = time.monotonic(), _WATCH_BACKOFF
	return None

# the commands inside _execute ( see _start ), from just before their start to the end of their output and their closing
# lines: Task -> None. They hold descriptors, or are about to, and give them back; a start that waits for descriptors is not
# among them
_executing = {}
# held by the start that looks for free descriptors ( _await_descriptors ): the others that met the open-file limit, and the
# ones that come while it is held, queue behind it
_fd_gate = threading.Lock()
# the line for the gate: the starts in _await_descriptors, the gate's holder among them, in the order they came: Task -> the
# lock each waits its turn on ( also in _watching, so that its stop wakes it )
_fd_queue = {}
# the pipes a look opens for one start ( _descriptors_free ): 8 descriptors, for the 7 a start holds at most at once
# ( Popen's /dev/null, two output pipes and its error pipe; a pty's start 5 )
_START_PIPES = 4
# whether a start has said on stderr that commands wait for descriptors ( once a process; never a quiet call's start )
_FD_WAIT_SAID = {}

def _descriptors_free(pipes=_START_PIPES):
	'''Whether as many pipes can be opened now, a start's descriptors by default ( internal ): it opens them and closes them'''
	fds = []
	try:
		for _ in range(pipes):
			fds.extend(os.pipe())
		return True
	except OSError as e:
		if e.errno not in _OUT_OF_DESCRIPTORS:
			raise
		return False
	finally:
		for fd in fds:
			os.close(fd)

def _say_wait(quiet):
	'''
	Say on stderr that commands wait for descriptors ( internal ): the first wait of the process says it, unless its call is
	quiet ( a quiet call's wait leaves it for the next ), and a forked child says it again ( _forget_the_parents_commands ).
	Nothing once the exit has begun: a thread that is inside a write to stderr as the interpreter finalizes aborts the process
	( see _kill_running_at_exit )
	'''
	# ( a token of this wait's own: the same task can wait again )
	said = object()
	if not quiet and not _exiting and _FD_WAIT_SAID.setdefault('by', said) is said:
		_write_error(f'{"mcmd" if _display.cli else "multiCMD"}: too many open files: commands wait to start until others '
			'end (raise ulimit -n to run more at once)')

def _await_descriptors(task, quiet):
	'''
	Wait for the descriptors of a start that met the open-file limit, or that came while another waits for them ( internal ).
	One looks at a time, holding _fd_gate, in _watch's steps, and only as the one start under way ( _starting ): no
	start already under way holds descriptors meanwhile. A start that begins during the look may take the room it
	found ( its own start then fails, and waits again ); the starts that come while the gate is held queue behind it
	instead ( see _start ), in _fd_queue, each on a lock of its own with no timer: its own stop wakes it ( Task.stop, and its
	call's _unread, through _watching ), and so does every start that leaves the line, which wakes the first. A stop that
	sets nothing on the task ( mcmd's reader quitting, the exit ) is found by the holder at its next step, and passes down
	the line as each leaves. The first wait of the process that really waits ( sleeps a step, or queues for the gate ) says so
	on stderr, unless quiet ( _say_wait ).
	@returns:
		bool | None: True once they are free, False when none can come: no other command of multiCMD's is starting, running
			or being read ( _starting, _executing ), so nothing would give any back; either way the start is under way from
			then ( in _starting ). None when the task is to stop ( _stops ) or the interpreter is exiting ( _cut_by_exit )
	'''
	# ( the exit hook waits for the starts under way, not for one that waits )
	_starting.pop(task, None)
	# its turn at the gate: a bare lock held from the start ( as _watch's ), that its own stop releases ( Task.stop, through
	# _watching ) and the one ahead as it leaves ( below ). In the line before its first try at the gate, so that a holder
	# that leaves from here on wakes it
	turn = threading.Lock()
	turn.acquire()
	_watching[task] = _fd_queue[task] = turn
	try:
		while not _fd_gate.acquire(False):
			if _stops(task) or _cut_by_exit(task):
				return None
			_say_wait(quiet)
			turn.acquire()
		try:
			return _await_descriptors_steps(task, quiet)
		finally:
			_wake(_fd_gate)
	finally:
		_watching.pop(task, None)
		_fd_queue.pop(task, None)
		# the first in line tries the gate now: after a stop too, as this one may have been woken for the gate and left
		# it; one that finds the gate taken waits again, and its holder wakes the first as it leaves
		first = next(iter(_fd_queue.copy().values()), None)
		if first is not None:
			_wake(first)

def _await_descriptors_steps(task, quiet):
	'''_await_descriptors's loop, with the gate held ( internal )'''
	began = time.monotonic()
	backoff = _WATCH_BACKOFF
	while True:
		if _stops(task) or _cut_by_exit(task):
			return None
		# ( under way before it asks whether it is the only one: once the look finds room, its start is )
		_starting[task] = None
		if len(_starting) == 1:
			if _descriptors_free():
				return True
			if not _executing:
				return False
		_starting.pop(task, None)
		_say_wait(quiet)
		time.sleep(_watch_step(time.monotonic() - began, backoff))
		if backoff < _WATCH_BACKOFF_END:
			backoff *= 2

def _closing_lines(task, quiet, decor):
	'''
	A shown command's closing line of dashes and its 'Process exited' line ( internal ): none for a command that ends once the
	exit has begun, asked for before it ( _cut_by_exit, see __run_command ). One write, so that an exit that shuts the display
	( _Display.shut_at_exit ) cannot come between them and leave the dashes without the line that tells how the command ended
	'''
	if not quiet and not _cut_by_exit(task):
		_display.message('-' * 100 + f'\nProcess exited with return code {task.returncode}', decor, task)

def _start(task, timeout, quiet, decor, use_pty):
	'''
	_execute, for a start that may meet the open-file limit ( internal ): a start that fails with EMFILE before its command
	exists, or that comes while the start that looks for descriptors holds _fd_gate, waits for them
	( _await_descriptors ) and is made again then, whole; when none can come it is made once more, and fails as any start
	does ( -1 ). The system's table full ( ENFILE ) in the start itself is no such wait: it fails at once. A look
	( _descriptors_free ) that meets it while the start waits takes it for no room, and the start waits on, as for the
	process's limit. The first start of the process to wait says so on stderr, unless its call is quiet. Where libgcc_s.so.1
	is needed ahead and could not be loaded ( _STARTS_MAY_WAIT, see the top ) no start waits: one that meets the open-file
	limit fails at once, as in 1.80. A command that ran gets its closing lines here, before it leaves _executing.
	@returns:
		bool: False when the task was stopped before it started
	'''
	wait = _fd_gate.locked()
	last = False
	while True:
		if wait:
			last = not _await_descriptors(task, quiet)
		if _cut_by_exit(task):
			raise RuntimeError('not started: the interpreter is exiting')
		# ( asked last: a stop that came while the command's header waited for a stdout that takes nothing starts nothing more )
		if _stops(task):
			return False
		try:
			_executing[task] = None
			_execute(task, timeout, quiet, decor, use_pty)
			# while the command is still in _executing: an exit that begins before they are written finds it there, and ends
			# the line its output left open ( see _kill_registered )
			_closing_lines(task, quiet, decor)
			return True
		except OSError as e:
			if last or e.errno != errno.EMFILE or task.start_time is not None or not _STARTS_MAY_WAIT:
				raise
			wait = True
		finally:
			_executing.pop(task, None)

def _join(thread, timeout=None):
	'''
	Wait for a thread to finish, in short steps ( internal )
	A plain join() blocks in C, where a KeyboardInterrupt only arrives if the signal happens to
	land on this very thread; short steps let the waiting thread see it within 0.1s. A _Thread or
	_BareThread waits in such steps by itself ( see _Thread ). Like Thread.join(), this raises RuntimeError for
	a threading.Thread that was never started.
	@params:
		thread: The thread to wait for
		timeout: The longest to wait, in seconds ( None: until it ends )
	@returns:
		bool: Whether it finished
	'''
	deadline = None if timeout is None else time.monotonic() + timeout
	while True:
		step = 0.1 if deadline is None else min(0.1, deadline - time.monotonic())
		thread.join(max(0, step))
		if not thread.is_alive():
			return True
		if step <= 0:
			return False

def _drain(task, proc, readers, timeout, streams):
	'''
	Read a command's output to its end after its own process exited ( internal )
	@params:
		task: The Task ( its stop flag and _last_output are watched )
		proc: The command's process: its group's number is forgotten ( _draining ) once nothing is left in the group
		readers: The reader threads
		timeout: Inactivity timeout in seconds ( 0: none )
		streams: The streams they read, asked before a timeout is one ( _silent )
	@returns:
		None | str: None once all output ended, 'stop' when it is to stop ( _stops ), 'timeout' after timeout seconds without output
	'''
	while _any_alive(readers):
		if _draining[proc] is not None and not _group_alive(proc, _draining[proc]):
			# what holds its output open has left the group: nothing to signal, and from now on the system may give the number to
			# another process. Asked at each step, as the last of the group can end after the command
			_draining[proc] = None
		if _stops(task):
			return 'stop'
		for reader in readers:
			_join(reader, 0.05)
		# tested after a step, not on entry: a command that exits just past the threshold, before _watch() looked
		# again, has its output end a moment later, and is not a timeout
		if timeout > 0 and time.monotonic() - task._last_output > timeout and _silent(task, timeout, streams) and _any_alive(readers):
			return 'timeout'
	return None

def _join_all(threads, limit):
	'''
	Wait for threads ( a command's output readers, the threads of stopped commands ), up to limit seconds in all ( internal )
	@params:
		threads: The threads
		limit: The longest to wait in total, in seconds ( None: no limit )
	'''
	deadline = None if limit is None else time.monotonic() + limit
	for thread in threads:
		_join(thread, None if deadline is None else max(0, deadline - time.monotonic()))

def _snapshot(mapping, drop_empty=False):
	'''
	The ( key, value ) pairs of a mapping other threads may change, as os.environ ( internal )
	Looking each key up after listing them fails for one deleted in between; that one is left out.
	With drop_empty a variable with an empty name is left out too: only a corrupt os.environ has one, and a
	command given an environment of its own does not get it ( exec refuses it before Python 3.11 ).
	'''
	items = []
	for key in list(mapping):
		if drop_empty and not key:
			continue
		try:
			items.append((key, mapping[key]))
		except KeyError:
			pass
	return items

def _env_text(value, what):
	'''
	An environment name or value as str, from what subprocess accepts ( internal )
	POSIX takes str, bytes and os.PathLike ( os.fsencode ); Windows only str.
	'''
	if isinstance(value, str):
		return value
	if os.name != 'nt' and isinstance(value, (bytes, os.PathLike)):
		try:
			return os.fsdecode(value)
		except TypeError:
			pass
	raise TypeError(f'{what} must be a str{"" if os.name == "nt" else ", bytes or os.PathLike"}, not {type(value).__name__}')

class _EnvSnapshot(collections.abc.Mapping):
	'''A validated environment ( internal ): read-only, equal to the dict it holds, and picklable, unlike types.MappingProxyType'''
	__slots__ = ('_data',)

	def __init__(self, data):
		self._data = data

	def __getitem__(self, key):
		return self._data[key]

	def __iter__(self):
		return iter(self._data)

	def __len__(self):
		return len(self._data)

	def __repr__(self):
		return '_EnvSnapshot(%r)' % (self._data,)

	def __reduce__(self):
		return (_EnvSnapshot, (self._data,))

	def copy(self):
		return dict(self._data)

def _check_env(mapping, name, allow_none=False, drop_empty=False):
	'''
	Validate an environment mapping and take a snapshot of it, so the caller changing it later does not reach the command ( internal )
	Names and values are what subprocess accepts: str, and on POSIX bytes and os.PathLike too ( stored as str ).
	The snapshot is read-only ( an _EnvSnapshot over a dict nobody else holds ); it is checked again whenever it
	is passed on, as is any mapping the caller can still change ( an AsyncExecutor's env ).
	Everything is encoded here, so a name or value the file system encoding cannot represent is refused before any command starts.
	Only a variable inherited from os.environ can have an empty name ( and `env=dict(os.environ, ...)` copies it ): with
	drop_empty ( env ) it is left out, as _child_env leaves it out of the inherited environment; otherwise it is refused.
	A name holding '=' or NUL is always refused.

	@returns:
		_EnvSnapshot | None: The snapshot ( None when mapping is None, or is empty and allow_none: nothing to add )
	'''
	if mapping is None:
		return None
	if not isinstance(mapping, collections.abc.Mapping):
		raise TypeError(f'{name} must be a mapping of variable names to values, not {type(mapping).__name__}')
	env = {}
	for key, value in _snapshot(mapping, drop_empty=drop_empty):
		key = _env_text(key, f'{name}: variable name')
		# Windows has hidden variables such as '=C:': its names may start with '='
		if not key or '\0' in key or '=' in key[os.name == 'nt':]:
			raise ValueError(f'{name}: invalid variable name {key!r}')
		if value is not None or not allow_none:
			value = _env_text(value, f'{name}[{key!r}]' + (' ( or None )' if allow_none else ''))
			if '\0' in value:
				raise ValueError(f'{name}[{key!r}] holds a NUL character')
		if os.name != 'nt':
			try:
				os.fsencode(key)
				if value is not None:
					os.fsencode(value)
			except UnicodeEncodeError as e:
				raise ValueError(f'{name}[{key!r}] cannot be encoded: {e}') from None
		env[key] = value
	return _EnvSnapshot(env) if env or not allow_none else None

def _check_pass_fds(pass_fds):
	'''
	The descriptors a command inherits, as a sorted tuple of ints, checked before anything runs ( internal )
	It takes an int, an object with fileno(), or an iterable of either ( None or empty: none ), as subprocess's pass_fds
	does with the first. A descriptor that is negative, a bool, or not open ( os.fstat says so ) is the caller's mistake,
	which a command started without it would hide: a ValueError naming it. So is 0, 1 or 2, which the command's own stdin,
	stdout and stderr take over in the child ( it would read or write something else, with no error ), and any off POSIX,
	where no command can inherit one. multiCMD neither closes nor duplicates them: the caller keeps them open until the
	command has started.
	'''
	if pass_fds is None:
		return ()
	if isinstance(pass_fds, (str, bytes, bytearray)):
		raise TypeError(f'pass_fds must be a descriptor, an object with fileno() or an iterable of them, not {type(pass_fds).__name__}')
	if isinstance(pass_fds, int) or hasattr(pass_fds, 'fileno'):
		pass_fds = (pass_fds,)
	try:
		items = list(pass_fds)
	except TypeError:
		raise TypeError(f'pass_fds must be a descriptor, an object with fileno() or an iterable of them, not {type(pass_fds).__name__}') from None
	if items and not _IS_POSIX:
		raise ValueError('pass_fds needs a POSIX system')
	fds = set()
	for item in items:
		fd = item
		if not isinstance(item, int) and hasattr(item, 'fileno'):
			try:
				fd = item.fileno()
			except (OSError, ValueError) as e:
				# a closed file object
				raise ValueError(f'pass_fds: {item!r} has no open descriptor ( {e} )') from None
		if isinstance(fd, bool):
			raise ValueError(f'pass_fds: {item!r} is not a descriptor')
		if not isinstance(fd, int):
			raise TypeError(f'pass_fds: {item!r} is not a descriptor or an object with fileno()')
		if fd < 0:
			raise ValueError(f'pass_fds: {fd} is not a descriptor')
		if fd <= 2:
			raise ValueError(f'pass_fds: descriptor {fd} is a standard one ( 0 to 2 ): the command gets its own stdin, stdout and stderr there')
		try:
			os.fstat(fd)
		except OSError as e:
			raise ValueError(f'pass_fds: descriptor {fd} is not open ( {e.strerror} )') from None
		fds.add(fd)
	return tuple(sorted(fds))

def _apply_extra_env(env, extra_env):
	'''
	Add extra_env to env in place; a None value removes the variable ( internal )
	Windows names are case-insensitive, so 'Path' replaces or removes PATH there.
	'''
	names = {key.upper(): key for key in env} if os.name == 'nt' else None
	for key, value in extra_env.items():
		if names is not None:
			old = names.pop(key.upper(), None)
			if old is not None:
				del env[old]
			if value is not None:
				names[key.upper()] = key
		if value is None:
			env.pop(key, None)
		else:
			env[key] = value

def _child_env(task, pager=False):
	'''
	The environment a task's command starts with ( internal )
	Built per command and never written to os.environ, so concurrent commands cannot see each other's.
	"Inherited" is os.environ as this process holds it when the command starts: variables set behind its
	back ( os.putenv, os.unsetenv, C setenv ) reach a command started without env / extra_env / pager only.

	@params:
		task: The Task
		pager: Whether to default PAGER / GIT_PAGER to cat ( for a pty ); a variable the caller set stays as it is

	@returns:
		dict | None: The environment ( a new dict ), None to inherit the parent's untouched
	'''
	base, extra = task._env, task._extra_env
	if base is None and extra is None and not pager:
		return None
	if base is None:
		env = dict(_snapshot(os.environ, drop_empty=extra is not None))
		if pager:
			env.update(PAGER='cat', GIT_PAGER='cat')
	elif extra is None and not pager:
		return base.copy()
	else:
		env = base.copy()
		if pager:
			env.setdefault('PAGER', 'cat')
			env.setdefault('GIT_PAGER', 'cat')
	if extra:
		_apply_extra_env(env, extra)
	return env

def _start_readers(task, proc, timeout, unread):
	'''
	Start the reader of each output stream of a command once the stream has something to read, the one that got it first before the
	other ( internal; Linux ). One that ends with nothing in it is closed here, with no thread for it: most short commands ( cp, rm, mkdir )
	print nothing, and the two threads were a quarter of the CPU time that such a command cost. The readers of a command that is still
	silent after 0.1 s start then: next to so long a run their start costs nothing ( 0.1 ms ), and from there on a stop and the end of the
	output wake the wait ( _watch ) as they always do.
	Where no thread is to be had by then ( a limit on processes ), a silent command runs on without, and is not stopped for want of one
	@params:
		task, proc, timeout: As for _watch
		unread: The ( stream, reader ) pairs
	'''
	try:
		# ( it tells the streams in the order in which they got something, so a line on stderr shows before the one that stdout got next; poll()
		# knows no order )
		watch = select.epoll()
		for stream, _ in unread:
			# ( each is told once: none has to be taken out again before its reader closes it )
			watch.register(stream, select.EPOLLIN | select.EPOLLONESHOT)
	except OSError:
		# ( no descriptor is left for it: they start at once, as off Linux )
		for _, reader in unread:
			reader.start()
		return
	unread = {stream.fileno(): (stream, reader) for stream, reader in unread}
	until = time.monotonic() + (0.1 if timeout <= 0 else min(timeout, 0.1))
	with watch:
		while unread:
			# ( asked first: the end of its output comes before a command's exit )
			exited = proc.poll() is not None
			# ( 2 ms: 1.79's step of 1.6 ms, for what does not end it: a stop, an exit while something holds the output open. One stream at a
			# time, so that its reader is under way before the next one starts )
			ready = watch.poll(0 if exited else 0.002, 1)
			over = not ready and (exited or _stops(task))
			if over or not ready and time.monotonic() >= until:
				ready = [(fd, 0) for fd in unread]
			for fd, waits in ready:
				# ( one that started before anything came is still told once )
				if fd not in unread:
					continue
				stream, reader = unread[fd]
				ended = False
				if waits & ~select.EPOLLIN:
					try:
						# ( only once what wrote to it has gone, so that this cannot wait: a command can take back what it wrote ( `read x < /dev/stderr` ),
						# and no timeout or stop would end that wait. What it finds stays in the stream's buffer, for the reader )
						ended = not stream.peek(1)
					except OSError as e:
						# ( a pty whose command has gone; the reader meets and tells any other )
						ended = e.errno == errno.EIO
				if ended:
					stream.close()
				else:
					before = task._last_output
					try:
						reader.start()
					except _CANNOT_START:
						if waits or over or 0 < timeout < time.monotonic() - task._last_output:
							raise
						continue
					# ( a start returns before the thread has run: the next reader waits until this one has read, else its line can show first. 2 ms,
					# as the step above, where a command has taken its line back )
					late = time.monotonic() + 0.002
					while waits and len(unread) > 1 and task._last_output == before and time.monotonic() < late:
						time.sleep(0.00005)
				del unread[fd]

def _stop_command(proc, pgid, quiet=False):
	'''Kill a command with everything it started ( _kill_commands; quiet as there ) ( internal )'''
	_kill_commands([(proc, pgid)], signal.SIGINT, quiet)

def _execute(task, timeout, quiet, decor, use_pty=False):
	'''
	Run a task's command to the end: start it, stream its output, enforce the timeout and the stop flag, reap it ( internal )

	After a timeout or a stop the command is killed with everything it started, and its
	output gets at most one more second to end, so something that escaped the kill cannot hold the
	call. After a normal exit the output is read to its end, however long that takes. The command
	leaves the live registry as soon as it is reaped, so kill_all() never touches what it left
	running in the background on purpose.
	Sets task.returncode ( 124 after a timeout ), start_time and end_time. An exception is a failure of multiCMD's: the command
	is stopped and the caller records it ( -1 ). Never on the main thread ( _run_serial, _run_pool ... ): no
	signal handler runs: an interrupt ( a Ctrl-C ) reaches it as the task's stop, never as an exception.
	An open-file limit met before the command exists ( EMFILE, from the pty or Popen; _start_readers does
	without the one it asks for after that ) leaves nothing open: _start, which calls this, waits for descriptors and calls it again.

	@params:
		task: The Task
		timeout: Inactivity timeout in seconds ( 0: none )
		quiet: Whether to skip showing output
		decor: ( prefix, color start, color end ) for displayed lines
		use_pty: Whether the command writes to a pty instead of pipes ( POSIX only )
	'''
	# whether the caller gave this command an environment ( rather than only the pty's pager defaults )
	explicit = task._env is not None or task._extra_env is not None
	# the pty's side until its file object has it
	master = None
	proc = pgid = None
	streams = []
	readers = []
	try:
		if use_pty:
			master, slave = _open_pty(len(decor[0]), task)
		if master is not None:
			try:
				proc, pgid = _spawn(task.command, slave, slave, _child_env(task, pager=True), explicit, task._pass_fds)
			finally:
				# only the command keeps the terminal side open, so the master sees EIO once it is gone
				os.close(slave)
			task._pty = True
			streams = [(io.open(master, 'rb'), task.stdout)]
			master = None
		else:
			proc, pgid = _spawn(task.command, subprocess.PIPE, subprocess.PIPE, _child_env(task), explicit, task._pass_fds)
			streams = [(proc.stdout, task.stdout), (proc.stderr, task.stderr)]
		# ( for kill_all() and the exit hook, which know no quiet and no task of their own: see _give_up_on and _killed_at_exit )
		proc._multicmd_quiet, proc._multicmd_task = quiet, task
		_register(proc, pgid)
		_starting.pop(task, None)
		if _cut_by_exit(task):
			# started as the exit hook began: it may have given up waiting for this one ( see _kill_running_at_exit )
			task.stop = True
		# started: a long-lived executor keeps its tasks, not the environments they were started with
		task._env = task._extra_env = None
		task.start_time = time.time()
		task._last_output = time.monotonic()
		readers = [_BareThread(_read_stream, (stream, target, task, decor, quiet)) for stream, target in streams]
		if hasattr(select, 'epoll'):
			_start_readers(task, proc, timeout, [(stream, reader) for (stream, _), reader in zip(streams, readers)])
		else:
			# ( a Mac and Windows have none, and gevent and eventlet take it out of a program they patch )
			for reader in readers:
				reader.start()
		reason = _watch(task, proc, timeout, streams)
	except BaseException:
		# ( it may never have started: the caller records why, 127, 126 or -1 )
		_starting.pop(task, None)
		if master is not None:
			os.close(master)
		if proc is not None:
			# a failure of multiCMD's as it started: a reader that cannot start, say. A reader closes its own stream
			for i, (stream, _) in enumerate(streams):
				if i >= len(readers) or not readers[i].ident:
					stream.close()
			_stop_command(proc, pgid, quiet)
			_join_all(readers, 1)
		raise
	if reason is None:
		# the command exited, but something it started may still hold its output open: keep reading, while a stop, the
		# inactivity timeout or kill_all() can still end it ( tracked as draining before it leaves the live registry )
		_draining[proc] = pgid
		_unregister(proc)
		task.returncode = proc.poll()
		reason = _drain(task, proc, readers, timeout, streams)
		pgid = _draining[proc]
	if reason is not None:
		# ( where the timeout's 'Timeout!' goes, see below )
		marker_at = len(task.stderr)
		_stop_command(proc, pgid, quiet)
	_draining.pop(proc, None)
	task.returncode = proc.poll()
	_join_all(readers, None if reason is None else 1)
	if reason == 'timeout':
		task.returncode = 124
		# put in once the readers are done, so a reader replacing its '\r' line never takes it; where the timeout found
		# the output, so what the command printed as it was stopped comes after it ( whole lines: an unfinished last
		# line, a prompt, is kept until its stream ends, and lands after it too ). A reader still alive ( something
		# that escaped the kill holds its stream open ) keeps writing to the list it had, which the task no longer holds
		if _any_alive(readers):
			task.stderr = list(task.stderr)
		task.stderr.insert(marker_at, 'Timeout!')
	elif task.returncode is None:
		# process been killed via sigkill or similar without a normal exit code
		if task.stderr and task.stderr[-1].strip().startswith('Ctrl C detected, Emergency Stop!'):
			task.returncode = 137
		else:
			task.returncode = -1
			task._error = True
	task.end_time = time.time()
	task._finalized = True

def __run_command(task,sem, timeout=60, quiet=False,dry_run=False,with_stdErr=False,decor=('', '', ''),use_pty=False):
	'''
	Run a command ( internal )

	@params:
		task: The Task object
		sem: The semaphore
		timeout: Inactivity timeout in seconds. The command is killed, with everything it
			started, once it has produced no output at all for this many seconds. 0 disables it.
		quiet: Whether to suppress output
		dry_run: Whether to only show the command instead of running it
		with_stdErr: Whether to return the standard error output
		decor: ( prefix, color start, color end ) for this command's displayed lines
		use_pty: Whether the command writes to a pty instead of pipes ( POSIX only )

	@returns:
		list[str]: The output of the command
	'''
	with sem:
		if _stops(task):
			# stopped before it started, or its call stops ( see _stops ): it stays unfinished ( return code None, task.stop
			# as it was: that is the caller's request ), like a skipped queued command
			task._env = task._extra_env = None
			return task.stdout + task.stderr if with_stdErr else task.stdout
		# whether it was stopped before it started, past the look above ( see _start )
		skipped = False
		# whether it could not start ( 127, 126, -1 ): its closing lines are written here ( one that ran had them in _start )
		failed = False
		try:
			# a start from here until its command is registered ( see _execute ) is one the exit hook waits for
			_starting[task] = None
			if _cut_by_exit(task):
				# never skipped silently: it fails, with that reason, as a command multiCMD cannot start does
				raise RuntimeError('not started: the interpreter is exiting')
			if dry_run:
				if not quiet:
					_display.message(_dry_run_line(task), task=task)
				return task.stdout + task.stderr if with_stdErr else task.stdout
			if not quiet:
				_display.message('Running command: ' + _quote_command(task.command), decor, task)
				_display.message('-' * 100, decor, task)
			if not _start(task, timeout, quiet, decor, use_pty):
				# stopped while its header was written or while it waited for descriptors: skipped as at the top, unfinished
				# ( not finalized below: an executor's join() reports it skipped, as it does a queued one ). So is one of mcmd's
				# whose header found the reader gone; in a program that imports multiCMD such a command runs, and stops if its
				# output keeps coming
				skipped = True
				return task.stdout + task.stderr if with_stdErr else task.stdout
		except Exception as e:
			# ( recorded, not shown, once the exit has begun: see below )
			failed = True
			hidden = quiet or _cut_by_exit(task)
			if isinstance(e, FileNotFoundError):
				_cannot_run(task, 127, 'Command path not found', e, hidden)
			elif isinstance(e, (PermissionError, _ExecRefused)):
				# _ExecRefused: the system refused to execute it ( ENOEXEC, E2BIG, ... ): 126 whichever way it was started, as a shell reports it
				_cannot_run(task, 126, 'Command cannot be executed', e, hidden)
			else:
				_fail_task(task, str(e), e, hidden)
		finally:
			_starting.pop(task, None)
			if not skipped:
				task._finalized = True
			# whatever happened, a long-lived executor keeps its tasks, not the environments they were given
			task._env = task._extra_env = None
		# no failure line, no closing line of dashes and no 'Process exited' line for a command that ends once the exit has
		# begun ( the one it cut or killed ): a daemon thread inside a write to stdout or stderr as the interpreter finalizes
		# is frozen holding the stream's lock, and the interpreter's own last flush then aborts the process. What the command
		# printed shows until the exit hook shuts the display ( which ends the last line when the exit cut a command short
		# or an interrupt landed in the hook: see _Display.shut_at_exit ), and its task records the same as ever. A command
		# that ran had its closing lines in _start, before it left _executing: here, one that could not start
		if failed:
			_closing_lines(task, quiet, decor)
		if with_stdErr:
			return task.stdout + task.stderr
		else:
			return task.stdout

def _write_error(text, end='\n'):
	'''
	Write a failure message or a warning to stderr ( internal ): one that cannot be written ( stderr closed, a broken pipe, a
	full disk ) is dropped, as the failure it is about is already recorded on the task and a dead stderr changes no exit status
	A stderr that is None ( closed at start ) drops it as well: print( file=None ) would write it to stdout
	'''
	if sys.stderr is None:
		return
	try:
		print(text, file=sys.stderr, end=end, flush=True)
	except Exception:
		pass

def _cannot_run(task, returncode, what, error, quiet=False):
	'''
	Record that a command could not be run ( internal ): not found ( 127 ) or not executable ( 126 ), with the
	error in stderr; what it is about is shown on stderr unless quiet, as every failure multiCMD reports.
	'''
	task.stderr.append(str(error))
	task.returncode = returncode
	if not quiet:
		_write_error(f'{what}: {task.command[0]}')

def _fail_task(task, message, error, quiet=False):
	'''
	Finalize a task multiCMD itself could not run ( internal ): return code -1 and _error ( not a SIGHUP death ),
	the message and error's traceback in stderr, end_time; then the message is shown on stderr unless quiet
	The failure is recorded before it is shown, so a message that cannot be shown changes nothing.
	@params:
		task: The Task
		message: What went wrong ( str )
		error: The exception that says so ( its traceback goes into stderr )
		quiet: Whether to skip showing the message
	'''
	lines = message.split('\n')
	task.stderr.extend(lines + ''.join(traceback.format_exception(type(error), error, error.__traceback__)).split('\n'))
	task.returncode = -1
	task._error = True
	task.end_time = time.time()
	task._env = task._extra_env = None
	task._finalized = True
	if not quiet:
		_write_error(f'Error running command: {task.command}\n' + '\n'.join(lines))

def _run_executor_task(task, permit, timeout, quiet, dry_run, decor=('', '', ''), use_pty=False):
	'''
	Run an AsyncExecutor command ( internal )
	An executor task has a thread only while it runs, so task.thread is set here, by the running thread ( and dropped by
	the executor once it has joined the thread, see _reap_done ).
	'''
	task.thread = threading.current_thread()
	__run_command(task, permit, timeout, quiet, dry_run, decor=decor, use_pty=use_pty)

def _split_command(command):
	'''
	Split a command line into arguments the way a POSIX shell would, quotes and backslashes included ( internal )
	@params:
		command: The command line ( str )
	@returns:
		list[str]: The arguments
	@raises:
		ValueError: The command line has an unbalanced quote
	'''
	try:
		return shlex.split(command)
	except ValueError as e:
		raise ValueError(f'cannot parse command {command!r}: {e}') from None

def _shell_argv(command):
	'''
	The argv that runs a command line through the system shell ( internal )
	@params:
		command: The command line, or arguments to quote and join ( str | list[str] )
	@returns:
		list[str]: /bin/sh -c ... on POSIX, %COMSPEC% /c ... on Windows
	'''
	if _IS_POSIX:
		if not isinstance(command, str):
			command = _quote_command(command)
		return ['/bin/sh', '-c', command]
	if not isinstance(command, str):
		# POSIX quoting means nothing to cmd.exe, and its own rules cannot be applied safely
		raise ValueError(f'shell mode on this system needs a command string, not an argument list ( a POSIX shell is required ): {command!r}')
	return [os.environ.get('COMSPEC', 'cmd.exe'), '/c', command]

# a case statement, from its head to an esac ( `echo in case of x; case ...`: from the second )
_CASE_RX = re.compile(r'(?<![\w$-])case\s(?:(?![\s;]case\s).)+?\sin\s.*?\besac\b', re.S)
# a {} straight inside $(( )), with what the template writes next to it ( 10#{}, 0x{}00, {}{} ), quotes of its own ( \" inside "`...`" ), and
# the first character of a $v or $( ) right behind
_IN_SUM_RX = re.compile(r'''([\w#]*)(\\?["']|)\{\}\2((?:[\w#]|\{\})*)(?=([$`]?))''')
# what the command of a line that is no number there does before its template begins: an error inside the template would end the
# innermost $( ) alone, and the rest would run on
_NO_NUMBER = 'printf "not a whole number, as {} inside \\$(( )) has to be: %s\\n" "$1" >&2; exit 2; '

def _whole_number(word, line):
	'''
	The whole number that a {} straight inside $(( )) makes with what is written next to it, as decimal digits ( internal )
	Read here, so that no shell reads the line itself: to a shell 08 is a bad octal number, x is 0, 10-20 is a sum, and dash has no 10#
	@params:
		word: The number as the template has it: mostly '{}', or with a base or digits ( '10#{}', '0x{}', '{}000'; '0{}' is octal, as in C ),
			and a last $ or ` where the shell writes on to it: to decimal digits, so that no other number can stand there
		line: The input line ( str )
	@returns:
		str | None: The number, None where the two make none. A blank before a sign ( total--3 is no sum to bash ), but no other: p[ 8]
			is not p[8] where p has names for keys, and ${v% 8} is not ${v%8}
	'''
	line = line.strip(' \t')
	number = re.fullmatch(r'(?:([0-9]+)#)?([+-]?[0-9a-zA-Z]+)', word.rstrip('$`').replace('{}', line))
	if not number or not line[-1:].isalnum():
		# ( the last: a line - is none, though {}000 makes -000 of it )
		return None
	base, digits = number.groups()
	try:
		base = int(base or (16 if 'x' in digits.lower() else 8 if word.startswith('0') else 10))
		# the sign stays as written, a + too: `100 +5` is a sum only with it
		sign = ' ' + digits[0] if digits[0] in '+-' else ''
		return None if word[-1] in '$`' and base != 10 else sign + str(abs(int(digits, base)))
	except ValueError:
		return None

def _shell_template(template):
	'''
	Turn a shell command template into a script that takes its input line as "$1" ( internal )
	Each {} is replaced to suit where it sits, so the line is one argument and never part of the script's own code:
	unquoted -> "$1", inside double quotes -> $1, inside single quotes -> '"$1"'. A $( ) and backticks have quotes
	of their own whatever they stand in, a ( ) and a case outside quotes too. ( What reads the argument as code still does: see README )
	Straight inside $(( )) it is left open, for the number that mcmd reads.
	A template without {} gets "$1" as its last argument.
	@params:
		template: The command template ( str )
	@returns:
		tuple[list[str], list[str]]: The script for /bin/sh -c, to run with the line as its first positional parameter, in the pieces
			between those numbers; and each number as the template has it ( see _whole_number ). Every $(( opens a sum here, as in dash
	'''
	if '{}' not in template:
		return [template + ' "$1"'], []
	out, words = [], []
	# the quotes {} sits in: None, "'", '"', or '((' inside $(( )), where the shell splits nothing and dash takes no quotes
	quote = None
	# what ends the innermost substitution or parenthesis, and the ( quote, end ) around each open one
	end, outer = None, []
	i = 0
	while i < len(template):
		in_sum = quote == '((' and _IN_SUM_RX.match(template, i)
		if in_sum:
			# ( behind ${v} or $( ) only the shell knows what begins it: with that last character no line makes a number )
			words.append(template[i - 1] * (template[i - 1] in '$})`') + in_sum.group(1) + '{}' + in_sum.group(3) + in_sum.group(4))
			# a NUL, which no argument can hold, for the number
			out.append('\0')
			i = in_sum.end()
			continue
		if template.startswith('{}', i):
			out.append({None: '"$1"', "'": '\'"$1"\''}.get(quote, '$1'))
			i += 2
			continue
		char = template[i]
		if quote != "'":
			if char == '\\' and i + 1 < len(template):
				if quote != '((' and template[i + 1] == '"' and any(inside[1] == '`' and around[0] == '"' for around, inside in zip(outer, outer[1:] + [(quote, end)])):
					# anywhere inside "`...`" the shell takes \" for a quote
					quote = None if quote == '"' else '"'
				out.append(template[i:i + 2])
				i += 2
				continue
			if template.startswith('$((', i):
				outer += [(quote, end), ('((', ')')]
				quote, end = '((', ')'
				out.append('$((')
				i += 3
				continue
			if quote is None and _CASE_RX.match(template, i):
				# to its esac: until then a ) ends a pattern, not what the case stands in
				outer.append((quote, end))
				end = 'esac'
			elif char == end and quote in (None, '((') or quote is None and end == 'esac' and template.startswith(end, i):
				quote, end = outer.pop()
			elif char == '`' or char == '(' and (quote != '"' or out and out[-1] == '$'):
				outer.append((quote, end))
				quote, end = '((' if quote == '((' and char == '(' and out[-1] != '$' else None, '`' if char == '`' else ')'
			elif quote is None and char in '\'"':
				quote = char
			elif char == quote:
				quote = None
		elif char == quote:
			quote = None
		out.append(char)
		i += 1
	return ''.join(out).split('\0'), words

@functools.lru_cache(None)
def _refusals_count(sudo):
	'''
	Whether this sudo is 1.9.9, which counts each refused `sudo -n` as a failed login ( internal ): no signal goes through it. Asked
	with `sudo -V`, which signs nobody in, once for a program ( 3 to 5 ms; it follows `sudo -v`, so a sudo that hangs has hung there )
	'''
	try:
		# ( 1.9.9 anywhere in the first line: a translation can put the number first )
		return b'1.9.9' in subprocess.run([sudo, '-V'], stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL).stdout.split(b'\n')[0]
	except OSError:
		# ( no answer: a stop then sends nothing through it, as up to 1.86 )
		return True

def _build_tasks(commands, parse=False, use_sudo=..., shell=False, env=None, extra_env=None, pass_fds=(), dry_run=False):
	'''
	Format commands into Tasks, prefixing sudo when requested and available ( internal )
	env / extra_env / pass_fds ( validated here, before anything runs ) are copied onto every Task. Once they are, sudo -v
	runs here, unless dry_run ( see _sudo ), and the first time sudo -V ( see _refusals_count )

	@returns:
		list[Task]: The tasks
	'''
	global USE_SUDO
	global SUDO_PATH
	if use_sudo is ...:
		use_sudo = USE_SUDO
	# Guard against requesting sudo when it is not available. Without this,
	# prepending a None SUDO_PATH would crash subprocess.Popen with a TypeError.
	if use_sudo and not SUDO_PATH:
		_write_error("sudo not found in PATH, cannot use sudo. ignoring it...")
		use_sudo = False
	# split the commands in commands if it is a string
	# one set of range variables per batch: shared by its commands, never by the next call
	variables = {}
	formatedCommands = []
	for command in commands:
		formatedCommands.extend(__format_command(command,expand=parse,shell=shell,variables=variables))
	env = _check_env(env, 'env', drop_empty=True)
	extra_env = _check_env(extra_env, 'extra_env', allow_none=True)
	pass_fds = _check_pass_fds(pass_fds)
	if use_sudo:
		sudo = _sudo(dry_run)
		formatedCommands = [sudo + command for command in formatedCommands]
	# whether sudo is to send a signal of ours that does not reach a command ( see _send ): none through sudo 1.9.9. A dry run starts
	# nothing, so it asks nothing
	through_sudo = use_sudo and _IS_POSIX and not dry_run and not _refusals_count(SUDO_PATH)
	# one snapshot shared by every task of the call
	tasks = [Task(command) for command in formatedCommands]
	# a call the main thread makes once the exit hook has begun ( from an atexit handler: see _cut_by_exit )
	at_exit = _exiting and threading.current_thread() is threading.main_thread()
	# the call stops as one once the output of a shown command of it keeps coming into a stdout nobody reads ( see _Display )
	unread = []
	for task in tasks:
		task._env = env
		task._extra_env = extra_env
		task._pass_fds = pass_fds
		task._at_exit = at_exit
		task._unread = unread
		if through_sudo:
			task._under_sudo = True
	return tasks

def _terminal():
	'''
	Where this process stands with its controlling terminal ( internal ): None with none ( /dev/tty does not open: cron,
	ssh without -t, a session of its own; and off POSIX ), True in its foreground process group, False in a background
	one ( a job started with &, a program run by another multiCMD ), or when the terminal cannot say ( False: sudo could
	still stop on it )
	'''
	if not _IS_POSIX:
		return None
	try:
		fd = os.open('/dev/tty', os.O_RDWR | os.O_NOCTTY)
	except OSError:
		return None
	try:
		return os.tcgetpgrp(fd) == os.getpgrp()
	except OSError:
		return False
	finally:
		os.close(fd)

def _sudo(dry_run):
	'''
	The sudo a call's commands run under, decided once, after sudo -v ( none in a dry run ) ( internal )
	A command has a process group of its own, never the terminal's foreground, where a sudo that asks for a password stops
	for good, or with SIGTTIN ignored ( as mcmd ignores it ) loops: so with a terminal it runs as sudo -n, on what sudo -v
	left remembered. With no terminal plain sudo cannot stop, and can sign in with no person ( an askpass helper, PAM with
	no question: an ssh agent, Kerberos ), which -n would refuse; but each of its refusals is a failed login to pam_faillock.
	So there sudo -v decides: where it fails, sudo found no way to sign in without a person ( it asks the same PAM and
	askpass helper as for a command ), and the commands run as sudo -n, which still runs what a NOPASSWD rule allows and
	counts no failed login on sudo 1.8.23, 1.9.5 or 1.9.16 ( sudo 1.9.9 runs PAM for -n, and counts each ).
	Off POSIX ( Windows' own sudo takes neither -v nor -n ) it is plain sudo, and no sudo -v runs.
	'''
	if not _IS_POSIX:
		return [SUDO_PATH]
	where = _terminal()
	signed_in = dry_run or _validate_sudo(where)
	return [SUDO_PATH] if where is None and signed_in else [SUDO_PATH, '-n']

def _validate_sudo(where):
	'''
	Run sudo -v before sudo commands, `where` being _terminal()'s answer; whether it signed in ( exits 0 ) ( internal )
	In the terminal's foreground sudo can ask for a password, and what it then remembers for the terminal is what the
	commands ( sudo -n, in process groups of their own, same session ) run on. In a background process group it could only
	stop ( or loop, with SIGTTIN ignored ), so there it runs as sudo -n -v, which asks nothing, and its refusal ( stderr )
	goes nowhere: written to the terminal from a background group under `stty tostop` it stops the whole group ( SIGTTOU )
	until someone brings it to the foreground, and this call waits. Each command reports its own refusal on its own pipes.
	With no terminal it runs as it always has ( it fails, asks an askpass helper, or signs in with no question ).
	'''
	try:
		if where is False:
			return subprocess.run([SUDO_PATH, '-n', '-v'], stderr=subprocess.DEVNULL).returncode == 0
		return subprocess.run([SUDO_PATH, '-v']).returncode == 0
	except OSError as e:
		_write_error(f'sudo validation failed: {e}')
		return False

def __format_command(command,expand = False,shell = False,variables = None):
	'''
	Format a command

	@params:
		command: The command to format
		expand: Whether to expand ranges
		shell: Whether to run the command through the system shell
		variables: The range variables shared with the other commands of the batch

	@returns:
		list[list[str]]: The formatted commands sequence
	'''
	if variables is None:
		variables = {}
	if isinstance(command,str):
		if expand:
			commands = _expand_ranges_fast(command, variables)
		else:
			commands = [command]
		if shell:
			return [_shell_argv(command) for command in commands]
		return [_split_command(command) for command in commands]
	# elif it is a iterable
	elif hasattr(command,'__iter__'):
		sanitized_command = []
		for field in command:
			sanitized_command.append(os.fsdecode(field) if isinstance(field, (str, bytes, os.PathLike)) else str(field))
		if not expand:
			commands = [sanitized_command]
		else:
			sanitized_expanded_command = [_expand_ranges_fast(field, variables) for field in sanitized_command]
			# now the command had been expanded to list of list of fields with each field expanded to all possible options
			# we need to generate all possible combinations of the fields
			# we will use the cartesian product to do this
			commands = [list(command) for command in itertools.product(*sanitized_expanded_command)]
		if shell:
			return [_shell_argv(command) for command in commands]
		return commands
	else:
		return __format_command(str(command),expand=expand,shell=shell,variables=variables)

#%% core funcitons
def ping(hosts,timeout=1,max_threads=0,quiet=True,dry_run=False,with_stdErr=False,
				return_code_only=False,return_object=False,wait_for_return=True,return_true_false=True):
	'''
	Ping multiple hosts

	@params:
		hosts: The hosts to ping
		timeout: The timeout for the command
		max_threads: The most pings that run at once ( 0: all of them, as far as the open-file limit lets them; see run_commands )
		quiet: Whether to suppress output
		dry_run: Whether to simulate running the command
		with_stdErr: Whether to append the standard error output to the standard output
		return_code_only: Whether to return only the return code
		return_object: Whether to return the Task object
		wait_for_return: Whether to wait for the return of the command

	@returns:
		bool | None | int | list[str] | Task: Whether the host answered ( None: not known, a dry run or a call that does not wait ),
			or with return_true_false=False the output of the command
	'''
	# Windows ping counts with -n
	count = '-c' if _IS_POSIX else '-n'
	single_host = False
	if isinstance(hosts,str):
		commands = [f'ping {count} 1 {hosts}']
		single_host = True
	else:
		commands = [f'ping {count} 1 {host}' for host in hosts]
	if return_true_false:
		return_code_only = True
	results = run_commands(commands, timeout=timeout, max_threads=max_threads, quiet=quiet,
						dry_run=dry_run, with_stdErr=with_stdErr, return_code_only=return_code_only, 
						return_object=return_object,wait_for_return=wait_for_return)
	if return_true_false:
		# None, not known, stays None: a dry run, or a call that does not wait
		answers = [None if result is None else not result for result in results]
		return answers[0] if single_host else answers
	else:
		if single_host:
			return results[0]
		else:
			return results

def _stop_tasks(tasks):
	'''Ask every task's command to stop: running ones are killed, ones not started yet are skipped ( internal )'''
	# all of them in one C call ( Task.stop's own place, the object's dict ), as in _end_call_at_exit: a second Ctrl-C right after
	# the first lands before it or after it, never with some of them told and the rest not
	list(map(operator.setitem, map(vars, tasks), itertools.repeat('stop'), itertools.repeat(True)))
	for task in tasks:
		# ( wakes its wait, which would otherwise look at its next step )
		task.stop = True

def _run_pool(tasks, decors, sem, timeout, quiet, dry_run, max_threads, use_pty=False):
	'''
	Run tasks on at most max_threads worker threads and wait for all of them ( internal )
	Each worker takes the next task in order, so at most max_threads commands ( and their two
	output readers each ) exist at any time, however many tasks there are. A worker that cannot start leaves its
	share to the others ( said on stderr unless quiet ); without any, every task fails.
	'''
	if not tasks:
		return
	pending = iter(list(zip(tasks, decors)))
	lock = threading.Lock()
	def worker():
		while True:
			with lock:
				try:
					task, decor = next(pending)
				except StopIteration:
					return
			task.thread = threading.current_thread()
			try:
				__run_command(task, sem, timeout, quiet, dry_run, decor=decor, use_pty=use_pty)
			finally:
				# the worker goes on to other tasks: this one is not alive with it, and keeps no Thread object
				task.thread = None
	_run_workers([_Thread(worker) for _ in range(min(max_threads, len(tasks)))], tasks, quiet)

def _run_serial(tasks, decors, sem, timeout, quiet, use_pty):
	'''
	Run tasks one at a time ( internal ): on the main thread each on a thread of its own while the caller only waits, as it does
	for a pool. Python runs a signal's handler on the main thread only, so no Ctrl-C lands inside Popen, a lock, a semaphore or a
	finalizer of a run: it lands in the wait, which stops the command and is raised on, and the commands after it never start ( their
	tasks, never returned, need no mark ). A thread for each command, not one for the call: the next command starts only once the
	main thread is back from a signal's handler, so one that calls kill_all() and exits starts nothing more. On any other thread,
	where no handler runs, the commands run right there: another thread would guard nothing, and on a busy host it waits for a CPU
	as long as a short command takes
	'''
	main = _thread.get_ident() == threading.main_thread().ident
	raised = []
	def run(task, decor):
		try:
			__run_command(task, sem, timeout, quiet, False, decor=decor, use_pty=use_pty)
		except BaseException as e:
			# ( what the caller's sem raised )
			raised.append(e)
	for task, decor in zip(tasks, decors):
		if task._unread or _reader_quit():
			# the call stops ( see _Display ), and run_commands raises. ( Asked before each start: mcmd's wait asks its pipe only
			# once a command has run for 0.1 s )
			return
		if main:
			_run_workers([_BareThread(run, (task, decor))], [task], quiet)
		else:
			run(task, decor)
		if raised:
			raise raised[0]

def _run_workers(workers, tasks, quiet):
	'''
	Start the threads that run tasks and wait for them ( internal ): a pool's, or a serial run's one. On a Ctrl-C ( or
	anything raised meanwhile ) every task is stopped: running commands are killed, the rest never
	start, and the workers get up to 5 s to finish ( a second Ctrl-C ends that wait ). A stdout nobody reads stops them the
	same way, with nothing raised here ( see _Display; run_commands raises once the workers are done ).
	'''
	# the stop handler's try holds one call, which holds the starts and the waits, as in AsyncExecutor.wait()
	try:
		return _start_and_join(workers, tasks, quiet)
	except BaseException:
		# a Ctrl-C ( or anything else ) while the workers start or run: the commands not started yet never will
		_stop_tasks(tasks)
		_join_all(workers, 5)
		raise

def _start_and_join(workers, tasks, quiet):
	'''
	Start workers and wait for them ( internal; _run_workers's one call under its stop handler ): its loops are here, not
	under that try, where from Python 3.12 a loop's way back can lie outside the handler ( measured here; see also CPython issue 139622 )
	'''
	running, error, failed_last = [], None, False
	for thread in workers:
		try:
			thread.start()
		except _CANNOT_START as e:
			if thread.ident:
				# it runs: what a signal handler raised while the main thread waited for its start ( see _Thread.start )
				# is an interrupt, not a thread that cannot start
				raise
			# one failed start may be passing ( EAGAIN ): the next worker is tried; two in a row end the starts, as
			# the next would most likely fail the same way
			error = e
			if failed_last:
				break
			failed_last = True
		else:
			running.append(thread)
			failed_last = False
	if not running:
		for task in tasks:
			_fail_task(task, f'cannot start a thread to run it: {error}', error, quiet)
		return
	if error is not None and not quiet:
		# commands that must run at the same time may then wait on each other for good: say so
		_write_error(f'multiCMD: started {len(running)} of {len(workers)} threads: {error}')
	began, main = time.monotonic(), _thread.get_ident() == threading.main_thread().ident
	for thread in running:
		while thread.is_alive():
			step = _call_step(time.monotonic() - began, main)
			thread.done.wait(step, step)
			# mcmd: the main thread asks the pipe poll here ( a reader that quit while the commands print nothing ); each
			# worker stops its own command and skips its starts on what the poll or a write found ( _stops )
			_reader_quit()
		_join(thread, 0.1)

def _call_step(age, main):
	'''
	How long a call's own thread, age seconds into its wait, waits before it looks again ( internal ). Its commands' end wakes it, and
	on Linux a signal does: what a step finds on the main thread is _thread.interrupt_main(), so it grows as _watch's do, a 600th of
	the age, to 1 s ( _START_WAIT's bound ). mcmd asks its stdout's pipe each 0.1 s, and macOS and Windows run a signal's handler only
	once the wait is over. Another thread has nothing to look for
	'''
	if not main:
		return 1
	if _display.watch is not None or not sys.platform.startswith('linux'):
		return _WATCH_STEP
	return min(max(_WATCH_STEP, age / _WATCH_SHARE), 1)

def _end_call_at_exit(tasks):
	'''
	The end of a call the main thread made and waited in once the exit had begun, from an atexit handler after the hook
	( internal, see run_commands ): its commands are from before now, as those the hook found ( Task._at_exit cleared ), and
	the display is shut for them the same way ( _Display.shut_at_exit ). A reader or a worker that a stop or an interrupt gave
	up on shows nothing more, and, unless a write stuck on a stdout nobody reads kept the lock from this thread for
	_EXIT_START_WAIT ( not waited for longer, as at the hook ), is not inside a write to stdout as the interpreter finalizes.
	The line is left as it is: the call's commands ended, or a Ctrl-C stopped them and its caller writes on ( a traceback )
	'''
	# ( in C, one map over the tasks: no interrupt lands between two of them, as in _Thread.start )
	list(map(setattr, tasks, itertools.repeat('_at_exit'), itertools.repeat(False)))
	_display.shut_at_exit(False)

def run_command(command, timeout=0,max_threads=1,quiet=False,dry_run=False,with_stdErr=False,
				return_code_only=False,return_object=False,wait_for_return=True, sem = None, 
				use_sudo = ..., raise_error = False, prefix = False, color = None, pty = False, shell = False,
				env = None, extra_env = None, pass_fds = ()):
	'''
	Run a command

	A Ctrl-C ( or a signal handler's exception ) while it waits stops the command and is raised on once it is dead ( 5 s at
	most; a second one ends that wait ).

	@params:
		command: The command to run
		timeout: Inactivity timeout in seconds. A command is killed, with everything it started,
			once it has produced no output at all for this many seconds. It is not a limit on
			the total runtime. Use 0 (the default) to disable it.
		max_threads: The maximum number of threads to use
		quiet: Whether to suppress output
		dry_run: Whether to simulate running the command
		with_stdErr: Whether to append the standard error output to the standard output
		return_code_only: Whether to return only the return code
		return_object: Whether to return the Task object
		wait_for_return: Whether to wait for the return of the command
		sem: The semaphore to use for threading
		use_sudo: Whether to use sudo for commands. On a terminal each runs as sudo -n, so one that sudo would ask a password
			for fails at once ( 'sudo: a password is required' ); sudo -v asks for it first, in the terminal's foreground only.
			With no terminal each runs as plain sudo where sudo -v signed in, as sudo -n where it failed ( off POSIX: plain sudo, no sudo -v )
		raise_error: Whether to raise an error if the command fails
		prefix: Whether to prefix output lines with [#] when commands run at once ( never for one command )
		color: Whether to color output lines ( None: when commands run at once on a terminal without NO_COLOR )
		pty: Whether the command writes to a pseudo-terminal, so it prints live ( POSIX only; stderr is merged into stdout )
		shell: Whether to run the command through the system shell ( /bin/sh -c ), so pipes, ;, > and globs work
		env: The whole environment of the command ( the commands ), replacing the one inherited from this process, as subprocess's env ( Mapping[str, str] | None: inherit it )
		extra_env: Variables added to the environment, or overriding it ( Mapping[str, str | None] | None ); a None value removes the variable.
			Applied on top of env when both are given ( empty: nothing ). Per call and per command: it never changes os.environ nor reaches other commands.
			The inherited environment is os.environ when the command starts ( not variables set behind its back with os.putenv or C setenv ); an inherited variable with an empty name ( a corrupt os.environ entry ) is left out of the environment of a command given env / extra_env, and out of an env copied from os.environ ( `env=dict(os.environ)` ); a command given neither, with or without pty, inherits it as before. An empty name in extra_env is a ValueError.
			Names and values are str, on POSIX bytes and os.PathLike too; on POSIX the command is looked up in the PATH of the environment it gets ( Windows searches the calling process's PATH )
			sudo resets the environment by default ( env_reset ), so with use_sudo the variables may not reach the command
		pass_fds: Descriptors the command inherits, at the same numbers, as subprocess's pass_fds ( POSIX only ): an int, an object
			with fileno(), or an iterable of either ( empty: none, and every descriptor past 2 is closed in the command, as before ).
			Checked before anything runs: a negative, bool or closed one is a ValueError, and so are 0 to 2 ( the command's own stdin,
			stdout and stderr ) and any off POSIX.
			multiCMD neither closes nor duplicates them: keep them open until the command has started ( with wait_for_return=False,
			until its task's start_time is set ). With use_sudo, sudo closes descriptors past 2 unless its policy lets the caller
			keep them ( sudo -C, closefrom_override ); with shell=True the shell inherits them too. dry_run shows the command as it is.
			Example: run_command(['cp', src, '/dev/fd/%d' % fd], pass_fds=(fd,)) lets cp write a file this process holds open

	@returns:
		None | int | list[str] | Task: The output of the command
	'''
	return run_commands(commands=[command], timeout=timeout, max_threads=max_threads, quiet=quiet, 
					 dry_run=dry_run, with_stdErr=with_stdErr, return_code_only=return_code_only, 
					 return_object=return_object,parse=False,wait_for_return=wait_for_return,sem=sem,
					 use_sudo=use_sudo, raise_error=raise_error, prefix=prefix, color=color, pty=pty, shell=shell, env=env, extra_env=extra_env,
					 pass_fds=pass_fds)[0]

def run_commands(commands, timeout=0,max_threads=1,quiet=False,dry_run=False,with_stdErr=False,
				 return_code_only=False,return_object=False, parse = False, wait_for_return = True, 
				 sem : threading.Semaphore = None, use_sudo=..., raise_error = False, prefix = False, color = None, pty = False, shell = False,
				 env = None, extra_env = None, pass_fds = ()):
	'''
	Run multiple commands in parallel

	A shown command ( not quiet ) whose output keeps coming once the reader of sys.stdout is gone stops its call: its commands are
	stopped, the queued ones skipped, and the call raises BrokenPipeError when it waits. The rule and the rest: see _Display.

	@params:
		commands: A list of commands to run ( list[str] | list[list[str]] )
		timeout: Inactivity timeout in seconds. A command is killed, with everything it started,
			once it has produced no output at all for this many seconds. It is not a limit on
			the total runtime. Use 0 (the default) to disable it.
		max_threads: The maximum number of commands to run at once ( int; 0 or less, or inf: all of them, as far as the open-file
			limit lets them ). One that is not a whole number ( 1.5, None, a string ) is a TypeError, before anything runs, as for
			AsyncExecutor ( 2.0 counts as 2 ). A start that finds no descriptor free waits until another command of multiCMD's
			gives some back, and fails ( -1 ) only when none is starting, running or being read ( or at once, as in 1.80, on
				glibc where libgcc_s.so.1 could not be loaded when multiCMD was imported: see the top of the module )
		quiet: Whether to suppress output
		dry_run: Whether to simulate running the commands
		with_stdErr: Whether to append the standard error output to the standard output
		return_code_only: Whether to return only the return code
		return_object: Whether to return the Task object
		parse: Whether to parse ranged input
		wait_for_return: Whether to wait for the return of the commands
		sem: The semaphore to use for threading ( with wait_for_return=False the semaphore alone limits the commands: max_threads is not applied )
		use_sudo: Whether to use sudo for commands. On a terminal each runs as sudo -n, so one that sudo would ask a password
			for fails at once ( 'sudo: a password is required' ); sudo -v asks for it first, in the terminal's foreground only.
			With no terminal each runs as plain sudo where sudo -v signed in, as sudo -n where it failed ( off POSIX: plain sudo, no sudo -v )
		raise_error: Whether to raise an error if the command fails
		prefix: Whether to prefix output lines with [#], the command's 1-based position, when commands run at once
		color: Whether to color output lines per command ( None: when commands run at once on a terminal without NO_COLOR )
		pty: Whether the command writes to a pseudo-terminal, so it prints live ( POSIX only; stderr is merged into stdout )
		shell: Whether to run each command through the system shell ( /bin/sh -c ), so pipes, ;, > and globs work
		env: The whole environment of each command, replacing the one inherited from this process, as subprocess's env ( Mapping[str, str] | None: inherit it )
		extra_env: Variables added to the environment, or overriding it ( Mapping[str, str | None] | None ); a None value removes the variable.
			Applied on top of env when both are given ( empty: nothing ). Per call and per command: it never changes os.environ nor reaches other commands.
			The inherited environment is os.environ when the command starts ( not variables set behind its back with os.putenv or C setenv ); an inherited variable with an empty name ( a corrupt os.environ entry ) is left out of the environment of a command given env / extra_env, and out of an env copied from os.environ ( `env=dict(os.environ)` ); a command given neither, with or without pty, inherits it as before. An empty name in extra_env is a ValueError.
			Names and values are str, on POSIX bytes and os.PathLike too; on POSIX the command is looked up in the PATH of the environment it gets ( Windows searches the calling process's PATH )
			sudo resets the environment by default ( env_reset ), so with use_sudo the variables may not reach the command
		pass_fds: Descriptors the command inherits, at the same numbers, as subprocess's pass_fds ( POSIX only ): an int, an object
			with fileno(), or an iterable of either ( empty: none, and every descriptor past 2 is closed in the command, as before ).
			Checked before anything runs: a negative, bool or closed one is a ValueError, and so are 0 to 2 ( the command's own stdin,
			stdout and stderr ) and any off POSIX.
			multiCMD neither closes nor duplicates them: keep them open until the command has started ( with wait_for_return=False,
			until its task's start_time is set ). With use_sudo, sudo closes descriptors past 2 unless its policy lets the caller
			keep them ( sudo -C, closefrom_override ); with shell=True the shell inherits them too. dry_run shows the command as it is.
			Example: run_command(['cp', src, '/dev/fd/%d' % fd], pass_fds=(fd,)) lets cp write a file this process holds open

	@returns:
		list: The output of the commands ( list[None] | list[int] | list[list[str]] | list[Task] | None )
	'''
	# initialize the tasks
	# a call refused for its max_threads ( not a whole number, as AsyncExecutor reads it ) runs no sudo -v, so it is read
	# before _build_tasks
	max_threads = _limit(max_threads)
	# ( None, subprocess's word for no timeout, is 0; what is no number is refused here too )
	timeout = float(timeout or 0)
	tasks = _build_tasks(commands, parse=parse, use_sudo=use_sudo, shell=shell, env=env, extra_env=extra_env, pass_fds=pass_fds,
		dry_run=dry_run)
	# run the tasks with max_threads. if max_threads is 0 ( no limit ), use the number of commands
	if not max_threads:
		max_threads = len(tasks)
	# concurrent runs get [#] prefixes ( when asked ) and colors ( on a terminal )
	concurrent = len(tasks) > 1 and max_threads != 1
	use_color = _resolve_color(color, concurrent)
	width = len(str(len(tasks)))
	decors = [_decor(index, width, prefix and concurrent, use_color) for index in range(1, len(tasks) + 1)]
	use_pty = _resolve_pty(pty)
	if not sem:
		sem = threading.Semaphore(max_threads)  # Limit concurrent sessions
	if dry_run:
		# nothing runs: show each command once, quoted so it can be pasted into a shell
		for task in tasks:
			if not quiet and not task._unread:
				_display.message(_dry_run_line(task), task=task)
				if _display.closed:
					# its lines are the call's output: nobody reads them, so it shows no more and raises below
					task._unread.append(True)
			# nothing runs: the returned tasks do not keep their environments
			task._env = task._extra_env = None
	elif not wait_for_return:
		_reap_done(__running_threads)
		# a call the main thread makes once the exit has begun ( from an atexit handler after the hook ) and does not wait in
		# runs quiet: nothing would end its threads' writes before the interpreter finalizes ( see _Display.shut_at_exit )
		threads = [_Thread(__run_command, (task,sem,timeout,quiet or task._at_exit,False,False,decor,use_pty), task) for task, decor in zip(tasks, decors)]
		try:
			for thread in threads:
				thread.task.thread = thread
			# the whole batch is tracked before any starts, in one dict operation
			__running_threads.update(dict.fromkeys(threads))
			for thread in threads:
				try:
					thread.start()
				except _CANNOT_START as e:
					if thread._started.is_set():
						# it runs: an interrupt, not a thread that cannot start ( see _start_and_join )
						raise
					# that command fails, the others run; its task keeps the thread ( task.thread.join() returns at once )
					__running_threads.pop(thread, None)
					_fail_task(thread.task, f'cannot start its thread: {e}', e, quiet)
		except BaseException:
			# a Ctrl-C while they start: the commands not started yet never will ( skipped, and untracked: they never
			# finish ), the others are stopped and get up to 5 s ( a second Ctrl-C ends that wait )
			_stop_tasks(tasks)
			for thread in threads:
				if not thread._started.is_set():
					__running_threads.pop(thread, None)
					thread.task._env = thread.task._extra_env = None
			_join_all(threads, 5)
			raise
	else:
		if not quiet and not _display.lock.locked():
			# a signal handler's call can come as the main thread waits in a write of its own to a stdout that takes nothing. No other
			# thread writes there before that write goes on, which waits for this call: its commands run quiet. ( Not asked while a
			# reader of ours writes: a flush would wait behind it, deaf to a Ctrl-C )
			try:
				sys.stdout.flush()
			except Exception as e:
				# the code of each signal's handler: a function or method, a functools.partial, an object with a __call__
				handlers = [getattr(part, '__code__', None) for handler in map(signal.getsignal, range(1, signal.NSIG)) if callable(handler)
					for part in (handler, getattr(handler, 'func', None), type(handler).__call__)]
				if 'reentrant call' in str(e):
					# ( RuntimeError: 'reentrant call inside <_io.BufferedWriter ...>' )
					quiet = True
				elif any(frame.f_code in handlers for frame, _ in traceback.walk_tb(e.__traceback__)):
					# a signal's handler raised it into the wait for stdout. What stdout raises itself the display meets and tells
					raise
		# one call under the try ( from Python 3.12 a loop's way back directly under a try can lie outside it )
		try:
			if max_threads > 1:
				_run_pool(tasks, decors, sem, timeout, quiet, False, max_threads, use_pty)
			else:
				_run_serial(tasks, decors, sem, timeout, quiet, use_pty)
		finally:
			if tasks and tasks[0]._at_exit:
				_end_call_at_exit(tasks)
	if wait_for_return and ((tasks and tasks[0]._unread) or _reader_quit()):
		# its commands were stopped or skipped, or had finished ( see _Display )
		raise BrokenPipeError(errno.EPIPE, 'the reader of stdout quit')
	# return the only the output for the tasks
	if raise_error:
		# dry-run and still-running commands have no return code yet: they did not fail
		failed = [task for task in tasks if task.returncode not in (0, None)]
		if failed:
			raise CommandError(failed, total=len(tasks))
	if return_code_only:
		return [task.returncode for task in tasks]
	elif return_object:
		return tasks
	elif with_stdErr:
		return [task.stdout + task.stderr for task in tasks]
	else:
		return [task.stdout for task in tasks]

def join_threads(threads=...,timeout=None):
	'''
	Join threads

	A Ctrl-C ( or whatever a signal handler raises, as a SIGTERM handler's sys.exit() ) while it waits stops the
	commands of the multiCMD threads ( they run in process groups of their own, so the terminal's Ctrl-C did not
	reach them ): with no list given, those of the fire-and-forget threads tracked when the interrupt lands; with a
	list, only those threads'. The ones still queued are skipped, it waits up to 5 s in all for them ( a second
	Ctrl-C ends that wait at once ) and re-raises, as a waiting run_commands() does. A plain Thread never started
	is a RuntimeError, as for Thread.join(); one run_commands() could not start returns at once.

	@params:
		threads: The threads to join ( default: every fire-and-forget thread still running )
		timeout: The longest to wait for each thread, in seconds ( None: until it ends )

	@returns:
		None
	'''
	if threads is not ...:
		# the caller's error is told before the wait, whose every exception is taken for an interrupt
		threads = list(threads)
		_check_started(threads)
	# the stop handler's try holds one call, which holds the rest ( the copy of the running threads, the joins, the reap ), as in
	# AsyncExecutor.wait(). Only the lines above and the return come outside it: a Ctrl-C there leaves what one landing just
	# before or just after the call would
	try:
		return _join_tracked(threads, timeout)
	except BaseException:
		if threads is ...:
			# the threads tracked now ( the body's copy is its own )
			threads = list(__running_threads.copy())
		ours = [thread for thread in threads if isinstance(thread, _Thread) and thread.task is not None]
		_stop_tasks([thread.task for thread in ours])
		_join_all(ours, 5)
		raise

def _join_tracked(threads, timeout):
	'''join_threads() once its arguments are read, with no stop handler of its own ( internal ): the copy, the joins, the reap'''
	if threads is ...:
		# every tracked thread, the finished ones too ( they join at once ); the reap after the joins forgets the finished ones
		threads = list(__running_threads.copy())
	for thread in threads:
		_join(thread, timeout)
	_reap_done(__running_threads)

_EXIT_STATUS_HELP = '''exit status:
  0      every command succeeded, or --dry-run
  N      one command: its own exit code ( killed by signal S: 128+S )
  N      several commands: how many failed, capped at 101
  2      usage error
  130    interrupted with Ctrl-C ( 128+S after SIGTERM / SIGHUP / SIGQUIT )
  141    stdout closed ( `mcmd ... | head` ): commands stopped, ended by SIGPIPE ( 1 on Windows )'''

def _exit_status(tasks):
	'''
	The CLI exit status for finished tasks ( internal )
	One command: its own return code ( killed by signal N: 128+N ). Several: how many failed, capped at 101.
	'''
	if len(tasks) == 1:
		returncode = tasks[0].returncode
		if returncode is None or tasks[0]._error:
			return 1
		return 128 - returncode if returncode < 0 else returncode
	return min(sum(1 for task in tasks if task.returncode not in (0, None)), 101)

def _install_cli_signal_handlers():
	'''
	Make SIGTERM / SIGHUP / SIGQUIT ( Ctrl-\\ ) stop the commands too, and terminal reads fail in every command ( internal )
	The commands run in process groups of their own, so signals sent to mcmd's group ( e.g. by
	`timeout`, or a closed terminal ) would not reach them. A signal mcmd was started with
	ignored stays ignored: `nohup mcmd ...` must keep its commands running when the session ends.
	SIGCHLD goes back to its default: where the program that started mcmd ignores it, the kernel reaps the commands itself, their
	exit status is lost, and each counts as one that succeeded ( a program that imports multiCMD sees to that itself ).
	SIGTTIN / SIGTTOU are ignored, which every command inherits through exec and through any
	shell ( dash clears the blocked mask _spawn sets ), so a command that reads the terminal from
	its background group fails at once instead of hanging.
	SIGPIPE stays ignored, as Python leaves it, and no handler of ours raises for it: the main thread would raise wherever it is,
	and a raise Python drops ( in a __del__ ) loses the stop ( the waits ask a flag instead: see _reader_quit ).
	'''
	def handler(signum, frame):
		# from here on no queued command starts ( _cut_by_exit ): a pool's workers go on to the next one as kill_all() ends theirs
		global _exiting
		_exiting = True
		kill_all(signum)
		_leave_a_stuck_stdout(128 + signum)
		# ( as the exit hook does for what it cuts: the last line ends )
		_display.shut_at_exit(True)
		sys.exit(128 + signum)
	if hasattr(signal, 'SIGCHLD'):
		signal.signal(signal.SIGCHLD, signal.SIG_DFL)
	for name in ('SIGTERM', 'SIGHUP', 'SIGQUIT'):
		signum = getattr(signal, name, None)
		if signum is not None and signal.getsignal(signum) != signal.SIG_IGN:
			signal.signal(signum, handler)
	for signum in _TTY_SIGNALS:
		signal.signal(signum, signal.SIG_IGN)

def _leave_a_stuck_stdout(status, text=None):
	'''
	Once a stop has reached mcmd's commands: end the process with status at once where its stdout takes nothing ( a pager left on its first
	page ), after text on stderr ( internal ). A thread of ours that waits in a write there, and Python's own last flush, would hold the
	process until somebody reads; what waits to be shown is lost. A flush of its own, on a thread, finds that out, in _EXIT_START_WAIT
	'''
	def last():
		# ( in here, as stderr can be the same pipe )
		if text is not None:
			_write_error(text)
		_display.flush()
	flush = _BareThread(last)
	try:
		flush.start()
		flush.join(_EXIT_START_WAIT)
	except _CANNOT_START:
		# ( no thread to be had: as Python ends )
		pass
	finally:
		# ( also when a second Ctrl-C ends the wait )
		if flush.is_alive():
			try:
				_kill_running_at_exit()
			finally:
				# ( and when one more ends that )
				os._exit(status)

def _point_at_devnull(stream):
	'''
	Point stream's descriptor at os.devnull ( the CLI's stdout or stderr, once a write to it failed ), so that what the failed
	write left in Python's buffer goes there at exit, instead of failing again ( internal )
	'''
	try:
		devnull = os.open(os.devnull, os.O_WRONLY)
		try:
			os.dup2(devnull, stream.fileno())
		finally:
			os.close(devnull)
	except (OSError, ValueError):
		# ( no descriptor to point elsewhere, or a closed file: the writes are dropped all the same )
		pass

def _end_by_closed_stdout():
	'''
	End the process as one that wrote to a closed pipe ends, as `yes | head` does: by SIGPIPE, which a shell reports as
	141; Windows has no SIGPIPE: exit status 1 ( internal )
	The run has stopped its commands by now ( every wait asked _reader_quit ); the exit hook
	( _kill_running_at_exit ) stops what is left, as when the interpreter exits. Then nothing
	runs: no traceback, and no flush of the output nobody reads, which Python would report as "Exception ignored" and
	exit status 120. signal.signal() needs the main thread, which is where main() calls this.
	'''
	_kill_running_at_exit()
	try:
		sys.stderr.flush()
	except Exception:
		pass
	sigpipe = getattr(signal, 'SIGPIPE', None)
	if sigpipe is None:
		os._exit(1)
	signal.signal(sigpipe, signal.SIG_DFL)
	os.kill(os.getpid(), sigpipe)
	# not reached, unless the calling thread blocks SIGPIPE: then the status alone says so
	os._exit(128 + sigpipe)

_RETURNCODE_LABELS = {124: 'timeout', 126: 'cannot execute', 127: 'not found'}

def _format_returncode(task):
	'''
	A task's return code with its meaning, for the summary ( internal )
	'''
	returncode = task.returncode
	if returncode is None:
		return 'not run'
	if task._error:
		return f'{returncode} (error)'
	if returncode < 0:
		try:
			name = signal.Signals(-returncode).name
		except ValueError:
			name = f'signal {-returncode}'
		return f'{returncode} ({name})'
	if returncode in _RETURNCODE_LABELS:
		return f'{returncode} ({_RETURNCODE_LABELS[returncode]})'
	return str(returncode)

def _summary(tasks, show_all=False):
	'''
	The end-of-run summary: a table of the failed commands ( or of all of them ) and a tally line ( internal )
	@params:
		tasks: The finished tasks
		show_all: Whether to list every command instead of only the failed ones
	@returns:
		str: The summary, without a trailing newline
	'''
	failed = [index for index, task in enumerate(tasks, 1) if task.returncode not in (0, None)]
	rows = range(1, len(tasks) + 1) if show_all else failed
	table = ''
	if rows:
		data = [['#', 'Command', 'Return code', 'Time']]
		for index in rows:
			task = tasks[index - 1]
			duration = task.duration
			data.append([str(index), _quote_command(task.command), _format_returncode(task),
				'-' if duration is None else f'{duration:.2f}s'])
		# ( in a log or a pipe whole: what tells two commands apart is often at their end )
		tty = _stdout_isatty()
		table = pretty_format_table(data, full=not tty)
		if not tty:
			# ( and one long command does not fill the rows of the others with blanks: 240, the width of a log's table up to 1.85 )
			table = re.sub(' {240,}(?=[|] )', ' ', table)
	if failed:
		tally = f'{len(tasks)} commands: {len(tasks) - len(failed)} succeeded, {len(failed)} failed'
	else:
		tally = f'{len(tasks)} commands: all succeeded'
	return table + tally

def _read_input(path):
	'''
	The lines of an input file without their line endings ( '-' reads stdin ) ( internal ): a line ends at a newline and nowhere
	else, so that a name with a carriage return or a form feed in it stays the name it is. A carriage return right before the
	newline belongs to the line's end, line by line ( a file from Windows that got a line on Linux has both kinds ), and a
	byte-order mark at the start to no line. A file with no newline at all has its lines end at carriage returns ( an old Mac's ).
	Bytes that are no text reach the command as they are
	'''
	# ( not sys.stdin, which makes a newline of every carriage return )
	with open(0 if path == '-' else path, newline='', errors='surrogateescape', closefd=path != '-') as f:
		# ( the mark as this locale reads it: three characters where that is ASCII, as for Python 3.6 in a cron job )
		text, mark = f.read(), b'\xef\xbb\xbf'.decode(f.encoding, 'surrogateescape')
	lines = re.split('\r?\n' if '\n' in text else '\r', text[len(mark):] if text.startswith(mark) else text)
	return lines if lines[-1] else lines[:-1]

def _fill_templates(templates, lines, shell=False):
	'''
	One command per template and input line, with {} replaced by the line ( internal )
	The line is substituted after the template is split into arguments, so it always stays one
	argument; a template without {} gets the line as its last argument. In shell mode the line is
	never put into the shell code: it is passed as "$1" to /bin/sh -c ( see _shell_template ). Only a {} inside $(( ))
	becomes the digits of the whole number that the line is; the command of a line that is none only says so and exits 2.
	@params:
		templates: The command templates ( list[str] )
		lines: The input lines ( list[str] )
		shell: Whether the commands run through the system shell
	@returns:
		list[list[str]]: The argument lists
	@raises:
		ValueError: shell mode without a POSIX shell, or a template with an unbalanced quote
	'''
	if shell and not _IS_POSIX:
		raise ValueError('-a with --shell needs a POSIX shell')
	commands = []
	for template in templates:
		pieces, words = _shell_template(template) if shell else (None, None)
		argv = None if shell else _split_command(template)
		for line in lines:
			if shell:
				numbers = [_whole_number(word, line) for word in words]
				if None in numbers:
					commands.append(['/bin/sh', '-c', _NO_NUMBER + '$1'.join(pieces), 'mcmd', words[numbers.index(None)].replace('{}', line)])
				else:
					commands.append(['/bin/sh', '-c', ''.join(piece + number for piece, number in zip(pieces, numbers + [''])), 'mcmd', line])
			elif any('{}' in arg for arg in argv):
				commands.append([arg.replace('{}', line) for arg in argv])
			else:
				commands.append(argv + [line])
	return commands

# a command line up to a # that begins a word outside quotes, where a shell's comment starts: quoted parts whole, an escaped
# character with its backslash and a # right behind it ( `a\ #b` is one word ), and any other # that no blank comes before
_BEFORE_COMMENT_RX = re.compile(r'''(?:'[^']*'|"(?:\\.|[^"\\])*"|\\.#*|[^'"\\#]|(?<![ \t])#)*''')

def _cli_commands(args):
	'''
	The commands one mcmd invocation runs ( internal )
	Positional commands come first ( or, with -a, the templates filled from its input ), then the
	-f commands. With -p every command and template is range-expanded, sharing one set of range
	variables; input lines themselves are never expanded.
	@returns:
		list[str | list[str]]: Command strings, and argument lists for filled templates
	'''
	variables = {}
	def expand(command):
		return _expand_ranges_fast(command, variables) if args.parse else [command]
	if args.arg_file:
		lines = []
		for path in args.arg_file:
			lines.extend(line for line in _read_input(path) if line.strip())
		templates = [template for command in args.commands for template in expand(command)]
		if not all(template.strip() for template in templates):
			# ( it would run each line as a program: an unset variable in "$CMD". '{}' does that )
			raise ValueError('empty command')
		commands = _fill_templates(templates, lines, args.shell)
	else:
		commands = [expanded for command in args.commands for expanded in expand(command)]
	for path in args.file or []:
		for line in _read_input(path):
			if line.strip() and not line.lstrip().startswith('#'):
				if not args.shell:
					# a comment behind the command, as in a shell script ( /bin/sh reads its own: --shell )
					end = _BEFORE_COMMENT_RX.match(line).end()
					line = line[:end] if line.startswith('#', end) else line
				commands.extend(expand(line))
	for command in commands:
		if isinstance(command, str) and not command.strip():
			raise ValueError('empty command')
	if args.shell:
		# filled templates are already argv lists that take their line as "$1"
		commands = [_shell_argv(command) if isinstance(command, str) else command for command in commands]
	return commands

def main():
	'''
	The command line ( see _run_cli ). Output that nobody reads any more ( `mcmd ... | head` ) stops the whole run
	( _reader_quit, with the pipe poll of _watch_stdout ), and the process ends by SIGPIPE with nothing on stderr
	( _end_by_closed_stdout ). Any other failed write only loses the output ( _Display ); at exit stdout's descriptor is then
	pointed at os.devnull, so that what the failed write left in Python's buffer cannot fail again ( status 120 ), and so is
	a stderr that cannot be written ( its messages are dropped: _write_error ). What only the process's owner may do stays
	here: stdout and stderr set to blocking, the pipe poll, the two redirects and the end by SIGPIPE; as it returns, it leaves no
	stdout watch behind.
	A stderr closed at start ( `2>&-` ) is replaced by os.devnull, so that nothing of ours, and no argparse usage error, goes to
	stdout instead ( print( file=None ) and argparse write there ).
	@returns:
		int: The exit status
	'''
	if sys.stderr is None:
		sys.stderr = open(os.devnull, 'w')
	if _IS_POSIX:
		# O_NONBLOCK belongs to the pipe or terminal, not to the program that set it: one that ran here before may have left it
		# ( an ssh or a node that was killed ), and a write that finds it full for a moment then fails and loses the output
		for stream in (sys.stdout, sys.stderr):
			try:
				os.set_blocking(stream.fileno(), True)
			except (AttributeError, OSError, ValueError):
				# ( closed at start, or no descriptor )
				pass
	_display.cli = True
	_display.watch = _watch_stdout()
	try:
		status = _run_cli()
	except KeyboardInterrupt:
		# ( wherever in the run it comes: also as the summary is written )
		_leave_a_stuck_stdout(130, '\nInterrupted')
		status = 130
	finally:
		# what argparse's -h and -V left in the buffer, under the same rule ( Python's own flush at exit would fail with a
		# message and status 120 )
		_display.flush()
		if _display.closed:
			# the reader quit: the run has stopped its commands; whatever is on its way out of _run_cli ends here
			_end_by_closed_stdout()
		if _display.lost:
			# what the failed write left in Python's buffer goes to os.devnull at exit, instead of failing again ( 120 )
			_point_at_devnull(sys.stdout)
		# what stderr could not take ( the line that says the output was lost, a message of a command that could not run )
		_flush_stderr()
		# a program that called main() itself: its later calls are a library's again
		_display.cli = False
		_display.watch = None
	return status

def _flush_stderr():
	'''
	Flush stderr; if it cannot be written, point its descriptor at os.devnull ( the CLI's, at exit ), so that Python's flush at
	exit does not fail with it ( exit status 120 in place of the commands' own ) ( internal )
	'''
	try:
		sys.stderr.flush()
	except (OSError, ValueError):
		# ( ValueError: a sys.stderr the program closed, as at _point_at_devnull )
		_point_at_devnull(sys.stderr)

class _Parser(argparse.ArgumentParser):
	'''mcmd's argument parser: a usage error ends 2, as argparse's does, also with a stderr that cannot be written ( internal )'''
	def error(self, message):
		# argparse before 3.11 lets the OSError of its usage write through ( exit 1 ); _write_error drops what it cannot write
		_write_error(self.format_usage() + f'{self.prog}: error: {message}')
		sys.exit(2)

def _run_cli():
	parser = _Parser(description='Run multiple commands in parallel', epilog=_EXIT_STATUS_HELP,
		formatter_class=argparse.RawDescriptionHelpFormatter)
	parser.add_argument('commands', metavar='command', type=str, nargs='*',help='commands to run ( with -a: templates, {} is replaced by each input line )')
	parser.add_argument('-p','--parse', action='store_true',help='Parse ranged input and expand them into multiple commands')
	parser.add_argument('-t','--timeout', metavar='SECONDS', type=float, default=0,help='kill a command after SECONDS with no output at all ( 0 = never, the default )')
	parser.add_argument('-m','--max_threads', metavar='max_threads', type=int, default=1,help='maximum number of commands to run at once ( 0 = all, as far as ulimit -n lets them )')
	parser.add_argument('--sudo', action='store_true',help='use sudo for commands ( sudo -v asks first; they run as sudo -n on a terminal, or where sudo -v failed )')
	parser.add_argument('-q','--quiet', action='store_true',help='quiet mode: hide command output ( the summary still shows )')
	parser.add_argument('-n','--dry-run', action='store_true',help='print each command, quoted, instead of running it')
	parser.add_argument('--shell', action='store_true',help='run each command through /bin/sh -c ( pipes, ;, > and globs work )')
	parser.add_argument('-e','--env', metavar='NAME=VALUE', action='append',help='set NAME to VALUE in the environment of every command ( repeatable ); NAME alone removes it')
	parser.add_argument('-f','--file', metavar='FILE', action='append',help='read commands from FILE, one per line ( - for stdin; blank lines and # comments are skipped )')
	parser.add_argument('-a','--arg-file', metavar='FILE', action='append',help='run each command template once per line of FILE, with {} replaced by the line ( - for stdin )')
	summary = parser.add_mutually_exclusive_group()
	summary.add_argument('--summary', dest='summary', action='store_const', const='all',help='list every command in the end-of-run summary ( default: only failed ones )')
	summary.add_argument('--no-summary', dest='summary', action='store_const', const='none',help='do not print the end-of-run summary')
	parser.add_argument('--no-prefix', action='store_true',help='do not prefix output lines with [#] when commands run at once')
	parser.add_argument('--no-color', action='store_true',help='do not color output lines per command')
	pty_mode = parser.add_mutually_exclusive_group()
	pty_mode.add_argument('--pty', dest='pty', action='store_true',help='give commands a pseudo-terminal so they print live ( default when stdout is a terminal )')
	pty_mode.add_argument('--no-pty', dest='pty', action='store_false',help='give commands plain pipes')
	parser.set_defaults(summary='failed', pty=None)
	parser.add_argument('-V','--version', action='version', version=f'%(prog)s {version} @ {COMMIT_DATE} by pan@zopyr.us')
	args = parser.parse_args()
	if not args.commands and not args.file:
		parser.error('no commands given')
	if args.arg_file and not args.commands:
		parser.error('-a/--arg-file needs at least one command template')
	if '-' in (args.file or []) and '-' in (args.arg_file or []):
		parser.error('-f - and -a - cannot both read stdin')
	extra_env = {}
	for assignment in args.env or []:
		name, equals, value = assignment.partition('=')
		if not name:
			parser.error(f'-e/--env: invalid assignment {assignment!r}')
		extra_env[name] = value if equals else None
	# set_sudo() validates that sudo exists and that we are not already root
	# before enabling it, and updates the USE_SUDO global accordingly.
	set_sudo(args.sudo)
	_install_cli_signal_handlers()
	try:
		commands = _cli_commands(args)
		if not commands:
			_write_error('mcmd: no commands to run')
			return 2
		use_pty = args.pty if args.pty is not None else (_IS_POSIX and _stdout_isatty() and not args.quiet and not args.dry_run)
		tasks = run_commands(commands, timeout=args.timeout, max_threads=args.max_threads,
			quiet=args.quiet and not args.dry_run, dry_run=args.dry_run,
			with_stdErr=True, return_object=True,
			prefix=not args.no_prefix, color=False if args.no_color else None, pty=use_pty,
			extra_env=extra_env or None)
	except (OSError, ValueError) as e:
		if _display.closed:
			# the reader quit ( run_commands' BrokenPipeError ): main() ends the process
			raise
		_write_error(f'mcmd: {e}')
		return 2
	if args.dry_run:
		return 0
	if len(tasks) > 1 and args.summary != 'none':
		_display.message(_summary(tasks, show_all=args.summary == 'all'))
	return _exit_status(tasks)

#%% misc functions
def input_with_timeout_and_countdown(timeout, prompt='Please enter your selection'):
	"""
	Read a line from the user, for timeout seconds. The prompt is written once, with how long and until when it waits by this
	machine's clock: `Please enter your selection [60 s, until 14:03:20]: `. It goes to stderr, after what is waiting in
	stdout's buffer ( the caller's question ); one that cannot be written is dropped, and the timeout still applies.

	@params:
		timeout: The timeout in seconds, an int or a float ( the prompt shows it rounded up; from a day on, the date too )
		prompt: The prompt to display to the user

	@returns:
		str: The line typed before the timeout ran out, stripped ( Enter ends it, and so does the end of the input after text );
			or None if no input was received by then: text not ended, and a stdin that has ended, is closed or is missing
			( Ctrl-D, /dev/null ), count as no answer, and the call returns when the timeout runs out, never sooner, and at a
			terminal never later ( a stdin that is not a terminal, and Windows: docs/limitations.md )

	"""
	# select() cannot watch stdin on Windows; msvcrt can tell whether a key is waiting
	try:
		import msvcrt
	except ImportError:
		msvcrt = None
	# a stdin that is missing or closed is not asked: the timeout runs out
	no_stdin = sys.stdin is None or getattr(sys.stdin, 'closed', False)
	fd = None
	if msvcrt is None and not no_stdin:
		# a stdin select() cannot watch ( no descriptor: a StringIO ) raises here: it was not asked, so it is not "no answer"
		fd = sys.stdin.fileno()
	# A terminal is read by its descriptor, and only as far as select() says there is something:
	# input() would wait for a whole line with no timeout ( text typed and then Ctrl-D, a program that loaded readline ). In
	# its line mode it gives at most a line per read, and must be read in whole reads: macOS tells text that a Ctrl-D handed
	# over from the end of the input only so; out of its line mode ( cbreak, raw ) one read gives all that was typed, the
	# next line with it, so it is read a byte at a time. Anything else ( a pipe, a file ) is read by Python itself, as in
	# 1.65: nobody is typing there, and only Python knows what the program's own reading already holds
	tty = canon = False
	if fd is not None:
		try:
			import termios
			canon = bool(termios.tcgetattr(fd)[3] & termios.ICANON)
			tty = True
		except Exception:
			# not a terminal, one that is gone, or no termios
			pass
	day = 86400
	try:
		until = time.strftime(', until %Y-%m-%d %H:%M:%S' if timeout >= day else ', until %H:%M:%S', time.localtime(time.time() + timeout))
	except (OverflowError, ValueError, OSError):
		# ( no date is that far off: a timeout of sys.maxsize )
		until = ''
	# the question the caller printed goes out first; the prompt is for the person at the terminal, not for stdout's reader: it goes
	# to stderr, as read -p's and rm -i's do. Once: drawn again, it would put the cursor back onto what is being typed
	_display.flush()
	_write_error(f"{prompt} [{math.ceil(timeout)} s{until}]: ", end='')
	# ( the wait is by the clock that nobody sets )
	deadline = time.monotonic() + timeout
	typed = bytearray()
	while True:
		remaining = deadline - time.monotonic()
		# ended: nothing waited for stdin this time ( none to watch, the console, or its end ), so time.sleep() waits
		ended = fd is None
		try:
			if msvcrt is not None:
				# the console is asked once a second
				if not no_stdin and msvcrt.kbhit():
					return input().strip()
			# ( until the end, and asked once more then. A day at a time: macOS's select() takes no more than 10^8 s )
			elif fd is not None and select.select([fd], [], [], min(max(remaining, 0), day))[0]:
				if not tty:
					return input().strip()
				data = os.read(fd, 4096 if canon else 1)
				typed += data
				if data and b'\n' not in data:
					# read on at once: the rest of the line is there, or comes. Once the timeout has run out, up to 4096 bytes: the longest
					# line a terminal's line mode takes in one piece ( Linux 4095 bytes and the newline, macOS 1023; measured ). So a line of
					# up to that length typed before the end is read to its end, also when that takes many reads ( out of the line mode a
					# read is a byte; a Ctrl-D splits a line ), and text that keeps coming stops within 4097 reads: more than 4096 bytes with
					# no end of the line is no answer
					if remaining <= 0 and len(typed) > 4096:
						return None
					continue
				if typed:
					# Enter, or the end of the input after text ( Ctrl-D twice )
					line = bytes(typed).split(b'\n', 1)[0]
					# decoded as stdin itself decodes: bytes that are not text are kept under the C locale ( surrogateescape ), and a
					# strict stdin raises, as in 1.65 and as input() does for any other stdin
					return line.decode(getattr(sys.stdin, 'encoding', None) or 'utf-8', getattr(sys.stdin, 'errors', None) or 'strict').strip()
				# a Ctrl-D: no answer this time
				ended = True
		except io.UnsupportedOperation:
			# a stdin that cannot be read ( one the program opened for writing ) was not asked: not "no answer", as in 1.65
			raise
		except (EOFError, OSError):
			# no answer this time, as in 1.65. EOFError: input() at the end of the input ( msvcrt's Ctrl-Z too ); OSError: the
			# descriptor closed, or its terminal gone
			ended = True
		if remaining <= 0:
			return None
		# an ended stdin is asked again a second later, not in a busy loop: a terminal can answer after a Ctrl-D
		if ended:
			time.sleep(min(max(deadline - time.monotonic(), 0), 1))

def _char_width(ch):
	'''The terminal columns a character takes ( internal ): an East Asian wide character two, a combining mark none'''
	if ch < "\u0300":  # ASCII and Latin-1
		return 1
	import unicodedata
	if unicodedata.combining(ch) or unicodedata.category(ch) in ("Mn", "Me", "Cf") or "\u1160" <= ch <= "\u11ff":
		return 0
	return 2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1

def pretty_format_table(data, delimiter=None, header=None, full=False, remove_empty_columns=False):
	import re
	version = 1.21
	_ = version
	if not data:
		return ""
	# Normalize input data structure
	if isinstance(data, str):
		data = data.strip("\n").split("\n")
		data = [line.split(delimiter) for line in data]
	elif isinstance(data, dict):
		if isinstance(next(iter(data.values())), dict):
			if not header:
				header = ["key"] + list(next(iter(data.values())).keys())
			data = [[key] + list(value.values()) for key, value in data.items()]
		else:
			data = [[key] + list(value) for key, value in data.items()]
	elif not isinstance(data, list):
		data = list(data)
	if isinstance(data[0], dict):
		if not header:
			header = list(data[0].keys())
		data = [list(item.values()) for item in data]
	elif isinstance(data[0], str):
		data = [row.split(delimiter) for row in data]
	data = [[str(item) for item in row] for row in data]
	if isinstance(header, str):
		header = header.split(delimiter)
	if not header or not any(header):
		header = data[0]
		data = data[1:]
	num_cols = len(header)
	# Widths count terminal columns: an East Asian wide character takes two,
	# a combining mark and an ANSI color code none.
	ansi = re.compile(r"(\x1b\[[0-?]*[ -/]*[@-~])")
	char_width = _char_width
	def visible_len(s):
		if "\x1b" in s:
			s = ansi.sub("", s)
		if not s or max(s) < "\u0300":
			return len(s)
		return sum(char_width(ch) for ch in s)
	def pad(s, width):
		return s + " " * (width - visible_len(s))
	def cut(s, width):
		# The characters that fit in ``width`` columns, and every color code.
		used, out = 0, []
		for i, piece in enumerate(ansi.split(s)):
			if i % 2:
				out.append(piece)
				continue
			for ch in piece:
				w = char_width(ch)
				if used + w > width:
					width = -1  # full: no further characters
					break
				out.append(ch)
				used += w
		return "".join(out)
	col_widths = [0] * num_cols
	for row in data:
		for cwi, item in enumerate(row[:num_cols]):
			vl = visible_len(item)
			if vl > col_widths[cwi]:
				col_widths[cwi] = vl
	cols_to_remove = []
	if remove_empty_columns and not full:
		cols_to_remove = [i for i, col_width in enumerate(col_widths) if col_width == 0]
		header = [item for i, item in enumerate(header) if i not in cols_to_remove]
		col_widths = [w for i, w in enumerate(col_widths) if i not in cols_to_remove]
		num_cols = len(header)
	header_widths = [visible_len(h) for h in header]
	col_widths = [max(w, hw) for w, hw in zip(col_widths, header_widths)]
	header = [pad(item, col_width) for item, col_width in zip(header, col_widths)]
	normalized_padded_data = []
	for row in data:
		if cols_to_remove:
			row = [item for i, item in enumerate(row) if i not in cols_to_remove]
		if not any(row):
			row = ['-' * col_width for col_width in col_widths]
		else:
			row = [pad(row[i] if i < len(row) else "", col_widths[i]) for i in range(num_cols)]
		normalized_padded_data.append(row)
	data = normalized_padded_data
	column_separator = " | "
	horizontal_separator = "-+-"
	terminal_width = get_terminal_size()[0]
	def table_width(col_widths, sep_len):
		return sum(col_widths) + sep_len * (len(col_widths) - 1)
	def render(header, rows, column_widths, column_separator, horizontal_separator):
		return "\n".join(
		 [column_separator.join(header),
		 horizontal_separator.join("-" * width for width in column_widths),
		 *(column_separator.join(row) for row in rows)
		 ]) + "\n"
	if full or table_width(col_widths, len(column_separator)) <= terminal_width:
		return render(header, data, col_widths, column_separator, horizontal_separator)
	# Use compressed separators (no spaces)
	column_separator = "|"
	horizontal_separator = "+"
	if table_width(col_widths, len(column_separator)) <= terminal_width:
		return render(header, data, col_widths, column_separator, horizontal_separator)
	# Begin column compression
	# Track which columns have been compressed already to header width
	width_diff = [max(col_width - header_width, 0) for col_width, header_width in zip(col_widths, header_widths)]
	total_overflow_width = table_width(col_widths, len(column_separator)) - terminal_width
	for i, diff in sorted(enumerate(width_diff), key=lambda x: -x[1]):
		if total_overflow_width <= 0:
			break
		if diff <= 0:
			continue
		reduce_by = min(diff, total_overflow_width)
		col_widths[i] -= reduce_by
		total_overflow_width -= reduce_by
	def truncate_to_width(string, width):
		if visible_len(string) <= width:
			return string
		stripped = string.rstrip()
		if visible_len(stripped) <= width:
			return pad(stripped, width)
		if width < 2:
			return "."[:width]
		return pad(cut(string, width - 2) + "..", width)
	data = [[truncate_to_width(item, col_width) for item, col_width in zip(row, col_widths)] for row in data]
	header = [truncate_to_width(item, col_width) for item, col_width in zip(header, col_widths)]
	return render(header, data, col_widths, column_separator, horizontal_separator)

def parseTable(data,sort=False,min_space=2):
	if isinstance(data, str):
		data = data.strip('\n').split('\n')
	header_line = data[0]
	# Use regex to find column names and their positions
	pattern = r'(\S(?:.*?\S)?)(?=\s{'+ str(min_space) + r',}|\s*$)'
	matches = list(re.finditer(pattern, header_line))
	data_list = [[]]
	columns = []
	for i, match in enumerate(matches):
		col_name = match.group(1)
		data_list[0].append(col_name)
		start = match.start()
		if i + 1 < len(matches):
			end = matches[i+1].start()
		else:
			end = None  # Last column goes till the end
		columns.append((col_name, start, end))	
	for line in data[1:]:
		if not line.strip():
			continue  # Skip empty lines
		row = []
		for col_name, start, end in columns:
			if end is not None:
				value = line[start:end].strip()
			else:
				value = line[start:].strip()
			row.append(value)
		data_list.append(row)
	# sort data_list[1:] by the first column
	if sort:
		data_list[1:] = sorted(data_list[1:], key=lambda x: x[0])
	return data_list

def slugify(value, allow_unicode=False):
	import unicodedata
	"""
	Taken from https://github.com/django/django/blob/master/django/utils/text.py
	Convert to ASCII if 'allow_unicode' is False. Convert spaces or repeated
	dashes to single dashes. Remove characters that aren't alphanumerics,
	underscores, or hyphens. Convert to lowercase. Also strip leading and
	trailing whitespace, dashes, and underscores.
	"""
	value = str(value)
	if allow_unicode:
		value = unicodedata.normalize('NFKC', value)
	else:
		value = unicodedata.normalize('NFKD', value).encode('ascii', 'ignore').decode('ascii')
	value = re.sub(r'[^\w\s-]', '', value.lower())
	return re.sub(r'[-\s]+', '-', value).strip('-_')

def get_terminal_size():
	'''
	Get the terminal size: stdout's terminal, else stdin's (cmd | less), else COLUMNS / LINES, else 240x50 (no terminal).

	A terminal that reports 0 columns or rows does not know its size (a pty nobody set one on: script
	without a terminal of its own, some CI runners). What it does not know comes from
	COLUMNS / LINES, else 80x24, what other programs take such a terminal for.

	@params:
		None

	@returns:
		(int,int): the number of columns and rows of the terminal
	'''
	# ( shutil.get_terminal_size is not enough: before Python 3.11 it returns a terminal's zeros, it does not read stdin's size,
	# and COLUMNS overrides a real size )
	answered = True  # a terminal answered, maybe with zeros: it is taken for a screen of 80x24 ( so is the log that script writes )
	try:
		columns, rows = os.get_terminal_size()
	except Exception:
		try:
			import fcntl
			import struct
			import termios
			packed = fcntl.ioctl(0, termios.TIOCGWINSZ, struct.pack('HHHH', 0, 0, 0, 0))
			rows, columns = struct.unpack('HHHH', packed)[:2]
		except Exception:
			columns = rows = 0
			answered = False
	def from_environment(name, fallback):
		try:
			value = int(os.environ.get(name, ''))
		except ValueError:
			return fallback
		return value if value > 0 else fallback
	# 80x24 is what terminfo, curses, ls and shutil take a terminal for when it does not say, so a line that fits never wraps on
	# its screen; no terminal at all is a log or a pipe, where a wide line costs nothing
	if columns <= 0:
		columns = from_environment('COLUMNS', 80 if answered else 240)
	if rows <= 0:
		rows = from_environment('LINES', 24 if answered else 50)
	return os.terminal_size((columns, rows))

# the bar's blocks, and what a stdout whose encoding has no such characters gets for them ( see _writable )
_BAR_BLOCKS = '▁▂▃▄▅▆▇█'
_ASCII_BAR = str.maketrans(_BAR_BLOCKS, '.:-=+*%#')

def _cells(text):
	'''The terminal columns text takes ( internal ): a wide character two, a combining mark none'''
	# ASCII and Latin-1, the usual text, is a column a character ( as pretty_format_table's visible_len ): a frame is measured twice
	# a time it is drawn, twice a second
	if not text or max(text) < "\u0300":
		return len(text)
	return sum(map(_char_width, text))

def _cuts_at(text, i):
	'''
	Whether text can be cut at its index i ( internal ): at a blank that follows neither a digit nor a colon. A blank after a digit
	may sit between a number and its unit ( format_bytes writes '1.23 K' ), one after a colon between a label and its number
	'''
	return text[i] == ' ' and not (i and (text[i - 1].isdigit() or text[i - 1] == ':'))

def _fit(text, width, from_start=False, whole=False):
	'''
	text cut to width terminal columns ( internal ): its end, back to the last blank it can be cut at ( _cuts_at ), so a number
	keeps its label and its unit, else at the column ( with whole, not at all: '' ); from_start, its start, at the column
	'''
	used = 0
	for i in (range(len(text) - 1, -1, -1) if from_start else range(len(text))):
		used += _char_width(text[i])
		if used > width:
			if from_start:
				return text[i + 1:]
			blank = i
			while blank > 0 and not _cuts_at(text, blank):
				blank -= 1
			return text[:blank] if blank > 0 else '' if whole else text[:i]
	return text

# The least bar of a frame with a total, in cells, whatever the total, so it reads at a glance. Its text gives way before the bar
# shrinks below it ( 1.68 shrank the bar first, down to two cells, then dropped the percent and the prefix whole: hpcp's copy
# bar at 80 columns showed no count )
_LEAST_BAR = 10

# the control characters ( C0, DEL, C1 ), each a '?' in a frame's text: a newline starts a row, a tab jumps to a tab stop, an
# escape starts a sequence the terminal acts on, so the frame cannot be measured ( a file name may hold any of them )
_CONTROLS = dict.fromkeys(list(range(0x20)) + list(range(0x7f, 0xa0)), '?')

def _cut_prefix(prefix, width):
	'''
	A frame's prefix in width terminal columns ( internal ): whole, or its start, cut after a whole field ( _fit ) and joined
	to the bar by ' |' again; '' where not even its first field fits
	'''
	if _cells(prefix) <= width:
		return prefix
	kept = _fit(prefix, width - 2, whole=True).rstrip(' |')
	return kept + ' |' if kept else ''

def _first_field(prefix):
	'''A frame's prefix cut after its first field ( internal; see _cut_prefix ), or '' if it holds only the joint to the bar'''
	for i in range(1, len(prefix) + 1):
		if i == len(prefix) or _cuts_at(prefix, i):
			kept = prefix[:i].rstrip(' |')
			if kept:
				return kept + ' |'
	return ''

def _first_part(prefix):
	'''
	A frame's prefix cut after its first '|' that ends a field ( internal; see _cut_prefix ), else whole: what follows it gives
	way before the percent ( hpcp's jobs, after its count, size and word )
	'''
	for i in range(1, len(prefix)):
		if prefix[i] == ' ' and prefix[i - 1] == '|':
			kept = prefix[:i].rstrip(' |')
			if kept:
				return kept + ' |'
	return prefix

def _cut_suffix(suffix, width):
	'''
	A frame's suffix in width terminal columns ( internal ): whole, or its end, joined to the bar by '| ' again, from a blank it
	can be cut at ( _cuts_at ) before a number, a label ( a word that ends in a colon ) or a '|': a word after a number's unit
	( '1.23 M Files', '5.00 KF/s Limit' ) never starts it without its number. '' where not even its last such part fits
	'''
	if _cells(suffix) <= width:
		return suffix
	# the first character of the end that fits beside the '| '
	start = len(suffix) - len(_fit(suffix, width - 2, from_start=True))
	for i in range(max(start - 1, 0), len(suffix)):
		if _cuts_at(suffix, i):
			word = suffix[i + 1:].lstrip(' ').split(' ', 1)[0]
			if word[:1].isdigit() or word[:1] == '|' or word.endswith(':'):
				kept = suffix[i + 1:].lstrip('| ')
				return '| ' + kept if kept else ''
	return ''

def _genrate_progress_bar(iteration, total, prefix='', suffix='',columns=240):
	'''
	Generate a progress bar string: one line, within one column less than columns ( a line that reaches the last column
	wraps on some terminals, and a frame that wraps scrolls a row each time it is drawn ), counted in terminal columns

	@params:
		iteration   - Required  : current iteration (Int)
		total       - Required  : total iterations (Int)
		prefix      - Optional  : prefix string (Str)
		suffix      - Optional  : suffix string (Str)
		columns     - Optional  : number of columns in the terminal (Int)

	@returns:
		str: the progress bar string
	'''
	# a control character would break the frame over rows or columns it cannot count: it is drawn as a '?'
	prefix, suffix = prefix.translate(_CONTROLS), suffix.translate(_CONTROLS)
	width = columns - 1
	# if total is 0, we don't want to divide by 0: the iteration, padded to clear the last frame. What does not fit gives way
	# from the prefix's start ( hpcp's is the end of a path ), then from the end
	if total == 0:
		rest = f' iteration:{iteration} {suffix}'
		line = _fit(_fit(prefix, width - _cells(rest), from_start=True) + rest, width)
		return line + ' ' * (width - _cells(line))
	percent = f'|{("{0:.1f}").format(100 * (iteration / float(total)))}% '
	# a bar is length + 1 wide, full or not ( see below ), so a frame is at most columns - 2 wide. Beside a bar of _LEAST_BAR
	# cells, what does not fit gives way from the bar outward, a whole field at a time: the prefix from its end down to its first
	# '|' that ends a field ( hpcp's jobs ), the percent, the prefix on down to its first field, the suffix from its start, then
	# that field ( a first field wider than the room goes before the suffix is cut ). The line keeps what it starts and ends with
	# longest: hpcp's count, and its time left ( 1.69 dropped the percent first: hpcp's copy bar at 127 to 134 columns showed its
	# jobs and no percent, where 1.68 showed both ). The choice is made with the widest percent, '|100.0% ' ( 6 cells at 0.1%, 7 at
	# 10.0%, 8 at 100.0% to 999.9% ), so the prefix and the suffix a frame keeps, and whether it has a percent, do not change as
	# the percent grows: the frame left on the screen, at the total, keeps what the frames before it showed. A percent wider than
	# that ( a total that was off tenfold ) decides for itself
	room = columns - 2 - _LEAST_BAR
	prefix_cells, suffix_cells = _cells(prefix), _cells(suffix)
	reserve = max(len(percent), len('|100.0% '))
	if prefix_cells + suffix_cells + reserve > room:
		# the prefix down to its first part, kept whole until the percent has gone; what followed it does not come back then
		cut, first = _cut_prefix(prefix, room - suffix_cells - reserve), _first_part(prefix)
		prefix = cut if _cells(cut) > _cells(first) else first
		if _cells(prefix) + suffix_cells + reserve > room:
			percent = ''
			if _cells(prefix) + suffix_cells > room:
				prefix = _cut_prefix(prefix, room - suffix_cells) or _first_field(prefix)
				if _cells(prefix) > room:
					prefix = ''
				suffix = _cut_suffix(suffix, room - _cells(prefix))
	length = columns - _cells(prefix) - _cells(suffix) - len(percent) - 3
	if length <= 0:
		# 3 columns or fewer: no room for a bar
		return ''
	filled_length = int(length * iteration // total)
	progress_chars = _BAR_BLOCKS
	fractional_progress = (length * iteration / total) - filled_length
	char_index = int(fractional_progress * (len(progress_chars) - 1))
	bar_char = progress_chars[char_index]
	# past the total too ( a total that was an estimate ): a full bar, not a longer one, and as wide as the bars before it: the
	# frame is drawn over the one before it, and what it does not cover stays on the screen ( '| 00:00:001' for '| 00:00:00' )
	if filled_length >= length:
		bar = progress_chars[-1] * (length + 1)
	else:
		bar = progress_chars[-1] * filled_length + bar_char + '_' * (length - filled_length)
	if iteration == 0:
		# the place of the bar ( length + 1 cells ): ' Calculating... ' when it fits, else blanks, so the first frame is cut as a frame
		# under 10% is ( a percent as wide as its own ), and the prefix's joint and the suffix's never stand side by side ( '||' )
		return prefix + (' Calculating... ' if length + 1 >= 16 else ' ' * (length + 1)) + suffix
	return prefix + bar + percent + suffix

def _writable(text, stream):
	'''
	text as stream can write it ( internal ): unchanged if its encoding takes it ( with the stream's own errors handler ),
	else with the bar's blocks in ASCII if the encoding has none ( Python 3.6 in a C locale has an ASCII stdout ) and '?' for
	whatever else it cannot write ( a file name that is not valid UTF-8, on a UTF-8 stdout )
	'''
	encoding = getattr(stream, 'encoding', None)
	if not encoding:
		return text
	try:
		text.encode(encoding, getattr(stream, 'errors', None) or 'strict')
		return text
	except UnicodeEncodeError:
		pass
	except LookupError:
		return text
	try:
		_BAR_BLOCKS.encode(encoding)
	except UnicodeEncodeError:
		text = text.translate(_ASCII_BAR)
	return text.encode(encoding, 'replace').decode(encoding)

# the total of the bar whose last frame was at or past it, else None ( see print_progress_bar )
_bar_done = [None]

def print_progress_bar(iteration, total, prefix='', suffix=''):
	'''
	Call in a loop to create terminal progress bar
	@params:
		iteration   - Required  : current iteration (Int)
		total       - Required  : total iterations (Int)
		prefix      - Optional  : prefix string (Str)
		suffix      - Optional  : suffix string (Str)

	@returns:
		None
	'''
	prefix += ' |' if not prefix.endswith(' |') else ''
	suffix = f'| {suffix}' if not suffix.startswith('| ') else suffix
	# Through the display's _write, so a stdout that fails ( a terminal that hung up ) loses the bar, as any output, and raises
	# nothing in the caller; a reader that quit is recorded ( see _Display ), and the bar has no command to stop. Without its lock: the bar is drawn from the caller's main thread in a loop, where a Ctrl-C that left
	# the lock held ( docs/limitations.md ) would hang every later frame; it never took the lock before.
	try:
		columns, _ = get_terminal_size()
		# measured as stdout will write them: a stdout whose errors handler raises ( the default ) writes a character it cannot
		# write as one '?', whatever its width ( a combining mark takes none, a wide character two ), and a frame measured before
		# that wraps or leaves the one before it showing
		prefix, suffix = _writable(prefix, sys.stdout), _writable(suffix, sys.stdout)
		_display._write(_writable(f'\r{_genrate_progress_bar(iteration, total, prefix, suffix, columns)}', sys.stdout))
		# the frame at the total ends its line, each time, and so does the first one past it ( a total that was an estimate, a
		# count that steps over it ), so the program's next output starts a line of its own. A later frame past the total is
		# drawn on the line after it, and left open: ending each would scroll a line per frame
		done = total > 0 and iteration >= total
		if done and (iteration == total or _bar_done[0] != total):
			_display._write('\n')
		_bar_done[0] = total if done else None
	except Exception:
		if iteration % 5 == 0:
			_display._write(_writable(_genrate_progress_bar(iteration, total, prefix, suffix), sys.stdout) + '\n')

def format_bytes(size, use_1024_bytes=None, to_int=False, to_str=False, str_format=".2f"):
	if to_int or isinstance(size, str):
		if isinstance(size, int):
			return size
		elif isinstance(size, str):
			# the whole string is a size: a number, then a unit or none ( K to Y, an i after it for 1024s, a B at the end ), with
			# blanks around them; anything else, text after the unit too ( '5Gb/s', '1e9' ), is not one ( 1.65 read its start ).
			# The blanks around go by strip(): a \s* at each end of the pattern would retry every split of a long run of them
			match = re.fullmatch(r"(\d+(\.\d*)?)\s*((?:[kmgtpezyKMGTPEZY][iI]?)?[bB]?)", size.strip())
			unit_labels = {
				"": 0,
				"k": 1,
				"m": 2,
				"g": 3,
				"t": 4,
				"p": 5,
				"e": 6,
				"z": 7,
				"y": 8,
			}
			if match:
				number, _, unit = match.groups()
				unit = unit.lower().rstrip("b")
				if unit.endswith("i"):
					use_1024_bytes = True
				elif use_1024_bytes is None:
					use_1024_bytes = False
				unit = unit.rstrip("i")
			# not a size: no number, a unit it does not know ( 1.64 returned None ), or text after it
			if not match:
				if to_str:
					return size
				_write_error("Invalid size format. Expected format: 'number [unit]', e.g., '1.5 GiB' or '1.5GiB'\n" f"Got: {size}")
				return 0
			if use_1024_bytes:
				power = 2**10
			else:
				power = 10**3
			# in whole numbers, not a float: '4.1G' is 4100000000 bytes ( 1.66: 4099999999 ); a part of a byte is cut off, as before
			whole, _, fraction = number.partition(".")
			size_in_bytes = int(whole + fraction) * power**unit_labels[unit] // 10**len(fraction)
			if to_str:
				return format_bytes(size=size_in_bytes, use_1024_bytes=use_1024_bytes, to_str=True, str_format=str_format)
			return size_in_bytes
		else:
			try:
				return int(size)
			except Exception:
				return 0
	elif to_str or isinstance(size, int) or isinstance(size, float):
		if isinstance(size, str):
			try:
				size = size.rstrip("B").rstrip("b")
				size = float(size.lower().strip())
			except Exception:
				return size
		if use_1024_bytes or use_1024_bytes is None:
			power = 2**10
			n = 0
			power_labels = {
				0: "",
				1: "Ki",
				2: "Mi",
				3: "Gi",
				4: "Ti",
				5: "Pi",
				6: "Ei",
				7: "Zi",
				8: "Yi",
			}
			# Y is the last unit: a larger size stays in Y ( 1.66 stepped past it to a KeyError, and float('inf') never stopped )
			while size >= power and n < len(power_labels) - 1:
				size /= power
				n += 1
			return f"{size:{str_format}} {' '}{power_labels[n]}".replace("  ", " ")
		else:
			power = 10**3
			n = 0
			power_labels = {
				0: "",
				1: "K",
				2: "M",
				3: "G",
				4: "T",
				5: "P",
				6: "E",
				7: "Z",
				8: "Y",
			}
			while size >= power and n < len(power_labels) - 1:
				size /= power
				n += 1
			return f"{size:{str_format}} {' '}{power_labels[n]}".replace("  ", " ")
	else:
		try:
			return format_bytes(float(size), use_1024_bytes)
		except Exception:
			pass
		return 0

if __name__ == '__main__':
	sys.exit(main())
