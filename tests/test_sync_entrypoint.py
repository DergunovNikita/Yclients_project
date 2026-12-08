"""The CLI exit code is a contract with systemd: `SuccessExitStatus` in the unit files must name the code
`main` returns when another sync holds the lock, and every unit must run a mode the CLI accepts."""
import argparse
import re
import runpy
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


def _service_directives(path: Path) -> list[tuple[str, str]]:
    """(key, value) of the `[Service]` section only: the same key in `[Unit]` does not count."""
    directives, section = [], None
    for raw in path.read_text().splitlines():
        line = raw.strip()
        if not line or line.startswith('#'):
            continue
        if line.startswith('['):
            section = line
        elif section == '[Service]' and '=' in line:
            key, value = line.split('=', 1)
            directives.append((key, value))
    return directives


def _unit_cli_args(path: Path) -> list[str]:
    exec_start = [value for key, value in _service_directives(path) if key == 'ExecStart']
    assert len(exec_start) == 1, f'{path.name} must have exactly one ExecStart'
    found = re.match(r'\S*sync\.sh\s+(.+)$', exec_start[0])
    assert found, f'{path.name}: ExecStart does not run sync.sh'
    mode, trigger, initiator = found.group(1).split()
    return ['--mode', mode, '--trigger', trigger, '--initiator', initiator]


@pytest.mark.parametrize('unit', SERVICE_UNITS, ids=lambda unit: unit.name)
def test_a_systemd_unit_treats_the_skip_code_as_success(unit):
    accepted = [value.split() for key, value in _service_directives(unit) if key == 'SuccessExitStatus']

    assert accepted, f'{unit.name} has no SuccessExitStatus in [Service]'
    assert str(main.ALREADY_RUNNING_EXIT_CODE) in accepted[0]


@pytest.mark.parametrize('unit', SERVICE_UNITS, ids=lambda unit: unit.name)
def test_a_systemd_unit_runs_a_command_line_the_cli_accepts(unit, monkeypatch):
    monkeypatch.setattr(sys, 'argv', ['main.py', *_unit_cli_args(unit)])

    args = main.parse_args()

    assert args.mode and args.trigger and args.initiator


def test_every_cli_mode_has_a_systemd_unit(monkeypatch):
    captured = {}
    real_parse = argparse.ArgumentParser.parse_args

    def capture(parser, *args, **kwargs):
        captured['parser'] = parser
        return real_parse(parser, *args, **kwargs)

    monkeypatch.setattr(argparse.ArgumentParser, 'parse_args', capture)
    monkeypatch.setattr(sys, 'argv', ['main.py'])
    main.parse_args()
    modes = next(a for a in captured['parser']._actions if '--mode' in a.option_strings).choices

    assert sorted(modes) == sorted(_unit_cli_args(unit)[1] for unit in SERVICE_UNITS)


def test_the_script_entry_point_hands_the_exit_code_to_the_process(monkeypatch):
    """`sys.exit(main())`: without it the skip code is lost at the process boundary and systemd sees success."""
    import sync_orchestrator

    monkeypatch.setattr(sync_orchestrator, 'run_sync_job', lambda **kwargs: {'status': 'already_running'})
    monkeypatch.setattr(sys, 'argv', ['main.py'])

    with pytest.raises(SystemExit) as exited:
        runpy.run_module('main', run_name='__main__')

    assert exited.value.code == main.ALREADY_RUNNING_EXIT_CODE
