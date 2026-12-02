"""One-request OpenVPN sessions for Linux/Kodi Python 3."""

import base64
import csv
import io
import os
import re
import shutil
import socket
import subprocess
import tempfile
import time
import urllib.request


class VPNError(RuntimeError):
    pass


class VPNCleanupError(VPNError):
    """The owned VPN could not be stopped; direct fallback is unsafe."""


class VPNNoServersError(VPNError):
    def __init__(self, country):
        self.country = country
        super().__init__('VPN Gate has no OpenVPN server for {}. Choose another VPN country in settings.'.format(country))


def profile_for_log(profile):
    """Show configuration without copying private keys or credentials to logs."""
    text = profile.decode('utf-8-sig', errors='replace')
    text = re.sub(
        r'<(key|tls-auth|tls-crypt|tls-crypt-v2|secret|auth-user-pass|pkcs12)>.*?</\1>',
        lambda match: '<{0}>\n[REDACTED]\n</{0}>'.format(match.group(1)),
        text, flags=re.IGNORECASE | re.DOTALL)
    text = re.sub(
        r'-----BEGIN ([A-Z ]*PRIVATE KEY)-----.*?-----END \1-----',
        '[REDACTED PRIVATE KEY]', text, flags=re.DOTALL)
    return re.sub(
        r'^([ \t]*(?:--)?(?:auth-user-pass|askpass|http-proxy-user-pass|auth-token|password|username))[ \t]+[^\r\n]+',
        r'\1 [REDACTED]', text, flags=re.IGNORECASE | re.MULTILINE)


def vpn_gate_servers():
    """Read the live CSV linked from VPN Gate's server-list web page."""
    # Do not use the add-on's URL loader here: that would recurse into VPN.
    import ssl
    with urllib.request.urlopen(
            'https://www.vpngate.net/api/iphone/', timeout=30,
            context=ssl.create_default_context()) as response:
        data = response.read().decode('utf-8-sig')
    lines = [line for line in data.splitlines()
             if line and not line.startswith('*')]
    servers = csv.DictReader(lines)
    if not {'CountryShort', 'OpenVPN_ConfigData_Base64'}.issubset(servers.fieldnames or []):
        raise VPNError('VPN Gate returned an invalid server list.')
    return [row for row in servers
            if re.fullmatch('[A-Za-z]{2}', row.get('CountryShort') or '')
            and row.get('OpenVPN_ConfigData_Base64')]


def available_countries():
    """Return current OpenVPN destination countries as (code, name) pairs."""
    countries = {}
    for row in vpn_gate_servers():
        code = row['CountryShort'].upper()
        countries[code] = row.get('CountryLong') or code
    if not countries:
        raise VPNError('VPN Gate has no available OpenVPN countries.')
    return sorted(countries.items(), key=lambda country: country[1].casefold())


def country_profiles(country):
    """Return all profiles for the selected country, best score first."""
    country = country.strip().upper()
    if not re.fullmatch('[A-Z]{2}', country):
        raise VPNError('Select a VPN country in the add-on settings.')
    matches = [row for row in vpn_gate_servers()
               if row['CountryShort'].upper() == country]
    matches.sort(key=lambda row: int(row.get('Score') or 0), reverse=True)
    if not matches:
        raise VPNNoServersError(country)
    return [base64.b64decode(row['OpenVPN_ConfigData_Base64'], validate=True)
            for row in matches]


def _validate_profile(profile, downloaded=False):
    # Keep lifecycle control in this module. Never run scripts or plugins from
    # a downloaded server profile, especially when OpenVPN runs with sudo.
    allowed = {'client', 'dev', 'dev-type', 'proto', 'remote', 'resolv-retry',
               'nobind', 'persist-key', 'persist-tun', 'cipher', 'data-ciphers',
               'data-ciphers-fallback', 'auth', 'verb', 'mute', 'remote-cert-tls',
               'verify-x509-name', 'redirect-gateway', 'route', 'route-method',
               'route-delay', 'dhcp-option', 'auth-user-pass', 'auth-nocache',
               'reneg-sec', 'tls-client', 'tls-cipher', 'tls-version-min',
               'key-direction', 'comp-lzo', 'compress', 'connect-retry',
               'connect-timeout', 'sndbuf', 'rcvbuf', 'pull', 'float',
               'explicit-exit-notify', 'keepalive', 'ping', 'ping-restart'}
    inline = None
    for line in profile.decode('utf-8-sig').splitlines():
        line = line.strip()
        if not line or line.startswith(('#', ';')):
            continue
        if inline:
            if line == '</{}>'.format(inline):
                inline = None
            continue
        if line in ('<ca>', '<cert>', '<key>', '<tls-auth>', '<tls-crypt>', '<auth-user-pass>'):
            inline = line[1:-1]
            continue
        option = line.split()[0].lstrip('-').lower()
        if (option in {'daemon', 'config', 'cd', 'chroot', 'log', 'log-append',
                       'syslog', 'writepid'} or option.startswith('management')):
            raise VPNError('Unsupported OpenVPN profile option: ' + option)
        if downloaded and option not in allowed:
            raise VPNError('Unsupported VPN Gate profile option: ' + option)


class OpenVPNSession:
    """Own one foreground process; management disconnect also stops it."""

    def __init__(self, profile, use_sudo=False, cwd=None, timeout=45,
                 cancelled=lambda: False):
        self.profile = profile
        self.use_sudo = use_sudo
        self.cwd = cwd
        self.timeout = timeout
        self.cancelled = cancelled
        self.process = self.control = self.listener = self.log = None
        self.directory = None
        self.management_output = ''
        self.diagnostics = ''

    def __enter__(self):
        try:
            self._connect()
            return self
        except BaseException as error:
            self.__exit__(None, None, None)
            if isinstance(error, (VPNError, OSError)):
                details = '\n' + self.diagnostics if self.diagnostics else ''
                raise VPNError(str(error) + details) from error
            raise

    def _connect(self):
        executable = shutil.which('openvpn')
        if not executable:
            raise VPNError('OpenVPN is not installed or is not in Kodi PATH.')
        self.directory = tempfile.mkdtemp(prefix='soccer-vpn-')
        config = os.path.join(self.directory, 'client.ovpn')
        with open(config, 'wb') as output:
            output.write(self.profile)
        self.listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        path = os.path.join(self.directory, 'control')
        self.listener.bind(path)
        self.listener.listen(1)
        self.listener.settimeout(0.2)
        self.log = tempfile.TemporaryFile()
        command = [executable]
        if self.cwd:
            command += ['--cd', self.cwd]
        command += ['--config', config, '--management', path, 'unix', '--management-client',
                    '--management-hold', '--auth-retry', 'none',
                    '--remap-usr1', 'SIGTERM', '--connect-retry-max', '1',
                    '--connect-timeout', '10',
                    '--redirect-gateway', 'def1', '--script-security', '1']
        if self.use_sudo:
            command = ['sudo', '-n', '--'] + command
        self.process = subprocess.Popen(command, stdin=subprocess.DEVNULL,
                                        stdout=self.log, stderr=self.log)
        deadline = time.monotonic() + self.timeout
        while time.monotonic() < deadline:
            if self.cancelled():
                raise VPNError('VPN connection cancelled.')
            if self.process.poll() is not None:
                raise VPNError('OpenVPN exited before connecting.')
            try:
                if self.control is None:
                    self.control, _ = self.listener.accept()
                    self.control.settimeout(0.2)
                    self.control.sendall(b'state on\nhold release\n')
                else:
                    chunk = self.control.recv(4096)
                    if not chunk:
                        raise VPNError('OpenVPN management connection closed.')
                    self.management_output = (self.management_output + chunk.decode(
                        'utf-8', errors='replace'))[-16384:]
                    if ',CONNECTED,SUCCESS,' in self.management_output:
                        return
            except socket.timeout:
                continue
        raise VPNError('Timed out connecting to the VPN server.')

    def __exit__(self, exc_type, exc, traceback):
        if self.control is not None:
            try:
                self.control.sendall(b'signal SIGTERM\n')
            except OSError:
                pass
            finally:
                # --management-client exits on socket disconnect, even if
                # Kodi crashes or the child was started using sudo.
                self.control.close()
        if self.listener is not None:
            self.listener.close()
        try:
            if self.process is not None:
                try:
                    self.process.wait(timeout=15)
                except subprocess.TimeoutExpired:
                    self.process.terminate()
                    try:
                        self.process.wait(timeout=5)
                    except subprocess.TimeoutExpired:
                        raise VPNCleanupError('OpenVPN did not stop after disconnecting its management session.')
        finally:
            if self.log is not None:
                # Read only after shutdown so fatal messages are flushed. Keep
                # stdout/stderr and management output before deleting the files.
                size = os.fstat(self.log.fileno()).st_size
                output = os.pread(self.log.fileno(), 6000, max(0, size - 6000))
                code = self.process.poll() if self.process is not None else None
                self.diagnostics = 'OpenVPN exit code: {}\n{}'.format(
                    code, output.decode('utf-8', errors='replace').strip())
                if self.management_output:
                    self.diagnostics += '\nManagement output:\n' + self.management_output[-2000:]
                self.log.close()
            if self.directory is not None:
                shutil.rmtree(self.directory)


def fetch_via_vpn(fetch, profile_path='', use_sudo=False, cancelled=lambda: False, log=None,
                  country='RO'):
    """Connect, call fetch once, and disconnect before returning or raising."""
    if os.name != 'posix':
        raise VPNError('Automatic OpenVPN connections currently require Linux/Unix.')
    cwd = None
    if profile_path:
        profile_path = os.path.abspath(profile_path)
        with open(profile_path, 'rb') as source:
            profiles = [source.read()]
        cwd = os.path.dirname(profile_path)
    else:
        profiles = country_profiles(country)
    errors = []
    for attempt, profile in enumerate(profiles, 1):
        if log is not None:
            log('Profile attempt {} ({}):\n{}'.format(
                attempt, profile_path or 'VPN Gate ' + country.upper(), profile_for_log(profile)))
        try:
            _validate_profile(profile, downloaded=not profile_path)
            with OpenVPNSession(profile, use_sudo, cwd, cancelled=cancelled):
                return fetch()
        except VPNCleanupError:
            raise
        except VPNError as error:
            if cancelled():
                raise
            errors.append('Attempt {}: {}'.format(attempt, error))
    raise VPNError('\n'.join(errors))
