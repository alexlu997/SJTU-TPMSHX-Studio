"""Unit tests for native dependency locking, single-component solver publish, and strict verification."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
import subprocess
import sys

import pytest

from engineering.scripts import build_native_dependencies as bnd

REPO_ROOT = Path(__file__).resolve().parents[3]
COMMIT_A = "a" * 40
COMMIT_B = "b" * 40


def _write_published_pair(
    directory: Path,
    component: str,
    *,
    host: str = "windows-x64",
    commit: str = COMMIT_A,
    changes: object = (),
    payload: bytes | None = None,
    record_override: dict | None = None,
    raw_record_text: str | None = None,
    omit_record: bool = False,
) -> tuple[Path, Path]:
    img = directory / bnd.image_name(host, component)
    data = payload if payload is not None else f"binary-{component}".encode("utf-8")
    img.write_bytes(data)
    meta_name = dict(bnd.PUBLISHED_LIBRARIES)[component]
    meta = directory / meta_name
    if omit_record:
        return img, meta
    if raw_record_text is not None:
        meta.write_text(raw_record_text, encoding="utf-8")
        return img, meta
    record: dict[str, object] = {
        "component": component,
        "platform": host,
        "source_commit": commit,
        "source_changes": list(changes) if isinstance(changes, tuple) else changes,
        "sha256": hashlib.sha256(data).hexdigest(),
        "target_library": str(img),
    }
    if record_override:
        record.update(record_override)
    meta.write_text(json.dumps(record, indent=2) + "\n", encoding="utf-8")
    return img, meta


def test_superlu_download_sha256_verification(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    patch_bytes = b"diff --git a/SRC/dpivotL.c b/SRC/dpivotL.c\n"
    readme_bytes = b"SciPy SuperLU patch notes\n"
    patch_sha = hashlib.sha256(patch_bytes).hexdigest()
    readme_sha = hashlib.sha256(readme_bytes).hexdigest()
    fake_lock = {
        "sources": {
            "superlu": {
                **bnd.LOCK["sources"]["superlu"],
                "scipy-patch-sha256": patch_sha,
                "scipy-readme-sha256": readme_sha,
            }
        }
    }
    monkeypatch.setattr(bnd, "LOCK", fake_lock)

    # Missing both files fails clearly.
    with pytest.raises(RuntimeError, match="Missing locked SciPy SuperLU patch"):
        bnd.verify_superlu_downloads(tmp_path)

    patch_path = bnd.scipy_patch(tmp_path)
    readme_path = bnd.scipy_readme(tmp_path)
    patch_path.parent.mkdir(parents=True, exist_ok=True)
    patch_path.write_bytes(patch_bytes)

    # Missing README fails.
    with pytest.raises(RuntimeError, match="Missing locked SciPy SuperLU README"):
        bnd.verify_superlu_downloads(tmp_path)

    readme_path.write_bytes(readme_bytes)
    assert bnd.verify_superlu_downloads(tmp_path) == (patch_path, readme_path)

    # Tampered README fails with expected/actual SHA-256.
    readme_path.write_bytes(readme_bytes + b"tampered")
    with pytest.raises(RuntimeError, match=f"expected {readme_sha}"):
        bnd.verify_superlu_downloads(tmp_path)
    readme_path.write_bytes(readme_bytes)

    # Tampered patch fails even before apply_lu_patch checks the checkout.
    patch_path.write_bytes(patch_bytes + b"tampered")
    with pytest.raises(RuntimeError, match=f"expected {patch_sha}"):
        bnd.apply_lu_patch(tmp_path)


def test_lock_file_superlu_metadata_and_source_list() -> None:
    superlu = bnd.LOCK["sources"]["superlu"]
    assert (REPO_ROOT / superlu["source-list"]).is_file()
    assert len(superlu["scipy-patch-sha256"]) == 64
    assert len(superlu["scipy-readme-sha256"]) == 64


def test_verify_published_legacy_warning_vs_strict_and_expect_commit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(bnd, "verify_model_exports", lambda *args, **kwargs: None)
    log = tmp_path / "verify.log"

    # Legacy mode warns on missing/dirty metadata but passes when exports pass.
    _write_published_pair(tmp_path, "solver", omit_record=True)
    bnd.verify_published(tmp_path, "windows-x64", "solver", log, strict=False)
    with pytest.raises(RuntimeError, match="solver"):
        bnd.verify_published(tmp_path, "windows-x64", "solver", log, strict=True)

    # Valid clean record passes strict and matching expect_commit.
    _write_published_pair(tmp_path, "solver", commit=COMMIT_A)
    bnd.verify_published(tmp_path, "windows-x64", "solver", log, strict=True)
    bnd.verify_published(tmp_path, "windows-x64", "solver", log, expect_commit=COMMIT_A)

    # Mismatched expect_commit fails.
    with pytest.raises(RuntimeError, match="solver"):
        bnd.verify_published(tmp_path, "windows-x64", "solver", log, expect_commit=COMMIT_B)

    # Bad expect_commit format raises ValueError immediately.
    with pytest.raises(ValueError, match="40-character"):
        bnd.verify_published(tmp_path, "windows-x64", "solver", log, expect_commit="short")

    # Dirty source_changes fails strict.
    _write_published_pair(tmp_path, "solver", changes=[" M native/solver/flow/simple_3d.cpp"])
    with pytest.raises(RuntimeError, match="solver"):
        bnd.verify_published(tmp_path, "windows-x64", "solver", log, strict=True)

    # Non-list / null source_changes fails strict.
    _write_published_pair(tmp_path, "solver", changes=None)
    with pytest.raises(RuntimeError, match="solver"):
        bnd.verify_published(tmp_path, "windows-x64", "solver", log, strict=True)

    # Tampered binary SHA-256 fails strict.
    img, _ = _write_published_pair(tmp_path, "solver", commit=COMMIT_A)
    img.write_bytes(b"corrupted-binary")
    with pytest.raises(RuntimeError, match="solver"):
        bnd.verify_published(tmp_path, "windows-x64", "solver", log, strict=True)

    # Duplicate JSON key fails strict.
    raw_dup = (
        '{"component":"solver","component":"solver","platform":"windows-x64",'
        f'"source_commit":"{COMMIT_A}","source_changes":[],"sha256":"'
        + hashlib.sha256(b"x").hexdigest()
        + '"}'
    )
    _write_published_pair(tmp_path, "solver", payload=b"x", raw_record_text=raw_dup)
    with pytest.raises(RuntimeError, match="solver"):
        bnd.verify_published(tmp_path, "windows-x64", "solver", log, strict=True)

    # Wrong platform or component fails strict.
    _write_published_pair(tmp_path, "solver", record_override={"platform": "linux-x86_64"})
    with pytest.raises(RuntimeError, match="solver"):
        bnd.verify_published(tmp_path, "windows-x64", "solver", log, strict=True)
    _write_published_pair(tmp_path, "solver", record_override={"component": "geometry"})
    with pytest.raises(RuntimeError, match="solver"):
        bnd.verify_published(tmp_path, "windows-x64", "solver", log, strict=True)

    # Mixed commits across all 4 components pass strict, fail single expect_commit.
    _write_published_pair(tmp_path, "solver", commit=COMMIT_B)
    for other in ("geometry", "preparation", "result"):
        _write_published_pair(tmp_path, other, commit=COMMIT_A)
    bnd.verify_published(tmp_path, "windows-x64", "all", log, strict=True)
    with pytest.raises(RuntimeError, match="geometry"):
        bnd.verify_published(tmp_path, "windows-x64", "all", log, expect_commit=COMMIT_B)


def test_publish_component_solver_rotates_only_solver_and_preserves_others(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_root = tmp_path / "repo"
    cache = fake_root / ".cache/native-deps"
    host = "windows-x64"
    dest = fake_root / "native/lib" / host
    dest.mkdir(parents=True)
    (fake_root / ".git").mkdir()

    # Seed all 4 existing published files.
    untouched = {}
    for comp in ("solver", "geometry", "preparation", "result"):
        img, meta = _write_published_pair(dest, comp, commit=COMMIT_A, payload=f"old-{comp}".encode())
        if comp != "solver":
            untouched[img] = img.read_bytes()
            untouched[meta] = meta.read_bytes()

    # Seed staged solver build output under pilot-windows-x64.
    pilot_dir = cache / "build" / f"pilot-{host}"
    pilot_dir.mkdir(parents=True)
    new_solver_bytes = b"new-solver-image-bytes"
    (pilot_dir / bnd.image_name(host, "solver")).write_bytes(new_solver_bytes)

    calls: list[tuple[str, str]] = []
    monkeypatch.setattr(bnd, "ROOT", fake_root)
    monkeypatch.setattr(bnd, "build", lambda c, h, py, lk, comp: calls.append(("build", comp)))
    monkeypatch.setattr(bnd, "verify", lambda c, h, comp: calls.append(("verify", comp)))
    monkeypatch.setattr(bnd, "coolprop_build_record", lambda c, h, role: {"role": role})
    monkeypatch.setattr(bnd, "extension_build_record", lambda c, h, kind: {"kind": kind})

    def fake_run(cmd, log, **kwargs):
        if cmd[:2] == ["git", "rev-parse"]:
            return COMMIT_B + "\n"
        if cmd[:2] == ["git", "status"]:
            return ""
        raise AssertionError(f"Unexpected command: {cmd}")

    monkeypatch.setattr(bnd, "run", fake_run)

    published = bnd.publish(cache, host, Path(sys.executable), fake_root / "base.txt", component="solver")
    assert calls == [("build", "solver"), ("verify", "solver")]
    assert published == dest / bnd.image_name(host, "solver")
    assert published.read_bytes() == new_solver_bytes

    solver_meta = json.loads((dest / "build.json").read_text(encoding="utf-8"))
    assert solver_meta["component"] == "solver"
    assert solver_meta["source_commit"] == COMMIT_B
    assert solver_meta["source_changes"] == []
    assert solver_meta["sha256"] == hashlib.sha256(new_solver_bytes).hexdigest()

    # All 6 files for geometry/preparation/result must be untouched byte-for-byte.
    for path, before_bytes in untouched.items():
        assert path.read_bytes() == before_bytes


def test_publish_component_solver_rolls_back_on_rotation_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_root = tmp_path / "repo"
    cache = fake_root / ".cache/native-deps"
    host = "windows-x64"
    dest = fake_root / "native/lib" / host
    dest.mkdir(parents=True)
    (fake_root / ".git").mkdir()

    snapshot = {}
    for comp in ("solver", "geometry", "preparation", "result"):
        img, meta = _write_published_pair(dest, comp, commit=COMMIT_A, payload=f"old-{comp}".encode())
        snapshot[img] = img.read_bytes()
        snapshot[meta] = meta.read_bytes()

    pilot_dir = cache / "build" / f"pilot-{host}"
    pilot_dir.mkdir(parents=True)
    (pilot_dir / bnd.image_name(host, "solver")).write_bytes(b"new-solver")

    monkeypatch.setattr(bnd, "ROOT", fake_root)
    monkeypatch.setattr(bnd, "build", lambda *args: None)
    monkeypatch.setattr(bnd, "verify", lambda *args: None)
    monkeypatch.setattr(bnd, "coolprop_build_record", lambda c, h, role: {"role": role})
    monkeypatch.setattr(bnd, "extension_build_record", lambda c, h, kind: {"kind": kind})
    monkeypatch.setattr(
        bnd, "run",
        lambda cmd, log, **kwargs: (COMMIT_B + "\n") if cmd[:2] == ["git", "rev-parse"] else "",
    )

    real_replace = Path.replace
    fail_once = {"done": False}

    def flaky_replace(self: Path, target: Path) -> Path:
        if target.name == "build.json" and not fail_once["done"]:
            fail_once["done"] = True
            raise OSError("injected metadata replace failure")
        return real_replace(self, target)

    monkeypatch.setattr(Path, "replace", flaky_replace)
    with pytest.raises(OSError, match="injected metadata replace failure"):
        bnd.publish(cache, host, Path(sys.executable), fake_root / "base.txt", component="solver")

    for path, before_bytes in snapshot.items():
        assert path.read_bytes() == before_bytes


def test_cli_rejects_misplaced_strict_and_invalid_expect_commit() -> None:
    script = str(REPO_ROOT / "engineering/scripts/build_native_dependencies.py")
    bad_strict = subprocess.run(
        [sys.executable, "-X", "utf8", "-B", script, "verify", "--strict"],
        capture_output=True, text=True, check=False,
    )
    assert bad_strict.returncode == 2
    assert "--strict" in bad_strict.stderr

    bad_commit = subprocess.run(
        [sys.executable, "-X", "utf8", "-B", script, "verify-published", "--expect-commit", "xyz"],
        capture_output=True, text=True, check=False,
    )
    assert bad_commit.returncode == 2
    assert "40-character" in bad_commit.stderr

    bad_comp = subprocess.run(
        [sys.executable, "-X", "utf8", "-B", script, "verify-published", "--component", "pilot"],
        capture_output=True, text=True, check=False,
    )
    assert bad_comp.returncode == 2
    assert "solver" in bad_comp.stderr
