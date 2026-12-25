"""Measure visible history reads, including the IPC wait for each component."""
import json
import math

import installed_checks as win
from case_editor import READY, resize
from gas_cases import write
from history_workspace import IDLE, desktop, setup, solve
from verify_kit import REPORTS, copy_stage

RECORD = """
(() => {
  const send = window.fetch
  window.requests = []
  window.fetch = function(url) {
    if (!String(url).includes('ipc.localhost')) return send.apply(this, arguments)
    const row = {op: String(url).split('/').pop()}
    requests.push(row)
    const start = performance.now()
    return send.apply(this, arguments).finally(() => { row.ms = performance.now()-start })
  }
  return true
})()
"""
MEASURE = """
(async () => {
  const rows = [], frame = () => new Promise(requestAnimationFrame)
  const before = performance.now()
  const page = await rpc('history_list',{visibility:'visible',limit:30})
  const index = performance.now() - before
  if (page.items[0].number!==1) throw Error('Unexpected page')
  for (const label of ['历史', ...Array(5).fill(['压力','速度','温度']).flat()]) {
    requests.length = 0
    const start = performance.now()
    if (label==='历史') q('[data-run="1"]').click()
    else click(label)
    const wanted = label==='压力' ? 'pressure' : label==='速度' ? 'speed' : 'temperature'
    for (;;) {
      await frame()
      if (q('.field-tools')?.dataset.quantity===wanted && q('.plot canvas[height]')) break
      if (performance.now()-start>12000) throw Error(label)
    }
    await frame()
    await frame()
    const ms = performance.now()-start
    rows.push({label, ms, requests: requests.slice(), visible: document.visibilityState,
               pixels: size('.plot canvas'), arrows: !!q('.vectors')})
  }
  return {index, rows}
})()
"""


def summary(values):
    data = sorted(values)
    return dict(n=len(data), p50=data[math.ceil(len(data)*.5)-1], p95=data[math.ceil(len(data)*.95)-1])


def main():
    report = dict(cycles=[], passed=False)
    REPORTS.mkdir(exist_ok=True)
    try:
        with desktop(copy_stage('重开 计时')) as ui:
            resize(ui, 1300, 760)
            ui.until(READY)
            assert solve(ui)['number'] == 1
            ui.js(RECORD)
            for _ in range(5):
                setup(ui)
                ui.until(IDLE)
                win.wait(lambda: win.unobscured(ui.proc.pid))
                cycle = ui.js(MEASURE)
                report['cycles'].append(cycle)
                assert win.unobscured(ui.proc.pid)
                rows = cycle['rows']
                assert len(rows) == 16
                for i, row in enumerate(rows):
                    assert row['pixels'] == rows[0]['pixels'] and row['visible'] == 'visible' and not row['arrows']
                    expected = (['history_open','describe','fields'] if i == 0 else
                                ['describe_group','field_group'] if i in (1, 2) else [])
                    assert [r['op'] for r in row['requests']] == expected, row
                auth, describe, read = rows[0]['requests']
                cycle.update(auth=auth['ms'], read=describe['ms']+read['ms'])
            ui.stop()
        cycles = report['cycles']
        stats = {key: summary([c[key] for c in cycles]) for key in ['index','auth','read']}
        for i, label in enumerate(['open','firstPressure','firstSpeed']):
            stats[label] = summary([c['rows'][i]['ms'] for c in cycles])
        for i, label in enumerate(['pressure','speed','temperature']):
            stats[label] = summary([r['ms'] for c in cycles for r in c['rows'][4+i::3]])
        stats['warm'] = summary([r['ms'] for c in cycles for r in c['rows'][4:]])
        snapshot = REPORTS/'report-viewport.json'
        if snapshot.is_file():
            evidence = json.loads(snapshot.read_text(encoding='utf-8'))
            if evidence['passed'] and evidence['revision'] == (ui.app_root/'engine-commit.txt').read_text().strip():
                stats.update({name: summary(samples) for name, samples in evidence['timingMs'].items() if samples})
                report['peakDecode'] = evidence['peakDecode']
        report.update(stats=stats, passed=True)
        print(stats)
    finally:
        write(REPORTS/'history-timings.json', report)


if __name__ == '__main__':
    main()
