#!/usr/bin/env python3
# SPDX-License-Identifier: BSD-2-Clause
# Copyright (c) 2026 EmberBSD contributors.
"""Exercise the bootstrap downloader against interrupted HTTPS transfers."""
import json
import os
from pathlib import Path
import re
import socket
import ssl
import subprocess
import sys
import tempfile
import threading
import unittest


INSTALLER = Path(__file__).resolve().parents[1] / 'scripts/install-sdk.sh'
PAYLOAD = b'EmberBSD bootstrap retry\x00payload\n'


class BootstrapDownloadTest(unittest.TestCase):
    @unittest.skipUnless(sys.platform == 'darwin', 'the first installer uses macOS tools')
    def test_seed_pkg_info_from_the_verified_certificate(self):
        source = INSTALLER.read_text()
        helper = source[source.index('field() {'):source.index('bootstrap_index() {')]
        command = ['sh', '-ec', 'fail() { exit 1; }\n' + helper + 'seed_package_trust "$1" "$2"', 'sh']
        certificate = INSTALLER.parents[1] / 'trust/emberbsd-release-root.pem'
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / 'sdk'
            metadata = root / 'share/emberbsd/bootstrap.json'
            metadata.parent.mkdir(parents=True)
            metadata.write_text(json.dumps(dict(prefix='/usr/pkg', text_files=['bin/tool'])))
            config = root / 'etc/pkg_install.conf'
            config.parent.mkdir()
            anchor = root / 'etc' / certificate.name
            outside = root.parent / 'outside'
            for link in (config, anchor):
                link.symlink_to(outside)
                result = subprocess.run([*command, root, certificate], capture_output=True)
                self.assertNotEqual(result.returncode, 0)
                self.assertFalse(outside.exists())
                link.unlink()
            subprocess.run([*command, root, certificate], check=True)
            self.assertEqual(anchor.read_bytes(), certificate.read_bytes())
            self.assertEqual(config.read_text(), f'CERTIFICATE_ANCHOR_PKGS=/usr/pkg/etc/{anchor.name}\n')
            self.assertEqual(json.loads(metadata.read_text())['text_files'], ['etc/pkg_install.conf', 'bin/tool'])

    @unittest.skipUnless(sys.platform == 'darwin', 'the first installer uses macOS tools')
    def test_select_one_bootstrap_from_the_verified_manifest(self):
        source = INSTALLER.read_text()
        helper = source[source.index('bootstrap_index() {'):source.index('verify() {')]
        host = dict(os='Darwin', arch='arm64', abi='macos-27.0', runtime='libSystem')
        archive = dict(kind='bootstrap', host=host, path='bootstrap/host.tar.gz')
        others = [dict(archive, kind='package'), dict(archive, path='bootstrap/client.pyz')]
        for key in host:
            others.append(dict(archive, host={**host, key: 'other'}))
        cases = [(others, 'no self-contained bootstrap'), (others + [archive], None),
                 ([archive, *others, archive], 'ambiguous bootstrap selection')]
        with tempfile.TemporaryDirectory() as directory:
            manifest = Path(directory) / 'release.json'
            for entries, error in cases:
                with self.subTest(error=error):
                    manifest.write_text(json.dumps({'artifacts': entries}))
                    result = subprocess.run(['/bin/sh', '-c', helper + 'bootstrap_index "$1"',
                                             'sh', str(manifest)], capture_output=True, text=True)
                    if error:
                        self.assertNotEqual(result.returncode, 0)
                        self.assertIn(error, result.stderr)
                    else:
                        self.assertEqual(result.returncode, 0, result.stderr)
                        self.assertEqual(result.stdout.strip(), str(len(others)))

    def test_installer_uses_only_current_channel_contract(self):
        source = INSTALLER.read_text()
        self.assertIn('emberbsd.channel.v2', source)
        # Exercise argument selection without inspecting an installed host SDK.
        # The precreated-directory test below checks the filesystem policy.
        selector = source[:source.index('case "$destination" in')]
        default = subprocess.run(['/bin/sh', '-c', selector + 'printf "%s\\n" "$destination"', 'sh'],
                                 env={'HOME': '/home/sdk-owner'},
                                 capture_output=True, text=True, check=True)
        explicit = subprocess.run(['/bin/sh', '-c', selector + 'printf "%s\\n" "$destination"',
                                   'sh', '/Users/dev/ember-sdk'],
                                  env={}, capture_output=True, text=True, check=True)
        self.assertEqual(default.stdout.strip(), '/home/sdk-owner/EmberSDK')
        self.assertEqual(explicit.stdout.strip(), '/Users/dev/ember-sdk')
        for home in ({}, {'HOME': ''}):
            result = subprocess.run(['/bin/sh', '-c', selector, 'sh'], env=home, capture_output=True)
            self.assertNotEqual(result.returncode, 0)
        for retired in ('emberbsd.channel.v1', 'commit_channel', 'channel.json'):
            self.assertNotIn(retired, source)
        subprocess.run(['/bin/sh', '-n', str(INSTALLER)], check=True)

    @unittest.skipUnless(sys.platform == 'darwin', 'installer ownership checks use macOS stat')
    def test_precreated_destination_requires_private_user_writable_directory(self):
        source = INSTALLER.read_text()
        selector = source[:source.index('[ "$(/usr/bin/uname -s)/$(/usr/bin/uname -m)"')]
        with tempfile.TemporaryDirectory() as directory:
            destination = Path(directory) / 'emberbsd'
            destination.mkdir(mode=0o755)
            allowed = subprocess.run(['/bin/sh', '-c', selector + 'printf "%s\\n" "$destination"',
                                      'sh', str(destination)], capture_output=True, text=True)
            self.assertEqual(allowed.returncode, 0, allowed.stderr)
            self.assertEqual(allowed.stdout.strip(), str(destination))
            destination.chmod(0o775)
            rejected = subprocess.run(['/bin/sh', '-c', selector + 'printf "%s\\n" "$destination"',
                                       'sh', str(destination)], capture_output=True, text=True)
            self.assertNotEqual(rejected.returncode, 0)
            self.assertIn('group- or world-writable', rejected.stderr)

    def test_handshake_timeout_retries_and_downloads_exact_bytes(self):
        self.transfer('handshake')

    def test_partial_archive_resumes_at_the_saved_offset(self):
        self.transfer('partial')

    def test_successful_short_response_resumes_to_the_signed_size(self):
        self.transfer('short')

    def test_server_ignoring_range_restarts_the_archive(self):
        self.transfer('no-range')

    def transfer(self, fault):
        source = INSTALLER.read_text()
        match = re.search(r'(?ms)^get\(\) \{.*?(?=^field\(\))', source)
        self.assertIsNotNone(match, 'installer get() not found')
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            key, cert = root / 'key.pem', root / 'cert.pem'
            config = root / 'openssl.cnf'
            config.write_text('[req]\ndistinguished_name=dn\nx509_extensions=ext\nprompt=no\n'
                              '[dn]\nCN=localhost\n[ext]\nsubjectAltName=DNS:localhost\n'
                              'basicConstraints=critical,CA:TRUE\nkeyUsage=critical,keyCertSign,digitalSignature,keyEncipherment\n')
            subprocess.run(['/usr/bin/openssl', 'req', '-x509', '-newkey', 'rsa:2048',
                            '-nodes', '-keyout', str(key), '-out', str(cert), '-days', '1',
                            '-config', str(config)], check=True, stdout=subprocess.DEVNULL,
                           stderr=subprocess.DEVNULL)
            context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            context.load_cert_chain(cert, key)
            listener = socket.socket()
            listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            listener.bind(('127.0.0.1', 0))
            listener.listen(4)
            listener.settimeout(25)
            port = listener.getsockname()[1]
            errors, accepted = [], []

            def reply(status, content, size, extra=b''):
                connection, _ = listener.accept()
                with context.wrap_socket(connection, server_side=True) as client:
                    client.settimeout(5)
                    request = bytearray()
                    while b'\r\n\r\n' not in request:
                        data = client.recv(8192)
                        if not data:
                            raise EOFError('incomplete HTTP request')
                        request.extend(data)
                    client.sendall(b'HTTP/1.1 ' + status + b'\r\n' + extra +
                                   f'Content-Length: {size}\r\nConnection: close\r\n\r\n'.encode() +
                                   content)
                    accepted.append(b'range: bytes=7-' in request.lower())

            def serve():
                try:
                    if fault == 'handshake':
                        stalled, _ = listener.accept()
                        with stalled:
                            reply(b'200 OK', PAYLOAD, len(PAYLOAD))
                    else:
                        reply(b'200 OK', PAYLOAD[:7], 7 if fault == 'short' else len(PAYLOAD))
                        if fault == 'no-range':
                            reply(b'200 OK', PAYLOAD, len(PAYLOAD))
                            reply(b'200 OK', PAYLOAD, len(PAYLOAD))
                        else:
                            content_range = f'Content-Range: bytes 7-{len(PAYLOAD)-1}/{len(PAYLOAD)}\r\n'
                            reply(b'206 Partial Content', PAYLOAD[7:], len(PAYLOAD)-7, content_range.encode())
                except Exception as exc:
                    errors.append(repr(exc))
                finally:
                    listener.close()

            worker = threading.Thread(target=serve, daemon=True)
            worker.start()
            output = root / 'download'
            env = dict(os.environ, CURL_CA_BUNDLE=str(cert), NO_PROXY='localhost,127.0.0.1',
                       no_proxy='localhost,127.0.0.1')
            function = 'get' if fault == 'handshake' else 'get_archive'
            length = f' {len(PAYLOAD)}' if function == 'get_archive' else ''
            command = match.group() + f'\n{function} "$1" "$2"{length}\n'
            try:
                result = subprocess.run(['/bin/sh', '-c', command, 'test-get',
                                         f'https://localhost:{port}/payload', str(output)],
                                        env=env, capture_output=True, timeout=30)
            finally:
                worker.join(timeout=27)
            self.assertFalse(errors, errors)
            self.assertEqual(result.returncode, 0, result.stderr.decode(errors='replace'))
            expected = {'handshake': [False], 'partial': [False, True],
                        'short': [False, True], 'no-range': [False, True, False]}
            self.assertEqual(accepted, expected[fault])
            self.assertEqual(output.read_bytes(), PAYLOAD)


if __name__ == '__main__':
    unittest.main()
