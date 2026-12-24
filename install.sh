#!/bin/sh
# Installs ros2bag2csv for this user, without sudo. Run it again to update.
#
#   ./install.sh               the command, the app menu entry and the skill for AI agents
#   ./install.sh --uninstall   removes all of it
set -eu

here=$(CDPATH='' cd -- "$(dirname -- "$0")" && pwd)
data=${XDG_DATA_HOME:-${HOME:?}/.local/share}
app=$data/ros2bag2csv/app
command=${HOME:?}/.local/bin/ros2bag2csv
files='ros2bag2csv ros2bag2csv.py ros2bag2csv_app.py ros2bag2csv_ui.py ros2bag2csv_ui.html ros2bag2csv.svg'
skill=skills/ros2bag2csv/SKILL.md
python=/usr/bin/python3  # the same choice as in the ros2bag2csv script
[ -x "$python" ] || python=python3

say() { printf '%s\n' "$*"; }
stop() { say "install.sh: $*" >&2; exit 1; }
ours() { [ -L "$command" ] && [ "$(readlink -- "$command")" = "$app/ros2bag2csv" ]; }

# Codex, OpenCode, Cursor and other agents read ~/.agents/skills, Claude Code reads its own folder.
each_skill_folder() {
    "$1" "$HOME/.agents/skills/ros2bag2csv"
    "$1" "${CLAUDE_CONFIG_DIR:-$HOME/.claude}/skills/ros2bag2csv"
}
add_skill() {
    mkdir -p -- "$1"
    cp -- "$here/$skill" "$1/SKILL.md"
    say "  Agent skill  $1/SKILL.md"
}
remove_skill() {
    [ -f "$1/SKILL.md" ] || return 0
    rm -- "$1/SKILL.md"
    rmdir -- "$1" 2>/dev/null || true  # stays if the user keeps other files there
    say "  $1"
}

install() {
    for file in $files "$skill"; do
        [ -f "$here/$file" ] || stop "$here/$file is missing. Run install.sh from a complete copy of the project."
    done
    command -v "$python" >/dev/null || stop 'Python 3.8 or newer is needed.'
    "$python" -c 'import sys; sys.exit(sys.version_info < (3, 8))' || stop "Python 3.8 or newer is needed, $python is older."
    if [ -e "$command" ] || [ -L "$command" ]; then
        ours || stop "$command exists already and is not from this installer. Move it away first."
    fi

    rm -rf -- "$app"
    mkdir -p -- "$app" "$(dirname -- "$command")"
    for file in $files; do
        cp -- "$here/$file" "$app/$file"
    done
    chmod +x "$app/ros2bag2csv"
    ln -sfn -- "$app/ros2bag2csv" "$command"
    say 'Installed ros2bag2csv:'
    say "  Command      $command"
    if problem=$("$python" "$app/ros2bag2csv_app.py" --install 2>&1); then
        say '  App menu     ros2bag2csv, also under "Open with" for .db3 and .mcap files'
    else
        say '  App menu     not added, because the desktop app cannot run here yet. The other commands work.'
        say "$problem" | sed 's/^/    /'
        say '    Then run install.sh again.'
    fi
    each_skill_folder add_skill
    case ":$PATH:" in
        *":$HOME/.local/bin:"*) ;;
        *)
            say ''
            say 'Note: ~/.local/bin is not in your PATH. Log out and in again, or add it in the settings of your shell.' ;;
    esac
    say ''
    say 'Start it from the app menu, or type:  ros2bag2csv'
    say 'All commands:                         ros2bag2csv --help'
}

uninstall() {
    say 'Removed ros2bag2csv:'
    if [ -f "$app/ros2bag2csv_app.py" ]; then
        "$python" "$app/ros2bag2csv_app.py" --uninstall >/dev/null 2>&1 && say '  App menu entry' || true
        rm -rf -- "$app"
        say "  $app"
    fi
    if ours; then
        rm -- "$command"
        say "  $command"
    fi
    each_skill_folder remove_skill
    [ ! -f "$data/ros2bag2csv/app.json" ] || say "The list of opened bags stays in $data/ros2bag2csv/app.json."
}

[ -z "${SUDO_USER-}" ] || [ "$(id -u)" != 0 ] || stop 'Run it without sudo. It installs into your home folder.'
case "${1-}" in
    '') install ;;
    --uninstall) uninstall ;;
    -h | --help) sed -n '2,/^set /{s/^# \{0,1\}//p;}' "$0" ;;
    *) stop "Unknown option: $1. Only --uninstall is known." ;;
esac
