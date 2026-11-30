#!/usr/bin/env python3
'''
realsudo.py: `mcmd --sudo` and `use_sudo` against real sudo, in Docker, as users that are not root, with pam_faillock
on ( deny=3 ). The host needs only Docker and Python 3: every sudo runs in a container of its own. A tool for developing
multiCMD, not installed with it ( setup.py installs scripts/multiCMD only ).

	python3 scripts/realsudo.py build             the images ( sudo 1.8.23 CentOS 7 Python 3.6, 1.9.5 Rocky 8 Python 3.6,
	                                              1.9.9 Ubuntu 22.04 Python 3.10, 1.9.16 Debian 13 Python 3.14 )
	                                              ( run build again after a change to USERS: an image keeps the
	                                              users it was built with, and a missing one shows as `driver N` )
	python3 scripts/realsudo.py run NAME=DIR ...  every case for each DIR/multiCMD.py ( e.g. v171=old/ new=. ): a table
	                                              on stdout, one log per case in --logs=DIR ( default: a new temporary
	                                              directory, named at the end ); --repeat=N runs each N times;
	                                              --sudo= --setup= --where= --front= ( comma lists ) pick cases;
	                                              --commands=middle|last|one: which commands run ( below )
	                                              --jobs=N cases at once ( default: one per CPU )
	python3 scripts/realsudo.py clean             remove the images

A case is a sudo, a setup, where multiCMD runs and its front ( mcmd, or the library: `set_sudo`, one `run_commands` call ).
Commands run one after the other: `id -u`, `whoami`, `id -g` ( --commands=last: `id -u`, `id -g`, `whoami`, so the command a
rule refuses runs last; --commands=one: `whoami` alone ). The setups ( the password is "secret" ):
	password    a password rule for all            nopasswd    NOPASSWD for all
	some        NOPASSWD for id beside a password rule for all ( so whoami wants the password )
	askpass     a password, with an askpass helper ( SUDO_ASKPASS, DISPLAY ) that answers it
	noquestion  PAM signs in with no question ( pam_permit first: a stand-in for pam_ssh_agent_auth or Kerberos )
	some-askpass, some-noquestion, t0-password, t0-askpass, t0-noquestion: the same together; t0 is timestamp_timeout=0
	verifypw-any  as some, with `Defaults verifypw=any`, so `sudo -v` asks for nothing while whoami wants the password
	only-some   NOPASSWD for id and no other rule: every rule is NOPASSWD, so `sudo -v` asks for nothing, and whoami is outside
	            them ( refused )
Where it runs: cron ( no controlling terminal, stdin /dev/null ), ssh ( none, stdin a pipe left open ), tty ( the
foreground of a pty, in an interactive bash that answers every password prompt ), tty-bg ( a job started with & there,
its stdin the terminal ), tty-pre-bg ( the same after a `sudo -v` typed in that terminal ).
A cell reads `exit/rc of each command/failed logins`, plus `ask N` when the askpass helper was asked N times, `HANG`
when nothing came back in 40 s ( then a Ctrl-C or a kill ), `prompt N` when a password prompt showed N times, `SETUP
FAILED NO-FAILLOCK` or `NO-PAM-EDIT` when the PAM setup did not take ( the case did not run ). The failed logins are what
faillock holds when the case ends: on the CentOS and Rocky images a later sudo that runs clears them. A column is named
for the sudo its base image had when this was written; each log starts with the `sudo -V` that ran.
'''
import concurrent.futures, os, pty, re, select, subprocess, sys, tempfile, time

TAG = 'multicmd-realsudo'
IMAGES = {
	'1.8.23': ('centos:7', 'sed -i -e "s|^mirrorlist=|#mirrorlist=|" -e "s|^#\\?baseurl=http://mirror.centos.org|baseurl=http://vault.centos.org|"'
		' /etc/yum.repos.d/CentOS-*.repo && yum -y install sudo python3 procps-ng authconfig && yum clean all'),
	'1.9.5': ('rockylinux:8', 'dnf -y install sudo python3 procps-ng authselect && dnf clean all'),
	'1.9.9': ('ubuntu:22.04', 'apt-get update && DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends sudo procps'
		' python3 libpam-modules libpam-modules-bin && rm -rf /var/lib/apt/lists/*'),
	'1.9.16': ('python:3.14', 'apt-get update && apt-get install -y --no-install-recommends sudo procps libpam-modules-bin'
		' && rm -rf /var/lib/apt/lists/*'),
}
# the users: op a password, op0 the same remembering nothing, opn NOPASSWD, ops NOPASSWD for id beside a password for all
# ( the last rule that matches decides, so the NOPASSWD one comes last ), opv the same as ops with verifypw=any, opq
# NOPASSWD for id and nothing else
USERS = r'''for u in op op0 opn ops opv opq; do useradd -m -s /bin/bash $u && echo "$u:secret" | chpasswd; done && printf \
 'op ALL=(ALL) ALL\nop0 ALL=(ALL) ALL\nDefaults:op0 timestamp_timeout=0\nopn ALL=(ALL) NOPASSWD: ALL\nops ALL=(ALL) ALL\nops ALL=(ALL) NOPASSWD: /usr/bin/id\n'\
'opv ALL=(ALL) ALL\nopv ALL=(ALL) NOPASSWD: /usr/bin/id\nDefaults:opv verifypw=any\nopq ALL=(ALL) NOPASSWD: /usr/bin/id\n' \
 > /etc/sudoers.d/realsudo && chmod 440 /etc/sudoers.d/realsudo && visudo -c'''
SETUPS = ['password', 'nopasswd', 'some', 'askpass', 'noquestion', 'some-askpass', 'some-noquestion', 't0-password',
	't0-askpass', 't0-noquestion', 'verifypw-any', 'only-some']
WHERE = ['cron', 'ssh', 'tty', 'tty-bg', 'tty-pre-bg']
FRONTS = ['cli', 'lib']
# whoami is the command that some, verifypw-any and only-some refuse without a password ( their NOPASSWD rule covers id
# only; sudo -n refuses it ): in the middle, or last;
# one command shows what a refused command alone leaves
COMMANDS = {'middle': ['id -u', 'whoami', 'id -g'], 'last': ['id -u', 'id -g', 'whoami'], 'one': ['whoami']}
FAILLOCK = '''if command -v authselect >/dev/null; then authselect select minimal with-faillock --force >/dev/null
elif command -v authconfig >/dev/null; then authconfig --enablefaillock --update >/dev/null 2>&1
else printf 'auth required pam_faillock.so preauth\nauth [success=2 default=ignore] pam_unix.so nullok\nauth [default=die] pam_faillock.so authfail\nauth requisite pam_deny.so\nauth required pam_permit.so\nauth optional pam_faillock.so authsucc\n' > /etc/pam.d/common-auth
fi
grep -qs '^auth.*pam_faillock' /etc/pam.d/system-auth /etc/pam.d/common-auth || echo NO-FAILLOCK'''
NOQUESTION = '''sed -i '0,/^\\(auth\\|@include common-auth\\)/s//auth sufficient pam_permit.so\\n&/' /etc/pam.d/sudo
grep -q pam_permit /etc/pam.d/sudo || echo NO-PAM-EDIT'''
# a case that has not ended in 40 s hangs: the slowest that ends, a password refused for sudo -v and each of the three
# commands at about 2 s each ( pam_unix's delay ), takes about 9 s
LIMIT = 40
T0 = time.time()

def log(text):
	print('%6.2f %s' % (time.time() - T0, text), flush=True)

# ---- in the container, as root: set up PAM, run the case as its user, count the failed logins
def pam_setup(script):
	'''Run a PAM setup script; the markers it printed ( NO-FAILLOCK, NO-PAM-EDIT ) say what did not take'''
	return re.findall(r'NO-[A-Z-]+', subprocess.run(['sh', '-c', script], stdout=subprocess.PIPE, universal_newlines=True).stdout)

def case(setup, where, front, name, commands):
	user = ('ops' if 'some' in setup else 'op') + ('0' if setup.startswith('t0') else '')
	user = {'nopasswd': 'opn', 'verifypw-any': 'opv', 'only-some': 'opq'}.get(setup, user)
	untaken = pam_setup(FAILLOCK) + (pam_setup(NOQUESTION) if 'noquestion' in setup else [])
	if untaken:
		log('RESULT SETUP FAILED ' + ' '.join(untaken))
		return
	env = ['env']
	if 'askpass' in setup:
		with open('/tmp/askpass', 'w') as f:
			f.write('#!/bin/sh\necho "$*" >> /tmp/askpass.log\necho secret\n')
		os.chmod('/tmp/askpass', 0o755)
		env += ['SUDO_ASKPASS=/tmp/askpass', 'DISPLAY=:0']
	sudo = subprocess.run(['sudo', '-V'], stdout=subprocess.PIPE, universal_newlines=True).stdout.splitlines()[0]
	log('%s, %s as %s, %s, %s, multiCMD %s, commands %s' % (sudo, setup, user, where, front, name, commands))
	res = subprocess.run(['runuser', '-u', user, '--'] + env + [sys.executable, __file__, 'drive', where, front, name, commands])
	fails = subprocess.run(['faillock', '--user', user], stdout=subprocess.PIPE, universal_newlines=True).stdout
	fails = len(re.findall(r'^\d{4}-\d\d-\d\d \d\d:\d\d:\d\d', fails, re.M))
	try:
		with open('/tmp/askpass.log') as f:
			asks = len(f.read().splitlines())
	except OSError:
		asks = 0
	log('RESULT %s/%d%s' % (open('/tmp/result').read().strip() if res.returncode == 0 else 'driver %d' % res.returncode,
		fails, ' ask %d' % asks if asks else ''))

# ---- as the user: run multiCMD where the case says
def drive(where, front, name, commands):
	if front == 'cli':
		argv = [sys.executable, '/src/%s/multiCMD.py' % name, '--sudo', '-m', '1'] + COMMANDS[commands]
	else:
		argv = [sys.executable, __file__, 'lib', name, commands]
	if where in ('cron', 'ssh'):
		result = no_tty(argv, where)
	else:
		result = on_tty(argv, where)
	with open('/tmp/result', 'w') as f:
		f.write(result)

def rcs(text):
	'''The return code of each command, from mcmd's "Process exited with return code N" lines or the library's "rc N"'''
	found = re.findall(r'(?:Process exited with return code|lib rc) (-?\d+)', text)
	return ','.join(found) if found else '-'

def no_tty(argv, where):
	out = open('/tmp/out', 'w+')
	proc = subprocess.Popen(argv, stdin=subprocess.DEVNULL if where == 'cron' else subprocess.PIPE, stdout=out,
		stderr=subprocess.STDOUT, start_new_session=True, universal_newlines=True)
	try:
		code = str(proc.wait(LIMIT))
	except subprocess.TimeoutExpired:
		os.killpg(proc.pid, 9)
		proc.wait()
		code = 'HANG'
	if proc.stdin:
		proc.stdin.close()
	out.seek(0)
	text = out.read()
	for line in text.splitlines():
		log('out< ' + line)
	return '%s/%s' % (code, rcs(text))

PROMPT = re.compile(rb'[Pp]assword( for [^\n:]*)?: ?')

def on_tty(argv, where):
	pid, fd = pty.fork()
	if pid == 0:
		os.environ.update(PS1='PS1$ ', TERM='dumb')
		os.execv('/bin/bash', ['/bin/bash', '--norc', '--noprofile', '-i'])
	buf = [b'']
	state = {'pos': 0}
	def read(timeout):
		if not select.select([fd], [], [], timeout)[0]:
			return b''
		try:
			data = os.read(fd, 65536)
		except OSError:
			return None
		buf[0] += data
		return data
	def until(pattern, timeout, answer=True):
		'''read on, answering every password prompt, until pattern ( its match ) or timeout ( None )'''
		rx = re.compile(pattern)
		deadline = time.time() + timeout
		while time.time() < deadline:
			m = rx.search(buf[0], state['pos'])
			if m:
				state['pos'] = m.end()
				return m
			m = PROMPT.search(buf[0], state['pos']) if answer else None
			if m:
				state['pos'] = m.end()
				time.sleep(0.3)
				os.write(fd, b'secret\n')
				continue
			if read(0.3) is None:
				return None
		return None
	def send(text):
		os.write(fd, text.encode() + b'\n')
	until(rb'PS1\$ ', 10, answer=False)
	line = ' '.join("'%s'" % arg for arg in argv)
	if where == 'tty-pre-bg':
		send('sudo -v; echo "PRE=$?"')
		until(rb'PRE=\d+', 20)
	if where == 'tty':
		send(line + '; echo "EXIT=$?"')
		end = rb'EXIT=(\d+)'
	else:
		send('set -b')
		until(rb'PS1\$ ', 5, answer=False)
		send(line + ' &')
		end = rb'\[\d+\]\+ +(?:Done|Exit (\d+)|Stopped)'
	m = until(end, LIMIT)
	if m is None:
		os.write(fd, b'\x03')
		until(rb'xxx', 3, answer=False)
		code = 'HANG'
	elif b'Stopped' in m.group(0):
		code = 'STOPPED'
	else:
		code = (m.group(1) or b'0').decode()
	os.kill(pid, 9)
	os.waitpid(pid, 0)
	text = buf[0].decode('utf-8', 'replace').replace('\r', '')
	shown = text.count('\n')
	for line in text.splitlines()[:200]:
		log('tty< ' + line)
	if shown > 200:
		log('( %d lines more )' % (shown - 200))
	prompts = len(PROMPT.findall(buf[0]))
	return '%s/%s%s' % (code, rcs(text), ' prompt %d' % prompts if prompts else '')

def lib(name, commands):
	sys.path.insert(0, '/src/' + name)
	import multiCMD
	multiCMD.set_sudo(True)
	tasks = multiCMD.run_commands(COMMANDS[commands], quiet=True, return_object=True, max_threads=1)
	for task in tasks:
		print('lib rc %s %r' % (task.returncode, (task.stdout + task.stderr)[-1:]), flush=True)
	sys.exit(max(task.returncode or 0 for task in tasks))

# ---- on the host
def build():
	for sudo, (base, install) in IMAGES.items():
		dockerfile = 'FROM %s\nRUN %s\nRUN %s\n' % (base, install, USERS)
		subprocess.run(['docker', 'build', '-q', '-t', '%s:%s' % (TAG, sudo), '-'], input=dockerfile.encode(), check=True)

def run_one(job):
	sudo, setup, where, front, name, path, logs, repeat, commands = job
	logfile = os.path.join(logs, '-'.join((sudo, setup, where, front, name) + ((commands,) if commands != 'middle' else ())) +
		('.%d' % repeat if repeat else '') + '.log')
	with open(logfile, 'w') as f:
		# a case holds a bash, a Python, sudo and its commands: about 100 MB and 20 processes; the caps stop a runaway
		# ( a prompt loop ), with as much swap again as the memory cap
		subprocess.run(['docker', 'run', '--rm', '--init', '--memory=1g', '--pids-limit=256',
			'--mount', 'type=bind,source=%s,target=/h/realsudo.py,readonly' % os.path.abspath(__file__),
			'--mount', 'type=bind,source=%s,target=/src/%s,readonly' % (os.path.abspath(path), name),
			'%s:%s' % (TAG, sudo), 'python3', '/h/realsudo.py', 'case', setup, where, front, name, commands], stdout=f, stderr=subprocess.STDOUT)
	found = re.findall(r'RESULT (.*)', open(logfile, errors='replace').read())
	return job, found[-1] if found else 'NO RESULT'

def run(args):
	trees, logs, jobs, repeats, pick, commands = [], None, os.cpu_count() or 4, 1, {}, 'middle'
	picks = {'sudo': list(IMAGES), 'setup': SETUPS, 'where': WHERE, 'front': FRONTS}
	for arg in args:
		if arg.startswith('--logs='):
			logs = arg[7:]
		elif arg.startswith('--jobs='):
			jobs = int(arg[7:])
		elif arg.startswith('--repeat='):
			repeats = int(arg[9:])
		elif arg.startswith('--commands='):
			commands = arg[11:]
			if commands not in COMMANDS:
				sys.exit('%s: one of %s' % (arg, ' '.join(COMMANDS)))
		elif arg.startswith('--') and '=' in arg:
			key, values = arg[2:].split('=', 1)
			if key not in picks or not set(values.split(',')) <= set(picks[key]):
				sys.exit('%s: one of %s' % (arg, ' '.join(picks[key]) if key in picks else '--%s' % ' --'.join(picks)))
			pick[key] = values.split(',')
		else:
			name, equals, path = arg.partition('=')
			path = os.path.abspath(path)  # NAME= ( empty ) is the current folder
			src = os.path.join(path, 'multiCMD.py')
			if not (name and equals and os.path.isfile(src) and os.access(src, os.R_OK)):
				sys.exit('%s: NAME=DIR, with a readable DIR/multiCMD.py' % arg)
			# the users in the containers are not root, and not this user: they get what the mode gives to others ( a
			# mktemp -d folder is 700, and its cases would fail inside the container with errors that look like results )
			for need, bits, fix in ((src, 0o4, 'o+r'), (path, 0o5, 'o+rx'), (os.path.abspath(__file__), 0o4, 'o+r')):
				if os.stat(need).st_mode & bits != bits:
					sys.exit('%s: the containers run as users that are not root, and %s is not readable by them ( chmod %s )' % (arg, need, fix))
			trees.append((name, path))
	logs = logs or tempfile.mkdtemp(prefix='realsudo-')
	os.makedirs(logs, exist_ok=True)
	axes = [pick.get(key, picks[key]) for key in picks]
	todo = [(s, u, w, f, n, p, logs, i, commands) for s in axes[0] for u in axes[1] for w in axes[2] for f in axes[3] for n, p in trees
		for i in range(repeats)]
	results = {}
	with concurrent.futures.ThreadPoolExecutor(jobs) as pool:
		for job, result in pool.map(run_one, todo):
			results[job[:5]] = (results[job[:5]] + ' ' if job[:5] in results else '') + result
	print('| setup | where | front | ' + ' | '.join(axes[0]) + ' |')
	print('|---|---|---|' + '---|' * len(axes[0]))
	for setup in axes[1]:
		for where in axes[2]:
			for front in axes[3]:
				cells = [' \\| '.join(results[(s, setup, where, front, n)] for n, _ in trees) for s in axes[0]]
				print('| %s | %s | %s | %s |' % (setup, where, front, ' | '.join(cells)))
	print('each cell: ' + ' | '.join(n for n, _ in trees) + '; commands ' + commands + '; logs in ' + logs)

if __name__ == '__main__':
	what = sys.argv[1] if len(sys.argv) > 1 else ''
	if what == 'build':
		build()
	elif what == 'run':
		run(sys.argv[2:])
	elif what == 'clean':
		subprocess.run(['docker', 'rmi'] + ['%s:%s' % (TAG, sudo) for sudo in IMAGES])
	elif what == 'case':
		case(*sys.argv[2:7])
	elif what == 'drive':
		drive(*sys.argv[2:6])
	elif what == 'lib':
		lib(*sys.argv[2:4])
	else:
		sys.exit(__doc__)
