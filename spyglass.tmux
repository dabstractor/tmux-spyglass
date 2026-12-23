#!/bin/sh
# tmux-spyglass entry point, run by TPM or by `run-shell <path>/spyglass.tmux`.
# Its only job is the prefix key; everything else is read when the popup opens.
dir=$(CDPATH='' cd -- "$(dirname -- "$0")" && pwd) || exit 1
script=$dir/scripts/open.sh

say() { tmux display-message "spyglass: $1"; }

# Quote for /bin/sh, and keep tmux from expanding a # in the path.
quoted=$(printf '%s' "$script" | sed "s/'/'\\\\''/g; s/#/##/g")
command="'$quoted' #{q:socket_path} #{q:client_name} #{q:pane_id}"

key=$(tmux show-options -gqv @spyglass-key)
[ -n "$key" ] || key=C-Space
[ "$key" = none ] && exit 0

# Never take a key that does something else, unless told to.
bound=$(tmux list-keys -T prefix "$key" 2>/dev/null)
case $bound in
    ''|*spyglass*/scripts/open.sh*|*"$script"*) ;;
    *)
        if [ "$(tmux show-options -gqv @spyglass-force-key)" != on ]; then
            say "prefix $key is already bound, so it was left alone; set @spyglass-key to another key, or to none"
            exit 0
        fi ;;
esac
tmux bind-key -N 'spyglass: find a pane' -T prefix "$key" run-shell -b "$command" ||
    say "cannot bind @spyglass-key '$key'"
exit 0
