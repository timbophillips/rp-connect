#!/bin/sh
set -eu

root=$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd)

if ! /usr/bin/python3 -c 'import dbus; from gi.repository import GLib' >/dev/null; then
    echo "Install the system Python D-Bus and GObject bindings before continuing." >&2
    exit 1
fi
if ! command -v ip >/dev/null || ! systemctl is-active --quiet avahi-daemon; then
    echo "A running Avahi daemon and iproute2 are required." >&2
    exit 1
fi

mkdir -p "$HOME/.local/share/rp-connect" "$HOME/.config/systemd/user"
ln -sfn "$root/scripts/mdns_aliases.py" "$HOME/.local/share/rp-connect/mdns_aliases.py"
install -m 644 "$root/scripts/rp-connect-mdns.service" "$HOME/.config/systemd/user/"
systemctl --user daemon-reload
systemctl --user enable rp-connect-mdns.service
systemctl --user restart rp-connect-mdns.service
systemctl --user --no-pager status rp-connect-mdns.service
echo "Check journalctl --user -u rp-connect-mdns.service for alias registration."
