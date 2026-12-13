import importlib.util
import json
import unittest
from pathlib import Path
from unittest.mock import Mock, call, patch


ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location("mdns_aliases", ROOT / "scripts" / "mdns_aliases.py")
mdns = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(mdns)


class LanAddressTests(unittest.TestCase):
    @patch.object(mdns.socket, "if_nametoindex", return_value=7)
    @patch.object(mdns.subprocess, "check_output")
    def test_selects_lowest_metric_and_tracks_preferred_address(self, run, index):
        routes = [
            {"dev": "other", "metric": 200},
            {"dev": "lan", "metric": 100, "prefsrc": "192.0.2.3"},
        ]
        addresses = [{"addr_info": [
            {"scope": "global", "local": "192.0.2.2"},
            {"scope": "global", "local": "192.0.2.3"},
        ]}]
        run.side_effect = [json.dumps(routes), json.dumps(addresses)]

        self.assertEqual(mdns.lan_address(), (7, "192.0.2.3"))
        index.assert_called_once_with("lan")

    @patch.object(mdns.subprocess, "check_output", return_value="[]")
    def test_missing_default_route_is_explicit(self, run):
        with self.assertRaisesRegex(RuntimeError, "No default IPv4 route"):
            mdns.lan_address()

    @patch.object(mdns.subprocess, "check_output")
    def test_missing_lan_address_is_explicit(self, run):
        run.side_effect = [
            '[{"dev":"lan"}]',
            '[{"addr_info":[{"scope":"host","local":"127.0.0.1"}]}]',
        ]
        with self.assertRaisesRegex(RuntimeError, "No IPv4 address"):
            mdns.lan_address()

    @patch.object(mdns, "lan_address", side_effect=[
        (7, "192.0.2.3"), (7, "192.0.2.3"), (7, "192.0.2.4"),
    ])
    def test_address_change_republishes_both_aliases(self, address):
        group = Mock()
        published = None
        for _ in range(3):
            published = mdns.refresh_aliases(group, published)

        self.assertEqual(published, (7, "192.0.2.4"))
        self.assertEqual(group.Reset.call_count, 2)
        self.assertEqual(group.Commit.call_count, 2)
        self.assertEqual(group.AddAddress.call_args_list, [
            call(7, -1, 16, "radiopaedia.local", "192.0.2.3"),
            call(7, -1, 16, "orthanc.local", "192.0.2.3"),
            call(7, -1, 16, "radiopaedia.local", "192.0.2.4"),
            call(7, -1, 16, "orthanc.local", "192.0.2.4"),
        ])


if __name__ == "__main__":
    unittest.main()
