"""Run one isolated stdio session. Only the writer thread can write a reply."""

import argparse
import asyncio
from contextlib import suppress
import os
from pathlib import Path
from queue import Queue
import sys
from threading import Lock, Thread

from .protocol import Session, encode, frames
from .stdio_guard import write_all


def options(argv):
    parser = argparse.ArgumentParser(prog="python -m tm1.mcp", allow_abbrev=False)
    parser.add_argument("--workspace", required=True)
    parser.add_argument("--allow-read-dir", action="append", default=[])
    parser.add_argument("--allow-export-dir", action="append", default=[])
    parser.add_argument("--threads", type=int, default=1)
    parser.add_argument("--native-library")
    parser.add_argument("--native-table-directory")
    parser.add_argument("--ntop-mode", choices=("none", "local", "remote"), default="none")
    parser.add_argument("--ntop-exe")
    parser.add_argument("--ntop-templates")
    parser.add_argument("--ntop-origin")
    parser.add_argument("--ntop-token-env", default="TM1_NTOP_TOKEN")
    parser.add_argument("--ntop-allow-tailscale-http", action="store_true")
    parser.add_argument("--ntop-approval-mode", choices=("deny", "file"), default="deny")
    parser.add_argument("--ntop-approval-dir")
    return parser.parse_args(argv)


def create_tools(args, workspace, token):
    from tm1.applications.worker.compute_settings import available_threads
    from tm1.applications.worker.control import worker_env
    from .ntop_runner import Host
    from .protocol import Rejected
    from .tools import Tools
    from .workspace import INSTALL, local

    if not 1 <= args.threads <= min(4, available_threads()):
        raise ValueError
    tmp = str(workspace.root / "tmp")
    env = worker_env(os.environ)
    env.update(
        TEMP=tmp,
        TMP=tmp,
        TMPDIR=tmp,
        PYTHONPATH=str(INSTALL / "src"),
        PYTHONNOUSERSITE="1",
        PYTHONUTF8="1",
        PYTHONDONTWRITEBYTECODE="1",
        TM1_FIELD_EXCHANGE_ROOT=tmp,
    )
    command = [
        sys.executable,
        "-B",
        "-X",
        "utf8",
        str(INSTALL / "main.py"),
        "worker",
        "--job-store",
        str(workspace.worker),
    ]
    library = (
        args.native_library or env.get("TPMSHX_SOLVER_EXTENSION") or env.get("TPMSHX_NATIVE_SOLVER_EXTENSION")
    )
    for flag, value in (
        ("--native-library", library),
        ("--native-table-directory", args.native_table_directory),
    ):
        if value:
            command.extend([flag, str(Path(value).resolve(strict=True))])
    if library:
        # The standalone adjoint executor resolves the selected library by environment.
        env["TPMSHX_NATIVE_SOLVER_EXTENSION"] = os.environ["TPMSHX_NATIVE_SOLVER_EXTENSION"] = str(
            Path(library).resolve(strict=True)
        )
    host = Host(args, token, workspace)
    if host.mode == "none" and args.ntop_approval_mode == "file":
        # An offline host can approve research handoff without enabling a workstation.
        directory = local(args.ntop_approval_dir)
        if not directory.is_dir() or any(
            directory.is_relative_to(d) or d.is_relative_to(directory)
            for d in (workspace.root, *workspace.reads.values(), *workspace.exports.values())
        ):
            raise Rejected("path_denied")
        host.approvals = directory
    return Tools(workspace, host, env, command, args.threads)


async def serve(reader, writer, tools):
    loop = asyncio.get_running_loop()
    incoming = asyncio.Queue(16)
    outgoing = Queue(32)
    stopped = asyncio.Event()
    lock = Lock()
    queued = 0

    def receive():
        try:
            for line in frames(reader):
                if stopped.is_set():
                    return
                asyncio.run_coroutine_threadsafe(incoming.put(line), loop).result()
            asyncio.run_coroutine_threadsafe(incoming.put(None), loop).result()
        except Exception:
            with suppress(RuntimeError):
                loop.call_soon_threadsafe(stopped.set)

    def transmit():
        nonlocal queued
        try:
            while data := outgoing.get():
                write_all(writer, data)
                with lock:
                    queued -= len(data)
        except OSError:
            with suppress(RuntimeError):
                loop.call_soon_threadsafe(stopped.set)

    def send(message):
        nonlocal queued
        raw = encode(message) + b"\n"
        with lock:
            if outgoing.full() or queued + len(raw) > 2 << 20:
                stopped.set()
                return
            queued += len(raw)
            outgoing.put_nowait(raw)

    session = Session(tools, send)
    output = Thread(target=transmit, daemon=True)
    output.start()
    Thread(target=receive, daemon=True).start()
    stop = asyncio.create_task(stopped.wait())
    try:
        await tools.start()
        while not stopped.is_set() and session.state != "draining":
            read = asyncio.create_task(incoming.get())
            await asyncio.wait({stop, read}, return_when=asyncio.FIRST_COMPLETED)
            if stopped.is_set():
                read.cancel()
                break
            if read.result() is None:
                break
            session.receive(read.result())
    finally:
        stopped.set()
        stop.cancel()
        await session.close()
        if not outgoing.full():
            outgoing.put_nowait(None)
        output.join(1)


def run(reader, writer):
    args = options(sys.argv[1:])
    token = os.environ.pop(args.ntop_token_env, "")
    if args.ntop_token_env != "TM1_NTOP_TOKEN":
        os.environ.pop("TM1_NTOP_TOKEN", None)
    for name in ("OPENBLAS_NUM_THREADS", "MKL_NUM_THREADS", "OMP_NUM_THREADS", "NUMEXPR_NUM_THREADS"):
        os.environ[name] = "1"
    from .workspace import Workspace

    with Workspace(args.workspace, args.allow_read_dir, args.allow_export_dir) as workspace:
        tools = create_tools(args, workspace, token)
        asyncio.run(serve(reader, writer, tools))
    return 0
