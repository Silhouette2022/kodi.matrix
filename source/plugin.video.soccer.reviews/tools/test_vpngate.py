#!/usr/bin/env python3
"""Test advertised VPN Gate OpenVPN negotiation without changing host routes.

Success means OpenVPN reached Initialization Sequence Completed using dev null.
It does not verify tunnel traffic, host tunnel permissions, DNS, or exit country.
Run without sudo. Results and successful original profiles are saved locally.
"""
import argparse
import base64
from concurrent.futures import ThreadPoolExecutor, as_completed
import csv
from datetime import datetime, timezone
import os
from pathlib import Path
import re
import shlex
import shutil
import socket
import ssl
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'resources' / 'lib'))
from vpn import _validate_profile

STOP = threading.Event()
FIELDS = ['country', 'server', 'ip', 'endpoint', 'status', 'seconds', 'detail', 'profile', 'log']


def endpoint(profile):
    text = profile.decode('utf-8-sig')
    remote = re.search(r'^\s*remote[ \t]+([^\r\n]+)', text, re.MULTILINE)
    proto = re.search(r'^\s*proto[ \t]+(\S+)', text, re.MULTILINE)
    if not remote:
        raise ValueError('No remote endpoint in profile')
    parts = shlex.split(remote.group(1))
    protocol = parts[2] if len(parts) > 2 else (proto.group(1) if proto else 'udp')
    return parts[0], int(parts[1]) if len(parts) > 1 else 1194, protocol


def classify(text, timed_out=False):
    if 'Initialization Sequence Completed' in text:
        return 'openvpn_ready'
    if 'AUTH_FAILED' in text:
        return 'auth_failed'
    if 'Options error:' in text:
        return 'profile_or_client_error'
    if 'VERIFY ERROR' in text:
        return 'certificate_error'
    if 'Operation not permitted' in text or 'Permission denied' in text:
        return 'local_permission_error'
    if timed_out:
        return 'openvpn_timeout'
    return 'openvpn_failed'


def stop_process(process):
    if process.poll() is None:
        process.terminate()
    try:
        process.wait(timeout=4)
    except subprocess.TimeoutExpired:
        process.kill()
        process.wait()


def test_server(index, row, args, directory):
    started = time.monotonic()
    result = dict.fromkeys(FIELDS, '')
    result.update(country=row.get('CountryShort', ''), server=row.get('#HostName', ''),
                  ip=row.get('IP', ''))
    try:
        if STOP.is_set():
            result['status'] = 'cancelled'
            return result
        encoded = row.get('OpenVPN_ConfigData_Base64')
        if not encoded:
            result['status'] = 'no_openvpn_profile'
            return result
        profile = base64.b64decode(encoded, validate=True)
        _validate_profile(profile, downloaded=True)
        host, port, protocol = endpoint(profile)
        result['endpoint'] = '{}:{} ({})'.format(host, port, protocol)
        if protocol.startswith('tcp'):
            try:
                with socket.create_connection((host, port), timeout=args.tcp_timeout):
                    pass
            except (TimeoutError, socket.timeout):
                result.update(status='tcp_timeout', detail='No TCP connection before deadline')
                return result
            except OSError as error:
                result.update(status='tcp_unreachable', detail=str(error))
                return result
        if STOP.is_set():
            result['status'] = 'cancelled'
            return result
        stem = '{:05d}-{}'.format(index, re.sub('[^A-Za-z0-9_.-]', '_', row.get('IP', 'server')))
        log_path = directory / (stem + '.log')
        result['log'] = str(log_path)
        with tempfile.TemporaryDirectory(prefix='vpngate-probe-', dir='/tmp') as temporary:
            config = Path(temporary) / 'client.ovpn'
            config.write_bytes(profile)
            # dev null avoids creating a TUN interface. Explicit noexec/nopull
            # options ensure concurrent tests cannot replace the host's routes.
            command = [args.openvpn, '--config', str(config), '--dev', 'null',
                       '--dev-type', 'null', '--route-noexec', '--ifconfig-noexec',
                       '--route-nopull', '--script-security', '0', '--auth-retry', 'none',
                       '--remap-usr1', 'SIGTERM', '--connect-retry-max', '1', '--verb', '3']
            with log_path.open('w+b') as output:
                process = subprocess.Popen(command, stdin=subprocess.DEVNULL,
                                           stdout=output, stderr=subprocess.STDOUT)
                deadline = time.monotonic() + args.timeout
                timed_out = False
                try:
                    while not STOP.is_set():
                        size = os.fstat(output.fileno()).st_size
                        text = os.pread(output.fileno(), 65536, max(0, size - 65536)).decode(
                            'utf-8', errors='replace')
                        if 'Initialization Sequence Completed' in text or process.poll() is not None:
                            break
                        if time.monotonic() >= deadline:
                            timed_out = True
                            break
                        STOP.wait(0.2)
                finally:
                    stop_process(process)
                size = os.fstat(output.fileno()).st_size
                text = os.pread(output.fileno(), 65536, max(0, size - 65536)).decode(
                    'utf-8', errors='replace')
        result['status'] = 'cancelled' if STOP.is_set() else classify(text, timed_out)
        diagnostic = [line for line in text.splitlines()
                      if re.search('AUTH_FAILED|Options error|VERIFY ERROR|TLS Error|ERROR:', line)]
        result['detail'] = (diagnostic[-1] if diagnostic else result['status'])[-1000:]
        if result['status'] == 'openvpn_ready':
            saved = directory / (stem + '.ovpn')
            fd = os.open(str(saved), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, 'wb') as output:
                output.write(profile)
            result['profile'] = str(saved)
    except Exception as error:
        result.update(status='test_error', detail='{}: {}'.format(type(error).__name__, error))
    finally:
        result['seconds'] = round(time.monotonic() - started, 1)
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--country', help='Optional two-letter country filter; defaults to all countries')
    parser.add_argument('--workers', type=int, default=4, choices=range(1, 9))
    parser.add_argument('--timeout', type=float, default=30, help='OpenVPN negotiation timeout per server')
    parser.add_argument('--tcp-timeout', type=float, default=5)
    parser.add_argument('--limit', type=int, help='Optional maximum server count for a short trial')
    parser.add_argument('--server-list', type=Path, help='Read an already downloaded VPN Gate CSV')
    args = parser.parse_args()
    args.openvpn = shutil.which('openvpn') or '/usr/sbin/openvpn'
    if not os.path.isfile(args.openvpn):
        parser.error('OpenVPN executable not found')
    if args.timeout <= 0 or args.tcp_timeout <= 0 or (args.limit is not None and args.limit < 1):
        parser.error('Timeouts and limit must be positive')
    if os.geteuid() == 0:
        parser.error('Run as your normal user; negotiation tests do not need sudo')
    try:
        if args.server_list:
            data = args.server_list.read_text(encoding='utf-8-sig')
        else:
            print('Downloading current VPN Gate server list...', flush=True)
            with urllib.request.urlopen('https://www.vpngate.net/api/iphone/', timeout=60,
                                        context=ssl.create_default_context()) as response:
                data = response.read().decode('utf-8-sig')
        reader = csv.DictReader(line for line in data.splitlines() if line and not line.startswith('*'))
        if not {'IP', 'CountryShort', 'OpenVPN_ConfigData_Base64'}.issubset(reader.fieldnames or []):
            raise ValueError('Invalid VPN Gate CSV response')
        rows = [row for row in reader if row.get('IP') and
                (not args.country or row.get('CountryShort', '').upper() == args.country.upper())]
        if args.limit:
            rows = rows[:args.limit]
        if not rows:
            raise ValueError('No servers match the requested filter')
    except Exception as error:
        print('Cannot load server list: {}'.format(error), file=sys.stderr)
        return 1
    stamp = datetime.now(timezone.utc).strftime('%Y%m%d-%H%M%S')
    directory = Path(tempfile.mkdtemp(prefix='vpngate-results-' + stamp + '-', dir='/tmp'))
    print('Testing {} advertised servers; results: {}'.format(len(rows), directory), flush=True)
    print('openvpn_ready means negotiation succeeded; tunnel traffic is not tested.', flush=True)
    counts = {}
    executor = ThreadPoolExecutor(max_workers=args.workers)
    futures = [executor.submit(test_server, index, row, args, directory)
               for index, row in enumerate(rows, 1)]
    try:
        with (directory / 'results.csv').open('w', newline='') as report:
            writer = csv.DictWriter(report, fieldnames=FIELDS)
            writer.writeheader()
            for completed, future in enumerate(as_completed(futures), 1):
                result = future.result()
                writer.writerow(result)
                report.flush()
                counts[result['status']] = counts.get(result['status'], 0) + 1
                print('[{}/{}] {} {}: {}'.format(completed, len(rows), result['country'],
                                                result['ip'], result['status']), flush=True)
    except KeyboardInterrupt:
        print('\nStopping tests; partial CSV results are retained.', flush=True)
    finally:
        STOP.set()
        executor.shutdown(wait=True, cancel_futures=True)
    print('Summary: ' + ', '.join('{}={}'.format(key, value) for key, value in sorted(counts.items())))
    print('Results: {}'.format(directory / 'results.csv'))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
