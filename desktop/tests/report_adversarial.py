"""Exercise export with controlled failures in a disposable desktop workspace."""

import hashlib
import json
import subprocess
from time import sleep

from case_roundtrip import MESSAGE, filename_edit
from history_workspace import output, rpc, setup, solve
import installed_checks as win
from reliability import Desktop, assert_error
from report_evidence import facts, pick
from report_export import SAMPLES, options, preview, save
from report_flow import ROOM
from report_shell import INPUT, READY, check_clean, environment, password, switch
from report_viewport import generate
from verify_kit import REPORTS, SOURCE, copy_stage, sha


def encode(obj):
    return json.dumps(obj, ensure_ascii=False, separators=(',', ':')).encode('utf8')


def append(folder, events):
    path = folder / 'thread.jsonl'
    prev = json.loads(path.read_bytes().splitlines()[-1])
    with path.open('ab') as stream:
        for kind, payload in events:
            e = prev['event']
            data = dict(
                schema_version=1,
                thread_id=folder.name,
                seq=e['seq'] + 1,
                utc_ms=e['utc_ms'] + 1,
                kind=kind,
                prev_hash=prev['hash'],
                payload=encode(payload).decode('utf8'),
            )
            prev = dict(event=data, hash=hashlib.sha256(encode(data)).hexdigest())
            stream.write(encode(prev) + b'\n')


def refuse(ui, req, contains=''):
    return assert_error(ui, "rpc('report_export_preview',{request:" + json.dumps(req) + '})', contains)


def direct(ui, path, req):
    # Pass only controlled options to the command. Choose the name in the native dialog.
    ui.js(
        "window.reply=null;rpc('report_export',{request:"
        + json.dumps(req)
        + '}).then(x=>window.reply=x,e=>window.reply={error:String(e)});true'
    )
    hwnd = win.wait(lambda: win.window(ui.proc.pid, '另存 ' + path.suffix[1:].upper() + ' · 请选择新文件名'))
    edit = win.wait(lambda: filename_edit(hwnd))
    sleep(0.2)
    assert MESSAGE(edit, 12, 0, str(path)) and win.post(hwnd, 0x111, 1, 0)
    ui.until('window.reply')
    r = ui.js('window.reply')
    assert r['label'] == path.name and r['bytes'] == path.stat().st_size, r
    return path.read_text(encoding='utf8')


def text_probe(ui, report):
    folder = ui.v1 / 'threads' / rpc(ui, 'report_threads', action=dict(kind='create'))['id']
    append(
        folder,
        [
            ('user', {'text': '测量入口 22 m/s'}),
            ('assistant', {'text': '需核查流量 "谨慎" | ' + chr(96) * 3 + '\n安全提示\u202e。'}),
            ('user', {'text': '<script>alert(1)</script>'}),
            ('assistant', {'text': 'javascript:alert(2)'}),
            ('user', {'text': r'E:\用户\绝密目录\file'}),
            ('user', {'text': '=1+7'}),
            ('assistant', {'text': 'https://invalid.test:999/token'}),
            ('error', {'detail': 'system prompt forbidden'}),
            ('cancelled', {'detail': 'tool_calls'}),
        ],
    )
    basic = options(folder)
    assert preview(ui, basic)['chapters'] == 0
    assert preview(ui, basic | dict(through_seq=2, include_prompts=True))['chapters'] == 1
    for bad in (
        dict(hash='0' * 64),
        dict(through_seq=9999),
        dict(path='query'),
        dict(html='x'),
        dict(format='pdf'),
    ):
        refuse(ui, basic | bad)
    for fmt, ext in [('html', 'html'), ('markdown', 'md')]:
        req = basic | dict(
            format=fmt, include_prompts=True, include_ai_notes=True, include_incomplete_appendix=True
        )
        info = preview(ui, req)
        assert info['withheld'] == 4 and info['chapters'] == 2, info
        result = direct(ui, ui.files / ('不可信文字.' + ext), req)
        for key in ['测量入口 22 m/s', '谨慎', 'AI 解读（未核验）', '已取消', '’=1+7', '已省略']:
            assert key in result, key
        for key in [
            '<script',
            'javascript:',
            '绝密目录',
            'invalid.test',
            'system prompt',
            'tool_calls',
            '\u202e',
            '\n=',
        ]:
            assert key not in result
        if ext == 'md':
            assert '\\|' in result and chr(96) * 3 not in result and 'data:image/' not in result
        else:
            assert '&quot;谨慎&quot;' in result
    append(folder, [('user', dict(text='温度核验' * 600)) for _ in range(590)])
    over = preview(ui, options(folder, format='markdown', include_prompts=True))
    assert over['over_limit'] and over['bytes'] > 4 << 20 and over['limit'] == 4 << 20, over
    report['untrusted'] = dict(omitted=4, over=over, rejectedInputs=5)


def broken(ui, report):
    switch(ui, 'workbench')
    doc = solve(ui)
    setup(ui)
    solve(ui)
    setup(ui)
    switch(ui, 'report')
    for run in facts(ui).values():
        pick(ui, run)
    ui.js("q('[data-compare]').click()")
    ui.until(ROOM + "&&q('.comparison [data-inspect]:enabled')")
    folder = ui.v1 / 'threads' / ui.js("q('.rp-selected').dataset.thread")
    generate(ui, dict(timingMs=dict(generate2D=[])), 0)
    req = options(folder)
    (asset,) = (folder / 'assets').glob('*.png')
    backup = asset.with_suffix('.held')
    data = asset.read_bytes()
    asset.rename(backup)
    try:
        assert preview(ui, req)['missing'] == 1
    finally:
        backup.rename(asset)
    try:
        asset.write_bytes(data[:-1] + bytes([data[-1] ^ 1]))
        info = preview(ui, req)
        assert info['missing'] == 1 and info['figures'] == 0
        bad = direct(ui, ui.files / '无可用图.html', req)
        assert '图件缺失或损坏' in bad and 'data:image/' not in bad and asset.stem in bad
    finally:
        asset.write_bytes(data)
    source = output(ui, doc) / 'metrics.json'
    original = source.read_bytes()
    try:
        source.write_bytes(original + b' ')
        refuse(ui, req, '无法导出')
    finally:
        source.write_bytes(original)
    assert preview(ui, req)['figures'] == 1
    ui.js("q('[data-export-report]').click()")
    save(ui, None)
    long = ui.files / ('换热器设计方案' * 11 + '.html')
    save(ui, long)
    original = sha(long)
    conflict = save(ui, long, error=True)
    assert '文件已存在' in conflict and sha(long) == original
    paths = [ui.v1 / '禁写.html', ui.app_root / '禁写.html']
    for p in paths:
        assert '本地普通文件' in save(ui, p, error=True) and not p.exists()
    ui.js("q('.export-dialog [aria-label=关闭]').click()")
    journal = folder / 'thread.jsonl'
    line = journal.read_bytes().splitlines()[-1]
    copies = (32 * 1024**2 * 3 // 4) // len(data) + 2
    assert len(line) * copies < 15 << 20
    prev = json.loads(line)
    with journal.open('ab') as file:
        for _ in range(copies):
            e = prev['event']
            e.update(seq=e['seq'] + 1, prev_hash=prev['hash'])
            prev = dict(event=e, hash=hashlib.sha256(encode(e)).hexdigest())
            file.write(encode(prev) + b'\n')
    big = preview(ui, options(folder))
    assert big['over_limit'] and big['limit'] == 32 << 20 and big['bytes'] > big['limit']
    assert not preview(ui, options(folder, format='markdown'))['over_limit']
    report['files'] = dict(
        missing=1,
        damaged=1,
        corruptOriginalRejected=True,
        cancel=True,
        longName=len(long.name),
        conflict=conflict,
        restricted=len(paths),
        htmlLimit=big,
    )


def check_tree(ui):
    procs = win.processes()
    tree = {ui.proc.pid}
    while more := {p for p, (parent, _) in procs.items() if parent in tree} - tree:
        tree.update(more)
    assert ui.worker in tree
    ids = ','.join(map(str, sorted(tree)))
    query = (
        "Get-CimInstance Win32_Process -Filter 'ProcessId = "
        + ids.replace(',', ' OR ProcessId = ')
        + "' | Select-Object ProcessId, CommandLine | ConvertTo-Json -Compress"
    )
    output = subprocess.check_output(['powershell.exe', '-NoProfile', '-NonInteractive', '-Command', query])
    assert str(ui.worker).encode() in output and str(ui.proc.pid).encode() in output
    check_clean(output, ())
    return len(tree)


def main():
    REPORTS.mkdir(exist_ok=True)
    app = copy_stage('导出 边界')
    ui = Desktop(app)
    report = dict(revision=(app / 'engine-commit.txt').read_text().strip())
    try:
        ui.start(report=True)
        ui.until(READY)
        ui.js("q('[data-settings=model]').click()")
        password(ui, INPUT)
        ui.until("!q('dialog')")
        text_probe(ui, report)
        broken(ui, report)
        report['transport'] = rpc(ui, 'report_profiles', action='read')['transport']
        assert report['transport'] == [0, 0]
        check_clean(ui.js('document.documentElement.outerHTML').encode('utf8'))
        report['commandLines'] = check_tree(ui)
        ui.stop()
    finally:
        ui.cleanup()
    environment(app, ui.lab, report)
    report['scan'] = {}
    for root in [SOURCE, SAMPLES, ui.lab.root]:
        count = 0
        for p in root.rglob('*'):
            if p.is_file():
                check_clean(p.read_bytes())
                count += 1
        assert count or root == SAMPLES
        report['scan'][root.name] = count
    report['leaks'] = 0
    (REPORTS / 'report-adversarial.json').write_text(
        json.dumps(report, ensure_ascii=False, indent=2), encoding='utf8'
    )
    print('Adversarial export passed', report['scan'])


if __name__ == '__main__':
    main()
