"""Disposable tmux servers for the tests.

An outer tmux (the "terminal") runs a client attached to an inner tmux (the
server under test). Keys go to the outer pane and the screen is read back from
it, so popups are tested as a person sees them. Both servers use private
sockets in a temporary directory; TMUX and TMUX_PANE are never set.
"""
import os
import shlex
import shutil
import subprocess
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


class Lab:
    def __init__(self, cols=180, rows=50, extended='off'):
        self.dir = Path(tempfile.mkdtemp(prefix='spyglass-test-', dir=os.environ.get('SPYGLASS_TEST_TMP')))
        self.home = self.dir / 'home'
        self.home.mkdir()
        self.run = self.dir / 'tmp'
        self.run.mkdir(mode=0o700)
        self.inner = str(self.dir / 'inner')
        self.outer = str(self.dir / 'outer')
        self.env = dict(PATH=os.environ['PATH'], HOME=str(self.home), TERM='xterm-256color',
                        LANG='C.UTF-8', SHELL='/bin/sh', TMPDIR=str(self.run),
                        XDG_RUNTIME_DIR=str(self.run), ENV='', PS1='$ ')
        conf = self.dir / 'inner.conf'
        conf.write_text(f'set -g default-shell /bin/sh\nset -g default-command "cat"\n'
                        f'set -s extended-keys {extended}\nset -g history-limit 60000\n'
                        f'set -g status-right ""\nset -g escape-time 20\nset -g display-time 4000\n')
        outer_conf = self.dir / 'outer.conf'
        outer_conf.write_text('set -g status off\nset -g default-shell /bin/sh\nset -g prefix None\n'
                              'set -s escape-time 0\nset -g remain-on-exit on\n'
                              f'set -s extended-keys {"always" if extended != "off" else "off"}\n')
        self.raw(self.inner, '-f', str(conf), 'new-session', '-d', '-s', 'main', '-x', str(cols), '-y', str(rows))
        self.raw(self.outer, '-f', str(outer_conf), 'new-session', '-d', '-s', 'term', '-x', str(cols), '-y', str(rows),
                 f'exec tmux -N -S {shlex.quote(self.inner)} attach -t main')
        self.until(lambda: self.tm('list-clients', '-F', '#{client_name}'), 'client attached')

    def raw(self, sock, *args, check=True, timeout=15):
        p = subprocess.run(['tmux', '-S', sock, *args], env=self.env, cwd=self.home,
                           capture_output=True, text=True, timeout=timeout)
        if check and p.returncode:
            raise RuntimeError(f'{args}: {p.stderr.strip()}')
        return p.stdout.rstrip('\n')

    def tm(self, *args, check=True):
        return self.raw(self.inner, '-N', *args, check=check)

    # ---- the terminal ----
    def keys(self, *names):
        self.raw(self.outer, '-N', 'send-keys', '-t', 'term', *names)

    def type(self, text):
        if text.endswith(';'):
            text = text[:-1] + '\\;'        # tmux would take it for the end of the command
        self.raw(self.outer, '-N', 'send-keys', '-t', 'term', '-l', '--', text)

    def screen(self, colour=False):
        return self.raw(self.outer, '-N', 'capture-pane', '-p', *(['-e'] if colour else []), '-t', 'term')

    def until(self, probe, what, timeout=6):
        end = time.monotonic() + timeout
        while True:
            value = probe()
            if value:
                return value
            if time.monotonic() > end:
                raise AssertionError(f'timed out: {what}\n' + self.screen())
            time.sleep(.03)

    def see(self, text, timeout=6):
        return self.until(lambda: (s := self.screen()) and text in s and s, f'screen shows {text!r}', timeout)

    def gone(self, text, timeout=6):
        return self.until(lambda: text not in (s := self.screen()) and (s or ' '), f'screen drops {text!r}', timeout)

    # ---- the inner server ----
    @property
    def client(self):
        return self.tm('list-clients', '-F', '#{client_name}').splitlines()[0]

    def focus(self):
        return self.tm('list-clients', '-F', '#{session_name} #{pane_id}').splitlines()[0].split(' ')

    def panes(self):
        return self.tm('list-panes', '-a', '-F', '#{pane_id}').split()

    def stop(self):
        for sock in (self.outer, self.inner):
            self.raw(sock, '-N', 'kill-server', check=False)
        shutil.rmtree(self.dir, ignore_errors=True)
