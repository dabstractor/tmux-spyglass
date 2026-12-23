#!/bin/sh
# Open the tmux-spyglass popup. Call it from any binding, nested if-shell included:
#
#   run-shell -b '<dir>/scripts/open.sh #{q:socket_path} #{q:client_name} #{q:pane_id}'
#
# usage: open.sh <socket> <client> <pane> [width] [height]
# Width and height override @spyglass-width and @spyglass-height (default 80%).
if [ $# -lt 3 ]; then
    echo 'usage: open.sh <socket> <client> <pane> [width] [height]' >&2
    exit 2
fi
socket=$1 client=$2 pane=$3 width=${4:-} height=${5:-}
dir=$(CDPATH='' cd -- "$(dirname -- "$0")" && pwd) || exit 1

for tool in fzf python3; do
    if ! command -v "$tool" >/dev/null 2>&1; then
        tmux -N -S "$socket" display-message -c "$client" "spyglass: $tool is required and was not found in PATH"
        exit 0
    fi
done
[ -n "$width" ] || width=$(tmux -N -S "$socket" show-options -gqv @spyglass-width)
[ -n "$height" ] || height=$(tmux -N -S "$socket" show-options -gqv @spyglass-height)

exec tmux -N -S "$socket" display-popup -c "$client" -t "$pane" -E \
    -w "${width:-80%}" -h "${height:-80%}" -x C -y C -T ' spyglass ' \
    python3 -ISB "$dir/spyglass.py" run "$socket" "$client" "$pane"
