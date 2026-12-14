import errno
import os
import selectors
import signal
import socket
import subprocess
import sys
import threading
import time


HOST_BUS = "/host-dbus/system_bus_socket"
LOCAL_BUS = "/tmp/rp-connect-dbus.sock"
PRIVATE_BUS = "/tmp/rp-connect-private-dbus.sock"


def host_uid(uid, uid_map):
    for line in uid_map:
        inside, outside, count = map(int, line.split())
        if inside <= uid < inside + count:
            return outside + uid - inside
    raise RuntimeError(f"No host UID mapping for container UID {uid}")


def read_auth_line(connection):
    line = bytearray()
    while not line.endswith(b"\r\n"):
        part = connection.recv(1)
        if not part:
            raise ConnectionError("D-Bus authentication connection closed")
        line.extend(part)
        if len(line) > 4096:
            raise RuntimeError("D-Bus authentication line exceeds 4096 bytes")
    return bytes(line)


def proxy_connection(client, mapped_uid):
    with client, socket.socket(socket.AF_UNIX) as upstream:
        upstream.connect(HOST_BUS)
        first = read_auth_line(client)
        if not first.startswith(b"\0AUTH EXTERNAL "):
            raise RuntimeError("Unexpected D-Bus authentication mechanism")
        uid = str(mapped_uid).encode().hex().encode()
        upstream.sendall(b"\0AUTH EXTERNAL " + uid + b"\r\n")
        response = read_auth_line(upstream)
        client.sendall(response)
        if not response.startswith(b"OK "):
            raise RuntimeError(f"Host D-Bus authentication failed: {response!r}")

        while True:
            command = read_auth_line(client)
            if command == b"NEGOTIATE_UNIX_FD\r\n":
                client.sendall(b"ERROR Unix file descriptors are not supported\r\n")
            elif command == b"BEGIN\r\n":
                upstream.sendall(command)
                break
            else:
                raise RuntimeError(f"Unexpected D-Bus authentication command: {command!r}")

        with selectors.DefaultSelector() as selector:
            selector.register(client, selectors.EVENT_READ, upstream)
            selector.register(upstream, selectors.EVENT_READ, client)
            while True:
                for key, _ in selector.select():
                    data = key.fileobj.recv(65536)
                    if not data:
                        return
                    key.data.sendall(data)


def serve(listener, mapped_uid):
    while True:
        client, _ = listener.accept()
        try:
            proxy_connection(client, mapped_uid)
        except (OSError, RuntimeError) as error:
            print(f"Host D-Bus proxy failed: {error}", file=sys.stderr, flush=True)


def drop_rootful_privileges():
    with open("/proc/self/uid_map", encoding="ascii") as uid_map:
        mapped_uid = host_uid(os.getuid(), uid_map)
    if os.getuid() == 0 and mapped_uid == 0:
        os.setgroups([])
        os.setgid(65534)
        os.setuid(65534)


def check_mdns_port(port=5353):
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
        try:
            probe.bind(("", port))
        except OSError as error:
            if error.errno == errno.EADDRINUSE:
                raise RuntimeError(
                    "UDP 5353 is already in use; cannot start a second mDNS responder"
                ) from error
            raise


def start_private_avahi(environment, children):
    check_mdns_port()
    if os.getuid() == 0:
        os.setgroups([])
        os.setgid(65534)
        os.setuid(65534)
    address = f"unix:path={PRIVATE_BUS}"
    environment["DBUS_SYSTEM_BUS_ADDRESS"] = address
    bus = subprocess.Popen([
        "dbus-daemon", "--session", "--nofork", "--nopidfile", f"--address={address}",
    ], env=environment)
    children.append(bus)
    last_error = None
    for _ in range(100):
        if os.path.exists(PRIVATE_BUS):
            break
        if bus.poll() is not None:
            raise RuntimeError(f"Private D-Bus exited with status {bus.returncode}")
        time.sleep(0.1)
    else:
        raise RuntimeError("Private D-Bus did not start")

    avahi = subprocess.Popen([
        "avahi-daemon", "--no-chroot", "--no-drop-root", "--no-rlimits",
        "--file=/opt/rp-connect/mdns-container.conf",
    ], env=environment)
    children.append(avahi)

    import dbus

    for _ in range(100):
        if avahi.poll() is not None:
            raise RuntimeError(f"Private Avahi exited with status {avahi.returncode}")
        try:
            bus_connection = dbus.bus.BusConnection(address)
            server = bus_connection.get_object("org.freedesktop.Avahi", "/")
            state = server.GetState(dbus_interface="org.freedesktop.Avahi.Server")
            bus_connection.close()
            if state == 2:
                print("Using container Avahi daemon", flush=True)
                return
        except dbus.DBusException as error:
            last_error = error
        time.sleep(0.1)
    raise RuntimeError(f"Private Avahi did not become ready: {last_error}")


def main():
    import dbus

    drop_rootful_privileges()
    with open("/proc/self/uid_map", encoding="ascii") as uid_map:
        mapped_uid = host_uid(os.getuid(), uid_map)
    environment = os.environ.copy()
    children = []
    listener = None
    stopping = False

    def stop(*_):
        nonlocal stopping
        stopping = True
        for child in children:
            if child.poll() is None:
                child.terminate()

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    try:
        use_host = False
        if os.path.exists(HOST_BUS):
            listener = socket.socket(socket.AF_UNIX)
            listener.bind(LOCAL_BUS)
            listener.listen(4)
            threading.Thread(target=serve, args=(listener, mapped_uid), daemon=True).start()
            address = f"unix:path={LOCAL_BUS}"
            bus = dbus.bus.BusConnection(address)
            use_host = bus.name_has_owner("org.freedesktop.Avahi")
            if not use_host and "org.freedesktop.Avahi" in bus.list_activatable_names():
                bus.start_service_by_name("org.freedesktop.Avahi")
                use_host = True
            bus.close()
            if use_host:
                environment["DBUS_SYSTEM_BUS_ADDRESS"] = address
                print("Using host Avahi daemon", flush=True)
        if not use_host:
            start_private_avahi(environment, children)

        publisher = subprocess.Popen(
            [sys.executable, "-u", "-B", "/opt/rp-connect/mdns_aliases.py"],
            env=environment,
        )
        children.append(publisher)
        while publisher.poll() is None:
            for child in children[:-1]:
                if child.poll() is not None and not stopping:
                    raise RuntimeError(f"mDNS dependency exited with status {child.returncode}")
            time.sleep(0.5)
        return 0 if stopping else publisher.returncode
    finally:
        stop()
        for child in children:
            try:
                child.wait(timeout=5)
            except subprocess.TimeoutExpired:
                child.kill()
                child.wait()
        if listener is not None:
            listener.close()


if __name__ == "__main__":
    import dbus

    try:
        sys.exit(main())
    except (OSError, RuntimeError, ValueError, dbus.DBusException) as error:
        print(f"Cannot start mDNS publisher: {error}", file=sys.stderr)
        sys.exit(1)
