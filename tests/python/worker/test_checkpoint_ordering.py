"""Verify ordering identity and active Model-H solver checkpoints."""
from contextlib import closing
import os

import pytest

from tm1.compute import compute
from tm1.cpp_interface import full_3d_stage as stage
from tm1.run_control.module_ports import RunControl
from .test_3d_exact_heos_resume import _compare_capture
from .test_m02_contracts import _shanghai_config


@pytest.mark.parametrize('threads', [1, 8, 16])
def test_ordering_and_model_h(monkeypatch, threads):
    init = stage.StageDriver.__init__
    reference = []
    original = stage.copy_result

    def install(driver, *args, **kwargs):
        init(driver, *args, **kwargs)
        typ = driver.run_type

        def replay(*params):
            snapshots = {}
            with closing(typ(*params)) as direct:
                while direct.phase not in (3, 4, 5):
                    before = direct.phase
                    after = direct.advance()
                    if before == after == 6 and after not in snapshots:
                        snapshots[after] = direct.snapshot()
                reference.append(direct.take_result(False))
            with closing(typ(*params)) as paired:
                paired.drive()
                _compare_capture(reference[0], paired.take_result(False))
            assert 6 in snapshots
            first = snapshots[6]
            key = 'control.simple.ordering'
            assert int(first[key][0]) == int(threads > 1)
            other = 8 if threads == 1 else 1
            with closing(typ(*params[:4], other, *params[5:-1], first)) as moved:
                assert int(moved.snapshot()[key][0]) == int(threads > 1)
            options = dict(params[1], parallel_threshold=200000 if threads > 1 else 1)
            with pytest.raises(driver.module.VolumeError):
                typ(params[0], options, *params[2:-1], first)
            broken = dict(first)
            broken[key] = first[key] + 2
            with pytest.raises(driver.module.VolumeError):
                typ(*params[:-1], broken)
            run = typ(*params[:-1], first)
            boundaries = {1, 7, 8, 9, 10}
            try:
                while boundaries and run.phase not in (3, 4, 5):
                    before = run.phase
                    after = run.advance()
                    if after in boundaries and (before == after or after == 1):
                        saved = run.snapshot()
                        run.close()
                        run = typ(*params[:-1], saved)
                        boundaries.remove(after)
                assert not boundaries
                return run
            except BaseException:
                run.close()
                raise

        driver.run_type = replay

    def compare(raw, *args, **kwargs):
        _compare_capture(reference[0], raw)
        return original(raw, *args, **kwargs)

    monkeypatch.setattr(stage.StageDriver, '__init__', install)
    monkeypatch.setattr(stage, 'copy_result', compare)
    ctrl = RunControl(cpu_threads=threads, native_library=os.getenv('TPMSHX_NATIVE_SOLVER_EXTENSION'))
    case = _shanghai_config(is_3d=True)
    case.solver.Nx, case.solver.Ny, case.solver.Nz = 53, 24, 24
    if threads == 16:
        case.solver.Nx, case.solver.Ny, case.solver.Nz = 64, 32, 32
    compute(case, control=ctrl)
    assert len(reference) == 1
