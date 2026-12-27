"""Run real-gas cases through the portable WebView and compare all arrays."""
import ctypes as ct
from ctypes import wintypes as wt
from hashlib import sha256
import json
from pathlib import Path
import re
from time import perf_counter

import numpy as np

import installed_checks as win
from case_editor import Desktop, MANUAL, READY, SAMPLES, apply, capture, dialog, entry, option, press, save
from case_roundtrip import single_thread
from gas_cases import PAIRS, compare_job, fixture, read, write
from tm1.applications.worker.query import resolve_inlet_flow
from verify_kit import REPORTS, copy_stage, sha


def elapsed(start):
    return round((perf_counter()-start)*1000, 2)


def image(ui, pid):
    handle = win.open_process(0x1000, False, pid)
    assert handle
    try:
        buf, size = ct.create_unicode_buffer(32768), wt.DWORD(32768)
        assert win.image(handle, 0, buf, ct.byref(size))
        assert Path(buf.value).samefile(ui.app_root/'engine/python/python.exe')
        ui.pids.add(pid)
        return dict(pid=pid, image=buf.value)
    finally:
        win.close(handle)


def clean(ui):
    assert not list((ui.run/'tables').rglob('*'))
    win.wait(lambda: not list((ui.v1/'exchange').glob('*/*.bin')))


def launch(ui, row, action='开始计算'):
    before = set((ui.run/'jobs').glob('*'))
    ui.js(f"click('{action}')")
    pid = win.wait(lambda: next(iter(win.children(ui.worker)), None))
    row.setdefault('children', []).append(image(ui, pid))
    job = win.wait(lambda: next((p for p in (ui.run/'jobs').iterdir()
                                 if p not in before and (p/'job.json').exists()), None))
    row['children'][-1]['job'] = job.name
    return job


def open_document(ui, path, cfg, auto=False):
    dialog(ui, False, path)
    if ui.js("!!q('.replace-case')"):
        ui.js("click('替换草稿')")
    ui.until(READY+'&&'+MANUAL+"&&text('.project strong')==="+json.dumps(path.name))
    assert ui.js("grid()") == [cfg['solver'][n] for n in ('Nx', 'Ny', 'Nz')]
    if auto:
        ui.js("click('重算推荐')")
        ui.until(READY+"&&q('[data-grid-mode=auto]')")
        assert ui.js("grid()") == [cfg['solver'][n] for n in ('Nx', 'Ny', 'Nz')]


def wire(ui, saved, job):
    dim = saved.fields['Ta'].ndim
    f = saved.fields
    edges = [saved.grid[a+'_edges'] for a in saved.grid['axis_order']]
    groups = dict(temperature=[f[name] for name in ('Ta', 'Tb', 'Ts')],
                  pressure=[f['P_report_'+s] for s in 'AB'],
                  speed=[f['vmag_'+s] if dim == 3 else np.hypot(f['uc'+s], f['vc'+s]) for s in 'AB'])
    for side in 'AB':
        groups['velocity_'+side] = [f[a+'c'+side] for a in 'uvw'[:dim]]
    digests = {}
    for group, arrays in groups.items():
        params = json.dumps(dict(id=job, resultId=saved.result_id, group=group))
        query = ("rpc('describe',{id:'"+job+"'}).then(x=>x.descriptor)" if group == 'temperature'
                 else f"rpc('describe_group',{params})")
        take = 'fields' if group == 'temperature' else 'field_group'
        digest = ui.js(query+f".then(d=>rpc('{take}',{{id:d.resource_id,discard:false}}))"
                       ".then(x=>crypto.subtle.digest('SHA-256',x))"
                       ".then(buf=>[...new Uint8Array(buf)].map(x=>x.toString(16).padStart(2,'0')).join(''))")
        assert digest == sha256(b''.join(np.asarray(x, '<f8').tobytes() for x in edges+arrays)).hexdigest(), group
        digests[group] = digest
    return digests


def point(ui, dim):
    label = ui.js("text('.readings')+text('.hint')")
    match = re.search(r'单元索引（从 0 起）([0-9，]+)', label)
    assert match, label
    return tuple(map(int, match.group(1).split('，')[:dim]))


def probe(ui, saved, row, shots, photograph):
    dim, f = row['dim'], saved.fields
    if dim == 3:
        ui.js("q('[data-view=\"+Z\"]').click()")
        ui.js("hit('.surface canvas',.48,.51)")
        ui.until("q('.readings h3 button')&&q('.scale .pointer')")
        idx = point(ui, dim)
        code, value = ui.js("[q('.scene').dataset.field,Number(q('.reading').dataset.exact)]")
        assert value == f[code][idx], (code, idx, value, f[code][idx])
        row['surface'] = [idx, code, value]
        ui.js("q('.readings button').click();click('流体 A');click('晶格')")
        ui.until("""q('.scene[data-ready=true][data-mode="1"][data-phase=A][data-field=Ta]')&&Number(q('.scene').dataset.triangles)>0""")
        row['triangles'] = ui.js("Number(q('.scene').dataset.triangles)")
        if photograph:
            shots.append(capture(ui, '33-gas-lattice'))
        ui.js("click('流体 B')")
        ui.until("""q('.scene[data-ready=true][data-mode="1"][data-phase=B][data-field=Tb]')&&Number(q('.scene').dataset.triangles)>0""")
        row['trianglesB'] = ui.js("Number(q('.scene').dataset.triangles)")
        ui.js("click('二维')")
        ui.until("q('.plot canvas')?.hasAttribute('height')")
    for title, key in [('压力', 'pressure'), ('速度', 'speed')]:
        ui.js(f"click('{title}')")
        ui.until(f"q('.field-tools[data-quantity={key}]')")
    row['probes'] = {}
    for k, side in enumerate('AB'):
        ui.js(f"""{{let c=document.querySelectorAll('.plot canvas')[{k}],b=c.getBoundingClientRect();
          c.dispatchEvent(new MouseEvent('click',{{bubbles:true,clientX:b.x+b.width*.42,clientY:b.y+b.height*.38}}))}}""")
        ui.until("q('.readings summary')")
        ui.js("if(!q('.readings summary').parentElement.open)q('.readings summary').click()")
        ui.until(f"document.querySelectorAll('.all-values [data-exact]').length==={7+dim}"
                 f"&&text('.all-values h3').includes('流体 {side}')")
        vals = ui.js("[...document.querySelectorAll('.all-values [data-exact]')].map(e=>Number(e.dataset.exact))")
        idx = point(ui, dim)
        expected = [f[n][idx] for n in ('Ta', 'Tb', 'Ts', 'P_report_A', 'P_report_B')]
        expected.extend(f['vmag_'+s][idx] if dim == 3 else np.hypot(f['uc'+s][idx], f['vc'+s][idx]) for s in 'AB')
        expected.extend(f[a+'c'+side][idx] for a in 'uvw'[:dim])
        np.testing.assert_array_equal(vals, expected)
        row['probes'][side] = [idx, vals]
    if photograph:
        shots.append(capture(ui, f'3{dim+2}-gas-result-{dim}d'))


def pause(ui, row, job):
    ui.until("button('暂停')")
    ui.js("click('暂停')")
    ui.until("button('恢复计算')", 60)
    state = read(job/'terminal.json')
    assert state['state'] == 'paused'
    checkpoint = Path(state['outputs']['checkpoint'])
    assert checkpoint.is_file() and checkpoint.resolve().is_relative_to(ui.run.resolve())
    row.update(checkpoint=str(checkpoint), checkpointSha=sha(checkpoint))
    away = checkpoint.with_suffix('.hold')
    checkpoint.rename(away)
    try:
        ui.js("click('恢复计算')")
        ui.until("button('恢复计算')&&q('[role=alert]')")
        row['retained'] = ui.js("text('[role=alert]')")
        assert ui.js("rpc('job',{action:'status'}).then(s=>s.state)") == 'paused'
    finally:
        away.rename(checkpoint)
    assert sha(checkpoint) == row['checkpointSha']
    return checkpoint


def pair_document(dim, pair, mass, auto, suffix):
    if pair in PAIRS:
        return fixture(dim, pair, mass, auto, full_face=suffix in ('-full-face', '-reference'))
    assert not mass and not auto and not suffix
    cfg = fixture(dim, 'sco2-sco2', full_face=True)
    for side, kind in zip('AB', pair.split('-'), strict=True):
        pressure, speed = {'air': (2e5, 8.), 'water': (2e6, .1)}[kind]
        cfg['fluid_'+side].update(type=kind, P_in_Pa=pressure, u_mps=speed)
    return cfg


def edit_pair(ui, cfg, name):
    source = json.loads(json.dumps(cfg))
    for side in 'AB':
        inlet = source['fluid_'+side]
        inlet['type'] = 'air' if inlet['type'] == 'water' else 'water'
    initial = ui.files / ('双侧草稿 '+name+'.json')
    write(initial, source)
    open_document(ui, initial, source)
    entry(ui, 'fluid-A')
    for index, side in enumerate('AB'):
        option(ui, '流体侧', index)
        kind = cfg['fluid_'+side]['type']
        press(ui, f'[data-fluid={kind}]')
        ui.until(f"q('[data-fluid={kind}][aria-pressed=true]')")
    apply(ui)
    assert ui.js(MANUAL+"&&!!q('[data-edit=fluid-B]')")


def positive(ui, report, dim, pair, mass='', auto=False, resume=False, photograph=False, suffix=''):
    name = f"{dim}d-{pair}-{mass or 'VV'}" + ('-resume' if resume else '') + suffix
    row = dict(name=name, dim=dim, pair=pair, mass=mass, auto=auto, resume=resume)
    report['rows'].append(row)
    print('Start', name, flush=True)
    cfg = pair_document(dim, pair, mass, auto, suffix)
    if suffix == '-liquid':
        cfg['fluid_B'].update(T_in_K=280., P_in_Pa=8e6)
    original = ui.files/(name+'.json')
    write(original, cfg)
    start = perf_counter()
    if not suffix and not resume and not any(item['pair'] == pair and item['dim'] == dim
                                             for item in report['rows'][:-1]):
        edit_pair(ui, cfg, name)
        row['editedBothSides'] = True
    else:
        open_document(ui, original, cfg, auto)
    row['openMs'] = elapsed(start)
    row['initialSpeeds'] = [cfg['fluid_'+s]['u_mps'] for s in 'AB']
    path, exported = save(ui, 'gas-'+name)
    assert cfg == exported, (cfg, exported)
    row.update(sha256=sha(path), grid=ui.js('grid()'), topology=cfg['geometry']['tpms'])
    open_document(ui, path, cfg, auto)
    clean(ui)
    start = perf_counter()
    job = launch(ui, row)
    full = read(job/'job.json')
    assert full['route'] == 'run.full'
    flows = resolve_inlet_flow(cfg, True, hx=True)
    for side in mass:
        cfg['fluid_'+side]['u_mps'] = flows['u_'+side+'_mps']
    assert full['args']['config'] == cfg, (full['args']['config'], cfg)
    checkpoint = None
    if resume:
        checkpoint = pause(ui, row, job)
        row['pauseMs'] = elapsed(start)
        start = perf_counter()
        job = launch(ui, row, '恢复计算')
        assert read(job/'job.json')['route'] == 'run.resume'
    ui.until("q('article .plot canvas,article .scene[data-ready=true]')||q('[role=alert]')", 120)
    row['solveMs'] = elapsed(start)
    assert not ui.js("text('[role=alert]')"), ui.js("text('[role=alert]')")
    terminal = read(job/'terminal.json')
    assert terminal['state'] == 'completed' and ui.js("q('[data-run]').dataset.job") == job.name
    folder = Path(terminal['outputs']['result']).parent
    row['output'] = str(folder)
    saved = compare_job(folder, cfg, row, checkpoint, ui.files/'直接恢复'/name)
    assert row['status']['converged']
    start = perf_counter()
    row['wire'] = wire(ui, saved, job.name)
    row['wireMs'] = elapsed(start)
    probe(ui, saved, row, report['screenshots'], photograph)
    clean(ui)
    ui.js("click('算例')")
    ui.until(READY)
    print('Passed', name, row['solveMs'], row['wireMs'], flush=True)


def exercise(label, run):
    REPORTS.mkdir(exist_ok=True)
    SAMPLES.mkdir(exist_ok=True)
    ui = Desktop(copy_stage('免安装 真气体 '+label), suite=label)
    report = dict(rows=[], screenshots=[], env=ui.lab.env['PATH'])
    try:
        start = perf_counter()
        ui.start()
        single_thread(ui)
        report.update(startMs=elapsed(start), worker=image(ui, ui.worker))
        clean(ui)
        cfg = fixture(2, 'sco2-sco2')
        first = perf_counter()
        flows = ui.js("rpc('resolve_flow',{revision:1,includeMassFlows:true,config:"+json.dumps(cfg)+"})")
        report['firstFlowMs'] = elapsed(first)
        assert flows.pop('revision') == 1 and flows == resolve_inlet_flow(cfg, True, hx=True), flows
        report['firstFlow'] = flows
        run(ui, report)
        clean(ui)
        report['cleanup'] = ui.stop()
    except Exception as exc:
        report['failure'] = repr(exc)
        raise
    finally:
        ui.cleanup()
        write(REPORTS/(label+'.json'), report)


def matrix(ui, report):
    for dim in (2, 3):
        for i, pair in enumerate(PAIRS):
            positive(ui, report, dim, pair, ('', 'A', 'B', 'AB')[i % 4],
                     auto=(dim, i) in ((2, 3), (3, 0)), photograph=i == 10)
        for pair in ('air-air', 'air-water', 'water-air', 'water-water'):
            positive(ui, report, dim, pair)
        assert sum(r.get('editedBothSides', False) for r in report['rows'] if r['dim'] == dim) == 16
        for pair in ('sco2-sco2', 'co2-co2'):
            for mass in ('', 'A', 'B', 'AB'):
                if mass != ('A' if pair == 'co2-co2' else ''):
                    positive(ui, report, dim, pair, mass)
        positive(ui, report, dim, 'co2-co2', suffix='-liquid')
        positive(ui, report, dim, 'co2-co2', auto=True, suffix='-auto')
        for pair in ('sco2-sco2', 'co2-water'):
            positive(ui, report, dim, pair, 'AB', resume=True)
    positive(ui, report, 2, 'sco2-sco2', suffix='-repeat')


def full_faces(ui, report):
    for dim in (2, 3):
        for i in (1, 2, 3, 4, 10):
            positive(ui, report, dim, PAIRS[i], ('', 'A', 'B', 'AB')[i % 4], suffix='-full-face')
            assert report['rows'][-1]['qualification']['applicability'] == 'passed'
    positive(ui, report, 3, 'co2-water', auto=True, suffix='-reference')
    assert report['rows'][-1]['qualification']['design'] == 'rejected' and report['rows'][-1]['calibration']


if __name__ == '__main__':
    exercise('gas-matrix', matrix)
    exercise('gas-scope', full_faces)
