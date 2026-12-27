"""Verify local comparisons and authenticated report links with real desktop jobs."""
import copy
import json
import math
import os
from pathlib import Path
import subprocess

from case_editor import resize
from case_roundtrip import capture
from gas_cases import fixture, write
from gas_matrix import open_document
from history_workspace import output, rows, rpc, setup, solve
from report_flow import ROOM, frame, modal, prompt, select
from report_shell import INPUT, add_model, password, start, switch
from verify_kit import REPORTS, copy_stage, sha


def offline_case(name):
    test = subprocess.run(['cargo', 'test', '--locked', '--offline', name],
                          cwd=Path(__file__).resolve().parents[1]/'src-tauri', capture_output=True, check=True)
    assert b'1 passed' in test.stdout and name.encode() in test.stdout
    return name


def detect(ui, name):
    path = os.environ.get('TM1_UI_DETECT')
    if not path:
        return
    port = (ui.v1/'webview/EBWebView/DevToolsActivePort').read_text().splitlines()[0]
    assert port.isdecimal() and Path(path).is_file()
    result = subprocess.run([path, 'detect', '--cdp', port, '--target', 'tauri.localhost', '--json'],
                            capture_output=True, timeout=60)
    print('CDP', name, result.returncode, result.stdout[:220], result.stderr[:150], flush=True)
    (REPORTS/f'cdp-{name}.json').write_bytes(result.stdout)
    assert not result.returncode and json.loads(result.stdout) == []


def facts(ui):
    return {r['number']: rpc(ui, 'report_facts', reference={k: r[k] for k in ('job_id', 'number', 'row_version')})
            for r in rows(ui) if r['state'] == 'completed'}


def seeds(ui):
    switch(ui, 'workbench')
    doc = solve(ui)
    docs = [doc]
    cfg = copy.deepcopy(doc['config'])
    cfg['fluid_A']['T_in_K'] = 440
    cfg['fluid_B'].update(T_in_K=405, P_in_Pa=1800000)
    for c in [cfg, fixture(3, 'co2-sco2', 'AB'), fixture(2, 'sco2-water', 'AB')]:
        setup(ui)
        path = ui.files/f'工况 {len(docs)}.json'
        write(path, c)
        open_document(ui, path, c)
        docs.append(solve(ui))
    setup(ui)
    switch(ui, 'report')
    runs = facts(ui)
    for r in runs.values():
        assert r['nu_only_applicability'] is False and r['eligibility'] == 'rejected'
        e = r['calibration_evidence']
        assert e['policy_id'] == 'desktop_hx_v1' and e['stage'] == 'solved'
        assert e['overall']['status'] == 'extrapolated'
    assert runs[2]['eligibility'] == 'rejected' and not runs[2]['applicability_ok']
    assert {r['metrics']['Q']['unit'] for r in runs.values()} == {'W', 'W/m'}
    ui.js("""window.transfersSeen=[];const oldFetch=window.fetch; window.fetch=function(url,...args){
      const k=String(url).split('/').pop();
      if(['describe','fields','describe_group','field_group','mesh_bytes','describe_mesh'].includes(k))transfersSeen.push(k)
      return oldFetch.call(this,url,...args)}""")
    return docs, runs


def pick(ui, run):
    select(ui, '[aria-label="引用历史"]', run['job_id'])
    ui.until("text('.rp-chips').includes('#"+str(run['number'])+" ')")


def read_set(ui, order, runs):
    ui.until(ROOM+"&&q('.comparison:last-of-type [data-inspect]:enabled')"
             +f"&&q('.comparison:last-of-type thead tr').children.length==={len(order)+1}"
             +f"&&text('.comparison:last-of-type [data-inspect]').includes('#{order[0]} ')")
    tid = ui.js("q('.rp-selected').dataset.thread")
    events = [json.loads(line)['event'] for line in (ui.v1/'threads'/tid/'thread.jsonl').read_bytes().splitlines()]
    snap = json.loads([e for e in events if e['kind'] == 'evidence'][-1]['payload'])
    assert snap['format'] == 'FactSet/v1' and [r['number'] for r in snap['runs']] == order
    diff = snap['comparison']
    assert diff['format'] == 'Comparison/v1' and diff['baseline'] == order[0]
    assert all(col['changed_factors'] for col in diff['columns'][1:])
    for i, num in enumerate(order):
        r = runs[num]
        assert snap['runs'][i]['metrics_sha256'] == r['metrics_sha256']
        for row in diff['rows']:
            k, cell = row['metric'], row['cells'][i]
            a, b = runs[order[0]]['metrics'][k], r['metrics'][k]
            match = i and a['unit'] == b['unit'] and a['status'] == b['status'] == 'available'
            if not match:
                assert cell['delta'] is None and cell['relative_pct'] is None and cell['reason']
                continue
            delta = b['value'] - a['value']
            assert cell['delta'] == (100*delta if k == 'energy_imbalance_rel' else delta)
            if a['value'] > 0:
                assert math.isclose(cell['relative_pct'], 100*delta/a['value'], rel_tol=1e-14)
            else:
                assert cell['relative_pct'] is None and cell['reason']
            displayed = ui.js(f"q('#fact-{snap['seq']}-{i}-{k} [data-delta]').dataset.delta")
            assert float(displayed) == cell['delta']
    print('Compared', order, flush=True)
    return snap


def respond(ui, streams, text):
    write(ui.files/'mock-transport.json', dict(models='{}', streams=streams, delay_ms=1))
    prompt(ui, text)
    ui.until("q('[data-send]:enabled')")
    ui.js("q('[data-send]').click()")
    ui.until(ROOM+"&&!q('[data-stream]')")


def chats(ui, runs, report):
    modal(ui)
    ui.js("q('[data-provider=deepseek]').click()")
    ui.until("q('[data-model]').value===''")
    add_model(ui, 'deepseek-chat')
    password(ui, INPUT)
    ui.until("!q('dialog')&&q('[data-model-pill]').dataset.provider==='deepseek'")
    ui.js("q('[data-create]').click()")
    ui.until(ROOM+"&&!q('.comparison')")
    for n in [1, 2]:
        pick(ui, runs[n])
    done = 'data: [DONE]\n\n'
    tool = dict(index=0, id='pair', type='function', function=dict(name='compare_runs', arguments='{"numbers":[1,2]}'))
    speech = '基准换热量为 [[fact:r5c1:Q]]。对照工况 B 侧压降为 [[fact:r5c2:dP_B]]，请同时核查入口条件。'
    respond(ui, [frame(dict(tool_calls=[tool]))+frame({}, 'tool_calls')+done,
                 frame(dict(content=speech))+frame({}, 'stop')+done], '对比上海两组空气和水的工况')
    ui.until("q('[data-fact=Q]')&&q('[data-fact=dP_B]')")
    snap = read_set(ui, [1, 2], runs)
    assert snap['seq'] == 5 and ui.js("transfersSeen.length===0")
    title = ui.js("q('[data-fact=Q]').title")
    assert str(runs[1]['metrics']['Q']['value'])+' W/m' in title and '实验标定外推' in title
    assert ui.js("!q('.rp-log').scrollLeft")
    report['shots'].append(capture(ui, '01-comparison-links-1300'))
    detect(ui, 'comparison')
    ui.js("q('[data-fact=dP_B]').click()")
    ui.until("document.activeElement.id==='fact-5-1-dP_B'")
    ui.js("q('[data-fact=dP_B]+button').click()")
    ui.until("q('[data-quantity=pressure]')&&q('[aria-label=采样相] button:last-child[aria-pressed=true]')")
    assert ui.js("q('[data-run][aria-pressed=true]').dataset.run") == '2'
    switch(ui, 'report')
    # Cross-turn reference to sealed r5c1:Q verifies cleanly, while malformed/unsealed refs are rejected.
    mixed = '[[fact:r5c1:Q]] ' + ' '.join('[[fact:'+key+']]' for key in ('r5c1:Q:88', 'r５c1:Q', 'r5c1:dP_S',
                                                                          'r5c1:Q W', 'r99c1:Q')) + ' [[fact:x'
    respond(ui, [frame(dict(content=mixed))+frame({}, 'stop')+done], '再说明跨轮与未核验标记')
    ui.until("q('[data-speech]:last-child [data-fact=Q]')&&text('[data-speech]:last-child').split('引用未核验').length===7")
    respond(ui, [frame(dict(content='[[fact:r5c1:Q]]'))], '截断回答')
    ui.until("q('[role=alert]')||q('[data-speech=error]')")
    assert ui.js("document.querySelectorAll('[data-fact]').length<=3")
    report.update(invalid=6, crossTurnVerified=True, truncated=True, pressureJump=True, fieldTransfersBeforeJump=0)


def main():
    REPORTS.mkdir(exist_ok=True, parents=True)
    app = copy_stage('报告 工况核验')
    ui = start(app)
    ui.suite = 'evidence'
    report = dict(shots=[], boundaries=offline_case('signed_and_unavailable'))
    try:
        docs, runs = seeds(ui)
        assert ui.js("!q('[data-model-pill]')&&!q('.rp-model-select select')")
        pick(ui, runs[1])
        for n in (2, 3, 4):
            pick(ui, runs[n])
            ui.js("q('[data-compare]').click()")
            snap = read_set(ui, list(range(1, n+1)), runs)
            if n == 2:
                for j in [1, 2]:
                    pick(ui, runs[j])
        ui.js("q('.comparison:last-of-type [data-base=\"1\"]').click()")
        read_set(ui, [2, 1, 3, 4], runs)
        assert not ui.js('transfersSeen.length')
        ui.until("text('.rp-selected').includes('工况对比')&&text('.rp-selected').includes('已记录')")
        ui.js("q('.comparison:last-of-type').scrollIntoView()")
        report['shots'].append(capture(ui, '03-four-runs-1300'))
        resize(ui, 940, 610)
        ui.js("q('.comparison:last-of-type').scrollIntoView()")
        ui.until("q('.comparison:last-of-type select')")
        select(ui, '.comparison:last-of-type select', '2')
        ui.until("text('.comparison:last-of-type thead').includes('#3 ')")
        assert ui.js("""q('.rp-log').scrollWidth<=q('.rp-log').clientWidth&&
            q('.comparison:last-of-type thead tr').children.length===3""")
        report['shots'].append(capture(ui, '02-comparison-940'))
        detect(ui, 'narrow')
        resize(ui, 1300, 760)
        saved = output(ui, docs[0])/'metrics.json'
        original = saved.read_bytes()
        try:
            saved.write_bytes(original+b' ')
            ui.js("q('.comparison:last-of-type [data-inspect]').click()")
            ui.until("q('.rp-alert')&&!q('.plot')")
            assert ui.js('transfersSeen.length===0')
        finally:
            saved.write_bytes(original)
        ui.js("q('.rp-alert button').click()")
        assert sha(saved) == runs[1]['metrics_sha256']
        report.update(local=[2, 3, 4], order=[2, 1, 3, 4], evidence=snap, tamperDenied=True)
        chats(ui, runs, report)
        assert len(rows(ui)) == 4
        ui.stop()
    finally:
        ui.cleanup()
    (REPORTS/'evidence.json').write_text(json.dumps(report, indent=2, ensure_ascii=False), encoding='utf8')
    print('PASS evidence', flush=True)


if __name__ == '__main__':
    main()
