"""The CLI exit code is a contract with systemd: `SuccessExitStatus` in the unit files must name the code
`main` returns when another sync holds the lock, and every unit must run a mode the CLI accepts."""
import argparse
import re
import sys
from pathlib import Path

import pytest

import main

UNIT_DIR = Path(__file__).resolve().parent.parent / 'deploy' / 'systemd'
SERVICE_UNITS = sorted(UNIT_DIR.glob('*.service'))


@pytest.fixture
def run_main(monkeypatch):
    """Run `main.main` with a canned sync result; returns (exit code, kwargs handed to run_sync_job)."""

    def run(result, *argv):
        seen = {}

        def fake_run_sync_job(**kwargs):
            seen.update(kwargs)
            return result

        monkeypatch.setattr(main, 'run_sync_job', fake_run_sync_job)
        monkeypatch.setattr(sys, 'argv', ['main.py', *argv])
        return main.main(), seen

    return run


def test_another_sync_holding_the_lock_exits_with_the_systemd_skip_code(run_main):
    code, _ = run_main({'status': 'already_running'})

    assert code == main.ALREADY_RUNNING_EXIT_CODE


@pytest.mark.parametrize('status', ['failed', 'error', None])
def test_any_other_non_success_exits_with_a_plain_failure(run_main, status):
    code, _ = run_main({'status': status})

    assert code == 1
    assert code != main.ALREADY_RUNNING_EXIT_CODE


def test_a_successful_sync_exits_zero(run_main):
    code, _ = run_main({'status': 'success', 'log_path': 'logs/sync.log'})

    assert code == 0


def test_cli_arguments_reach_the_sync_job(run_main):
    _, seen = run_main(
        {'status': 'success'}, '--mode', 'refresh', '--trigger', 'scheduled', '--initiator', 'systemd'
    )

    assert seen == {'mode': 'refresh', 'trigger_type': 'scheduled', 'initiator': 'systemd'}


def _cli_modes(monkeypatch) -> set[str]:
    captured = {}

    def capture(parser, *args, **kwargs):
        captured['parser'] = parser
        return argparse.Namespace()

    monkeypatch.setattr(argparse.ArgumentParser, 'parse_args', capture)
    main.parse_args()
    mode_action = next(a for a in captured['parser']._actions if '--mode' in a.option_strings)
    return set(mode_action.choices)


def _unit_lines(path: Path) -> list[str]:
    lines = (line.strip() for line in path.read_text().splitlines())
    return [line for line in lines if line and not line.startswith('#')]


def test_every_systemd_unit_treats_the_skip_code_as_success():
    assert SERVICE_UNITS, 'no systemd service units found'
    for unit in SERVICE_UNITS:
        accepted = [
            line.split('=', 1)[1].split() for line in _unit_lines(unit) if line.startswith('SuccessExitStatus=')
        ]
        assert accepted, f'{unit.name} has no SuccessExitStatus'
        assert str(main.ALREADY_RUNNING_EXIT_CODE) in accepted[0], unit.name


def test_the_units_run_exactly_the_modes_the_cli_accepts(monkeypatch):
    unit_modes = set()
    for unit in SERVICE_UNITS:
        for line in _unit_lines(unit):
            found = re.match(r'ExecStart=\S*sync\.sh\s+(\S+)', line)
            if found:
                unit_modes.add(found.group(1))

    assert unit_modes == _cli_modes(monkeypatch)
