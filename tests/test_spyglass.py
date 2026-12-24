#!/usr/bin/env python3
"""End-to-end tests: python3 -B tests/test_spyglass.py [-v] [Class.test]

Real tmux, fzf and rg on private sockets; see harness.py. Two groups of tests
need software this repository does not ship and are skipped without it:

  SPYGLASS_TEST_PLUGIN=<checkout>   the tmux-soft-close plugin
  SPYGLASS_TEST_SCRIPT=<file>       a soft-close.py taking "close <socket> pane
                                    <pane> <client>" and "undo <socket> <client> _<heads>"
"""
import os
import re
import subprocess
import sys
import time
import unittest
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from harness import ROOT, Lab  # noqa: E402

PLUGIN = os.environ.get('SPYGLASS_TEST_PLUGIN')
SCRIPT = os.environ.get('SPYGLASS_TEST_SCRIPT')
BOX = re.compile(r'│(.*)│')

# A stand-in soft close: like the real ones it acts only on the client's current pane.
CLOSER = '''#!/bin/sh
socket=$1 pane=$2 client=$3
t() { tmux -N -S "$socket" "$@"; }
echo "$pane $client" >> "$0.log"
[ "$(t display-message -p -c "$client" '#{pane_id}')" = "$pane" ] || { echo 'focus changed'; exit 1; }
t has-session -t =parked 2>/dev/null || t new-session -d -s parked \\; set -t parked @soft-close-pending 1
t break-pane -d -s "$pane" -t parked:
'''


class Case(unittest.TestCase):
    extended = 'off'
    size = (180, 50)

    def setUp(self):
        self.lab = Lab(*self.size, extended=self.extended)
        self.addCleanup(self.lab.stop)
        self.tm, self.keys, self.type, self.see = self.lab.tm, self.lab.keys, self.lab.type, self.lab.see
        self.tm('bind', '-T', 'prefix', 'g', 'run-shell', '-b',
                f"'{ROOT}/scripts/open.sh' #{{q:socket_path}} #{{q:client_name}} #{{q:pane_id}}")
        self.setup_panes()

    def setup_panes(self):
        """api: a two-pane window and a one-pane window; web: one pane; main: the client."""
        tm = self.tm
        tm('new-session', '-d', '-s', 'api', '-n', 'edit')
        tm('split-window', '-t', 'api:0')
        tm('new-window', '-t', 'api', '-n', 'logs')
        tm('new-session', '-d', '-s', 'web', '-n', 'serve')

    def closer(self):
        path = self.lab.dir / 'closer'
        path.write_text(CLOSER)
        path.chmod(0o755)
        self.tm('set', '-g', '@spyglass-close-command', f'{path} {{socket}} {{pane}} {{client}}')
        return Path(f'{path}.log')

    def fill(self, target, text):
        """Put text in a pane (they run cat, and echo is on)."""
        file = self.lab.dir / 'fill'
        file.write_text(text)
        self.tm('respawn-pane', '-k', '-t', target, f"cat '{file}'; exec cat")
        last = [re.sub(r'\x1b\[[\d;]*m', '', l) for l in text.splitlines() if l.strip()][-1][:40]
        self.lab.until(lambda: last in self.tm('capture-pane', '-p', '-S', '-', '-t', target), 'pane filled')
        self.lab.until(lambda: self.tm('display', '-p', '-t', target, '#{pane_current_command}') == 'cat', 'cat')

    def open(self):
        self.keys('C-b', 'g')
        self.see('jump/new')

    # ---- reading the popup ----
    def popup(self):
        """(list side, preview side) of the popup as lists of lines."""
        left, right = [], []
        for line in self.lab.screen().splitlines():
            m = BOX.search(line)
            if m:
                a, _, b = m[1].partition('│')
                left.append(a.rstrip())
                right.append(b.rstrip())
        return left, right

    def prompt(self):
        left = self.popup()[0]
        return left[0].strip() if left else ''

    def rows(self):
        """The list rows below the header, with the pointer kept."""
        rows = self.popup()[0][1:]
        return [r for r in rows if r.strip() and not r.startswith('  M-') and
                not re.match(r'  (enter|esc|C-|not|closed|ignored)', r)]

    def current(self):
        return next((r.strip('▌ ') for r in self.rows() if r.startswith('▌')), '')

    def wait_row(self, text):
        return self.lab.until(lambda: text in self.current(), f'row {text!r} highlighted')

    def wait_rows(self, *texts):
        want = list(texts)

        def probe():
            got = [' '.join(r.strip('▌ ').split()) for r in self.rows()]
            return len(got) == len(want) and all(g.startswith(w) for g, w in zip(got, want))
        try:
            self.lab.until(probe, 'rows')
        except AssertionError:
            self.fail(f'wanted {want}, have {self.rows()}\n' + self.lab.screen())

    def closed(self):
        self.lab.gone(' spyglass ')

    def preview(self):
        return '\n'.join(self.popup()[1])

    def see_preview(self, text):
        return self.lab.until(lambda: text in self.preview(), f'preview shows {text!r}')


class Picking(Case):
    def test_accordion_and_header_skipping(self):
        self.open()
        self.wait_rows('api', '0.0 edit', '0.1 edit', '1 logs', 'main', '0 ', 'web', '0 serve')
        self.assertTrue(self.current().endswith('●'))         # starts on the pane it was opened from
        seen = []
        for _ in range(5):
            self.keys('Down')
            time.sleep(.25)
            seen.append(self.current().split()[1])
        self.assertEqual(seen[:4], ['serve', 'edit', 'edit', 'logs'])
        self.assertTrue(self.current().endswith('●'))
        self.keys('Up')
        self.wait_row('logs')
        for _ in range(3):
            self.keys('Up')
            time.sleep(.2)
        self.wait_row('serve')                                # wrapped over the first header
        self.keys('Enter')
        self.closed()
        self.assertEqual(self.lab.focus()[0], 'web')

    def test_popup_size_and_preview_share(self):
        self.open()
        lines = [l for l in self.lab.screen().splitlines() if ' spyglass ' in l]
        width = len(lines[0].strip())
        self.assertAlmostEqual(width, 144, delta=2)
        left, right = self.popup()
        self.assertAlmostEqual(len(left) + 2, 40, delta=1)
        line = next(BOX.search(l)[1] for l in self.lab.screen().splitlines() if 'panes >' in l)
        self.assertAlmostEqual(len(line.partition('│')[2]) / 142, .6, delta=.04)

    def test_filter_keeps_sessions_whole(self):
        self.open()
        self.type('api')
        self.wait_rows('api', '0.0 edit', '0.1 edit', '1 logs')
        self.keys('C-u')
        self.type('logs')
        self.wait_rows('api', '1 logs')
        self.keys('C-u')
        self.type('api | serve')
        self.lab.until(lambda: len(self.rows()) == 6, 'both sessions')
        names = [r.strip('▌ ').split()[0] for r in self.rows()]
        self.assertEqual(sorted(n for n in names if n in ('api', 'web')), ['api', 'web'])

    def test_enter_right_after_typing_uses_what_was_typed(self):
        self.open()
        self.keys('l', 'o', 'g', 's', 'Enter')
        self.closed()
        self.assertEqual(self.tm('display', '-p', '-c', self.lab.client, '#{session_name}:#{window_name}'), 'api:logs')

    def test_escape_cancels_and_leaves_nothing_behind(self):
        self.open()
        self.type('api')
        self.keys('Escape')
        self.closed()
        self.assertEqual(self.lab.focus()[0], 'main')
        self.lab.until(lambda: not os.listdir(self.lab.run), 'temporary files removed')

    def test_pending_work_is_hidden(self):
        self.tm('set', '-t', 'web', '@tmux_close_pending', 'token')
        self.tm('set', '-t', 'api', '@soft-close-pending', '1')
        self.open()
        self.wait_rows('main', '0 ')

    def test_preview_keeps_colour(self):
        self.fill('web:0', '\033[31mcrimson\033[0m text\n')
        self.open()
        self.keys('Down')
        self.see_preview('crimson')
        line = next(l for l in self.lab.screen(colour=True).splitlines() if 'crimson' in l)
        self.assertRegex(line, r'\x1b\[(?:\d+;)*31m(?:\x1b\[[\d;]*m)*crimson')

    def test_odd_names(self):
        self.tm('new-session', '-d', '-s', "it's $(touch x) \"q\"", '-n', '`id`; #{pane_id}')
        self.open()
        self.type("it's")
        self.wait_row('`id`')
        self.keys('Enter')
        self.closed()
        self.assertEqual(self.tm('display', '-p', '-c', self.lab.client, '#{session_name}'), "it's $(touch x) \"q\"")
        self.assertFalse((self.lab.home / 'x').exists())


class Creating(Case):
    def setup_panes(self):
        super().setup_panes()
        self.repo = self.lab.home / "team's work"
        self.repo.mkdir()
        shim = self.lab.dir / 'zoxide'
        shim.write_text('#!/bin/sh\nprintf "%s\\n" "$*" >> "$HOME/queries"\n'
                        'case $2 in api|"new app"|-l) echo "$HOME/team\'s work" ;; stale) echo /nowhere ;; *) exit 1 ;; esac\n')
        shim.chmod(0o755)
        self.tm('set-environment', '-g', 'PATH', f"{self.lab.dir}:{os.environ['PATH']}")

    def start_path(self):
        return self.tm('display', '-p', '-c', self.lab.client, '#{pane_start_path}')

    def test_enter_without_match_creates(self):
        self.open()
        self.type('new app')
        self.see('no match: Enter creates session "new app"')
        self.keys('Enter')
        self.closed()
        self.lab.until(lambda: self.lab.focus()[0] == 'new', 'switched')
        self.assertEqual(self.tm('display', '-p', '-c', self.lab.client, '#{session_name}'), 'new app')
        self.assertEqual(self.start_path(), str(self.repo))

    def test_ctrl_space_forces_and_falls_back_home(self):
        for name in ('ap', 'stale', '-l'):
            self.open()
            self.type(name)
            time.sleep(.3)
            self.keys('C-Space')
            self.closed()
            self.lab.until(lambda: self.lab.focus()[0] == name, 'switched')
            self.assertEqual(self.start_path(), str(self.lab.home))
        self.assertEqual((self.lab.home / 'queries').read_text(), 'query ap\nquery stale\n')

    def test_ctrl_space_refuses_an_existing_name(self):
        self.open()
        self.type('api')
        self.keys('C-Space')
        self.see("session 'api' already exists")
        self.assertEqual(self.lab.focus()[0], 'main')
        self.assertEqual(self.tm('list-sessions', '-F', '#{session_name}').split(), ['api', 'main', 'web'])


class Closing(Case):
    def test_close_refreshes_in_place(self):
        log = self.closer()
        self.open()
        self.type('api')
        self.wait_rows('api', '0.0 edit', '0.1 edit', '1 logs')
        self.keys('Up', 'Up', 'Up', 'Up')
        time.sleep(.4)
        while not self.current().startswith('0.0'):
            self.keys('Up')
            time.sleep(.2)
        gone = self.tm('display', '-p', '-t', 'api:0.0', '#{pane_id}')
        self.keys('M-BSpace')
        self.see('closed: your undo key brings it back')
        self.wait_rows('api', '0 edit', '1 logs')
        self.wait_row('0   edit')                              # the neighbour, not the top
        self.assertEqual(self.prompt(), 'panes > api')         # query kept
        self.assertEqual(log.read_text(), f'{gone} {self.lab.client}\n')
        self.assertIn(gone, self.lab.panes())                  # alive
        self.assertEqual(self.lab.focus()[0], 'main')          # the client is back where it was
        self.assertEqual(self.tm('display', '-p', '-t', 'api:', '#{window_name}'), 'logs')

    def test_without_a_soft_close_nothing_is_closed(self):
        before = self.lab.panes()
        self.open()
        self.keys('Down')
        self.wait_row('serve')
        self.keys('M-BSpace')
        self.see('not closed: no soft close')
        self.assertEqual(self.lab.panes(), before)

    def test_a_refusal_is_reported(self):
        self.tm('set', '-g', '@spyglass-close-command', 'echo too precious to close; exit 3')
        before = self.lab.panes()
        self.open()
        self.keys('Down')
        self.wait_row('serve')
        self.keys('M-BSpace')
        self.see('not closed: too precious to close')
        self.assertEqual(self.lab.panes(), before)
        self.wait_row('serve')

    def test_plain_backspace_only_edits(self):
        log = self.closer()
        self.open()
        self.type('web')
        self.wait_row('serve')
        for left in ('we', 'w', '', '', ''):
            self.keys('BSpace')
            self.lab.until(lambda: self.prompt() == f'panes > {left}'.strip(), 'query edited')
        self.lab.until(lambda: len(self.rows()) == 8, 'every pane listed')
        self.assertFalse(log.exists())

    def test_ctrl_backspace_as_control_h(self):
        log = self.closer()
        self.open()
        self.type('logs')
        self.wait_row('logs')
        self.keys('-H', '08')
        self.lab.until(log.exists, 'closed')
        self.see('no match')
        self.assertEqual(self.prompt(), 'panes > logs')

    def test_backspace_option_control_h_still_edits(self):
        # With this option tmux sends plain Backspace as ^H, the byte many terminals use for Ctrl+Backspace.
        self.tm('set', '-s', 'backspace', 'C-h')
        log = self.closer()
        self.open()
        self.type('web')
        self.wait_row('serve')
        self.keys('BSpace')
        self.lab.until(lambda: self.prompt() == 'panes > we', 'query edited')
        self.assertFalse(log.exists())

    def test_closing_a_file_row_is_refused(self):
        log = self.closer()
        d = self.lab.home / 'src'
        d.mkdir()
        (d / 'one.txt').write_text('needle\n')
        self.tm('respawn-pane', '-k', '-t', 'web:0', '-c', str(d), 'cat')
        self.open()
        self.keys('C-r', 'M-s')
        self.see('files >')
        self.type('needle')
        self.wait_row('one.txt')
        self.keys('M-BSpace')
        self.see('nothing closed')
        self.assertFalse(log.exists())


class ClosingUnseen(Case):
    """Going to the pane to close it must not look like a visit to the user's hooks."""
    def setup_panes(self):
        super().setup_panes()
        self.tm('new-session', '-d', '-s', 'old')
        self.log = self.lab.dir / 'visits'
        self.log.write_text('')
        # Splits a session with one pane when a client comes to it, as some configurations do.
        script = self.lab.dir / 'visit'
        script.write_text(f"""#!/bin/sh
echo "$1" >> '{self.log}'
[ "$2" != 1 ] || tmux -N -S '{self.lab.inner}' split-window -t "$1:"
""")
        script.chmod(0o755)
        closer = self.lab.dir / 'closer'
        # Slow enough for the hook to come first; a lone pane closes its session, as the real tools do it.
        closer.write_text(CLOSER.replace('echo "$pane', 'sleep .4\necho "$pane', 1).replace('t has-session', """\
if [ "$(t display-message -p -t "$pane" '#{session_windows}#{window_panes}')" = 11 ]; then
    t set -t "$pane" @soft-close-pending 1
    t switch-client -c "$client" -t main
    exit
fi
t has-session""", 1))
        closer.chmod(0o755)
        self.tm('set', '-g', '@spyglass-close-command', f'{closer} {{socket}} {{pane}} {{client}}')
        self.tm('switch-client', '-c', self.lab.client, '-t', 'old')
        self.tm('switch-client', '-c', self.lab.client, '-t', 'main')
        self.tm('set-hook', '-g', 'client-session-changed',
                f"run-shell -b \"'{script}' '#{{session_name}}' '#{{window_panes}}'\"")
        self.hooks = self.tm('show-hooks', '-g')

    def last(self):
        return self.tm('display', '-p', '-c', self.lab.client, '#{client_last_session}')

    def close_row(self, query):
        self.open()
        self.type(query)
        self.wait_row(query)
        self.keys('M-BSpace')

    def finish(self):
        self.keys('Escape')
        self.closed()
        self.assertEqual(self.lab.focus()[0], 'main')
        self.assertEqual(self.last(), 'old')
        self.assertEqual(self.tm('show-hooks', '-g'), self.hooks)

    def test_only_pane_of_a_session(self):
        self.tm('split-window', '-d', '-t', 'main')     # nothing for the hook to do on the way back
        self.close_row('serve')
        self.see('closed: your undo')
        self.finish()
        self.assertEqual(self.tm('display', '-p', '-t', 'web:', '#{window_panes}'), '1')
        self.assertNotIn('web', self.log.read_text())

    def test_other_pane_and_a_refusal(self):
        shown = self.tm('display', '-p', '-t', 'api:', '#{window_id}')
        self.tm('select-window', '-t', 'api:edit')
        self.close_row('logs')
        self.see('closed: your undo')
        self.assertNotEqual(self.tm('display', '-p', '-t', 'api:', '#{window_id}'), shown)
        self.tm('set', '-g', '@spyglass-close-command', 'echo no; exit 1')
        self.keys('Escape')
        self.closed()
        self.close_row('serve')
        self.see('not closed: no')
        self.finish()
        self.assertEqual(self.log.read_text(), '')

    def test_an_alert_in_the_last_session_is_not_cleared(self):
        self.tm('set', '-g', 'monitor-bell', 'on')
        self.tm('respawn-pane', '-k', '-t', 'old:', "printf '\\a'; exec cat")
        bell = lambda: self.tm('display', '-p', '-t', 'old:', '#{window_bell_flag}')
        self.lab.until(lambda: bell() == '1', 'bell')
        self.close_row('logs')
        self.see('closed: your undo')
        self.keys('Escape')
        self.closed()
        self.assertEqual(bell(), '1')


class ClosingExtended(Closing):
    """The same with extended-keys on, where tmux would drop Ctrl+Backspace for fzf."""
    extended = 'on'

    def test_ctrl_backspace_as_extended_key(self):
        log = self.closer()
        for fmt in ('csi-u', 'xterm'):
            self.tm('set', '-s', 'extended-keys-format', fmt)
            self.open()
            self.type('api')
            self.lab.until(lambda: self.current(), 'a row')
            time.sleep(.3)
            before = len(log.read_text().splitlines()) if log.exists() else 0
            self.keys('-H', *'1b 5b 31 32 37 3b 35 75'.split())
            self.lab.until(lambda: log.exists() and len(log.read_text().splitlines()) == before + 1, 'closed once')
            self.see('closed: your undo')
            self.keys('Escape')
            self.closed()


@unittest.skipUnless(SCRIPT, 'SPYGLASS_TEST_SCRIPT is not set')
class ClosingWithScript(Case):
    def setup_panes(self):
        super().setup_panes()
        copy = self.lab.dir / 'soft close.py'
        copy.write_text(Path(SCRIPT).read_text())
        copy.chmod(0o755)
        self.tm('set', '-g', '@spyglass-close-command', f"'{copy}' close {{socket}} pane {{pane}} {{client}}")
        self.tm('bind', 'u', 'run-shell', f"'{copy}' undo #{{q:socket_path}} #{{q:client_name}} _#{{q:@close_heads}}")

    def visible(self):
        return self.tm('list-panes', '-a', '-f', '#{==:#{@tmux_close_pending},}', '-F', '#{pane_id}').split()

    def undo(self, pane):
        self.keys('C-b', 'u')
        self.lab.until(lambda: pane in self.visible(), 'pane restored')
        self.lab.until(lambda: self.lab.focus()[1] == pane, 'client on the restored pane')

    def close_row(self, row, pane):
        pid = self.tm('display', '-p', '-t', pane, '#{pane_pid}')
        self.wait_row(row)
        self.keys('M-BSpace')
        self.lab.until(lambda: pane not in self.visible(), 'pane parked')
        self.see('closed: your undo')
        self.assertEqual(self.tm('display', '-p', '-t', pane, '#{pane_pid}'), pid)

    def test_other_pane(self):
        pane = self.tm('display', '-p', '-t', 'api:1', '#{pane_id}')
        self.open()
        self.type('logs')
        self.close_row('logs', pane)
        self.keys('Escape')
        self.closed()
        self.assertEqual(self.lab.focus()[0], 'main')
        self.undo(pane)

    def test_split_pane_returns_to_its_window(self):
        pane = self.tm('display', '-p', '-t', 'api:0.1', '#{pane_id}')
        self.tm('resize-window', '-t', 'api:0', '-x', str(self.size[0]), '-y', str(self.size[1] - 1))
        layout = self.tm('display', '-p', '-t', 'api:0', '#{window_layout}')
        self.open()
        self.type('edit')
        self.lab.until(lambda: len(self.rows()) == 3, 'filtered')
        if not self.current().startswith('0.1'):
            self.keys('Down')
        self.close_row('0.1', pane)
        self.keys('Escape')
        self.closed()
        self.undo(pane)
        self.assertEqual(self.tm('display', '-p', '-t', 'api:0', '#{window_layout}').split(',', 1)[1],
                         layout.split(',', 1)[1])

    def test_the_pane_the_popup_was_opened_from(self):
        self.tm('split-window', '-t', 'main')
        pane = self.lab.focus()[1]
        self.open()
        self.close_row('●', pane)
        self.assertIn(' spyglass ', self.lab.screen())         # the popup survives
        self.keys('Escape')
        self.closed()
        self.assertEqual(self.lab.focus()[0], 'main')
        self.undo(pane)

    def test_last_pane_of_the_only_free_sessions(self):
        # Closing it closes the session: first another one, then the one the popup sits on.
        web = self.tm('display', '-p', '-t', 'web:', '#{pane_id}')
        self.open()
        self.type('serve')
        self.close_row('serve', web)
        self.keys('C-u')
        home = self.tm('display', '-p', '-t', 'main:', '#{pane_id}')
        self.wait_row('●')
        self.close_row('●', home)
        self.keys('Escape')
        self.closed()
        self.assertEqual(self.lab.focus()[0], 'api')
        self.undo(home)
        self.undo(web)

    def test_two_closes_undo_in_reverse(self):
        self.open()
        self.type('api')
        self.lab.until(lambda: len(self.rows()) == 4, 'filtered')
        parked = []
        for _ in range(2):
            before = set(self.visible())
            self.keys('M-BSpace')
            self.lab.until(lambda: len(self.visible()) == len(before) - 1, 'parked')
            parked += before - set(self.visible())
            time.sleep(.5)
        self.keys('Escape')
        self.closed()
        self.undo(parked[1])
        self.undo(parked[0])

    def test_shared_session_is_refused_with_the_reason(self):
        other = subprocess.Popen(['tmux', '-N', '-S', self.lab.inner, '-C', 'attach', '-t', 'web'],
                                 env=self.lab.env, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL)
        self.addCleanup(lambda: (other.stdin.close(), other.wait(5)))
        self.lab.until(lambda: len(self.tm('list-clients').splitlines()) == 2, 'second client')
        web = self.tm('display', '-p', '-t', 'web:', '#{pane_id}')
        self.keys('C-b', 'g')
        self.see('jump/new')
        self.type('serve')
        self.wait_row('serve')
        self.keys('M-BSpace')
        self.see('not closed: ')
        self.assertIn('shared', self.lab.screen())
        self.assertIn(web, self.visible())


@unittest.skipUnless(PLUGIN, 'SPYGLASS_TEST_PLUGIN is not set')
class ClosingWithPlugin(Case):
    def setup_panes(self):
        super().setup_panes()
        self.tm('set', '-g', '@soft-close-pane-key', 'X')
        self.tm('set', '-g', '@soft-close-undo-key', 'u')
        subprocess.run([f'{PLUGIN}/soft_close.tmux', self.lab.inner], env=self.lab.env, check=True)
        self.lab.until(lambda: 'soft-close' in self.tm('list-keys', '-T', 'prefix', 'X', check=False), 'plugin bound')

    def test_close_and_undo(self):
        for query, target in (('0.1 edit', 'api:0.1'), ('serve', 'web:')):
            pane = self.tm('display', '-p', '-t', target, '#{pane_id}')
            self.open()
            self.type(query)
            self.wait_row(query.split()[0])
            self.keys('M-BSpace')
            self.see('closed: your undo')
            self.assertNotIn(pane, self.visible())
            self.assertIn(pane, self.lab.panes())
            self.keys('Escape')
            self.closed()
            self.assertEqual(self.lab.focus()[0], 'main')
            self.keys('C-b', 'u')
            self.lab.until(lambda: pane in self.visible(), 'restored')
            self.tm('switch-client', '-c', self.lab.client, '-t', 'main')

    def visible(self):
        return self.tm('list-panes', '-a', '-f', '#{==:#{@soft-close-pending},}', '-F', '#{pane_id}').split()


class Searching(Case):
    def setup_panes(self):
        super().setup_panes()
        body = [f'line {n}' for n in range(400)]
        body[20] = 'first NEEDLE and needle again'
        body[200] = '\033[32mgreen needle\033[0m here'
        body[390] = 'needles at the end'
        self.fill('web:0', '\n'.join(body) + '\n')
        self.fill('api:1', 'a needle\n-x --files $(touch pwned) `id` \'q\' "d" | & ; \\\n')

    def search(self, query):
        self.open()
        self.keys('C-r')
        self.see('search >')
        self.type(query)

    def test_match_is_in_view_and_steps_wrap(self):
        self.search('needle')
        self.wait_rows('api', '1 logs cat 1', 'web', '0 serve cat 4')
        self.keys('Down')
        self.wait_row('serve')
        self.see_preview('match 1/4')
        self.see_preview('first NEEDLE and needle again')
        for want, text in ((2, 'line 21'), (3, 'green needle here'), (4, 'needles at the end'), (1, 'first NEEDLE')):
            self.keys('M-n')
            self.see_preview(f'match {want}/4')
            self.see_preview(text)
            self.wait_row('serve')
        self.keys('M-p')
        self.see_preview('match 4/4')
        self.keys('M-p')
        self.see_preview('green needle here')

    def test_highlighting(self):
        self.search('needle')
        self.wait_row('logs')
        self.keys('Down')
        self.wait_row('serve')
        self.see_preview('match 1/4')

        def line(text):
            return next(l for l in self.lab.screen(colour=True).splitlines() if text in re.sub(r'\x1b\[[\d;]*m', '', l))
        got = line('first NEEDLE')
        self.assertRegex(got, r'41m(?:\x1b\[[\d;]*m)*NEEDLE')                   # the current match
        self.assertRegex(got, r'43m(?:\x1b\[[\d;]*m)*needle')                   # another one
        self.keys('M-n')
        self.see_preview('match 2/4')
        got = line('first NEEDLE')
        self.assertRegex(got, r'43m(?:\x1b\[[\d;]*m)*NEEDLE')
        self.assertRegex(got, r'41m(?:\x1b\[[\d;]*m)*needle')
        self.keys('M-n')
        self.see_preview('match 3/4')
        self.assertRegex(line('green needle'), r'32m(?:\x1b\[[\d;]*m)*green ')   # its own colour stays

    def test_enter_lands_on_the_match(self):
        self.tm('set', '-g', 'mode-keys', 'vi')
        self.search('needle')
        self.wait_row('logs')
        self.keys('Down')
        self.wait_row('serve')
        self.see_preview('match 1/4')
        self.keys('M-n', 'M-n')
        self.see_preview('match 3/4')
        self.keys('Enter')
        self.closed()
        get = lambda f: self.tm('display', '-p', '-t', 'web:', f)
        self.lab.until(lambda: get('#{copy_cursor_word}') == 'needle', 'cursor on the match')
        self.assertEqual(get('#{copy_cursor_line}'), 'green needle here')
        self.assertEqual(get('#{copy_cursor_x}'), '6')
        self.see('green needle here')
        self.assertEqual(get('#{search_present}'), '1')
        self.tm('send-keys', '-t', 'web:', '-X', 'search-again')
        self.assertEqual(get('#{copy_cursor_line}'), 'needles at the end')

    def test_toggles(self):
        self.search('NEEDLE')
        self.wait_rows('api', '1 logs cat 1', 'web', '0 serve cat 4')
        self.keys('M-c')
        self.see('case:exact')
        self.wait_rows('web', '0 serve cat 1')
        self.keys('M-c')
        self.see('case:any')
        self.keys('M-w')
        self.see('word:on')
        self.wait_rows('api', '1 logs cat 1', 'web', '0 serve cat 3')
        self.keys('M-w', 'C-u')
        self.type('ne+dle|line 39[0-9]$')
        self.wait_rows('api', '1 logs cat 1', 'web', '0 serve cat 13')
        self.keys('M-r')
        self.see('fixed')
        self.see('no pane contains it')

    def test_pcre2(self):
        self.search(r'(?<=green )needle(?= here)')
        self.wait_rows('web', '0 serve cat 1')

    def test_bad_regex_is_an_error_not_a_stale_list(self):
        self.search('needle')
        self.wait_rows('api', '1 logs cat 1', 'web', '0 serve cat 4')
        self.type('(')
        self.see('regex: missing closing parenthesis')
        self.assertEqual(len(self.rows()), 1)
        self.keys('Enter', 'M-n', 'M-BSpace')
        time.sleep(.4)
        self.assertIn('regex: missing', self.lab.screen())
        self.type('x)?')
        self.wait_rows('api', '1 logs cat 1', 'web', '0 serve cat 4')

    def test_query_is_data(self):
        self.open()
        self.keys('C-r', 'M-r')
        self.see('fixed')
        for query in ('-x --files', '$(touch pwned)', '`id`', "'q' \"d\"", '| & ;', '; \\'):
            self.keys('C-u')
            self.type(query)
            self.wait_rows('api', '1 logs cat 1')
            self.see_preview('match 1/1')
        self.assertEqual(list(self.lab.home.rglob('pwned')), [])
        self.keys('C-u')
        self.type('--files')
        self.wait_rows('api', '1 logs cat 1')

    def test_backspace_on_empty_and_toggle_go_back(self):
        self.search('ab')
        self.keys('BSpace', 'BSpace')
        self.lab.until(lambda: self.prompt() == 'search >', 'empty query')
        self.lab.until(lambda: len(self.rows()) == 8, 'every pane listed')
        self.keys('BSpace')
        self.lab.until(lambda: self.prompt() == 'panes >', 'back')
        self.keys('C-r')
        self.see('search >')
        self.keys('C-r')
        self.see('panes >')

    def test_long_line_scrolls_sideways(self):
        self.fill('api:1', 'x' * 150 + 'farneedle' + 'y' * 15 + '\n')
        self.search('farneedle')
        self.see_preview('farneedle')

    def wrapped(self, width):
        """serve, `width` wide: 'split needle' crosses a wrap on the second of three hits."""
        self.tm('resize-window', '-t', 'web:0', '-x', str(width), '-y', '49')
        self.fill('web:0', 'one split needle\n' + 'plain\n' * 100 +
                  'x' * (width - 9) + '\033[32mgo split needle on\033[0m   \n' + 'plain\n' * 100 + 'last split needle\n')

    def current_hit(self):
        """What is drawn as the current match, one string for each row."""
        return re.findall(r'41m([^\x1b]*)', self.lab.screen(colour=True))

    def test_match_across_a_wrap(self):
        # The pane is wider than the preview: the hit is drawn in one piece.
        self.tm('set', '-g', 'mode-keys', 'vi')
        self.wrapped(180)
        self.search('split needle')
        self.wait_rows('web', '0 serve cat 3')
        self.see_preview('match 1/3')
        self.keys('M-n')
        self.see_preview('match 2/3')
        self.see_preview('xxgo split needle on')
        self.assertEqual(self.current_hit(), ['split needle'])
        self.assertRegex(self.lab.screen(colour=True), r'32m(?:\x1b\[[\d;]*m)*go ')     # its colour stays
        self.keys('M-n')
        self.see_preview('match 3/3')
        self.see_preview('last split needle')
        self.assertEqual(self.current_hit(), ['split needle'])
        self.keys('M-p')
        self.see_preview('match 2/3')
        self.keys('Enter')
        self.closed()
        get = lambda f: self.tm('display', '-p', '-t', 'web:', f)
        self.lab.until(lambda: get('#{copy_cursor_x}') == '174', 'cursor on the match')
        self.assertTrue(get('#{copy_cursor_word}').startswith('split'))
        self.assertEqual(get('#{search_present}'), '1')

    def test_match_across_a_wrap_in_a_narrow_pane(self):
        # Rows fit the preview: they stay as the pane shows them, both parts marked.
        self.wrapped(60)
        self.search('split needle')
        self.wait_rows('web', '0 serve cat 3')
        self.keys('M-n')
        self.see_preview('match 2/3')
        self.see_preview('xxgo split')
        self.assertEqual([h.strip() for h in self.current_hit()], ['split', 'needle'])
        self.keys('C-u')
        self.type('xgo split needle on$')            # blanks after it do not count
        self.see_preview('match 1/1')

    def test_wrapped_match_survives_a_changed_pane(self):
        self.wrapped(180)
        self.search('go split needle')
        self.see_preview('match 1/1')
        self.tm('respawn-pane', '-k', '-t', 'web:0', 'cat')
        self.keys('M-n')
        time.sleep(.5)
        self.see_preview('xxgo split needle on')
        self.assertEqual(self.current_hit(), ['go split needle'])

    def test_saved_screen_behind_an_application(self):
        self.tm('respawn-pane', '-k', '-t', 'web:0', "printf 'shell needle\\n\\033[?1049happ\\n'; cat")
        self.lab.until(lambda: self.tm('display', '-p', '-t', 'web:', '#{alternate_on}') == '1', 'alternate screen')
        self.search('shell needle')
        self.see_preview('screen behind the app')
        self.see_preview('shell needle')


class Files(Case):
    def setup_panes(self):
        super().setup_panes()
        self.root = self.lab.home / 'proj'
        for rel, text in {'a.txt': 'x\nneedle one\nneedle two\n', '.hidden/h.txt': 'needle\n',
                          'ignored.log': 'needle\n', 'sub/deep.txt': '\n' * 120 + 'deep needle\n',
                          '.gitignore': '*.log\n', '.git/config': 'needle\n'}.items():
            path = self.root / rel
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text)
        (self.root / '.git/HEAD').write_text('ref: refs/heads/main\n')
        (self.lab.home / 'outside.txt').write_text('needle\n')
        for target, cwd in (('web:0', self.root), ('api:1', self.root / 'sub')):
            self.tm('respawn-pane', '-k', '-t', target, '-c', str(cwd), 'cat')
        self.lab.until(lambda: self.tm('display', '-p', '-t', 'web:0', '#{pane_current_path}') == str(self.root), 'cwd')
        self.open()
        self.keys('C-r', 'M-s')
        self.see('files >')

    def test_defaults_and_both_toggles(self):
        self.type('needle')
        self.see('hidden:on')
        self.see('ignored:off')
        base = ('api', '1 logs', 'deep.txt 1', 'web', '0 serve')
        self.wait_rows(*base, '.hidden/h.txt 1', 'a.txt 2')
        self.see('1 dir, skipped ~')
        self.keys('M-i')
        self.see('ignored:on')
        self.wait_rows(*base, '.hidden/h.txt 1', 'a.txt 2', 'ignored.log 1')   # never .git
        self.keys('M-h')
        self.see('hidden:off')
        self.wait_rows(*base, 'a.txt 2', 'ignored.log 1')
        self.keys('M-i')
        self.see('ignored:off')
        self.wait_rows(*base, 'a.txt 2')

    def test_preview_steps_and_jump(self):
        self.type('needle')
        self.wait_row('deep.txt')
        self.see_preview('deep.txt:121')
        self.see_preview('deep needle')
        self.keys('Down', 'Down')
        self.wait_row('a.txt')
        self.see_preview('match 1/2')
        self.keys('M-n')
        self.see_preview('match 2/2')
        self.see_preview('a.txt:3')
        self.keys('M-n')
        self.see_preview('a.txt:2')
        self.keys('Enter')
        self.closed()
        self.assertEqual(self.lab.focus()[0], 'web')

    def test_bad_regex(self):
        self.type('[a')
        self.see('regex: missing terminating ]')

    def test_a_new_query_kills_the_old_rg(self):
        # A fake rg that never finishes on its own, so only a kill can end it.
        self.keys('Escape')
        self.closed()
        real = subprocess.run(['sh', '-c', 'command -v rg'], capture_output=True, text=True).stdout.strip()
        fake = self.lab.dir / 'rg'
        fake.write_text(f'#!/bin/sh\ncase "$*" in *slowquery*) echo $$ >> "{self.lab.dir}/pids"; exec sleep 60 ;; esac\n'
                        f'exec {real} "$@"\n')
        fake.chmod(0o755)
        self.tm('set-environment', '-g', 'PATH', f"{self.lab.dir}:{os.environ['PATH']}")
        self.open()
        self.keys('C-r', 'M-s')
        self.see('files >')
        self.type('slowquery')
        pids = self.lab.dir / 'pids'
        self.lab.until(lambda: pids.exists() and pids.read_text().strip(), 'slow rg started')
        started = time.monotonic()
        self.keys('C-u')
        self.type('needle')
        self.wait_row('deep.txt')
        self.assertLess(time.monotonic() - started, 3)
        for pid in pids.read_text().split():
            self.assertFalse(os.path.exists(f'/proc/{pid}'), 'the old rg still runs')

    def test_time_limit(self):
        self.keys('Escape')
        self.closed()
        fake = self.lab.dir / 'rg'
        fake.write_text('#!/bin/sh\ncase "$*" in *--pcre2-version*) exit 0 ;; esac\nexec sleep 60\n')
        fake.chmod(0o755)
        self.tm('set-environment', '-g', 'PATH', f"{self.lab.dir}:{os.environ['PATH']}")
        self.tm('set', '-g', '@spyglass-timeout', '1')
        self.open()
        self.keys('C-r', 'M-s')
        self.see('files >')
        self.type('needle')
        self.see('stopped after 1s')


    def test_result_cap(self):
        self.keys('Escape')
        self.closed()
        self.tm('set', '-g', '@spyglass-files-max', '1')
        self.open()
        self.keys('C-r', 'M-s')
        self.see('files >')
        self.type('needle')
        self.see('first 1 files only')
        self.assertEqual(len([r for r in self.rows() if '.txt' in r]), 1)


class ExtendedKeys(unittest.TestCase):
    def test_translation(self):
        sys.path.insert(0, str(ROOT / 'scripts'))
        import spyglass
        for raw, want in {b'\x1b[127;5u': b'\x08', b'\x1b[27;5;127~': b'\x08', b'\x1b[127;2u': b'\x7f',
                          b'\x1b[127;3u': b'\x1b\x7f', b'\x1b[13;2u': b'\r', b'\x1b[32;2u': b' ', b'\x1b[32;5u': b'\0',
                          b'\x1b[9;2u': b'\x1b[Z', b'\x1b[114;5u': b'\x12', b'\x1b[110;3u': b'\x1bn',
                          b'\x1b[A': b'\x1b[A', b'\x1b[1;5C': b'\x1b[1;5C', b'\x1b': b'\x1b'}.items():
            self.assertEqual(spyglass.CSI_U.sub(spyglass.legacy, b'a' + raw + b'b'), b'a' + want + b'b', raw)


class Plugin(Case):
    def load(self):
        pid = self.tm('display', '-p', '#{pid}')
        subprocess.run([str(ROOT / 'spyglass.tmux')], env={**self.lab.env, 'TMUX': f'{self.lab.inner},{pid},0'}, check=True)

    def binding(self, key):
        return self.tm('list-keys', '-T', 'prefix', key, check=False)

    def test_default_key_opens_the_popup(self):
        self.load()
        self.load()                                            # a config reload is quiet
        self.assertNotIn('already bound', self.lab.screen())
        self.keys('C-b', 'C-Space')
        self.see('jump/new')

    def test_an_existing_binding_wins(self):
        self.tm('bind', 'C-Space', 'display-message', 'mine')
        self.load()
        self.see('already bound')
        self.assertIn('mine', self.binding('C-Space'))
        self.tm('set', '-g', '@spyglass-force-key', 'on')
        self.load()
        self.assertIn('open.sh', self.binding('C-Space'))

    def test_key_option_and_none(self):
        self.tm('set', '-g', '@spyglass-key', 'none')
        self.load()
        self.assertEqual(self.binding('C-Space'), '')
        self.tm('set', '-g', '@spyglass-key', 'F')
        self.load()
        self.assertIn('open.sh', self.binding('F'))

    def test_options_are_read_at_open(self):
        for name, value in (('width', '50%'), ('height', '50%'), ('search-key', 'alt-g'), ('close-keys', 'alt-x,bspace')):
            self.tm('set', '-g', f'@spyglass-{name}', value)
        log = self.closer()
        self.keys('C-b', 'g')
        self.see('ignored: close key bspace')
        top = next(l for l in self.lab.screen().splitlines() if ' spyglass ' in l)
        self.assertAlmostEqual(len(top.strip()), 90, delta=2)
        self.type('web')
        self.wait_row('serve')
        self.keys('BSpace')
        self.lab.until(lambda: self.prompt() == 'panes > we', 'edited')
        self.assertFalse(log.exists())
        self.keys('C-u')
        self.type('logs')
        self.wait_row('logs')
        self.keys('M-x')
        self.lab.until(log.exists, 'closed')
        self.keys('M-g')
        self.see('search >')

    def test_launcher_size_arguments_from_nested_if_shell(self):
        self.tm('set', '-g', '@spyglass-width', '50%')
        self.tm('bind', 'n', 'if-shell', '-F', '1',
                f"if-shell -F 1 {{ run-shell -b '{ROOT}/scripts/open.sh #{{q:socket_path}} #{{q:client_name}} #{{q:pane_id}} 90% 70%' }}")
        self.keys('C-b', 'n')
        self.see('jump/new')
        top = next(l for l in self.lab.screen().splitlines() if ' spyglass ' in l)
        self.assertAlmostEqual(len(top.strip()), 162, delta=2)

    def test_missing_tools(self):
        bin = self.lab.dir / 'bin'
        bin.mkdir()
        for tool in ('tmux', 'sh', 'dirname', 'python3', 'cat'):
            path = subprocess.run(['sh', '-c', f'command -v {tool}'], capture_output=True, text=True).stdout.strip()
            (bin / tool).symlink_to(path)
        self.tm('set-environment', '-g', 'PATH', str(bin))
        self.keys('C-b', 'g')
        self.see('fzf is required')
        fzf = subprocess.run(['sh', '-c', 'command -v fzf'], capture_output=True, text=True).stdout.strip()
        (bin / 'fzf').symlink_to(fzf)
        self.tm('display-message', '-c', self.lab.client, '')
        self.open()
        self.keys('C-r')
        self.see('deep search needs ripgrep')


class Narrow(Case):
    size = (80, 40)

    def test_preview_moves_below(self):
        self.keys('C-b', 'g')
        self.see('jump/new')
        self.see('serve')
        self.keys('Down')
        self.see('▌   0   serve')


if __name__ == '__main__':
    unittest.main()
