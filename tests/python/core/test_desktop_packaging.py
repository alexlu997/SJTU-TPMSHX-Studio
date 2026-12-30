"""Unit tests for desktop packaging inputs, sidecar sanitization, Rust notices, templates --check, and MANIFEST.in."""
from __future__ import annotations

import hashlib
import importlib.util
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys

import pytest

from engineering.scripts.ci_classify import (
    check_manifest_in,
    check_packaging_hygiene,
    check_repo_hygiene,
    check_version_parity,
)

REPO_ROOT = Path(__file__).resolve().parents[3]
PACKAGING_DIR = REPO_ROOT / 'desktop/packaging'


def _load_module(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


pkg_inputs = _load_module('_test_packaging_inputs', PACKAGING_DIR / 'packaging_inputs.py')
stage_mod = _load_module('_test_desktop_stage', PACKAGING_DIR / 'stage.py')


def test_native_pins_validation_positive_and_negative(tmp_path: Path) -> None:
    pins = pkg_inputs.load_native_pins(PACKAGING_DIR / 'native-pins.json')
    assert set(pins.keys()) == {'geometry', 'preparation', 'solver', 'result'}
    assert all(len(v) == 40 for v in pins.values())

    # Reject duplicate JSON keys.
    dup = tmp_path / 'dup.json'
    dup.write_text(
        '{"format":"tm1.native-pins/1","platform":"windows-x64",'
        '"components":{"geometry":"' + 'a' * 40 + '","geometry":"' + 'b' * 40 + '"}}',
        encoding='utf-8',
    )
    with pytest.raises(ValueError, match='duplicate JSON key'):
        pkg_inputs.load_native_pins(dup)

    # Reject short commit SHA.
    short = tmp_path / 'short.json'
    short.write_text(
        json.dumps({
            'format': 'tm1.native-pins/1',
            'platform': 'windows-x64',
            'components': {k: 'abc1234' for k in pkg_inputs.COMPONENTS},
        }),
        encoding='utf-8',
    )
    with pytest.raises(ValueError, match='invalid commit'):
        pkg_inputs.load_native_pins(short)

    # Reject extra root keys.
    extra = tmp_path / 'extra.json'
    extra.write_text(
        json.dumps({
            'format': 'tm1.native-pins/1',
            'platform': 'windows-x64',
            'components': {k: 'a' * 40 for k in pkg_inputs.COMPONENTS},
            'extra': True,
        }),
        encoding='utf-8',
    )
    with pytest.raises(ValueError, match='expected keys'):
        pkg_inputs.load_native_pins(extra)


def test_wheel_specs_resolve_from_requirement_locks_and_reject_bad_locks(tmp_path: Path) -> None:
    base = pkg_inputs.resolve_wheel_specs(REPO_ROOT, include_bo=False)
    full = pkg_inputs.resolve_wheel_specs(REPO_ROOT, include_bo=True)
    assert len(base) == 4
    assert len(full) == 28
    assert full['torch'][0].endswith('+cpu')
    assert base['pyyaml'][1] == 'yaml _yaml'
    assert full['scikit_learn'][1] == 'sklearn'

    # Reject non-exact version pin.
    bad = tmp_path / 'bad.txt'
    bad.write_text('numpy>=2.0\n', encoding='utf-8')
    with pytest.raises(ValueError, match='expected exact == pin'):
        pkg_inputs.parse_requirements_lock(bad)

    # Reject normalized duplicate names.
    dup = tmp_path / 'dup.txt'
    dup.write_text('scikit-learn==1.9.1\nscikit_learn==1.9.1\n', encoding='utf-8')
    with pytest.raises(ValueError, match='duplicate normalized package'):
        pkg_inputs.parse_requirements_lock(dup)

    # Reject marker on a selected base wheel.
    marked = tmp_path / 'marked.txt'
    marked.write_text('numpy==2.5.4; sys_platform == "win32"\n', encoding='utf-8')
    with pytest.raises(ValueError, match='unsupported marker'):
        pkg_inputs.parse_requirements_lock(marked, selected_names={'numpy'})


def test_sanitized_sidecar_strips_host_paths_and_preserves_worker_fingerprint(tmp_path: Path) -> None:
    commit = 'a' * 40
    digest = '0' * 64
    raw = {
        'component': 'solver',
        'platform': 'windows-x64',
        'source_commit': commit,
        'source_changes': [],
        'sha256': digest,
        'python': r'E:\PostGraduate\venvs\tm1-base-py313\Scripts\python.exe',
        'source_library': r'E:\Orca\workspaces\SJTU-TPMSHX-Studio\Origin\.cache\build\_tm1_solver.pyd',
        'target_library': r'E:\Orca\workspaces\SJTU-TPMSHX-Studio\Origin\native\lib\windows-x64\_tm1_solver.pyd',
        'coolprop_build': {'sdk': {'includes': r'C:\Users\PC\orca\workspaces\old'}},
    }
    sanitized = pkg_inputs.sanitize_build_record(
        raw, component='solver', platform='windows-x64', commit=commit, digest=digest
    )
    assert set(sanitized.keys()) == set(pkg_inputs.SIDECAR_KEYS)
    assert r'E:\PostGraduate' not in json.dumps(sanitized)
    assert r'C:\Users' not in json.dumps(sanitized)
    pkg_inputs.validate_sanitized_build_record(
        sanitized, component='solver', platform='windows-x64', digest=digest, commit=commit
    )

    # Extra key rejected by strict validator.
    with pytest.raises(ValueError, match='exact keys'):
        pkg_inputs.validate_sanitized_build_record(
            {**sanitized, 'python': 'leak'}, component='solver', platform='windows-x64', digest=digest
        )

    # Dirty source_changes rejected.
    with pytest.raises(ValueError, match='Dirty'):
        pkg_inputs.sanitize_build_record(
            {**raw, 'source_changes': [' M native/solver/flow/simple_3d.cpp']},
            component='solver', platform='windows-x64', commit=commit, digest=digest,
        )

    # If all 4 local published Windows libraries exist, verify full vs sanitized sidecars yield identical build_fingerprint.
    native_dir = REPO_ROOT / 'native/lib/windows-x64'
    needed = [
        '_tm1_geometry.pyd', 'geometry-build.json',
        '_tm1_preparation.pyd', 'preparation-build.json',
        '_tm1_solver.pyd', 'build.json',
        '_tm1_result.pyd', 'result-build.json',
    ]
    if sys.platform == 'win32' and all((native_dir / n).is_file() for n in needed):
        sanitized_dir = tmp_path / 'sanitized-native'
        sanitized_dir.mkdir()
        for comp in pkg_inputs.COMPONENTS:
            lib = f'_tm1_{comp}.pyd'
            meta = 'build.json' if comp == 'solver' else f'{comp}-build.json'
            shutil.copyfile(native_dir / lib, sanitized_dir / lib)
            orig = pkg_inputs.load_strict_json_object(native_dir / meta)
            clean = pkg_inputs.sanitize_build_record(
                orig,
                component=comp,
                platform='windows-x64',
                commit=orig['source_commit'],
                digest=pkg_inputs.sha256_file(sanitized_dir / lib),
            )
            (sanitized_dir / meta).write_text(json.dumps(clean, sort_keys=True, indent=2) + '\n', encoding='utf-8')

        probe = (
            'import json; from types import SimpleNamespace; '
            'from tm1.applications.worker.history_store import collect_build_fingerprint; '
            'from tm1.applications.worker.study_store import software; '
            'fp = collect_build_fingerprint(SimpleNamespace()); '
            'print(json.dumps({"digest": fp["digest"], "software": software(fp)}))'
        )
        results = []
        for lib_dir in (native_dir, sanitized_dir):
            env = {k: v for k, v in os.environ.items() if not k.startswith('TPMSHX_')}
            env['PYTHONPATH'] = str(REPO_ROOT / 'src')
            env['TPMSHX_GEOMETRY_EXTENSION'] = str(lib_dir / '_tm1_geometry.pyd')
            env['TPMSHX_PREPARATION_EXTENSION'] = str(lib_dir / '_tm1_preparation.pyd')
            env['TPMSHX_NATIVE_SOLVER_EXTENSION'] = str(lib_dir / '_tm1_solver.pyd')
            env['TPMSHX_RESULT_EXTENSION'] = str(lib_dir / '_tm1_result.pyd')
            out = subprocess.check_output([sys.executable, '-X', 'utf8', '-B', '-c', probe], env=env, text=True)
            results.append(json.loads(out))
        assert results[0] == results[1]


def test_rust_license_supplements_manifest_and_negative_cases(tmp_path: Path) -> None:
    supps = pkg_inputs.load_rust_license_supplements(PACKAGING_DIR, REPO_ROOT / 'desktop/src-tauri/Cargo.lock')
    assert set(supps.keys()) == {
        ('alloc-stdlib', '0.3.0'),
        ('selectors', '0.41.0'),
        ('webview2-com', '0.39.1'),
        ('webview2-com-sys', '0.39.1'),
        ('webview2-com-macros', '0.8.1'),
    }

    # Tampered license text fails SHA-256 verification.
    copy_dir = tmp_path / 'pkg'
    shutil.copytree(PACKAGING_DIR / 'rust-licenses', copy_dir / 'rust-licenses')
    shutil.copyfile(PACKAGING_DIR / 'rust-licenses.json', copy_dir / 'rust-licenses.json')
    (copy_dir / 'rust-licenses/alloc-stdlib-0.3.0.txt').write_text('tampered\n', encoding='utf-8')
    with pytest.raises(ValueError, match='sha256 mismatch'):
        pkg_inputs.load_rust_license_supplements(copy_dir, REPO_ROOT / 'desktop/src-tauri/Cargo.lock')


def test_collect_rust_licenses_synthetic_graph_and_failure_modes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    crate_a = tmp_path / 'crates/a-1.0.0'
    crate_a2 = tmp_path / 'crates/a-2.0.0'
    crate_b = tmp_path / 'crates/b-0.1.0'
    crate_dev = tmp_path / 'crates/dev-0.1.0'
    for d in (crate_a, crate_a2, crate_b, crate_dev):
        d.mkdir(parents=True)
    (crate_a / 'LICENCE').write_text('MIT A1\n', encoding='utf-8')
    (crate_a2 / 'LICENSE-APACHE').write_text('Apache A2\n', encoding='utf-8')
    # crate_b intentionally lacks a root license file -> supplied via rust-licenses.json.
    # crate_dev intentionally lacks a license file too, proving dev-only deps are skipped.

    supp_dir = tmp_path / 'packaging'
    (supp_dir / 'rust-licenses').mkdir(parents=True)
    supp_bytes = b'BSD-3-Clause B\n'
    (supp_dir / 'rust-licenses/b-0.1.0.txt').write_bytes(supp_bytes)
    lock_sha = '1' * 64
    source_url = 'registry+https://github.com/rust-lang/crates.io-index'
    (supp_dir / 'rust-licenses.json').write_text(
        json.dumps({
            'format': 'tm1.rust-licenses/1',
            'supplements': [{
                'name': 'b',
                'version': '0.1.0',
                'license': 'BSD-3-Clause',
                'source': source_url,
                'checksum': lock_sha,
                'upstream_repository': 'https://example.invalid/b',
                'upstream_commit': 'c' * 40,
                'upstream_path': 'LICENSE',
                'upstream_url': 'https://example.invalid/b/LICENSE',
                'file': 'rust-licenses/b-0.1.0.txt',
                'sha256': hashlib.sha256(supp_bytes).hexdigest(),
            }],
        }),
        encoding='utf-8',
    )
    cargo_lock = tmp_path / 'Cargo.lock'
    cargo_lock.write_text(
        f'[[package]]\nname = "b"\nversion = "0.1.0"\nsource = "{source_url}"\nchecksum = "{lock_sha}"\n',
        encoding='utf-8',
    )

    fake_meta = {
        'packages': [
            {'id': 'root', 'name': 'tm1-next', 'version': '0.4.0', 'manifest_path': str(tmp_path / 'Cargo.toml')},
            {'id': 'a1', 'name': 'a', 'version': '1.0.0', 'license': 'MIT', 'source': source_url,
             'manifest_path': str(crate_a / 'Cargo.toml')},
            {'id': 'a2', 'name': 'a', 'version': '2.0.0', 'license': 'Apache-2.0', 'source': source_url,
             'manifest_path': str(crate_a2 / 'Cargo.toml')},
            {'id': 'b1', 'name': 'b', 'version': '0.1.0', 'license': 'BSD-3-Clause', 'source': source_url,
             'manifest_path': str(crate_b / 'Cargo.toml')},
            {'id': 'dev1', 'name': 'dev', 'version': '0.1.0', 'license': 'MIT', 'source': source_url,
             'manifest_path': str(crate_dev / 'Cargo.toml')},
        ],
        'resolve': {
            'root': 'root',
            'nodes': [
                {'id': 'root', 'deps': [
                    {'pkg': 'a1', 'dep_kinds': [{'kind': None}]},
                    {'pkg': 'b1', 'dep_kinds': [{'kind': 'build'}]},
                    {'pkg': 'dev1', 'dep_kinds': [{'kind': 'dev'}]},
                ]},
                {'id': 'a1', 'deps': [{'pkg': 'a2', 'dep_kinds': [{'kind': None}]}]},
                {'id': 'a2', 'deps': []},
                {'id': 'b1', 'deps': []},
                {'id': 'dev1', 'deps': []},
            ],
        },
    }
    monkeypatch.setattr(stage_mod.subprocess, 'check_output', lambda *a, **kw: json.dumps(fake_meta))
    files, index = stage_mod.collect_rust_licenses(
        tmp_path / 'Cargo.toml', cargo_lock, supp_dir, cargo_exe=Path('cargo')
    )
    assert [row['name'] + '-' + row['version'] for row in index] == ['a-1.0.0', 'a-2.0.0', 'b-0.1.0']
    assert [arc for _, arc in files] == [
        'rust/a-1.0.0/LICENCE',
        'rust/a-2.0.0/LICENSE-APACHE',
        'rust/b-0.1.0/b-0.1.0.txt',
    ]
    assert index[2]['supplemented'] is True and index[2]['dep_kinds'] == ['build']

    # Unsafe license_file escaping crate directory fails.
    fake_meta['packages'][1]['license_file'] = '../escape.txt'
    with pytest.raises(ValueError, match='Unsafe license_file'):
        stage_mod.collect_rust_licenses(tmp_path / 'Cargo.toml', cargo_lock, supp_dir, cargo_exe=Path('cargo'))


def test_templates_check_mode_read_only_and_detects_drift(tmp_path: Path) -> None:
    script = REPO_ROOT / 'desktop/scripts/templates.py'
    env = dict(os.environ, PYTHONPATH=str(REPO_ROOT / 'src'))
    ok = subprocess.run([sys.executable, '-X', 'utf8', '-B', str(script), '--check'],
                        env=env, capture_output=True, text=True, check=False)
    assert ok.returncode == 0, ok.stderr

    tpl_mod = _load_module('_test_desktop_templates', script)
    # Missing file fails and must NOT create it.
    missing = tmp_path / 'templates.json'
    assert tpl_mod.check(missing) == 1
    assert not missing.exists()

    # CRLF drift fails and must NOT overwrite it.
    expected = tpl_mod.render().encode('utf-8')
    crlf = tmp_path / 'crlf.json'
    crlf_bytes = expected.replace(b'\n', b'\r\n')
    crlf.write_bytes(crlf_bytes)
    assert tpl_mod.check(crlf) == 1
    assert crlf.read_bytes() == crlf_bytes

    # Exact match passes.
    exact = tmp_path / 'exact.json'
    exact.write_bytes(expected)
    assert tpl_mod.check(exact) == 0


def test_manifest_in_and_packaging_hygiene_checks(tmp_path: Path) -> None:
    assert check_manifest_in(REPO_ROOT) == []
    assert check_packaging_hygiene(REPO_ROOT) == []

    # Synthetic MANIFEST.in negative test.
    (tmp_path / 'MANIFEST.in').write_text(
        'include LICENSE missing.md\ngraft src/tm1\ngraft tests/nonexistent\nprune .cache\n',
        encoding='utf-8',
    )
    tracked = {'LICENSE', 'src/tm1/__init__.py'}
    issues = check_manifest_in(tmp_path, tracked_files=tracked)
    assert any('missing.md' in msg for msg in issues)
    assert any('tests/nonexistent' in msg for msg in issues)
    assert not any('.cache' in msg for msg in issues)


def test_packaging_strict_json_rejects_nan_and_infinity(tmp_path: Path) -> None:
    good = tmp_path / 'good.json'
    good.write_text('{"a": 1, "nested": [2, {"ok": true}]}\n', encoding='utf-8')
    assert pkg_inputs.load_strict_json_object(good)['a'] == 1

    for bad_text in (
        '{"a": NaN}\n',
        '{"a": Infinity}\n',
        '{"a": -Infinity}\n',
        '{"nested": [1, {"x": NaN}]}\n',
        '{"a": 1, "a": 2}\n',
    ):
        bad = tmp_path / 'bad.json'
        bad.write_text(bad_text, encoding='utf-8')
        with pytest.raises(ValueError):
            pkg_inputs.load_strict_json_object(bad)


def test_rust_license_notice_separation_reparse_rejection_and_pre1980_zip(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import zipfile

    source_url = 'registry+https://github.com/rust-lang/crates.io-index'
    lock_sha = '2' * 64

    def _run_collect(crates: list[dict[str, object]], supplements: list[dict[str, object]] | None = None):
        supp_dir = tmp_path / f'pkg_{len(crates)}_{id(crates)}'
        (supp_dir / 'rust-licenses').mkdir(parents=True, exist_ok=True)
        supp_entries = []
        lock_blocks = []
        for s in supplements or []:
            body = str(s['text']).encode('utf-8')
            fname = f"{s['name']}-{s['version']}.txt"
            (supp_dir / 'rust-licenses' / fname).write_bytes(body)
            supp_entries.append({
                'name': s['name'],
                'version': s['version'],
                'license': 'MIT',
                'source': source_url,
                'checksum': lock_sha,
                'upstream_repository': 'https://example.invalid/x',
                'upstream_commit': 'd' * 40,
                'upstream_path': 'LICENSE',
                'upstream_url': 'https://example.invalid/x/LICENSE',
                'file': f'rust-licenses/{fname}',
                'sha256': hashlib.sha256(body).hexdigest(),
            })
            lock_blocks.append(
                f'[[package]]\nname = "{s["name"]}"\nversion = "{s["version"]}"\n'
                f'source = "{source_url}"\nchecksum = "{lock_sha}"\n'
            )
        (supp_dir / 'rust-licenses.json').write_text(
            json.dumps({'format': 'tm1.rust-licenses/1', 'supplements': supp_entries}),
            encoding='utf-8',
        )
        cargo_lock = supp_dir / 'Cargo.lock'
        cargo_lock.write_text('\n'.join(lock_blocks) + '\n', encoding='utf-8')
        packages = [{'id': 'root', 'name': 'tm1-next', 'version': '0.4.1', 'manifest_path': str(tmp_path / 'Cargo.toml')}]
        nodes = [{'id': 'root', 'deps': []}]
        for idx, c in enumerate(crates):
            pid = f'p{idx}'
            pkg = {
                'id': pid, 'name': c['name'], 'version': c['version'],
                'license': 'Apache-2.0', 'source': source_url,
                'manifest_path': str(Path(c['dir']) / 'Cargo.toml'),
            }
            if 'license_file' in c:
                pkg['license_file'] = c['license_file']
            packages.append(pkg)
            nodes[0]['deps'].append({'pkg': pid, 'dep_kinds': [{'kind': None}]})
            nodes.append({'id': pid, 'deps': []})
        fake_meta = {'packages': packages, 'resolve': {'root': 'root', 'nodes': nodes}}
        monkeypatch.setattr(stage_mod.subprocess, 'check_output', lambda *a, **kw: json.dumps(fake_meta))
        return stage_mod.collect_rust_licenses(tmp_path / 'Cargo.toml', cargo_lock, supp_dir, cargo_exe=Path('cargo'))

    # 1) NOTICE alone must NOT satisfy missing license text without a supplement.
    c_notice_only = tmp_path / 'c_notice_only'
    c_notice_only.mkdir()
    (c_notice_only / 'NOTICE').write_text('Attribution notice only\n', encoding='utf-8')
    with pytest.raises(FileNotFoundError, match='Missing license file'):
        _run_collect([{'name': 'notice-only', 'version': '1.0.0', 'dir': c_notice_only}])

    # 2) NOTICE + supplement archives BOTH the supplement text and NOTICE.
    files_ns, idx_ns = _run_collect(
        [{'name': 'notice-only', 'version': '1.0.0', 'dir': c_notice_only}],
        supplements=[{'name': 'notice-only', 'version': '1.0.0', 'text': 'MIT full text\n'}],
    )
    assert [arc for _, arc in files_ns] == [
        'rust/notice-only-1.0.0/notice-only-1.0.0.txt',
        'rust/notice-only-1.0.0/NOTICE',
    ]
    assert idx_ns[0]['supplemented'] is True

    # 3) Explicit license_file + NOTICE archives BOTH, and licenses/ directory auto-discovery works.
    c_both = tmp_path / 'c_both'
    c_both.mkdir()
    (c_both / 'LICENSE').write_text('Apache 2.0 text\n', encoding='utf-8')
    (c_both / 'NOTICE').write_text('Copyright notice\n', encoding='utf-8')
    c_subdir = tmp_path / 'c_subdir'
    (c_subdir / 'licenses').mkdir(parents=True)
    (c_subdir / 'licenses/MIT.txt').write_text('MIT subdir text\n', encoding='utf-8')
    files_ok, _ = _run_collect([
        {'name': 'both', 'version': '1.0.0', 'dir': c_both, 'license_file': 'LICENSE'},
        {'name': 'subdir', 'version': '1.0.0', 'dir': c_subdir},
    ])
    assert [arc for _, arc in files_ok] == [
        'rust/both-1.0.0/LICENSE',
        'rust/both-1.0.0/NOTICE',
        'rust/subdir-1.0.0/licenses/MIT.txt',
    ]

    # 4) Outside reparse point / symlink in auto-discovery branch must be rejected.
    outside_dir = tmp_path / 'outside_dir'
    outside_dir.mkdir()
    outside_file = outside_dir / 'secret.txt'
    outside_file.write_text('outside secret\n', encoding='utf-8')
    c_reparse = tmp_path / 'c_reparse'
    c_reparse.mkdir()
    if sys.platform == 'win32':
        # NTFS directory junction works without elevated privileges on Windows.
        subprocess.run(
            ['cmd', '/c', 'mklink', '/J', str(c_reparse / 'licenses'), str(outside_dir)],
            check=True, capture_output=True, text=True,
        )
        with pytest.raises(ValueError, match='Unsafe reparse'):
            stage_mod._crate_license_files(c_reparse, None)
    else:
        (c_reparse / 'LICENSE-EXTRA').symlink_to(outside_file)
        with pytest.raises(ValueError, match='Non-regular|Unsafe'):
            stage_mod._crate_license_files(c_reparse, None)

    # Also test file-level reparse detection directly via _validated_crate_file (covers file symlinks everywhere).
    c_fake_link = tmp_path / 'c_fake_link'
    c_fake_link.mkdir()
    f_link = c_fake_link / 'LICENSE-LINK'
    f_link.write_text('text\n', encoding='utf-8')
    real_lstat = Path.lstat

    class _FakeStat:
        st_mode = 0o100644
        st_file_attributes = 0x400

    monkeypatch.setattr(Path, 'lstat', lambda self: _FakeStat() if self == f_link else real_lstat(self))
    with pytest.raises(ValueError, match='Unsafe reparse point'):
        stage_mod._crate_license_files(c_fake_link, None)
    monkeypatch.setattr(Path, 'lstat', real_lstat)

    # 5) Pre-1980 mtime zips cleanly when strict_timestamps=False.
    old_file = tmp_path / 'old_license.txt'
    old_file.write_bytes(b'Historic MIT\n')
    os.utime(old_file, (0, 0))
    zpath = tmp_path / 'pre1980.zip'
    with zipfile.ZipFile(zpath, 'w', compression=zipfile.ZIP_DEFLATED, strict_timestamps=False) as archive:
        archive.write(old_file, 'rust/old-0.1.0/LICENSE.txt')
    with zipfile.ZipFile(zpath, 'r') as archive:
        assert archive.testzip() is None
        assert archive.read('rust/old-0.1.0/LICENSE.txt') == b'Historic MIT\n'


def test_manifest_in_excludes_repo_only_desktop_packaging_test() -> None:
    manifest_text = (REPO_ROOT / 'MANIFEST.in').read_text(encoding='utf-8')
    assert 'exclude tests/python/core/test_desktop_packaging.py' in manifest_text
    from setuptools.command.egg_info import FileList

    fl = FileList()
    fl.files = [
        os.path.normpath('LICENSE'),
        os.path.normpath('tests/python/core/test_ci_classify.py'),
        os.path.normpath('tests/python/core/test_desktop_packaging.py'),
    ]
    fl.process_template_line('exclude tests/python/core/test_desktop_packaging.py')
    assert os.path.normpath('tests/python/core/test_desktop_packaging.py') not in fl.files
    assert os.path.normpath('tests/python/core/test_ci_classify.py') in fl.files
    # Solver sdist ships test_ci_classify.py without .github/workflows/*.yml; keep workflow checks repo-only.
    ci_test_src = (REPO_ROOT / 'tests/python/core/test_ci_classify.py').read_text(encoding='utf-8')
    assert '.github/workflows' not in ci_test_src


def test_rust_license_nested_notice_and_explicit_intermediate_reparse_rejected(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source_url = 'registry+https://github.com/rust-lang/crates.io-index'
    lock_sha = '3' * 64

    def _run(crates: list[dict[str, object]], supplements: list[dict[str, object]] | None = None):
        supp_dir = tmp_path / f'pkg_r2_{id(crates)}_{len(supplements or [])}'
        (supp_dir / 'rust-licenses').mkdir(parents=True, exist_ok=True)
        supp_entries = []
        lock_blocks = []
        for s in supplements or []:
            body = str(s['text']).encode('utf-8')
            fname = f"{s['name']}-{s['version']}.txt"
            (supp_dir / 'rust-licenses' / fname).write_bytes(body)
            supp_entries.append({
                'name': s['name'], 'version': s['version'], 'license': 'MIT',
                'source': source_url, 'checksum': lock_sha,
                'upstream_repository': 'https://example.invalid/y', 'upstream_commit': 'e' * 40,
                'upstream_path': 'LICENSE', 'upstream_url': 'https://example.invalid/y/LICENSE',
                'file': f'rust-licenses/{fname}', 'sha256': hashlib.sha256(body).hexdigest(),
            })
            lock_blocks.append(
                f'[[package]]\nname = "{s["name"]}"\nversion = "{s["version"]}"\n'
                f'source = "{source_url}"\nchecksum = "{lock_sha}"\n'
            )
        (supp_dir / 'rust-licenses.json').write_text(
            json.dumps({'format': 'tm1.rust-licenses/1', 'supplements': supp_entries}),
            encoding='utf-8',
        )
        cargo_lock = supp_dir / 'Cargo.lock'
        cargo_lock.write_text('\n'.join(lock_blocks) + '\n', encoding='utf-8')
        packages = [{'id': 'root', 'name': 'tm1-next', 'version': '0.4.1', 'manifest_path': str(tmp_path / 'Cargo.toml')}]
        nodes = [{'id': 'root', 'deps': []}]
        for idx, c in enumerate(crates):
            pid = f'p{idx}'
            pkg = {
                'id': pid, 'name': c['name'], 'version': c['version'],
                'license': 'MIT', 'source': source_url,
                'manifest_path': str(Path(c['dir']) / 'Cargo.toml'),
            }
            if 'license_file' in c:
                pkg['license_file'] = c['license_file']
            packages.append(pkg)
            nodes[0]['deps'].append({'pkg': pid, 'dep_kinds': [{'kind': None}]})
            nodes.append({'id': pid, 'deps': []})
        fake_meta = {'packages': packages, 'resolve': {'root': 'root', 'nodes': nodes}}
        monkeypatch.setattr(stage_mod.subprocess, 'check_output', lambda *a, **kw: json.dumps(fake_meta))
        return stage_mod.collect_rust_licenses(tmp_path / 'Cargo.toml', cargo_lock, supp_dir, cargo_exe=Path('cargo'))

    # 1) Nested licenses/NOTICE.txt and licences/dep/NOTICE and explicit NOTICE.md cannot satisfy license text.
    c_nested_notice = tmp_path / 'c_nested_notice'
    (c_nested_notice / 'licenses').mkdir(parents=True)
    (c_nested_notice / 'licenses/NOTICE.txt').write_text('Nested attribution only\n', encoding='utf-8')
    with pytest.raises(FileNotFoundError, match='Missing license file'):
        _run([{'name': 'nested-n', 'version': '1.0.0', 'dir': c_nested_notice}])

    # With a supplement, BOTH the supplement and nested licenses/NOTICE.txt are archived.
    files_ns, idx_ns = _run(
        [{'name': 'nested-n', 'version': '1.0.0', 'dir': c_nested_notice}],
        supplements=[{'name': 'nested-n', 'version': '1.0.0', 'text': 'MIT full text\n'}],
    )
    assert idx_ns[0]['supplemented'] is True
    assert [arc for _, arc in files_ns] == [
        'rust/nested-n-1.0.0/nested-n-1.0.0.txt',
        'rust/nested-n-1.0.0/licenses/NOTICE.txt',
    ]

    c_deep_notice = tmp_path / 'c_deep_notice'
    (c_deep_notice / 'licences/dep').mkdir(parents=True)
    (c_deep_notice / 'licences/dep/NOTICE').write_text('Deep notice\n', encoding='utf-8')
    with pytest.raises(FileNotFoundError, match='Missing license file'):
        _run([{'name': 'deep-n', 'version': '1.0.0', 'dir': c_deep_notice}])

    c_exp_notice = tmp_path / 'c_exp_notice'
    c_exp_notice.mkdir()
    (c_exp_notice / 'NOTICE.md').write_text('Explicit notice\n', encoding='utf-8')
    with pytest.raises(FileNotFoundError, match='Missing license file'):
        _run([{'name': 'exp-n', 'version': '1.0.0', 'dir': c_exp_notice, 'license_file': 'NOTICE.md'}])

    # 2) Explicit license_file traversing an in-crate reparse/symlink intermediate directory is rejected.
    c_alias = tmp_path / 'c_alias'
    (c_alias / 'inside').mkdir(parents=True)
    (c_alias / 'inside/MIT').write_text('MIT text\n', encoding='utf-8')
    if sys.platform == 'win32':
        subprocess.run(
            ['cmd', '/c', 'mklink', '/J', str(c_alias / 'alias'), str(c_alias / 'inside')],
            check=True, capture_output=True, text=True,
        )
    else:
        (c_alias / 'alias').symlink_to(c_alias / 'inside')
    with pytest.raises(ValueError, match='Unsafe reparse'):
        stage_mod._crate_license_files(c_alias, 'alias/MIT')

    # 3) Explicit license_file MUST still collect nested NOTICE files identically to auto-discovery.
    c_exp_nested = tmp_path / 'c_exp_nested'
    (c_exp_nested / 'licenses').mkdir(parents=True)
    (c_exp_nested / 'licences/dep').mkdir(parents=True)
    (c_exp_nested / 'LICENSE').write_text('MIT primary\n', encoding='utf-8')
    (c_exp_nested / 'NOTICE.md').write_text('Root notice\n', encoding='utf-8')
    (c_exp_nested / 'licenses/NOTICE.txt').write_text('Nested notice 1\n', encoding='utf-8')
    (c_exp_nested / 'licences/dep/Notice-COPY').write_text('Nested notice 2\n', encoding='utf-8')

    files_auto, _ = _run([{'name': 'en', 'version': '1.0.0', 'dir': c_exp_nested}])
    files_exp, _ = _run([{'name': 'en', 'version': '1.0.0', 'dir': c_exp_nested, 'license_file': 'LICENSE'}])
    expected_arcs = [
        'rust/en-1.0.0/LICENSE',
        'rust/en-1.0.0/NOTICE.md',
        'rust/en-1.0.0/licences/dep/Notice-COPY',
        'rust/en-1.0.0/licenses/NOTICE.txt',
    ]
    assert sorted(arc for _, arc in files_auto) == expected_arcs
    assert sorted(arc for _, arc in files_exp) == expected_arcs

    # Explicit license inside licenses/ still collects sibling licenses/NOTICE.txt.
    c_exp_sub = tmp_path / 'c_exp_sub'
    (c_exp_sub / 'licenses').mkdir(parents=True)
    (c_exp_sub / 'licenses/MIT').write_text('MIT text\n', encoding='utf-8')
    (c_exp_sub / 'licenses/NOTICE.txt').write_text('Sibling notice\n', encoding='utf-8')
    files_sub, _ = _run([{'name': 'es', 'version': '1.0.0', 'dir': c_exp_sub, 'license_file': 'licenses/MIT'}])
    assert sorted(arc for _, arc in files_sub) == [
        'rust/es-1.0.0/licenses/MIT',
        'rust/es-1.0.0/licenses/NOTICE.txt',
    ]


def test_check_repo_hygiene_passes_on_repository() -> None:
    assert check_repo_hygiene(REPO_ROOT) == []
    ver_line = (REPO_ROOT / 'src/tm1/_version.py').read_text(encoding='utf-8').strip()
    ver = ver_line.split('=', 1)[1].strip().strip('"\'')
    assert check_version_parity(REPO_ROOT, release_tag=f'v{ver}') == []
    tag_issues = check_version_parity(REPO_ROOT, release_tag=f'v{ver}.99')
    assert len(tag_issues) == 1 and 'release tag' in tag_issues[0]


def test_ci_workflows_guard_desktop_integration_and_pwsh_errors() -> None:
    import yaml

    desktop_wf = yaml.safe_load((REPO_ROOT / '.github/workflows/desktop.yml').read_text(encoding='utf-8'))
    steps = desktop_wf['jobs']['desktop']['steps']
    validate_step = next(s for s in steps if s.get('name') == 'Validate integration inputs')
    assert validate_step.get('working-directory') == '.'
    assert "$ErrorActionPreference = 'Stop'" in validate_step['run']

    install_step = next(s for s in steps if s.get('name') == 'Install locked Python environment for desktop integration')
    assert install_step.get('env', {}).get('PYTHONPATH') == 'src'
    assert install_step.get('working-directory') == '.'

    for step_name in ('Run isolated Rust real-worker integration tests', 'Run desktop Python integration suite'):
        step = next(s for s in steps if s.get('name') == step_name)
        assert "$ErrorActionPreference = 'Stop'" in step['run']
        assert '$PSNativeCommandUseErrorActionPreference = $true' in step['run']

    native_wf = yaml.safe_load((REPO_ROOT / '.github/workflows/native.yml').read_text(encoding='utf-8'))
    for job_name in ('windows-slow', 'windows-py312-compat', 'windows-bo'):
        pwsh_steps = [s for s in native_wf['jobs'][job_name]['steps'] if s.get('shell') == 'pwsh']
        assert pwsh_steps, job_name
        for step in pwsh_steps:
            assert "$ErrorActionPreference = 'Stop'" in step['run'], (job_name, step.get('name'))
            assert '$PSNativeCommandUseErrorActionPreference = $true' in step['run'], (job_name, step.get('name'))
