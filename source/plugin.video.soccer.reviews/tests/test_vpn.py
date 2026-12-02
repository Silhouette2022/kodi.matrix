"""Offline tests: simulate management over pipes to avoid sandbox sockets."""
import ast
import base64
import io
import http.client
import json
import os
import select
import socket
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
import re
from unittest.mock import Mock, patch
import urllib.error
import urllib.request

ROOT = Path(__file__).resolve().parents[1]
PLAYER_HTML = b'src="/image.png" script:window.open(/play,x>Play<'
sys.path.insert(0, str(ROOT / 'resources' / 'lib'))
import vpn
import vpn_settings

FAKE_OPENVPN = '''
import sys
for line in sys.stdin.buffer:
    if line == b'hold release\\n':
        break
if sys.argv[1] == 'ready':
    sys.stdout.buffer.write(b'>STATE:123,CONNECTED,SUCCESS,10.0.0.2,1.2.3.4,443,,\\r\\n')
    sys.stdout.buffer.flush()
if sys.argv[1] == 'fatal':
    sys.stderr.write('ERROR: Cannot ioctl TUNSETIFF tun: Operation not permitted\\n')
    sys.stderr.flush()
    sys.exit(1)
for line in sys.stdin.buffer:
    if line == b'signal SIGTERM\\n':
        break
'''


class PipeControl:
    def __init__(self, child):
        self.child = child

    def settimeout(self, value):
        self.timeout = value

    def sendall(self, data):
        os.write(self.child.stdin.fileno(), data)

    def recv(self, size):
        if not select.select([self.child.stdout], [], [], self.timeout)[0]:
            raise socket.timeout()
        return os.read(self.child.stdout.fileno(), size)

    def close(self):
        self.child.stdin.close()
        self.child.stdout.close()


class VPNTests(unittest.TestCase):
    def setUp(self):
        self.children = []
        self.commands = []
        real_popen = subprocess.Popen

        def start(command, **kwargs):
            self.commands.append(command)
            kwargs.update(stdin=subprocess.PIPE, stdout=subprocess.PIPE)
            child = real_popen([sys.executable, '-c', FAKE_OPENVPN,
                                self.mode], **kwargs)
            self.children.append(child)
            return child

        self.mode = 'ready'
        self.popen = patch.object(vpn.subprocess, 'Popen', side_effect=start)
        self.which = patch.object(vpn.shutil, 'which', return_value='/usr/sbin/openvpn')
        listener = Mock()
        listener.accept.side_effect = lambda: (PipeControl(self.children[-1]), None)
        self.socket = patch.object(vpn.socket, 'socket', return_value=listener)
        self.popen.start()
        self.which.start()
        self.socket.start()
        self.addCleanup(self.popen.stop)
        self.addCleanup(self.which.stop)
        self.addCleanup(self.socket.stop)

    def assert_stopped(self, session):
        self.assertIsNotNone(self.children[-1].poll())
        self.assertFalse(os.path.exists(session.directory))

    def test_success_and_sudo_cleanup(self):
        for sudo in (False, True):
            with vpn.OpenVPNSession(b'client\n', use_sudo=sudo) as session:
                self.assertIsNone(self.children[-1].poll())
            self.assert_stopped(session)
            self.assertEqual(self.commands[-1][:3] == ['sudo', '-n', '--'], sudo)

    def test_http_exception_disconnects(self):
        with self.assertRaises(urllib.error.HTTPError):
            with vpn.OpenVPNSession(b'client\n') as session:
                raise urllib.error.HTTPError('https://test', 403, 'blocked', {}, None)
        self.assert_stopped(session)

    def test_timeout_disconnects(self):
        self.mode = 'waiting'
        session = vpn.OpenVPNSession(b'client\n', timeout=0.3)
        with self.assertRaisesRegex(vpn.VPNError, 'Timed out'):
            with session:
                self.fail('Must not fetch before connected')
        self.assert_stopped(session)

    def test_cancel_disconnects(self):
        checks = iter([False, False, True])
        self.mode = 'waiting'
        session = vpn.OpenVPNSession(b'client\n', cancelled=lambda: next(checks, True))
        with self.assertRaisesRegex(vpn.VPNError, 'cancelled'):
            with session:
                self.fail('Cancelled')
        self.assert_stopped(session)

    def test_start_failure_cleans_files(self):
        session = vpn.OpenVPNSession(b'client\n')
        with patch.object(vpn.subprocess, 'Popen', side_effect=OSError('failed')):
            with self.assertRaisesRegex(vpn.VPNError, 'failed'):
                with session:
                    pass
        self.assertFalse(os.path.exists(session.directory))

    def test_management_close_preserves_fatal_output_and_exit_code(self):
        self.mode = 'fatal'
        session = vpn.OpenVPNSession(b'client\n')
        with self.assertRaises(vpn.VPNError) as caught:
            with session:
                self.fail('Must not fetch after OpenVPN fails')
        self.assertIn('OpenVPN exit code: 1', str(caught.exception))
        self.assertIn('Cannot ioctl TUNSETIFF tun: Operation not permitted', str(caught.exception))
        self.assert_stopped(session)

    def test_fetch_returns_only_after_disconnect(self):
        with tempfile.TemporaryDirectory() as directory:
            profile = Path(directory) / 'romania.ovpn'
            profile.write_bytes(b'client\n')
            result = vpn.fetch_via_vpn(lambda: b'page', str(profile))
        self.assertEqual(result, b'page')
        self.assertIsNotNone(self.children[-1].poll())

    def test_profile_is_logged_before_connection(self):
        messages = []
        def log(message):
            self.assertFalse(self.children)
            messages.append(message)
        with tempfile.TemporaryDirectory() as directory:
            profile = Path(directory) / 'romania.ovpn'
            profile.write_bytes(b'client\nremote romania.example 1194\n')
            vpn.fetch_via_vpn(lambda: None, str(profile), log=log)
        self.assertEqual(len(messages), 1)
        self.assertIn('Profile attempt 1', messages[0])
        self.assertIn('romania.ovpn', messages[0])
        self.assertIn('remote romania.example 1194', messages[0])

    def test_profile_log_redacts_secrets_without_changing_profile(self):
        profile = (b'client\nremote romania.example 1194\n<key>\nprivate-value\n</key>\n'
                   b'<tls-auth>\nshared-value\n</tls-auth>\n'
                   b'<auth-user-pass>\nuser-value\npassword-value\n</auth-user-pass>\n'
                   b'auth-token token-value\naskpass credentials-file\n')
        text = vpn.profile_for_log(profile)
        self.assertIn('remote romania.example 1194', text)
        self.assertIn('[REDACTED]', text)
        for secret in ('private-value', 'shared-value', 'user-value', 'password-value',
                       'token-value', 'credentials-file'):
            self.assertNotIn(secret, text)
            self.assertIn(secret.encode(), profile)

    def test_gate_selects_romania_and_sorts_numerically(self):
        header = '#HostName,Score,CountryShort,OpenVPN_ConfigData_Base64\n'
        rows = ['*vpn_servers\n', header]
        for country, score, data in [('RU', 999, b'ru'), ('RO', 9, b'low'), ('RO', 100, b'high')]:
            rows.append('host,{},{},{}\n'.format(score, country, base64.b64encode(data).decode()))
        response = Mock()
        response.__enter__ = Mock(side_effect=lambda: io.BytesIO(''.join(rows).encode()))
        response.__exit__ = Mock(return_value=False)
        with patch.object(vpn.urllib.request, 'urlopen', return_value=response):
            self.assertEqual(vpn.country_profiles('RO'), [b'high', b'low'])
            self.assertEqual(vpn.country_profiles('ru'), [b'ru'])

    def test_no_romania_fails_explicitly(self):
        response = Mock()
        response.__enter__ = Mock(return_value=io.BytesIO(
            b'*vpn_servers\n#HostName,CountryShort,OpenVPN_ConfigData_Base64\nx,RU,eA==\n'))
        response.__exit__ = Mock(return_value=False)
        with patch.object(vpn.urllib.request, 'urlopen', return_value=response):
            with self.assertRaisesRegex(vpn.VPNNoServersError, 'no OpenVPN server for RO'):
                vpn.country_profiles('RO')

    def test_fetch_uses_selected_country(self):
        with patch.object(vpn, 'country_profiles', return_value=[b'client\n']) as profiles:
            self.assertEqual(vpn.fetch_via_vpn(lambda: b'page', country='JP'), b'page')
        profiles.assert_called_once_with('JP')

    def test_country_profiles_include_fourth_server(self):
        rows = [{'CountryShort': 'US', 'Score': str(score),
                 'OpenVPN_ConfigData_Base64': base64.b64encode(str(score).encode()).decode()}
                for score in range(1, 5)]
        with patch.object(vpn, 'vpn_gate_servers', return_value=rows):
            self.assertEqual(vpn.country_profiles('US'), [b'4', b'3', b'2', b'1'])

    def test_fetch_reaches_fourth_server_after_three_failures(self):
        profiles = [b'client\n'] * 4
        ready = Mock(__enter__=Mock(), __exit__=Mock(return_value=False))
        fetch = Mock(return_value=b'page')
        with patch.object(vpn, 'country_profiles', return_value=profiles), \
             patch.object(vpn, 'OpenVPNSession',
                          side_effect=[vpn.VPNError('auth failed'), vpn.VPNError('timeout'),
                                       vpn.VPNError('timeout'), ready]) as session:
            self.assertEqual(vpn.fetch_via_vpn(fetch, country='US'), b'page')
        self.assertEqual(session.call_count, 4)
        fetch.assert_called_once()
        ready.__exit__.assert_called_once()

    def test_rejects_downloaded_scripts_and_detached_profiles(self):
        for profile, downloaded in [(b'plugin /tmp/plugin.so\n', True),
                                    (b'up /tmp/script\n', True),
                                    (b'daemon\n', False),
                                    (b'management /tmp/other unix\n', False)]:
            with self.assertRaises(vpn.VPNError):
                vpn._validate_profile(profile, downloaded)


class LoaderTests(unittest.TestCase):
    def loader(self, enabled):
        # Extract the real loader without executing Kodi's menu dispatcher.
        tree = ast.parse((ROOT / 'default.py').read_text())
        nodes = [node for node in tree.body
                 if isinstance(node, ast.FunctionDef) and node.name in
                 {'read_url', 'gtv_newsids', 'gtv_player_links', 'GTV_show', 'GTV_list', 'get_rutube'}]
        addon = Mock()
        addon.getSetting.side_effect = lambda key: {'vpn': enabled, 'sudo': 'true',
                                                   'vpn_country': 'JP',
                                                   'vpn_profile': '/romania.ovpn'}[key]
        namespace = dict(urllib=__import__('urllib'), http=__import__('http'), __addon__=addon,
                         xbmcvfs=Mock(translatePath=lambda path: path),
                         xbmc=Mock(), xbmcgui=Mock(), VPNError=vpn.VPNError,
                         VPNCleanupError=vpn.VPNCleanupError,
                         VPNNoServersError=vpn.VPNNoServersError,
                         re=re, json=json, dbg_log=Mock(), pluginhandle=1,
                         gtv_start='https://test', gtv_hl_pg='https://test/obzors/page/',
                         sys=Mock(argv=['plugin://soccer']), art2_icon='fanart.png', add_dir=Mock(),
                         xbmcplugin=Mock(), get_url=Mock(),
                         BeautifulSoup=Mock(return_value=Mock(find_all=Mock(return_value=[]))),
                         fetch_via_vpn=Mock(side_effect=lambda fetch, **kw: fetch()))
        exec(compile(ast.Module(body=nodes, type_ignores=[]), 'loader', 'exec'), namespace)
        namespace['xbmc'].Monitor.return_value.abortRequested.return_value = False
        return namespace

    def test_shared_loader_never_starts_vpn(self):
        for enabled in ('false', 'true'):
            namespace = self.loader(enabled)
            response = Mock()
            response.read.return_value = b'page'
            manager = Mock(__enter__=Mock(return_value=response), __exit__=Mock(return_value=False))
            with patch.object(urllib.request, 'urlopen', return_value=manager):
                self.assertEqual(namespace['read_url']('https://test'), b'page')
            namespace['fetch_via_vpn'].assert_not_called()
            manager.__exit__.assert_called_once()

    def test_reviews_listing_does_not_start_vpn(self):
        namespace = self.loader('true')
        namespace['get_url'].return_value = b'listing'
        namespace['GTV_list']('https://test/obzors/page/', '1')
        namespace['get_url'].assert_called_once_with('https://test/obzors/page/1/')
        namespace['fetch_via_vpn'].assert_not_called()

    def test_rutube_stays_direct_with_vpn_setting_enabled(self):
        namespace = self.loader('true')
        response = Mock()
        response.read.return_value = b'{"video_balancer":{"m3u8":"https://test/video.m3u8"}}'
        manager = Mock(__enter__=Mock(return_value=response), __exit__=Mock(return_value=False))
        with patch.object(urllib.request, 'urlopen', return_value=manager) as urlopen:
            result = namespace['get_rutube']('https://rutube.ru/video/abc/')
        self.assertEqual(result, urllib.parse.quote_plus('https://test/video.m3u8'))
        self.assertEqual(urlopen.call_args.args[0].full_url,
                         'http://rutube.ru/api/play/options/abc?format=json')
        namespace['fetch_via_vpn'].assert_not_called()
        manager.__exit__.assert_called_once()

    def test_direct_newsid_and_links_avoid_vpn_even_when_enabled(self):
        for enabled in ('false', 'true'):
            namespace = self.loader(enabled)
            namespace['get_url'].side_effect = [b"'newsid': '42'", PLAYER_HTML]
            namespace['GTV_show']('https://test/match', 'Match')
            self.assertEqual(namespace['get_url'].call_count, 2)
            namespace['fetch_via_vpn'].assert_not_called()
            namespace['add_dir'].assert_called_once()
            namespace['xbmcplugin'].endOfDirectory.assert_called_once_with(1)

    def test_zero_direct_newsid_uses_one_vpn_session_for_page_and_players(self):
        namespace = self.loader('true')
        active, attempts = [], []
        def session(fetch, **kwargs):
            active.append(True)
            try:
                return fetch()
            finally:
                active.pop()
        def read(url, **kwargs):
            attempts.append(bool(active))
            if not active:
                return b'no newsid'
            return b"'newsid': '42'" if not kwargs else PLAYER_HTML
        namespace['fetch_via_vpn'].side_effect = session
        namespace['get_url'].side_effect = read
        namespace['xbmcplugin'].endOfDirectory.side_effect = lambda handle: self.assertFalse(active)
        namespace['GTV_show']('https://test/match', 'Match')
        self.assertEqual(attempts, [False, True, True])
        namespace['fetch_via_vpn'].assert_called_once()
        self.assertEqual(namespace['fetch_via_vpn'].call_args.kwargs['country'], 'JP')
        namespace['xbmcgui'].Dialog.return_value.notification.assert_not_called()

    def test_zero_newsid_with_vpn_disabled_stays_empty(self):
        namespace = self.loader('false')
        namespace['get_url'].return_value = b'no newsid'
        namespace['GTV_show']('https://test/match', 'Match')
        namespace['get_url'].assert_called_once_with('https://test/match')
        namespace['fetch_via_vpn'].assert_not_called()

    def test_connection_failure_notifies_without_another_direct_request(self):
        namespace = self.loader('true')
        namespace['get_url'].return_value = b'no newsid'
        namespace['fetch_via_vpn'].side_effect = vpn.VPNError('all servers failed')
        namespace['GTV_show']('https://test/match', 'Match')
        namespace['get_url'].assert_called_once_with('https://test/match')
        self.assertEqual(namespace['xbmcgui'].Dialog.return_value.notification.call_args.args[1],
                         'Page opened, but no links found.')
        namespace['xbmc'].log.assert_any_call('Soccer Reviews: final newsid count: 0', namespace['xbmc'].LOGINFO)
        namespace['xbmcplugin'].endOfDirectory.assert_called_once_with(1)

    def test_unavailable_country_has_specific_notification(self):
        namespace = self.loader('true')
        namespace['get_url'].return_value = b'no newsid'
        namespace['fetch_via_vpn'].side_effect = vpn.VPNNoServersError('VE')
        namespace['GTV_show']('https://test/match', 'Match')
        notification = namespace['xbmcgui'].Dialog.return_value.notification
        notification.assert_called_once()
        self.assertEqual(notification.call_args.args[:2],
                         ('Soccer Reviews: OpenVPN',
                          'No OpenVPN servers for VE. Choose another country in settings.'))
        namespace['add_dir'].assert_not_called()
        namespace['xbmcplugin'].endOfDirectory.assert_called_once_with(1)

    def test_empty_vpn_response_notifies_and_keeps_zero_newsid(self):
        for response in (b'', None, b'no newsid'):
            namespace = self.loader('true')
            namespace['get_url'].side_effect = [b'no newsid', response]
            namespace['GTV_show']('https://test/match', 'Match')
            self.assertEqual(namespace['get_url'].call_count, 2)
            self.assertEqual(namespace['xbmcgui'].Dialog.return_value.notification.call_args.args[1],
                             ('Page opened, but no links found.' if response
                              else 'Page not opened. See Kodi log.'))
            namespace['xbmc'].log.assert_any_call('Soccer Reviews: final newsid count: 0', namespace['xbmc'].LOGINFO)
            namespace['xbmcplugin'].endOfDirectory.assert_called_once_with(1)

    def test_vpn_page_error_notifies_without_direct_retry(self):
        for error in (ConnectionResetError('reset'), http.client.RemoteDisconnected('no response')):
            namespace = self.loader('true')
            namespace['get_url'].side_effect = [b'no newsid', error]
            namespace['GTV_show']('https://test/match', 'Match')
            self.assertEqual(namespace['get_url'].call_count, 2)
            self.assertEqual(namespace['xbmcgui'].Dialog.return_value.notification.call_args.args[1],
                             'Page not opened. See Kodi log.')
            namespace['xbmc'].log.assert_any_call('Soccer Reviews: final newsid count: 0', namespace['xbmc'].LOGINFO)

    def test_direct_player_error_retries_page_and_players_through_vpn(self):
        namespace = self.loader('true')
        namespace['get_url'].side_effect = [b"'newsid': '42'", ConnectionResetError('reset'),
                                           b"'newsid': '43'", PLAYER_HTML]
        namespace['GTV_show']('https://test/match', 'Match')
        namespace['fetch_via_vpn'].assert_called_once()
        self.assertEqual(namespace['get_url'].call_count, 4)
        namespace['add_dir'].assert_called_once()
        namespace['xbmcgui'].Dialog.return_value.notification.assert_not_called()

    def test_direct_missing_links_retries_through_vpn(self):
        namespace = self.loader('true')
        namespace['get_url'].side_effect = [b"'newsid': '42'", b'no links',
                                           b"'newsid': '43'", PLAYER_HTML]
        namespace['GTV_show']('https://test/match', 'Match')
        namespace['fetch_via_vpn'].assert_called_once()
        self.assertEqual(namespace['get_url'].call_count, 4)
        namespace['add_dir'].assert_called_once()

    def test_vpn_newsid_without_links_reports_empty_list(self):
        namespace = self.loader('true')
        namespace['get_url'].side_effect = [b'no newsid', b"'newsid': '43'", b'no links']
        namespace['GTV_show']('https://test/match', 'Match')
        namespace['add_dir'].assert_not_called()
        self.assertEqual(namespace['get_url'].call_count, 3)
        self.assertEqual(namespace['xbmcgui'].Dialog.return_value.notification.call_args.args[1],
                         'Page opened, but no links found.')

    def test_empty_direct_page_reports_not_opened_with_vpn_disabled(self):
        namespace = self.loader('false')
        namespace['get_url'].return_value = b''
        namespace['GTV_show']('https://test/match', 'Match')
        namespace['add_dir'].assert_not_called()
        self.assertEqual(namespace['xbmcgui'].Dialog.return_value.notification.call_args.args[1],
                         'Page not opened. See Kodi log.')

    def test_direct_page_without_links_reports_empty_list(self):
        namespace = self.loader('false')
        namespace['get_url'].side_effect = [b"'newsid': '42'", b'no links']
        namespace['GTV_show']('https://test/match', 'Match')
        namespace['add_dir'].assert_not_called()
        self.assertEqual(namespace['xbmcgui'].Dialog.return_value.notification.call_args.args[1],
                         'Page opened, but no links found.')

    def test_cancel_skips_vpn_and_cleanup_failure_propagates(self):
        namespace = self.loader('true')
        namespace['get_url'].return_value = b'no newsid'
        namespace['xbmc'].Monitor.return_value.abortRequested.return_value = True
        namespace['GTV_show']('https://test/match', 'Match')
        namespace['fetch_via_vpn'].assert_not_called()
        namespace = self.loader('true')
        namespace['get_url'].return_value = b'no newsid'
        namespace['fetch_via_vpn'].side_effect = vpn.VPNCleanupError('did not stop')
        with self.assertRaises(vpn.VPNCleanupError):
            namespace['GTV_show']('https://test/match', 'Match')
        self.assertEqual(namespace['get_url'].call_count, 1)


class CountrySettingsTests(unittest.TestCase):
    def test_live_countries_deduplicated_sorted_and_openvpn_only(self):
        data = ('*vpn_servers\n#HostName,CountryLong,CountryShort,OpenVPN_ConfigData_Base64\n'
                'a,Japan,JP,YQ==\nb,Romania,RO,Yg==\nc,Japan,jp,Yw==\n'
                'd,France,FR,\ne,United States,US,ZA==\nf,Bad,X,ZA==\n*\n')
        response = Mock(__enter__=Mock(return_value=io.BytesIO(data.encode())),
                        __exit__=Mock(return_value=False))
        with patch.object(vpn.urllib.request, 'urlopen', return_value=response):
            self.assertEqual(vpn.available_countries(),
                             [('JP', 'Japan'), ('RO', 'Romania'), ('US', 'United States')])

    def test_selection_saved_with_existing_country_preselected(self):
        addon, dialog, log = Mock(), Mock(), Mock()
        addon.getSetting.return_value = 'RO'
        dialog.select.return_value = 0
        with patch.object(vpn_settings, 'available_countries',
                          return_value=[('JP', 'Japan'), ('RO', 'Romania')]):
            vpn_settings.choose_country(addon, dialog, log)
        dialog.select.assert_called_once_with('Choose VPN country',
                                              ['Japan (JP)', 'Romania (RO)'], preselect=1)
        self.assertEqual(addon.setSetting.call_args_list,
                         [unittest.mock.call('vpn_country', 'JP'),
                          unittest.mock.call('vpn_country_name', 'Japan')])

    def test_cancel_preserves_selection(self):
        addon, dialog = Mock(), Mock()
        addon.getSetting.return_value = 'RO'
        dialog.select.return_value = -1
        with patch.object(vpn_settings, 'available_countries', return_value=[('JP', 'Japan')]):
            vpn_settings.choose_country(addon, dialog, Mock())
        addon.setSetting.assert_not_called()

    def test_network_failure_is_logged_with_short_notification(self):
        addon, dialog, log = Mock(), Mock(), Mock()
        with patch.object(vpn_settings, 'available_countries', side_effect=OSError('offline')):
            vpn_settings.choose_country(addon, dialog, log)
        addon.setSetting.assert_not_called()
        self.assertIn('offline', log.call_args.args[0])
        dialog.notification.assert_called_once_with('Soccer Reviews: OpenVPN',
                                                    'Could not load countries. See Kodi log.')

    def test_invalid_server_response_is_reported(self):
        response = Mock(__enter__=Mock(return_value=io.BytesIO(b'<html>Unavailable</html>')),
                        __exit__=Mock(return_value=False))
        with patch.object(vpn.urllib.request, 'urlopen', return_value=response):
            with self.assertRaisesRegex(vpn.VPNError, 'invalid server list'):
                vpn.available_countries()


if __name__ == '__main__':
    unittest.main()
