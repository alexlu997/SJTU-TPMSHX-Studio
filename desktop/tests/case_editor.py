"""Exercise the case editor in a separate, verified portable copy."""
import ctypes as ct
from ctypes import wintypes as wt
import json
from pathlib import Path
from time import sleep

import installed_checks as win
from case_roundtrip import MANUAL, READY, capture, dialog, menu, single_thread
from reliability import Desktop
from test_engine import compare_config
from tm1.file_io.config_io import load_config
from verify_kit import OUTPUT, REPORTS, copy_stage, sha

APPLY = "q('[data-apply].primary:enabled')"
CLEAN = "q('[data-apply]:disabled:not(.primary)')&&text('.edit-status').startsWith('网格 · ')"
SAMPLES = OUTPUT / 'samples'


def press(ui, selector):
    ui.js(f"q('{selector}').click()")


def group(ui, name):
    press(ui, f'[data-group={name}]')
    ui.until(f"""q('[data-group={name}][aria-pressed=true]')""")


def field(ui, key, value):
    ui.js(f"""edit(q('[data-field="{key}"]'),{json.dumps(value)})""")


def entry(ui, page):
    press(ui, f'[data-edit={page}]')
    ui.until(CLEAN)
    assert ui.js("!!button('开始计算')&&!text('.edit-title').includes('未应用')&&!text('.status').includes('未应用')")


def preset(ui, name):
    menu(ui)
    press(ui, f'[data-template-id={name}]')
    ui.until(READY+"&&!q('.menu')&&q('[data-grid-mode=auto]')")


def option(ui, label, number):
    ui.js(f"""q('[aria-label="{label}"]').querySelectorAll('button')[{number}].click()""")


def key(ui, name, shift=False, ctrl=False):
    for event in ['keyDown', 'keyUp']:
        ui.js(dict(method='Input.dispatchKeyEvent', params=dict(
            type=event, key=name, code=name, modifiers=8 if shift else 2 if ctrl else 0,
            windowsVirtualKeyCode={'Escape': 27, 'Tab': 9, 'Enter': 13}[name])))


def apply(ui):
    ui.until(APPLY)
    press(ui, '[data-apply]')
    ui.until(READY+"&&!q('.case-editor')")


def save(ui, name):
    path = SAMPLES / (name+'.json')
    assert not path.exists()
    dialog(ui, True, path)
    ui.until("text('.status')==='已另存 JSON'&&!q('.project b')")
    return path, json.loads(path.read_text(encoding='utf-8'))


def compare_run(ui, path, expected):
    ui.js("click('开始计算')")
    ui.until("q('article .plot canvas,article .scene[data-ready=true]')||q('[role=alert]')", 120)
    assert not ui.js("text('[role=alert]')")
    job = ui.js("q('[data-run]').dataset.job")
    folder = ui.run/'jobs'/job
    submitted = json.loads((folder/'job.json').read_text(encoding='utf-8'))['args']['config']
    assert submitted == expected, (submitted, expected)
    terminal = json.loads((folder/'terminal.json').read_text(encoding='utf-8'))
    output = Path(terminal['outputs']['result']).parent
    direct, saved, metrics, design, digest, arrays = compare_config(output, load_config(path))
    ui.js("click('算例')")
    ui.until(READY)
    return dict(job=job, sha256=sha(path), digest=digest, shape=direct.fields['Ta'].shape,
                fields=len(saved.fields), design=len(arrays), metrics=len(metrics.metrics),
                qualification=design['status'], heatUnit=metrics.metrics['Q'].spec.unit)


def inlet_and_grid(ui, report):
    before = set((ui.run / 'jobs').glob('*'))
    preset(ui, 'air-2d')
    entry(ui, 'fluid-B')
    pressure = 'fluid_B.P_in_Pa'
    raw = '101.32500100'
    field(ui, pressure, raw)
    press(ui, '[data-fluid=sco2]')
    ui.until("q('[data-typical]')&&text('.inlet-fix').includes('10,000 kPa')")
    current = """q('[data-field="fluid_B.P_in_Pa"]').value"""
    temperature = """q('[data-field="fluid_B.T_in_K"]').value"""
    initial = ui.js(temperature)
    assert ui.js(current) == raw
    press(ui, '[data-typical]')
    ui.until(APPLY)
    assert ui.js(current) == '10000' and ui.js(temperature) == initial
    press(ui, '[data-undo-typical]')
    ui.until("q('[data-typical]')")
    assert ui.js(current) == raw and ui.js(temperature) == initial
    field(ui, 'fluid_B.T_in_K', '250.00')
    ui.until("text('.inlet-fix').includes('360 K')&&text('.inlet-fix').includes('10,000 kPa')")
    press(ui, '[data-typical]')
    ui.until(APPLY)
    assert ui.js(current) == '10000' and ui.js(temperature) == '360'
    press(ui, '[data-cancel]')
    ui.until(READY)
    preset(ui, 'shanghai-3d')
    assert ui.js('grid()') == [53, 24, 24]
    press(ui, '[data-grid-tier=shanghai-500k]')
    ui.until(READY+"&&text('[data-grid-mode=manual]').includes('手动锁定 · 500,000 格')")
    assert ui.js('grid()') == [200, 50, 50]
    preset(ui, 'air-3d')
    assert ui.js("!q('dialog')&&!q('[data-grid-tier]')")
    press(ui, '[data-undo-switch]')
    ui.until(READY+"&&text('[data-grid-mode=manual]').includes('500,000 格')&&!q('[data-undo-switch]')")
    assert ui.js('grid()') == [200, 50, 50]
    ui.js("click('重算推荐')")
    ui.until(READY+"&&q('[data-grid-mode=auto]')&&grid().join()==='53,24,24'")
    assert set((ui.run / 'jobs').glob('*')) == before
    preset(ui, 'shanghai-2d')
    report['inletAndGrid'] = True


def flows(ui, report):
    report['screenshots'].append(capture(ui, '10-inspector'))
    entry(ui, 'fluid-A')
    masses = []
    for idx, side in enumerate('AB'):
        option(ui, '流体侧', idx)
        ui.until("q('[data-flow=mass]:enabled')")
        value = float(ui.js("q('[data-derived]').dataset.derived"))
        masses.append(value)
        assert abs(value - [.02276073333333331, .08647227809999918][idx]) < 1e-14
        press(ui, '[data-flow=mass]')
        ui.until(APPLY+f"""&&q('[data-field="fluid_{side}.mass_flow_kg_s"]')""")
    option(ui, '流体侧', 0)
    ui.until("""q('[data-field="fluid_A.mass_flow_kg_s"]')""")
    report['screenshots'].append(capture(ui, '11-mass-flow'))
    speed = float(ui.js("q('[data-derived]').dataset.derived"))
    assert abs(speed-22.058558981502337) < 1e-12
    press(ui, '[data-flow=velocity]')
    ui.until(APPLY+"""&&q('[data-field="fluid_A.u_mps"]')""")
    assert float(ui.js("""q('[data-field="fluid_A.u_mps"]').value""")) == speed
    # The next edit must invalidate the conversion before the debounced RPC.
    pressure = ui.js("""q('[data-field="fluid_A.P_in_Pa"]').value""")
    field(ui, 'fluid_A.P_in_Pa', 115)
    assert ui.js("!q('[data-derived]')&&!!q('[data-flow=mass]:disabled')")
    ui.until(APPLY)
    assert float(ui.js("q('[data-derived]').dataset.derived")) != masses[0]
    field(ui, 'fluid_A.P_in_Pa', pressure)
    ui.until(APPLY)
    press(ui, '[data-flow=mass]')
    apply(ui)
    path, doc = save(ui, '上海 双侧质量流量')
    expected = json.loads(path.read_text(encoding='utf-8'))
    entry(ui, 'domain')
    press(ui, '[data-clear-depth]')
    ui.until("q('[data-confirm]:enabled')")
    press(ui, '[data-decline]')
    ui.until(CLEAN)
    assert ui.js("""q('[data-field="geometry.Lz_m"]').value""") == '42'
    press(ui, '[data-clear-depth]')
    press(ui, '[data-confirm]')
    ui.until(APPLY)
    group(ui, 'fluid')
    for i, side in enumerate('AB'):
        option(ui, '流体侧', i)
        assert ui.js("!!q('[data-flow=mass]:disabled')")
        u = float(ui.js(f"""q('[data-field="fluid_{side}.u_mps"]').value"""))
        expected[f'fluid_{side}']['u_mps'] = u
        assert doc[f'fluid_{side}']['mass_flow_kg_s'] > 0
    press(ui, '[data-cancel]')
    ui.until(READY)
    result = compare_run(ui, path, expected)
    assert result['heatUnit'] == 'W/m'
    report['mass'] = dict(masses=masses, speed=speed, run=result)


def directions(ui, count, report):
    for d in range(count):
        option(ui, '流向', d)
        if ui.js("!!q('[data-confirm]')"):
            press(ui, '[data-confirm]')
        ui.until(("("+CLEAN+")" if d == 0 else APPLY)+"&&q('[data-face]')")
        ports = ui.js("""[...document.querySelectorAll('[data-face]')].slice(0,2)
            .map(e=>[e.dataset.face,JSON.parse(e.dataset.range)])""")
        axis = 'xyz'[d//2]
        faces = [axis+'_min', axis+'_max']
        assert [p[0] for p in ports] == (faces[::-1] if d % 2 else faces)
        assert all(set(p[1]) == set('xyz'[:count//2])-{axis} for p in ports)
        report['directions'].append(dict(dimension=count//2, direction=d, ports=ports))


def dimensions(ui, report):
    preset(ui, 'air-2d')
    entry(ui, 'fluid-A')
    assert ui.js("!!q('[data-flow=mass]:disabled')&&text('.editor-body').includes('请先填写物理深度')")
    group(ui, 'ports')
    directions(ui, 4, report)
    option(ui, '流向', 0)
    press(ui, '[data-confirm]')
    press(ui, '[data-field="bc_A.uniform_inlet_2d"]')
    group(ui, 'domain')
    option(ui, '求解维度', 1)
    press(ui, '[data-decline]')
    group(ui, 'ports')
    assert ui.js("""q('[data-field="bc_A.uniform_inlet_2d"]').checked""")
    group(ui, 'domain')
    option(ui, '求解维度', 1)
    press(ui, '[data-confirm]')
    ui.until("q('[data-locate]')&&q('[data-apply]:disabled')")
    field(ui, 'geometry.Lz_m', 36)
    ui.until(APPLY)
    report['screenshots'].append(capture(ui, '12-domain'))
    apply(ui)
    assert ui.js("grid()[2]>1&&!!q('[data-grid-mode=auto]')")
    _, doc = save(ui, '空气 升维')
    assert not doc['bc_A']['uniform_inlet_2d'] and doc['geometry']['Lz_m'] == .036
    assert doc['bc_A']['dir'] == 0 and doc['bc_A']['in_z_w'] is None
    report['auto3D'] = ui.js('grid()')


def z_ports(ui, report):
    preset(ui, 'air-3d')
    entry(ui, 'ports')
    directions(ui, 6, report)
    option(ui, 'bc_A.in', 1)
    option(ui, 'bc_A.in_z', 1)
    ui.until(APPLY)
    assert ui.js("""text('[data-port-window="bc_A.in_z"]').includes('Y 轴')""")
    ports = ui.js("""[...document.querySelectorAll('[data-face]')].slice(0,2)
        .map(e=>[e.dataset.face,JSON.parse(e.dataset.range)])""")
    assert ports[0][0] == 'z_max' and ports[1][0] == 'z_min'
    for axis, length in [('x', .06), ('y', .03)]:
        assert ports[1][1][axis] == [0, length]
        assert abs(ports[0][1][axis][0]-length/4) < 1e-14
        assert abs(ports[0][1][axis][1]-length*.75) < 1e-14
    report['local'] = ports
    field(ui, 'bc_A.in_z_w', '0.0001')
    ui.until("q('[data-locate]')&&q('[data-apply]:disabled')")
    press(ui, '[data-locate]')
    ui.until("document.activeElement.dataset.field==='bc_A.in_z_w'")
    report['zeroCoverage'] = ui.js("text('[data-locate]')")
    field(ui, 'bc_A.in_z_w', '15')
    ui.until(APPLY)
    ui.js("q('.editor-body').scrollTop=0")
    report['screenshots'].append(capture(ui, '13-z-local'))
    ui.js("click('TPMS 晶格')")
    ui.until("q('.scene[data-ready=true]')&&+q('.scene').dataset.triangles>0")
    report['lattice'] = int(ui.js("q('.scene').dataset.triangles"))
    report['screenshots'].append(capture(ui, '14-z-lattice'))
    ui.js("click('端口布局')")
    apply(ui)
    path, doc = save(ui, '空气 三维负Z局部入口')
    assert doc['bc_A']['dir'] == 5 and doc['bc_A']['out_w'] == .06
    report['zRun'] = compare_run(ui, path, doc)
    dialog(ui, False, path)
    ui.until(READY+'&&'+MANUAL)
    original = ui.js('grid()')
    entry(ui, 'domain')
    option(ui, '求解维度', 0)
    assert ui.js("!!q('[data-confirm]:disabled')")
    report['screenshots'].append(capture(ui, '15-reset-z'))
    press(ui, '[data-decline]')
    assert ui.js("q('[data-face]').dataset.face==='z_max'")
    option(ui, '求解维度', 0)
    ui.js("""{const sel=q('[data-reset-side=A]');sel.value='2';sel.dispatchEvent(new Event('change',{bubbles:true}))}""")
    press(ui, '[data-confirm]')
    ui.until(APPLY)
    assert ui.js("q('[data-face]').dataset.face==='y_min'")
    field(ui, 'geometry.L_dom_m', 20)
    ui.until("q('[data-locate]')&&q('[data-apply]:disabled')")
    press(ui, '[data-locate]')
    ui.until("""document.activeElement.dataset.field==='bc_A.in_w'""")
    field(ui, 'bc_A.in_w', 12)
    field(ui, 'bc_A.in_ctr', 10)
    apply(ui)
    assert ui.js('grid()') == original[:2]+[1]
    _, flat = save(ui, '空气 降维锁定')
    assert flat['geometry']['Lz_m'] == .03 and flat['bc_A']['in_z_ctr'] is None
    assert flat['bc_A']['out_w'] == .02 and flat['bc_A']['out_ctr'] == .01
    entry(ui, 'domain')
    option(ui, '求解维度', 1)
    assert ui.js("!!q('[data-apply]:disabled')")
    field(ui, 'solver.Nz', 9)
    apply(ui)
    assert ui.js('grid()') == original[:2]+[9] and ui.js('!!'+MANUAL)
    report['locked3D'] = ui.js('grid()')


def solver(ui, report):
    preset(ui, 'air-2d')
    entry(ui, 'solver')
    field(ui, 'solver.max_iter_simple', 321)
    field(ui, 'solver.max_outer_ltne', 12)
    press(ui, '[data-default="solver.max_outer_ltne"]')
    field(ui, 'solver.outer_tol_K', '.009876543210987')
    assert ui.js("""!q('[data-field="extrap.allow"],[data-field="df_mode"]')""")
    press(ui, '.advanced summary')
    for name, value in [('mom_tol', .00032), ('mass_local_tol', .00031), ('mass_global_tol', .00034),
                        ('simple_velocity_relaxation', .81), ('T_s_init_K', 325)]:
        field(ui, 'solver.'+name, value)
    field(ui, 'solver.model_h_max_iterations', 7)
    field(ui, 'solver.ltne_enthalpy_outer', 4)
    ui.until("q('[data-locate]')&&q('[data-apply]:disabled')")
    press(ui, '[data-default="solver.ltne_enthalpy_outer"]')
    ui.until(APPLY)
    report['screenshots'].append(capture(ui, '16-solver'))
    group(ui, 'fluid')
    option(ui, '流体侧', 1)
    press(ui, '[data-fluid=water]')
    field(ui, 'fluid_B.P_in_Pa', '194.125')
    apply(ui)
    path, doc = save(ui, '空气与水 求解控制')
    s = doc['solver']
    assert s['max_iter_simple'] == 321 and s['outer_tol_K'] == .009876543210987
    assert s['max_outer_ltne'] is None and s['ltne_enthalpy_outer'] is None
    assert doc['extrap']['allow'] and s['model_h_max_iterations'] == 7
    assert doc['flags']['desktop_hx_v1'] and doc['df_mode'] == 'experimental' and doc['sco2_nu']
    assert [s[k] for k in ('mom_tol', 'mass_local_tol', 'mass_global_tol', 'simple_velocity_relaxation',
                           'T_s_init_K')] == [.00032, .00031, .00034, .81, 325]
    assert doc['fluid_B']['type'] == 'water' and doc['fluid_B']['P_in_Pa'] == 194125
    dialog(ui, False, path)
    ui.until(READY+'&&'+MANUAL)
    again, imported = save(ui, '空气与水 再导出')
    assert doc == imported and sha(path) == sha(again)
    report['solver'] = dict(sha256=sha(again), solver=s)


def resize(ui, w, h):
    hwnd = wt.HWND(win.window(ui.proc.pid))
    bounds = wt.RECT()
    assert win.U.GetWindowRect(hwnd, ct.byref(bounds))
    old_w, old_h = ui.js('[innerWidth,innerHeight]')
    assert win.U.SetWindowPos(hwnd, wt.HWND(-1), 250, 180,
                              w + bounds.right - bounds.left - old_w, h + bounds.bottom - bounds.top - old_h, 0)
    ui.until(f'innerWidth==={w}&&innerHeight==={h}')
    sleep(.25)


def layouts(ui, report):
    entry(ui, 'domain')
    field(ui, 'geometry.k_s_W_mK', '15.123456789')
    ui.until(APPLY)
    assert ui.js("text('.edit-title').includes('未应用')&&text('.status')==='预览未应用'&&!button('开始计算')")
    report['readOnlyThenDirty'] = True
    for width, scale in [(940, 1), (1024, 1.5), (1040, 1), (1041, 2), (1119, 1),
                         (1120, 1), (1161, 1), (1300, 2), (2560, 1)]:
        ui.js(dict(method='Emulation.setDeviceMetricsOverride', params=dict(
            width=width, height=610 if width < 1200 else 760, deviceScaleFactor=scale, mobile=False)))
        ui.until(f"innerWidth==={width}&&devicePixelRatio==={scale}&&document.querySelectorAll('dialog[open]').length==={int(width < 1120)}")
        sleep(.2)
        for page in ['domain', 'ports', 'fluid', 'solver']:
            group(ui, page)
            if page == 'domain':
                assert ui.js("""q('[data-field="geometry.k_s_W_mK"]').value""") == '15.123456789'
            if page == 'solver':
                press(ui, '.advanced summary')
            row = ui.js("""[...document.querySelectorAll('aside,.case-editor,.editor-body,.edit-tabs,.edit-title,.edit-actions,.edit-choice,.edit-bottom')]
                .map(e=>[e.className,e.clientWidth,e.scrollWidth])""")
            assert row and all(r[1] >= r[2] > 0 for r in row), (width, page, row)
            assert ui.js("!button('开始计算')&&q('[data-apply]').getBoundingClientRect().bottom<=innerHeight")
            report['layout'].append(dict(width=width, dpr=scale, group=page, widths=row))
    ui.js(dict(method='Emulation.clearDeviceMetricsOverride', params={}))
    resize(ui, 940, 610)
    ui.until("q('.drawer[open] [data-back]')")
    group(ui, 'domain')
    ui.js("q('[data-back]').focus()")
    key(ui, 'Tab')
    ui.until("document.activeElement.dataset.group==='domain'")
    key(ui, 'Tab', True)
    ui.until("document.activeElement===q('[data-back]')")
    key(ui, 'Escape')
    ui.until("q('[data-continue]')&&q('dialog[open]')")
    press(ui, '[data-continue]')
    ui.js("q('dialog').click()")
    ui.until("q('[data-continue]')&&q('dialog[open]')")
    press(ui, '[data-continue]')
    report['screenshots'].append(capture(ui, '17-narrow-drawer'))
    group(ui, 'ports')
    report['screenshots'].append(capture(ui, '18-narrow-ports'))
    press(ui, '[data-back]')
    press(ui, '[data-discard]')
    ui.until("document.activeElement===q('[data-edit=domain]')")
    assert ui.js("!q('.project b')")
    ui.js("q('dialog').click()")
    ui.until("!q('dialog')")
    ui.js("button('检查器').focus();click('检查器')")
    ui.until("q('dialog [data-edit=domain]')")
    key(ui, 'Escape')
    ui.until("!q('dialog')&&document.activeElement===button('检查器')")
    resize(ui, 1300, 760)
    entry(ui, 'domain')
    field(ui, 'geometry.L_dom_m', '184')
    group(ui, 'fluid')
    field(ui, 'fluid_A.T_in_K', '6e')
    assert ui.js("!!q('[data-apply]:disabled')&&!button('开始计算')")
    field(ui, 'fluid_A.T_in_K', '611.375')
    group(ui, 'domain')
    ui.until(APPLY)
    menu(ui)
    press(ui, '[data-template-id=air-3d]')
    ui.until("q('[data-continue]')")
    press(ui, '[data-continue]')
    ui.js("""q('[data-field="geometry.L_dom_m"]').focus()""")
    key(ui, 'Enter', ctrl=True)
    assert ui.js("!!q('[data-apply]:enabled')&&!button('开始计算')")
    key(ui, 'Enter')
    ui.until(READY+"&&q('.project b')")
    assert ui.js("""q('[aria-label="A 侧入口温度"]').value""") == '611.375'
    report['keyboard'] = ['Tab', 'Shift+Tab', 'Escape', 'Enter', 'overlay', 'source', 'focus']


def reconnect(ui, report):
    entry(ui, 'fluid-B')
    field(ui, 'fluid_B.T_in_K', 303.5)
    ui.until(APPLY)
    win.kill_worker(ui.worker, ui.proc.pid, ui.app_root)
    ui.until("button('重新连接')&&!button('开始计算')")
    ui.js("click('重新连接')")
    ui.until(APPLY)
    assert ui.js("""q('[data-field="fluid_B.T_in_K"]').value""") == '303.5'
    ui.identify()
    ui.worker, = win.children(ui.proc.pid)
    ui.pids.add(ui.worker)
    apply(ui)
    assert ui.js("""q('[aria-label="B 侧入口温度"]').value""") == '303.5'
    report['reconnected'] = ui.worker


def main():
    ui = Desktop(copy_stage('免安装 编辑'), suite='editor')
    report = dict(passed=False, directions=[], layout=[], screenshots=[])
    REPORTS.mkdir(exist_ok=True)
    SAMPLES.mkdir(exist_ok=True)
    try:
        ui.start()
        single_thread(ui)
        for check in [inlet_and_grid, flows, dimensions, z_ports, solver, layouts, reconnect]:
            print('Check', check.__name__, flush=True)
            check(ui, report)
        report['close'] = ui.stop()
        report['passed'] = True
    except Exception:
        if ui.probe:
            print(ui.js("[text('header'),text('aside'),text('[role=alert]'),text('footer')]"))
        raise
    finally:
        ui.cleanup()
        (REPORTS/'editor.json').write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding='utf-8')
    print('PASS', report['close'])


if __name__ == '__main__':
    main()
