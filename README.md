# tmux-spyglass

Find any tmux pane by name, by what is on its screen or in its scrollback, or by the files under it. Close it from the same list, and undo that.

```
┌─ spyglass ────────────────────────────────────────────────────────────┐
│search > timeout             │match 2/4  line 1207                      │
│  M-c case:any  M-r regex    │                                          │
│  M-w word:off  M-s in:panes │  retrying in 5s                          │
│  api                        │  ERROR upstream timeout after 30s        │
│    0.0 edit nvim  src/api   │  retrying in 10s                         │
│▌   1   logs tail  4         │                                          │
│  web                        │                                          │
│    0   serve node  1        │                                          │
└────────────────────────────────────────────────────────────────────────┘
```

- **A grouped list.** Each session is a line of its own with its panes below, and stays in one piece while you filter. The cursor skips the headings.
- **A preview that lands on the match**, in the pane's own colours, with every hit marked and keys to step through them.
- **Deep search** with PCRE2 through the whole scrollback of every pane, or through the files under the panes' directories.
- **Soft close only.** Closing goes through a tool that can undo it. Without one, spyglass closes nothing.

## Requirements

- tmux 3.8 and fzf 0.75 (the versions it is tested with; older ones may work)
- Python 3.9 or newer, standard library only
- [ripgrep](https://github.com/BurntSushi/ripgrep) built with PCRE2, for deep search
- optional: [zoxide](https://github.com/ajeetdsouza/zoxide), to pick the directory of new sessions

## Install

With [TPM](https://github.com/tmux-plugins/tpm), then prefix + `I`:

```tmux
set -g @plugin 'dabstractor/tmux-spyglass'
```

By hand: clone the repository anywhere and add

```tmux
run-shell '/path/to/tmux-spyglass/spyglass.tmux'
```

Press **prefix + Ctrl+Space**. If that key is already bound, spyglass leaves it alone and says so; set `@spyglass-key`.

## Keys

| Key | Option | Does |
| --- | --- | --- |
| Enter | | jump to the pane; if nothing matches, create a session named as typed |
| Ctrl+Space | `@spyglass-create-key` | create a session named as typed even if something matches; refused if that name exists |
| Alt+Backspace, Ctrl+Backspace | `@spyglass-close-keys` | soft-close the highlighted pane |
| Ctrl+r | `@spyglass-search-key` | deep search on or off, keeping the query; Backspace on an empty query also leaves it |
| Alt+n, Alt+p | `@spyglass-next-key`, `@spyglass-prev-key` | next or previous match in the preview, wrapping |
| Alt+c | `@spyglass-case-key` | match case (off) |
| Alt+r | `@spyglass-regex-key` | regular expression (on) or fixed string |
| Alt+w | `@spyglass-word-key` | whole words (off) |
| Alt+s | `@spyglass-scope-key` | search panes or files |
| Alt+h | `@spyglass-hidden-key` | files: include hidden ones (on) |
| Alt+i | `@spyglass-ignored-key` | files: include gitignored ones (off) |
| Esc | | leave |

The rest are fzf's editing keys. Key options take fzf key names, several if separated by commas, or `none`. They must start with `ctrl-`, `alt-`, `shift-` or be a function key.

New sessions start in zoxide's best match for the name, or in `$HOME`.

## Options

Read each time the popup opens, except the first two, which apply when the plugin loads.

| Option | Default | |
| --- | --- | --- |
| `@spyglass-key` | `C-Space` | prefix key that opens the popup, or `none` |
| `@spyglass-force-key` | `off` | `on` lets that key replace an existing binding |
| `@spyglass-width`, `@spyglass-height` | `80%` | popup size |
| `@spyglass-preview-window` | `right,60%,border-left,<50(down,60%,border-top)` | fzf's `--preview-window` |
| `@spyglass-close-command` | | how to soft-close a pane, see below |
| `@spyglass-close-focus` | `on` | show the pane to the client while the command runs |
| `@spyglass-files-max` | `300` | most files listed |
| `@spyglass-timeout` | `5` | seconds a search may take |
| `@spyglass-debounce` | `120` | milliseconds without typing before a deep search starts |

## Closing

Spyglass never kills a pane. It uses, in this order:

1. `@spyglass-close-command`, a shell command. `{socket}`, `{pane}`, `{client}`, `{window}` and `{session}` are replaced, already quoted:

   ```tmux
   set -g @spyglass-close-command '~/bin/soft-close close {socket} pane {pane} {client}'
   ```

2. [tmux-soft-close](https://github.com/dabstractor/tmux-soft-close), if loaded with a `@soft-close-pane-key`. Spyglass runs what that key runs.

With neither, it says so and does nothing.

Soft-close tools act on the pane their client is looking at and give the undo to that client. So spyglass switches the client to the pane behind the popup, runs the command and switches back. Your hooks do not run for its own switches (tmux 3.8 or newer). **Leave the popup and press your usual undo key, soon:** the tool's own time limit for undo runs while the popup is open. Panes parked by either tool (`@soft-close-pending` or `@tmux_close_pending` set on their session) are not listed.

If the command leaves the pane open, the header shows its reason.

The close key acts only on a pane you could see highlighted when you pressed it. Pressed while the list is still catching up with the query, or again before the last close has finished, it closes nothing and the header says so.

### Ctrl+Backspace

Many terminals send Ctrl+Backspace as `^H`, the same byte as Ctrl+h. fzf cannot tell them apart, so **Ctrl+h closes too**. Terminals with extended keys send a distinct sequence, which tmux drops unless the program in the popup asks for it; spyglass asks, and this needs `extended-keys on` or `always`. Plain Backspace arrives as `^?` and only edits. If you have set tmux's `backspace` option to `C-h`, plain Backspace is `^H`, and Ctrl+Backspace is not used for closing.

To close with Alt+Backspace only: `set -g @spyglass-close-keys alt-bspace`.

## Deep search

Lines that a pane wrapped are searched as one line, so a match may cross a wrap; if the preview is too narrow for such a match, it draws those rows as one. The number after a pane or file is its count of matches. Enter on a pane opens copy mode with the current match under the cursor; `n` and `N` go on from there to the same text.

**Files** searches the directories the panes are in. `$HOME`, everything above it and `/` are skipped, which the header says, and directories inside another one are searched once. A file is listed under the pane whose directory holds it; Enter jumps to that pane. `.git` is always skipped.

## Privacy and temporary files

Deep search writes the text of the panes to a directory only you can read, in `$TMPDIR` or `/tmp`, and removes it when the popup ends, also when the client detaches or the terminal or server dies. If spyglass itself is killed with `SIGKILL`, the next start removes it.

Pasted text only ever becomes part of the query: line ends and tabs turn into spaces, other control characters are dropped. This relies on bracketed paste, which tmux and nearly all terminals support.

## Launching it yourself

```
scripts/open.sh <socket> <client> <pane> [width] [height]
```

```tmux
set -g @spyglass-key none
bind C-Space run-shell -b '/path/to/tmux-spyglass/scripts/open.sh #{q:socket_path} #{q:client_name} #{q:pane_id}'
```

It also works inside nested `if-shell` branches.

## Limits

- Pane text is captured when a deep search starts and again once it is 15 seconds old. That is the whole scrollback of every pane, in memory if `/tmp` is.
- The preview of a file shows at most 16 KB of a line, around the match.
- Stepping covers the first 5000 matches of a pane or file.
- Closing a pane in another session can change what `switch-client -l` returns to if there was no previous session, or if that session is on another client, waiting for its undo or showing an alert.
- When a close tool ends a whole session it moves the client to another one itself. Hooks see that move and the way back.
- In a directory searched as part of an enclosing one, the enclosing `.gitignore` applies.

## Tests

```sh
python3 -B tests/test_spyglass.py
```

They drive the real popup through a tmux inside a tmux, on private sockets, and never touch your server. The head of the file explains two variables that also test against a real soft-close tool. `tests/bench.py` measures many panes.

## License

[MIT](LICENSE)
