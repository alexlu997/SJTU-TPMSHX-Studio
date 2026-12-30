"""Run the study protocol against a staged embedded Python in a marked lab."""

import argparse
from contextlib import contextmanager
import json
from pathlib import Path
import subprocess
from uuid import uuid4

from desktop.tests.ntop_package import verify
from desktop.tests.workspace_lab import Lab
from tests.python.worker.client import Client, HELLO
from tests.python.worker.test_study import (
    hx_base,
    rejected,
    call,
    optimization,
    quick,
    submit,
    view,
    wait,
)
from tests.python.worker.test_desktop_hx_matrix import cfg
from tests.python.worker.test_p2c_history_store import desktop_worker
from tm1.applications.protocol.catalog import Catalog


@contextmanager
def service(lab, app, sid):
    engine = app / "engine"
    python = engine / "python/python.exe"
    store = lab.v1 / "runs" / sid
    tables = store / "tables"
    tables.mkdir(parents=True)
    args = [
        python,
        "-I",
        "-B",
        "-X",
        "utf8",
        "main.py",
        "worker",
        "--desktop-physics",
        "hx-v1",
        "--desktop-workspace",
        lab.workspace,
        "--desktop-session",
        sid,
        "--job-store",
        store / "jobs",
        "--native-table-directory",
        tables,
        "--native-library",
        engine / "native/lib/windows-x64/_tm1_solver.pyd",
    ]
    if (app / "engine-commit.txt").is_file():
        args.extend(
            [
                "--desktop-engine-commit",
                (app / "engine-commit.txt").read_text(encoding="utf-8").strip(),
            ]
        )
    env = dict(
        lab.env,
        TM1_FIELD_EXCHANGE_ROOT=str(lab.v1 / "exchange"),
        USERPROFILE=str(lab.root / "local"),
        OMP_NUM_THREADS="1",
        MKL_NUM_THREADS="1",
        OPENBLAS_NUM_THREADS="1",
    )
    probe = """import sys,importlib.util as u
assert all(u.find_spec(x) is None for x in ('pandas','vtk','vtkmodules','pyvista','CoolProp','pip'))
from scipy import optimize,interpolate
from tm1.applications.design.verify_3d import normalize_port_template
assert 'pandas' not in sys.modules
"""
    subprocess.run(
        [python, "-I", "-B", "-c", probe], cwd=engine, env=env, check=True, timeout=30
    )
    with subprocess.Popen(
        args, stdin=subprocess.PIPE, stdout=subprocess.PIPE, env=env, cwd=engine
    ) as process:
        try:
            client = Client(process, Catalog(desktop_history=True, desktop_hx=True))
            hello = client.call("protocol.hello", HELLO)
            assert (
                "job.submit" not in hello["operations"]
                and "study.submit" in hello["operations"]
                and hello["desktop_physics"] == "hx-v1" and hello["phase_v2"]
            )
            yield client
        finally:
            process.stdin.close()
            process.stdout.close()
            assert process.wait(timeout=30) == 0


def search(kind="parametric", method="sobol", mode="pareto_q_dp"):
    task = optimization(kind, method, mode)
    if kind == "continuous":
        task.update(base=hx_base(), smoothness=dict(kind="spline_gradient_v1", max_grad_L=0.05, max_grad_t=0.02))
        task["search"]["n_init"] = 1
    else:
        task["base"]["config"] = cfg(layout="", delta=0.01).to_dict()
    return task


def check_locked(c, v1, sid, locked, capture):
    assert locked["mode"] == "locked" and locked["geometry_only"] and locked["shape"][2] > 1
    pick = locked["source"]["pick"]
    params = dict(study_token=locked["study_token"], pick=pick, config_sha256=locked["source"]["config_sha256"],
                  phase="S", detail="low")
    method = "geometry.export_study_mesh"
    for key in ("study_token", "config_sha256"):
        assert "error" in c.response(c.send(method, {**params, key: "0" * 64}))
    mesh = capture("mesh", c.call(method, params))
    assert mesh["format"] == "tm1.surface-mesh/1" and mesh["source"] == "study" and mesh["geometry_only"]
    assert mesh["config_sha256"] == params["config_sha256"] and mesh["pick"] == pick
    assert mesh["study_result_id"] == locked["result_id"] and mesh["wall_rule"] == "normal_offset_v2"
    assert mesh["delta"] == 0.01 and set(mesh["arrays"]) == {"positions", "normals", "indices"}
    block, = (v1 / "exchange").rglob(mesh["resource_id"] + ".bin")
    assert block.stat().st_size == mesh["byte_length"] == 24 * mesh["vertex_count"] + 12 * mesh["triangle_count"] > 0
    assert c.call("result.release_block", dict(resource_id=mesh["resource_id"]))["released"]
    assert not block.exists()
    sample = dict(route="phase_v2", counts=[2, 2, 2], sampling="boundaries")
    task = dict(kind="preview", source=dict(kind="candidate", pick=pick), sample=sample)
    pending = submit(c, task)
    assert "cancel" in pending["actions"]
    wait(c, call(c, "control", job=pending["job"], action="cancel"), "cancelled")
    for override in (dict(min_wall_mm=1.0), dict(implicit_counts=[3, 3, 3])):
        blocked = wait(c, submit(c, dict(task, sample=dict(sample, **override))))["result"]["value"]
        assert not blocked["export_allowed"] and not blocked["preview_token"] and blocked["reason_zh"]
        if "implicit_counts" in override:
            assert blocked["implicit"]["requested"] and not blocked["implicit"]["eligible"]
    for count in (14, 15):
        if count == 15:
            sample["implicit_counts"] = [97] * 3
        p = capture(f"preview_{count}", wait(c, submit(c, task)))["result"]["value"]
        assert p["qc"]["continuous_topology"]["certified"] is True
        assert p["sample"]["route"] == "phase_v2" and len(p["ordered_names"]) == count
        assert p["phase_plan_sha256"] == mesh["phase_plan_sha256"] and p["warning_sha256"]
        export = dict(kind="export", preview_token=p["preview_token"], plan_sha256=p["plan_sha256"])
        assert rejected(c, "submit", request_id=str(uuid4()), task=export) == "invalid"
        export["confirmed_warning_sha256"] = p["warning_sha256"]
        staged = wait(c, submit(c, export), "publishing")
        out = v1 / "tmp" / sid / staged["job"]["request_id"] / "out"
        files = verify(out, p, staged["staged"])
        assert len(files) == count
        print("Checked", count, "files", sum(x["bytes"] for x in files), "bytes", flush=True)
        ack = dict(v=1, job=staged["job"], outcome="aborted", plan_sha256=p["plan_sha256"], provenance_sha256=None)
        assert c.call("study.publish_ack", dict(request=ack))["settled"]


def exercise(app, output):
    lab = Lab.create(output, "Study")
    print("Lab", lab.root, flush=True)
    sid = f"{uuid4()}-1"
    bo = "torch" in json.loads(
        (app / "engine/python-packages.json").read_text(encoding="utf-8")
    )
    samples = {}

    def capture(name, value):
        samples[name] = dict(v=1, ok=True, data=value)
        return value

    with service(lab, app, sid) as c:
        run_study(c, lab.v1, sid, bo, capture)
    for name, response in samples.items():
        (lab.files / (name + ".json")).write_text(
            json.dumps(response, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )
    assert not (lab.root / "local/TM1-Next").exists()
    assert not any((app / "engine").rglob("*.pyc")), "Worker wrote bytecode to the kit"


def test_seven_file_archive(tmp_path):
    sid = f"{uuid4()}-1"
    with desktop_worker(tmp_path, sid) as (c, _):
        assert "ntop_build_v1" not in call(c, "caps")
        opened = view(c, wait(c, submit(c, quick())))
        detail = call(c, "detail", key=opened["rows"]["items"][1]["key"])
        task = dict(kind="preview", source=dict(kind="candidate", pick=detail["choices"][0]["pick"]),
                    sample=dict(counts=[2, 3, 4], sampling="boundaries", extrusion_depth_mm=None))
        p = wait(c, submit(c, task))["result"]["value"]
        staged = wait(c, submit(c, dict(kind="export", plan_sha256=p["plan_sha256"],
                                       preview_token=p["preview_token"])), "publishing")
        out = tmp_path / "v1/tmp" / sid / staged["job"]["request_id"] / "out"
        assert len(verify(out, p, staged["staged"])) == 7
        ack = dict(v=1, job=staged["job"], outcome="aborted", plan_sha256=p["plan_sha256"], provenance_sha256=None)
        assert c.call("study.publish_ack", dict(request=ack))["settled"]
        c.call("sys.shutdown", {})


def test_study_workflow(tmp_path):
    sid = f"{uuid4()}-1"
    with desktop_worker(tmp_path, sid, hx=True) as (c, _):
        bo = call(c, "caps")["features"]["bo"]["enabled"]
        run_study(c, tmp_path / "v1", sid, bo, lambda name, data: data)
        c.call("sys.shutdown", {})


def run_study(c, v1, sid, bo, capture):
    caps = capture("caps", call(c, "caps"))
    ntop = caps["ntop_build_v1"]
    assert set(ntop["modes"]) == {"local", "remote"}
    assert set(ntop["stages"]) == {"phase_ntop", "shell_ntop"}
    assert ntop["check_ttl_s"] == 300 and ntop["pending_request_ids"] == []
    assert caps["features"]["bo"]["enabled"] == bo
    print("Capabilities", caps["features"], flush=True)
    capture("seed", wait(c, submit(c, dict(kind="seed", base=hx_base()))))
    task = quick()
    # A verification study must use one drag basis across its screening rows.
    task["nodes"]["topologies"] = ["Gyroid"]
    task["nodes"]["L_cell_mm"] = [7]
    task.update({k: caps["defaults"][k] for k in ("desktop_hx_v1", "parameter_version", "resources_sha256")})
    assert caps["defaults"]["quick_fluids"] == ["air", "water", "sco2", "co2"]
    q = capture("quick_snap", wait(c, submit(c, task)))
    opened = capture("quick_view", view(c, q))
    key = opened["rows"]["items"][0]["key"]
    detail = capture("quick_detail", call(c, "detail", key=key))
    assert any(m.get("calibration_evidence", {}).get("stage") == "screening" for m in detail["metrics"])
    pick = detail["choices"][0]["pick"]
    capture("load", wait(c, submit(c, dict(kind="load", base=hx_base(), pick=pick))))
    check = wait(
        c,
        submit(
            c,
            dict(
                kind="quick_verify",
                key=key,
                coarse_grid=[8, 6, 4],
                fine_grid=[16, 12, 8],
            ),
        ),
    )
    capture("quick_verified", view(c, check))
    print("Quick and selected verification passed", flush=True)
    for kind in ("parametric", "continuous"):
        snap = wait(c, submit(c, search(kind)))
        opened = capture(kind + "_view", view(c, snap))
        key = opened["rows"]["items"][0]["key"]
        reviewed = wait(
            c,
            submit(
                c,
                dict(
                    kind="fine",
                    key=key,
                    fine_grid=[16, 12, 8],
                    recommendation_revision=opened["recommendation_revision"],
                ),
            ),
        )
        checked = capture(kind + "_checked", view(c, reviewed))
        assert checked["counts"]["checked"] == 1
        key = checked["rows"]["items"][0]["key"]
        d = capture(kind + "_detail", call(c, "detail", key=key))
        assert any(choice["pick"]["grid"] == "fine" for choice in d["choices"])
        if kind == "continuous":
            assert checked["smoothness"] == search(kind)["smoothness"]
            assert checked["proposal_policy"] == "gradient_feasible_v1"
            assert all(d["smoothness_checks"][k]["feasible"] for k in ("L", "t"))
            pick = next(
                choice["pick"]
                for choice in d["choices"]
                if choice["pick"]["grid"] == "fine"
            )
            locked = capture(
                "locked_load",
                wait(c, submit(c, dict(kind="load", base=hx_base(), pick=pick))),
            )
            assert locked["result"]["value"]["mode"] == "locked"
        print(kind, "Sobol and fine passed", flush=True)
    check_locked(c, v1, sid, locked["result"]["value"], capture)
    if bo:
        for method, mode in [("qlognehvi", "pareto_q_dp"), ("qlognei", "min_mass")]:
            snap = wait(c, submit(c, search("parametric", method, mode)))
            report = (
                v1
                / "studies"
                / snap["study_id"]
                / "attempts"
                / snap["attempt_id"]
                / "out/optimization.json"
            )
            saved = json.loads(report.read_text(encoding="utf-8"))
            assert saved["method"] == method and len(saved["proposals"]) == 1
            print(method, "proposal passed", flush=True)
    else:
        rid = c.send(
            "study.submit",
            dict(
                request=dict(
                    v=1,
                    op="submit",
                    request_id=str(uuid4()),
                    task=search(method="qlognehvi"),
                )
            ),
        )
        assert (
            c.response(rid)["error"]["data"]["code"] == "study.missing_dependency"
        )
        print("BO unavailable without torch", flush=True)
    capture("list", call(c, "list", limit=20, cursor=None))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("app", type=Path)
    parser.add_argument("--output", type=Path, required=True)
    opts = parser.parse_args()
    exercise(opts.app.resolve(), opts.output.resolve())
