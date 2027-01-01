import json
import struct

import pytest
from tm1.applications.protocol.catalog import Catalog
from tm1.applications.protocol.framing import FrameDecoder, MAX_FRAME, ProtocolError, encode
from tm1.data_types import compute_config as configs

from .client import HELLO, worker

@pytest.mark.parametrize('sign', [1, -1])
def test_integer_range_is_identical_on_both_ends(sign):
    message = {'jsonrpc': '2.0', 'id': 'a', 'result': [{'count': sign * 10**308}]}
    reply, = FrameDecoder().feed(encode(message))
    assert reply == message and type(reply['result'][0]['count']) is int

    message['result'][0]['count'] = sign * 10**309
    with pytest.raises(ValueError, match='JSON number must be finite'):
        encode(message)
    payload = json.dumps(message).encode('utf-8')
    with pytest.raises(ProtocolError, match='JSON number must be finite'):
        list(FrameDecoder().feed(struct.pack('>I', len(payload)) + payload))


def test_boolean_fields_keep_their_json_type():
    reply, = FrameDecoder().feed(encode(dict(flags=[True, False], count=1)))
    assert reply['flags'][0] is True and reply['flags'][1] is False
    assert type(reply['count']) is int


def test_fragmented_and_maximum_frame():
    frame = encode('a' * (MAX_FRAME - 2))
    decoder = FrameDecoder()
    assert len(frame) == MAX_FRAME + 4
    for chunk in (frame[:1], frame[1:3], frame[3:16]):
        assert list(decoder.feed(chunk)) == []
    exact_integer = 2**53 + 1
    assert list(decoder.feed(frame[16:] + encode('水') + encode(exact_integer))) == [
        'a' * (MAX_FRAME - 2), '水', exact_integer]
    decoder.finish()
    with pytest.raises(ProtocolError):
        encode('x' * MAX_FRAME)
    with pytest.raises(ValueError):
        encode(float('nan'))

@pytest.mark.parametrize('payload,number,code', [
    (b'', -32600, 'protocol.bad_frame'), (MAX_FRAME + 1, -32600, 'protocol.frame_too_large'),
    (None, -32600, 'protocol.bad_frame'), (b'"\xff"', -32700, 'protocol.bad_frame'),
    (b'1e400', -32700, 'protocol.bad_frame'), (b'NaN', -32700, 'protocol.bad_frame'),
    (b'1' + b'0' * 400, -32700, 'protocol.bad_frame'),
    (b'42', -32600, 'protocol.bad_frame'), (b'{"jsonrpc":"2.0","method":"sys.shutdown"}', -32600, 'protocol.bad_frame'),
])
def test_client_channel_errors_close(tmp_path, payload, number, code):
    with worker(tmp_path) as client:
        if payload is None:
            data = b'\x00\x00\x00\x02x'
        elif isinstance(payload, int):
            data = struct.pack('>I', payload)
        else:
            data = struct.pack('>I', len(payload)) + payload
        client.process.stdin.write(data)
        client.process.stdin.close()
        msg = client.validate(client.read_frame())
        assert msg['id'] is None
        assert (msg['error']['code'], msg['error']['data']['code']) == (number, code)
        assert client.process.wait(timeout=10) == 2

def test_unknown_method_invalid_arguments_and_version(tmp_path):
    with worker(tmp_path) as client:
        for method, params, number in [('child.ready', {}, -32601), ('protocol.hello', {'client': True}, -32602),
                                       ('protocol.hello', dict(HELLO, protocols=['old']), -32000)]:
            identifier = client.send(method, params)
            msg = client.validate(client.read_frame())
            assert msg['id'] == identifier and msg['error']['code'] == number
            if number == -32601:
                assert msg['error']['data']['code'] == 'protocol.invalid_arguments'
            if number == -32602:
                assert msg['error']['data']['details']['path'].startswith('params')
        assert msg['error']['data']['code'] == 'protocol.version_unsupported'
        assert client.process.wait(timeout=10) == 2

def test_catalog_handlers_and_validation():
    catalog = Catalog()
    assert set(catalog.operations) == {
        'protocol.hello', 'model.tpms_geometry', 'model.suggest_grid',
        'model.tpms_point', 'case.normalize_config', 'case.resolve_inlet_flow',
        'case.preflight', 'case.preview_grid', 'case.suggest_grid_from_config',
        'geometry.export_lattice_mesh', 'design.sensitivity_sweep',
        'optimization.load_design', 'job.submit', 'job.status', 'job.events',
        'job.pause', 'job.cancel', 'result.export_field_block',
        'result.export_field_group', 'result.export_surface_mesh',
        'result.release_block',
    }
    desktop = Catalog(desktop_history=True)
    assert set(desktop.operations) == (set(catalog.operations) - {'job.submit', 'optimization.load_design'}) | {
        'study.caps', 'study.list', 'study.open', 'study.status', 'study.detail',
        'study.lookup', 'study.submit', 'study.control', 'study.publish_ack',
        'history.compute_settings', 'history.thread_list', 'history.thread_open', 'history.batch',
        'history.list', 'history.lookup', 'history.open', 'history.report_facts', 'history.parameters',
        'history.rebuild', 'history.resume_check', 'history.set_hidden', 'history.submit',
    }
    for method in desktop.operations:
        assert callable(desktop.handler(method))
    assert catalog.routes == [
        'optimization.export_ntop', 'optimization.fine_check', 'optimization.repeat',
        'optimization.resume', 'optimization.study', 'quick_design.search', 'run.full', 'run.resume',
    ]
    for method in [*catalog.operations, *catalog.routes]:
        assert callable(catalog.handler(method))
    config = configs.ComputeConfig().to_dict()
    catalog.validate('case.preflight', 'params', {'config': config})
    with pytest.raises(ProtocolError):
        catalog.validate('case.preflight', 'params', {})
    with pytest.raises(ProtocolError):
        catalog.validate('case.preflight', 'params', {'config': {'x': float('nan')}})


def test_notebook_contract_is_closed_and_desktop_only():
    import json
    from pathlib import Path
    from tm1.applications.worker.study_protocol import SCHEMA, MESSAGES, validate, validate_request

    fixtures = Path(__file__).parent / "fixtures" / "study_v1"
    desktop = Catalog(desktop_history=True, desktop_hx=True)
    private = {"study.ntop_" + method for method in ("bind", "publish_ack", "recover")}
    assert private.issubset(desktop.operations)
    assert "job.submit" not in desktop.operations
    assert set(SCHEMA["NtopError"].split("|")).issubset(MESSAGES)
    for method in private:
        assert callable(desktop.handler(method))
        with pytest.raises(ProtocolError):
            desktop.validate(method, "params", {"request": None})
    for kind, name in (("ntop_check", "NtopCheck"), ("ntop_build", "NtopBuild")):
        fixture = json.loads((fixtures / f"{kind}.json").read_bytes())["request"]
        validate(fixture, name, "request")
        expected = dict(SCHEMA[name])
        task = dict(fixture)
        for field in ("v", "request_id"):
            expected.pop(field)
            task.pop(field)
        assert SCHEMA["Task"]["@kind"][kind] == expected
        task.update(kind=kind)
        req = dict(v=1, op="submit", request_id=fixture["request_id"], task=task)
        desktop.validate("study.submit", "params", dict(request=req))
        for cat in [Catalog(), Catalog(desktop_history=True), Catalog(desktop_hx=True)]:
            assert private.isdisjoint(cat.operations)
            with pytest.raises(ProtocolError):
                cat.validate("study.submit", "params", dict(request=req))
        wrong = [dict(task, target={"stage": "phase_ntop", "t_shell_mm": 1}),
                 dict(task, target={"stage": "shell_ntop", "t_shell_mm": 0.2}),
                 dict(task, target={"stage": "shell_ntop", "t_shell_mm": True}),
                 dict(task, origin="hidden"), dict(task, token="hidden"), dict(task, profile_revision=1)]
        if kind == "ntop_build":
            wrong.extend([dict(task, mode="local"), {k: v for k, v in task.items() if k != "confirmed_transfer_sha256"}])
        for bad in wrong:
            with pytest.raises(ProtocolError):
                validate_request("study.submit", dict(req, task=bad))
    ack = json.loads((fixtures / "ntop_build_ack.json").read_bytes())["request"]
    validate_request("study.ntop_publish_ack", ack)
    for bad in (dict(ack, outcome="unknown"), dict(ack, receipt_sha256=None), dict(ack, tree_sha256="A"*64)):
        with pytest.raises(ProtocolError):
            validate_request("study.ntop_publish_ack", bad)
    for op in ("publish_ack", "ntop_bind", "ntop_recover"):
        with pytest.raises(ProtocolError):
            validate_request("study." + op, ack)

    binding = dict(v=1, session_id="desktop", generation=1, request_id=req["request_id"], mode="remote",
                   profile_id=fixture["profile_id"], profile_revision=1, origin="https://workstation.invalid",
                   token="sample-test-only", allow_tailscale_http=False)
    validate_request("study.ntop_bind", binding)
    for bad in (dict(binding, token="invalid\r\n"), dict(binding, token=7), dict(binding, origin="http://127.0.0.1"),
                dict(binding, path="x"), dict(binding, profile_revision=True), dict(binding, origin="https://w/p")):
        with pytest.raises(ProtocolError):
            validate_request("study.ntop_bind", bad)
