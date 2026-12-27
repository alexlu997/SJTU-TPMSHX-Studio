"""Check the native offline report files and print the HTML in an isolated browser."""

import base64
import ctypes as ct
from ctypes import wintypes as wt
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
from time import sleep

import installed_checks as win
from case_editor import resize
from case_roundtrip import MESSAGE, capture, filename_edit
from history_workspace import output, rpc
from reliability import Desktop
from report_evidence import detect, pick, seeds
from report_flow import ROOM, select
from report_viewport import SLOT, generate, start
from verify_kit import HERE, OUTPUT, REPORTS, copy_stage, sha

SAMPLES = OUTPUT / 'samples'
FOLDER = 'export-report'
SAVE = "q('[data-export-save]:enabled')"
TITLE = '换热计算报告 · SJTU-TPMSHX'


def options(folder, **kwargs):
    records = [json.loads(line) for line in (folder / 'thread.jsonl').read_bytes().splitlines()]
    entry = records[-1]
    return (
        dict(
            id=folder.name,
            hash=entry['hash'],
            through_seq=entry['event']['seq'],
            format='html',
            include_prompts=False,
            include_ai_notes=False,
            include_incomplete_appendix=False,
            embed_png=False,
        )
        | kwargs
    )


def preview(ui, req):
    return rpc(ui, 'report_export_preview', request=req)


def save(ui, path, ext='HTML', error=False):
    title = f'另存 {ext} · 请选择新文件名'
    ui.until(SAVE)
    ui.js("q('[data-export-save]').click()")
    hwnd = win.wait(lambda: win.window(ui.proc.pid, title))
    if path:
        edit = win.wait(lambda: filename_edit(hwnd))
        sleep(0.2)
        assert MESSAGE(edit, 12, 0, str(path.absolute()))
    assert win.post(hwnd, 0x111, 1 if path else 2, 0)
    win.wait(lambda: not win.window(ui.proc.pid, title))
    ui.until(SAVE + " && q('.export-dialog " + ('[role=alert]' if error else '[data-export-done]') + "')")
    if error:
        return ui.js("text('.export-dialog [role=alert]')")
    feedback = ui.js("text('[data-export-done]')")
    assert feedback == ('已导出 ' + path.name if path else '已取消保存'), feedback
    assert path is None or path.is_file()
    return feedback


def shot(ui, report, name):
    ui.until(SAVE)
    detect(ui, name)
    assert ui.js("""[q('.export-dialog'),q('.export-dialog .rp-scroll'),q('header')].every(
        e=>e.clientWidth+1>=e.scrollWidth&&e.clientHeight+1>=e.scrollHeight)""")
    report['shots'].append(capture(ui, name))


def make(ui, report):
    docs, runs = seeds(ui)
    for n in (1, 3):
        pick(ui, runs[n])
    ui.js("q('[data-compare]').click()")
    ui.until(ROOM + "&&q('.comparison [data-inspect]:enabled')")
    folder = ui.v1 / 'threads' / ui.js("q('.rp-selected').dataset.thread")
    assert ui.js(f"q('{SLOT[1]}[aria-label=场图视图]').value==='3'")
    generate(ui, report, 0)
    select(ui, SLOT[1] + '[aria-label=场图物理量]', 'pressure')
    select(ui, SLOT[1] + '[aria-label=场图采样相]', '1')
    generate(ui, report, 1)
    ui.until("q('[data-export-report]:enabled')")
    return docs, folder


def verify_files(folder, report):
    events = [json.loads(line)['event'] for line in (folder / 'thread.jsonl').read_bytes().splitlines()]
    (fact,) = [json.loads(e['payload']) for e in events if e['kind'] == 'evidence']
    images = [json.loads(e['payload'])['png_sha256'] for e in events if e['kind'] == 'figure']
    assert len(images) == 2 and all(r['nu_only_applicability'] is False for r in fact['runs'])
    expected = [fact['id'], *images, '原件已复核', '单位不同', 'desktop_hx_v1']
    for r in fact['runs']:
        proof = r['calibration_evidence']
        assert proof['stage'] == 'solved'
        expected.extend([proof['overall']['evidence_sha256'], proof['resources_sha256']])
        expected.extend([r['metrics_sha256'], r['result_sha256'], r['eligibility']])
        expected.extend(
            ['通过计算门槛' if r['nu_only_applicability'] or r['eligibility'] == 'eligible' else '不可用于设计']
        )
    names = ['换热指标.md', '换热含图.md', '换热报告.html']
    for path in (SAMPLES / name for name in names):
        data = path.read_text(encoding='utf8')
        assert all(k in data for k in expected)
        assert not re.search(
            r'<(?:script|iframe|object|svg|link|a\b)|\son[a-z]+=|https?://|reasoning_content', data, re.I
        )
        png = [
            hashlib.sha256(base64.b64decode(s, validate=True)).hexdigest()
            for s in re.findall('data:image/png;base64,([A-Za-z0-9+/=]+)', data)
        ]
        assert png == ([] if path.name == '换热指标.md' else images)
        if path.suffix == '.html':
            assert (
                "default-src 'none'; img-src data:; style-src 'unsafe-inline'; base-uri 'none'; form-action 'none'"
                in data
            )
            cells = re.findall('<td>([^<]*)</td>', data)
        else:
            cells = [v.strip() for line in data.splitlines() if line.startswith('|') for v in line.split('|')]
        checked = 0
        for r in fact['runs']:
            for m in r['metrics'].values():
                assert m['status'] == 'available'
                assert any(
                    float(v) == m['value'] and cells[i + 1] == m['unit']
                    for i, v in enumerate(cells[:-1])
                    if re.fullmatch(r'-?[\d.]+(?:e[+-]?\d+)?', v)
                ), m
                checked += 1
        for row in fact['comparison']['rows']:
            m = row['metric']
            c = row['cells'][1]
            unit = '百分点' if m == 'energy_imbalance_rel' else fact['runs'][1]['metrics'][m]['unit']
            for key, u in [('delta', unit), ('relative_pct', '%')]:
                if c[key] is None:
                    assert c['reason'] in cells
                else:
                    assert any(
                        v.endswith(' ' + u) and float(v.split()[0]) == c[key] for v in cells if v.count(' ') == 1
                    ), c
                checked += 1
        report['files'][path.name] = dict(
            bytes=path.stat().st_size, sha256=sha(path), checked=checked, images=png
        )


def handle(pid):
    h = None
    while h := win.find(None, h, 'Chrome_WidgetWin_1', None):
        if win.pid_of(h) == pid and win.U.IsWindowVisible(wt.HWND(h)):
            return h


def browser_shot(ui, report, name):
    hwnd = wt.HWND(win.wait(lambda: handle(ui.proc.pid)))
    assert win.U.SetWindowPos(hwnd, wt.HWND(-1), 180, 130, 1300, 890, 0)

    def clear():
        rect, p = wt.RECT(), wt.POINT()
        assert win.rect(hwnd, ct.byref(rect)) and win.origin(hwnd, ct.byref(p))
        return all(
            win.ancestor(win.at_point(wt.POINT(p.x + int(x * rect.right), p.y + int(y * rect.bottom))), 2)
            == hwnd.value
            for x in (0.05, 0.5, 0.95)
            for y in (0.05, 0.5, 0.95)
        )

    sleep(0.4)
    assert clear() and ui.js("document.visibilityState==='visible'")
    data = ui.js(
        dict(
            method='Page.captureScreenshot',
            params=dict(format='png', fromSurface=True, captureBeyondViewport=False),
        )
    )
    assert clear()
    target = OUTPUT / 'screenshots' / FOLDER / (name + '.png')
    target.write_bytes(base64.b64decode(data['data']))
    report['shots'].append(
        dict(name=name, clear9=True, size=ui.js('[innerWidth,innerHeight]'), sha256=sha(target))
    )


def print_html(lab, report):
    app = Path(os.environ['ProgramFiles']) / 'Google/Chrome/Application/chrome.exe'
    profile = lab.root / 'print-browser'
    blank = lab.files / 'print-start.html'
    blank.write_text('<!doctype html><title>Offline</title>', encoding='utf8')
    proc = subprocess.Popen(
        [
            app,
            '--app=' + blank.as_uri(),
            '--remote-debugging-port=0',
            '--user-data-dir=' + str(profile),
            '--no-first-run',
            '--no-default-browser-check',
            '--disable-background-networking',
            '--disable-sync',
            '--disable-extensions',
            '--disable-component-update',
            '--no-proxy-server',
            '--host-resolver-rules=MAP * ~NOTFOUND, EXCLUDE localhost',
            '--disable-default-apps',
            '--disable-background-mode',
            '--window-size=1300,890',
        ],
        env=lab.env,
        cwd=lab.root,
    )
    ui = Desktop(lab.app)
    ui.proc = proc
    try:
        portfile = profile / 'DevToolsActivePort'
        port = win.wait(
            lambda: (
                portfile.read_text().splitlines()[0] if portfile.is_file() and portfile.stat().st_size else None
            )
        )
        win.wait(lambda: handle(proc.pid))
        ui.probe = subprocess.Popen(
            ['node', str(HERE / 'probe_webview.mjs'), port, '--offline-print'],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            text=True,
            encoding='utf8',
        )
        assert json.loads(ui.probe.stdout.readline())['page'].endswith('/print-start.html')

        def cdp(method, **params):
            return ui.js(dict(method=method, params=params))

        assert not cdp('Page.navigate', url=(SAMPLES / '换热报告.html').as_uri()).get('errorText')
        ui.until("document.readyState==='complete'&&document.images.length===2")
        assert ui.js('document.title') == TITLE and not ui.js('navigator.onLine')
        assert ui.js(
            'Promise.all([...document.images].map(e=>e.decode())).then(()=>[...document.images].every(e=>e.naturalWidth>0))'
        )
        report['alignment'] = []
        for media, filename in [('screen', '04-offline-html'), ('print', '05-a4-print')]:
            cdp('Emulation.setEmulatedMedia', media=media)
            if media == 'print':
                cdp(
                    'Emulation.setDeviceMetricsOverride',
                    width=794,
                    height=1123,
                    deviceScaleFactor=1,
                    mobile=False,
                    scale=0.68,
                )
            ui.js("document.querySelector('.pair').scrollIntoView({block:'center'})")
            delta = ui.js("""(()=>{const [a,b]=[...document.querySelectorAll('.frame,.pair figcaption')].filter(e=>e.classList.contains('frame'))
            .map(e=>e.getBoundingClientRect()); const [x,y]=[...document.querySelectorAll('figcaption')].map(e=>e.getBoundingClientRect())
            return Math.max(Math.abs(a.top-b.top),Math.abs(a.bottom-b.bottom),Math.abs(x.top-y.top),
            Math.abs(a.width-a.height*1.6),Math.abs(a.width-b.width))})()""")
            assert delta <= 1 and ui.js(
                "[...document.images].every(e=>getComputedStyle(e).objectFit==='contain')"
            )
            report['alignment'].append(delta)
            browser_shot(ui, report, filename)
        pdf = SAMPLES / '换热报告.pdf'
        data = base64.b64decode(
            cdp('Page.printToPDF', preferCSSPageSize=True, printBackground=True, displayHeaderFooter=False)[
                'data'
            ]
        )
        assert data.startswith(b'%PDF-') and data.rstrip().endswith(b'%%EOF')
        boxes = re.findall(rb'/MediaBox\s*\[\s*0\s+0\s+([\d.]+)\s+([\d.]+)\s*\]', data)
        assert boxes and all(abs(float(w) - 595) < 2 and abs(float(h) - 842) < 2 for w, h in boxes), boxes
        pdf.write_bytes(data)
        assert not cdp('audit')
        report['browser'] = dict(
            offline=True,
            external=0,
            errors=0,
            decoded=2,
            mediaBox=[float(x) for x in boxes[0]],
            pages=len(boxes),
            pdf=sha(pdf),
        )
    finally:
        try:
            if proc.poll() is None and ui.probe and ui.probe.poll() is None:
                cdp('Browser.close')
                proc.wait(timeout=15)
        finally:
            ui.cleanup()


def main():
    SAMPLES.mkdir(exist_ok=True)
    REPORTS.mkdir(exist_ok=True)
    ui = Desktop(copy_stage('报告 离线印刷'), suite=FOLDER)
    report = dict(
        shots=[],
        revision=(ui.app_root / 'engine-commit.txt').read_text().strip(),
        files={},
        timingMs={'generate2D': [], 'generate3D': []},
    )
    try:
        start(ui)
        docs, folder = make(ui, report)
        req = options(folder)
        before = sha(folder / 'thread.jsonl')
        ui.js('observed.length=0')
        assert not list((ui.v1 / 'secrets').glob('*.dpapi'))
        info = preview(ui, req)
        assert info['status'] == '原件已复核' and info['figures'] == 2 and info['chapters'] == 1, info
        resize(ui, 1300, 760)
        ui.js("q('[data-export-report]').click()")
        shot(ui, report, '01-export-preview-1300')
        target = SAMPLES / '换热报告.html'
        save(ui, target)
        assert target.stat().st_size == info['bytes']
        shot(ui, report, '02-export-saved')
        ui.js("q('[value=markdown]').click()")
        save(ui, SAMPLES / '换热指标.md', 'MD')
        ui.js("q('[name=embed_png]').click()")
        resize(ui, 940, 610)
        shot(ui, report, '03-export-preview-940')
        save(ui, SAMPLES / '换热含图.md', 'MD')
        verify_files(folder, report)
        result = output(ui, docs[0]) / 'results.h5'
        held = result.with_suffix('.held')
        result.rename(held)
        try:
            info = preview(ui, req)
            assert info['status'] == '历史快照，原件未复核'
            ui.js("q('[value=html]').click()")
            ui.until("text('.export-stats').includes('历史快照')")
            path = ui.files / '仅快照.html'
            save(ui, path)
            content = path.read_text(encoding='utf8')
            assert info['status'] in content and '原件已复核' not in content
            report['snapshot'] = info
        finally:
            held.rename(result)
        assert before == sha(folder / 'thread.jsonl')
        assert not ui.js('transfers().length||observed.some(r=>/submit|simulate|send|resume|model/.test(r.op))')
        report['transport'] = rpc(ui, 'report_profiles', action='read')['transport']
        assert report['transport'] == [0, 0]
        ui.stop()
    finally:
        ui.cleanup()
    print_html(ui.lab, report)
    (REPORTS / 'report-export.json').write_text(json.dumps(report, indent=2, ensure_ascii=False), encoding='utf8')
    print('Report export passed', report['browser'])


if __name__ == '__main__':
    main()
