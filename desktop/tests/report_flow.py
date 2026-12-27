"""Drive the local report UI and the real solver in a marked Windows lab."""
from ctypes import wintypes as wt
import json
import subprocess
from time import sleep
from uuid import uuid4

import installed_checks as win
from case_editor import resize
from case_roundtrip import capture
from report_shell import (INPUT, OTHER, add_model, audit, check_clean, environment,
                          history_state, open_settings, password, start, switch)
from verify_kit import HERE, REPORTS, SOURCE, copy_stage, inventory, sha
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


def fixture(lab, *, answer=False, mixed=False):
    stream = frame(dict(reasoning_content=HIDDEN))
    if answer:
        stream += frame(dict(content='正在读取已选条件，将分别检查入口的温度、压力和流速。')) + frame(dict(content='延时测试'*250)) + frame({}, 'stop')
    else:
        args = json.dumps(dict(preset='shanghai-2d', changes=[
            dict(field='a_temperature', quote='440 K'), dict(field='b_temperature', quote='405 K'),
            dict(field='b_pressure', quote='1800 kPa')] if mixed else [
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
    open_settings(ui)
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
    assert ui.js("text('dialog').includes('服务名称')&&text('dialog').includes('模型别名')&&!text('dialog').includes('显示名称')")
    assert ui.js("q('[data-save-service]').disabled&&text('.rp-actions').includes('先完成上方模型编辑')")
    ui.js("q('[data-add-ok]').click()")
    ui.until("q('[data-save-service]:enabled')")
    password(ui, FAKES[i+1])
    ui.until("!q('dialog')")
    modal(ui)
    assert ui.js("q('[data-protocol]').value==='openai_responses'&&q('[data-model]').value==='lab-reasoner'")


def contrast(ui, report, name, selector, pseudo=None):
    pair = ui.js(r"""((sel,pseudo)=>{
      const el=q(sel), fg=getComputedStyle(el,pseudo).color
      let bg
      for(let p=el;p;p=p.parentElement){
        bg=getComputedStyle(p).backgroundColor
        if(!bg.startsWith('rgba'))break
      }
      const lum=c=>c.match(/\d+/g).slice(0,3).map(v=>v/255)
        .map(x=>x<=.04045?x/12.92:((x+.055)/1.055)**2.4)
        .reduce((a,x,i)=>a+x*[.2126,.7152,.0722][i],0)
      return {fg,bg,ratio:(lum(bg)+.05)/(lum(fg)+.05)}
    })("""+json.dumps(selector)+','+json.dumps(pseudo)+')')
    assert pair['ratio'] >= 4.5, (name, pair)
    report.setdefault('contrast', {})[name] = pair


def prompt(ui, text):
    ui.js("""{const e=q('[data-prompt]');Object.getOwnPropertyDescriptor(HTMLTextAreaElement.prototype,'value')
        .set.call(e,"""+json.dumps(text)+""");e.dispatchEvent(new Event('input',{bubbles:true}))}""")


def configure(ui, report):
    modal(ui)
    ui.js("q('[data-provider=deepseek]').click()")
    ui.until("q('[data-model]').value===''")
    add_model(ui, 'deepseek-chat')
    add_model(ui, 'deepseek-reasoner', reasoning=True)
    select(ui, '[data-model]', 'deepseek-reasoner')
    ui.js("q('[aria-label=显示密钥]').click()")
    ui.until("q('[data-secret]').type==='text'")
    ui.js("q('[aria-label=隐藏密钥]').click()")
    assert ui.js("!q('.rp-tabs,[data-builtin]')&&!text('.rp-picked').includes('编辑')")
    password(ui, INPUT)
    ui.until("!q('dialog')&&text('[data-model-pill]').includes('deepseek-reasoner')")
    modal(ui)
    assert ui.js("text('[data-mask]')").endswith(INPUT[-4:])
    snap(ui, report, '02-dsh-settings-simplified')
    ui.js("q('.rp-model-row .danger').click()")
    ui.until("q('[data-undo-model]')")
    ui.js("q('[data-undo-model]').click()")
    ui.until("q('[data-model]').value==='deepseek-reasoner'")
    ui.js(f"edit(q('[data-secret]'),{json.dumps(OTHER)});q('[data-provider=openai]').click()")
    ui.until("q('[data-discard]')")
    ui.js("click('继续编辑')")
    ui.until("q('[data-fetch]:enabled')")
    ui.js("window.settingsDialog=q('dialog');q('[data-fetch]').click()")
    ui.until("q('.rp-fetched-list input')")
    assert ui.js("q('dialog[open]')===settingsDialog&&!q('[data-secret]').value")
    assert ui.js("text('[data-mask]')").endswith(OTHER[-4:])
    report['savedBeforeFetch'] = True
    assert ui.js("document.querySelectorAll('.rp-fetched-list input[type=checkbox]').length===2&&q('[data-pick]').disabled")
    ui.js("edit(q('[data-model-filter]'),'pro')")
    ui.until("document.querySelectorAll('.rp-fetched-list input[type=checkbox]').length===1")
    ui.js("q('.rp-fetched-list input[value=test-pro]').click()")
    ui.js("q('[data-pick]').click()")
    ui.until("q('[data-model]').value==='deepseek-reasoner'&&q('[data-model] option[value=test-pro]')")
    ui.js("q('[data-save-service]').click()")
    ui.until("!q('dialog')")
    assert ui.js("q('[data-mode=report][aria-pressed=true]:enabled')&&!!q('.example-heading h2')")
    ui.js(dict(method='Emulation.setFocusEmulationEnabled', params=dict(enabled=True)))
    ui.js("q('[data-mode=report]').click();q('[data-prompt]').focus()")
    assert ui.js("getComputedStyle(q('.rp-composer')).outlineWidth==='2px'")
    assert ui.js("q('h1')&&q('.rp-refer select').disabled&&q('.rp-refer').title==='完成计算后可引用'")
    assert ui.js("getComputedStyle(q('[data-send]')).borderTopColor==='rgba(0, 0, 0, 0)'")
    assert ui.js("!q('.rp-examples')")
    contrast(ui, report, 'placeholder', '[data-prompt]', '::placeholder')
    snap(ui, report, '01-report-home-1300')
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
    ui.until("!q('dialog')&&text('[data-model-pill]').includes('deepseek-reasoner')")
    assert ui.js("window.transfers") == 4
    # The unified model/effort popover must retain the active endpoint and stored key.
    for model in ['test-pro', 'deepseek-reasoner', 'deepseek-chat']:
        ui.js("q('[data-model-pill]').click()")
        ui.until("q('[data-model-popover]')")
        if ui.js("!!q('[data-open-models]')"):
            ui.js("q('[data-open-models]').click()")
        ui.until(f"q('[data-switch-model=\"deepseek:{model}\"]')")
        ui.js(f"q('[data-switch-model=\"deepseek:{model}\"]').click()")
        ui.until(ROOM+f"&&text('[data-model-pill]').includes('{model}')")
    assert ui.js("text('.rp-examples button').includes('空气 2D')&&text('.rp-examples').includes('上海 2D 空气–水换热算例')")
    assert ui.js("window.transfers") == 4
    report.update(masked=True, keySubmissions=4, rotated=True, deleted=True, customApis=2, modelSelection=True)
    audit(ui, report, [*FAKES, HIDDEN])


def inspect_workbench(ui, report):
    switch(ui, 'workbench')
    ui.until("q('[data-edit=solver]:enabled')")
    assert ui.js("""[...document.querySelectorAll('.edit-links button')].map(e=>e.textContent).join()==='外域,流体,端口,求解'""")
    contrast(ui, report, 'history', '.history-filter')
    ui.js("q('[data-edit=solver]').click()")
    ui.until("q('[data-apply]:disabled:not(.primary)')&&!q('.advanced').open&&text('.edit-status').startsWith('网格 · ')")
    assert ui.js("button('开始计算')&&text('.status')==='就绪'&&!text('.edit-title').includes('未应用')")
    snap(ui, report, '08-workbench-editor-readonly-1300')
    ui.js("click('取消')")
    ui.until("q('[data-edit=solver]:enabled')")
    ui.js("""edit(q('[aria-label="A 侧入口温度"]'),'421.075')""")
    ui.until("button('开始计算')&&q('.project b')")
    switch(ui, 'report')


def diagnostic(ui, target):
    ui.js(f"""{{const root=q('{target} .diagnostics')
      window.copyText=null
      Object.defineProperty(navigator.clipboard,'writeText',{{configurable:true,value:async text=>{{window.copyText=text}}}})
      root.querySelector('summary').click()}}""")
    ui.until(f"q('{target} details[open]')")
    ui.js(f"q('{target} [data-copy]').click()")
    ui.until(f"text('{target} [data-copy]')==='已复制'")
    raw = ui.js(f"""[...q('{target} .raw-lines').children].map(e=>e.textContent)""")
    assert len(raw) > 2 and ui.js('copyText') == chr(10).join(raw)
    summary = ui.js(f"text('{target} [data-summary]')")
    print('Summary', summary, flush=True)
    assert '物性温度' in summary and '273.15–363.15 K' in summary and '换热关联式' not in summary
    assert any('view=property,' in line for line in raw) and any('view=nu_raw,' in line for line in raw)
    ui.js(f"delete navigator.clipboard.writeText; q('{target} summary').click()")
    return dict(summary=summary, raw=raw, copyVerified=True)


def check_follow(ui, report):
    # Let real SSE chunks grow the log while a disclosure stays open.
    line = frame(dict(content='这是用于测量自动滚动的合成响应。' * 6))
    body = line * 20 + frame({}, 'stop') + 'data: [DONE]'+chr(10)*2
    (ui.lab.files/'mock-transport.json').write_text(json.dumps(dict(
        models='{}', streams=[body], delay_ms=30)), encoding='utf8')
    ui.js("q('[data-facts] summary').click()")
    ui.until("q('[data-facts] details[open]')")
    ui.js("""window.distance=()=>{const e=q('.rp-log');return e.scrollHeight-e.scrollTop-e.clientHeight};
        q('.rp-log').scrollTop=q('.rp-log').scrollHeight""")
    prompt(ui, '继续说明适用范围')
    ui.js("q('[data-send]').click()")
    ui.until("text('[data-stream]').length>360&&distance()<3&&!!q('details[open]')")
    ui.js("q('.rp-log').scrollTop=0")
    ui.until("text('[data-stream]').length>850&&distance()>150")
    assert ui.js("q('.rp-log').scrollTop===0")
    ui.js("q('.rp-log').scrollTop=q('.rp-log').scrollHeight")
    ui.until("!q('[data-stream]')&&distance()<3&&!!q('[data-facts] details[open]')")
    assert ui.js("getComputedStyle(q('[role=log]')).paddingBottom==='28px'")
    report['scroll'] = ['follow open details', 'retain manual scroll', 'resume at bottom']


def solve(ui, report):
    prompt(ui, '首页保留草稿')
    ui.js("q('[data-create]').click()")
    ui.until("q('[data-home-draft]')&&q('[data-prompt]').value===''")
    ui.js("q('[data-home-draft]').click()")
    ui.until(ROOM+"&&q('[data-prompt]').value==='首页保留草稿'")
    for index, token in enumerate(('绝压 10 MPa', '25 m/s，共 3 点'), 1):
        select(ui, '[data-policy]', 'auto')
        ui.js("q('[popovertarget=extra-examples]').click()")
        ui.until("q('#extra-examples:popover-open')")
        ui.js(f"q('#extra-examples button:nth-child({index})').click()")
        ui.until("!q('#extra-examples:popover-open')&&document.activeElement===q('[data-prompt]')")
        assert token in ui.js("q('[data-prompt]').value")
        assert ui.js("q('[data-policy]').value==='ask'&&!q('[data-stream]')&&!q('.rp-log')")
    ui.js("q('.rp-examples button:nth-child(2)').click()")
    assert ui.js("q('[data-prompt]').value") == QUESTION
    assert ui.js("""q('[data-prompt]').dispatchEvent(new KeyboardEvent('keydown',
      {key:'Enter',bubbles:true,cancelable:true,isComposing:true}))""")
    assert ui.js("q('[data-prompt]').value") == QUESTION
    assert ui.js("q('[data-policy]').value==='ask'&&q('[data-policy]').ariaLabel==='求解确认策略'"
                 "&&text('[data-policy]')==='求解前确认自动求解'")
    ui.js("q('[data-prompt]').dispatchEvent(new KeyboardEvent('keydown',{key:'Enter',bubbles:true,cancelable:true}))")
    ui.until("text('[data-stream]').includes('入口条件')", 5)
    ui.until("q('[data-approve]:enabled')")
    assert ui.js("text('.rp-selected strong')") == QUESTION[:36]
    first = ui.js("q('[data-proposal]').dataset.proposal")
    original_pa = ui.js("q('[data-field=a_pressure] strong').title")
    assert original_pa.endswith(' Pa') and original_pa.startswith('192362.401447277')
    fields = ui.js("""Object.fromEntries([...document.querySelectorAll('[data-field]')].map(e=>
      [e.dataset.field,[e.dataset.origin,e.querySelector('strong').innerText,e.querySelector('small').innerText]]))""")
    for name, value, raw in [('a_temperature', '422.15 K', '149 ℃'), ('b_temperature', '300.15 K', '27 ℃'),
                             ('a_velocity', '22 m/s', '22 m/s')]:
        assert fields[name] == ['你说的', value, '你说 '+raw], fields
    assert fields['b_velocity'][0] == '预设补全'
    assert ui.js("[...document.querySelectorAll('.rp-diff [data-group]')].map(e=>e.dataset.group).join()==='A,B,geometry'")
    assert ui.js("text('[data-field=a_pressure] strong').endsWith(' kPa')&&q('[data-field=a_pressure] strong').title.endsWith(' Pa')")
    for key in ['a_temperature', 'b_temperature', 'a_velocity', 'a_pressure']:
        ui.js(f"q('[data-adjust={key}]').click()")
        ui.until(f"q('[data-field={key}] input')")
    ui.until("q('[data-apply]')&&!q('[data-approve]:enabled')")
    assert ui.js("q('[data-field=a_temperature] select').value==='℃'&&q('[data-field=a_pressure] select').value==='kPa'")
    assert ui.js("q('[data-field=a_pressure] input').value==='192.362'&&text('[data-field=a_pressure] small')==='原值 192.362 kPa · 预设补全'")
    assert ui.js("text('[data-field=a_temperature] small')==='原值 149 ℃ · 你说 149 ℃'")
    ui.js("q('[data-apply]').click()")
    ui.until("q('[data-approve]:enabled')")
    assert ui.js("records.filter(r=>r.changes).length===0&&approvals.length===1")
    for key in ['a_temperature', 'b_temperature', 'a_velocity', 'a_pressure']:
        ui.js(f"q('[data-adjust={key}]').click()")
    select(ui, '[data-field=b_temperature] select', 'K')
    ui.js("edit(q('[data-field=b_temperature] input'),'301.15')")
    ui.js("edit(q('[data-field=a_temperature] input'),'150 ℃')")
    ui.js("edit(q('[data-field=a_velocity] input'),'0')")
    ui.js("q('[data-apply]').click()")
    ui.until("q('[data-proposal] [role=alert]')&&q('[data-field=a_velocity] input').value==='0'")
    ui.js("edit(q('[data-field=a_velocity] input'),'22')")
    ui.js("q('[data-adjust=wall]').click()")
    ui.js("edit(q('[data-field=wall] input'),'200')")
    ui.js("q('[data-apply]').click()")
    ui.until(ROOM+"&&q('[data-proposal] [role=alert]')&&q('[data-field=wall] input').value==='200'")
    ui.js("q('[data-field=wall] button').click()")
    assert ui.js("q('[data-field=b_temperature] input').value==='301.15'")
    ui.js("q('[data-field=a_velocity] button').click();q('.rp-log').scrollTop=0")
    ui.until("q('[data-adjust=a_velocity]')")
    assert ui.js("[...document.querySelectorAll('.rp-adjust input')].every(e=>e.scrollWidth<=e.clientWidth)")
    snap(ui, report, '03-report-proposal-grouped-edit')
    resize(ui, 940, 610)
    assert ui.js("text('.rp-title')===text('[data-speech=user]')&&text('.history-trigger').startsWith('列表')&&q('.history-trigger').ariaLabel.includes('打开报告列表')")
    assert ui.js("getComputedStyle(q('.rp-diff')).gridTemplateColumns.split(' ').length===1")
    contrast(ui, report, 'reportTrigger', '.history-trigger')
    contrast(ui, report, 'reportCount', '.history-trigger small')
    ui.js("q('[data-proposal]').scrollIntoView()")
    snap(ui, report, '06-report-narrow-940')
    resize(ui, 1300, 760)
    ui.js("q('[data-adjust=a_velocity]').click()")
    ui.js("edit(q('[data-field=a_velocity] input'),'21.9')")
    ui.js("q('[data-apply]').click()")
    ui.until("q('[data-approve]:enabled')&&approvals.length===2")
    assert ui.js("text('[data-field=a_temperature] strong')==='423.15 K'&&text('[data-field=b_temperature] strong')==='301.15 K'")
    for key in ['a_temperature', 'b_temperature', 'a_velocity']:
        ui.js(f"q('[data-adjust={key}]').click()")
    ui.js("edit(q('[data-field=a_velocity] input'),'22')")
    ui.js("edit(q('[data-field=b_temperature] input'),'300.15 K')")
    ui.js("edit(q('[data-field=a_temperature] input'),'149 °C')")
    assert ui.js("q('[data-field=a_temperature] input').value==='149'&&q('[data-field=a_temperature] select').value==='℃'")
    ui.js("q('[data-apply]').click()")
    ui.until("q('[data-approve]:enabled')&&approvals.length===3")
    assert ui.js("q('[data-field=a_velocity]').dataset.origin==='你改的'")
    assert ui.js("text('[data-field=a_temperature] strong')==='422.15 K'&&text('[data-field=b_temperature] strong')==='300.15 K'")
    assert ui.js("text('[data-field=a_pressure] strong')") == fields['a_pressure'][1]
    report['batchEdit'] = ui.js("records.filter(r=>r.changes).map(r=>r.changes)")
    assert [len(v) for v in report['batchEdit']] == [3, 3, 3]
    assert all(c['field'] != 'a_pressure' for edit in report['batchEdit'] for c in edit)
    assert ui.js("q('[data-field=a_pressure] strong').title") == original_pa
    report['unchangedPa'] = original_pa
    assert ui.js("q('[data-field=a_pressure]').dataset.origin==='预设补全'")
    assert ui.js("q('[data-proposal]').dataset.proposal") != first
    stale = ui.js("""rpc('report_approve',{...approvals[2],id:q('.rp-selected').dataset.thread,token:approvals[0].token})
                    .then(()=>'',e=>String(e))""")
    assert '审批已失效' in stale and not history_state(ui.v1)
    fixture(ui.lab, answer=True)
    ui.js("{const el=q('[data-approve]'); el.click();el.click()}")
    ui.until("q('[data-solving]')&&q('[data-pause]')")
    ui.js("q('[data-mode=workbench]').click()")
    ui.until("button('暂停')")
    ui.js("q('[data-mode=report]').click()")
    ui.until("q('[data-solving]')")
    assert ui.js("text('.rp-selected small').includes('计算中')&&!!q('[data-stop]:not(.primary)')")
    assert ui.js("getComputedStyle(q('.preparing'),'::after').animationName==='prepare'||matchMedia('(prefers-reduced-motion:reduce)').matches")
    ui.until("!text('.rp-progress').startsWith('已运行 0 秒')")
    ui.js("click('停止计算')")
    ui.until("button('继续运行')&&button('确认停止')&&!q('[data-pause]')")
    snap(ui, report, '04-report-stop-confirm')
    ui.js("click('继续运行')")
    ui.until("button('停止计算')&&q('[data-solving]')")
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
    assert ui.js("q('[data-q]').title.startsWith(q('[data-q]').dataset.q)")
    report.update(fields=fields, stale=stale, attempts=attempts, abortKeptRun=True, q=ui.js("text('[data-q]')"))
    assert ui.js("q('[data-facts] .diagnostics')&&q('[data-facts] [data-stage=solved]')&&document.querySelectorAll('.rp-checks .green').length===2")
    assert ui.js("text('.rp-selected small').includes('已记录')&&!text('.rp-rail').includes('进行中')")
    assert ui.js("document.querySelectorAll('.rp-facts strong[title$=Pa]').length===2")
    assert ui.js("[...document.querySelectorAll('.rp-facts strong[title$=Pa]')].every(s=>s.innerText.endsWith(' kPa'))")
    ui.js("q('.rp-log').scrollTop=0")
    snap(ui, report, '05-shanghai-report-extrapolated')
    report['shanghai'] = evidence(ui, False)
    hwnd = win.window(ui.proc.pid)
    assert win.post(hwnd, 0x112, 0xf030, 0)
    ui.until("innerWidth===2560&&innerHeight===1369")
    assert ui.js("q('.rp-log').scrollWidth===q('.rp-log').clientWidth")
    assert win.post(hwnd, 0x112, 0xf120, 0)
    ui.until("innerWidth===1300")
    resize(ui, 940, 610)
    assert ui.js("q('.rp-title')&&q('.rp-log').scrollWidth===q('.rp-log').clientWidth")
    resize(ui, 1300, 760)
    ui.js("q('[data-view]').click()")
    ui.until("q('.plot canvas')")
    assert ui.js("text('header').includes('#1')&&q('.result-folder:not(.primary)')&&!q('.verdict.pass')&&!!q('.verdict .diagnostics')")
    assert ui.js("text('.run-badges').includes('适用范围未通过')&&text('.quantity').includes(text('footer [data-q]'))")
    assert ui.js("document.querySelectorAll('.run-badges .ok').length===1&&document.querySelectorAll('.status .ok').length===1")
    assert ui.js("text('.status').includes('适用范围未通过')&&document.querySelectorAll('aside .badge.green').length===2")
    snap(ui, report, '07-shanghai-workbench-extrapolated')
    assert ui.js("q('.readings+section h3').getBoundingClientRect().bottom<=q('.scroll').getBoundingClientRect().bottom")
    ui.js("q('.setup').click()")
    ui.until("q('[data-edit=solver]')")
    ui.js("q('[data-edit=solver]').click()")
    ui.until("q('[data-apply]:disabled:not(.primary)')&&q('[data-run]:enabled')")
    ui.js("q('[data-run]').click()")
    ui.until("q('.plot canvas')&&!q('.case-editor')")
    ui.js("q('[data-mode=report]').click()")
    ui.until("q('[data-facts]')")
    audit(ui, report, [*FAKES, HIDDEN])
    return ui.js("q('.rp-selected').dataset.thread")

def draft_cycle(ui, job):
    select(ui, '.rp-refer select', job)
    ui.until("q('.rp-chips button')")
    select(ui, '[data-policy]', 'auto')
    prompt(ui, '  保留原文与引用  ')
    current = ui.js("q('.rp-selected').dataset.thread")
    expected = "q('[data-prompt]').value==='  保留原文与引用  '&&text('.rp-chips').includes('#1')&&q('[data-policy]').value==='auto'"
    switch(ui, 'workbench')
    switch(ui, 'report')
    ui.until(expected)
    ui.js("q('[data-create]').click()")
    ui.until(ROOM+"&&!q('.rp-chips')&&q('[data-prompt]').value===''&&q('[data-policy]').value==='ask'")
    prompt(ui, '独立草稿')
    ui.js(f'''q('[data-thread="{current}"] .rp-select').click()''')
    ui.until(ROOM+'&&'+expected)
    select(ui, '[data-policy]', 'ask')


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
        select(ui, '[data-protocol]', 'openai_chat_completions')
        add_model(ui, 'gpt-test')
        password(ui, OTHER)
        ui.until("!q('dialog')&&q('[data-model-pill]').dataset.provider==='openai'")
        modal(ui)
        ui.js("q('[data-fetch]').click()")
        ui.until("text('dialog [role=alert]').includes('测试工作区未提供离线响应')")
        ui.js("q('[aria-label=关闭]').click()")
        ui.until("!q('dialog')")
        select(ui, '[data-policy]', 'auto')
        send('用空气三维预设直接计算', 'propose_case', dict(preset='air-3d', changes=[]))
        ui.until("q('[data-approve]:enabled')")
        assert ui.js("text('.rp-log [data-stage=prepared]').includes('实验标定外推')") and not history_state(ui.v1)
        ui.js("q('[data-create]').click()")
        ui.until("q('[data-policy]:enabled')&&!q('.rp-log')")
        select(ui, '[data-policy]', 'auto')
        send('用空气二维预设直接计算', 'propose_case', dict(preset='air-2d', changes=[]))
        ui.until("q('[data-approve]:enabled')&&q('[data-proposal] [data-stage=prepared]')")
        assert not history_state(ui.v1)
        ui.js("q('[data-approve]').click()")
        ui.until("q('[data-facts] [data-stage=solved]')", 90)
        assert ui.js("text('[data-q]').endsWith(' W/m')&&q('[data-verdict]').dataset.verdict==='rejected'")
        direct_q = ui.js("text('[data-q]')")
        assert direct_q == '31,145.10 W/m'
        assert ui.js("q('[data-policy]').value==='ask'")
        job = ui.js("q('[data-facts]').dataset.facts")
        ui.until("q('.rp-refer select option:not([disabled])')")
        draft_cycle(ui, job)
        report['draftCycle'] = True
        send('核对引用历史', 'get_run_result', dict(number=1), follow=True)
        ui.until(ROOM+"&&text('[data-speech=assistant]').includes('已按选择')")
        send('没有引用再读取一次', 'get_run_result', dict(number=1), follow=True)
        ui.until("q('[data-speech=error]')&&text('.rp-alert').includes('请先从运行历史选择')")
        assert len(history_state(ui.v1)) == 1
        ui.until("q('[data-prompt]').value==='没有引用再读取一次'")
        fixture(ui.lab)
        ui.js("q('[data-create]').click()")
        ui.until(ROOM+"&&q('[data-prompt]').value===''")
        prompt(ui, QUESTION)
        ui.js("q('[data-send]').click()")
        ui.until("q('[data-approve]:enabled')")
        ui.js("q('[data-approve]').click()")
        ui.until("q('[data-stop]')")
        ui.js("click('停止计算')")
        ui.until("button('确认停止')")
        ui.js(dict(method='Input.dispatchKeyEvent', params=dict(type='keyDown', key='Escape', windowsVirtualKeyCode=27)))
        ui.until("button('停止计算')&&!button('确认停止')")
        ui.js("click('停止计算')")
        ui.until("button('确认停止')")
        ui.js("click('确认停止')")
        ui.until("text('.rp-log').includes('计算已停止')")
        assert len(history_state(ui.v1)) == 2 and any(row[2] == 'cancelled' for row in history_state(ui.v1))
        report['stopConfirmation'] = True
        audit(ui, report)
        report.update(policy=dict(warningsRequireApproval=True, directQ=direct_q,
                                  readSelected=True, refusedUnselected=True, missingFixtureRefused=True))
        ui.stop()
    finally:
        ui.cleanup()


def evidence(ui, mixed):
    job = ui.js("q('[data-facts]').dataset.facts")
    path = next((ui.v1/'runs').glob('*/jobs/'+job+'/history.json'))
    rec = json.loads(path.read_bytes())
    meta = rec['terminal_summary']
    saved = path.parents[2]/('run-'+rec['request_id'])/'metrics.json'
    assert sha(saved) == meta['metrics_sha256']
    raw = json.loads(saved.read_bytes())['qualification']
    assert raw['design']['status'] == 'rejected' and raw['design']['reasons'] == ['applicability', 'calibration_transfer']
    failed = sorted({r['source'][0] for r in raw['applicability']['checks'] if not r['passed']})
    assert 'nu' in failed and 'nu_raw' in failed and ('property' in failed) == mixed
    facts = ui.js("""rpc('history_list',{visibility:'visible',limit:30}).then(({items})=>{
      const {number,job_id,row_version}=items.find(x=>x.job_id===q('[data-facts]').dataset.facts)
      return rpc('report_facts',{reference:{number,job_id,row_version}})})""")
    assert facts['eligibility'] == 'rejected' and facts['reasons'] == raw['design']['reasons']
    assert facts['converged'] and facts['physics_ok'] and not facts['applicability_ok']
    assert any('view=nu_raw,' in line for line in facts['diagnostics'])
    assert meta['nu_only_applicability'] is facts['nu_only_applicability'] is False
    assert facts['calibration_evidence'] == meta['calibration_evidence']
    assert facts['calibration_evidence']['overall']['status'] == 'extrapolated'
    return dict(job=job, failed=failed, nuOnly=facts['nu_only_applicability'], rawStatus=facts['eligibility'],
                rawWarnings=len(facts['diagnostics']), metricsSHA256=meta['metrics_sha256'])


def mixed_case(ui, report):
    ui.suite = ''
    assert win.U.SetWindowPos(wt.HWND(win.window(ui.proc.pid)), wt.HWND(-1), 250, 180, 0, 0, 1)
    ui.js("q('[data-create]').click()")
    ui.until(ROOM+"&&!q('[data-facts]')&&q('[data-prompt]').value===''")
    fixture(ui.lab, mixed=True)
    prompt(ui, '上海 2D，空气 440 K，水 405 K，B 侧压力 1800 kPa')
    ui.js("q('[data-send]').click()")
    ui.until("q('[data-approve]:enabled')")
    ui.js("q('[data-approve]').click()")
    ui.until("q('[data-facts][data-evidence]')", 90)
    assert ui.js("text('[data-verdict]')==='不可用于设计'&&text('.rp-checks').includes('适用范围未通过')")
    assert ui.js("!!q('[data-facts] details:not([open])')")
    report['mixed'] = evidence(ui, True)
    ui.js("q('.rp-log').scrollTop=q('.rp-log').scrollHeight")
    snap(ui, report, '09-report-property-rejected')
    report['diagnosis'] = diagnostic(ui, '[data-facts]')
    ui.js("q('[data-view]').click()")
    ui.until("q('.plot canvas')&&q('.verdict details:not([open])')")
    assert ui.js("""text('.status').includes('适用范围未通过')&&text('.verdict h3')==='不可用于设计'&&
      text('[data-run="2"] .run-badges').includes('适用范围未通过')&&
      text('[data-run="1"] .run-badges').includes('资格通过')""")
    snap(ui, report, '10-workbench-property-rejected')
    report['workbenchDiagnosis'] = diagnostic(ui, '.verdict')
    assert all(line in report['workbenchDiagnosis']['raw'] for line in report['diagnosis']['raw'])
    ui.js("q('.verdict summary').click()")
    ui.js(dict(method='Emulation.setDeviceMetricsOverride', params=dict(
        width=1120, height=610, deviceScaleFactor=1, mobile=False)))
    ui.until("innerWidth===1120&&q('.verdict details[open]')")
    assert ui.js('''(()=>{const raw=q('.verdict .raw-lines'), scroll=q('.scroll')
      return raw.clientHeight>0 && raw.scrollHeight>raw.clientHeight && scroll.scrollTop===0 &&
        q('.readings+section h3').getBoundingClientRect().bottom<=scroll.getBoundingClientRect().bottom})()''')
    ui.js(dict(method='Emulation.clearDeviceMetricsOverride', params={}))
    ui.until("innerWidth===1300")
    ui.js("q('[data-mode=report]').click()")
    ui.until(ROOM+"&&q('[data-facts] details:not([open])')")


def recover(app, lab, tid, report):
    assert history_state(lab.v1) == report['attempts']
    folder = lab.v1/'threads'/tid
    path = folder/'thread.jsonl'
    lines = path.read_bytes().splitlines(keepends=True)
    last = json.loads(lines[-1])['event']
    assert last['kind'] == 'evidence' and last['schema_version'] == 2
    assert json.loads(last['payload'])['origin'] == 'binding'
    assert json.loads(lines[-2])['event']['kind'] == 'binding'
    (lab.files/'complete.jsonl').write_bytes(b''.join(lines))
    path.write_bytes(b''.join(lines[:-2]))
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
        assert evidence(ui, False) == report['shanghai']
        mixed_case(ui, report)
        check_follow(ui, report)
        assert len(history_state(ui.v1)) == 2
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
        assert win.U.SetWindowPos(wt.HWND(win.window(ui.proc.pid)), wt.HWND(-1), 250, 180, 0, 0, 1)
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
