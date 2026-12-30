"""Exercise the host policy and the real bridge client against a loopback fixture."""

from contextlib import contextmanager
from hashlib import sha256
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import threading
from urllib.parse import unquote
from zipfile import ZipFile

import pytest

from tm1.applications.ntop import bridge, build
from tm1.mcp.protocol import encode
from tm1.mcp.workspace import utc
from .client import Client, uid
from .test_jobs import archive, bundle


def _server_main():
    from tm1.mcp import ntop_runner
    from tm1.mcp.__main__ import main

    ntop_runner.COMMAND = (
        sys.executable,
        "-B",
        "-c",
        "from tests.python.mcp.test_ntop import _private_main;_private_main()",
    )
    raise SystemExit(main())


def _private_main():
    """Permit the test endpoint in the disposable process only."""
    from tm1.mcp import ntop_runner

    validate = bridge.validate_origin

    def local(origin, **kwargs):
        assert origin.startswith("http://127.0.0.1:")
        return validate(origin, loopback=True)

    bridge.validate_origin = local
    real = ntop_runner._execute

    def observed(data):
        child = subprocess.check_output([sys.executable, "-B", "-c", "import os;print(dict(os.environ))"])
        assert b"MCP_TEST_SECRET" not in child and b"TM1_NTOP_TOKEN" not in child
        if data["mode"] == "local":
            assert not data["token"]
            _fake_local(data["profile"])
        else:
            assert data["token"].encode() not in child and data["profile"]["origin"].encode() not in child
        observer = Path(data["root"]).parent.parent / "observe"
        if data["action"] == "build" and observer.exists():
            with subprocess.Popen([sys.executable, "-B", "-c", "import time; time.sleep(45)"]) as helper:
                observer.write_text(str(helper.pid), encoding="utf-8")
                try:
                    return real(data)
                finally:
                    helper.kill()
        return real(data)

    ntop_runner._execute = observed
    ntop_runner.main()


def volumes(values):
    return [
        dict(
            name="Volumes_mm3",
            type="list<real>",
            components=[],
            value=dict(
                dim={}, version=[1, 0, 0], value=[dict(isFinite=True, units={}, val=v) for v in values]
            ),
        )
    ]


def schema(entry):
    names = (
        "phase_x_csv phase_y_csv phase_z_csv grad_phase_x_csv grad_phase_y_csv grad_phase_z_csv "
        "tfield_csv probe_in_csv probe_out_csv Lx_mm Ly_mm Lz_mm R_mm delta_levelset epsG Gmax"
    )
    inputs = []
    for key in names.split():
        item = dict(name=key, type="file_path" if key.endswith("_csv") else "real", value="private-default")
        if key.endswith("_mm"):
            item["units"] = "mm"
        inputs.append(item)
    return dict(
        template=entry["filename"],
        template_sha256=entry["sha256"],
        exit_code=0,
        input_template=dict(inputs=inputs),
        output_template=volumes([43, 150, 150]),
    )


def member(name, data):
    return dict(name=name, bytes=len(data), sha256=sha256(data).hexdigest())


def _fake_local(profile):
    from tm1.applications.ntop import exe_trust

    policy = build.load_policy()
    entry = next(t for t in policy["templates"] if t["topology"] == "Gyroid" and t["stage"] == "phase_ntop")
    folder = Path(profile["templates_dir"])
    entry.update(
        bytes=len((folder / entry["filename"]).read_bytes()),
        sha256=bridge._sha256_file(folder / entry["filename"]),
    )
    build.load_policy = lambda: policy

    @contextmanager
    def trust(*args, **kwargs):
        yield Path(profile["exe"]), "e" * 64, "6.6.2"

    exe_trust.trusted_executable = trust
    original = bridge._run_process

    def run(argv, *args, **kwargs):
        assert str(argv[0]) == profile["exe"]
        repo = Path(__file__).resolve().parents[3]
        return original(
            [
                sys.executable,
                "-B",
                "-c",
                f"import sys;sys.path[:0]=[{str(repo)!r},{str(repo / 'src')!r}];"
                "from tests.python.mcp.test_ntop import _engine;_engine()",
                *argv[1:],
            ],
            *args,
            **kwargs,
        )

    bridge._run_process = run


def _engine():
    assert not any(k in os.environ for k in ("TM1_NTOP_TOKEN", "MCP_TEST_SECRET"))
    assert "private_template_sentinel" not in str(os.environ) and "private_exe_sentinel" not in str(
        os.environ
    )
    args = sys.argv[1:]
    notebook = Path(args[-1])
    if "-t" in args:
        definition = json.loads(notebook.read_bytes())
        for key in ("input_template", "output_template"):
            Path(key + ".json").write_bytes(encode(definition[key]))
        return
    values = {v["name"]: v["value"] for v in json.loads(Path(args[3]).read_bytes())["inputs"]}
    mapping = json.loads((Path(values["probe_in_csv"]).parent / "ntop_mapping.json").read_bytes())
    Path(values["probe_out_csv"]).write_bytes(probes(mapping))
    Path(args[5]).write_bytes(encode(volumes([43, 150, 150])))
    notebook.write_bytes(b"local model")


def probes(mapping):
    lines = ["x_mm,y_mm,z_mm,Px,Py,Pz,Jxx,Jxy,Jxz,Jyx,Jyy,Jyz,Jzx,Jzy,Jzz,Fsolid"]
    for p in mapping["formula"]["probes"]:
        lines.append(",".join(map(str, [*p["xyz_mm"], *p["P"], *sum(p["J"], []), p["F"]])))
    return ("\n".join(lines) + "\n").encode()


@contextmanager
def workstation(root, token, behavior):
    template = next(
        t
        for t in build.load_policy()["templates"]
        if t["stage"] == "phase_ntop" and t["topology"] == "Gyroid"
    )
    name = template["filename"]
    requests, posts, files, record = [], [], {}, {}
    release, entered = threading.Event(), threading.Event()

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def reply(self, data):
            if isinstance(data, dict):
                data = encode(dict(protocol=bridge.PROTOCOL_VERSION, **data))
            self.send_response(200)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            try:
                self.wfile.write(data)
            except OSError:
                pass

        def do_GET(self):
            requests.append(self.path)
            assert self.headers["Authorization"] == "Bearer " + token
            if self.path == "/health":
                return self.reply(dict(status="ok", ntopcl_version="6.6.2"))
            if self.path == "/v1/templates":
                return self.reply(
                    dict(templates=[dict(name=name, sha256=template["sha256"], bytes=template["bytes"])])
                )
            if self.path.endswith("/schema"):
                return self.reply(schema(template))
            if "/files/" in self.path:
                return self.reply(files[unquote(self.path.split("/")[-1])])
            assert self.path in ("/v1/requests/" + record["request_id"], "/v1/jobs/" + record["job_id"])
            return self.reply(record)

        def do_POST(self):
            requests.append(self.path)
            assert self.headers["Authorization"] == "Bearer " + token
            if self.path.endswith("/cancel"):
                assert self.path == "/v1/requests/" + record["request_id"] + "/cancel"
                record["state"] = "cancelled"
                return self.reply(record)
            assert self.path == "/v1/jobs"
            rid = self.headers["X-TM1-Request-Id"]
            posts.append(rid)
            intent = root / "ntop" / "v1" / "studies" / "_ntop" / rid / "run" / "remote_intent.json"
            first = json.loads(intent.read_bytes())
            assert first["request_id"] == rid and first["state"] == "submitting"
            body = self.rfile.read(int(self.headers["Content-Length"]))
            with ZipFile(io.BytesIO(body)) as archive:
                manifest = [
                    member(k, archive.read(k)) for k in archive.namelist() if k != "_bridge_inputs.json"
                ]
                inputs = json.loads(archive.read("_bridge_inputs.json"))
                mapping = json.loads(archive.read("ntop_mapping.json"))
            digest = bridge.request_digest(manifest, inputs, "phase_ntop", name, template["sha256"])
            assert digest == first["manifest_digest"]
            output = volumes([43, 150, 150])
            files.update(
                {name: b"new model", "probe_values.csv": probes(mapping), "output.json": encode(output)}
            )
            record.update(
                job_id="20260101T000001Z-01234567",
                request_id=rid,
                manifest_digest=digest,
                template=name,
                template_sha256=template["sha256"],
                save_notebook=True,
                state="running" if behavior == "cancel" else "completed",
                exit_code=0,
                output_json=output,
                output_files=[member(k, v) for k, v in files.items()],
            )
            entered.set()
            if behavior == "complete":
                return self.reply(record)
            if behavior in ("hold", "eof"):
                release.wait(45)
            self.close_connection = True

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}", requests, posts, entered
    finally:
        release.set()
        server.shutdown()
        server.server_close()
        thread.join()


def authorize(c, folder, name, args, action):
    dry = c.call(name, dict(args, dry_run=True))
    assert dry["requires"] == ["host_approval"]
    rid = args["request_id"]
    (folder / (rid + ".json")).write_bytes(
        encode(
            dict(
                issued_utc=utc(),
                expires_utc=utc(120),
                request_id=rid,
                action=action,
                approval_sha256=dry["approval_sha256"],
            )
        )
    )


def test_local_check_and_build(tmp_path):
    templates = tmp_path / "private_template_sentinel"
    templates.mkdir()
    approvals = tmp_path / "approval"
    approvals.mkdir()
    entry = next(
        t
        for t in build.load_policy()["templates"]
        if t["stage"] == "phase_ntop" and t["topology"] == "Gyroid"
    )
    (templates / entry["filename"]).write_bytes(encode(schema(entry)))
    exe = tmp_path / "private_exe_sentinel.exe"
    exe.touch()
    token = uid()
    root = tmp_path / "root"
    with Client(
        root,
        "--ntop-mode",
        "local",
        "--ntop-exe",
        str(exe),
        "--ntop-templates",
        str(templates),
        "--ntop-approval-mode",
        "file",
        "--ntop-approval-dir",
        str(approvals),
        command=("-c", "from tests.python.mcp.test_ntop import _server_main;_server_main()"),
        env=dict(TM1_NTOP_TOKEN=token),
    ) as c:
        result = bundle(c, archive(c))
        ticket = c.run("ntop_check", stage="phase_ntop", bundle=result["bundle"], include_implicit=False)
        assert "transfer_sha256" not in ticket and ticket["mode"] == "local"
        args = dict(
            request_id=uid(),
            bundle=result["bundle"],
            check_id=ticket["check_id"],
            execution_sha256=ticket["execution_sha256"],
            confirmed_warning_sha256=result["warning_sha256"],
        )
        authorize(c, approvals, "ntop_build", args, "build")
        status = c.wait(c.call("ntop_build", args))
        assert status["summary"]["delivery_state"] == "verified"
        c.call("ntop_build", dict(args, request_id=uid()), rejected="stale_check")
    for path in root.rglob("*"):
        if path.is_file() and path.suffix in (".log", ".json", ".jsonl"):
            raw = path.read_bytes()
            assert all(s.encode() not in raw for s in (token, templates.name, exe.name))


def stop_during_upload(c, observer, abrupt):
    import ctypes
    from ctypes import wintypes

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.OpenProcess.restype = wintypes.HANDLE
    kernel.WaitForSingleObject.argtypes = (wintypes.HANDLE, wintypes.DWORD)
    kernel.CloseHandle.argtypes = (wintypes.HANDLE,)
    handle = kernel.OpenProcess(0x100000, False, int(observer.read_text(encoding="utf-8")))
    assert handle
    try:
        assert kernel.WaitForSingleObject(handle, 0) == 258
        if abrupt:
            c.proc.kill()
            c.proc.wait(10)
        else:
            c.close()
        assert kernel.WaitForSingleObject(handle, 10000) == 0
    finally:
        kernel.CloseHandle(handle)


def windows(scenario):
    return pytest.param(
        scenario,
        marks=[
            pytest.mark.windows_only,
            pytest.mark.skipif(os.name != "nt", reason="Windows process handles"),
        ],
    )


@pytest.mark.parametrize("behavior", ["complete", "fetch", "cancel", windows("hold"), windows("eof")])
def test_approval_disconnect_and_recovery(tmp_path, behavior):
    token, unused = "test_" + uid(), "alternate_" + uid()
    root = tmp_path / "sandbox"
    approvals = tmp_path / "approvals"
    approvals.mkdir()
    observer = tmp_path / "observe"
    if behavior in ("hold", "eof"):
        observer.touch()
    with workstation(root, token, behavior) as (origin, requests, posts, entered):

        def launch():
            return Client(
                root,
                "--ntop-mode",
                "remote",
                "--ntop-origin",
                origin,
                "--ntop-token-env",
                "MCP_TEST_SECRET",
                "--ntop-approval-mode",
                "file",
                "--ntop-approval-dir",
                str(approvals),
                env=dict(TM1_NTOP_TOKEN=unused, MCP_TEST_SECRET=token),
                command=("-c", "from tests.python.mcp.test_ntop import _server_main;_server_main()"),
            )

        c = launch()
        try:
            c.init()
            tools = c.request("tools/list")
            assert len(tools["tools"]) == 17 and origin not in str(tools)
            assert not requests
            result = bundle(c, archive(c))
            check = dict(
                request_id=uid(), stage="phase_ntop", bundle=result["bundle"], include_implicit=False
            )
            c.call("ntop_check", check, rejected="approval_required")
            authorize(c, approvals, "ntop_check", check, "check")
            assert not requests
            ticket = c.wait(c.call("ntop_check", check))["summary"]
            rid = uid()
            args = dict(
                request_id=rid,
                bundle=result["bundle"],
                check_id=ticket["check_id"],
                execution_sha256=ticket["execution_sha256"],
                confirmed_transfer_sha256=ticket["transfer_sha256"],
                confirmed_warning_sha256=result["warning_sha256"],
            )
            c.call("ntop_build", args, rejected="approval_required")
            c.call(
                "ntop_build", dict(args, confirmed_transfer_sha256="f" * 64), rejected="confirmation_required"
            )
            assert not posts
            authorize(c, approvals, "ntop_build", args, "build")
            job = c.call("ntop_build", args)
            inspect = dict(original_request_id=rid, action="inspect")
            if observer.exists():
                assert entered.wait(20)
                stop_during_upload(c, observer, behavior == "hold")
                c = launch()
                c.init()
            if behavior == "complete":
                status = c.wait(job)
                assert status["summary"]["delivery_state"] == "verified"
                c.close()
                # Replay the gap after the private proof and before the host receipt.
                path = root / "jobs" / (job["job_id"] + ".json")
                prior = json.loads(path.read_bytes())
                prior.pop("summary")
                prior.update(state="running")
                path.write_bytes(encode(prior))
                c = launch()
                c.init()
                assert c.wait(job)["summary"] == status["summary"]
                c.request("resources/read", dict(uri=status["artifacts"][0]["uri"]), error=-32602)
                assert c.call("ntop_recover", inspect)["delivery_state"] == "verified"
                proof = root / "ntop" / job["job_id"] / "verified.json"
                proof.rename(proof.with_suffix(".saved"))
                missing = c.call("ntop_recover", inspect)
                assert missing["delivery_state"] == "delivery_unverified" and not missing["allowed_actions"]
            else:
                status = c.wait(job, state="pending_remote")
                assert status["summary"]["recovery_id"] == rid
                before = requests.copy()
                assert c.call("ntop_recover", inspect)["pending"] and requests == before
                assert c.call("ntop_build", args)["job_id"] == job["job_id"]
                action = "cancel" if behavior == "cancel" else "fetch"
                recover = dict(inspect, action=action, request_id=uid())
                c.call("ntop_recover", recover, rejected="approval_required")
                authorize(c, approvals, "ntop_recover", recover, action)
                delivery = c.wait(c.call("ntop_recover", recover))["summary"]
                assert delivery["delivery_state"] == ("verified" if action == "fetch" else "cancelled")
                assert not c.call("ntop_recover", inspect)["pending"]
            assert posts == [rid]
        finally:
            c.close()
    for path in root.rglob("*"):
        if path.is_file() and path.suffix in (".json", ".jsonl", ".log"):
            raw = path.read_bytes()
            for secret in (token, unused, origin, "private-default"):
                assert secret.encode() not in raw
