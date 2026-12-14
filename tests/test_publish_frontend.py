"""deploy/vm/publish-frontend.sh, run against a temporary web root."""
import io
import os
import random
import subprocess
import tarfile
import textwrap
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / 'deploy' / 'vm' / 'publish-frontend.sh'
WORKFLOW = ROOT / '.github' / 'workflows' / 'deploy-vm.yml'
KEEP = 5  # how many releases stay on the VM


def release_name(n):
    """Release names sort the way CI's `<UTC time>-<sha>` do: a bigger n is a later release."""
    return f'202611{n:02d}120000-{n:08x}'


def build_archive(files=None, private=False):
    """The gzipped tar CI pipes in; `private` gives it the modes a locked-down build machine would."""
    files = {'index.html': '<html>new</html>', 'assets/app.js': 'new'} if files is None else files
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode='w:gz') as archive:
        directories = sorted({parent for name in files for parent in Path(name).parents if str(parent) != '.'})
        for directory in directories:
            info = tarfile.TarInfo(str(directory))
            info.type = tarfile.DIRTYPE
            info.mode = 0o700 if private else 0o755
            archive.addfile(info)
        for name, content in files.items():
            data = content.encode() if isinstance(content, str) else content
            info = tarfile.TarInfo(name)
            info.size = len(data)
            info.mode = 0o600 if private else 0o644
            archive.addfile(info, io.BytesIO(data))
    return buffer.getvalue()


def make_site(web_root, names, current=None):
    for name in names:
        (web_root / 'releases' / name).mkdir(parents=True)
        (web_root / 'releases' / name / 'index.html').write_text(f'old {name}')
    if current is not None:
        (web_root / 'current').symlink_to(f'releases/{current}')


def releases(web_root):
    return sorted(p.name for p in (web_root / 'releases').iterdir() if not p.name.startswith('.'))


def live_release(web_root):
    return (web_root / 'current').resolve().name


@pytest.fixture
def web_root(tmp_path):
    return tmp_path / 'site'


@pytest.fixture
def tool_path(tmp_path):
    """PATH for the script. `mv -T` is GNU-only: a BSD mv (macOS) gets a shim that spells `-Tf` as `-fh`."""
    if subprocess.run(['mv', '--version'], capture_output=True).returncode == 0:
        return os.environ['PATH']
    shim_dir = tmp_path / 'shim'
    shim_dir.mkdir()
    shim = shim_dir / 'mv'
    shim.write_text('#!/bin/sh\nif [ "$1" = -Tf ]; then shift; exec /bin/mv -fh "$@"; fi\nexec /bin/mv "$@"\n')
    shim.chmod(0o755)
    return f'{shim_dir}:{os.environ["PATH"]}'


@pytest.fixture
def publish(web_root, tool_path):
    def run(release, archive=None):
        # umask 077: the login umask of a hardened VM, which the script must not inherit.
        return subprocess.run(
            ['bash', '-c', 'umask 077; exec bash "$@"', 'ci',
             str(SCRIPT), str(web_root), release, str(web_root.parent)],
            input=build_archive() if archive is None else archive,
            capture_output=True,
            env={'PATH': tool_path},
        )

    return run


def test_only_the_latest_releases_stay(web_root, publish):
    names = [release_name(n) for n in range(1, 8)]
    make_site(web_root, names, current=names[-1])
    new = release_name(8)

    result = publish(new)

    assert result.returncode == 0, result.stderr
    assert releases(web_root) == sorted([*names, new])[-KEEP:]


def test_the_release_just_switched_to_is_never_rotated_out(web_root, publish):
    """A rerun of an old commit (or a skewed clock) names the new release older than all the others."""
    names = [release_name(n) for n in range(2, 9)]
    make_site(web_root, names, current=names[-1])
    new = release_name(1)

    result = publish(new)

    assert result.returncode == 0, result.stderr
    assert live_release(web_root) == new
    assert (web_root / 'current' / 'index.html').read_text() == '<html>new</html>'
    assert releases(web_root) == sorted([new, *names[-(KEEP - 1):]])


def test_abandoned_uploads_are_removed_and_the_new_release_is_whole(web_root, publish):
    names = [release_name(1), release_name(2)]
    new = release_name(3)
    make_site(web_root, names, current=names[-1])
    for leftover in (release_name(9), new):  # a failed run's upload, and an earlier try of this very release
        (web_root / 'releases' / f'.incoming-{leftover}').mkdir()
        (web_root / 'releases' / f'.incoming-{leftover}' / 'stale.txt').write_text('stale')

    result = publish(new)

    assert result.returncode == 0, result.stderr
    assert [p.name for p in (web_root / 'releases').iterdir() if p.name.startswith('.incoming-')] == []
    assert sorted(p.name for p in (web_root / 'releases' / new).iterdir()) == ['assets', 'index.html']
    assert releases(web_root) == [*names, new]


def test_current_moves_to_the_new_release_and_the_old_one_stays_for_a_rollback(web_root, publish):
    old, new = release_name(1), release_name(2)
    make_site(web_root, [old], current=old)

    result = publish(new)

    assert result.returncode == 0, result.stderr
    assert os.readlink(web_root / 'current') == f'releases/{new}'
    assert live_release(web_root) == new
    assert not (web_root / 'current.new').exists()
    assert (web_root / 'releases' / old / 'index.html').read_text() == f'old {old}'


def truncated_build():
    """The entry page unpacks, then the stream ends: what a dropped connection leaves behind."""
    # Random bytes do not compress, so cutting the stream in half lands inside the second file.
    archive = build_archive({'index.html': '<html>cut</html>', 'assets/app.js': random.Random(0).randbytes(300_000)})
    return archive[: len(archive) // 2]


@pytest.mark.parametrize(
    'archive',
    [b'this is not a tarball', truncated_build(), build_archive({'assets/app.js': 'no entry page'})],
    ids=['unpack fails', 'stream cut off', 'no index.html'],
)
def test_a_broken_build_leaves_the_live_release_alone_and_rotates_nothing(web_root, publish, archive):
    names = [release_name(n) for n in range(1, KEEP + 3)]
    make_site(web_root, names, current=names[-1])

    result = publish(release_name(KEEP + 3), archive)

    assert result.returncode != 0
    assert live_release(web_root) == names[-1]
    assert releases(web_root) == names


def test_a_switch_left_half_done_by_a_crashed_run_does_not_block_the_next_one(web_root, publish):
    old, new = release_name(1), release_name(2)
    make_site(web_root, [old], current=old)
    (web_root / 'current.new').symlink_to(f'releases/{old}')

    result = publish(new)

    assert result.returncode == 0, result.stderr
    assert live_release(web_root) == new
    assert releases(web_root) == [old, new]
    assert sorted(p.name for p in (web_root / 'releases' / old).iterdir()) == ['index.html']


def test_the_first_release_on_an_empty_web_root(web_root, publish):
    web_root.mkdir()
    new = release_name(1)

    result = publish(new)

    assert result.returncode == 0, result.stderr
    assert live_release(web_root) == new
    assert releases(web_root) == [new]


def test_release_files_are_readable_by_nginx_whatever_modes_the_build_came_with(web_root, publish):
    web_root.mkdir()
    new = release_name(1)

    result = publish(new, build_archive(private=True))

    assert result.returncode == 0, result.stderr
    assert (web_root / 'current' / 'index.html').stat().st_mode & 0o044 == 0o044
    assert (web_root / 'current' / 'assets').stat().st_mode & 0o055 == 0o055
    assert (web_root / 'releases').stat().st_mode & 0o055 == 0o055


def test_a_vm_without_a_web_root_is_skipped_with_a_notice_and_the_sender_is_not_cut_off(web_root, tool_path):
    """CI pipes a tar into the script; a script that exits without reading it fails the sender's side of the pipe."""
    result = subprocess.run(
        # 3 MB: far more than a pipe holds, so a script that stops reading is noticed by the writer.
        ['bash', '-c', 'set -o pipefail; head -c 3000000 /dev/zero | bash "$@"', 'ci', str(SCRIPT),
         str(web_root), release_name(1), str(web_root.parent)],
        capture_output=True,
        env={'PATH': tool_path},
    )

    assert result.returncode == 0, result.stderr
    assert b'::notice::' in result.stdout
    assert not web_root.exists()


def run_publish_step(tmp_path, tool_path, web_root, project_dir):
    """The workflow's own `run:` block, with ssh replaced by a local `sh -c` the way sshd runs the remote command."""
    step = WORKFLOW.read_text().split('- name: Publish frontend release on VM', 1)[1]
    run_block = textwrap.dedent(step.split('run: |\n', 1)[1].split('\n      - name:', 1)[0])
    stubs = tmp_path / 'stubs'
    stubs.mkdir()
    ssh = stubs / 'ssh'
    ssh.write_text(
        '#!/bin/sh\n'
        'while [ "$1" = -o ] || [ "$1" = -i ] || [ "$1" = -p ]; do shift 2; done\n'
        'shift\n'
        'exec sh -c "$1"\n'
    )
    ssh.chmod(0o755)
    build = tmp_path / 'work' / 'web-dist'
    build.mkdir(parents=True)
    (build / 'index.html').write_text('<html>from CI</html>')
    return subprocess.run(
        ['bash', '-c', run_block],
        cwd=tmp_path / 'work',
        capture_output=True,
        env={
            'PATH': f'{stubs}:{tool_path}',
            'VM_SSH_PORT': '22',
            'VM_USER': 'deploy',
            'VM_HOST': 'vm.invalid',
            'VM_PROJECT_DIR': str(project_dir),
            'VM_WEB_ROOT': str(web_root),
            'GITHUB_SHA': '0123456789abcdef0123456789abcdef01234567',
        },
    )


def test_the_workflow_step_hands_the_script_its_arguments_and_the_build(tmp_path, tool_path, web_root):
    web_root.mkdir()

    result = run_publish_step(tmp_path, tool_path, web_root, project_dir=ROOT)

    assert result.returncode == 0, result.stderr
    assert live_release(web_root).endswith('-01234567')
    assert (web_root / 'current' / 'index.html').read_text() == '<html>from CI</html>'


def test_a_vm_checkout_without_the_script_fails_the_step_loudly(tmp_path, tool_path, web_root):
    web_root.mkdir()

    result = run_publish_step(tmp_path, tool_path, web_root, project_dir=tmp_path / 'no-checkout')

    assert result.returncode != 0
    assert b'::error::' in result.stdout
    assert not (web_root / 'releases').exists()
