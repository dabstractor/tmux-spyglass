#!/usr/bin/env python3
"""Timings with many panes: python3 -B tests/bench.py [panes] [lines of scrollback per pane]"""
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from harness import ROOT, Lab  # noqa: E402

count = int(sys.argv[1]) if len(sys.argv) > 1 else 100
lines = int(sys.argv[2]) if len(sys.argv) > 2 else 2000
lab = Lab()
try:
    text = lab.dir / 'text'
    text.write_text(''.join(f'{n} some ordinary output of a command, with words in it\n' for n in range(lines)) + 'marker\n')
    for n in range(count - 1):
        where = ['new-session', '-d', '-s', f's{n // 10}'] if n % 10 == 0 else ['new-window', '-d', '-t', f's{n // 10}:']
        lab.tm(*where, '-n', f'win{n}', f"cat '{text}'; exec cat")
    time.sleep(2)
    print(f'{len(lab.panes())} panes, {lines} lines each')
    lab.tm('bind', 'g', 'run-shell', '-b', f"'{ROOT}/scripts/open.sh' #{{q:socket_path}} #{{q:client_name}} #{{q:pane_id}}")

    def timed(what, act, probe):
        start = time.monotonic()
        act()
        while not probe(lab.screen()):
            if time.monotonic() - start > 20:
                raise SystemExit(f'{what}: timed out\n' + lab.screen())
        print(f'{what}: {(time.monotonic() - start) * 1000:.0f} ms')

    for _ in range(3):
        timed('open, list drawn', lambda: lab.keys('C-b', 'g'), lambda s: 'win' in s and '▌' in s)
        time.sleep(.3)
        lab.keys('Escape')
        lab.gone(' spyglass ')
    lab.keys('C-b', 'g')
    lab.see('▌')
    timed('filter', lambda: lab.type('win77'), lambda s: '▌' in s and 'win77' in s and 'win1 ' not in s and 'win0' not in s)
    lab.keys('C-u', 'C-r')
    lab.see('search >')
    timed('first deep search, every pane', lambda: lab.type('marker'), lambda s: 'match 1/1' in s)
    lab.keys('C-u')
    time.sleep(.5)
    timed('next deep search', lambda: lab.type('ordinary'), lambda s: f'match 1/{min(lines, 5000)}' in s)
    timed('step to the next match', lambda: lab.keys('M-n'), lambda s: 'match 2/' in s)
finally:
    lab.stop()
