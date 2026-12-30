#!/usr/bin/env bash
# Get Alice onto a computer that has nothing yet, and start her installer:
#
#   bash -c "$(wget -qO- https://raw.githubusercontent.com/jcronq/alice/master/get-alice.sh)"
#
# It installs git if that is missing, copies Alice's code to ~/alice and runs
# install.sh there, which asks before it does anything else. Run it again at any
# time: what is done stays done.
#
# ALICE_BRANCH=name in front takes that branch as it is now, to try something
# before it is released. alice-update goes on to the next release from there.
set -euo pipefail

main() {
    local where="${ALICE_DIR:-$HOME/alice}" from="${ALICE_SOURCE:-https://github.com/jcronq/alice.git}"
    if [ "$(id -u)" = 0 ]; then
        echo "Please run this as yourself, not as root and without sudo." >&2
        exit 1
    fi
    if ! command -v git >/dev/null 2>&1; then
        if ! command -v apt-get >/dev/null 2>&1; then
            echo "Please install git first, then run this again." >&2
            exit 1
        fi
        echo "Installing git. Your computer asks for your password (you don't see it while you type)."
        sudo apt-get update -qq && sudo apt-get install -y -qq git >/dev/null
    fi
    if [ -d "$where/.git" ]; then
        echo "Alice's code is in $where already."
    else
        echo "Copying Alice's code to $where ..."
        git clone --quiet ${ALICE_BRANCH:+--branch "$ALICE_BRANCH"} "$from" "$where"
        # Not on the branch itself: install.sh would offer the newest release instead.
        [ -z "${ALICE_BRANCH:-}" ] || git -C "$where" checkout --quiet --detach
    fi
    cd "$where"
    exec ./install.sh "$@"
}

main "$@"
