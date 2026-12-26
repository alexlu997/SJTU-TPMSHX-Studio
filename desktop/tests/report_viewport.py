"""Exercise the report figure lease with real archived results in one isolated lab."""

import json
import os
from time import monotonic, sleep

from case_editor import resize
from case_roundtrip import capture
from gas_cases import write
from history_workspace import rpc
from reliability import Desktop, assert_error, check_bar
from report_evidence import detect, pick, respond, seeds
from report_flow import ROOM, frame, modal, prompt, select
from report_shell import INPUT, READY, add_model, password, switch
from verify_kit import REPORTS, copy_stage, sha

WATCH = """
(() => {
  const original = HTMLCanvasElement.prototype.getContext, request = window.fetch
  window.contexts = new Set()
  window.observed = []
  HTMLCanvasElement.prototype.getContext = function(kind,...rest){
    const gl = original.call(this,kind,...rest)
    if(gl && kind.includes('webgl'))contexts.add(gl)
    return gl
  }
  window.fetch = async function(url,...args){
    const op=String(url).split('/').pop(), start=performance.now()
    const reply=await request.call(this,url,...args)
    observed.push({op,ms:performance.now()-start})
    if(window.hold===op){
      window.hold=''
      return new Promise(resolve=>{window.unblock=()=>{window.unblock=null;resolve(reply)}})
    }
    return reply
  }
  window.transfers = () => observed.filter(x=>/^(describe|fields|describe_group|field_group|describe_mesh|mesh_bytes)$/.test(x.op))
})()
"""
SLOT = ['[data-figure="0"] ', '[data-figure="1"] ']
PIC = [s + '[data-picture]' for s in SLOT]
SCENE = "q('.inspecting .scene[data-ready=true] canvas[data-epoch]')"


def start(ui):
    ui.start(report=True)
    ui.until(READY)
    ui.js(WATCH)


def check_figure_alignment(ui):
    issue = ui.js("""(()=>{
        for(const pair of document.querySelectorAll('.figure-pair')){
            const pics=[...pair.querySelectorAll('button.figure-image')]
            if(pics.length===2){
                const [a,b]=pics.map(e=>e.getBoundingClientRect())
                if(Math.abs(a.left-b.left)>20){
                    if(Math.abs(a.top-b.top)>1||Math.abs(a.bottom-b.bottom)>1||
                       Math.abs(a.height-b.height)>1||Math.abs(a.width-b.width)>1)
                        return {kind:'frame-mismatch',a:{t:a.top,b:a.bottom,w:a.width,h:a.height},b:{t:b.top,b:b.bottom,w:b.width,h:b.height}}
                    const caps=[...pair.querySelectorAll('figcaption')].map(e=>e.getBoundingClientRect())
                    if(caps.length===2&&Math.abs(caps[0].top-caps[1].top)>1)
                        return {kind:'caption-mismatch',caps:caps.map(c=>c.top)}
                }
                for(const pic of pics){
                    const box=pic.getBoundingClientRect(),c=pic.querySelector('canvas'),cr=c.getBoundingClientRect()
                    if(cr.width<=0||cr.height<=0||cr.left<box.left-1||cr.right>box.right+1||cr.top<box.top-1||cr.bottom>box.bottom+1)
                        return {kind:'canvas-bounds',box:{l:box.left,r:box.right,t:box.top,b:box.bottom},cr:{l:cr.left,r:cr.right,t:cr.top,b:cr.bottom}}
                    if(getComputedStyle(c).objectFit!=='contain')return {kind:'object-fit',fit:getComputedStyle(c).objectFit}
                }
            }else if(pics.length===1&&pair.querySelectorAll('figure').length===1){
                const g=pair.getBoundingClientRect(),a=pics[0].getBoundingClientRect()
                if(a.width<g.width-2)return {kind:'single-narrow',frame:a.width,group:g.width}
            }
        }
        return null
    })()""")
    assert not issue, f'figure alignment regression: {issue}'


def shot(ui, report, name, audit=False):
    if audit:
        detect(ui, name)
    assert not ui.js("""[...document.querySelectorAll('.figure-group,.figure-options,.app-bar,.rp-log,main')]
       .filter(e=>e.scrollWidth>e.clientWidth+1).map(e=>e.className)""")
    check_figure_alignment(ui)
    report['shots'].append(capture(ui, name))
    print(name, flush=True)


def generate(ui, report, i):
    selector = SLOT[i]
    button = f"q('{selector}[data-generate]:enabled')"
    ui.until(button)
    before = ui.js(f"q('{PIC[i]}')?.dataset.picture||''")
    t = monotonic()
    ui.js(button + '.click()')
    ui.until(f"""q('.rp-alert')||({ROOM}&&q('{PIC[i]}:enabled')&&q('{PIC[i]}').dataset.picture!=='{before}')""")
    assert not ui.js("text('.rp-alert')"), ui.js("text('.rp-alert')")
    dim = 3 if ui.js(f"!!q('{selector}[aria-label=场图视图]')") else 2
    report['timingMs'][f'generate{dim}D'].append((monotonic() - t) * 1000)
    assert ui.js(f"q('{PIC[i]} canvas').width>0")
    ui.js("q('.figure-group').scrollIntoView({block:'center'})")
    return ui.js(f"q('{PIC[i]}').dataset.png")


def inspect(ui, i, quantity):
    before = ui.js(f"""(()=>{{const b=q('{PIC[i]}');b.focus({{preventScroll:true}});b.click()
        return q('.rp-log').scrollTop}})()""")
    ui.until("q('.inspecting')||q('.rp-alert')")
    assert ui.js(f"""!!q('.inspecting [data-quantity="{quantity}"]')"""), ui.js("text('.rp-alert')")
    return before


def leave(ui, i, before):
    ui.js("click('返回报告')")
    ui.until(f"!q('.figure-host')&&document.activeElement===q('{PIC[i]}')")
    assert abs(ui.js("q('.rp-log').scrollTop") - before) <= 1


def open_thread(ui, tid):
    selector = f"""q('[data-thread="{tid}"] .rp-select:enabled')"""
    ui.until(selector)
    ui.js(selector + '.click()')
    ui.until(ROOM + "&&q('.comparison')&&q('.rp-selected').dataset.thread==='" + tid + "'")


def events(folder):
    lines = (folder / 'thread.jsonl').read_bytes().splitlines()
    items = [json.loads(line)['event'] for line in lines]
    return [json.loads(e['payload']) for e in items if e['kind'] == 'figure']


def stats(ui, report):
    peak = ui.js("q('.rp-log').decodeStatus")
    assert peak['peakBytes'] <= 32 * 1024 * 1024 and peak['peakSlots'] <= 3, peak
    report['peakDecode'].append(peak)
    for name in ['report_read_figure', 'report_verify', 'report_prepare_figure', 'report_publish_figure']:
        report['timingMs'].setdefault(name, []).extend(ui.js(f"observed.filter(x=>x.op==='{name}').map(x=>x.ms)"))


def stress(ui, report, folder):
    initial = sha(folder / 'thread.jsonl')
    for n in range(30):
        y = inspect(ui, 1, 'pressure')
        ui.until(SCENE)
        assert ui.js('contexts.size===1 && tm1GPU().geometries>0')
        leave(ui, 1, y)
        gpu = ui.js('tm1GPU()')
        assert gpu == dict(geometries=0, textures=0), gpu
        report['gpu'].append(gpu)
    print('30 cycles', flush=True)
    y = inspect(ui, 1, 'pressure')
    ui.until(SCENE)
    epoch = ui.js(SCENE + '.dataset.epoch')
    ui.js(
        f"""window.gl={SCENE}.getContext('webgl2');window.ext=gl.getExtension('WEBGL_lose_context');ext.loseContext()"""
    )
    ui.until('gl.isContextLost()')
    sleep(0.25)
    ui.js('ext.restoreContext()')
    ui.until(f"!gl.isContextLost()&&{SCENE}&&{SCENE}.dataset.epoch!=='{epoch}'")
    assert ui.js('contexts.size') == 1
    leave(ui, 1, y)
    report['restored'] = True
    for op in ['describe', 'describe_group', 'describe_mesh', 'report_prepare_figure']:
        ui.js(f"""window.hold='{op}'; q('{SLOT[1]}[data-generate]').click()""")
        ui.until("window.unblock||q('.rp-alert')")
        assert not ui.js("text('.rp-alert')")
        if op == 'report_prepare_figure':
            switch(ui, 'workbench')
        else:
            select(ui, SLOT[1] + '[aria-label=场图物理量]', 'speed')
            ui.until("!q('.figure-host')&&!q('[data-cancel-figure]')")
            select(ui, SLOT[1] + '[aria-label=场图物理量]', 'pressure')
        ui.js('unblock()')
        if op == 'report_prepare_figure':
            switch(ui, 'report')
            ui.until(f"q('{PIC[1]}:enabled')")
        ui.until("""['describe','describe_group','describe_mesh'].every((op,i)=>observed.filter(x=>x.op===op).length===
            observed.filter(x=>x.op===['fields','field_group','mesh_bytes'][i]).length)""")
        assert sha(folder / 'thread.jsonl') == initial
        assert not list((ui.v1 / 'exchange').rglob('*.bin'))
        report['late'].append(op)
    print('Late replies discarded', flush=True)


def roundtrip(ui, report, runs, folder):
    tid = folder.name
    images = events(folder)
    assert len(images) == 3
    files = folder / 'assets'
    for item in images:
        leaf = files / (item['png_sha256'] + '.png')
        assert leaf.stat().st_size == item['bytes'] and sha(leaf) == item['png_sha256']
        assert item['view']['format'] == 'ViewSpec/v1'
    report['figures'] = images
    refs = [{k: runs[i][k] for k in ('job_id', 'row_version', 'number')} for i in [1, 3]]
    row = rpc(ui, 'report_threads', action={'kind': 'create'})
    token = row['hash']
    for _ in range(50):
        rpc(ui, 'report_pick', id=row['id'], hash=token, references=refs)
        token = rpc(ui, 'report_compare', id=row['id'], hash=token, references=refs)['hash']
    stats(ui, report)
    ui.stop()
    ui.cleanup()
    start(ui)
    open_thread(ui, row['id'])
    ui.until("q('[data-long=true]')&&document.querySelectorAll('.comparison').length===50")
    sleep(0.5)
    report['firstScreen'] = (
        ui.js("""({transfers:transfers(),checked:observed.filter(x=>x.op==='report_verify').length,
           sections:document.querySelectorAll('.comparison').length,contexts:contexts.size})""")
    )
    assert not ui.js("transfers().length||contexts.size||!!q('[data-picture]')")
    assert report['firstScreen']['checked'] < 50
    open_thread(ui, tid)
    ui.until("document.querySelectorAll('[data-picture]:enabled').length===2")
    assert ui.js('!transfers().length&&!contexts.size')
    print('Restart', report['firstScreen'], flush=True)
    for i in [0, 1]:
        leaf = files / (images[2 * i]['png_sha256'] + '.png')
        leaf.rename(ui.files / leaf.name)
        if i:
            leaf.write_bytes(b'bad')
    switch(ui, 'workbench')
    switch(ui, 'report')
    ui.until("document.querySelectorAll('[data-picture]:disabled span').length===2")
    ui.until(
        """[...document.querySelectorAll('[data-picture] span')].filter(e=>e.textContent.includes('损坏')).length===2"""
    )
    for i in [0, 1]:
        assert generate(ui, report, i) != images[2 * i]['png_sha256']
    assert len(events(folder)) == 5 and events(folder)[:3] == images
    report['regenerated'] = True
    unknown = files / 'keep.txt'
    unknown.write_bytes(b'must keep')
    token = ui.js(
        "rpc('report_threads',{action:{kind:'list'}}).then(rows=>rows.items.find(r=>r.id==='" + tid + "').hash)"
    )
    action = dict(id=tid, hash=token, kind='clear')
    cmd = f"rpc('report_threads',{{action:{json.dumps(action)}}})"
    report['unknown'] = assert_error(ui, cmd, '未知文件')
    unknown.rename(ui.files / 'keep.txt')
    link = files / ('f' * 64 + '.png')
    os.link(ui.files / 'keep.txt', link)
    report['link'] = assert_error(ui, cmd, '')
    assert (ui.files / 'keep.txt').read_bytes() == b'must keep'
    link.rename(ui.files / 'other.png')
    present = {f.name: sha(f) for f in files.iterdir()}
    for hidden in (True, False):
        action['hash'] = rpc(ui, 'report_threads', action={**action, 'kind': 'visibility', 'hidden': hidden})[
            'hash'
        ]
        assert present == {f.name: sha(f) for f in files.iterdir()}
    rpc(ui, 'report_threads', action=action)
    assert not folder.exists()
    report['cleared'] = True


def single(ui, report, runs):
    # Only a test lab can use these tool replies. All referenced fields are real.
    modal(ui)
    ui.js("q('[data-provider=deepseek]').click()")
    ui.until("q('[data-model]').value===''")
    add_model(ui, 'deepseek-chat')
    password(ui, INPUT)
    ui.until("!q('dialog')&&q('[data-model-pill]').dataset.provider==='deepseek'")
    for n in [1, 3]:
        ui.js("q('[data-create]').click()")
        ui.until(ROOM + "&&!q('.comparison')")
        pick(ui, runs[n])
        tool = dict(
            index=0,
            id='result',
            type='function',
            function=dict(name='get_run_result', arguments=json.dumps({'number': n})),
        )
        done = 'data: [DONE]\n\n'
        respond(
            ui,
            [
                frame(dict(tool_calls=[tool])) + frame({}, 'tool_calls') + done,
                frame(dict(content='请查看求解器核验指标。')) + frame({}, 'stop') + done,
            ],
            f'查看 #{n} 的核验指标与场图',
        )
        ui.until(ROOM + '&&q(\'.comparison[data-columns="1"] [data-generate]:enabled\')')
        if n == 3:
            assert ui.js("q('[data-figure=\"0\"] [aria-label=场图视图]').value==='1'")
        generate(ui, report, 0)
        shot(ui, report, '07-single-2D' if n == 1 else '08-single-3D')


def main():
    REPORTS.mkdir(exist_ok=True)
    ui = Desktop(copy_stage('报告 场图巡检'), suite='viewport')
    report = dict(
        passed=False,
        revision=(ui.app_root / 'engine-commit.txt').read_text().strip(),
        shots=[],
        gpu=[],
        late=[],
        peakDecode=[],
        timingMs={'generate2D': [], 'generate3D': []},
    )
    try:
        start(ui)
        check_bar(ui)
        assert ui.js("text('[data-policy]')==='求解前确认自动求解'")
        shot(ui, report, '01-home', True)
        _, runs = seeds(ui)
        before = ui.js('contexts.size')
        ui.js('observed.length=0')
        pick(ui, runs[1])
        pick(ui, runs[3])
        ui.js("q('[data-compare]').click()")
        ui.until(ROOM + "&&q('.comparison [data-inspect]:enabled')")
        assert not ui.js('transfers().length') and ui.js('contexts.size') == before
        folder = ui.v1 / 'threads' / ui.js("q('.rp-selected').dataset.thread")
        assert ui.js(f"q('{SLOT[1]}[aria-label=场图视图]').value==='3'")
        generate(ui, report, 0)
        assert ui.js('contexts.size') == before
        shot(ui, report, '02-temperature')
        select(ui, SLOT[1] + '[aria-label=场图视图]', '1')
        select(ui, SLOT[1] + '[aria-label=场图物理量]', 'pressure')
        select(ui, SLOT[1] + '[aria-label=场图采样相]', '1')
        generate(ui, report, 1)
        assert ui.js(
            "document.querySelectorAll('[data-picture]').length===2&&!text('.figure-group').includes('统一量程')"
        )
        shot(ui, report, '03-dual-pressure', True)
        y = inspect(ui, 1, 'pressure')
        ui.until(SCENE)
        assert ui.js("""q('.inspecting .scene').dataset.phase==='B'&&q('.inspecting .scene').dataset.mode==='1'&&
                      q('.inspecting .scene').dataset.camera==='iso'&&q('.inspecting .scale').dataset.fieldPhase==='B'""")
        shot(ui, report, '04-inspection', True)
        leave(ui, 1, y)
        resize(ui, 940, 610)
        check_bar(ui)
        ui.js("q('.figure-group').scrollIntoView({block:'center'})")
        shot(ui, report, '05-narrow', True)
        resize(ui, 1300, 760)
        prompt(ui, '巡检后保留的报告草稿')
        pick(ui, runs[2])
        draft = ui.js("[q('[data-prompt]').value,text('.rp-chips')]")
        assert draft[0] == '巡检后保留的报告草稿'
        stress(ui, report, folder)
        assert draft == ui.js("[q('[data-prompt]').value,text('.rp-chips')]")
        report['draftAndReferences'] = True
        select(ui, SLOT[1] + '[aria-label=场图视图]', '3')
        select(ui, SLOT[1] + '[aria-label=场图物理量]', 'speed')
        generate(ui, report, 1)
        shot(ui, report, '06-slice')
        y = inspect(ui, 1, 'speed')
        v = events(folder)[-1]['view']
        assert ui.js("Number(q('.inspecting [aria-label=切片位置]').value)") == v['k']
        assert ui.js("q('.inspecting').dataset.axes") == v['axes']
        assert float(ui.js("q('.inspecting').dataset.z")) == v['z_m']
        leave(ui, 1, y)
        y = inspect(ui, 0, 'temperature')
        ui.until("q('.inspecting .plot canvas')")
        leave(ui, 0, y)
        report['contexts'] = ui.js('contexts.size')
        assert report['contexts'] == 1
        roundtrip(ui, report, runs, folder)
        single(ui, report, runs)
        stats(ui, report)
        ui.stop()
        report['passed'] = True
        print('Report viewport passed', report['peakDecode'])
    except Exception:
        if ui.proc and ui.proc.poll() is None:
            print(ui.js('document.body.innerText.slice(-480)'))
        raise
    finally:
        ui.cleanup()
        write(REPORTS / 'report-viewport.json', report)


if __name__ == '__main__':
    main()
