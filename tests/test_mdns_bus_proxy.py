import importlib.util
import socket
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch


ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location("mdns_bus_proxy", ROOT / "scripts" / "mdns_bus_proxy.py")
proxy = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(proxy)


class BusProxyTests(unittest.TestCase):
    def test_uid_mapping(self):
        mapping = ["0 1000 1\n", "1 100000 65536\n"]
        self.assertEqual(proxy.host_uid(0, mapping), 1000)
        self.assertEqual(proxy.host_uid(2, mapping), 100001)
        with self.assertRaisesRegex(RuntimeError, "No host UID mapping"):
            proxy.host_uid(65537, mapping)

    def test_existing_mdns_listener_prevents_second_responder(self):
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as existing:
            existing.bind(("127.0.0.1", 0))
            with self.assertRaisesRegex(RuntimeError, "already in use"):
                proxy.check_mdns_port(existing.getsockname()[1])

    def test_authentication_uses_host_uid_and_disables_fd_passing(self):
        errors = []
        requests = []
        with tempfile.TemporaryDirectory() as directory:
            path = str(Path(directory) / "bus")
            with socket.socket(socket.AF_UNIX) as server:
                server.bind(path)
                server.listen()
                server.settimeout(5)
                client, accepted = socket.socketpair()
                client.settimeout(5)

                def upstream():
                    try:
                        connection, _ = server.accept()
                        with connection:
                            connection.settimeout(5)
                            requests.append(proxy.read_auth_line(connection))
                            connection.sendall(b"OK test-guid\r\n")
                            requests.append(proxy.read_auth_line(connection))
                            requests.append(connection.recv(16))
                            connection.sendall(b"reply")
                    except (OSError, RuntimeError) as error:
                        errors.append(error)

                def relay():
                    try:
                        proxy.proxy_connection(accepted, 1000)
                    except (OSError, RuntimeError) as error:
                        errors.append(error)

                with patch.object(proxy, "HOST_BUS", path):
                    server_thread = threading.Thread(target=upstream)
                    proxy_thread = threading.Thread(target=relay)
                    server_thread.start()
                    proxy_thread.start()
                    with client:
                        client.sendall(b"\0AUTH EXTERNAL 30\r\n")
                        self.assertEqual(proxy.read_auth_line(client), b"OK test-guid\r\n")
                        client.sendall(b"NEGOTIATE_UNIX_FD\r\n")
                        self.assertTrue(proxy.read_auth_line(client).startswith(b"ERROR "))
                        client.sendall(b"BEGIN\r\nrequest")
                        self.assertEqual(client.recv(16), b"reply")
                    server_thread.join(5)
                    proxy_thread.join(5)

                self.assertFalse(server_thread.is_alive())
                self.assertFalse(proxy_thread.is_alive())
                self.assertEqual(errors, [])
                self.assertEqual(requests, [
                    b"\0AUTH EXTERNAL 31303030\r\n", b"BEGIN\r\n", b"request",
                ])


if __name__ == "__main__":
    unittest.main()
