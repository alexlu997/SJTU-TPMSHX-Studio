"""Exercise the native dialogs and seven reference runs in a new portable copy."""
import base64
import ctypes as ct
from ctypes import wintypes as wt
import json
from pathlib import Path
from time import sleep

import installed_checks as win
from reliability import Desktop
from test_engine import HX, SHAPES, field_digest
from tm1.file_io.result_io import load_result
from verify_kit import OUTPUT, REPORTS, copy_stage, sha

MESSAGE = win.api(win.U, 'SendMessageW', ct.c_ssize_t, wt.HWND, wt.UINT, wt.WPARAM, wt.LPCWSTR)
READY = "button('开始计算')&&q('.plan svg')"
MANUAL = "q('[data-grid-mode=manual]')"


def single_thread(ui):
    """Set the exact reference limit in the isolated desktop workspace."""
    ui.js("q('[data-open-settings]').click()")
    ui.until("q('[data-settings-tab=compute][aria-selected=true]')&&q('[data-compute-threads]')")
    if ui.js("q('[data-compute-threads]').value") != '1':
        ui.js("""{const s=q('[data-compute-threads]');s.value='1';
          s.dispatchEvent(new Event('change',{bubbles:true}))}""")
        ui.until("q('[data-save-compute]:enabled')")
        ui.js("q('[data-save-compute]').click()")
        ui.until("text('.settings-dialog').includes('计算设置已保存')")
    ui.js("q('.settings-dialog [aria-label=关闭]').click()")
    ui.until("!q('dialog')")
    value = ui.js("rpc('compute_settings',{request:{action:'read'}})")
    assert value['cpu_limit'] == 1 and value['choice'] == dict(mode='manual', threads=1)


def menu(ui):
    ui.js("q('.project>button').click()")
    ui.until("q('.menu button')")


def filename_edit(hwnd):
    found = []

    @ct.WINFUNCTYPE(wt.BOOL, wt.HWND, wt.LPARAM)
    def check(h, _):
        buf = ct.create_unicode_buffer(32)
        win.U.GetClassNameW(wt.HWND(h), buf, len(buf))
        if (buf.value == 'Edit' and win.U.IsWindowVisible(wt.HWND(h))
                and win.U.GetDlgCtrlID(wt.HWND(h)) in (1148, 1001)):
            found.append(h)
        return True

    win.U.EnumChildWindows(wt.HWND(hwnd), check, 0)
    return found[0] if len(found) == 1 else None


def dialog(ui, save=False, path=None, *, home=False):
    if not home:
        menu(ui)
    action, title = ('export', '另存 JSON · 请选择新文件名') if save else ('import', '导入算例 JSON')
    selector = '[data-home-import]' if home else f'[data-action={action}]'
    ui.js(f"q('{selector}').click()")
    hwnd = win.wait(lambda: win.window(ui.proc.pid, title))
    assert not ui.js("!!q('.menu')")
    if path is not None:
        edit = win.wait(lambda: filename_edit(hwnd))
        sleep(.2)
        assert MESSAGE(edit, 12, 0, str(path.resolve()))
    assert win.post(hwnd, 0x111, 2 if path is None else 1, 0)
    win.wait(lambda: not win.window(ui.proc.pid, title))
    ui.until("!q('.project>button:disabled')||q('.replace-case')")


def capture(ui, name, *, stationary=False):
    folder = OUTPUT / 'screenshots' / ui.suite
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / (name + '.png')
    ui.until("document.visibilityState==='visible'")
    hwnd = win.window(ui.proc.pid)
    if stationary:
        win.wait(lambda: win.unobscured(ui.proc.pid))
    for left, top in [] if stationary else [(250, 180), (660, 190), (360, 460), (990, 450)]:
        assert win.U.SetWindowPos(wt.HWND(hwnd), wt.HWND(-1), left, top, 0, 0, 1)
        sleep(.35)
        if win.unobscured(ui.proc.pid):
            break
    assert win.unobscured(ui.proc.pid)
    data = ui.js(dict(method='Page.captureScreenshot',
                      params=dict(format='png', fromSurface=True, captureBeyondViewport=False)))
    assert win.unobscured(ui.proc.pid)
    path.write_bytes(base64.b64decode(data['data']))
    return dict(name=name, size=ui.js('[innerWidth,innerHeight]'), clear9=True, sha256=sha(path))


def solve(ui, index, config):
    ui.js("click('开始计算')")
    ui.until("q('article .plot canvas,article .scene[data-ready=true]')||q('[role=alert]')", 120)
    assert not ui.js("text('[role=alert]')")
    job = ui.js("q('[data-run]').dataset.job")
    folder = ui.run / 'jobs' / job
    record = json.loads((folder/'job.json').read_text(encoding='utf-8'))
    assert record['args']['config'] == config
    terminal = json.loads((folder/'terminal.json').read_text(encoding='utf-8'))
    result = load_result(Path(terminal['outputs']['result']))
    digest = field_digest(result)
    assert HX[index]['field_sha256'] == digest, (index, digest)
    e = result.metadata['calibration_evidence']
    assert e['stage'] == 'solved' and e['overall']['evidence_sha256'] == HX[index]['evidence_sha256']
    ui.js("click('算例')")
    ui.until(READY)
    return dict(job=job, digest=digest)


def roundtrip(ui, index, shots):
    tid = ('air-2d', 'air-3d', 'shanghai-2d', 'shanghai-3d', 'air-3d', 'shanghai-2d', 'shanghai-3d')[index]
    shape = (*SHAPES, (84, 24), (92, 14, 10))[index]
    grid = list(shape) + ([1] if len(shape) == 2 else [])
    menu(ui)
    ui.js(f"q('[data-template-id={tid}]').click()")
    ui.until(READY+"&&q('[data-grid-mode=auto]')&&!q('.menu')")
    if index == 4:
        ui.js("""click('Diamond');edit(q('[aria-label="A 侧入口温度"]'),420.125);
                 edit(q('[aria-label="B 侧入口温度"]'),320.375)""")
    if index > 4:
        ui.js("document.querySelectorAll('.counts input').forEach((el,i)=>edit(el," + str(grid) + "[i]))")
    ui.until(READY + "&&grid().join()===" + str(grid) + ".join()")
    path = ui.files / f'算例 {index + 1}.json'
    assert not path.exists()
    dialog(ui, True, path)
    ui.until("text('.status')==='已另存 JSON'&&!q('.project b')")
    config = json.loads(path.read_text(encoding='utf-8'))
    assert [config['solver'][k] for k in ('Nx', 'Ny', 'Nz')] == grid
    assert config['flags']['desktop_hx_v1'] and config['df_mode'] == 'experimental'
    assert config['extrap']['allow'] and config['sco2_nu']
    before = solve(ui, index, config)
    dialog(ui, False, path)
    ui.until(READY + '&&' + MANUAL + "&&button('还原文件')")
    assert ui.js('grid()') == grid
    assert ui.js("text('.project strong')") == path.name
    if index == 5:
        shots.append(capture(ui, '02-file-locked'))
        ui.js("click('Diamond')")
        ui.until(READY + "&&text('.tools .muted').includes('Diamond')")
        assert ui.js('grid()') == grid and ui.js('!!' + MANUAL)
        ui.js("click('重算推荐')")
        ui.until(READY + "&&grid().join()==='175,40,1'")
        assert ui.js("!!q('[data-grid-mode=auto]')")
        dialog(ui, False, path)
        ui.until("button('替换草稿')")
        shots.append(capture(ui, '03-replace'))
        ui.js("click('取消')")
        ui.until(READY + "&&grid().join()==='175,40,1'")
        ui.js("click('还原文件')")
        ui.until(READY + "&&grid().join()==='84,24,1'&&" + MANUAL)
    after = solve(ui, index, config)
    assert after['job'] != before['job']
    return dict(index=index, grid=grid, config=sha(path), before=before, after=after)


def boundaries(ui, shots):
    saved = ui.files / '算例 7.json'
    digest = sha(saved)
    doc = json.loads(saved.read_text(encoding='utf-8'))
    form = "[text('.project'),grid(),[...document.querySelectorAll('.number input')].map(e=>e.value)]"
    before = ui.js(form)
    dialog(ui)
    dialog(ui, True)
    dialog(ui, True, saved)
    ui.until("text('[role=alert]').includes('已存在')")
    assert sha(saved) == digest and ui.js(form) == before
    failures = {}
    for key, raw, expected in [
        ('duplicate', b'{"a":[{"x":1,"\\u0078":0}]}', '重复键'),
        ('integer', b'{"a":-9007199254740993}', '整数'),
        ('limit', b' ' * (1024*1024+1), '1 MiB'),
        ('depth', b'[' * 33 + b']' * 33, '32'),
        ('utf8', b'{"x":"\xff"}', 'UTF-8'),
        ('solver', json.dumps({**doc, 'solver': {**doc['solver'], 'Nx': True}}).encode(), 'solver.Nx'),
        ('sco2', json.dumps({**doc, 'fluid_A': {**doc['fluid_A'], 'type': 'sco2', 'P_in_Pa': 7e6}}).encode(), 'fluid_A.P_in_Pa'),
        ('co2', json.dumps({**doc, 'fluid_B': {**doc['fluid_B'], 'type': 'co2', 'T_in_K': 0}}).encode(), 'fluid_B.T_in_K'),
    ]:
        path = ui.files / f'拒绝 {key}.json'
        path.write_bytes(raw)
        dialog(ui, False, path)
        ui.until("!!q('[role=alert]')")
        message = ui.js("text('[role=alert]')")
        assert expected in message and path.read_bytes() == raw and ui.js(form) == before, (key, message)
        failures[key] = message
    shots.append(capture(ui, '04-invalid-inlet'))
    return failures


def custom(ui, shots):
    doc = json.loads((ui.files/'算例 6.json').read_text(encoding='utf-8'))
    doc['fluid_A'], doc['fluid_B'] = doc['fluid_B'], doc['fluid_A']
    doc['fluid_A'].pop('u_mps')
    doc['fluid_A']['mass_flow_kg_s'] = .025
    doc['solver']['outer_tol_K'] = .009876543210987
    source = ui.files/'水和空气 自定义.json'
    source.write_text(json.dumps(doc), encoding='utf-8-sig')
    original = sha(source)
    ui.js("edit(q('.counts input'),90)")
    ui.until(READY + "&&q('.project b')")
    dialog(ui, False, source)
    ui.until("button('替换草稿')")
    ui.js("click('替换草稿')")
    ui.until(READY + '&&' + MANUAL + "&&text('.project').includes('水–空气')")
    assert ui.js("text('footer').includes('入口 A · 水')&&text('footer').includes('入口 B · 空气')")
    assert ui.js("""q('[aria-label="A 侧入口质量流量"]').value""") == '0.025'
    shots.append(capture(ui, '05-custom-flow'))
    out = ui.files/'自定义 另存.json'
    dialog(ui, True, out)
    ui.until("text('.status')==='已另存 JSON'")
    exported = json.loads(out.read_text(encoding='utf-8'))
    assert exported['solver'] == doc['solver'] and exported['fluid_A']['mass_flow_kg_s'] == .025
    assert sha(source) == original
    return dict(source=original, exported=sha(out), flow=exported['fluid_A']['mass_flow_kg_s'])


def main():
    ui = Desktop(copy_stage('免安装 算例往返'), suite='roundtrip')
    report = dict(passed=False, cases=[], screenshots=[])
    REPORTS.mkdir(exist_ok=True)
    try:
        ui.start()
        single_thread(ui)
        shots = report['screenshots']
        menu(ui)
        shots.append(capture(ui, '01-menu'))
        ui.js("q('.project>button').click()")
        ui.until("!q('.menu')")
        for index in range(len(HX)):
            row = roundtrip(ui, index, shots)
            report['cases'].append(row)
            print(row, flush=True)
        report['failures'] = boundaries(ui, shots)
        report['custom'] = custom(ui, shots)
        report['close'] = ui.stop()
        report['passed'] = True
    finally:
        ui.cleanup()
        (REPORTS/'roundtrip.json').write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding='utf-8')


if __name__ == '__main__':
    main()
