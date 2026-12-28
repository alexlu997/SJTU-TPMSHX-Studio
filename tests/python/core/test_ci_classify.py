"""Unit tests for fast CI path classification and JUnit zero-skip verification."""
from __future__ import annotations

from pathlib import Path

import pytest

from engineering.scripts.ci_classify import check_test_hygiene, classify_paths, verify_junit


def test_docs_only_triggers_no_heavy_lanes():
    flags = classify_paths(['README.md', 'docs/verification.md', 'AGENTS.md', 'desktop/README.md'])
    assert flags == {
        'backend': False,
        'worker_extra': False,
        'frontend': False,
        'rust': False,
        'linux_postprocess': False,
    }


def test_frontend_only_skips_backend_and_rust():
    flags = classify_paths(['desktop/frontend/report/Compare.tsx', 'desktop/tests/charts.test.mjs'])
    assert flags == {
        'backend': False,
        'worker_extra': False,
        'frontend': True,
        'rust': False,
        'linux_postprocess': False,
    }


def test_rust_change_runs_rust_without_python_backend():
    flags = classify_paths(['desktop/src-tauri/src/harness/export.rs'])
    assert flags == {
        'backend': False,
        'worker_extra': False,
        'frontend': False,
        'rust': True,
        'linux_postprocess': False,
    }


def test_solver_change_runs_backend_and_linux_without_worker_extra_or_desktop():
    flags = classify_paths(['native/solver/drivers/full_2d.cpp', 'tests/cpp/result_stage_smoke.cpp'])
    assert flags == {
        'backend': True,
        'worker_extra': False,
        'frontend': False,
        'rust': False,
        'linux_postprocess': True,
    }


def test_worker_change_enables_worker_extra_and_rust_contract():
    flags = classify_paths(['src/tm1/applications/worker/study_store.py'])
    assert flags == {
        'backend': True,
        'worker_extra': True,
        'frontend': False,
        'rust': True,
        'linux_postprocess': True,
    }


def test_shared_model_parameters_triggers_backend_linux_and_frontend():
    flags = classify_paths(['src/tm1/model_configs/model_parameters_v1.json'])
    assert flags['backend'] is True
    assert flags['linux_postprocess'] is True
    assert flags['frontend'] is True
    assert flags['rust'] is False


def test_missing_base_or_unknown_path_fails_closed_to_all_lanes():
    for paths in (None, ['new_top_level_module/file.py']):
        flags = classify_paths(paths)
        assert flags['backend'] is True
        assert flags['linux_postprocess'] is True
        assert flags['frontend'] is True
        assert flags['rust'] is True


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


def test_check_test_hygiene_passes_on_repository_tests():
    repo_tests = Path(__file__).resolve().parents[1]
    assert check_test_hygiene(repo_tests) == []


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
