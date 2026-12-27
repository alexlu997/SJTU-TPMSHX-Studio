'''Check sweep approval, evidence and local exports in a disposable WebView2 workspace.'''
import base64
from hashlib import sha256
from io import BytesIO
import json
from pathlib import Path
import re
from time import sleep
from xml.etree import ElementTree

from PIL import Image

import installed_checks as win
from case_roundtrip import MESSAGE, filename_edit
from history_workspace import rpc
from reliability import Desktop
from report_export import options, save
from report_flow import ROOM, frame, modal, prompt, select
from report_shell import OTHER, add_model, password, start
from verify_kit import REPORTS, copy_stage

METRICS = ('Q', 'dP_A', 'dP_B', 'T_out_A', 'T_out_B')
PICK = "q('[data-sweep-approve]:enabled')"
IDLE = ROOM + "&&!q('.sweep-banner')&&!q('[data-stream]')"


def simulate(ui, stream):
    response = dict(models='{}', streams=[stream+'data: [DONE]\n\n'], delay_ms=20)
    (ui.files/'mock-transport.json').write_text(json.dumps(response), encoding='utf-8')


def propose(ui, count):
    quotes = [f'{v} m/s' for v in range(15, 15+count)]
    args = dict(base_kind='preset', preset='shanghai-2d', parameter='a_velocity',
                mode='values', quotes=quotes)
    delta = dict(tool_calls=[dict(id='points', index=0, type='function',
                                   function=dict(name='propose_sweep', arguments=json.dumps(args)))])
    simulate(ui, frame(delta)+frame({}, 'tool_calls'))
    prompt(ui, '用上海 2D 预设，扫描 A 侧入口速度，分别取 '+'、'.join(quotes)+f'，共 {count} 点。')
    ui.until("q('[data-send]:enabled')")
    ui.js("q('[data-send]').click()")
    ui.until(PICK, 60)
    assert ui.js("q('[data-send]').disabled&&q('[data-compact]').disabled&&!!q('[data-discard-sweep]')")
    assert ui.js("text('[data-tool-trace]').includes('已执行')&&!text('[data-tool-trace]').includes('propose_sweep')")
    ui.js("window.card=q('[data-sweep-approve]').closest('[data-sweep]').dataset.sweep")
    assert ui.js(f"""q('[data-sweep-approve]').closest('[data-sweep]').querySelectorAll('[data-stage=prepared]').length==={count}""")
    return '[data-sweep="'+ui.js('card')+'"]'


def launch(ui, selector, selected, policy):
    cells = selector+' [data-sweep-row] input'
    for i in range(ui.js(f"document.querySelectorAll('{cells}').length")):
        if i not in selected:
            ui.js(f"document.querySelectorAll('{cells}')[{i}].click()")
    select(ui, selector+' [data-sweep-policy]', policy)
    ui.js("q('[data-sweep-approve]').click()")
    ui.until("q('.sweep-banner')", 60)
    assert ui.js("q('[data-export-report]').disabled&&q('[data-send]').disabled")


def events(folder):
    return [json.loads(line)['event'] for line in (folder/'thread.jsonl').read_bytes().splitlines()]


def project(ui, folder, selector, selected):
    approved = next(json.loads(e['payload']) for e in reversed(events(folder))
                    if e['kind'] == 'sweep' and json.loads(e['payload'])['phase'] == 'approved')
    assert approved['selected_indices'] == list(selected)
    request = options(folder) | approved
    key = {k: request[k] for k in ('id', 'hash', 'through_seq', 'sweep_id', 'sweep_hash')}
    view = rpc(ui, 'report_sweep_data', request=dict(key=key))
    assert view['key'] == key and view['format'] == 'SweepView/v1' and len(view['plots']) == 7
    assert [p['index'] for p in view['points']] == list(selected)
    for pos, p in enumerate(view['points']):
        assert p['status'] == 'verified' and p['position'] == pos
        sample = p['sample']
        facts = rpc(ui, 'report_facts', reference={k: sample[k] for k in ('job_id', 'row_version', 'number')})
        assert facts['result_id'] == sample['result_id'] and facts['result_sha256'] == sample['expected_sha256']
        assert sample['calibration_evidence'] == facts['calibration_evidence']
        assert sample['calibration_evidence']['stage'] == 'solved' and not facts['nu_only_applicability']
        assert sample['source']['column'] == 0 and sample['source']['seq'] <= key['through_seq']
        assert sample['x']['value'] == 15+p['index']
        for metric in METRICS:
            actual = sample['metrics'][metric]
            assert all(facts['metrics'][metric][k] == actual[k] for k in ('status', 'unit', 'value'))
            field = f"#fact-{sample['source']['seq']}-0-{metric}"
            assert ui.js(f"Number(q('{selector} {field}').dataset.value)") == actual['value']
    assert not ui.js("!!q('.rp-log canvas,[data-facts]')")
    return view


def charts(ui, selector, view):
    for name in METRICS:
        select(ui, selector+' [data-chart-metric]', name)
        ui.until(f"q('{selector} [data-chart-metric]').value==='{name}'&&q('{selector} .scan-graphic svg')")
        assert ui.js(f"q('{selector} .scan-graphic svg').getAttribute('viewBox')==='0 0 1600 900'")
    ui.js(f"q('{selector} [data-chart=tradeoff]').click()")
    ui.until(f"q('{selector} [data-chart-side]')")
    for i, side in enumerate('AB'):
        select(ui, selector+' [data-chart-side]', side)
        ui.until(f"text('{selector} .scan-title').includes('{side} 侧')")
        marked = ui.js(f"[...document.querySelectorAll('{selector} [data-frontier=true]')].map(n=>+n.dataset.chartIndex)")
        assert marked == view['plots'][5+i]['nondominated_indices']
    ui.js(dict(method='Emulation.setFocusEmulationEnabled', params=dict(enabled=True)))
    for point in view['points']:
        mark = selector+f' [data-chart-index="{point["index"]}"]'
        ui.js(f"q('{mark}').focus()")
        ui.until(f"q('{selector} [role=tooltip]')")
        assert '#'+str(point['sample']['number']) in ui.js(f"text('{selector} [role=tooltip]')")
        ui.js(f"q('{mark}').dispatchEvent(new KeyboardEvent('keydown',{{key:'Enter',bubbles:true}}))")
        ui.until(f"+q('{selector} [data-selected=true]').dataset.sweepRow==={point['index']}")
        ui.js(f"q('{mark}').dispatchEvent(new KeyboardEvent('keydown',{{key:'Escape',bubbles:true}}))")
        ui.until(f"!q('{selector} [role=tooltip]')")


def chart_file(ui, selector, fmt, path=None, *, refused=False):
    button = selector+f' [data-save-chart={fmt}]'
    title = '另存 '+fmt.upper()+' · 请选择新文件名'
    ui.js(f"q('{button}').click()")
    dialog = win.wait(lambda: win.window(ui.proc.pid, title))
    if path:
        edit = win.wait(lambda: filename_edit(dialog))
        sleep(.2)
        assert MESSAGE(edit, 12, 0, str(path.absolute()))
    assert win.post(dialog, 0x111, 1 if path else 2, 0)
    win.wait(lambda: not win.window(ui.proc.pid, title))
    if refused:
        ui.until("q('.rp-alert[role=alert]')")
        ui.js("q('.rp-alert button').click()")
    ui.until(f"q('{button}:enabled')")
    if not refused:
        assert (path.name if path else '已取消保存') in ui.js(f"text('{selector}')")


def check_png(data):
    with Image.open(BytesIO(data)) as image:
        assert image.format == 'PNG' and image.size == (3200, 1800)
        image.load()
        for box in [(100, 35, 2200, 180), (410, 320, 3000, 1360), (100, 1560, 3100, 1760)]:
            values = image.crop(box).convert('L')
            assert sum(values.histogram()[:210]) > 400, box


def export(ui, folder, selector, view):
    svg, png = (ui.files / f'扫描 图表.{fmt}' for fmt in ('svg', 'png'))
    chart_file(ui, selector, 'svg')
    chart_file(ui, selector, 'svg', svg)
    chart_file(ui, selector, 'png', png)
    check_png(png.read_bytes())
    root = ElementTree.parse(svg).getroot()
    assert root.attrib['viewBox'] == '0 0 1600 900'
    for node in root.iter():
        assert node.tag.split('}')[-1] in {'svg', 'rect', 'circle', 'text', 'line', 'path', 'g'}
        assert not any(k.startswith('on') or 'href' in k or 'url(' in v for k, v in node.attrib.items())
    labels = ''.join(root.itertext())
    for p in view['points']:
        assert '#'+str(p['sample']['number']) in labels
    for mark in view['plots'][6]['marks']:
        axis = view['plots'][6]['axes']
        x, y = [(mark[k]-axis[k]['min'])/(axis[k]['max']-axis[k]['min']) for k in 'xy']
        cx, cy = round(440+2540*x), round(1324-980*y)
        with Image.open(png) as image:
            patch = image.crop((cx-26, cy-26, cx+26, cy+26)).convert('L')
            assert sum(patch.histogram()[:200]) > 100
    ui.js("q('[data-export-report]').click()")
    ui.until("document.querySelectorAll('[data-export-charts] input:checked').length===2")
    cutoff = view['points'][0]['sample']['source']['seq']
    select(ui, '[name=through_seq]', cutoff)
    ui.until("!q('[data-export-charts]')&&q('[data-export-save]:enabled')")
    select(ui, '[name=through_seq]', options(folder)['through_seq'])
    ui.until("document.querySelectorAll('[data-export-charts] input:checked').length===2")
    save(ui, None)
    for ext, embed in [('html', True), ('md', False), ('md', True)]:
        if ext == 'md':
            ui.js("q('[value=markdown]').click()")
            ui.until("q('[name=embed_png]')")
            if embed:
                ui.js("q('[name=embed_png]').click()")
        path = ui.files / f'离线 图表 {embed}.{ext}'
        save(ui, path, ext.upper())
        text = path.read_text(encoding='utf-8')
        assert not re.search(r'<(?:svg|script|iframe|object)\b|https?://|onerror\s*=', text, re.I)
        if ext == 'html':
            assert 'Content-Security-Policy' in text
        images = re.findall(r'data:image/png;base64,([A-Za-z0-9+/=]+)', text)
        assert len(images) == (2 if embed else 0)
        for image in images:
            check_png(base64.b64decode(image, validate=True))
        assert all('#'+str(p['sample']['number']) in text for p in view['points'])
    ui.js("q('.export-dialog [aria-label=关闭]').click()")
    ui.until("!q('dialog')")
    before = svg.read_bytes()
    chart_file(ui, selector, 'svg', svg, refused=True)
    assert svg.read_bytes() == before
    invalid = ui.files/'拒绝错误扩展.txt'
    chart_file(ui, selector, 'svg', invalid, refused=True)
    assert not invalid.exists()
    return dict(svg=sha256(svg.read_bytes()).hexdigest(), png=sha256(png.read_bytes()).hexdigest())


def visible(ui, selector, count):
    ui.until(f"q('{selector}')")
    ui.js(f"q('{selector}').scrollIntoView({{block:'center'}})")
    ui.until(IDLE+f"&&document.querySelectorAll('{selector} [data-state=verified]').length==={count}", 90)


def missing(ui, selector, view):
    sample = view['points'][1]['sample']
    job = next(ui.v1.glob(f"runs/*/jobs/{sample['job_id']}/terminal.json"))
    result = Path(json.loads(job.read_text(encoding='utf-8'))['outputs']['result'])
    assert result.resolve().is_relative_to(ui.v1.resolve())
    held = result.with_suffix('.held')
    assert not held.exists()
    result.rename(held)
    retry = f"q('{selector} [data-recheck-sweep]').click()"
    try:
        ui.js(retry)
        visible(ui, selector, 2)
        assert ui.js(f"q('{selector} [data-state=unavailable]')&&!q('{selector} .trend-line')")
        assert ui.js(f"document.querySelectorAll('{selector} [data-inspect-sweep]').length===2")
        request = dict(key=view['key'], view_digest=view['view_digest'], index=view['points'][0]['index'])
        assert ui.js("rpc('report_sweep_inspect',{request:"+json.dumps(request)+"}).then(()=>false,()=>true)")
    finally:
        held.rename(result)
    ui.js(retry)
    visible(ui, selector, 3)


def reread(ui, folder, cards):
    ui.js("q('[data-create]').click()")
    ui.until("!q('[data-tool-trace]')&&!q('.rp-log')")
    ui.js(f'''q('[data-thread="{folder.name}"] .rp-select').click()''')
    for card, count in cards.items():
        visible(ui, card, count)
    assert ui.js("document.querySelectorAll('[data-state=verified]').length>=21&&!q('[data-tool-trace]')")
    assert 'ToolStep/v1' not in (folder/'thread.jsonl').read_text(encoding='utf-8')
    ui.js("q('[data-export-report]').click()")
    ui.until("q('[data-export-charts]')")
    assert ui.js("document.querySelectorAll('[data-export-charts] input:checked').length") == 2*len(cards)
    ui.js("q('.export-dialog [aria-label=关闭]').click()")
    ui.until("!q('dialog')")


def main():
    REPORTS.mkdir(exist_ok=True, parents=True)
    app = copy_stage('离线 扫描验收')
    ui = start(app)
    report = dict(cards={}, passed=False)
    try:
        modal(ui)
        select(ui, '[data-protocol]', 'openai_chat_completions')
        add_model(ui, 'gpt-test')
        password(ui, OTHER)
        ui.until("!q('dialog')&&q('[data-model-pill]')")
        plan = propose(ui, 2)
        folder = ui.v1/'threads'/ui.js("q('.rp-selected').dataset.thread")
        ui.js("q('[data-discard-sweep]').click()")
        ui.until(IDLE+"&&!q('[data-sweep-approve]')")
        assert ui.js(f"text('{plan}').includes('已过期')")
        for n, slots in [(3, range(3)), (2, range(2)), (8, [1, 3, 6]), (8, range(8)), (8, range(8))]:
            card = propose(ui, n)
            policy = 'continue_on_error' if n == 8 else 'stop_on_error'
            launch(ui, card, slots, policy)
            ui.until(IDLE, 600)
            visible(ui, card, len(slots))
            view = project(ui, folder, card, slots)
            report['cards'][card] = len(slots)
            if n == 3:
                missing(ui, card, view)
                charts(ui, card, view)
                report['exports'] = export(ui, folder, card, view)
                ui.js(f"q('{card} [data-inspect-sweep]').click()")
                ui.until("q('[data-run][aria-pressed=true]')&&q('article .plot canvas')", 60)
                assert ui.js("q('[data-run][aria-pressed=true]').dataset.job") == view['points'][0]['sample']['job_id']
                ui.js("q('[data-mode=report]').click()")
                visible(ui, card, 3)
                prompt(ui, '保留我的草稿')
                simulate(ui, frame(dict(content='已核对。<script>测试</script>'))+frame({}, 'stop'))
                ui.js(f"q('{card} [data-sweep-summarize]').click()")
                ui.until(IDLE+"&&q('[aria-label=复制回答]')&&records.some(v=>v?.request?.provider_id&&v.request.view_digest)")
                assert ui.js("q('[data-prompt]').value==='保留我的草稿'&&!q('.rp-log script')")
                request = ui.js("records.findLast(v=>v?.request?.provider_id&&v?.request?.view_digest).request")
                assert set(request) == {'key', 'view_digest', 'provider_id', 'request_id'}
            if n == 8 and len(slots) == 3:
                assert not ui.js(f"!!q('{card} .trend-line')")
        reread(ui, folder, report['cards'])
        card = propose(ui, 8)
        launch(ui, card, range(8), 'continue_on_error')
        ui.until(f"q('{card} [data-state=verified]')&&q('.sweep-banner')", 180)
        ui.js("q('[data-mode=workbench]').click()")
        ui.until("q('.sweep-banner')&&q('.setup:enabled')")
        ui.js("q('.setup').click()")
        ui.until("q('.sweep-banner')&&q('.plan svg')&&!button('开始计算')")
        ui.js("q('.sweep-banner button:last-child').click()")
        ui.until("!q('.sweep-banner')", 90)
        ui.js("q('[data-mode=report]').click()")
        ui.until(IDLE+f"&&q('{card} [data-state=verified]')")
        count = ui.js(f"document.querySelectorAll('{card} [data-state=verified]').length")
        assert 1 <= count < 8
        report['partial'] = count
        card = propose(ui, 8)
        launch(ui, card, range(8), 'stop_on_error')
        report['closed'] = ui.stop(active=True)
        ui.cleanup()
        attempts = set(ui.v1.glob('runs/*/jobs/*/job.json'))
        assert attempts
        ui = Desktop(app, suite='shell')
        ui.start(report=True)
        ui.until(f'''q('[data-thread="{folder.name}"] .rp-select')''')
        ui.js(f'''q('[data-thread="{folder.name}"] .rp-select').click()''')
        ui.until(IDLE+f"&&q('{card}')&&!q('[data-tool-trace]')", 90)
        for card, count in report['cards'].items():
            visible(ui, card, count)
        assert attempts == set(ui.v1.glob('runs/*/jobs/*/job.json'))
        report['reopened'] = ui.stop()
        report['passed'] = True
    finally:
        ui.cleanup()
        (REPORTS/'report-sweep.json').write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding='utf-8')


if __name__ == '__main__':
    main()
