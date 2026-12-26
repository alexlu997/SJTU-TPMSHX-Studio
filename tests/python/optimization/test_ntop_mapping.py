"""Check desktop point order, physical windows and local evidence types."""

from pathlib import Path

import h5py
import pytest

from tm1.applications.design.verify_3d import _cross_spans
from tm1.applications.optimization import ntop_mapping as nt
from tm1.applications.protocol.framing import ProtocolError
from tm1.applications.worker.study_security import (
    check_hdf,
    check_paths,
    pinned_tree,
    read,
    relative,
)
from tests.python.worker.test_study import base, FIXTURES


@pytest.mark.parametrize("direction", range(6))
def test_six_directions(direction):
    cfg = base()["config"]
    g = cfg["geometry"]
    lengths = [g[key] for key in ("L_dom_m", "H_dom_m", "Lz_m")]
    for side, d in [("A", direction), ("B", direction ^ 1)]:
        a, b = _cross_spans(d, *lengths)
        cfg["bc_" + side].update(
            dir=d,
            in_ctr=0.3 * a,
            in_w=0.4 * a,
            out_ctr=0.7 * a,
            out_w=0.4 * a,
            in_z_ctr=0.5 * b,
            in_z_w=0.6 * b,
            out_z_ctr=0.5 * b,
            out_z_w=0.6 * b,
        )
    domain = [v * 1000 for v in lengths]
    ports = nt.ports(cfg, domain)
    assert len(ports) == 4 and all(not p["full_face"] for p in ports)
    axis = direction // 2
    assert ports[0]["flow"][axis] == (1 if direction % 2 == 0 else -1)
    assert ports[0]["ranges_mm"][axis][0] == pytest.approx(
        0 if direction % 2 == 0 else domain[axis]
    )
    for p in ports:
        assert sum(abs(x) for x in p["flow"]) == 1
        assert all(
            lo <= mid <= hi for (lo, hi), mid in zip(p["ranges_mm"], p["center_mm"])
        )
    ports[0]["role"] = "outlet"
    with pytest.raises(ProtocolError):
        nt.verify_ports(ports, domain)


def test_external_and_shared_evidence_is_rejected(tmp_path):
    path = tmp_path / "links.h5"
    with h5py.File(path, "x") as h5:
        h5["alias"] = h5py.ExternalLink("missing.h5", "/result")
    with pytest.raises(ProtocolError):
        check_hdf(path)
    for unsafe in (
        "../file",
        "./file",
        "/abs",
        "C:/abs",
        "file:stream",
        "folder./file",
        "name /file",
    ):
        with pytest.raises(ProtocolError):
            relative(unsafe)
    for key in (
        "directory",
        "case_file",
        "result_file",
        "record_file",
        "run_file",
        "checkpoint_file",
        "native_file",
    ):
        with pytest.raises(ProtocolError):
            check_paths([dict(nested={key: "../source"})])
    out = tmp_path / "out"
    out.mkdir()
    (out / "member").hardlink_to(path)
    with pytest.raises(ProtocolError):
        with pinned_tree(tmp_path, out):
            pytest.fail("A shared file passed the evidence check.")


def test_golden_contract():
    from tm1.applications.worker.study_protocol import validate_request

    samples = {f.stem: read(f) for f in FIXTURES.glob("*.json")}
    for name in ("quick", "parametric", "continuous"):
        validate_request("study.submit", samples[name + "_request"]["request"])
        view = samples[name + "_view"]["data"]
        assert view["input"] == samples[name + "_request"]["request"]["task"]
        assert all(r["key"]["ref"] == view["ref"] for r in view["rows"]["items"])
    assert not samples["caps_no_bo"]["data"]["features"]["bo"]["enabled"]
    assert samples["caps"]["data"]["features"]["bo"]["enabled"]
    assert samples["load"]["data"]["result"]["value"]["mode"] == "editable"
    assert samples["locked_load"]["data"]["result"]["value"]["mode"] == "locked"
    preview = samples["preview"]["data"]["result"]["value"]
    assert preview["preview_token"] == "1" * 64 and all(preview["checks"].values())
    receipt = samples["export_receipt"]["data"]["result"]["value"]
    assert [m["name"] for m in receipt["files"]] == list(nt.NAMES) and receipt[
        "reveal_token"
    ] is None
    assert all(not Path(f["name"]).is_absolute() for f in receipt["files"])
