import json
import os
from queue import Queue
import subprocess
import sys
from threading import Thread
from time import monotonic, sleep
from uuid import uuid4

from tm1.mcp.protocol import encode, RESPONSE
from tm1.mcp.workspace import INSTALL


def uid():
    return str(uuid4())


class Client:
    def __init__(self, root, *options, command=None, env=None):
        self.root = root
        self.index = 0
        self.progress = []
        self.lines = Queue()
        self.sentinels = [value.encode() for value in (env or {}).values()]
        for flag in ("--ntop-origin", "--ntop-exe", "--ntop-templates"):
            if flag in options:
                self.sentinels.append(options[options.index(flag) + 1].encode())
        self.proc = subprocess.Popen(
            [
                sys.executable,
                "-B",
                "-X",
                "utf8",
                *(command or ("-m", "tm1.mcp")),
                "--workspace",
                str(root),
                *options,
            ],
            cwd=INSTALL,
            env=dict(os.environ, PYTHONPATH=str(INSTALL / "src")) | (env or {}),
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        Thread(target=self.receive, daemon=True).start()

    def receive(self):
        while line := self.proc.stdout.readline():
            self.lines.put(line)
        self.lines.put(None)

    def send(self, doc):
        self.proc.stdin.write(doc if isinstance(doc, bytes) else encode(doc) + b"\r\n")
        self.proc.stdin.flush()

    def read(self):
        while True:
            raw = self.lines.get(timeout=60)
            assert raw and len(raw) <= RESPONSE and raw.endswith(b"\n"), raw
            assert not any(value in raw for value in self.sentinels)
            msg = json.loads(raw)
            if msg.get("method") == "notifications/progress":
                self.progress.append((monotonic(), msg["params"]))
                continue
            return msg

    def request(self, method, params=None, *, error=None):
        self.index += 1
        self.send(dict(jsonrpc="2.0", id=self.index, method=method, params=params or {}))
        reply = self.read()
        assert reply["id"] == self.index
        if error:
            assert reply["error"]["code"] == error, reply
            return reply["error"]
        assert "result" in reply, reply
        return reply["result"]

    def notify(self, method, **params):
        self.send(dict(jsonrpc="2.0", method=method, params=params))

    def init(self, version="2025-11-25"):
        hello = self.request(
            "initialize",
            dict(clientInfo=dict(name="tests", version="1"), protocolVersion=version, capabilities={}),
        )
        self.notify("notifications/initialized")
        return hello

    def call(self, name, args=None, *, rejected=None, token=None):
        params = dict(name="tm1_" + name, arguments=args or {})
        if token is not None:
            params["_meta"] = dict(progressToken=token)
        result = self.request("tools/call", params)
        body = result["structuredContent"]
        assert result["content"] == [dict(type="text", text=encode(body).decode())]
        assert result["isError"] == (not body["ok"])
        if rejected:
            assert body["error"]["code"] == rejected, body
            return body["error"]
        assert body["ok"], body
        return body["data"]

    def wait(self, job, *, state="completed"):
        end = monotonic() + 120
        while True:
            status = self.call("job_status", dict(job_id=job["job_id"]))
            if status["state"] not in ("accepted", "running", "pause_requested", "cancel_requested"):
                assert status["state"] == state, status
                return status
            assert monotonic() < end
            sleep(0.1)

    def run(self, name, **args):
        job = self.call(name, dict(request_id=uid(), **args))
        return self.wait(job)["summary"]

    def close(self):
        self.proc.stdin.close()
        assert self.proc.wait(timeout=45) == 0
        assert self.proc.stderr.read() == b""

    def __enter__(self):
        self.init()
        return self

    def __exit__(self, *args):
        self.close()
