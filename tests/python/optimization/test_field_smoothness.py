import numpy as np
import pytest
from tm1.applications.optimization import field_smoothness as smooth
from tm1.physical_models.continuous_field import from_decision_vector

SETTINGS = dict(kind="spline_gradient_v1", max_grad_L=0.05, max_grad_t=0.01)
SPEC = dict(
    n_ctrl_x=3, n_ctrl_y=1, symmetric_y=False, spline_order=2, L_bounds=[4.0, 8.0], t_bounds=[0.3, 0.6]
)


@pytest.mark.parametrize(
    "setting",
    [
        None,
        {},
        dict(kind=smooth.KIND),
        dict(SETTINGS, extra=1),
        dict(SETTINGS, max_grad_t=False),
        dict(SETTINGS, max_grad_L=float("nan")),
        dict(SETTINGS, max_grad_L=None),
        dict(SETTINGS, max_grad_t=-0.2),
        dict(SETTINGS, kind="control_slope_v1"),
    ],
)
def test_invalid_settings(setting):
    with pytest.raises(ValueError):
        smooth.normalize_smoothness(setting)


def test_o02_quadratic_overshoot_and_radial_contraction():
    x = np.array([4.0, 6.0, 4.0, 0.3, 0.3, 0.3])
    D = (0.02, 0.01)
    settings = dict(kind=smooth.KIND, max_grad_L=0.2)
    cfg = from_decision_vector(x, "Gyroid", 10.0, *D, **SPEC)
    L, _ = cfg.evaluate_axes(np.linspace(0, 0.02, 1001), [0.0])
    assert (np.abs(np.diff(L[:, 0])) / 0.02).max() == pytest.approx(0.3996)
    assert smooth.gradient_certificate(cfg, "L")[0] == pytest.approx(0.4)
    with pytest.raises(ValueError, match="infeasible"):
        smooth.validate_decision(x, SPEC, D, settings)
    result, report = smooth.make_feasible(x, SPEC, D, settings)
    assert report["L"]["reduction_factor"] == pytest.approx(0.5)
    assert report["L"]["grad_upper"] == pytest.approx(0.2)
    assert report["L"]["max_edge_slope"] == pytest.approx(0.1)
    assert "t" not in report
    assert result[:3].mean() == pytest.approx(x[:3].mean())
    assert np.array_equal(smooth.make_feasible(result, SPEC, D, settings)[0], result)
    assert np.array_equal(x[3:], result[3:])
    with pytest.raises(ValueError):
        smooth.validate_decision(x.reshape(2, 3), SPEC, D, SETTINGS)


@pytest.mark.parametrize("ny", [1, 4, 5])
@pytest.mark.parametrize("mirror", [True, False])
@pytest.mark.parametrize("nz", [None, 1, 3])
@pytest.mark.parametrize("field", ["L", "t"])
def test_o02_native_gradient_bounds_and_mirror(ny, mirror, nz, field):
    spec = dict(SPEC, n_ctrl_y=ny, symmetric_y=mirror)
    if nz:
        spec["n_ctrl_z"] = nz
    D = [0.02, 0.04, 0.03] if nz else [0.02, 0.04]
    limited = dict(kind=smooth.KIND, **{"max_grad_" + field: 1e-5})
    lo, hi = smooth.bounds(spec)
    edges = smooth.control_edges(spec, D, limited)
    layout = (3, (ny + 1) // 2 if mirror else ny, nz or 1)
    assert len(edges) == sum((n - 1) * np.prod(layout) // n for n in layout)
    if ny > 1:
        assert any(e.distance_mm == 40 / (ny - 1) for e in edges)
    assert all(e.i != e.j and e.field == field for e in edges)
    x = np.random.default_rng(31).uniform(lo, hi)
    candidate, report = smooth.make_feasible(x, spec, D, limited)
    assert report[field]["grad_upper"] <= 1.0001e-5
    assert smooth.validate_decision(candidate, spec, D, limited)[field]["feasible"]
    cfg = from_decision_vector(candidate, "Gyroid", 1.0, *D[:2], **spec, Lz_domain=D[2] if nz else None)
    vals = cfg.evaluate_axes(*(np.linspace(0, d, 17) for d in D))[int(field == "t")]
    grads = np.gradient(vals, *[1000 * d / 16 for d in D], edge_order=1)
    assert np.sqrt(sum(g * g for g in grads)).max() <= report[field]["grad_upper"] + 1e-11


def test_normalized_signs_with_fixed_entries_and_no_implicit_torch_import():
    edges = smooth.control_edges(SPEC, [0.02, 0.02], SETTINGS)
    lo, hi = smooth.bounds(SPEC)
    hi[3:] = lo[3:]
    rows = smooth.normalized_rows(edges, lo, hi)
    assert len(rows) == 4
    ids, c, rhs = rows[0]
    np.testing.assert_array_equal(ids, [1, 0])
    np.testing.assert_array_equal(c, [4.0, -4.0])
    assert rhs == -0.5
    lo[0] = hi[0] = 5
    rows = smooth.normalized_rows(edges, lo, hi)
    for z in [np.array([0.2, 0.1]), np.array([0.9, 0.1])]:
        actual = lo.copy()
        actual[1:3] += z * 4
        assert all(z[i] @ c >= rhs for i, c, rhs in rows) == bool(np.max(abs(np.diff(actual[:3]))) <= 0.5)
    lo[1] = hi[1] = 7
    with pytest.raises(ValueError, match="infeasible"):
        smooth.normalized_rows(edges, lo, hi)


def test_replay_and_exhaustion():
    x = np.array([5.0] * 3 + [0.4] * 3)
    blocks = []

    def repeat():
        while True:
            blocks.append(x)
            yield [x]

    with pytest.raises(ValueError, match="proposal_exhausted"):
        smooth.feasible_batch(repeat(), 2, SPEC, [0.02, 0.02], SETTINGS)
    assert len(blocks) == 8
    with pytest.raises(ValueError):
        smooth.validate_decision([10.0] * 3 + [0.4] * 3, SPEC, [0.02, 0.02], SETTINGS)


def test_full_batch_rescore_and_tampered_replay():
    from copy import deepcopy

    batches = np.random.default_rng(22).random((5, 2, 6))
    ranked = []

    def score(points):
        assert points.shape == (5, 2, 6)
        ranked.append(points)
        return points.sum(axis=(1, 2))

    D = [0.02, 0.02]
    selected, _ = smooth.select_restart(batches, SPEC, D, SETTINGS, score)
    assert len(ranked) == 1 and not np.array_equal(ranked[0], batches)
    assert selected.shape == (2, 6)
    for x in selected:
        smooth.validate_decision(x, SPEC, D, SETTINGS)
    task = dict(field_spec=SPEC, smoothness=SETTINGS)
    frozen = dict(task, proposal_policy=smooth.POLICY, q_batch=2, n_init=1, method="sobol")
    initial = [[5.0] * 3 + [0.3] * 3]
    history = [dict(index=i, x_decision=x) for i, x in enumerate([*initial, *selected.tolist()])]
    report = dict(
        frozen, initial_designs=initial, proposals=[dict(x_decisions=selected.tolist())], history=history
    )
    smooth.validate_saved_search(task, frozen, report, D, seeded=initial + selected.tolist())
    for key in ("frozen", "history", "proposals", "policy"):
        r, f = deepcopy(report), deepcopy(frozen)
        if key == "frozen":
            del f["smoothness"]
        elif key == "history":
            r[key][0].update(x_decision=[4.0, 8.0, 4.0, 0.3, 0.4, 0.3])
        elif key == "proposals":
            r[key][0]["x_decisions"][1] = [4.0, 8.0, 4.0, 0.3, 0.4, 0.3]
        else:
            del r["proposal_policy"]
        with pytest.raises(ValueError):
            smooth.validate_saved_search(task, f, r, D)
    old = {"unrelated": 1}
    assert smooth.validate_saved_search({}, old, old, D) is None and old == {"unrelated": 1}
