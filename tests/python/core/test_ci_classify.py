"""Unit tests for fast CI path classification, JUnit verification, and repository hygiene checks."""
from __future__ import annotations

import json
from pathlib import Path
import subprocess
import sys

import pytest

from engineering.scripts.ci_classify import (
    check_abi_parity,
    check_manifest_paths,
    check_markdown_links,
    check_repo_hygiene,
    check_test_hygiene,
    check_version_parity,
    classify_paths,
    verify_junit,
)


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding='utf-8')


def _make_version_repo(root: Path, *, py_ver: str = '0.3.0', desktop_ver: str = '0.3.0') -> None:
    _write(root / 'src/tm1/_version.py', f'__version__ = "{py_ver}"\n')
    _write(
        root / 'pyproject.toml',
        '[project]\nname = "tm1"\ndynamic = ["version"]\n\n'
        '[tool.setuptools.dynamic]\nversion = { attr = "tm1._version.__version__" }\n',
    )
    _write(root / 'desktop/package.json', json.dumps({'name': 'tm1-next', 'version': desktop_ver}))
    _write(
        root / 'desktop/src-tauri/tauri.conf.json',
        json.dumps({'productName': 'TM1 Next', 'version': desktop_ver}),
    )
    _write(
        root / 'desktop/src-tauri/Cargo.toml',
        f'[package]\nname = "tm1-next"\nversion = "{desktop_ver}"\n',
    )
    _write(
        root / 'desktop/src-tauri/Cargo.lock',
        'version = 4\n\n'
        '[[package]]\nname = "third-party"\nversion = "0.3.0"\nsource = "registry+https://example.invalid"\n\n'
        f'[[package]]\nname = "tm1-next"\nversion = "{desktop_ver}"\n',
    )


def _make_abi_repo(root: Path) -> None:
    _write(
        root / 'src/tm1/cpp_interface/extensions.py',
        "_VERSIONS = {'result': 3, 'geometry': 5, 'preparation': 5, 'solver': 3}\n"
        'A1_INTERFACE_VERSION = 1\n'
        'PHASE_INTERFACE_VERSION = 2\n',
    )
    cpp_specs = {
        'geometry': 'module.attr("PHASE_INTERFACE_VERSION") = 2;\nmodule.attr("INTERFACE_VERSION") = 5;\n',
        'preparation': 'module.attr("A1_INTERFACE_VERSION") = 1;\nmodule.attr("INTERFACE_VERSION") = 5;\n',
        'solver': 'module.attr("A1_INTERFACE_VERSION") = 1;\nmodule.attr("INTERFACE_VERSION") = 3;\n',
        'result': 'module.attr("A1_INTERFACE_VERSION") = 1;\nmodule.attr("INTERFACE_VERSION") = 3;\n',
    }
    for stage, attrs in cpp_specs.items():
        _write(
            root / f'native/bindings/{stage}_module.cpp',
            f'// module.attr("INTERFACE_VERSION") = 99;\n'
            f'/* module.attr("A1_INTERFACE_VERSION") = 99; */\n'
            f'void bind_{stage}(nb::module_& module) {{\n{attrs}}}\n'
            f'NB_MODULE(_tm1_{stage}, module) {{}}\n',
        )
    stub_specs = {
        'geometry': 'INTERFACE_VERSION: int = 5\nPHASE_INTERFACE_VERSION: int = 2\n',
        'preparation': 'INTERFACE_VERSION: int = 5\nA1_INTERFACE_VERSION: int = 1\n',
        'solver': 'INTERFACE_VERSION: int = 3\nA1_INTERFACE_VERSION: int = 1\n',
        'result': 'INTERFACE_VERSION: int = 3\nA1_INTERFACE_VERSION: int = 1\n',
    }
    for stage, body in stub_specs.items():
        _write(root / f'src/tm1/cpp_interface/_tm1_{stage}.pyi', body)
    _write(
        root / 'docs/native-stages.md',
        '# Native stages\n\n```toml\n'
        '_tm1_geometry = { INTERFACE_VERSION = 5, PHASE_INTERFACE_VERSION = 2 }\n'
        '_tm1_preparation = { INTERFACE_VERSION = 5, A1_INTERFACE_VERSION = 1 }\n'
        '_tm1_solver = { INTERFACE_VERSION = 3, A1_INTERFACE_VERSION = 1 }\n'
        '_tm1_result = { INTERFACE_VERSION = 3, A1_INTERFACE_VERSION = 1 }\n'
        '```\n',
    )


def test_docs_only_triggers_no_heavy_lanes():
    flags = classify_paths([
        'README.md',
        'docs/verification.md',
        'docs/native-stages.md',
        'native/preprocess/sources.md',
        'AGENTS.md',
        'desktop/README.md',
    ])
    assert flags == {
        'backend': False,
        'worker_extra': False,
        'frontend': False,
        'rust': False,
        'linux_postprocess': False,
        'integration': False,
    }


def test_docs_plus_native_binding_routes_backend_linux_rust_and_integration():
    flags = classify_paths(['docs/native-stages.md', 'native/bindings/geometry_module.cpp'])
    assert flags == {
        'backend': True,
        'worker_extra': False,
        'frontend': False,
        'rust': True,
        'linux_postprocess': True,
        'integration': True,
    }


def test_frontend_only_skips_backend_rust_and_integration():
    flags = classify_paths(['desktop/frontend/report/Compare.tsx', 'desktop/tests/charts.test.mjs'])
    assert flags == {
        'backend': False,
        'worker_extra': False,
        'frontend': True,
        'rust': False,
        'linux_postprocess': False,
        'integration': False,
    }


def test_rust_change_runs_integration_without_linux_postprocess():
    flags = classify_paths(['desktop/src-tauri/src/harness/export.rs'])
    assert flags == {
        'backend': True,
        'worker_extra': False,
        'frontend': False,
        'rust': True,
        'linux_postprocess': False,
        'integration': True,
    }


def test_solver_change_runs_backend_linux_and_desktop_integration_without_worker_extra():
    flags = classify_paths(['native/solver/drivers/full_2d.cpp', 'tests/cpp/result_stage_smoke.cpp'])
    assert flags == {
        'backend': True,
        'worker_extra': False,
        'frontend': False,
        'rust': True,
        'linux_postprocess': True,
        'integration': True,
    }


def test_worker_change_enables_worker_extra_rust_and_integration():
    flags = classify_paths(['src/tm1/applications/worker/study_store.py'])
    assert flags == {
        'backend': True,
        'worker_extra': True,
        'frontend': False,
        'rust': True,
        'linux_postprocess': True,
        'integration': True,
    }


def test_shared_model_parameters_triggers_backend_linux_and_frontend():
    flags = classify_paths(['src/tm1/model_configs/model_parameters_v1.json'])
    assert flags['backend'] is True
    assert flags['linux_postprocess'] is True
    assert flags['frontend'] is True
    assert flags['rust'] is False
    assert flags['integration'] is False


def test_github_actions_and_desktop_python_tests_trigger_integration():
    action_flags = classify_paths(['.github/actions/setup-msvc/action.yml'])
    assert action_flags == {
        'backend': True,
        'worker_extra': False,
        'frontend': True,
        'rust': True,
        'linux_postprocess': True,
        'integration': True,
    }
    py_test_flags = classify_paths(['desktop/tests/ntop_build.py'])
    assert py_test_flags['backend'] is True
    assert py_test_flags['rust'] is True
    assert py_test_flags['integration'] is True
    assert py_test_flags['frontend'] is False


def test_missing_base_or_unknown_path_fails_closed_to_all_lanes():
    for paths in (None, ['new_top_level_module/file.py']):
        flags = classify_paths(paths)
        assert flags['backend'] is True
        assert flags['linux_postprocess'] is True
        assert flags['frontend'] is True
        assert flags['rust'] is True
        assert flags['integration'] is True


def test_verify_junit_enforces_min_tests_and_zero_skips(tmp_path):
    good = tmp_path / 'good.xml'
    good.write_text('<testsuites><testsuite tests="1273" failures="0" errors="0" skipped="0"/></testsuites>', encoding='utf-8')
    assert verify_junit(good, min_tests=1200) == (1273, 0, 0, 0)

    skipped = tmp_path / 'skipped.xml'
    skipped.write_text('<testsuite tests="1273" failures="0" errors="0" skipped="1"/>', encoding='utf-8')
    with pytest.raises(SystemExit):
        verify_junit(skipped, min_tests=1200)

    too_few = tmp_path / 'few.xml'
    too_few.write_text('<testsuite tests="10" failures="0" errors="0" skipped="0"/>', encoding='utf-8')
    with pytest.raises(SystemExit):
        verify_junit(too_few, min_tests=1200)


def test_check_repo_hygiene_passes_on_repository():
    repo_root = Path(__file__).resolve().parents[3]
    assert check_repo_hygiene(repo_root) == []
    ver_line = (repo_root / 'src/tm1/_version.py').read_text(encoding='utf-8').strip()
    ver = ver_line.split('=', 1)[1].strip().strip('"\'')
    assert check_version_parity(repo_root, release_tag=f'v{ver}') == []
    tag_issues = check_version_parity(repo_root, release_tag=f'v{ver}.99')
    assert len(tag_issues) == 1 and 'release tag' in tag_issues[0]


def test_check_test_hygiene_catches_unmarked_bo_and_postprocess_leak(tmp_path):
    (tmp_path / 'postprocess').mkdir()
    (tmp_path / 'worker').mkdir()
    (tmp_path / 'postprocess' / 'test_bad_pp.py').write_text(
        'from scipy import ndimage\n'
        'from tm1.physical_models.tpms_phase import solve_phase\n'
        'def test_x():\n'
        '    assert ndimage is not None and solve_phase is not None\n',
        encoding='utf-8',
    )
    (tmp_path / 'worker' / 'test_bad_bo.py').write_text(
        'import pytest\n'
        'def test_unmarked():\n'
        '    pytest.importorskip("botorch")\n'
        '@pytest.mark.bo\n'
        'def test_marked():\n'
        '    pytest.importorskip("botorch")\n',
        encoding='utf-8',
    )
    issues = check_test_hygiene(tmp_path)
    assert any('test_bad_pp.py:1' in msg and 'scipy' in msg for msg in issues)
    assert any('test_bad_pp.py:2' in msg and 'tpms_phase' in msg for msg in issues)
    assert any('test_bad_bo.py:2' in msg and 'test_unmarked' in msg for msg in issues)
    assert not any('test_marked' in msg for msg in issues)


def test_version_parity_rejects_desktop_001_lock_anomalies_and_tag_mismatch(tmp_path):
    _make_version_repo(tmp_path, py_ver='0.3.0', desktop_ver='0.3.0')
    assert check_version_parity(tmp_path, release_tag='v0.3.0') == []

    # Old desktop 0.0.1 across all four desktop files is caught even when a third-party crate is 0.3.0.
    _make_version_repo(tmp_path, py_ver='0.3.0', desktop_ver='0.0.1')
    issues = check_version_parity(tmp_path, release_tag='v0.2.0')
    assert any('desktop/package.json' in msg and '0.0.1' in msg for msg in issues)
    assert any('desktop/src-tauri/tauri.conf.json' in msg and '0.0.1' in msg for msg in issues)
    assert any('desktop/src-tauri/Cargo.toml' in msg and '0.0.1' in msg for msg in issues)
    assert any('desktop/src-tauri/Cargo.lock' in msg and '0.0.1' in msg for msg in issues)
    assert any('release tag' in msg and 'v0.2.0' in msg for msg in issues)

    # Missing or duplicate local package entry in Cargo.lock fails explicitly.
    _make_version_repo(tmp_path)
    _write(
        tmp_path / 'desktop/src-tauri/Cargo.lock',
        'version = 4\n\n[[package]]\nname = "tm1-next"\nversion = "0.3.0"\nsource = "registry+https://example.invalid"\n',
    )
    assert any('expected 1 local package entry' in msg for msg in check_version_parity(tmp_path))

    _write(
        tmp_path / 'desktop/src-tauri/Cargo.lock',
        'version = 4\n\n'
        '[[package]]\nname = "tm1-next"\nversion = "0.3.0"\n\n'
        '[[package]]\nname = "tm1-next"\nversion = "0.3.0"\n',
    )
    assert any('found 2' in msg for msg in check_version_parity(tmp_path))

    # Static pyproject.toml version fails.
    _make_version_repo(tmp_path)
    _write(tmp_path / 'pyproject.toml', '[project]\nname = "tm1"\nversion = "0.3.0"\n')
    pyproject_issues = check_version_parity(tmp_path)
    assert any('static project.version' in msg for msg in pyproject_issues)
    assert any('project.dynamic' in msg for msg in pyproject_issues)


def test_abi_parity_allows_prose_reformatting_and_catches_all_drift_modes(tmp_path):
    _make_abi_repo(tmp_path)
    assert check_abi_parity(tmp_path) == []

    # Reordering prose, headings, and TOML keys passes cleanly.
    _write(
        tmp_path / 'docs/native-stages.md',
        '# Renamed heading\n\nSome prose mentioning 3/3/2/3 historically.\n\n```toml\n'
        '_tm1_result = { A1_INTERFACE_VERSION = 1, INTERFACE_VERSION = 3 }\n'
        '_tm1_solver = { INTERFACE_VERSION = 3, A1_INTERFACE_VERSION = 1 }\n'
        '_tm1_preparation = { A1_INTERFACE_VERSION = 1, INTERFACE_VERSION = 5 }\n'
        '_tm1_geometry = { PHASE_INTERFACE_VERSION = 2, INTERFACE_VERSION = 5 }\n'
        '```\n',
    )
    assert check_abi_parity(tmp_path) == []

    # Old ABI 3/3/2/3 in TOML fails.
    _write(
        tmp_path / 'docs/native-stages.md',
        '```toml\n'
        '_tm1_geometry = { INTERFACE_VERSION = 3, PHASE_INTERFACE_VERSION = 2 }\n'
        '_tm1_preparation = { INTERFACE_VERSION = 3, A1_INTERFACE_VERSION = 1 }\n'
        '_tm1_solver = { INTERFACE_VERSION = 2, A1_INTERFACE_VERSION = 1 }\n'
        '_tm1_result = { INTERFACE_VERSION = 3, A1_INTERFACE_VERSION = 1 }\n'
        '```\n',
    )
    doc_issues = check_abi_parity(tmp_path)
    assert any('_tm1_geometry' in msg for msg in doc_issues)
    assert any('_tm1_preparation' in msg for msg in doc_issues)
    assert any('_tm1_solver' in msg for msg in doc_issues)

    # Duplicate or missing TOML block fails.
    _write(tmp_path / 'docs/native-stages.md', '# No TOML block\n')
    assert any('expected exactly one' in msg for msg in check_abi_parity(tmp_path))
    _write(tmp_path / 'docs/native-stages.md', '```toml\na = 1\n```\n```toml\nb = 2\n```\n')
    assert any('found 2' in msg for msg in check_abi_parity(tmp_path))

    # Drifted stub alone fails.
    _make_abi_repo(tmp_path)
    _write(
        tmp_path / 'src/tm1/cpp_interface/_tm1_result.pyi',
        'INTERFACE_VERSION: int = 3\nA1_INTERFACE_VERSION: int = 9\n',
    )
    assert any('_tm1_result.pyi' in msg for msg in check_abi_parity(tmp_path))

    # Wrong capability attr or NB_MODULE mismatch in C++ fails.
    _make_abi_repo(tmp_path)
    _write(
        tmp_path / 'native/bindings/geometry_module.cpp',
        'void bind_geometry(nb::module_& module) {\n'
        '  module.attr("A1_INTERFACE_VERSION") = 1;\n'
        '  module.attr("INTERFACE_VERSION") = 5;\n'
        '}\nNB_MODULE(_tm1_wrong, module) {}\n',
    )
    cpp_issues = check_abi_parity(tmp_path)
    assert any('NB_MODULE(_tm1_geometry' in msg for msg in cpp_issues)
    assert any('geometry_module.cpp' in msg and 'ABI attributes' in msg for msg in cpp_issues)


def test_markdown_links_validates_tracked_paths_and_ignores_code_and_external(tmp_path):
    _write(tmp_path / 'README.md', '# Root\n')
    _write(tmp_path / 'docs/guide with space.md', '# Guide\n')
    _write(tmp_path / 'docs/img.png', 'png')
    _write(tmp_path / 'examples/case.json', '{}')
    _write(tmp_path / '.cache/local.md', 'untracked')
    _write(
        tmp_path / 'docs/ok.md',
        '# OK\n\n'
        '[root](../README.md#top)\n'
        '[abs](/README.md)\n'
        '[dir](../examples/)\n'
        '[here](.)\n'
        '[encoded](guide%20with%20space.md)\n'
        '[ref][r1]\n'
        '![pic](img.png)\n'
        '[ext](https://example.invalid/x#L45)\n'
        '[proto](//example.invalid/a)\n'
        '[frag](#local)\n'
        'Inline `[fake](missing_inline.md)` and <lab> tag.\n\n'
        '| Col |\n| --- |\n| [tbl](../README.md) |\n\n'
        '```markdown\n[fenced](missing_fenced.md)\n```\n\n'
        '[r1]: ../README.md\n',
    )
    tracked = {'README.md', 'docs/guide with space.md', 'docs/img.png', 'docs/ok.md', 'examples/case.json'}
    assert check_markdown_links(tmp_path, tracked_files=tracked) == []

    _write(
        tmp_path / 'docs/bad.md',
        '[missing](../gone.md)\n'
        '[escape](../../outside.txt)\n'
        '[case](../readme.md)\n'
        '[untracked](../.cache/local.md)\n'
        '![badimg](missing.png)\n'
        '[file_as_dir](../README.md/)\n'
        '[backslash](..\\README.md)\n',
    )
    bad_issues = check_markdown_links(tmp_path, tracked_files=tracked | {'docs/bad.md'})
    assert any('gone.md' in msg for msg in bad_issues)
    assert any('escapes repository root' in msg for msg in bad_issues)
    assert any('readme.md' in msg for msg in bad_issues)
    assert any('.cache/local.md' in msg for msg in bad_issues)
    assert any('missing.png' in msg for msg in bad_issues)
    assert any('README.md/' in msg for msg in bad_issues)
    assert any('POSIX slashes' in msg for msg in bad_issues)


def test_manifest_paths_checks_daily_list_and_notices(tmp_path):
    _write(
        tmp_path / 'tests/python/ci_daily.txt',
        '# comment\n'
        'tests/python/core\n'
        'tests/python/worker/test_jobs.py::test_ok\n',
    )
    _write(
        tmp_path / 'engineering/native_build/notice-files.tsv',
        'native/geometry/README.md\tgeometry/README.md\n'
        'engineering/native_build/licenses/numpy.txt\tlicenses/numpy.txt\n',
    )
    tracked = {
        'tests/python/core/test_a.py',
        'tests/python/worker/test_jobs.py',
        'native/geometry/README.md',
        'engineering/native_build/licenses/numpy.txt',
    }
    assert check_manifest_paths(tmp_path, tracked_files=tracked) == []

    _write(
        tmp_path / 'tests/python/ci_daily.txt',
        'tests/python/core::test_bad_dir_selector\n'
        'tests/python/missing_dir\n',
    )
    _write(
        tmp_path / 'engineering/native_build/notice-files.tsv',
        'native/missing.md\ta/README.md\n'
        'native/geometry/README.md\ta/README.md\n'
        'malformed_single_col\n',
    )
    issues = check_manifest_paths(tmp_path, tracked_files=tracked)
    assert any('tests/python/core' in msg and 'not a tracked file' in msg for msg in issues)
    assert any('missing_dir' in msg for msg in issues)
    assert any('native/missing.md' in msg for msg in issues)
    assert any('duplicate notice destination' in msg for msg in issues)
    assert any('two non-empty tab-separated columns' in msg for msg in issues)


def test_check_junit_runs_without_markdown_it(tmp_path):
    xml = tmp_path / 'ok.xml'
    xml.write_text('<testsuite tests="5" failures="0" errors="0" skipped="0"/>', encoding='utf-8')
    script = (
        'import sys\n'
        'class _Block:\n'
        '    def find_spec(self, fullname, path, target=None):\n'
        '        if fullname.split(".")[0] == "markdown_it":\n'
        '            raise ModuleNotFoundError("blocked")\n'
        '        return None\n'
        'sys.meta_path.insert(0, _Block())\n'
        'from engineering.scripts.ci_classify import main\n'
        f'raise SystemExit(main(["check-junit", {str(xml)!r}, "--min-tests", "5"]))\n'
    )
    proc = subprocess.run([sys.executable, '-X', 'utf8', '-B', '-c', script], capture_output=True, text=True, check=False)
    assert proc.returncode == 0, proc.stderr
    assert 'JUnit OK: 5 passed' in proc.stdout


def test_shared_notebook_contract_routes_to_worker_and_packaging():
    for name in ('bridge.py', 'policy.json', 'build.py', 'probes.py', 'exe_trust.py'):
        flags = classify_paths(['src/tm1/applications/ntop/' + name])
        assert flags['backend'] and flags['worker_extra'] and flags['rust']
    assert classify_paths(['engineering/scripts/generate_ntop_remote.py'])['backend']
    assert classify_paths(['desktop/tests/verify_kit.py'])['rust']


def test_worker_protocol_react_files_route_to_integration_while_ui_only_skips():
    for path in (
        'desktop/frontend/bridge.ts',
        'desktop/frontend/study/api.ts',
        'desktop/frontend/study/projection.ts',
        'desktop/frontend/study/NtopBuild.tsx',
        'desktop/frontend/study/GeometryQuality.tsx',
    ):
        flags = classify_paths([path])
        assert flags == {
            'backend': True,
            'worker_extra': False,
            'frontend': True,
            'rust': True,
            'linux_postprocess': False,
            'integration': True,
        }, path

    for ui_only in (
        'desktop/frontend/styles/tokens.css',
        'desktop/frontend/study/StudyWorkspace.tsx',
        'desktop/tests/charts.test.mjs',
    ):
        flags = classify_paths([ui_only])
        assert flags == {
            'backend': False,
            'worker_extra': False,
            'frontend': True,
            'rust': False,
            'linux_postprocess': False,
            'integration': False,
        }, ui_only


def test_ci_workflows_guard_desktop_integration_and_pwsh_errors():
    import yaml

    repo_root = Path(__file__).resolve().parents[3]
    desktop_wf = yaml.safe_load((repo_root / '.github/workflows/desktop.yml').read_text(encoding='utf-8'))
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

    native_wf = yaml.safe_load((repo_root / '.github/workflows/native.yml').read_text(encoding='utf-8'))
    for job_name in ('windows-slow', 'windows-py312-compat', 'windows-bo'):
        pwsh_steps = [s for s in native_wf['jobs'][job_name]['steps'] if s.get('shell') == 'pwsh']
        assert pwsh_steps, job_name
        for step in pwsh_steps:
            assert "$ErrorActionPreference = 'Stop'" in step['run'], (job_name, step.get('name'))
            assert '$PSNativeCommandUseErrorActionPreference = $true' in step['run'], (job_name, step.get('name'))
