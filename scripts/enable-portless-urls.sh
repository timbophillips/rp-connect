#!/bin/sh
set -eu

root=$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd)
units=/etc/systemd/system

if [ "$(id -u)" -ne 0 ]; then
    echo "Run this script as root: sudo sh scripts/enable-portless-urls.sh" >&2
    exit 1
fi
if [ ! -d /run/systemd/system ] || ! command -v systemctl >/dev/null; then
    echo "This script requires a Linux host running systemd." >&2
    exit 1
fi
if [ ! -x /usr/lib/systemd/systemd-socket-proxyd ]; then
    echo "Missing /usr/lib/systemd/systemd-socket-proxyd; install the systemd socket proxy." >&2
    exit 1
fi

for unit in rp-connect-proxy@.service rp-connect-http.socket rp-connect-https.socket; do
    if [ ! -r "$root/scripts/$unit" ]; then
        echo "Missing repository unit: $root/scripts/$unit" >&2
        exit 1
    fi
    if [ -e "$units/$unit" ] && ! cmp -s "$root/scripts/$unit" "$units/$unit"; then
        echo "$units/$unit differs from the repository; inspect it before replacing it." >&2
        exit 1
    fi
done

for unit in rp-connect-proxy@.service rp-connect-http.socket rp-connect-https.socket; do
    if [ ! -e "$units/$unit" ]; then
        install -m 644 "$root/scripts/$unit" "$units/$unit"
    fi
done
systemctl daemon-reload
if ! systemctl enable --now rp-connect-http.socket rp-connect-https.socket; then
    echo "Could not enable both sockets; check that TCP ports 80 and 443 are free." >&2
    echo "One or both socket units may already be enabled; check their systemctl status." >&2
    exit 1
fi
for unit in rp-connect-http.socket rp-connect-https.socket; do
    if ! systemctl is-active --quiet "$unit"; then
        echo "$unit is not active; check its systemctl status." >&2
        exit 1
    fi
done

echo "Portless HTTPS listeners are active on ports 80 and 443."
echo "With Compose running and LAN names resolving, use https://radiopaedia.local and https://orthanc.local."
echo "Clients must trust Caddy's local CA; see the README."
