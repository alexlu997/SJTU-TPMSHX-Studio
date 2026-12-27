"""Check image composition, exact CSV values, and the native save boundary."""
import csv
from io import StringIO
import math
import json
from pathlib import Path
import re
from struct import pack
from time import sleep
import zlib

import numpy as np
from PIL import Image

import installed_checks as win
from case_roundtrip import MESSAGE, capture, filename_edit
from gas_cases import fixture, write
from gas_matrix import open_document
from history_workspace import desktop, output, setup, solve
from reliability import shortcut
from report_evidence import detect, facts, offline_case
from tm1.file_io.result_io import load_result
from verify_kit import OUTPUT, REPORTS, copy_stage, sha

SAMPLES = OUTPUT/'samples'
SAVE = "q('[data-export-png]:enabled')"


def save(ui, ext, path, *, multi=False, conflict=False, shortcut_key=False, sample=True):
    title = f'另存 {ext} · 请选择新文件名'
    if shortcut_key:
        shortcut(ui, 's', 83, ctrl=True)
    else:
        selector = '[data-csv-save]' if multi else f'[data-export-{ext.lower()}]'
        ui.until(f"q('{selector}:enabled')")
        ui.js(f"q('{selector}').click()")
    hwnd = win.wait(lambda: win.window(ui.proc.pid, title) or
                    (ui.js("text('[role=alert]')") if not shortcut_key else None))
    assert isinstance(hwnd, int), hwnd
    if path:
        edit = win.wait(lambda: filename_edit(hwnd))
        sleep(.2)
        assert MESSAGE(edit, 12, 0, str(path.resolve()))
    assert win.post(hwnd, 0x111, 1 if path else 2, 0)
    win.wait(lambda: not win.window(ui.proc.pid, title))
    if conflict:
        ui.until("q('article [role=alert]')")
        message = ui.js("text('article [role=alert]')")
        ui.js("q('article [role=alert] button').click()")
        return message
    if path:
        win.wait(lambda: path.is_file() or ui.js("text('[role=alert]')"))
        assert path.is_file(), ui.js("text('[role=alert]')")
        if sample:
            (SAMPLES/path.name).write_bytes(path.read_bytes())
    if not shortcut_key:
        ui.until(SAVE)
    print('Saved', path and path.name, flush=True)


def image(ui, name, report):
    path = ui.files/(name+'.png')
    save(ui, 'PNG', path)
    with Image.open(path) as pic:
        w, h = pic.size
        assert w*h <= 8_000_000 and max(pic.size) <= 4096 and pic.format == 'PNG'
        pixels = np.asarray(pic.convert('RGB'))
    assert (pixels[:48] < 150).any()
    legend = pixels[108:-60, -160:-30, :]
    assert np.any(legend < 180)
    assert len(np.unique(pixels[80:-60:4, 120:-215:4, 1])) > 8
    report['png'][name] = dict(size=[w, h], sha256=sha(path))
    return pixels


def verify_pixels(ui, doc, pixels):
    data = load_result(output(ui, doc)/'results.h5')
    x, y = (data.grid[a+'_edges'] for a in 'xy')
    assert any(np.ptp(np.diff(a)) > 1e-12 for a in [x, y])
    ratio = np.ptp(x)/np.ptp(y)
    h = int(min(1000, 1200/ratio))
    w = round(h*ratio)
    maps = (Path(__file__).parents[1]/'frontend/colormaps.ts').read_text(encoding='utf8')
    stops = re.search("Turbo:'([^']+)'", maps)[1].split()
    lut = np.array([list(bytes.fromhex(rgb)) for rgb in stops])
    fields = [data.fields[k] for k in ('Ta', 'Tb', 'Ts')]
    lo, hi = min(np.min(a) for a in fields), max(np.max(a) for a in fields)
    for p, field in enumerate(fields):
        for i in [0, len(x)//2, len(x)-2]:
            for j in [0, len(y)//2, len(y)-2]:
                u = int(((x[i]+x[i+1])/2-x[0])*w/np.ptp(x))
                v = int((y[-1]-(y[j]+y[j+1])/2)*h/np.ptp(y))
                t = round(255*(field[i, j]-lo)/(hi-lo))*(len(stops)-1)/255
                rgb = np.round([np.interp(t, np.arange(len(c)), c) for c in lut.T])
                assert np.array_equal(pixels[105+p*(h+112)+v, 104+u], rgb)
    for i in [0, h//2, h-1]:
        t = round(255*(1-i/(h-1)))*(len(stops)-1)/255
        assert np.array_equal(pixels[105+i, 104+w+54], np.round(
            [np.interp(t, np.arange(len(c)), c) for c in lut.T]))
    assert np.any(np.all(pixels == [217, 83, 30], axis=2))
    assert np.any(np.all(pixels == [11, 145, 210], axis=2))


def check_table(path, runs):
    raw = path.read_bytes()
    assert raw.startswith(b'\xef\xbb\xbf') and b'\n' not in raw.replace(b'\r\n', b'')
    assert b':\\' not in raw and b'sk-' not in raw
    table = list(csv.reader(StringIO(raw.decode('utf-8-sig'))))
    core = ['Q', 'T_out_A', 'T_out_B', 'dP_A', 'dP_B', 'energy_imbalance_rel']
    engineering = 'LMTD UA U effectiveness NTU h_v_A h_v_B h_A_A h_A_B Nu_A Nu_B Re_A Re_B f_D_A f_D_B f_F_A f_F_B'.split()
    pec = ['PEC_A', 'PEC_B'] if len(runs) > 1 and any(k in r['metrics'] for k in engineering for r in runs) else []
    expected = [(i, k) for i, r in enumerate(runs) for k in core + [k for k in engineering if k in r['metrics']] + pec]
    assert len(table) == 1+len(expected)
    for (index, key), row in zip(expected, table[1:], strict=True):
        run = runs[index]
        assert len(row) == len(table[0]) == 41 and row[18] == key
        proof = run['calibration_evidence']
        assert proof['stage'] == 'solved' and proof['overall']['status'] == 'extrapolated'
        assert row[33:36] == ['实验标定 · 外推', proof['resources_sha256'], proof['overall']['evidence_sha256']]
        assert row[36:40] == [value for side in ('A', 'B')
                              for value in (proof['sides'][side]['source_fluid'], proof['sides'][side]['thermal']['mode'])]
        assert json.loads(row[40]) == proof['overall']['reasons']
        assert row[26:29] == [str(run[k]).lower() if run[k] is not None else ''
                              for k in ('converged', 'physics_ok', 'applicability_ok')]
        assert row[29] == run['eligibility'] and row[30] == 'false' and row[31] == '不可用于设计'
        if len(runs) > 1:
            assert row[0] == str(runs[0]['number']) and bool(row[32]) == (index > 0)
        assert row[1:6] == [str(run['number']), run['result_id'], str(run['dimension']), run['topology'],
                            '×'.join(map(str, run['actual_shape']))]
        for side, pos in [('A', 6), ('B', 12)]:
            inlet = run['inlets'][side]
            assert row[pos] == inlet['type'] and row[pos+4] == inlet['control']
            for i, k in [(1, 'T_in_K'), (2, 'P_in_Pa'), (3, 'u_mps'), (5, 'mass_flow_kg_s')]:
                assert (float(row[pos+i]) if row[pos+i] else None) == inlet[k]
        if key in pec:
            side = key[-1]
            nu0, f0, nu, f = [r['metrics'].get(k+side, {}).get('value') for r in (runs[0], run) for k in ('Nu_', 'f_D_')]
            assert not row[22] and not row[24] and row[20] == '1'
            if all(x and x > 0 for x in (nu0, f0, nu, f)):
                assert row[21] == 'available' and math.isclose(float(row[19]), (nu/nu0)/(f/f0)**(1/3), rel_tol=1e-14)
            else:
                assert row[21] == 'unavailable' and not row[19] and row[25]
            continue
        m, base = run['metrics'][key], runs[0]['metrics'].get(key)
        assert row[20:22] == [m['unit'], m['status']]
        assert (float(row[19]) if row[19] else None) == m['value']
        assert row[23] == ('百分点' if key == 'energy_imbalance_rel' else m['unit'])
        if not index or not base or m['unit'] != base['unit'] or None in (m['value'], base['value']):
            assert not row[22] and not row[24]
        else:
            d = m['value']-base['value']
            assert float(row[22]) == (d*100 if key == 'energy_imbalance_rel' else d)
            if base['value'] > 0:
                assert float(row[24]) == d/base['value']*100
            else:
                assert not row[24] and row[25]
        if len(runs) == 1:
            assert not row[0] and not row[25] and not row[32]
        elif not index:
            assert row[25] == '基准'
        elif not base:
            assert row[25] == '指标不可用'
        elif m['unit'] != base['unit']:
            assert row[25] == '单位不同'
        elif base['value'] and base['value'] > 0 and m['value'] is not None:
            assert not row[25]
    return dict(rows=len(table)-1, columns=len(table[0]), sha256=sha(path))


def two(ui, report):
    save(ui, 'JSON', None, shortcut_key=True)
    ui.until("button('开始计算')")
    doc = solve(ui)
    run = facts(ui)[1]
    link = {k: run[k] for k in ['number', 'job_id', 'row_version']}
    link['expected_result_id'] = run['result_id']
    headers = {'x-tm1-generation': str(ui.generation), 'x-tm1-run': json.dumps(link)}
    def chunk(tag, data):
        return pack('>I', len(data)) + tag + data + pack('>I', zlib.crc32(tag+data))

    header = b'\x89PNG\r\n\x1a\n' + chunk(b'IHDR', pack('>IIBBBBB', 1, 1, 8, 6, 0, 0, 0))
    compressed = zlib.compress(bytes(5))
    rejected = {}
    for reason, data in [('zlib', b'abc'), ('checksum', compressed[:-1]+b'\x00'),
                         ('rows', zlib.compress(bytes(10))), ('filter', zlib.compress(b'\x05'+bytes(4)))]:
        bad = header + chunk(b'IDAT', data) + chunk(b'IEND', b'')
        err = ui.js("window.__TAURI_INTERNALS__.invoke('export_png',new Uint8Array("
                    + json.dumps(list(bad))+"),{headers:" + json.dumps(headers)+"}).then(()=>'',String)")
        assert '场图无效' in err, err
        rejected[reason] = err
    report['invalidPNG'] = rejected
    save(ui, 'PNG', None)
    pixels = image(ui, '01-原始单元', report)
    verify_pixels(ui, doc, pixels)
    report['pixelChecks'] = 30
    path = ui.files/'01-原始单元.png'
    assert '已存在' in save(ui, 'PNG', path, conflict=True)
    assert sha(path) == report['png'][path.stem]['sha256']
    assert save(ui, 'CSV', ui.v1/'禁止.csv', conflict=True) and not (ui.v1/'禁止.csv').exists()
    path = ui.files/'单算例.csv'
    save(ui, 'CSV', path)
    report['single'] = check_table(path, [run])
    ui.js("click('连续插值')")
    smooth = image(ui, '02-插值', report)
    assert np.count_nonzero(pixels[105:350, 104:1250] != smooth[105:350, 104:1250]) > 5000
    ui.js("q('.palette>button').click()")
    ui.js("click('各相统一温标')")
    ui.js("q('.palette>button').click()")
    ui.until("document.querySelectorAll('.plot .scale').length===3")
    independent = image(ui, '03-独立温标', report)
    assert not np.array_equal(smooth, independent)
    ui.js("click('速度')")
    ui.until("q('[data-quantity=speed]')")
    ui.js("q('.palette>button').click()")
    ui.js("click('速度方向箭头')")
    ui.js("q('.palette>button').click()")
    ui.until("document.querySelectorAll('.vectors path').length===2")
    image(ui, '04-速度方向', report)
    report['shots'].append(capture(ui, '03-export-2d'))
    detect(ui, 'export')
    return doc


def three(ui, report):
    setup(ui)
    cfg = fixture(3, 'co2-sco2', 'AB')
    write(ui.files/'三维.json', cfg)
    open_document(ui, ui.files/'三维.json', cfg)
    doc = solve(ui)
    ui.js("click('流体 A');click('晶格')")
    ui.until("q('.scene[data-ready=true][data-field=Ta]')&&+q('.scene').dataset.triangles>0")
    base = image(ui, '05-晶格', report)
    shortcut(ui, 'i', 73)
    iso = image(ui, '06-等轴', report)
    assert not np.array_equal(base[80:-30, :600], iso[80:-30, :600])
    shortcut(ui, 'r', 82)
    reset = image(ui, '07-复位', report)
    assert np.array_equal(base, reset)
    ui.js("q('.palette>button').click()")
    ui.js("""q('[aria-label="晶格相"] button:nth-child(3)').click()""")
    ui.js("q('.palette>button').click()")
    ui.until("q('.scene[data-ready=true][data-phase=B][data-field=Ta]')")
    cross = image(ui, '08-跨相', report)
    assert not np.array_equal(base, cross)
    ui.js("click('剖切')")
    ui.until("q('.clip-controls')")
    cut = image(ui, '09-剖切', report)
    assert not np.array_equal(cross[80:-30], cut[80:-30])
    ui.js("q('[data-csv-pick]').click()")
    for n in [1, 2]:
        ui.js(f"""q('[data-run="{n}"]').parentElement.querySelector('input').click()""")
    ui.until("q('[data-csv-save]:enabled')")
    report['shots'].append(capture(ui, '04-export-multi'))
    detect(ui, 'multiselect')
    path = ui.files/'多工况.csv'
    save(ui, 'CSV', path, multi=True)
    runs = facts(ui)
    report['multiple'] = check_table(path, [runs[1], runs[2]])
    ui.js("click('二维')")
    ui.until("q('.plot canvas')")
    ui.js("hit('.plot canvas',.25,.25)")
    ui.until("q('.probe')")
    for k, layer in [('[', 0), (']', 1)]:
        shortcut(ui, k, ord(k)+128)
        ui.until(f"q('[aria-label=切片位置]').value==='{layer}'&&!q('.probe')")
    assert not list((ui.v1/'threads').glob('*/thread.jsonl'))
    return doc


def constant_field(ui, report):
    # Substitute a constant plane in the isolated renderer only. Keep the solver archive intact.
    setup(ui)
    ui.js('''window.originalFetch=window.fetch
    window.fetch=async function(url,...args){
      const response=await originalFetch.call(this,url,...args)
      if(!String(url).endsWith('/fields'))return response
      const b=await response.clone().arrayBuffer()
      if(b.byteLength!==(133+32+132*31*3)*8)return response
      new Float64Array(b,8*(133+32)).fill(333)
      window.regressionRaster=true
      return new Response(b,{headers:response.headers})}
    q('[data-run="1"]').click()''')
    ui.until("q('.scale span')&&window.regressionRaster")
    ui.js("window.fetch=originalFetch")
    assert ui.js("q('.scale span').textContent==='333.0'&&q('.scale').querySelectorAll('span').length===1")
    path = ui.files/'测试常量.png'
    save(ui, 'PNG', path, sample=False)
    with Image.open(path) as pic:
        px = np.asarray(pic.convert('RGB'))
    assert (px[105:350, 104:1250] == px[110, 109]).all()
    assert (px[105:350, 1358] == px[110, 109]).all()
    assert list(px[110, 109]) == [165, 252, 60]
    report['constantFixture'] = dict(ticks=1, rgb=px[110, 109].tolist())


def main():
    REPORTS.mkdir(exist_ok=True, parents=True)
    SAMPLES.mkdir(exist_ok=True)
    report = dict(shots=[], png={}, boundaries=offline_case('export_boundary'))
    with desktop(copy_stage('场图 指标导出')) as ui:
        ui.suite = 'export'
        try:
            two(ui, report)
            three(ui, report)
            constant_field(ui, report)
            ui.stop()
        except Exception:
            print(ui.js("[text('article [role=alert]'),text('header'),text('.field-tools'),text('.scene-status')]"))
            raise
    write(REPORTS/'result-export.json', report)
    print('PASS export')


if __name__ == '__main__':
    main()
