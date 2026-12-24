#!/usr/bin/env python3
"""tmux-spyglass picker. Runs inside a display-popup opened by open.sh.

  spyglass.py run <socket> <client> <pane>   the picker itself
  spyglass.py cb <callback> [row key]        called back by fzf's key bindings

fzf only draws. It runs with its own matching disabled and asks this file for
the rows each time the query changes, which keeps every session in one piece.

Rows are "<display>\\t<key>", key = "<generation>:<type>:<argument>". The
generation names a file recording the query and toggles the row was made for,
so Enter can tell a stale list from a current one. Types: h session header,
d directory heading, i information, p pane, f file. Only p can be closed.

The query never enters a command string: it travels in fzf's FZF_QUERY
environment variable and reaches rg as one argument after -e.
"""
import bisect
import itertools
import json
import os
import re
import shlex
import shutil
import signal
import subprocess
import sys
import time
import unicodedata

ME = os.path.realpath(__file__)
HOME = os.path.expanduser('~')
PENDING = '#{&&:#{==:#{@tmux_close_pending},},#{==:#{@soft-close-pending},}}'
CAPTURE_AGE = 15         # seconds before pane text is captured again
MAX_PREVIEW_HITS = 5000  # matches of one pane or file that can be stepped through

OPTIONS = {
    'preview-window': 'right,60%,border-left,<50(down,60%,border-top)',
    'close-command': '',
    'close-focus': 'on',
    'debounce': '120',
    'files-max': '300',
    'timeout': '5',
}
KEYS = {
    'close': 'alt-bspace,ctrl-bspace',
    'create': 'ctrl-space',
    'search': 'ctrl-r',
    'next': 'alt-n',
    'prev': 'alt-p',
    'case': 'alt-c',
    'regex': 'alt-r',
    'word': 'alt-w',
    'scope': 'alt-s',
    'hidden': 'alt-h',
    'ignored': 'alt-i',
}
DEFAULT_STATE = dict(mode='panes', scope='panes', case=False, regex=True, word=False,
                     hidden=True, ignored=False)

RESET = '\x1b[0m'
SESSION, INDEX, HERE = '\x1b[1;36m', '\x1b[33m', '\x1b[1;32m'
DIM, COUNT, ERROR, NOTE = '\x1b[2m', '\x1b[35m', '\x1b[31m', '\x1b[1;33m'
ON = '\x1b[1;32m'
HIT, HIT_NOW = '\x1b[0;30;43m', '\x1b[0;1;97;41m'


class TmuxError(RuntimeError):
    pass


class Tmux:
    def __init__(self, socket):
        self.argv = ['tmux', '-u', '-N', '-S', socket]
        self.env = {k: v for k, v in os.environ.items() if k not in ('TMUX', 'TMUX_PANE')}

    def __call__(self, *args):
        p = subprocess.run([*self.argv, *args], env=self.env, stdin=subprocess.DEVNULL,
                           capture_output=True, timeout=10)
        if p.returncode:
            raise TmuxError(p.stderr.decode(errors='replace').strip() or f'{args[0]} failed')
        return p.stdout.decode(errors='replace').removesuffix('\n')

    def ok(self, *args):
        try:
            self(*args)
            return True
        except TmuxError:
            return False


def clean(text):
    return ''.join(c if c.isprintable() else ' ' for c in text)


# ---------------------------------------------------------------- session ----
class Picker:
    """State shared by the picker process and its callbacks, kept in a private directory."""

    def __init__(self, directory):
        self.dir = directory
        self.conf = self.read('conf')
        self.state = self.read('state')
        self.tm = Tmux(self.conf['socket'])
        self.client = self.conf['client']
        self.query = os.environ.get('FZF_QUERY', '')
        self.gen = str(os.getpid())
        self.rows = []
        self.closing = []    # the panes listed when a close began
        self.facts = ''      # shown in the header: roots, limits

    def path(self, name):
        return os.path.join(self.dir, name)

    def read(self, name, default=None):
        try:
            with open(self.path(name), encoding='utf-8', errors='surrogateescape') as f:
                return json.load(f)
        except (OSError, ValueError):
            return default

    def write(self, name, value):
        # fzf kills callbacks that a newer keystroke replaces: never leave half a file.
        tmp = self.path(f'{name}.{os.getpid()}')
        with open(tmp, 'w', encoding='utf-8', errors='surrogateescape') as f:
            json.dump(value, f)
        os.replace(tmp, self.path(name))

    # ---- panes ----
    def panes(self):
        out = self.tm('list-panes', '-a', '-f', PENDING, '-F', '\t'.join((
            '#{session_id}', '#{window_id}', '#{pane_id}', '#{window_index}', '#{pane_index}',
            '#{window_panes}', '#{alternate_on}', '#{pane_current_command}', '#{session_name}',
            '#{window_name}', '#{pane_current_path}')))
        result = []
        for line in out.split('\n'):
            f = line.split('\t', 10)
            if len(f) == 11 and f[0][:1] == '$' and f[2][:1] == '%':
                result.append(dict(zip(('sid', 'wid', 'pid', 'widx', 'pidx', 'count', 'alt', 'cmd',
                                        'session', 'window', 'cwd'), f)))
            elif result:
                result[-1]['cwd'] += '\n' + line     # a directory name with a newline
        return result

    def pane_text(self, p):
        index = f"{p['widx']}.{p['pidx']}" if p['count'] != '1' else p['widx']
        here = p['pid'] == self.conf['pane']
        name, cmd = clean(p['window']), clean(p['cmd'])
        text = f"  {INDEX}{index:<3}{RESET} {HERE if here else ''}{name}{RESET}"
        extra = [] if cmd == name else [cmd]
        cwd = short(p['cwd'])
        if cwd != '~':
            extra.append(clean('/'.join(cwd.split('/')[-2:]) if cwd.count('/') > 1 else cwd))
        if extra:
            text += f" {DIM}{'  '.join(extra)}{RESET}"
        return text + (f' {HERE}●{RESET}' if here else '')

    # ---- rows ----
    def add(self, kind, arg, text):
        self.rows.append((f'{self.gen}:{kind}:{arg}', text))

    def add_pane(self, p, suffix=''):
        self.add('p', f"{p['sid']}:{p['wid']}.{p['pid']}", self.pane_text(p) + suffix)

    def info(self, text, error=False):
        self.add('i', '', f'  {ERROR if error else DIM}{clean(text)}{RESET}')

    def grouped(self, panes):
        """Yield panes under a header row per session. Expects them grouped already."""
        last = None
        for p in panes:
            if p['sid'] != last:
                last = p['sid']
                self.add('h', last, f"{SESSION}{clean(p['session'])}{RESET}")
            yield p

    def build(self):
        """Make the rows for the current query; returns the index of the row to highlight."""
        panes = self.panes()
        self.order = [f"{p['sid']}:{p['wid']}.{p['pid']}" for p in panes]
        self.files = []
        best = None
        if self.state['mode'] == 'search' and self.query:
            if self.state['scope'] == 'files':
                self.search_files(panes)
            else:
                self.search_panes(panes)
        else:
            best = self.filter_panes(panes)
        targets = [i for i, (key, _) in enumerate(self.rows) if key.split(':')[1] in 'pf']
        want = self.read('want') or []
        keys = {self.rows[i][0].split(':', 2)[2]: i for i in targets}
        if best is None and not self.query:
            want = want + [o for o in self.order if o.endswith('.' + self.conf['pane'])]
        at = next((keys[w] for w in [*want, best] if w in keys), targets[0] if targets else 0)
        self.write(f'gen.{self.gen}', dict(query=self.query, state=self.state, files=self.files))
        return at

    def filter_panes(self, panes):
        if not self.query.strip():
            for p in self.grouped(panes):
                self.add_pane(p)
            return None
        text = ''.join('%d\t%s:%s.%s %s %s %s\n' % (
            n, clean(p['session']), p['widx'], p['pidx'], clean(p['window']), clean(p['cmd']),
            clean(short(p['cwd']))) for n, p in enumerate(panes))
        # fzf's own fuzzy matching, so the query syntax is the familiar one.
        p = subprocess.run(['fzf', '--delimiter=\t', '--nth=2..', '--filter=' + self.query],
                           input=text.encode(), stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                           env=fzf_env())
        ranked = [int(line.split(b'\t')[0]) for line in p.stdout.splitlines()]
        if not ranked:
            self.info(f'no match: Enter creates session "{self.query}"')
            return None
        # Sessions in order of their best match, the panes of each in tmux order.
        rank = {}
        for n in ranked:
            rank.setdefault(panes[n]['sid'], len(rank))
        for p in self.grouped(panes[n] for n in sorted(ranked, key=lambda n: (rank[panes[n]['sid']], n))):
            self.add_pane(p)
        top = panes[ranked[0]]
        return f"{top['sid']}:{top['wid']}.{top['pid']}"

    # ---- deep search ----
    def rg(self, *extra):
        s = self.state
        return ['rg', '--no-config', '--color=never', '--no-messages',
                '-P' if s['regex'] else '-F', '-s' if s['case'] else '-i',
                *(['-w'] if s['word'] else []), *extra, '-e', self.query, '--']

    def counts(self, argv, limit):
        """Run rg --count-matches; returns ([(path, count)], error, stopped early)."""
        import selectors
        found, tail, stopped = [], b'', ''
        with open(self.path(f'err.{self.gen}'), 'w+b') as err:
            p = subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=err)
            sel = selectors.DefaultSelector()
            sel.register(p.stdout, selectors.EVENT_READ)
            end = time.monotonic() + self.conf['timeout']
            while True:
                left = end - time.monotonic()
                if left <= 0:
                    stopped = f"stopped after {self.conf['timeout']:g}s"
                    break
                if not sel.select(left):
                    continue
                data = os.read(p.stdout.fileno(), 65536)
                if not data:
                    break
                *lines, tail = (tail + data).split(b'\n')
                # "<path>\0<count>": a newline in a path only garbles that one entry.
                for line in lines:
                    path, sep, count = line.partition(b'\0')
                    if sep and count.isdigit():
                        found.append((os.fsdecode(path), int(count)))
                if limit and len(found) >= limit:
                    del found[limit:]
                    stopped = f'first {limit} files only'
                    break
            if stopped:
                p.kill()
            p.stdout.close()
            code = p.wait()
            err.seek(0)
            message = err.read().decode(errors='replace')
        if not found and code == 2:
            return [], regex_error(message), ''
        return found, '', stopped

    def capture(self, panes):
        """Text of every pane: <pane>.n history and screen, <pane>.a the screen behind a full-screen app.

        Lines that the pane wrapped are joined, so a match may cross a wrap."""
        link = self.path('cap')
        have = {p['pid'] for p in panes}
        try:
            if time.time() - os.stat(link).st_mtime < CAPTURE_AGE and have <= {
                    n[:-2] for n in os.listdir(link)}:
                return link
        except OSError:
            pass
        old = os.path.realpath(link)
        for name in os.listdir(self.dir):        # left by captures that a keystroke cut short
            if name.startswith('cap.') and self.path(name) != old:
                shutil.rmtree(self.path(name), ignore_errors=True)
        new = self.path(f'cap.{self.gen}')
        os.mkdir(new)
        jobs = []
        seen = set()

        def finish(path, job):
            job.wait()
            # -J keeps blanks at line ends, which would keep "word$" from matching.
            with open(path, 'rb') as f:
                text = f.read()
            if b' \n' in text:
                with open(path, 'wb') as f:
                    f.write(b'\n'.join([line.rstrip(b' ') for line in text.split(b'\n')]))

        for p in panes:
            pid = p['pid']
            if pid in seen:
                continue
            seen.add(pid)
            for suffix, flags in (('n', ('-S', '-')), ('a', ('-a', '-q'))):
                if suffix == 'a' and p['alt'] != '1':
                    continue
                with open(f'{new}/{pid}.{suffix}', 'wb') as out:
                    jobs.append((out.name, subprocess.Popen(
                        [*self.tm.argv, 'capture-pane', '-p', '-J', *flags, '-t', pid], env=self.tm.env,
                        stdin=subprocess.DEVNULL, stdout=out, stderr=subprocess.DEVNULL)))
                if len(jobs) >= 8:
                    finish(*jobs.pop(0))
        for job in jobs:
            finish(*job)
        os.symlink(os.path.basename(new), link + '.new')
        os.replace(link + '.new', link)
        if old != link:
            shutil.rmtree(old, ignore_errors=True)
        return link

    def search_panes(self, panes):
        cap = os.path.realpath(self.capture(panes))
        found, error, stopped = self.counts(
            [*self.rg('-a', '--count-matches', '--null', '-H', '--no-ignore', '--hidden'), cap], 0)
        self.facts = stopped
        if error:
            return self.info(error, error=True)
        total = {}
        for path, count in found:
            pid = os.path.basename(path)[:-2]
            total[pid] = total.get(pid, 0) + count
        for p in self.grouped([p for p in panes if p['pid'] in total]):
            self.add_pane(p, f"  {COUNT}{total[p['pid']]}{RESET}")
        if not self.rows:
            self.info(stopped or 'no pane contains it (scrollback included)')

    def search_files(self, panes):
        home = os.path.realpath(HOME)
        owner, skipped = {}, set()
        for p in panes:
            real = os.path.realpath(p['cwd'])
            if (home + '/').startswith(real.rstrip('/') + '/'):
                skipped.add(short(real))      # $HOME, / and anything else above $HOME
            elif os.path.isdir(real):
                if real not in owner or p['pid'] == self.conf['pane']:
                    owner[real] = p
        roots = []
        for d in sorted(owner, key=lambda d: d + '/'):
            if not (roots and (d + '/').startswith(roots[-1] + '/')):
                roots.append(d)
        self.facts = f"{len(roots)} dir{'s' if len(roots) != 1 else ''}"
        if skipped:
            self.facts += f", skipped {' '.join(sorted(skipped))}"
        if not roots:
            return self.info('no directory to search: $HOME and / are skipped')
        s = self.state
        found, error, stopped = self.counts(
            [*self.rg('--count-matches', '--null', '-H', '--glob', '!.git',
                      *(['--hidden'] if s['hidden'] else []),
                      *(['--no-ignore'] if s['ignored'] else [])), *roots], self.conf['files-max'])
        if error:
            return self.info(error, error=True)
        if stopped:
            self.facts += f', {stopped}'
        under = {}
        for path, count in sorted(found):
            d = os.path.dirname(path)
            while d not in owner:
                d = os.path.dirname(d)
            under.setdefault(owner[d]['pid'], []).append((path, d, count))
        # A pane id can appear in several grouped sessions: the owner decides.
        owners = {(p['sid'], p['pid']) for p in owner.values()}
        for p in self.grouped([p for p in panes if (p['sid'], p['pid']) in owners and p['pid'] in under]):
            self.add('d', '', self.pane_text(p))
            for path, d, count in under[p['pid']]:
                self.add('f', len(self.files), f'      {clean(os.path.relpath(path, d))}  {COUNT}{count}{RESET}')
                self.files.append([path, f"{p['sid']}:{p['wid']}.{p['pid']}"])
        if not self.rows:
            self.info(stopped or 'no file contains it')

    # ---- header ----
    def header(self, notice=''):
        k, s = self.conf['keys'], self.state
        first = {name: pretty(keys[0]) if keys else '' for name, keys in k.items()}

        def flag(key, label, on):
            return f'{DIM}{first[key]}{RESET} {ON if on else DIM}{label}{RESET}' if first[key] else ''

        if s['mode'] == 'panes':
            items = [hint('enter', 'jump/new'), hint(first['create'], 'new'), hint(first['search'], 'search text'),
                     hint(first['close'], 'close'), hint('esc', 'quit')]
            lines = [items]
        else:
            lines = [[flag('case', 'case:' + ('exact' if s['case'] else 'any'), s['case']),
                      flag('regex', 'regex' if s['regex'] else 'fixed', s['regex']),
                      flag('word', 'word:' + ('on' if s['word'] else 'off'), s['word']),
                      flag('scope', 'in:' + s['scope'], s['scope'] == 'files')]]
            if s['scope'] == 'files':
                lines.append([flag('hidden', 'hidden:' + ('on' if s['hidden'] else 'off'), s['hidden']),
                              flag('ignored', 'ignored:' + ('on' if s['ignored'] else 'off'), s['ignored']),
                              f'{DIM}{clean(self.facts)}{RESET}' if self.facts else ''])
            elif self.facts:
                lines.append([f'{NOTE}{self.facts}{RESET}'])
            lines.append([hint('/'.join(filter(None, (first['next'], first['prev']))), 'match'),
                          hint('enter', 'jump'), hint(first['search'], 'back'), hint(first['close'], 'close')])
        width = max(20, number(os.environ.get('FZF_COLUMNS'), 100) - 3
                    - (number(os.environ.get('FZF_PREVIEW_COLUMNS'), 0) + 2
                       if number(os.environ.get('FZF_PREVIEW_LEFT'), 0) > 3 else 0))
        out = [f'{NOTE}{clean(notice)[:width]}{RESET}'] if notice else []
        for items in lines:
            line, used = '', 0
            for item in filter(None, items):
                size = len(re.sub(r'\x1b\[[\d;]*m', '', item))
                if line and used + 2 + size > width:
                    out.append(line)
                    line, used = '', 0
                line += ('  ' if line else '') + item
                used += size + (2 if used else 0)
            out.append(line)
        return '\n'.join(out)

    def dress(self, notice=''):
        """fzf actions that make the prompt and header show the state."""
        name = 'panes' if self.state['mode'] == 'panes' else (
            'files' if self.state['scope'] == 'files' else 'search')
        header = self.header(notice).replace('^', ' ')
        return f'change-prompt({name} > )+change-header^{header}^'

    # ---- matches of one pane or file ----
    def matches(self, path, text=False):
        """[(line number from 0, start byte, end byte)] of every hit, in order."""
        hits = []
        p = subprocess.Popen([*self.rg('--json', *(['-a'] if text else [])), path],
                             stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        killer = signal.signal(signal.SIGALRM, lambda *_: p.kill())
        signal.alarm(max(1, int(self.conf['timeout'])))
        for line in p.stdout:
            if line.startswith(b'{"type":"match"'):
                data = json.loads(line)['data']
                hits += [(data['line_number'] - 1, m['start'], m['end']) for m in data['submatches']]
                if len(hits) >= MAX_PREVIEW_HITS:
                    p.kill()
                    break
        signal.alarm(0)
        signal.signal(signal.SIGALRM, killer)
        p.stdout.close()
        p.wait()
        return hits

    def pane_hits(self, pid):
        """[(suffix, joined line, start, end)] over the pane's captures."""
        cap = os.path.realpath(self.path('cap'))
        return cap, [(suffix, *hit) for suffix in 'na' if os.path.exists(f'{cap}/{pid}.{suffix}')
                     for hit in self.matches(f'{cap}/{pid}.{suffix}', text=True)]

    def position(self, what):
        """Which match of this pane or file is current. Any other target or query starts at the first."""
        at = self.read('match') or {}
        return at.get('index', 0) if at.get('of') == self.match_id(what) else 0

    def match_id(self, what):
        s = self.state
        return [what, self.query, s['case'], s['regex'], s['word']]


def number(text, default):
    try:
        return int(text)
    except (TypeError, ValueError):
        return default


def short(path):
    for home in {HOME, os.path.realpath(HOME)}:
        if path == home:
            return '~'
        if path.startswith(home + '/') and home != '/':
            return '~' + path[len(home):]
    return path


def pretty(key):
    return key.replace('ctrl-', 'C-').replace('alt-', 'M-').replace('bspace', 'bs').replace('space', 'spc')


def hint(key, what):
    return f'{key} {DIM}{what}{RESET}' if key else ''


def regex_error(text):
    lines = [l.strip() for l in text.splitlines() if l.strip()]
    line = next((l for l in lines if 'error' in l.lower() and l != 'rg: regex parse error:'),
                lines[-1] if lines else 'rg failed')
    line = re.sub(r'^rg:\s*', '', line)
    m = re.search(r'compiling pattern at offset (\d+): (.*)', line)
    return f'regex: {m[2]} (at {m[1]})' if m else line


def fzf_env():
    env = {k: v for k, v in os.environ.items()
           if not k.startswith('FZF_') and k not in ('TMUX', 'TMUX_PANE')}
    env['FZF_DEFAULT_OPTS'] = env['FZF_DEFAULT_OPTS_FILE'] = ''
    return env


# ---------------------------------------------------------------- preview ----
ESCAPE = re.compile(r'\x1b\[([\d;:]*)m|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)|\x1b\[[^@-~]*[@-~]|\x1b[()].|[\x0e\x0f]')
ACS = dict(zip('`afgjklmnopqrstuvwxyz{|}~', '◆▒°±┘┐┌└┼⎺⎻─⎼⎽├┤┴┬│≤≥π≠£·'))


def plain(line):
    return ESCAPE.sub('', line)


def cells(char):
    if unicodedata.combining(char) or char in '\u200b\u200d\ufe0e\ufe0f':
        return 0
    return 2 if unicodedata.east_asian_width(char) in 'WF' else 1


def paint(line, spans, left, width, style='', acs=False):
    """Draw cells left..left+width of a line, keeping its colours, with spans [(start, end, code)] over them.

    Returns the text and the colour state for the next line."""
    out, column, index, over = [style], 0, 0, ''
    limits = {}
    for start, end, code in spans:
        limits.setdefault(end, '')
        limits[start] = code
    pos = 0
    while pos < len(line):
        m = ESCAPE.match(line, pos)
        if m:
            pos = m.end()
            if m[0] in '\x0e\x0f':
                acs = m[0] == '\x0e'
            elif m[1] is not None:
                style = '' if m[1] in ('', '0') else style + m[0]
                if m[1].startswith('0;'):
                    style = m[0]
                if not over:
                    out.append(m[0])
            continue
        char = line[pos]
        pos += 1
        if index in limits:
            over = limits[index]
            out.append(over or RESET + style)
        index += 1
        size = 8 - column % 8 if char == '\t' else cells(char)
        if column >= left and column + size <= left + width:
            out.append(' ' * size if char == '\t' else ACS.get(char, char) if acs else
                       char if char.isprintable() else '·')
        column += size
    out.append(RESET)
    return ''.join(out), style, acs


def show(lines, first, marks, now, title, coloured=None):
    """Print a window of rows, `first` being the number of lines[0], with the current hit in view.

    marks: [(hit, row, start, end)] in characters; a hit that crosses a wrap has one for each row."""
    height = number(os.environ.get('FZF_PREVIEW_LINES'), 40) - 1
    width = number(os.environ.get('FZF_PREVIEW_COLUMNS'), 80)
    source = list(coloured or lines)
    lines = list(lines)
    marks = [(n, row - first, s, e) for n, row, s, e in marks if first <= row < first + len(lines)]

    def column(row, index):
        return sum(8 if c == '\t' else cells(c) for c in lines[row][:index])

    mine = [m[1:] for m in marks if m[0] == now]
    row, start, end = mine[0]
    last = mine[-1][0]
    if last > row and column(row, end) > width - 1:
        # The rows are wider than the preview, so the two ends of the hit cannot both be seen
        # one below the other: draw its rows as the one line they are.
        before = [0]
        for line in lines[row:last]:
            before.append(before[-1] + len(line))
        marks = [(n, row, s + before[r - row], e + before[r - row]) if row <= r <= last else
                 (n, r - (last - row) if r > last else r, s, e) for n, r, s, e in marks]
        for text in (lines, source):
            text[row:last + 1] = [''.join(text[row:last + 1])]
        end = mine[-1][2] + before[-1]
    left = 0
    if column(row, end) > width - 1:
        left = max(0, min(column(row, end) - width // 2, column(row, start)))
    spans = {}
    for n, r, s, e in marks:
        spans.setdefault(r, []).append((s, max(e, s + 1), HIT_NOW if n == now else HIT))
    print(title)
    style, acs = '', False
    out = []
    for n, line in enumerate(source[:height]):
        if n == row and start == end and start >= len(lines[row]):
            line += ' '                      # an empty match at the end of the line
        drawn, style, acs = paint(line, sorted(spans.get(n, ())), left, width, style, acs)
        out.append(drawn)
    print('\n'.join(out))


def spread(rows, starts, line, spans):
    """Turn byte spans of a joined line, in order, into [(row, start, end)] in characters for each."""
    text = ''.join(rows[starts[line]:starts[line + 1]])
    data = text.encode(errors='surrogateescape')
    ends = list(itertools.accumulate(len(r) for r in rows[starts[line]:starts[line + 1]]))
    seen = chars = 0
    result = []
    for span in spans:
        at = []
        for offset in span:
            if offset < seen:
                seen = chars = 0
            chars += len(data[seen:offset].decode(errors='replace'))
            seen = offset
            at.append(chars)
        start, end = at
        n = min(bisect.bisect_right(ends, start), len(ends) - 1)
        pieces = []
        while True:
            base = ends[n - 1] if n else 0
            pieces.append((starts[line] + n, start - base, min(end, ends[n]) - base))
            if end <= ends[n] or n == len(ends) - 1:
                break
            n += 1
            start = ends[n - 1]
        result.append(pieces)
    return result


def wrap(line, width):
    """Break a line as a pane of this width does."""
    if line.isascii() and '\t' not in line:
        return [line[i:i + width] for i in range(0, len(line), width)] or ['']
    rows, used = [''], 0
    for c in line:
        size = 8 - used % 8 if c == '\t' else cells(c)
        if used + size > width and rows[-1]:
            rows.append('')
            used = 0
        rows[-1] += c
        used += size
    return rows


def pane_rows(pk, cap, pid, suffix, line):
    """The pane's rows, and the first row of each joined line of the searched text (and one past the last).

    Which rows belong together comes from a second look at the pane. If it moved
    on meanwhile near the wanted line, the searched text is wrapped here instead."""
    with open(f'{cap}/{pid}.{suffix}', encoding='utf-8', errors='surrogateescape', newline='\n') as f:
        searched = f.read().removesuffix('\n').split('\n')
    try:
        rows, starts, wrapped = [], [], False
        for row in pk.tm('capture-pane', '-p', '-F', '-N', '-T', *(('-a',) if suffix == 'a' else ('-S', '-')),
                         '-t', pid).split('\n'):
            flags, _, text = row.partition(' ')
            if not wrapped:
                starts.append(len(rows))
            rows.append(text)
            wrapped = 'W' in flags
        starts.append(len(rows))
        near = number(os.environ.get('FZF_PREVIEW_LINES'), 40)
        if len(starts) > len(searched) and all(
                ''.join(rows[starts[n]:starts[n + 1]]).rstrip(' ') == searched[n]
                for n in range(max(0, line - near), min(len(searched), line + near))):
            return rows[:starts[len(searched)]], starts[:len(searched) + 1]
    except TmuxError:
        pass
    try:
        width = int(pk.tm('display-message', '-p', '-t', pid, '#{pane_width}'))
    except (TmuxError, ValueError):
        width = 80
    rows, starts = [], [0]
    for text in searched:
        rows += wrap(text, width)
        starts.append(len(rows))
    return rows, starts


def window(total, row):
    height = number(os.environ.get('FZF_PREVIEW_LINES'), 40) - 1
    first = max(0, min(row - height // 2, total - height))
    return first, min(total, first + height)


def cb_preview(pk, key):
    kind, arg = split_key(key)
    if kind == 'i' or kind == 'd':
        return
    gen = pk.read('gen.' + key.split(':')[0]) or {}
    # Preview what the row was made for, even while a newer search is running.
    pk.query, pk.state = gen.get('query', ''), gen.get('state', pk.state)
    if kind == 'f':
        return preview_file(pk, gen['files'][int(arg)][0])
    if kind == 'h':
        return
    pid = arg.rsplit('.', 1)[1]
    if pk.state['mode'] == 'search' and pk.query:
        return preview_pane_hits(pk, pid)
    try:
        lines = pk.tm('capture-pane', '-p', '-e', '-t', pid).split('\n')
    except TmuxError:
        return print('this pane is gone')
    while lines and not plain(lines[-1]).strip():
        lines.pop()
    height = number(os.environ.get('FZF_PREVIEW_LINES'), 40)
    width = number(os.environ.get('FZF_PREVIEW_COLUMNS'), 80)
    style, acs, out = '', False, []
    for line in lines:
        drawn, style, acs = paint(line, (), 0, width, style, acs)
        out.append(drawn)
    print('\n'.join(out[-height:]))


def preview_pane_hits(pk, pid):
    cap, hits = pk.pane_hits(pid)
    if not hits:
        return print('its text changed; search again')
    now = pk.position(pid) % len(hits)
    suffix, at = hits[now][:2]
    rows, starts = pane_rows(pk, cap, pid, suffix, at)
    by_line = {}
    for n, (where, line, start, end) in enumerate(hits):
        if where == suffix:
            by_line.setdefault(line, []).append((n, (start, end)))

    def marks(line):
        numbers, spans = zip(*by_line[line])
        return [(n, *piece) for n, pieces in zip(numbers, spread(rows, starts, line, spans)) for piece in pieces]

    mine = [m[1] for m in marks(at) if m[0] == now]
    row = mine[0]
    first, last = window(len(rows), row)
    last = min(len(rows), last + mine[-1] - row)       # show() may fold the rows of the hit into one
    lines = rows[first:last]
    coloured = None
    try:
        look = ['capture-pane', '-p', '-e', '-N', '-T', '-t', pid]
        if suffix == 'a':
            coloured = pk.tm(*look, '-a').split('\n')[first:last]
        else:
            history = int(pk.tm('display-message', '-p', '-t', pid, '#{history_size}'))
            coloured = pk.tm(*look, '-S', str(first - history), '-E', str(last - 1 - history)).split('\n')
    except (TmuxError, ValueError):
        pass
    # Colours come from one more look. If the pane moved on, show the text without them.
    coloured = (coloured or []) + [''] * (len(lines) - len(coloured or []))
    if [plain(l).rstrip() for l in coloured[:len(lines)]] != [l.rstrip() for l in lines]:
        coloured = None
    more = '+' if sum(map(len, by_line.values())) >= MAX_PREVIEW_HITS else ''
    where = 'screen behind the app' if suffix == 'a' else f'line {row + 1}'
    show(lines, first, [m for line in by_line if starts[line] < last and starts[line + 1] > first for m in marks(line)],
         now, f'{NOTE}match {now + 1}/{len(hits)}{more}{RESET}  {DIM}{where}{RESET}', coloured)


def preview_file(pk, path):
    hits = pk.matches(path)
    if not hits:
        return print('the file changed; search again')
    now = pk.position(path) % len(hits)
    row = hits[now][0]
    height = number(os.environ.get('FZF_PREVIEW_LINES'), 40) - 1
    first = max(0, row - height // 2)
    lines = []
    with open(path, 'rb') as f:
        for n, line in enumerate(f):
            if n >= first + height:
                break
            if n >= first:
                lines.append(line.rstrip(b'\r\n').decode(errors='surrogateescape'))
    more = '+' if len(hits) >= MAX_PREVIEW_HITS else ''
    marks = [(n, line, *spread(lines, range(len(lines) + 1), line - first, [span])[0][0][1:])
             for n, (line, *span) in enumerate(hits) if first <= line < first + len(lines)]
    show(lines, first, marks, now,
         f'{NOTE}match {now + 1}/{len(hits)}{more}{RESET}  {DIM}{clean(short(path))}:{row + 1}{RESET}')


# -------------------------------------------------------------- callbacks ----
def split_key(key):
    _, kind, arg = key.split(':', 2) if key.count(':') >= 2 else ('', 'i', '')
    return kind, arg


def callback(name, *args):
    return f'{shlex.quote(sys.executable)} -ISB {shlex.quote(ME)} cb {name}' + ''.join(' ' + a for a in args)


RELOAD = 'reload-sync(exec ' + callback('list') + ')'


def cb_list(pk):
    if pk.state['mode'] == 'search' and pk.query:
        # Debounce. A newer keystroke makes fzf kill this process group, rg included.
        time.sleep(pk.conf['debounce'] / 1000)
    try:
        at = pk.build()
    except (TmuxError, subprocess.TimeoutExpired) as exc:
        pk.rows, at = [], 0
        pk.info(str(exc), error=True)
        pk.write(f'gen.{pk.gen}', dict(query=pk.query, state=pk.state, files=[]))
    notice = pk.read('notice') or ''
    with open(pk.path(f'load.{pk.gen}'), 'w', encoding='utf-8') as f:
        f.write(f'pos({at + 1})+' + pk.dress(notice))
    os.replace(pk.path(f'load.{pk.gen}'), pk.path('load'))
    sys.stdout.write(''.join(f'{text}\t{key}\n' for key, text in pk.rows))


def cb_load(pk):
    for name in ('notice', 'want'):
        try:
            os.unlink(pk.path(name))
        except OSError:
            pass
    with open(pk.path('load'), encoding='utf-8') as f:
        sys.stdout.write(f.read())


def cb_toggle(pk, what):
    s = pk.state
    if what == 'search':
        if s['mode'] == 'panes':
            problem = rg_problem()
            if problem:
                return sys.stdout.write(pk.dress(problem))
        s['mode'] = 'panes' if s['mode'] == 'search' else 'search'
    elif s['mode'] != 'search':
        return
    elif what == 'scope':
        s['scope'] = 'panes' if s['scope'] == 'files' else 'files'
    elif what in ('hidden', 'ignored') and s['scope'] != 'files':
        return sys.stdout.write(pk.dress(f'{what} files matter only when searching files'))
    else:
        s[what] = not s[what]
    pk.write('state', s)
    sys.stdout.write(pk.dress() + '+' + RELOAD)


def cb_step(pk, by, key):
    kind, arg = split_key(key)
    gen = pk.read('gen.' + key.split(':')[0]) or {}
    if pk.state['mode'] != 'search' or kind not in 'pf' or not gen.get('query'):
        return
    pk.query = gen['query']
    what = gen['files'][int(arg)][0] if kind == 'f' else arg.rsplit('.', 1)[1]
    pk.write('match', dict(of=pk.match_id(what), index=pk.position(what) + int(by)))
    sys.stdout.write('refresh-preview')


def cb_enter(pk, key):
    gen = pk.read('gen.' + key.split(':')[0]) or {}
    searching = pk.state['mode'] == 'search'
    if gen.get('query') != pk.query or gen.get('state') != pk.state:
        # Typed faster than the list: decide for the query as it stands now.
        if searching and pk.state['scope'] == 'files':
            return sys.stdout.write(pk.dress('still searching: press Enter again'))
        key = pk.rows[at][0] if (at := pk.build()) < len(pk.rows) else ''
    kind, arg = split_key(key)
    if kind == 'p':
        decision = dict(do='jump', target=arg)
        if searching and pk.query:
            decision.update(landing(pk, arg.rsplit('.', 1)[1]))
    elif kind == 'f':
        decision = dict(do='jump', target=gen['files'][int(arg)][1])
    elif kind == 'i' and not searching and pk.query:
        decision = dict(do='create', name=pk.query)
    else:
        return
    pk.write('decision', decision)
    sys.stdout.write('abort')


def landing(pk, pid):
    cap, hits = pk.pane_hits(pid)
    if not hits:
        return {}
    suffix, line, start, end = hits[pk.position(pid) % len(hits)]
    if suffix == 'a':
        return {}        # not on display: a full-screen application covers it
    rows, starts = pane_rows(pk, cap, pid, suffix, line)
    pieces = spread(rows, starts, line, [(start, end)])[0]
    row, start, _ = pieces[0]
    return dict(row=row, before=rows[row][:start], text=''.join(rows[r][s:e] for r, s, e in pieces),
                end=[pieces[-1][0], sum(cells(c) for c in rows[pieces[-1][0]][:pieces[-1][2]])])


def cb_create(pk):
    if pk.query:
        pk.write('decision', dict(do='create', name=pk.query))
    sys.stdout.write('abort')


def cb_header(pk):
    sys.stdout.write(pk.dress())


def cb_close(pk, key):
    kind, target = split_key(key)
    if kind != 'p':
        return sys.stdout.write(pk.dress('nothing closed: highlight a pane, not a file or a heading'))
    try:
        notice = close(pk, target)
    except (TmuxError, OSError, subprocess.TimeoutExpired) as exc:
        notice = f'close failed: {exc}'
    if notice:
        pk.write('notice', notice)
    # Stay near: the panes after the closed one, then those before it.
    order = [f"{p['sid']}:{p['wid']}.{p['pid']}" for p in pk.panes()]
    before = pk.closing
    at = before.index(target) if target in before else 0
    near = [t for t in ([target] if target in order else []) + before[at + 1:] + before[:at][::-1]]
    pk.write('want', near)
    sys.stdout.write(RELOAD)


def close(pk, target):
    """Soft-close one pane. Returns what to tell the user; never kills anything itself."""
    tm, client = pk.tm, pk.client
    panes = pk.panes()
    pk.closing = [f"{p['sid']}:{p['wid']}.{p['pid']}" for p in panes]
    if target not in pk.closing:
        return 'already closed'
    sid, wid, pid = re.match(r'(\$\d+):(@\d+)\.(%\d+)$', target).groups()
    custom = pk.conf['close-command']
    plugin = '' if custom else soft_close_binding(tm)
    if not custom and not plugin:
        return 'not closed: no soft close (set @spyglass-close-command)'
    # Soft-close tools act on the pane their client is looking at, and give undo
    # to that client. So look at the pane, close it, and look back. The popup
    # belongs to the client and stays up.
    focus = bool(plugin) or pk.conf['close-focus'] != 'off'
    here = of_client(tm, client, '#{session_id}:#{window_id}.#{pane_id}')
    window = tm('display-message', '-p', '-t', sid + ':', '#{window_id}')
    pane = tm('display-message', '-p', '-t', f'{sid}:{wid}', '#{pane_id}')
    started = len(messages(tm, client))
    last = last_session(tm, client) if focus else ''
    look = ['switch-client', '-c', client, '-Z', '-t', target]
    try:
        if focus and here != target and not quietly(tm, client, [look], target):
            tm(*look)
        if custom:
            command = fill(custom, dict(socket=pk.conf['socket'], client=client, pane=pid,
                                        window=wid, session=sid))
        else:
            command = tm('display-message', '-p', '-c', client, '-t', target, plugin)
        done = subprocess.run(['/bin/sh', '-c', command], stdin=subprocess.DEVNULL, env=child_env(),
                              stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=15)
        said = done.stdout.decode(errors='replace').strip()
    finally:
        left = [p for p in pk.panes()]
        targets = {f"{p['sid']}:{p['wid']}.{p['pid']}" for p in left}
        if focus and here != target:
            # The other session keeps the window and pane it was showing.
            back = []
            if pane != pid and f'{sid}:{wid}.{pane}' in targets:
                back.append(['select-pane', '-Z', '-t', pane])
            if any(p['sid'] == sid and p['wid'] == window for p in left):
                back.append(['select-window', '-t', f'{sid}:{window}'])
            if here in targets:
                # Passing through the previous session leaves switch-client -l as it was.
                if last and last not in (sid, here.split(':')[0]):
                    back.append(['switch-client', '-c', client, '-t', last + ':'])
                home = ['switch-client', '-c', client, '-Z', '-t', here]
                # If the tool itself moved the client, hooks saw that move, so they must see it return.
                moved = of_client(tm, client, '#{session_id}') != sid
                if moved:
                    if back:
                        quietly(tm, client, back)
                    tm.ok(*home)
                elif not quietly(tm, client, [*back, home], here):
                    for command in [*back, home]:
                        tm.ok(*command)
            else:
                for command in back:
                    tm.ok(*command)
    if any(p['pid'] == pid for p in left):
        reason = said.splitlines()[-1] if said else next(iter(messages(tm, client)[started:][::-1]), '')
        return 'not closed: ' + (reason or 'the close command left the pane open')
    return 'closed: your undo key brings it back'


def of_client(tm, client, fmt):
    """Expand a format for a client. display-message -c without -t may answer for another session."""
    for line in tm('list-clients', '-F', '#{client_name}\t' + fmt).split('\n'):
        name, _, value = line.partition('\t')
        if name == client:
            return value
    raise TmuxError('the client is gone')


QUIET = '@spyglass-quiet'


def quietly(tm, client, commands, want=''):
    """Run tmux commands without setting off the user's hooks; says whether the client got to `want`.

    A passing look at a pane is not a visit: a client-session-changed hook that
    splits or records sessions must not act on it. tmux runs no hooks for what a
    hook does, so the commands run as the body of an event of our own. The user's
    hooks are never touched, so there is nothing to put back if this is cut short.
    Needs tmux 3.8 (set-hook -E)."""
    # One command a line: a failing one does not stop the others.
    body = '\n'.join(' '.join("'" + word.replace("'", "'\"'\"'") + "'" for word in c) for c in commands)
    if not tm.ok('set-hook', '-g', QUIET, body, ';', 'set-hook', '-E', QUIET, ';', 'set-hook', '-gu', QUIET):
        return False
    for _ in range(25 if want else 0):       # it runs just after the command that asked for it
        if of_client(tm, client, '#{session_id}:#{window_id}.#{pane_id}') == want:
            return True
        time.sleep(.02)
    return not want


def last_session(tm, client):
    """The id of the session switch-client -l goes to, or '' if passing through it could be noticed."""
    try:
        name = of_client(tm, client, '#{client_last_session}')
        if not name:
            return ''
        sid, *busy = tm('display-message', '-p', '-t', f'={name}:', '\t'.join((
            '#{session_id}', '#{session_attached}', PENDING, '#{window_bell_flag}',
            '#{window_activity_flag}', '#{window_silence_flag}'))).split('\t')
        # Not one another client shows, one waiting for its undo, or one with an alert to clear.
        return sid if busy == ['0', '1', '0', '0', '0'] else ''
    except TmuxError:
        return ''


def messages(tm, client):
    """The text of every message tmux has shown, oldest first; a close tool explains a refusal there."""
    try:
        lines = tm('show-messages', '-t', client).splitlines()
    except TmuxError:
        return []
    found = [m[1] for line in lines if (m := re.search(r'\bmessage: (.*)$', line))]
    return found


def fill(command, values):
    return re.sub(r'\{(socket|client|pane|window|session)\}', lambda m: shlex.quote(values[m[1]]), command)


def soft_close_binding(tm):
    """The shell command behind tmux-soft-close's own close-pane key, or ''.

    That key is the plugin's supported interface: its command line is private and
    needs values tmux fills in for the pressing client. The key is read from
    @soft-close-pane-key and must still be the plugin's own binding."""
    try:
        keys = tm('show-options', '-gqv', '@soft-close-pane-key').split()
        for key in keys:
            for line in tm('list-keys', '-T', 'prefix', '-F', '#{key_command}', key).splitlines():
                words = shlex.split(line)
                if len(words) == 2 and words[0] == 'run-shell' and re.search(r'soft-close\.py\W.* pane ', words[1]):
                    return words[1]
    except (TmuxError, ValueError):
        pass
    return ''


def child_env():
    return {k: v for k, v in os.environ.items() if not k.startswith(('FZF_', 'SPYGLASS_'))}


def rg_problem():
    if not shutil.which('rg'):
        return 'deep search needs ripgrep (rg)'
    if subprocess.run(['rg', '--no-config', '--pcre2-version'], capture_output=True).returncode:
        return 'deep search needs an rg built with PCRE2'
    return ''


# -------------------------------------------------------------- the popup ----
def read_config(socket, client, pane):
    tm = Tmux(socket)
    names = [*OPTIONS, *(k + '-key' for k in KEYS), 'close-keys']
    values = tm('display-message', '-p', '-c', client,
                '\t'.join(['#{backspace}', *('#{@spyglass-%s}' % n for n in names)])).split('\t')
    got = dict(zip(names, values[1:]))
    conf = {name: got.get(name) or default for name, default in OPTIONS.items()}
    bad = []
    for name, low, high in (('debounce', 0, 2000), ('files-max', 1, 10000), ('timeout', 1, 60)):
        value = number(conf[name], -1)
        if not low <= value <= high:
            bad.append(f'@spyglass-{name}')
            value = int(OPTIONS[name])
        conf[name] = value
    keys = {}
    # If tmux itself sends Backspace as ^H, that byte must keep editing the query.
    bs_is_h = values[0].lower() in ('c-h', '^h', '\x08')
    for name, default in KEYS.items():
        text = got.get(name + '-key') or (got.get('close-keys') if name == 'close' else '') or default
        keys[name] = []
        for key in text.replace(',', ' ').split():
            if key == 'none':
                continue
            key = re.sub(r'(backspace|\bbs)$', 'bspace', key)
            if not re.fullmatch(r'(ctrl|alt|shift|f\d)[A-Za-z0-9-]*', key):
                bad.append(f'{name} key {key}')     # plain keys, Backspace included, always type
            elif not (name == 'close' and bs_is_h and key in ('ctrl-bspace', 'ctrl-h')):
                keys[name].append(key)
    conf.update(socket=socket, client=client, pane=pane, keys=keys)
    return conf, 'ignored: ' + ', '.join(bad) if bad else ''


def fzf_argv(conf):
    row = '{2}'
    sh_kind = 'case {2} in *:h:*|*:d:*) case $FZF_ACTION in *up*) echo up ;; *) echo down ;; esac ;; esac'
    binds = [
        'change:' + RELOAD,
        f"load:transform({callback('load')})",
        f"resize:transform({callback('header')})",
        f'focus:transform({sh_kind})',
        f"enter:transform({callback('enter', row)})",
        f"double-click:transform({callback('enter', row)})",
        # Plain Backspace edits; on an empty query in deep search it goes back.
        f'bspace:transform(if [ -n "$FZF_QUERY" ]; then echo backward-delete-char; else {callback("back")}; fi)',
        'tab:ignore', 'btab:ignore',
    ]
    actions = dict(create=callback('create'), close=callback('close', row),
                   next=callback('step', '1', row), prev=callback('step', '-1', row))
    for name, keys in conf['keys'].items():
        command = actions.get(name) or callback('toggle', name)
        binds += [f'{key}:transform({command})' for key in keys]
    return ['fzf', '--disabled', '--ansi', '--no-multi', '--no-sort', '--cycle', '--height=100%',
            '--layout=reverse', '--info=hidden', '--no-separator', '--highlight-line', '--pointer=▌', '--gutter= ',
            '--delimiter=\t', '--with-nth=1', '--with-shell=/bin/sh -c', '--prompt=panes > ',
            '--preview=' + callback('preview', row), '--preview-window=' + conf['preview-window'],
            *(arg for b in binds for arg in ('--bind', b))]


def cb_back(pk):
    if pk.state['mode'] == 'search':
        cb_toggle(pk, 'search')


CSI_U = re.compile(rb'\x1b\[(?:27;(\d+);(\d+)~|(\d+)(?:;(\d+))?u)')
CSI_PART = re.compile(rb'\x1b\[[\d;]*$')


def legacy(m):
    """fzf does not know extended keys. Give it the byte each one stands for."""
    code = int(m[2] or m[3])
    mod = int(m[1] or m[4] or 1) - 1
    shift, alt, ctrl = mod & 1, mod & 2, mod & 4
    if code in (8, 127):
        out = b'\x08' if ctrl else b'\x7f'
    elif code == 9 and shift:
        out = b'\x1b[Z'
    elif ctrl and (code == 32 or 64 <= code < 127):
        out = bytes([code & 31])
    elif code < 0x110000 and not 0xd800 <= code < 0xe000:
        out = chr(code).encode()
    else:
        return b''
    return b'\x1b' + out if alt else out


def run_fzf(argv, env, rows):
    """Run fzf on its own terminal and pass keys through, translating extended ones.

    tmux drops Ctrl+Backspace for a program that has not asked for extended
    keys, and fzf neither asks nor understands the answer. So ask here
    (modifyOtherKeys 1: only keys with no byte of their own change) and hand
    fzf ^H, which it calls ctrl-bspace."""
    import fcntl
    import pty
    import select
    import termios
    import tty

    def resize(*_):
        fcntl.ioctl(master, termios.TIOCSWINSZ, fcntl.ioctl(0, termios.TIOCGWINSZ, b'\0' * 8))
        os.kill(child, signal.SIGWINCH)

    feed_out, feed_in = os.pipe()
    ready_out, ready_in = os.pipe()
    child, master = pty.fork()
    if child == 0:
        try:
            os.close(ready_in)
            os.read(ready_out, 1)       # until the terminal has its size
            os.close(ready_out)
            os.close(feed_in)
            os.dup2(feed_out, 0)
            os.dup2(os.open(os.devnull, os.O_WRONLY), 1)
            os.execvpe(argv[0], argv, env)
        finally:
            os._exit(127)
    os.close(feed_out)
    os.close(ready_out)
    fcntl.ioctl(master, termios.TIOCSWINSZ, fcntl.ioctl(0, termios.TIOCGWINSZ, b'\0' * 8))
    os.close(ready_in)
    signal.signal(signal.SIGWINCH, resize)
    signal.signal(signal.SIGPIPE, signal.SIG_IGN)
    before = termios.tcgetattr(0)
    tail = b''
    pending = rows.encode(errors='replace')
    try:
        tty.setraw(0)
        os.write(1, b'\x1b[>4;1m')
        os.set_blocking(feed_in, False)
        held = b''
        while True:
            readable, writable, _ = select.select([0, master], [feed_in] if feed_in >= 0 else [], [],
                                                  .03 if held else None)
            if writable:
                try:
                    pending = pending[os.write(feed_in, pending):]
                except BrokenPipeError:
                    pending = b''
                if not pending:
                    os.close(feed_in)
                    feed_in = -1
            if master in readable:
                try:
                    data = os.read(master, 65536)
                except OSError:
                    data = b''
                if not data:
                    break
                tail = (tail + data)[-2000:]
                while data:
                    data = data[os.write(1, data):]
            if 0 in readable:
                data = os.read(0, 65536)
                if not data:
                    break
                data = CSI_U.sub(legacy, held + data)
                part = CSI_PART.search(data)
                held = part[0] if part else b''
                data = data[:len(data) - len(held)]
            elif held and not readable:
                data, held = held, b''
            else:
                continue
            while data:
                data = data[os.write(master, data):]
    finally:
        os.write(1, b'\x1b[>4;0m')
        termios.tcsetattr(0, termios.TCSADRAIN, before)
        os.close(master)
    code = os.waitstatus_to_exitcode(os.waitpid(child, 0)[1])
    return code, tail.decode(errors='replace')


def run(socket, client, pane):
    import tempfile
    tm = Tmux(socket)

    def notice(text):
        tm.ok('display-message', '-c', client, 'spyglass: ' + clean(text).replace('#', '##'))

    def leave(*_):
        raise SystemExit(1)

    for sig in (signal.SIGHUP, signal.SIGTERM):
        signal.signal(sig, leave)
    directory = tempfile.mkdtemp(prefix='tmux-spyglass.')     # mode 0700: it will hold pane text
    try:
        conf, problem = read_config(socket, client, pane)
        for name, value in (('conf', conf), ('state', DEFAULT_STATE), ('notice', problem)):
            with open(os.path.join(directory, name), 'w', encoding='utf-8') as f:
                json.dump(value, f)
        os.environ.pop('FZF_QUERY', None)
        pk = Picker(directory)
        at = pk.build()
        size = os.get_terminal_size(0)
        os.environ['FZF_COLUMNS'] = str(size.columns)
        rows = ''.join(f'{text}\t{key}\n' for key, text in pk.rows)
        with open(pk.path('load'), 'w', encoding='utf-8') as f:
            f.write(f"pos({at + 1})+transform({callback('header')})" if not problem else
                    f'pos({at + 1})+' + pk.dress(problem))
        env = fzf_env()
        env['SPYGLASS_DIR'] = directory
        code, output = run_fzf(fzf_argv(conf), env, rows)
        if code == 2 or code == 127:
            text = ESCAPE.sub('', output).strip().splitlines()
            notice('fzf failed: ' + (text[-1] if text else 'a recent version is required'))
            return 1
        decision = pk.read('decision')
        if decision:
            act(tm, client, decision, notice)
        return 0
    except (TmuxError, subprocess.TimeoutExpired) as exc:
        notice(str(exc))
        return 1
    finally:
        shutil.rmtree(directory, ignore_errors=True)


def act(tm, client, decision, notice):
    if decision['do'] == 'create':
        return create(tm, client, decision['name'], notice)
    target = decision['target']
    if not tm.ok('switch-client', '-c', client, '-Z', '-t', target):
        return notice('that pane is gone')
    if 'row' in decision:
        land(tm, target.rsplit('.', 1)[1], decision['row'], decision['before'], decision['text'], decision['end'])


def land(tm, pid, row, before, text, end):
    """Open copy mode with the match under the cursor; n and N then find the same text again."""
    def send(*args):
        return ['send-keys', '-t', pid, '-X', *args]

    def go():
        height = int(tm('display-message', '-p', '-t', pid, '#{pane_height}'))
        top = min(history, max(0, row - height // 2))
        moves = [send('goto-line', str(history - top)), send('top-line')]
        if row > top:
            moves.append(send('-N', str(row - top), 'cursor-down'))
        if before:
            moves.append(send('-N', str(len(before)), 'cursor-right'))
        tm(*[word for move in moves for word in (*move, ';')][:-1])

    def on_match():
        # vi keys leave the cursor on the first character of a match, emacs keys after the last.
        x, y, top = tm('display-message', '-p', '-t', pid,
                       '#{copy_cursor_x} #{copy_cursor_y} #{scroll_position}').split()
        return (history - int(top) + int(y), int(x)) in ((row, sum(cells(c) for c in before)), tuple(end))

    try:
        tm('copy-mode', '-q', '-t', pid)
        tm('copy-mode', '-t', pid)
        tm(*send('history-top'))
        # Copy mode trims blank lines at the bottom, so ask it how long its history is.
        history = int(tm('display-message', '-p', '-t', pid, '#{scroll_position}') or 0)
        go()
        if text.strip() and '\t' not in before + text:
            # Step back one cell and search forward: tmux highlights every hit and n / N go on from here.
            tm(*send('cursor-left'), ';', *send('search-forward-text', '--', text))
            if not on_match():
                tm(*send('history-top'))
                go()
    except (TmuxError, ValueError):
        pass                 # jumped already; the exact spot is a bonus


def create(tm, client, name, notice):
    literal = name.replace('#', '##')
    if tm.ok('has-session', '-t', '=' + name):
        return notice(f"session '{name}' already exists (Enter jumps to it)")
    cwd = HOME
    # Some zoxide stand-ins take one argument and no --: never pass an option-like name.
    if not name.startswith('-'):
        try:
            out = subprocess.run(['zoxide', 'query', name], stdin=subprocess.DEVNULL, capture_output=True,
                                 timeout=3)
            found = os.fsdecode(out.stdout.rstrip(b'\n'))
            if out.returncode == 0 and found.startswith('/') and '\n' not in found and os.path.isdir(found):
                cwd = found
        except (OSError, subprocess.TimeoutExpired):
            pass
    try:
        # Hooks may split the new window at once: give it the client's width, not default-size.
        width = of_client(tm, client, '#{client_width}')
        sid = tm('new-session', '-dP', '-x', width, '-F', '#{session_id}', '-s', literal,
                 '-c', cwd.replace('#', '##'))
        tm('switch-client', '-c', client, '-t', sid)
    except TmuxError as exc:
        notice(str(exc))


CALLBACKS = dict(list=cb_list, load=cb_load, header=cb_header, preview=cb_preview, enter=cb_enter,
                 create=cb_create, close=cb_close, step=cb_step, toggle=cb_toggle, back=cb_back)


def main(argv):
    sys.stdout.reconfigure(encoding='utf-8', errors='replace')
    if len(argv) == 4 and argv[0] == 'run':
        return run(*argv[1:])
    if len(argv) >= 2 and argv[0] == 'cb' and argv[1] in CALLBACKS and os.environ.get('SPYGLASS_DIR'):
        try:
            CALLBACKS[argv[1]](Picker(os.environ['SPYGLASS_DIR']), *argv[2:])
        except BrokenPipeError:
            os._exit(0)
        return 0
    print('usage: spyglass.py run <socket> <client> <pane>  (use open.sh)', file=sys.stderr)
    return 2


if __name__ == '__main__':
    sys.exit(main(sys.argv[1:]))
