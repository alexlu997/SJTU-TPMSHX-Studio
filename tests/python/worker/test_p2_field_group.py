from __future__ import annotations

import os
from pathlib import Path
import struct

import numpy as np
import pytest

from tm1.applications.protocol.framing import ProtocolError
from tm1.applications.worker.field_exchange import (
    FIELD_BLOCK_CAP_BYTES,
    FORMAT as BLOCK_FORMAT,
    GROUP_FORMAT,
    FieldExchange,
)
from tm1.data_types.field_result import FieldResult
from tm1.data_types.metric_spec import MetricSpec
from tm1.data_types.performance_result import MetricValue, PerformanceResult
from tm1.file_io.hdf5_data import write_record
from tm1.file_io.metrics_io import save_metrics
from tm1.file_io.result_io import load_result_field, save_result

from .client import HELLO, worker
from .test_m02_contracts import _shanghai_config


def _save_multifield_pair(
    tmp_path: Path,
    *,
    dim: int = 2,
    result_id: str = 'r1',
    metrics_source_id: str = 'r1',
    mutate_field: dict[str, np.ndarray] | None = None,
    mutate_meta: dict[str, dict] | None = None,
    drop_fields: tuple[str, ...] = (),
    raw_write: bool = False,
) -> tuple[Path, Path, dict[str, np.ndarray]]:
    dx = np.array([0.01, 0.025], dtype=np.float64)
    dy = np.array([0.015, 0.02, 0.01], dtype=np.float64)
    if dim == 2:
        axes = ('x', 'y')
        shape = (2, 3)
        grid = {
            'dimension': 2, 'length_unit': 'm', 'axis_order': axes,
            'dx': dx, 'dy': dy,
            'x_edges': np.r_[0.0, np.cumsum(dx)],
            'y_edges': np.r_[0.0, np.cumsum(dy)],
        }
        ta = np.linspace(380.0, 410.0, 6, dtype=np.float64).reshape(shape)
        tb = np.linspace(300.0, 325.0, 6, dtype=np.float64).reshape(shape)
        ts = 0.5 * (ta + tb)
        pa = np.linspace(190000.0, 175000.0, 6, dtype=np.float64).reshape(shape)
        pb = np.linspace(102000.0, 101100.0, 6, dtype=np.float64).reshape(shape)
        uca = np.array([[12.0, -3.5, 4.0], [8.5, 0.0, -6.0]], dtype=np.float64)
        vca = np.array([[5.0, 1.25, -3.0], [-2.5, 0.0, 8.0]], dtype=np.float64)
        ucb = np.array([[-0.2, 0.1, 0.3], [0.0, -0.4, 0.5]], dtype=np.float64)
        vcb = np.array([[0.15, -0.25, 0.4], [0.0, 0.3, -1.2]], dtype=np.float64)
        fields: dict[str, np.ndarray] = {
            'Ta': ta, 'Tb': tb, 'Ts': ts,
            'P_report_A': pa, 'P_report_B': pb,
            'ucA': uca, 'vcA': vca, 'ucB': ucb, 'vcB': vcb,
        }
    else:
        dz = np.array([0.008, 0.012], dtype=np.float64)
        axes = ('x', 'y', 'z')
        shape = (2, 3, 2)
        grid = {
            'dimension': 3, 'length_unit': 'm', 'axis_order': axes,
            'dx': dx, 'dy': dy, 'dz': dz,
            'x_edges': np.r_[0.0, np.cumsum(dx)],
            'y_edges': np.r_[0.0, np.cumsum(dy)],
            'z_edges': np.r_[0.0, np.cumsum(dz)],
        }
        ta = np.linspace(380.0, 415.0, 12, dtype=np.float64).reshape(shape)
        tb = np.linspace(300.0, 320.0, 12, dtype=np.float64).reshape(shape)
        ts = 0.5 * (ta + tb)
        pa = np.linspace(192000.0, 168000.0, 12, dtype=np.float64).reshape(shape)
        pb = np.linspace(102000.0, 101200.0, 12, dtype=np.float64).reshape(shape)
        uca = np.linspace(15.0, 22.0, 12, dtype=np.float64).reshape(shape)
        vca = np.linspace(-2.0, 3.0, 12, dtype=np.float64).reshape(shape)
        wca = np.linspace(-1.5, 1.5, 12, dtype=np.float64).reshape(shape)
        ucb = np.linspace(-0.1, 0.2, 12, dtype=np.float64).reshape(shape)
        vcb = np.linspace(-0.15, 0.05, 12, dtype=np.float64).reshape(shape)
        wcb = np.linspace(-0.08, 0.09, 12, dtype=np.float64).reshape(shape)
        vmag_a = np.sqrt(uca * uca + vca * vca + wca * wca)
        vmag_b = np.sqrt(ucb * ucb + vcb * vcb + wcb * wcb)
        fields = {
            'Ta': ta, 'Tb': tb, 'Ts': ts,
            'P_report_A': pa, 'P_report_B': pb,
            'ucA': uca, 'vcA': vca, 'wcA': wca, 'vmag_A': vmag_a,
            'ucB': ucb, 'vcB': vcb, 'wcB': wcb, 'vmag_B': vmag_b,
        }

    for k in drop_fields:
        fields.pop(k, None)
    if mutate_field:
        fields.update(mutate_field)

    def _unit(name: str) -> str:
        if name in ('Ta', 'Tb', 'Ts'):
            return 'K'
        if name.startswith('P_'):
            return 'Pa'
        return 'm/s'

    field_meta = {
        name: {'unit': _unit(name), 'axes': axes, 'location': 'cell', 'state': 'final'}
        for name in fields
    }
    if mutate_meta:
        for name, patch in mutate_meta.items():
            if name in field_meta:
                field_meta[name] = {**field_meta[name], **patch}

    res = FieldResult(
        result_id=result_id, case_id='c1', backend_id='native', backend_version='example',
        grid=grid, fields=fields, field_metadata=field_meta,
        run_status={'converged': True, 'execution': 'completed'},
    )
    perf = PerformanceResult(
        result_id='m1', source_result_id=metrics_source_id,
        metrics={'Q': MetricValue(10.0, MetricSpec('Q', 'W/m' if dim == 2 else 'W', 'available'))},
    )
    tmp_path.mkdir(parents=True, exist_ok=True)
    res_path, met_path = tmp_path / 'results.h5', tmp_path / 'metrics.json'
    if raw_write:
        write_record(res_path, res, 'FieldResult')
    else:
        save_result(res, res_path)
    save_metrics(perf, met_path)
    return res_path, met_path, fields


def _snapshot(res_path: Path, met_path: Path, *, job_id: str = 'j1', route: str = 'run.full', state: str = 'completed'):
    return {
        'job_id': job_id,
        'route': route,
        'state': state,
        'outputs': {'result': str(res_path), 'metrics': str(met_path)},
    }


def _read_arrays(exchange: FieldExchange, desc: dict) -> tuple[dict[str, np.ndarray], dict[str, np.ndarray]]:
    assert exchange.session_dir is not None
    raw = (exchange.session_dir / f"{desc['resource_id']}.bin").read_bytes()
    assert len(raw) == desc['byte_length']
    edges: dict[str, np.ndarray] = {}
    fields: dict[str, np.ndarray] = {}
    cursor = 0
    for rec in desc['edges']:
        assert rec['offset_bytes'] == cursor
        count = int(np.prod(rec['shape']))
        nbytes = count * 8
        edges[rec['axis']] = np.frombuffer(raw[cursor:cursor + nbytes], dtype='<f8').copy()
        cursor += nbytes
    for rec in desc['fields']:
        assert rec['offset_bytes'] == cursor
        assert rec['association'] == 'cell-centered'
        count = int(np.prod(rec['shape']))
        nbytes = count * 8
        arr = np.frombuffer(raw[cursor:cursor + nbytes], dtype='<f8').reshape(rec['shape']).copy()
        fields[rec['name']] = arr
        cursor += nbytes
    assert cursor == len(raw)
    return edges, fields


@pytest.mark.parametrize('dim', [2, 3])
def test_field_group_roundtrip_and_edge_identity(tmp_path: Path, dim: int):
    res_path, met_path, expected = _save_multifield_pair(tmp_path, dim=dim)
    snap = _snapshot(res_path, met_path)
    exchange = FieldExchange(tmp_path / 'exchange')
    try:
        desc0 = exchange.export_job(snap)
        assert desc0['format'] == BLOCK_FORMAT
        edges0, _ = _read_arrays(exchange, desc0)
        assert exchange.release(desc0['resource_id']) == {'released': True}

        # Pressure group
        dp = exchange.export_group(snap, expected_result_id='r1', group='pressure')
        assert dp['format'] == GROUP_FORMAT
        assert dp['group'] == 'pressure' and dp['side'] is None
        assert [(f['name'], f['unit'], f['component'], f['provenance']) for f in dp['fields']] == [
            ('P_report_A', 'Pa', None, 'stored'),
            ('P_report_B', 'Pa', None, 'stored'),
        ]
        ep, fp = _read_arrays(exchange, dp)
        for ax, arr in edges0.items():
            np.testing.assert_array_equal(ep[ax], arr)
        np.testing.assert_array_equal(fp['P_report_A'], expected['P_report_A'])
        np.testing.assert_array_equal(fp['P_report_B'], expected['P_report_B'])
        assert exchange.release(dp['resource_id']) == {'released': True}

        # Speed group
        ds = exchange.export_group(snap, expected_result_id='r1', group='speed')
        expected_prov = 'derived_2d_hypot' if dim == 2 else 'stored_3d'
        assert ds['group'] == 'speed' and ds['side'] is None
        assert [(f['name'], f['unit'], f['component'], f['provenance']) for f in ds['fields']] == [
            ('vmag_A', 'm/s', None, expected_prov),
            ('vmag_B', 'm/s', None, expected_prov),
        ]
        es, fs = _read_arrays(exchange, ds)
        for ax, arr in edges0.items():
            np.testing.assert_array_equal(es[ax], arr)
        if dim == 2:
            np.testing.assert_array_equal(fs['vmag_A'], np.hypot(expected['ucA'], expected['vcA']))
            np.testing.assert_array_equal(fs['vmag_B'], np.hypot(expected['ucB'], expected['vcB']))
        else:
            np.testing.assert_array_equal(fs['vmag_A'], expected['vmag_A'])
            np.testing.assert_array_equal(fs['vmag_B'], expected['vmag_B'])
        assert exchange.release(ds['resource_id']) == {'released': True}

        # Single-side velocity components
        for side in ('A', 'B'):
            dv = exchange.export_group(snap, expected_result_id='r1', group=f'velocity_{side}')
            assert dv['group'] == f'velocity_{side}' and dv['side'] == side
            want_comps = [('uc', 'x'), ('vc', 'y')] if dim == 2 else [('uc', 'x'), ('vc', 'y'), ('wc', 'z')]
            assert [(f['name'], f['unit'], f['component'], f['provenance']) for f in dv['fields']] == [
                (f'{prefix}{side}', 'm/s', comp, 'stored') for prefix, comp in want_comps
            ]
            ev, fv = _read_arrays(exchange, dv)
            for ax, arr in edges0.items():
                np.testing.assert_array_equal(ev[ax], arr)
            for prefix, _ in want_comps:
                np.testing.assert_array_equal(fv[f'{prefix}{side}'], expected[f'{prefix}{side}'])
            assert exchange.release(dv['resource_id']) == {'released': True}

        assert exchange._reserved_bytes == 0
    finally:
        exchange.close()


def test_3d_velocity_magnitude_disagreement_fails_without_leak(tmp_path: Path):
    res_path, met_path, fields = _save_multifield_pair(tmp_path, dim=3)
    bad_mag = fields['vmag_A'].copy()
    bad_mag[0, 0, 0] += 0.25
    res_bad, met_bad, _ = _save_multifield_pair(
        tmp_path / 'bad', dim=3, mutate_field={'vmag_A': bad_mag},
    )
    exchange = FieldExchange(tmp_path / 'exchange')
    try:
        with pytest.raises(ProtocolError) as exc_info:
            exchange.export_group(_snapshot(res_bad, met_bad), expected_result_id='r1', group='velocity_A')
        assert exc_info.value.data['code'] == 'result.invalid'
        assert exchange._reserved_bytes == 0
        assert not any(p.name.endswith('.bin') for p in exchange.session_dir.iterdir())
        # Side B remains valid.
        ok = exchange.export_group(_snapshot(res_bad, met_bad), expected_result_id='r1', group='velocity_B')
        assert exchange.release(ok['resource_id']) == {'released': True}
    finally:
        exchange.close()


def test_group_fault_matrix_and_quota(tmp_path: Path, monkeypatch):
    # Invalid group / empty expected_result_id
    res_path, met_path, fields = _save_multifield_pair(tmp_path, dim=3)
    snap = _snapshot(res_path, met_path)
    exchange = FieldExchange(tmp_path / 'exchange')
    try:
        with pytest.raises(ProtocolError) as e:
            exchange.export_group(snap, expected_result_id='', group='pressure')
        assert e.value.data['code'] == 'protocol.invalid_arguments'

        with pytest.raises(ProtocolError) as e:
            exchange.export_group(snap, expected_result_id='r1', group='temperature')
        assert e.value.data['code'] == 'protocol.invalid_arguments'

        with pytest.raises(ProtocolError) as e:
            exchange.export_group(snap, expected_result_id='wrong', group='pressure')
        assert e.value.data['code'] == 'result.identity_mismatch'

        with pytest.raises(ProtocolError) as e:
            exchange.export_group(_snapshot(res_path, met_path, state='running'), expected_result_id='r1', group='pressure')
        assert e.value.data['code'] == 'result.not_ready'

        # Negative stored speed rejected
        neg = fields['vmag_B'].copy()
        neg[0, 0, 0] = -1e-6
        res_neg, met_neg, _ = _save_multifield_pair(tmp_path / 'neg', dim=3, mutate_field={'vmag_B': neg})
        with pytest.raises(ProtocolError) as e:
            exchange.export_group(_snapshot(res_neg, met_neg), expected_result_id='r1', group='speed')
        assert e.value.data['code'] == 'result.invalid'

        # NaN in pressure rejected
        nan_p = fields['P_report_A'].copy()
        nan_p[0, 1, 0] = np.nan
        res_nan, met_nan, _ = _save_multifield_pair(tmp_path / 'nan', dim=3, mutate_field={'P_report_A': nan_p}, raw_write=True)
        with pytest.raises(ProtocolError) as e:
            exchange.export_group(_snapshot(res_nan, met_nan), expected_result_id='r1', group='pressure')
        assert e.value.data['code'] == 'result.invalid'

        # Missing required field rejected
        res_miss, met_miss, _ = _save_multifield_pair(tmp_path / 'miss', dim=2, drop_fields=('vcB',))
        with pytest.raises(ProtocolError) as e:
            exchange.export_group(_snapshot(res_miss, met_miss), expected_result_id='r1', group='speed')
        assert e.value.data['code'] == 'result.field_missing'

        # Wrong unit in metadata rejected
        res_unit, met_unit, _ = _save_multifield_pair(
            tmp_path / 'unit', dim=2, mutate_meta={'P_report_A': {'unit': 'kPa'}}, raw_write=True,
        )
        with pytest.raises(ProtocolError) as e:
            exchange.export_group(_snapshot(res_unit, met_unit), expected_result_id='r1', group='pressure')
        assert e.value.data['code'] == 'result.invalid'

        # Wrong association (location != 'cell') rejected
        res_loc, met_loc, _ = _save_multifield_pair(
            tmp_path / 'loc', dim=2, mutate_meta={'ucA': {'location': 'node'}}, raw_write=True,
        )
        with pytest.raises(ProtocolError) as e:
            exchange.export_group(_snapshot(res_loc, met_loc), expected_result_id='r1', group='velocity_A')
        assert e.value.data['code'] == 'result.invalid'

        assert exchange._reserved_bytes == 0
    finally:
        exchange.close()

    # Shared quota pool: /0 + /1 compete for the same cap and enforce pre-read reservation.
    small = FieldExchange(tmp_path / 'small', cap_bytes=360)
    try:
        with pytest.raises(ProtocolError) as e:
            small.export_job(snap)
        assert e.value.data['code'] == 'block.too_large'
        assert small._reserved_bytes == 0
    finally:
        small.close()

    # Exact shared session cap test: /0 = 368 B, pressure = 272 B -> total 640 B.
    shared = FieldExchange(tmp_path / 'shared', cap_bytes=500)
    try:
        d0 = shared.export_job(snap)
        assert d0['byte_length'] == 368
        with pytest.raises(ProtocolError) as e:
            shared.export_group(snap, expected_result_id='r1', group='pressure')
        assert e.value.data['code'] == 'block.busy'
        assert shared.release(d0['resource_id']) == {'released': True}
        dp = shared.export_group(snap, expected_result_id='r1', group='pressure')
        assert dp['byte_length'] == 272
        assert shared.release(dp['resource_id']) == {'released': True}
        assert shared._reserved_bytes == 0
    finally:
        shared.close()

    # Disabled exchange returns block.unavailable.
    disabled = FieldExchange('')
    with pytest.raises(ProtocolError) as e:
        disabled.export_group(snap, expected_result_id='r1', group='pressure')
    assert e.value.data['code'] == 'block.unavailable'


def test_skinny_2m_cap_math_and_preread_rejection(tmp_path: Path, monkeypatch):
    # Verify exact 2,000,000-cell worst-case bounds (2 scalars and 3 components both < 64 MiB),
    # and ensure oversized headers fail BEFORE load_result_field is ever called.
    edge_2d_skinny = (2_000_000 + 1) + (1 + 1)
    edge_3d_skinny = (2_000_000 + 1) + (1 + 1) + (1 + 1)
    assert 8 * (edge_2d_skinny + 2 * 2_000_000) == 48_000_024 < FIELD_BLOCK_CAP_BYTES
    assert 8 * (edge_3d_skinny + 2 * 2_000_000) == 48_000_040 < FIELD_BLOCK_CAP_BYTES
    assert 8 * (edge_3d_skinny + 3 * 2_000_000) == 64_000_040 < FIELD_BLOCK_CAP_BYTES

    import tm1.file_io.result_io as rio

    res_path, met_path, _ = _save_multifield_pair(tmp_path, dim=3)
    snap = _snapshot(res_path, met_path)
    exchange = FieldExchange(tmp_path / 'exchange', cap_bytes=200)
    calls = []

    def boom(*args, **kwargs):
        calls.append(args)
        raise AssertionError('read_validated_array must not run when reservation rejects size')

    monkeypatch.setattr(rio, 'read_validated_array', boom)
    try:
        with pytest.raises(ProtocolError) as e:
            exchange.export_group(snap, expected_result_id='r1', group='velocity_A')
        assert e.value.data['code'] == 'block.too_large'
        assert not calls
        assert exchange._reserved_bytes == 0
    finally:
        exchange.close()


def test_worker_rpc_field_group_2d_and_3d(tmp_path: Path):
    ex_root = tmp_path / 'exchange'
    env = {**os.environ, 'TM1_FIELD_EXCHANGE_ROOT': str(ex_root)}
    with worker(tmp_path / 'jobs', env=env) as client:
        hello = client.call('protocol.hello', HELLO)
        assert 'result.export_field_group' in hello['operations']
        token = hello['field_exchange_session']
        assert isinstance(token, str) and len(token) == 32
        session_dir = ex_root / token

        # Strict parameter rejection over JSON-RPC.
        bad_grp = client.response(client.send(
            'result.export_field_group',
            {'job_id': 'j', 'expected_result_id': 'r', 'group': 'bad'},
        ))
        assert bad_grp['error']['data']['code'] == 'protocol.invalid_arguments'
        extra_arg = client.response(client.send(
            'result.export_field_group',
            {'job_id': 'j', 'expected_result_id': 'r', 'group': 'pressure', 'extra': 1},
        ))
        assert extra_arg['error']['data']['code'] == 'protocol.invalid_arguments'

        for dim in (2, 3):
            cfg = _shanghai_config(is_3d=dim == 3)
            if dim == 2:
                cfg.solver.Nx, cfg.solver.Ny, cfg.solver.Nz = 12, 8, 1
            else:
                cfg.solver.Nx, cfg.solver.Ny, cfg.solver.Nz = 10, 6, 4
            sub = client.call('job.submit', {
                'route': 'run.full',
                'idempotency_key': f'fg-{dim}d',
                'cpu_limit': 1,
                'args': {'config': cfg.to_dict(), 'output_dir': str(tmp_path / f'out-{dim}d')},
            })
            done = client.wait_state(sub['job_id'], {'completed'})
            assert done['state'] == 'completed'
            res_path = Path(done['outputs']['result'])

            d0 = client.call('result.export_field_block', {'job_id': sub['job_id']})
            rid = d0['result_id']
            raw0 = (session_dir / f"{d0['resource_id']}.bin").read_bytes()
            edge_end = d0['fields'][0]['offset_bytes']
            edges0_bytes = raw0[:edge_end]
            assert client.call('result.release_block', {'resource_id': d0['resource_id']}) == {'released': True}

            # Wrong expected_result_id fails cleanly over RPC.
            wrong = client.response(client.send('result.export_field_group', {
                'job_id': sub['job_id'], 'expected_result_id': 'mismatch', 'group': 'pressure',
            }))
            assert wrong['error']['data']['code'] == 'result.identity_mismatch'

            for grp in ('pressure', 'speed', 'velocity_A', 'velocity_B'):
                dg = client.call('result.export_field_group', {
                    'job_id': sub['job_id'], 'expected_result_id': rid, 'group': grp,
                })
                assert dg['format'] == GROUP_FORMAT
                assert dg['result_id'] == rid
                raw = (session_dir / f"{dg['resource_id']}.bin").read_bytes()
                assert len(raw) == dg['byte_length']
                assert raw[:edge_end] == edges0_bytes
                for rec in dg['fields']:
                    n = int(np.prod(rec['shape']))
                    arr = np.frombuffer(
                        raw[rec['offset_bytes']:rec['offset_bytes'] + n * 8], dtype='<f8',
                    ).reshape(rec['shape'])
                    if dim == 2 and grp == 'speed':
                        s = rec['name'][-1]
                        u = load_result_field(res_path, f'uc{s}').values
                        v = load_result_field(res_path, f'vc{s}').values
                        np.testing.assert_array_equal(arr, np.hypot(u, v))
                    else:
                        np.testing.assert_array_equal(arr, load_result_field(res_path, rec['name']).values)
                assert client.call('result.release_block', {'resource_id': dg['resource_id']}) == {'released': True}


def test_2b1_reference_descriptor_bytes(tmp_path: Path):
    # Sanity-check exact little-endian struct packing matching Contract 04 Section 6.
    dx = np.array([0.01, 0.02], dtype=np.float64)
    dy = np.array([0.02], dtype=np.float64)
    uca = np.array([[3.0], [4.0]], dtype=np.float64)
    vca = np.array([[4.0], [3.0]], dtype=np.float64)
    fields = {
        'Ta': np.array([[400.0], [390.0]]), 'Tb': np.array([[300.0], [310.0]]), 'Ts': np.array([[350.0], [348.0]]),
        'P_report_A': np.array([[101325.0], [101000.0]]), 'P_report_B': np.array([[101325.0], [101200.0]]),
        'ucA': uca, 'vcA': vca, 'ucB': uca, 'vcB': vca,
    }
    meta = {
        k: {'unit': 'K' if k.startswith('T') else ('Pa' if k.startswith('P') else 'm/s'),
            'axes': ('x', 'y'), 'location': 'cell', 'state': 'final'}
        for k in fields
    }
    res = FieldResult(
        result_id='r1', case_id='c1', backend_id='native', backend_version='example',
        grid={'dimension': 2, 'length_unit': 'm', 'axis_order': ('x', 'y'),
              'dx': dx, 'dy': dy, 'x_edges': np.r_[0.0, np.cumsum(dx)], 'y_edges': np.r_[0.0, np.cumsum(dy)]},
        fields=fields, field_metadata=meta, run_status={'converged': True, 'execution': 'completed'},
    )
    perf = PerformanceResult(result_id='m1', source_result_id='r1', metrics={'Q': MetricValue(1.0, MetricSpec('Q', 'W/m', 'available'))})
    res_p, met_p = tmp_path / 'results.h5', tmp_path / 'metrics.json'
    save_result(res, res_p)
    save_metrics(perf, met_p)
    ex = FieldExchange(tmp_path / 'ex')
    try:
        d = ex.export_group(_snapshot(res_p, met_p), expected_result_id='r1', group='velocity_A')
        assert d['byte_length'] == 72
        raw = (ex.session_dir / f"{d['resource_id']}.bin").read_bytes()
        assert raw == struct.pack('<9d', 0.0, 0.01, 0.03, 0.0, 0.02, 3.0, 4.0, 4.0, 3.0)
        assert ex.release(d['resource_id']) == {'released': True}
    finally:
        ex.close()


def test_group_failed_unlink_retains_quota_until_retry(tmp_path: Path, monkeypatch):
    res_path, met_path, _ = _save_multifield_pair(tmp_path, dim=2)
    snap = _snapshot(res_path, met_path)
    exchange = FieldExchange(tmp_path / 'exchange', cap_bytes=200)
    real_unlink = Path.unlink
    block_unlink = [False]

    def flaky_unlink(self, *args, **kwargs):
        if block_unlink[0] and self.suffix == '.bin':
            raise PermissionError('locked')
        return real_unlink(self, *args, **kwargs)

    monkeypatch.setattr(Path, 'unlink', flaky_unlink)
    try:
        d = exchange.export_group(snap, expected_result_id='r1', group='pressure')
        assert d['byte_length'] == 152
        block_unlink[0] = True
        with pytest.raises(ProtocolError) as e:
            exchange.release(d['resource_id'])
        assert e.value.data['code'] == 'block.io'
        assert exchange._reserved_bytes == 152
        with pytest.raises(ProtocolError) as e:
            exchange.export_group(snap, expected_result_id='r1', group='speed')
        assert e.value.data['code'] == 'block.busy'
        block_unlink[0] = False
        d2 = exchange.export_group(snap, expected_result_id='r1', group='speed')
        assert d2['byte_length'] == 152
        assert exchange.release(d2['resource_id']) == {'released': True}
        assert exchange._reserved_bytes == 0
    finally:
        block_unlink[0] = False
        exchange.close()


def test_header_index_cache_hits_and_invalidates_on_file_change(tmp_path: Path, monkeypatch):
    import tm1.file_io.result_io as rio

    res_path, met_path, fields = _save_multifield_pair(tmp_path, dim=2)
    snap = _snapshot(res_path, met_path)
    exchange = FieldExchange(tmp_path / 'exchange')
    parse_calls = [0]
    real_open = rio._open_descriptor

    def counted_open(*args, **kwargs):
        parse_calls[0] += 1
        return real_open(*args, **kwargs)

    monkeypatch.setattr(rio, '_open_descriptor', counted_open)
    try:
        # First export parses descriptor once (not 4 times).
        d0 = exchange.export_job(snap)
        assert parse_calls[0] == 1
        assert exchange.release(d0['resource_id']) == {'released': True}

        # Subsequent pressure/speed/velocity exports on unchanged file reuse validated index (0 new parses).
        for grp in ('pressure', 'speed', 'velocity_A', 'velocity_B'):
            dg = exchange.export_group(snap, expected_result_id='r1', group=grp)
            assert exchange.release(dg['resource_id']) == {'released': True}
        assert parse_calls[0] == 1

        # Replacing results.h5 on disk changes fingerprint and forces full re-parse + validation.
        res_path2, met_path2, _ = _save_multifield_pair(tmp_path, dim=2, result_id='r2', metrics_source_id='r2')
        assert res_path2 == res_path and met_path2 == met_path
        with pytest.raises(ProtocolError) as e:
            exchange.export_group(snap, expected_result_id='r1', group='pressure')
        assert e.value.data['code'] == 'result.identity_mismatch'
        assert parse_calls[0] == 2

        # Corrupting results.h5 bytes fails cleanly with result.invalid.
        res_path.write_bytes(b'corrupted-hdf5')
        with pytest.raises(ProtocolError) as e:
            exchange.export_job(snap)
        assert e.value.data['code'] == 'result.invalid'
        assert exchange._reserved_bytes == 0
    finally:
        exchange.close()
