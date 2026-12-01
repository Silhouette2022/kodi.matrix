"""Probe classification and cleanup using real local subprocesses, no network."""
import base64
import importlib.util
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import MagicMock, patch

path = Path(__file__).resolve().parents[1] / 'tools' / 'test_vpngate.py'
spec = importlib.util.spec_from_file_location('vpngate_scan', path)
scan = importlib.util.module_from_spec(spec)
spec.loader.exec_module(scan)


class ScanTests(unittest.TestCase):
    def setUp(self):
        scan.STOP.clear()
        self.profile = b'client\ndev tun\nproto tcp\nremote 127.0.0.1 1194\n'
        self.row = {'#HostName': 'test', 'IP': '127.0.0.1', 'CountryShort': 'JP',
                    'OpenVPN_ConfigData_Base64': base64.b64encode(self.profile).decode()}
        self.args = SimpleNamespace(openvpn='/usr/sbin/openvpn', tcp_timeout=0.1, timeout=0.3)

    def run_probe(self, text, exit_now=False):
        popen = subprocess.Popen
        children = []
        script = ('import time; print({!r},flush=True); '.format(text) +
                  ('raise SystemExit(0)' if exit_now else 'time.sleep(60)'))
        def start(command, **kwargs):
            self.assertIn('--route-noexec', command)
            self.assertIn('--ifconfig-noexec', command)
            self.assertEqual(command[command.index('--dev') + 1], 'null')
            child = popen([sys.executable, '-c', script], **kwargs)
            children.append(child)
            return child
        with tempfile.TemporaryDirectory() as directory:
            with patch.object(scan.socket, 'create_connection', return_value=MagicMock()), \
                 patch.object(scan.subprocess, 'Popen', side_effect=start):
                result = scan.test_server(1, self.row, self.args, Path(directory))
            self.assertIsNotNone(children[0].poll())
            if result['profile']:
                self.assertEqual(Path(result['profile']).read_bytes(), self.profile)
        return result

    def test_success_requires_initialization_and_saves_profile(self):
        result = self.run_probe('Initialization Sequence Completed')
        self.assertEqual(result['status'], 'openvpn_ready')
        self.assertTrue(result['profile'])

    def test_auth_failure_with_exit_zero_is_not_success(self):
        result = self.run_probe('AUTH: Received control message: AUTH_FAILED', exit_now=True)
        self.assertEqual(result['status'], 'auth_failed')
        self.assertFalse(result['profile'])

    def test_timeout_stops_child(self):
        result = self.run_probe('TLS negotiation pending')
        self.assertEqual(result['status'], 'openvpn_timeout')

    def test_tcp_timeout_skips_openvpn(self):
        with tempfile.TemporaryDirectory() as directory:
            with patch.object(scan.socket, 'create_connection', side_effect=socket.timeout()), \
                 patch.object(scan.subprocess, 'Popen') as popen:
                result = scan.test_server(1, self.row, self.args, Path(directory))
        self.assertEqual(result['status'], 'tcp_timeout')
        popen.assert_not_called()

    def test_no_openvpn_profile_is_reported(self):
        row = dict(self.row, OpenVPN_ConfigData_Base64='')
        result = scan.test_server(1, row, self.args, Path('/tmp'))
        self.assertEqual(result['status'], 'no_openvpn_profile')


if __name__ == '__main__':
    unittest.main()
