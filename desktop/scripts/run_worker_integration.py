"""Run all ignored Rust real-worker integration tests in isolated processes."""
from __future__ import annotations

import argparse
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile

REPO_ROOT = Path(__file__).resolve().parents[2]
MANIFEST = REPO_ROOT / 'desktop/src-tauri/Cargo.toml'

CROSS_VOLUME_TEST = 'save::paraview_tests::stream_cross_volume_from_read_only_fixture'
WORKER_TESTS = (
    'harness::actor::tests::ws3_archive',
    'study::tests::deferred_recovery_recovers_in_place_on_same_generation',
    'study::tests::ntop_real_worker_round_trip',
    'study::tests::persistent_status_errors_retire_only_the_old_generation',
    'study::tests::round5_drive_io_backoff_and_post_start_takeover',
    'study::tests::round6_confirm_io_pending_and_export_recovery',
    'study::tests::round7_pending_unknown_upgraded_to_published_lost_reply',
    'study::tests::study_real_worker_phase_publication',
    'study::tests::study_real_worker_publication',
    'tests::cancelled_child_returns_to_the_same_draft',
    'tests::real_engine',
)

_RESULT_RE = re.compile(r'test result: ok\. (\d+) passed; (\d+) failed; (\d+) ignored;')


def parse_ignored_list(output: str) -> list[str]:
    names: list[str] = []
    for raw in output.splitlines():
        line = raw.strip()
        if line.endswith(': test'):
            names.append(line[:-6].strip())
    return names


def verify_ignored_list(discovered: list[str]) -> list[str]:
    if len(discovered) != len(set(discovered)):
        raise RuntimeError(f'Duplicate ignored Rust tests listed: {discovered!r}')
    expected_set = {*WORKER_TESTS, CROSS_VOLUME_TEST}
    actual_set = set(discovered)
    if actual_set != expected_set:
        missing = sorted(expected_set - actual_set)
        extra = sorted(actual_set - expected_set)
        raise RuntimeError(
            f'Ignored Rust test list drifted: missing={missing!r}, extra={extra!r}'
        )
    return list(WORKER_TESTS)


def _base_env(repo_root: Path, python_exe: Path, native_dir: Path, revision: str) -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if not k.startswith('TPMSHX_')}
    env.pop('TM1_NTOP_ENDPOINT', None)
    env.pop('TM1_NTOP_TOKEN', None)
    env['TM1_ROOT'] = str(repo_root)
    env['TM1_PYTHON'] = str(python_exe)
    env['TM1_NATIVE_DIR'] = str(native_dir)
    env['TM1_SOURCE_REVISION'] = revision
    env['PYTHONPATH'] = os.pathsep.join([str(repo_root), str(repo_root / 'src')])
    env['PYTHONUTF8'] = '1'
    env['PYTHONDONTWRITEBYTECODE'] = '1'
    env['OPENBLAS_NUM_THREADS'] = '1'
    env['OMP_NUM_THREADS'] = '1'
    env['MKL_NUM_THREADS'] = '1'
    return env


def _resolve_python(repo_root: Path) -> Path:
    if env_py := os.environ.get('TM1_PYTHON'):
        return Path(env_py).resolve()
    venv_file = repo_root / '.venv-path'
    if venv_file.is_file():
        first = venv_file.read_text(encoding='utf-8-sig').splitlines()[0].strip()
        if first:
            return Path(first).resolve()
    return Path(sys.executable).resolve()


def _resolve_revision(repo_root: Path) -> str:
    if env_rev := os.environ.get('TM1_SOURCE_REVISION'):
        return env_rev.strip()
    return subprocess.check_output(['git', 'rev-parse', 'HEAD'], cwd=repo_root, text=True).strip()


def run_all(*, offline: bool = False, timeout_s: int = 600, cargo_exe: str = 'cargo') -> int:
    repo_root = Path(os.environ.get('TM1_ROOT', REPO_ROOT)).resolve()
    manifest = repo_root / 'desktop/src-tauri/Cargo.toml'
    python_exe = _resolve_python(repo_root)
    native_dir = Path(os.environ.get('TM1_NATIVE_DIR', repo_root / 'native/lib/windows-x64')).resolve()
    revision = _resolve_revision(repo_root)
    base_env = _base_env(repo_root, python_exe, native_dir, revision)

    cargo_flags = ['test', '--manifest-path', str(manifest), '--locked']
    if offline:
        cargo_flags.append('--offline')

    list_cmd = [cargo_exe, *cargo_flags, '--', '--ignored', '--list']
    listed = subprocess.run(list_cmd, cwd=repo_root, env=base_env, capture_output=True, text=True, check=False)
    if listed.returncode != 0:
        print(listed.stdout, end='')
        print(listed.stderr, end='', file=sys.stderr)
        raise RuntimeError(f'Failed to list ignored Rust tests (exit {listed.returncode})')
    tests = verify_ignored_list(parse_ignored_list(listed.stdout))
    print(f'Verified {len(tests)} real-worker tests and 1 external fixture test.', flush=True)
    print(f'Running only the real-worker tests in isolation. Excluding {CROSS_VOLUME_TEST}.', flush=True)

    raw_base = os.environ.get('RUNNER_TEMP')
    scratch_base = str(Path(raw_base).resolve()) if raw_base else None
    for idx, name in enumerate(tests, start=1):
        # Resolve to the canonical long path (expanding Windows 8.3 names like RUNNER~1)
        # so ntop_save::verify_parent accepts std::env::temp_dir() destinations on CI runners.
        scratch_dir = Path(tempfile.mkdtemp(prefix=f'tm1-rust-int-{idx:02d}-', dir=scratch_base)).resolve()
        try:
            run_env = dict(base_env)
            run_env['TEMP'] = run_env['TMP'] = run_env['TMPDIR'] = str(scratch_dir)
            cmd = [cargo_exe, *cargo_flags, '--', '--ignored', '--exact', name, '--test-threads=1']
            print(f'[{idx}/{len(tests)}] {name}', flush=True)
            proc = subprocess.run(
                cmd,
                cwd=repo_root,
                env=run_env,
                capture_output=True,
                text=True,
                timeout=timeout_s,
                check=False,
            )
            if proc.returncode != 0:
                print(proc.stdout, end='')
                print(proc.stderr, end='', file=sys.stderr)
                raise RuntimeError(f'Rust integration test failed ({proc.returncode}): {name}')
            matches = _RESULT_RE.findall(proc.stdout)
            if not matches or sum(int(m[0]) for m in matches) != 1 or any(int(m[1]) != 0 for m in matches):
                print(proc.stdout, end='')
                raise RuntimeError(f'Rust integration test did not execute exactly 1 passing case: {name}')
            if f'test {name} ... ok' not in proc.stdout:
                print(proc.stdout, end='')
                raise RuntimeError(f'Missing exact pass line for {name}')
        finally:
            shutil.rmtree(scratch_dir, ignore_errors=True)

    print(f'PASS: all {len(tests)} ignored Rust real-worker integration tests passed in isolation.', flush=True)
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--offline', action='store_true', help='Pass --offline to cargo test.')
    parser.add_argument('--timeout', type=int, default=600, help='Per-test timeout in seconds (default: 600).')
    parser.add_argument('--cargo', default='cargo', help='Cargo executable path or name.')
    args = parser.parse_args(argv)
    return run_all(offline=args.offline, timeout_s=args.timeout, cargo_exe=args.cargo)


if __name__ == '__main__':
    raise SystemExit(main())
