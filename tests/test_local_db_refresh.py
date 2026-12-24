"""scripts/local-db-refresh.sh drops the database it is pointed at: it must refuse one that may be production.

A copy of the script runs with fake `ssh`, `scp` and PostgreSQL tools. It reads the settings it misses from the `.env`
files beside its own directory, so the copy lives in `tmp_path`, away from the real ones, and `ssh` always fails:
even a script that lost its checks gets no further than the first fake.
"""
import shutil
import subprocess
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / 'scripts' / 'local-db-refresh.sh'
FAKES = ('ssh', 'scp', 'dropdb', 'createdb', 'pg_restore', 'vacuumdb', 'psql')


@pytest.fixture
def refresh(tmp_path):
    """Run the script against a named database; returns the exit code and the tools it called."""
    script = tmp_path / 'scripts' / SCRIPT.name
    script.parent.mkdir()
    shutil.copy(SCRIPT, script)
    fakes, calls = tmp_path / 'bin', tmp_path / 'calls'
    fakes.mkdir()
    for name in FAKES:
        fake = fakes / name
        fake.write_text(f'#!/bin/sh\necho {name} >> "{calls}"\nexit 1\n')
        fake.chmod(0o755)

    def run(**env):
        result = subprocess.run(
            ['bash', str(script)], capture_output=True, text=True, timeout=30, cwd=tmp_path,
            env={
                'PATH': f'{fakes}:/usr/bin:/bin', 'PG_BIN': str(fakes), 'HOME': str(tmp_path),
                'VM_TARGET': 'nobody@example.test', 'VM_SSH_KEY': str(tmp_path / 'no-key'),
                'VM_PG_CONTAINER': 'no-container', 'DUMP_DIR': str(tmp_path / 'dumps'),
                'DB_NAME': 'no_such_db', 'DB_USER': 'nobody', 'DB_HOST': 'localhost', 'DB_PORT': '5433', **env,
            },
        )
        return result.returncode, calls.read_text().split() if calls.exists() else []

    return run


@pytest.mark.parametrize('env', [
    {'DB_HOST': 'db.example.test'},
    {'DB_HOST': 'db.example.test', 'DB_PORT': '5432', 'LOCAL_DB_REFRESH_ALLOW_PORT': '5432'},
    # An SSH tunnel: the host is local, the database behind the port is production.
    {'DB_PORT': '5432'},
    {'DB_PORT': '5432', 'LOCAL_DB_REFRESH_ALLOW_PORT': '15432'},
], ids=['remote host', 'remote host on an allowed port', 'local port of a tunnel', 'another port is allowed'])
def test_a_database_that_may_be_production_is_refused_before_anything_runs(refresh, env):
    code, calls = refresh(**env)

    assert code != 0
    assert calls == []


@pytest.mark.parametrize('env', [
    {}, {'DB_HOST': '127.0.0.1'}, {'DB_PORT': '5432', 'LOCAL_DB_REFRESH_ALLOW_PORT': '5432'},
], ids=['local staging', 'by address', 'a port allowed by name'])
def test_a_local_database_passes_the_checks(refresh, env):
    """Without this the refusals above could come from a script that never starts."""
    _, calls = refresh(**env)

    assert calls[0] == 'ssh'


def test_the_database_is_not_dropped_when_no_dump_was_taken(refresh):
    code, calls = refresh()

    assert code != 0
    assert set(calls) == {'ssh'}
