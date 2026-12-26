"""Use the published solver selected for this linked worktree."""

import os
from pathlib import Path

import pytest


@pytest.fixture(autouse=True)
def published_solver(monkeypatch):
    from tm1.run_control import module_ports

    library = os.environ.get("TPMSHX_NATIVE_SOLVER_EXTENSION")
    if library and os.name == "nt":
        selected = Path(library).resolve(strict=True)
        if selected.parts[-2:] == ("windows-x64", "_tm1_solver.pyd"):
            monkeypatch.setattr(
                module_ports, "PUBLISHED_LIBRARY_DIR", selected.parents[1]
            )
