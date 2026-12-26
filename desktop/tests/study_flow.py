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
    base,
    call,
    optimization,
    quick,
    submit,
    view,
    wait,
)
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
            client = Client(process, Catalog(desktop_history=True))
            hello = client.call("protocol.hello", HELLO)
            assert (
                "job.submit" not in hello["operations"]
                and "study.submit" in hello["operations"]
            )
            yield client
        finally:
            process.stdin.close()
            process.stdout.close()
            assert process.wait(timeout=30) == 0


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
        caps = capture("caps", call(c, "caps"))
        assert caps["features"]["bo"]["enabled"] == bo
        print("Capabilities", caps["features"], flush=True)
        capture("seed", wait(c, submit(c, dict(kind="seed", base=base()))))
        q = capture("quick_snap", wait(c, submit(c, quick())))
        opened = capture("quick_view", view(c, q))
        key = opened["rows"]["items"][1]["key"]
        detail = capture("quick_detail", call(c, "detail", key=key))
        pick = detail["choices"][0]["pick"]
        capture("load", wait(c, submit(c, dict(kind="load", base=base(), pick=pick))))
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
            snap = wait(c, submit(c, optimization(kind)))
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
                pick = next(
                    choice["pick"]
                    for choice in d["choices"]
                    if choice["pick"]["grid"] == "fine"
                )
                locked = capture(
                    "locked_load",
                    wait(c, submit(c, dict(kind="load", base=base(), pick=pick))),
                )
                assert locked["result"]["value"]["mode"] == "locked"
            print(kind, "Sobol and fine passed", flush=True)
        task = dict(
            kind="preview",
            source=dict(kind="candidate", pick=pick),
            sample=dict(
                counts=[2, 3, 4], sampling="cell_centres", extrusion_depth_mm=None
            ),
        )
        preview = capture("preview", wait(c, submit(c, task)))["result"]["value"]
        staged = wait(
            c,
            submit(
                c,
                dict(
                    kind="export",
                    preview_token=preview["preview_token"],
                    plan_sha256=preview["plan_sha256"],
                ),
            ),
            "publishing",
        )
        out = lab.v1 / "tmp" / sid / staged["job"]["request_id"] / "out"
        verify(out, preview, staged["staged"])
        print("Seven files checked", out, flush=True)
        ack = dict(
            v=1,
            job=staged["job"],
            outcome="aborted",
            plan_sha256=preview["plan_sha256"],
            provenance_sha256=None,
        )
        assert c.call("study.publish_ack", dict(request=ack))["settled"]
        if bo:
            for method, mode in [("qlognehvi", "pareto_q_dp"), ("qlognei", "min_mass")]:
                snap = wait(c, submit(c, optimization("parametric", method, mode)))
                report = (
                    lab.v1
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
                        task=optimization(method="qlognehvi"),
                    )
                ),
            )
            assert (
                c.response(rid)["error"]["data"]["code"] == "study.missing_dependency"
            )
            print("BO unavailable without torch", flush=True)
        capture("list", call(c, "list", limit=20, cursor=None))
    for name, response in samples.items():
        (lab.files / (name + ".json")).write_text(
            json.dumps(response, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )
    assert not (lab.root / "local/TM1-Next").exists()
    assert not any((app / "engine").rglob("*.pyc")), "Worker wrote bytecode to the kit"


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("app", type=Path)
    parser.add_argument("--output", type=Path, required=True)
    opts = parser.parse_args()
    exercise(opts.app.resolve(), opts.output.resolve())
