"""Check real-gas editing, model changes and refusals in an isolated portable copy."""
from time import perf_counter, sleep

from case_editor import APPLY, READY, capture, dialog, entry, field, option, preset, press
from gas_cases import fixture, phase_vectors, read, write
from gas_matrix import clean, elapsed, exercise, launch, open_document, positive
from verify_kit import REPORTS, sha


def layout(ui, report):
    for width, scale in [(940, 1), (1024, 1.5), (1040, 1), (1041, 2), (1119, 1),
                         (1120, 1), (1161, 1), (1300, 2), (2560, 1)]:
        ui.js(dict(method='Emulation.setDeviceMetricsOverride', params=dict(
            width=width, height=610 if width < 1200 else 760, deviceScaleFactor=scale, mobile=False)))
        ui.until(f"innerWidth==={width}&&devicePixelRatio==={scale}&&document.querySelectorAll('dialog[open]').length==={int(width < 1120)}")
        sleep(.2)
        rows = ui.js("""[...document.querySelectorAll('aside,.case-editor,.editor-body,.edit-tabs,.edit-title,.edit-actions,.edit-choice,.edit-bottom')]
            .map(e=>[e.className,e.clientWidth,e.scrollWidth])""")
        assert rows and all(r[1] >= r[2] > 0 for r in rows), (width, rows)
        assert ui.js("!button('开始计算')&&q('[data-apply]').getBoundingClientRect().bottom<=innerHeight")
        report['layout'].append(dict(width=width, dpr=scale, widths=rows))
    ui.js(dict(method='Emulation.clearDeviceMetricsOverride', params={}))
    ui.until("!q('dialog')")


def grids(ui, report):
    for topology, wall, tpms, co2 in [
        ('Gyroid', .4, '146 × 34', '145 × 33'), ('Diamond', .6, '218 × 50', '219 × 51'),
        ('Gyroid', .6, '17 × 17 × 17', '17 × 17 × 17'),
    ]:
        volume = '17 ×' in tpms
        preset(ui, 'air-3d' if volume else 'air-2d')
        if not volume:
            ui.js(f"""click('{topology}');edit(q('[aria-label="胞元尺寸"]'),6);edit(q('[aria-label="壁厚"]'),{wall})""")
            ui.until(READY+"&&grid().join()==='"+tpms.replace(' × ', ',')+",1'")
        entry(ui, 'fluid-A')
        for index, side in enumerate('AB'):
            option(ui, '流体侧', index)
            field(ui, f'fluid_{side}.P_in_Pa', 12000)
            field(ui, f'fluid_{side}.T_in_K', 350 if index == 0 else 320)
            for gas, shape in [('sco2', tpms), ('co2', co2), ('sco2', tpms)]:
                press(ui, f'[data-fluid={gas}]')
                ui.until(APPLY+f"&&text('.edit-status')==='网格 · {shape}'&&q('[data-fluid={gas}][aria-pressed=true]')")
                assert ('7.9–16' in ui.js("text('.editor-body')")) == (gas == 'sco2')
                report['grids'].append(dict(side=side, gas=gas, shape=shape, topology=topology))
                if not volume:
                    assert ui.js("!!q('[data-flow=mass]:disabled')&&text('.editor-body').includes('请先填写物理深度')")
                elif index == 1 and gas == 'co2':
                    layout(ui, report)
                    report['screenshots'].append(capture(ui, '30-co2-inlet'))
        if volume:
            report['screenshots'].append(capture(ui, '31-sco2-inlet'))
            field(ui, 'fluid_B.P_in_Pa', 16001)
            ui.until("q('[data-locate]')&&q('[data-apply]:disabled')")
            assert ui.js("!q('.plan svg,.scene,[data-derived]')&&!button('开始计算')")
            assert ui.js("text('.tools .muted').includes('— 单元')")
            report['screenshots'].append(capture(ui, '32-invalid-sco2'))
            field(ui, 'fluid_B.P_in_Pa', 12000)
            ui.until(APPLY+"&&q('.plan svg')")
        press(ui, '[data-cancel]')
        ui.until(READY)
        clean(ui)


def requests(ui, report, dim, mass):
    # Keep each input independent. The initial mass target stays fixed across PT changes.
    vectors = report['vectors']
    cases = [
        ('minT', 'T_in_K', 280., ''), ('maxT', 'T_in_K', 700., ''),
        ('minP', 'P_in_Pa', 7900000., ''), ('maxP', 'P_in_Pa', 16000000., ''),
        ('belowT', 'T_in_K', 279.999, 'fluid_A.T_in_K'), ('aboveT', 'T_in_K', 700.001, 'fluid_A.T_in_K'),
        ('belowP', 'P_in_Pa', 7899999., 'fluid_A.P_in_Pa'), ('aboveP', 'P_in_Pa', 16000001., 'fluid_A.P_in_Pa'),
        ('critical', None, vectors['critical'], '稳定单相'),
        ('saturation', None, vectors['saturated_liquid'], '稳定单相'),
        ('triple', 'T_in_K', 200., '三相点'), ('invalidT', 'T_in_K', 0, 'fluid_A.T_in_K'),
        ('invalidP', 'P_in_Pa', -1, 'fluid_A.P_in_Pa'), ('geometry', None, 8.1, 'geometry'),
    ]
    if dim == 2:
        cases.append(('depth', None, None, 'geometry.Lz_m' if mass else ''))
    for i, (name, field_name, value, error) in enumerate(cases):
        cfg = fixture(dim, 'sco2-sco2' if i < 8 else 'co2-water', mass)
        if field_name:
            cfg['fluid_A'][field_name] = value
        elif name == 'geometry':
            cfg['geometry']['L_cell_mm'] = value
        elif name == 'depth':
            cfg['geometry']['Lz_m'] = None
        else:
            cfg['fluid_A']['T_in_K'], cfg['fluid_A']['P_in_Pa'] = value
        path = ui.files/f'边界 {dim}d-{mass or "V"}-{name}.json'
        write(path, cfg)
        initial = sha(path)
        form = "[text('.project'),grid(),[...document.querySelectorAll('.number input')].map(e=>e.value)]"
        before = ui.js(form)
        start = perf_counter()
        if error:
            dialog(ui, False, path)
            ui.until("!!q('[role=alert]')")
            message = ui.js("text('[role=alert]')")
            assert '请求校验' in message and error in message, (path, message)
            assert ui.js(form) == before and ui.js("!!q('.plan svg')&&!q('[data-run]')")
            press(ui, '[aria-label="关闭提示"]')
            ui.until("!q('[role=alert]')")
        else:
            open_document(ui, path, cfg)
            message = 'accepted'
        assert initial == sha(path)
        report['requests'].append(dict(dim=dim, mass=mass, test=name, value=value, message=message, ms=elapsed(start)))
        clean(ui)
    path = ui.files/f'非有限 {dim}d-{mass or "V"}.json'
    doc = fixture(dim, 'sco2-water', mass)
    write(path, doc)
    raw = path.read_text(encoding='utf-8').replace('"T_in_K": 350.0', '"T_in_K": 1e999')
    assert '1e999' in raw
    path.write_text(raw, encoding='utf-8')
    before = ui.js(form)
    dialog(ui, False, path)
    ui.until("text('[role=alert]').includes('JSON 格式错误')")
    assert ui.js(form) == before and path.read_text(encoding='utf-8') == raw
    report['requests'].append(dict(dim=dim, mass=mass, test='nonfinite', message=ui.js("text('[role=alert]')")))
    press(ui, '[aria-label="关闭提示"]')
    print('Requests passed', dim, mass, flush=True)


def runtime(ui, report, dim, mass):
    cfg = fixture(dim, 'sco2-sco2', mass)
    cfg['fluid_A']['P_in_Pa'] = 7900000.
    path = ui.files/f'运行边界 {dim}d-{mass or "V"}.json'
    write(path, cfg)
    open_document(ui, path, cfg)
    row = dict(dim=dim, mass=mass)
    report['runtime'].append(row)
    before = ui.js("[...document.querySelectorAll('[data-run]')].map(e=>e.dataset.job)")
    job = launch(ui, row)
    ui.until("q('[role=alert]')&&button('开始计算')", 40)
    terminal = read(job/'terminal.json')
    message = ui.js("text('[role=alert]')")
    assert terminal['state'] == 'failed' and not terminal.get('outputs', {}).get('result')
    assert all(t in message for t in ['求解期间', '7.9–16 MPa', 'stage.invalid_input', f'full_{dim}d']), message
    assert ui.js("[...document.querySelectorAll('[data-run]')].map(e=>e.dataset.job)") == before
    assert ui.js("!q('article .plot,article .scene')&&!!q('.plan svg')")
    row['message'] = message
    clean(ui)
    if dim == 3 and mass:
        report['screenshots'].append(capture(ui, '36-runtime-refusal'))
    positive(ui, report, dim, 'sco2-sco2', mass, suffix='-retry')
    assert ui.worker == report['worker']['pid']
    row['retry'] = report['rows'][-1]['resultId']


def boundaries(ui, report):
    report.update(grids=[], layout=[], requests=[], runtime=[], vectors=phase_vectors())
    write(REPORTS/'phase-vectors.json', report['vectors'])
    grids(ui, report)
    for dim in (2, 3):
        for mass in ('', 'A'):
            requests(ui, report, dim, mass)
    for dim in (2, 3):
        for mass in ('', 'A'):
            runtime(ui, report, dim, mass)


if __name__ == '__main__':
    exercise('gas-boundaries', boundaries)
