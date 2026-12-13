import json
import signal
import socket
import subprocess
import sys

ALIASES = ("radiopaedia.local", "orthanc.local")
AVAHI = "org.freedesktop.Avahi"
SERVER = AVAHI + ".Server"
GROUP = AVAHI + ".EntryGroup"


def lan_address():
    routes = json.loads(subprocess.check_output(
        ["ip", "-j", "-4", "route", "show", "default"], text=True
    ))
    if not routes:
        raise RuntimeError("No default IPv4 route; cannot advertise LAN aliases")
    route = min(routes, key=lambda item: item.get("metric", 0))
    device = route["dev"]
    addresses = json.loads(subprocess.check_output(
        ["ip", "-j", "-4", "address", "show", "dev", device], text=True
    ))
    usable = [
        address["local"]
        for interface in addresses
        for address in interface["addr_info"]
        if address["scope"] == "global"
    ]
    preferred = route.get("prefsrc")
    if preferred in usable:
        return socket.if_nametoindex(device), preferred
    if not usable:
        raise RuntimeError(f"No IPv4 address on default-route interface {device}")
    return socket.if_nametoindex(device), usable[0]


def refresh_aliases(group, published):
    current = lan_address()
    if current != published:
        group.Reset()
        interface, address = current
        for alias in ALIASES:
            group.AddAddress(interface, -1, 16, alias, address)
        group.Commit()
        print(f"Publishing {', '.join(ALIASES)} on {address}", flush=True)
    return current


def main():
    import dbus
    from dbus.mainloop.glib import DBusGMainLoop
    from gi.repository import GLib

    DBusGMainLoop(set_as_default=True)
    bus = dbus.SystemBus()
    server = dbus.Interface(bus.get_object(AVAHI, "/"), SERVER)
    if server.GetState() != 2:
        raise RuntimeError("Avahi is not ready")
    group = dbus.Interface(bus.get_object(AVAHI, server.EntryGroupNew()), GROUP)
    loop = GLib.MainLoop()
    published = None
    failed = False

    def fail(message):
        nonlocal failed
        print(message, file=sys.stderr, flush=True)
        failed = True
        loop.quit()

    def group_changed(state, error):
        if state in (3, 4):
            fail(f"Avahi alias registration failed (state {state}): {error}")
        elif state == 2:
            print("Avahi aliases established", flush=True)

    def server_changed(state, error):
        if state != 2:
            fail(f"Avahi is no longer ready (state {state}): {error}")

    def owner_changed(name, old_owner, new_owner):
        if old_owner and old_owner != new_owner:
            fail("Avahi disconnected; restarting alias publisher")

    def refresh():
        nonlocal published
        try:
            published = refresh_aliases(group, published)
        except (OSError, KeyError, ValueError, RuntimeError,
                subprocess.SubprocessError, dbus.DBusException) as error:
            fail(f"Cannot publish Avahi aliases: {error}")
            return False
        return True

    group.connect_to_signal("StateChanged", group_changed)
    server.connect_to_signal("StateChanged", server_changed)
    bus.add_signal_receiver(
        owner_changed, signal_name="NameOwnerChanged",
        dbus_interface="org.freedesktop.DBus", arg0=AVAHI,
    )
    signal.signal(signal.SIGTERM, lambda *_: loop.quit())
    signal.signal(signal.SIGINT, lambda *_: loop.quit())
    if not refresh():
        return 1
    GLib.timeout_add_seconds(5, refresh)
    loop.run()
    return int(failed)


if __name__ == "__main__":
    import dbus

    try:
        sys.exit(main())
    except (OSError, dbus.DBusException, RuntimeError) as error:
        print(f"Avahi alias publisher failed: {error}", file=sys.stderr)
        sys.exit(1)
