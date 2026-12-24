"""deploy/vm/yclients-db-backup.sh: the real script and real openssl, with fake `docker`, `curl` and `flock`."""
from __future__ import annotations

import base64
import fcntl
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path
from unittest.mock import create_autospec

import pytest

import auth_service

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / 'deploy' / 'vm' / 'yclients-db-backup.sh'
SECRET = 'S3-secret_value.42'
# Stands in for a custom-format archive: the fake pg_restore accepts it only whole.
DUMP = b'PGDMP' + os.urandom(4000) + b'END'

FAKE_DOCKER = '''
import json, os, sys
state = os.environ['FAKE_STATE']
argv = sys.argv[1:]
assert argv[:3] == ['compose', 'exec', '-T'], argv
service, command = argv[3], argv[4:]
with open(state + '/env.jsonl', 'a') as log:
    log.write(json.dumps(dict(os.environ)) + '\\n')
if service == 'api':
    with open(state + '/alerts.jsonl', 'a') as log:
        log.write(json.dumps(command[2:]) + '\\n')
    sys.exit(int(os.environ.get('FAKE_MAIL_EXIT', '0')))
if command[0] == 'sh' and 'pg_dump' in command[2]:
    sys.stdout.buffer.write(open(state + '/dump.bin', 'rb').read())
    sys.exit(int(os.environ.get('FAKE_DUMP_EXIT', '0')))
if command[0] == 'pg_restore':
    data = sys.stdin.buffer.read()
    if not data.startswith(b'PGDMP'):
        sys.exit(1)
    if '--list' in command:
        print('; Archive\\n3; 0 16385 TABLE DATA public appointments owner')
    elif not data.endswith(b'END'):
        sys.exit(1)
'''

FAKE_CURL = '''
import json, os, shutil, sys
state = os.environ['FAKE_STATE']
argv = sys.argv[1:]
upload = argv[argv.index('-T') + 1]
shutil.copy(upload, state + '/uploaded.cms')
with open(state + '/curl.json', 'w') as log:
    json.dump({'argv': argv, 'stdin': sys.stdin.read(), 'env': dict(os.environ)}, log)
sys.stdout.write(os.environ.get('FAKE_HTTP', '200'))
sys.exit(int(os.environ.get('FAKE_CURL_EXIT', '0')))
'''

FAKE_FLOCK = '''
import fcntl, sys
try:
    fcntl.flock(int(sys.argv[-1]), fcntl.LOCK_EX | fcntl.LOCK_NB)
except BlockingIOError:
    sys.exit(1)
'''


def _openssl() -> str:
    # macOS ships LibreSSL as `openssl`, which cannot decrypt AES-GCM CMS; the server and CI run OpenSSL 3.
    for candidate in (shutil.which('openssl'), '/opt/homebrew/opt/openssl@3/bin/openssl'):
        if candidate and os.path.exists(candidate):
            version = subprocess.run([candidate, 'version'], capture_output=True, text=True).stdout
            if version.startswith('OpenSSL 3'):
                return candidate
    pytest.skip('OpenSSL 3 is not installed')


@pytest.fixture(scope='module')
def keys(tmp_path_factory):
    directory = tmp_path_factory.mktemp('keys')
    key, cert = directory / 'key.pem', directory / 'cert.pem'
    subprocess.run(
        [_openssl(), 'req', '-x509', '-newkey', 'rsa:2048', '-nodes', '-days', '2', '-subj', '/CN=test',
         '-keyout', str(key), '-out', str(cert)],
        check=True, capture_output=True,
    )
    return key, cert


class Host:
    def __init__(self, tmp_path: Path, cert: Path):
        self.app, self.state, self.bin, self.backups = (tmp_path / name for name in ('app', 'state', 'bin', 'backups'))
        for directory in (self.app, self.state, self.bin, self.backups):
            directory.mkdir()
        self.lock = tmp_path / 'backup.lock'
        for name, source in (('docker', FAKE_DOCKER), ('curl', FAKE_CURL), ('flock', FAKE_FLOCK)):
            fake = self.bin / name
            fake.write_text(f'#!{sys.executable}\n{source}')
            fake.chmod(0o755)
        (self.bin / 'openssl').symlink_to(_openssl())
        self.settings = {
            'BACKUP_DIR': str(self.backups),
            'BACKUP_ALERT_EMAIL': 'owner@example.test',
            'BACKUP_PUBLIC_CERT': str(cert),
            'BACKUP_S3_BUCKET': 'backup-bucket',
            'BACKUP_S3_ACCESS_KEY_ID': 'key-id',
            'BACKUP_S3_SECRET_ACCESS_KEY': SECRET,
        }
        self.dump = DUMP

    def run(self, **env):
        (self.app / '.env').write_text(''.join(f'{key}={value}\n' for key, value in self.settings.items()))
        (self.state / 'dump.bin').write_bytes(self.dump)
        return subprocess.run(
            ['bash', str(SCRIPT)], capture_output=True, text=True, timeout=60,
            env={'PATH': f'{self.bin}:/usr/bin:/bin', 'APP_DIR': str(self.app), 'LOCK_FILE': str(self.lock),
                 'FAKE_STATE': str(self.state), **env},
        )

    def old_copies(self, count: int, size: int = len(DUMP)) -> list[str]:
        names = [f'yclients-db_2026010{day}T040000Z.dump' for day in range(1, count + 1)]
        for name in names:
            (self.backups / name).write_bytes(b'x' * size)
        return names

    def files(self) -> list[str]:
        return sorted(path.name for path in self.backups.iterdir())

    def alerts(self) -> list[list[str]]:
        log = self.state / 'alerts.jsonl'
        return [json.loads(line) for line in log.read_text().splitlines()] if log.exists() else []

    def curl(self) -> dict | None:
        log = self.state / 'curl.json'
        return json.loads(log.read_text()) if log.exists() else None


@pytest.fixture
def host(tmp_path, keys):
    return Host(tmp_path, keys[1])


def test_the_uploaded_copy_decrypts_to_the_dump_and_the_storage_key_stays_private(host, keys):
    result = host.run()

    assert result.returncode == 0, result.stderr
    [name] = host.files()
    copy = host.backups / name
    assert copy.read_bytes() == DUMP and copy.stat().st_mode & 0o077 == 0
    assert host.alerts() == []

    uploaded = host.state / 'uploaded.cms'
    plain = host.state / 'plain.dump'
    subprocess.run(
        [_openssl(), 'cms', '-decrypt', '-binary', '-inform', 'DER', '-in', str(uploaded), '-inkey', str(keys[0]),
         '-out', str(plain)],
        check=True, capture_output=True,
    )
    assert plain.read_bytes() == DUMP

    call = host.curl()
    assert call['argv'][:3] == ['-q', '--config', '-']
    assert call['argv'][-1] == f'https://storage.yandexcloud.net/backup-bucket/{name}.cms'
    assert '=https' in call['argv'] and '--fail' in call['argv']
    md5 = base64.b64encode(hashlib.md5(uploaded.read_bytes()).digest()).decode()
    assert f'Content-MD5: {md5}' in call['argv']
    assert call['stdin'] == f'user = "key-id:{SECRET}"\n'
    # Nowhere but curl's stdin: not in its arguments, not in any child's environment, not in the journal.
    assert SECRET not in ' '.join(call['argv']) + json.dumps(call['env']) + result.stdout + result.stderr
    assert SECRET not in (host.state / 'env.jsonl').read_text()


def test_without_storage_settings_the_local_copy_is_the_result(host):
    for key in [key for key in host.settings if key.startswith(('BACKUP_S3', 'BACKUP_PUBLIC'))]:
        del host.settings[key]

    result = host.run()

    assert result.returncode == 0, result.stderr
    assert len(host.files()) == 1 and host.curl() is None and host.alerts() == []


@pytest.mark.parametrize('dump, env', [
    (b'', {}),
    (b'not an archive', {}),
    (DUMP[:-100], {}),  # cut short: the table of contents still lists, the data does not read
    (DUMP, {'FAKE_DUMP_EXIT': '1'}),
], ids=['empty', 'garbage', 'truncated', 'pg_dump failed'])
def test_a_bad_dump_replaces_nothing_and_is_reported(host, dump, env):
    old = host.old_copies(9)
    host.dump = dump

    result = host.run(**env)

    assert result.returncode != 0
    assert host.files() == old
    assert host.curl() is None
    [[recipient, _reason]] = host.alerts()
    assert recipient == 'owner@example.test'


def test_rotation_keeps_seven_of_its_own_files_and_touches_nothing_else(host):
    old = host.old_copies(9)
    foreign = ['yclients-db_before-migration.dump', 'prod_20250101T000000Z.dump', 'notes.txt',
               'yclients-db_20250101T040000Z.dump.bak']
    for name in foreign:
        (host.backups / name).write_bytes(DUMP)

    result = host.run()

    assert result.returncode == 0, result.stderr
    [new] = set(host.files()) - set(old) - set(foreign)
    assert host.files() == sorted([*old[-6:], new, *foreign])


def test_the_new_copy_survives_rotation_when_the_clock_stepped_back(host):
    future = [f'yclients-db_2999010{day}T040000Z.dump' for day in range(1, 8)]
    for name in future:
        (host.backups / name).write_bytes(DUMP)

    assert host.run().returncode == 0

    assert len(host.files()) == 7
    assert any(not name.startswith('yclients-db_2999') for name in host.files())


def test_a_dump_that_collapsed_in_size_rotates_nothing_out(host):
    """A wiped or wrong database gives a valid dump; a week of them must not push the good copies out."""
    old = host.old_copies(9, size=len(DUMP) * 3)

    result = host.run()

    assert result.returncode != 0
    assert set(old) < set(host.files()) and len(host.files()) == 10
    assert host.curl() is not None and len(host.alerts()) == 1


@pytest.mark.parametrize('missing', [
    'BACKUP_PUBLIC_CERT', 'BACKUP_S3_BUCKET', 'BACKUP_S3_ACCESS_KEY_ID', 'BACKUP_S3_SECRET_ACCESS_KEY',
])
def test_half_configured_storage_fails_loudly_but_keeps_the_local_copy(host, missing):
    del host.settings[missing]

    result = host.run()

    assert result.returncode != 0
    assert len(host.files()) == 1 and host.curl() is None and len(host.alerts()) == 1


def test_a_private_key_in_place_of_the_certificate_is_refused(host, keys, tmp_path):
    both = tmp_path / 'both.pem'
    both.write_text(keys[1].read_text() + keys[0].read_text())
    host.settings['BACKUP_PUBLIC_CERT'] = str(both)

    assert host.run().returncode != 0
    assert host.curl() is None


@pytest.mark.parametrize('env', [{'FAKE_CURL_EXIT': '22', 'FAKE_HTTP': '403'}, {'FAKE_HTTP': '307'}],
                         ids=['refused', 'redirected'])
def test_a_failed_upload_keeps_the_local_copy_and_leaves_no_temporary_file(host, env):
    result = host.run(**env)

    assert result.returncode != 0
    [name] = host.files()
    assert (host.backups / name).read_bytes() == DUMP
    assert len(host.alerts()) == 1
    assert SECRET not in result.stdout + result.stderr + json.dumps(host.alerts())


def test_a_failing_alert_does_not_hide_the_exit_code_of_the_failure(host):
    result = host.run(FAKE_CURL_EXIT='22', FAKE_MAIL_EXIT='1')

    assert result.returncode == 22


def _alert_code():
    """The Python the script feeds to the api container; the fake `docker` above never executes it."""
    [code] = re.findall(r"<<'PY'[^\n]*\n(.*?)^PY$", SCRIPT.read_text(), flags=re.DOTALL | re.MULTILINE)
    return compile(code, 'alert', 'exec')


def test_the_alert_mail_is_sent_by_the_applications_own_mail_code(monkeypatch):
    """Catches a function of `auth_service` renamed or reshaped: the alert would stop, noted only in a journal."""
    # The autospec also refuses a call that no longer fits the real function's parameters.
    send = create_autospec(auth_service.send_auth_email)
    monkeypatch.setattr(auth_service, 'email_is_deliverable', lambda: True)
    monkeypatch.setattr(auth_service, 'send_auth_email', send)
    monkeypatch.setattr(sys, 'argv', ['-', 'owner@example.test', 'disk is full'])

    exec(_alert_code(), {})

    recipient, _subject, body = send.call_args.args
    assert recipient == 'owner@example.test'
    assert 'disk is full' in body


def test_the_alert_does_not_pretend_to_be_sent_when_mail_goes_nowhere(monkeypatch):
    monkeypatch.setattr(auth_service, 'email_is_deliverable', lambda: False)
    monkeypatch.setattr(auth_service, 'send_auth_email', lambda *message: pytest.fail('nothing would be delivered'))
    monkeypatch.setattr(sys, 'argv', ['-', 'owner@example.test', 'disk is full'])

    with pytest.raises(SystemExit) as stopped:
        exec(_alert_code(), {})

    assert stopped.value.code not in (0, None)


def test_a_second_run_does_nothing_while_the_first_holds_the_lock(host):
    old = host.old_copies(9)
    running = host.backups / '.yclients-db.tmp.running'
    running.write_bytes(b'half a dump')
    with host.lock.open('w') as held:
        fcntl.flock(held, fcntl.LOCK_EX)
        result = host.run()

    assert result.returncode == 75
    assert host.files() == sorted([*old, running.name])
    assert host.curl() is None and len(host.alerts()) == 1


def test_the_app_containers_do_not_receive_the_storage_secret():
    """They load the whole `.env` through env_file; only an explicit empty value keeps the key out of them."""
    compose = (ROOT / 'docker-compose.yml').read_text()
    app_base = compose.split('x-app-base:')[1].split('\nservices:')[0]
    assert 'BACKUP_S3_SECRET_ACCESS_KEY: ""' in app_base
