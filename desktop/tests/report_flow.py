"""Drive the local report UI and the real solver in a marked Windows lab."""
from ctypes import wintypes as wt
import json
import subprocess
from time import sleep
from uuid import uuid4

import installed_checks as win
from case_editor import resize
from case_roundtrip import capture
from report_shell import (INPUT, OTHER, audit, check_clean, environment,
                          history_state, password, start, switch)
from verify_kit import HERE, REPORTS, SOURCE, copy_stage, inventory
from workspace_lab import Lab

QUESTION = '用上海 2D 计算，149 ℃ 的空气以 22 m/s、27 ℃ 的水'
ROOM = "q('[data-report][aria-busy=false]')"
HIDDEN = 'never-project-this-reasoning'
FAKES = [INPUT, OTHER, 'sk-lab-custom-'+uuid4().hex, 'sk-lab-alt-'+uuid4().hex]


def offline_gate(lab):
    # Test the production branch without opening a real user workspace.
    test = subprocess.run(['cargo', 'test', '--locked', '--offline', 'production_never_reads_lab_transport'],
                          cwd=HERE.parent/'src-tauri', capture_output=True, check=True)
    assert b'1 passed' in test.stdout
    fixture(lab)
    env = {**lab.env, 'TM1_DESKTOP_TEST_NONCE': uuid4().hex, 'TM1_MOCK_TRANSPORT': '1'}
    r = subprocess.run(lab.command, cwd=lab.app, env=env, timeout=10)
    assert r.returncode != 0 and not lab.v1.exists()
    return dict(userModeMockReads=0, wrongNonceExit=r.returncode)


def frame(delta, finish=None):
    return 'data: '+json.dumps(dict(choices=[dict(index=0, delta=delta, finish_reason=finish)]),
                              ensure_ascii=False)+'\r\n\r\n'


def fixture(lab, *, answer=False):
    stream = frame(dict(reasoning_content=HIDDEN))
    if answer:
        stream += frame(dict(content='正在读取已选条件，将分别检查入口的温度、压力和流速。')) + frame(dict(content='延时测试'*250)) + frame({}, 'stop')
    else:
        args = json.dumps(dict(preset='shanghai-2d', changes=[
            dict(field='a_temperature', quote='149 ℃'), dict(field='a_velocity', quote='22 m/s'),
            dict(field='b_temperature', quote='27 ℃')]), ensure_ascii=False)
        stream += frame(dict(content='已按上海二维算例整理入口条件。请核对带有原文标记的数值，以及由预设补全的水速和压力。'))
        for i, part in enumerate([args[:19], args[19:]]):
            stream += frame(dict(tool_calls=[dict(index=0, id='' if i else 'call1', type='function',
                                 function=dict(name='' if i else 'propose_case', arguments=part))]))
        stream += frame({}, 'tool_calls')
    script = dict(models=json.dumps(dict(data=[dict(id=k) for k in ('test-llm', 'test-pro', 'deepseek-chat')])),
                  streams=[stream+'data: [DONE]\n\n'], delay_ms=40)
    (lab.files/'mock-transport.json').write_text(json.dumps(script), encoding='utf-8')


def snap(ui, report, name):
    sleep(.18)
    assert not ui.js("""[...document.querySelectorAll('.rp-body,.rp-log,.rp-scroll,.rp-modal,.rp-diff>div,aside,.rp-composer,.rp-facts,header')]
      .filter(e=>e.scrollWidth>e.clientWidth+1||e.getBoundingClientRect().right>innerWidth+1).map(e=>e.className)""")
    assert ui.js("!/\\b3[AB]\\b/.test(document.body.innerText)")
    report['shots'].append(capture(ui, name, stationary=True))
    print('Capture', name, flush=True)


def select(ui, selector, value):
    ui.js(f"{{const s=q('{selector}'); s.value='{value}';s.dispatchEvent(new Event('change',{{bubbles:true}}))}}")


def modal(ui):
    ui.js("q('[data-settings=model]').click()")
    ui.until("q('.rp-modal [data-secret]')")


def custom(ui, report, i):
    ui.js("q('[data-provider=new]').click()")
    ui.until("q('[data-base]')&&!q('[data-base]').value")
    assert ui.js("q('[data-save-service]').disabled")
    ui.js(f"""edit(q('[data-display]'),'实验室服务 {i}');edit(q('[data-base]'),'https://lab{i}.invalid/v1')""")
    ui.js("q('.rp-trust input').click();q('[data-add-model]').click()")
    ui.until("q('[data-model-id]')")
    select(ui, '[data-protocol]', 'openai_responses')
    ui.js("edit(q('[data-model-id]'),'lab-reasoner');edit(q('[data-model-name]'),'热工分析');q('[data-thinking]').click()")
    ui.js("q('.rp-advanced summary').click()")
    select(ui, '[data-proxy]', 'explicit_https')
    ui.until("q('[data-address]')")
    ui.js("edit(q('[data-address]'),'127.0.0.1:7890');q('.rp-scroll').scrollTop=500")
    if i == 1:
        snap(ui, report, '03-dsh-settings-custom-api')
    ui.js("q('[data-add-ok]').click()")
    ui.until("q('[data-save-service]:enabled')")
    password(ui, FAKES[i+1])
    ui.until("!q('dialog')")
    modal(ui)
    assert ui.js("q('[data-protocol]').value==='openai_responses'&&q('[data-model]').value==='lab-reasoner'")


def configure(ui, report):
    modal(ui)
    ui.js("q('[data-provider=deepseek]').click()")
    ui.until("q('[data-model]').value==='deepseek-chat'")
    select(ui, '[data-model]', 'deepseek-reasoner')
    ui.js("q('[aria-label=显示密钥]').click()")
    ui.until("q('[data-secret]').type==='text'")
    ui.js("q('[aria-label=隐藏密钥]').click()")
    for key in [INPUT, OTHER]:
        password(ui, key)
        ui.until("!q('dialog')&&text('[data-settings=model]').includes('deepseek-reasoner')")
        modal(ui)
        assert ui.js("text('[data-mask]')").endswith(key[-4:])
    snap(ui, report, '02-dsh-settings-providers')
    ui.js("q('[data-fetch]').click()")
    ui.until("q('.rp-fetched input')")
    assert ui.js("document.querySelectorAll('.rp-fetched input').length===2&&q('[data-pick]').disabled")
    ui.js("q('.rp-fetched input[value=test-pro]').click()")
    ui.js("q('[data-pick]').click()")
    ui.until("q('[data-model]').value==='deepseek-reasoner'&&q('[data-model] option[value=test-pro]')")
    ui.js("q('[data-save-service]').click()")
    ui.until("!q('dialog')")
    snap(ui, report, '01-report-home-ready-1300')
    modal(ui)
    custom(ui, report, 1)
    custom(ui, report, 2)
    ui.until("document.querySelectorAll('[data-remove-provider]').length===2")
    ui.js("q('[data-delete-key]').click()")
    ui.js("q('[data-confirm-delete]').click()")
    ui.until("!q('[data-delete-key]')&&q('[data-save-service]:enabled')")
    ui.js("q('.rp-picked [data-remove-provider]').click()")
    ui.js("q('[data-confirm-provider]').click()")
    ui.until("document.querySelectorAll('[data-remove-provider]').length===1&&q('[data-save-service]:enabled')")
    ui.js("q('[data-provider=deepseek]').click()")
    assert ui.js("q('[data-model] option[value=test-pro]')&&!q('[data-model] option[value=test-llm]')")
    ui.js("q('[data-save-service]').click()")
    ui.until("!q('dialog')&&text('[data-settings=model]').includes('deepseek-reasoner')")
    assert ui.js("window.transfers") == 4
    # The quick selector must retain the active endpoint and the stored key.
    for model in ['test-pro', 'deepseek-reasoner']:
        select(ui, '.rp-model-select select', json.dumps(['deepseek', model], separators=(',', ':')))
        ui.until(ROOM+f"&&text('[data-settings=model]').includes('{model}')")
    assert ui.js("window.transfers") == 4
    report.update(masked=True, keySubmissions=4, rotated=True, deleted=True, customApis=2, modelSelection=True)
    audit(ui, report, [*FAKES, HIDDEN])


def inspect_workbench(ui, report):
    switch(ui, 'workbench')
    ui.until("q('[data-edit=solver]:enabled')")
    assert ui.js("""[...document.querySelectorAll('.edit-links button')].map(e=>e.textContent).join()==='外域,流体,端口,求解'""")
    snap(ui, report, '09-workbench-slim-inspector-1300')
    ui.js("q('[data-edit=solver]').click()")
    ui.until("q('[data-apply]:enabled')&&!q('.advanced').open")
    snap(ui, report, '10-workbench-slim-solver-editor')
    ui.js("click('取消')")
    ui.until("q('[data-edit=solver]:enabled')")
    ui.js("""edit(q('[aria-label="A 侧入口温度"]'),'421.075')""")
    ui.until("button('开始计算')&&q('.project b')")
    switch(ui, 'report')


def solve(ui, report):
    ui.js("q('.rp-examples button').click()")
    assert ui.js("q('[data-prompt]').value") == QUESTION
    assert ui.js("""q('[data-prompt]').dispatchEvent(new KeyboardEvent('keydown',
      {key:'Enter',bubbles:true,cancelable:true,isComposing:true}))""")
    assert ui.js("q('[data-prompt]').value") == QUESTION
    assert ui.js("q('[data-policy]').value==='ask'")
    ui.js("q('[data-prompt]').dispatchEvent(new KeyboardEvent('keydown',{key:'Enter',bubbles:true,cancelable:true}))")
    ui.until("text('[data-stream]').includes('入口条件')", 5)
    ui.until("q('[data-approve]:enabled')")
    assert ui.js("text('.rp-selected strong')") == QUESTION[:36]
    first = ui.js("q('[data-proposal]').dataset.proposal")
    fields = ui.js("""Object.fromEntries([...document.querySelectorAll('[data-field]')].map(e=>
      [e.dataset.field,[e.dataset.origin,e.querySelector('strong').innerText,e.querySelector('small').innerText]]))""")
    for name, value, raw in [('a_temperature', '422.15 K', '149 ℃'), ('b_temperature', '300.15 K', '27 ℃'),
                             ('a_velocity', '22 m/s', '22 m/s')]:
        assert fields[name] == ['你说的', value, '你说 '+raw], fields
    assert fields['b_velocity'][0] == '预设补全'
    snap(ui, report, '04-report-proposal-diff-1300')
    ui.js("q('[data-adjust=a_velocity]').click()")
    ui.until("q('[data-approve]:disabled')")
    ui.js("edit(q('.rp-diff input'),'22')")
    ui.js("q('[data-apply]').click()")
    ui.until("q('[data-approve]:enabled')&&approvals.length===2")
    assert ui.js("q('[data-field=a_velocity]').dataset.origin==='你改的'")
    assert ui.js("q('[data-proposal]').dataset.proposal") != first
    stale = ui.js("""rpc('report_approve',{...approvals[1],id:q('.rp-selected').dataset.thread,token:approvals[0].token})
                    .then(()=>'',e=>String(e))""")
    assert '审批已失效' in stale and not history_state(ui.v1)
    fixture(ui.lab, answer=True)
    ui.js("{const el=q('[data-approve]'); el.click();el.click()}")
    ui.until("q('[data-solving]')&&q('[data-pause]')")
    ui.js("q('[data-mode=workbench]').click()")
    ui.until("button('暂停')")
    ui.js("q('[data-mode=report]').click()")
    ui.until("q('[data-solving]')")
    snap(ui, report, '05-report-solving-progress')
    tid = ui.js("q('.rp-selected').dataset.thread")
    ui.js("q('[data-create]').click()")
    ui.until("q('[data-send]')&&!q('[data-solving]')&&"+ROOM)
    ui.js("""{const e=q('[data-prompt]');Object.getOwnPropertyDescriptor(HTMLTextAreaElement.prototype,'value').set.call(e,'说明入口条件');
      e.dispatchEvent(new Event('input',{bubbles:true}))}""")
    ui.js("q('[data-send]').click()")
    ui.until("text('[data-stream]').includes('正在读取')", 4)
    ui.js("q('[data-abort]').click()")
    ui.until("!q('[data-stream]')&&q('[data-speech=cancelled]')")
    assert ui.js("rpc('job',{action:'status'}).then(j=>j.state)") == 'running'
    ui.js(f"""q('[data-thread="{tid}"] .rp-select').click()""")
    ui.until("q('[data-solving]')")
    ui.until("q('[data-facts]')", 90)
    assert ui.js("text('[data-verdict]')==='不可用于设计'&&text('[data-q]').endsWith('W/m')")
    attempts = history_state(ui.v1)
    assert len(attempts) == 1 and attempts[0][2] == 'completed'
    assert ui.js("q('[data-facts]').dataset.facts") == attempts[0][1]
    ui.js("q('.rp-alert button')?.click()")
    ui.until(ROOM+"&&q('[data-facts]')")
    report.update(fields=fields, stale=stale, attempts=attempts, abortKeptRun=True, q=ui.js("text('[data-q]')"))
    snap(ui, report, '06-report-grounded-result-1300')
    hwnd = win.window(ui.proc.pid)
    assert win.post(hwnd, 0x112, 0xf030, 0)
    ui.until("innerWidth===2560&&innerHeight===1369")
    snap(ui, report, '07-report-flow-wide-2560')
    assert win.post(hwnd, 0x112, 0xf120, 0)
    ui.until("innerWidth===1300")
    resize(ui, 940, 610)
    snap(ui, report, '08-report-flow-narrow-940')
    resize(ui, 1300, 760)
    ui.js("q('[data-view]').click()")
    ui.until("q('.plot canvas')")
    assert ui.js("text('header').includes('#1')")
    ui.js("q('[data-mode=report]').click()")
    ui.until("q('[data-facts]')")
    audit(ui, report, [*FAKES, HIDDEN])
    return ui.js("q('.rp-selected').dataset.thread")

def check_policy(report):
    app = copy_stage('直接计算与引用')
    ui = start(app)

    def send(question, tool, args, *, follow=False):
        delta = dict(tool_calls=[dict(id='selected', index=0, type='function',
                                      function=dict(name=tool, arguments=json.dumps(args)))])
        streams = [frame(delta)+frame({}, 'tool_calls')+'data: [DONE]\n\n']
        if follow:
            streams.append(frame(dict(content='已按选择的运行记录核对结果。'))+frame({}, 'stop')+'data: [DONE]\n\n')
        script = dict(models='{}', streams=streams, delay_ms=15)
        (ui.lab.files/'mock-transport.json').write_text(json.dumps(script), encoding='utf-8')
        ui.js("""{const e=q('[data-prompt]');Object.getOwnPropertyDescriptor(HTMLTextAreaElement.prototype,'value')
            .set.call(e,"""+json.dumps(question)+""");e.dispatchEvent(new Event('input',{bubbles:true}))}""")
        ui.until("q('[data-send]:enabled')")
        ui.js("q('[data-send]').click()")

    try:
        modal(ui)
        password(ui, OTHER)
        ui.until("!q('dialog')&&text('[data-settings=model]').includes('OpenAI')")
        modal(ui)
        ui.js("q('[data-fetch]').click()")
        ui.until("text('dialog [role=alert]').includes('测试工作区未提供离线响应')")
        ui.js("q('[aria-label=关闭]').click()")
        ui.until("!q('dialog')")
        select(ui, '[data-policy]', 'auto')
        send('用空气三维预设直接计算', 'propose_case', dict(preset='air-3d', changes=[]))
        ui.until("q('[data-approve]:enabled')")
        assert ui.js("text('.rp-log').includes('预检提示（2）')") and not history_state(ui.v1)
        ui.js("q('[data-create]').click()")
        ui.until("q('[data-policy]:enabled')&&!q('.rp-log')")
        select(ui, '[data-policy]', 'auto')
        send('用空气二维预设直接计算', 'propose_case', dict(preset='air-2d', changes=[]))
        ui.until("q('[data-facts]')", 90)
        assert ui.js("text('[data-q]').endsWith(' W/m')&&q('[data-verdict]').dataset.verdict==='eligible'")
        assert ui.js("q('[data-policy]').value==='ask'")
        job = ui.js("q('[data-facts]').dataset.facts")
        ui.until("q('.rp-refer select option:not([disabled])')")
        select(ui, '.rp-refer select', job)
        ui.until("q('.rp-chips button')")
        send('核对引用历史', 'get_run_result', dict(number=1), follow=True)
        ui.until(ROOM+"&&text('[data-speech=assistant]').includes('已按选择')")
        send('没有引用再读取一次', 'get_run_result', dict(number=1), follow=True)
        ui.until("q('[data-speech=error]')&&text('.rp-alert').includes('请先从运行历史选择')")
        assert len(history_state(ui.v1)) == 1
        audit(ui, report)
        report.update(policy=dict(warningsRequireApproval=True, directQ=ui.js("text('[data-q]')"),
                                  readSelected=True, refusedUnselected=True, missingFixtureRefused=True))
        ui.stop()
    finally:
        ui.cleanup()


def recover(app, lab, tid, report):
    assert history_state(lab.v1) == report['attempts']
    folder = lab.v1/'threads'/tid
    path = folder/'thread.jsonl'
    lines = path.read_bytes().splitlines(keepends=True)
    assert json.loads(lines[-1])['event']['kind'] == 'binding'
    (lab.files/'complete.jsonl').write_bytes(b''.join(lines))
    path.write_bytes(b''.join(lines[:-1]))
    broken = lab.v1/'threads'/str(uuid4())
    broken.mkdir()
    (broken/'thread.jsonl').write_bytes(b'broken\n')
    ui = start(app)
    try:
        ui.until("q('[data-health=corrupt]')")
        ui.js("q('[data-health=corrupt] .rp-select').click()")
        ui.until("q('.rp-damaged')&&q('[data-create]:enabled')")
        ui.js(f"""q('[data-thread="{tid}"] .rp-select').click()""")
        ui.until("q('[data-facts]')")
        restored = [json.loads(line)['event'] for line in path.read_bytes().splitlines()]
        refs = [json.loads(e['payload']) for e in restored if e['kind'] == 'binding']
        assert len(refs) == 1 and refs[0]['job_id'] == report['attempts'][0][1]
        assert history_state(ui.v1) == report['attempts']
        audit(ui, report, [*FAKES, HIDDEN])
        ui.stop()
    finally:
        ui.cleanup()
    report.update(reconciled=refs, damagedReadOnly=True)


def run():
    REPORTS.mkdir(exist_ok=True, parents=True)
    app = copy_stage('对话求解 验收')
    lab = Lab(app)
    report = dict(shots=[], audits=[], gate=offline_gate(lab))
    ui = start(app)
    ui.suite = ''
    try:
        assert win.U.SetWindowPos(wt.HWND(win.window(ui.proc.pid)), wt.HWND(-1), 0, 0, 0, 0, 3)
        configure(ui, report)
        inspect_workbench(ui, report)
        tid = solve(ui, report)
        switch(ui, 'workbench')
        ui.js("q('.setup').click()")
        ui.until("button('开始计算')")
        assert ui.js("""q('[aria-label="A 侧入口温度"]').value""") == '421.075'
        switch(ui, 'report')
        win.kill_worker(ui.worker, ui.proc.pid, ui.app_root)
        ui.until("button('重新连接')")
        ui.js("click('重新连接')")
        ui.until(ROOM+"&&q('[data-facts]')")
        old = ui.generation
        ui.identify()
        assert ui.generation != old
        ui.pids.update(win.children(ui.proc.pid))
        assert history_state(ui.v1) == report['attempts']
        report.update(reconnect=True, draftPreserved=True)
        audit(ui, report, [*FAKES, HIDDEN])
        ui.stop()
    finally:
        ui.cleanup()
    recover(app, lab, tid, report)
    environment(app, lab, report)
    check_policy(report)
    assert inventory(app) == inventory(SOURCE)
    assert not (lab.root/'local/TM1-Next').exists()
    scanned = 0
    for path in lab.root.rglob('*'):
        if path.is_file() and not path.is_symlink():
            data = path.read_bytes()
            check_clean(data)
            for secret in FAKES[2:]:
                assert all(secret.encode(enc) not in data for enc in ('utf-8', 'utf-16-le')), path.name
            if path.parent != lab.files:
                assert HIDDEN.encode() not in data, path.name
            scanned += 1
    assert len(report['shots']) == 10 and all(s['clear9'] for s in report['shots'])
    report.update(scannedFiles=scanned, leaked=0, passed=True)
    (REPORTS/'report-flow.json').write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding='utf-8')
    print('PASS', report['q'], report['attempts'], report['gate'], scanned)


if __name__ == '__main__':
    run()
