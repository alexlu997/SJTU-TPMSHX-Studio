"""Measure Shanghai full jobs in an isolated portable kit, or check the projection kernel."""
from __future__ import annotations

import argparse
import ctypes as ct
import hashlib
import json
import math
import os
from pathlib import Path
import subprocess
from time import perf_counter, sleep

import numpy as np

DESKTOP = Path(__file__).resolve().parents[1]
SHAPES = {'200x50x50': (200, 50, 50), '208x49x49': (208, 49, 49)}
DETAILS = ('low', 'medium', 'high')
NODE = """
import {readFileSync} from 'node:fs'
import {buildProjectionPlan, projectCellField, trilinearSampleCellField} from './frontend/recolor.ts'
const raw=readFileSync(0),args=JSON.parse(process.argv[1])
let offset=raw.byteOffset
function take(kind,n){
  const a=new kind(raw.buffer,offset,n)
  offset+=a.byteLength
  return a
}
const edges=args.shape.map(n=>take(Float64Array,n+1))
const values=take(Float64Array,args.shape.reduce((x,y)=>x*y))
const positions=take(Float32Array,args.vertices*3)
if(offset!==raw.byteOffset+raw.byteLength)throw Error('wrong projection input size')
const out=new Float32Array(args.vertices),start=performance.now()
const plan=buildProjectionPlan(edges,positions)
const planMs=performance.now()-start
const times=[]
for(let i=0;i<25;i++){
  const t=performance.now()
  projectCellField(plan,values,out,args.origin)
  times.push(performance.now()-t)
}
const display=Buffer.from(out.buffer)
const direct=trilinearSampleCellField(values,edges,positions,undefined,args.origin)
if(!display.equals(Buffer.from(direct.buffer)))throw Error('public API differs from projection')
const wire=projectCellField(plan,values,new Float32Array(args.vertices),0)
process.stdout.write(JSON.stringify({node:process.version,planMs,planBytes:plan.bytes,times})+'\\n')
process.stdout.write(display)
process.stdout.write(Buffer.from(wire.buffer))
"""


def stats(samples, limit=None):
    ordered = sorted(samples)
    if not ordered or any(not math.isfinite(n) or n < 0 for n in ordered):
        raise ValueError('Missing or invalid timing samples.')
    n = len(ordered)
    result = dict(n=n, p50=ordered[math.ceil(.5*n)-1], p95=ordered[math.ceil(.95*n)-1],
                  p99=ordered[math.ceil(.99*n)-1], maximum=ordered[-1])
    if limit is not None:
        result['over_or_equal'] = sum(ms >= limit for ms in ordered)
    return result


def fixture():
    from tm1.applications.worker.case_config import normalize_draft

    templates = json.loads((DESKTOP / 'fixtures/templates.json').read_text(encoding='utf-8'))
    return normalize_draft(next(t['config'] for t in templates if t['id'] == 'shanghai-3d'))['config']


def kernels():
    from tm1.postprocess.lattice_mesh import extract_lattice_mesh_native, trilinear_sample_cell_field

    geom = fixture()['geometry']
    domain = tuple(geom[name] for name in ('L_dom_m', 'H_dom_m', 'Lz_m'))
    rows = []
    for grid, shape in SHAPES.items():
        edges = [np.linspace(0., span, n+1) for span, n in zip(domain, shape, strict=True)]
        centers = tuple(.5*(edge[1:]+edge[:-1]) for edge in edges)
        values = np.random.default_rng(103).uniform(300., 420., shape)
        values.flat[0] = origin = 300.
        for detail in DETAILS:
            start = perf_counter()
            mesh = extract_lattice_mesh_native(
                topology=geom['tpms'], domain_m=domain, L_mm=geom['L_cell_mm'], t_mm=geom['t_wall_mm'],
                delta=geom['delta_levelset'], phase='S', detail=detail, wall_rule='normal_offset_v2',
            )
            extracted = perf_counter()
            expected = trilinear_sample_cell_field(values, centers, mesh.positions)
            sampled = perf_counter()
            args = dict(shape=shape, vertices=mesh.vertex_count, origin=origin)
            payload = b''.join(memoryview(np.ascontiguousarray(a)).cast('B') for a in (*edges, values, mesh.positions))
            output = subprocess.check_output(
                ['node', '--experimental-strip-types', '--input-type=module', '-e', NODE, json.dumps(args)],
                cwd=DESKTOP, input=payload, timeout=90,
            )
            header, binary = output.split(b'\n', 1)
            row = json.loads(header)
            row.update(grid=grid, detail=detail, vertices=mesh.vertex_count, triangles=mesh.triangle_count,
                       extractMs=1000*(extracted-start), oracleMs=1000*(sampled-extracted),
                       hotMs=stats(row['times'][5:], 15))
            for key, actual, target in zip(
                    ('display', 'wire'), np.frombuffer(binary, '<u4').reshape(2, -1),
                    (expected-origin, expected), strict=True):
                reference = np.asarray(target, '<f4').view('<u4')
                if actual.shape != reference.shape:
                    raise ValueError('Wrong projection output size.')
                row[key] = dict(different=int(np.count_nonzero(actual != reference)),
                                sha256=hashlib.sha256(actual).hexdigest(),
                                expected=hashlib.sha256(reference).hexdigest())
            rows.append(row)
            print(grid, detail, mesh.vertex_count, row['hotMs'], row['display']['different'],
                  row['wire']['different'], flush=True)
    return rows


def sample_processes(pid, records):
    """Sample each Python descendant while it is alive. PID totals are lower bounds."""
    from ctypes import wintypes as wt
    from installed_checks import K, api, close, open_process, processes

    times = api(K, 'GetProcessTimes', wt.BOOL, wt.HANDLE, *([ct.POINTER(wt.FILETIME)]*4))
    memory = api(K, 'K32GetProcessMemoryInfo', wt.BOOL, wt.HANDLE, ct.c_void_p, wt.DWORD)

    class Counters(ct.Structure):
        _fields_ = [('size', wt.DWORD), ('faults', wt.DWORD), ('peak', ct.c_size_t), ('rest', ct.c_size_t*7)]

    active = processes()
    tree = {pid}
    while extra := {p for p, (parent, name) in active.items() if parent in tree and name == 'python.exe'} - tree:
        tree.update(extra)
    for child in tree - {pid}:
        handle = open_process(0x1010, False, child)
        if not handle:
            continue
        try:
            created, exited, kernel, user = (wt.FILETIME() for _ in range(4))
            rss = Counters(size=ct.sizeof(Counters))
            if times(handle, created, exited, kernel, user) and memory(handle, ct.byref(rss), rss.size):
                ticks = sum(t.dwLowDateTime + (t.dwHighDateTime << 32) for t in (kernel, user))
                records[child] = dict(cpuMs=ticks/10000, peakWorkingSetBytes=rss.peak)
        finally:
            close(handle)
    # MSBuild can keep idle workers alive. Check the compiler and linker processes.
    return {name for p, (_, name) in active.items() if p != pid and name in {
        'rustc.exe', 'link.exe', 'cl.exe', 'ninja.exe', 'tm1.exe', 'tm1-next.exe'}}


def check_jobs(lab, data, shape):
    import h5py

    expected = fixture()
    expected['solver'].update(zip(('Nx', 'Ny', 'Nz'), shape, strict=True))
    jobs = {p.parent.name: p for p in (lab.v1 / 'runs').glob('*/jobs/*/job.json')}
    if len(jobs) != len(data['runs']):
        raise ValueError('Unexpected job count.')
    for row in data['runs']:
        runtime, frame = row['runtime'], row['first']
        path = jobs.pop(frame['job_id'])
        job = json.loads(path.read_text(encoding='utf-8'))
        history = json.loads(path.with_name('history.json').read_text(encoding='utf-8'))
        if (job['route'] != 'run.full' or history['config'] != expected or job['args']['config'] != history['resolved']
                or not job['cpu_limit'] == runtime['cpu_limit'] == history['cpu_limit']
                or not job['compute_meta'] == history['compute_meta'] == dict(mode=runtime['mode'], policy_version=1)
                or not frame['job_id'] == history['job_id'] == job['job_id'] == runtime['job_id']
                or not job['attempt_no'] == history['attempt_no'] == runtime['attempt_no'] == 1
                or history['grid_summary']['actual_shape'] != list(shape)):
            raise ValueError('The job does not match the Shanghai fixture or the measured attempt.')
        folder = path.parents[2] / ('run-' + history['request_id'])
        terminal = history['terminal_summary']
        assert terminal['calibration_evidence']['stage'] == 'solved' and terminal['nu_only_applicability'] is False
        if (terminal['state'] != 'completed' or not terminal['converged']
                or terminal['result_id'] != frame['result_id']):
            raise ValueError('Missing or stale terminal record.')
        for name, key in [('results.h5', 'result_sha256'), ('metrics.json', 'metrics_sha256')]:
            with (folder / name).open('rb') as stream:
                digest = hashlib.file_digest(stream, 'sha256').hexdigest()
            if digest != terminal[key]:
                raise ValueError(f'Archive digest mismatch: {name}')
            row[key] = digest
        metrics = json.loads((folder / 'metrics.json').read_text(encoding='utf-8'))
        if metrics['source_result_id'] != frame['result_id']:
            raise ValueError('Result identity mismatch.')
        with h5py.File(folder / 'results.h5', 'r') as src:
            desc = json.loads(src['descriptor'].asstr()[()])['mapping']
            if desc['result_id'] != frame['result_id']:
                raise ValueError('Archive identity mismatch.')
            edges = [src[desc['grid']['mapping'][axis+'_edges']['array']][...] for axis in 'xyz']
            if tuple(edge.size-1 for edge in edges) != shape:
                raise ValueError('Wrong grid shape.')
            row['gridSHA256'] = hashlib.sha256(b''.join(edge.astype('<f8').tobytes() for edge in edges)).hexdigest()
    if jobs or any((lab.v1 / 'exchange').iterdir()):
        raise ValueError('An unmeasured job or a live exchange file remains.')
    if [s['detail'] for s in data['recolor']] != ['低', '中', '高']:
        raise ValueError('Missing mesh detail level.')
    for item in data['recolor']:
        if (len(item['intervals']) != 20 or len(item['kernelMs']) != 21 or item['recolors'] != 21
                or any(item[k] for k in ('described', 'opened', 'consumed', 'rebuilds'))):
            raise ValueError('Recolor changed mesh geometry or transfer counts.')
        item['interaction'] = stats(item['intervals'], 100)
        item['kernel'] = stats(item['kernelMs'][1:], 15)


def run_lab(lab, grid, runs, label):
    from ctypes import wintypes as wt
    from installed_checks import U, api, children, foreground, pid_of, unobscured, window

    activate = api(U, 'SetForegroundWindow', wt.BOOL, wt.HWND)
    env = dict(lab.env, TM1_BENCH_500K=grid, TM1_BENCH_RUNS=str(runs))
    start = perf_counter()
    proc = subprocess.Popen([*lab.command, '--benchmark', '--scene'], cwd=lab.app, env=env)
    path = lab.v1 / f'benchmark-{proc.pid}.json'
    probe, processes, competing = [], {}, set()
    result = dict(label=label, file=str(path), pid=proc.pid, probe=probe, python=processes, passed=False)
    try:
        requested = False
        while proc.poll() is None and not path.exists():
            age = perf_counter()-start
            if age > 120 + runs*95:
                raise TimeoutError('Benchmark timeout.')
            # Request focus once on launch. Never reacquire it during a run.
            if not requested and (hwnd := window(proc.pid)):
                requested = True
                if age < 1 and pid_of(foreground()) != proc.pid:
                    result['activationGranted'] = bool(activate(hwnd))
            owner = pid_of(foreground())
            probe.append([round(age, 3), owner, unobscured(proc.pid)])
            competing.update(sample_processes(proc.pid, processes))
            sleep(.1)
        result['exit'] = proc.wait(timeout=20)
        data = json.loads(path.read_text(encoding='utf-8'))
        result['data'] = data
        lab.check(data)
        # The app records startup before it selects the case or submits the first job.
        observed = [s for s in probe if 1000*s[0] >= data.get('startup', {}).get('sinceMainMs', 0)]
        result['environmentInvalid'] = bool(competing or data.get('interrupted') or not observed or
                                            any(owner != proc.pid or not clear for _, owner, clear in observed))
        if not data['passed'] or result['exit'] or children(proc.pid):
            raise RuntimeError(data.get('error', 'The app failed or left a running child.'))
        if len(data['runs']) != runs or data['startup']['desktopPid'] != proc.pid:
            raise ValueError('Wrong process or run count.')
        check_jobs(lab, data, SHAPES[grid])
        result['passed'] = not result['environmentInvalid']
    except Exception as exc:
        result['error'] = f'{type(exc).__name__}: {exc}'
    finally:
        result['competing'] = sorted(competing)
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=10)
    return result


def full_jobs(grid, cold, warm):
    from verify_kit import SOURCE, copy_stage, sha
    from workspace_lab import Lab

    if not (SOURCE / 'TM1.exe').is_file():
        raise FileNotFoundError(f'Missing portable stage at {SOURCE}. Check TM1_DESKTOP_OUT and TM1_DESKTOP_TAG.')
    revision = (SOURCE / 'engine-commit.txt').read_text(encoding='utf-8').strip()
    manifest = json.loads((SOURCE / 'native-hashes.json').read_text(encoding='utf-8'))
    if len(revision) != 40 or len(manifest) != 4:
        raise ValueError('Missing Worker revision or native library records.')
    for name, info in manifest.items():
        if sha(SOURCE / 'engine/native/lib/windows-x64' / name) != info['sha256']:
            raise ValueError(f'Native library mismatch: {name}')
    result = dict(kind='portable full', grid=grid, cpu=os.getenv('PROCESSOR_IDENTIFIER'), threads=os.cpu_count(),
                  revision=revision, native=manifest, exeSHA256=sha(SOURCE / 'TM1.exe'), passed=True, groups={})
    for label, requested in [('cold', cold), ('warm', warm)]:
        if not requested:
            continue
        group = result['groups'][label] = dict(processes=[], requested=requested, stats={})
        samples = []
        count, runs = (cold, 1) if label == 'cold' else (1, warm+1)
        for i in range(count):
            name = f'{grid}-{label}-{i+1}'
            item = run_lab(Lab(copy_stage(name)), grid, runs, name)
            group['processes'].append(item)
            if not item['passed']:
                result['passed'] = False
                print(label, item.get('error', 'Invalid foreground or concurrent build sample.'), flush=True)
                continue
            rows = item['data']['runs']
            samples.extend(rows if label == 'cold' else rows[1:])
            if any(s['interaction']['p95'] >= 100 or s['kernel']['p95'] >= 15 for s in item['data']['recolor']):
                result['passed'] = False
        if samples:
            summary = group['stats']
            summary['solveMs'] = stats([s['runtime']['solve_ms'] for s in samples], 15000)
            for key in ('readyUpperMs', 'postSolveUpperMs', 'readyLowerMs', 'statusRpcMs', 'clickToCompletedMs',
                        'clickToFrameMs', 'completedToSubmitMs', 'submitToFrameMs', 'inputMs'):
                summary[key] = stats([s[key] for s in samples], 1000 if key.endswith('UpperMs') else None)
            summary['postprocessMs'] = stats([s['runtime']['postprocess_ms'] for s in samples])
            print(label, summary, flush=True)
            if (summary['solveMs']['p95'] >= 15000 or summary['readyUpperMs']['p95'] >= 1000
                    or summary['postSolveUpperMs']['p95'] >= 1000):
                result['passed'] = False
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--kernel', action='store_true', help='Run Node against NumPy on both grids and all levels.')
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--grid', choices=SHAPES, default='200x50x50')
    parser.add_argument('--cold', type=int, default=1, help='Start each job in a new process and workspace.')
    parser.add_argument('--warm', type=int, default=0, help='Submit new jobs after one recorded warm-up.')
    args = parser.parse_args()
    if args.output.exists():
        parser.error('Select a new output file.')
    args.output.parent.mkdir(exist_ok=True, parents=True)
    if args.kernel:
        rows = kernels()
        result = dict(kind='synthetic projection', seed=103, numpy=np.__version__, rows=rows,
                      passed=all(not r['display']['different'] and not r['wire']['different']
                                 and r['hotMs']['p95'] < 15 for r in rows))
    else:
        if min(args.cold, args.warm) < 0 or max(args.cold, args.warm) > 100 or not (args.cold or args.warm):
            parser.error('Select 1 to 100 runs in at least one group.')
        result = full_jobs(args.grid, args.cold, args.warm)
    with args.output.open('x', encoding='utf-8') as stream:
        json.dump(result, stream, ensure_ascii=False, indent=2, allow_nan=False)
    if not result['passed']:
        raise SystemExit(1)


if __name__ == '__main__':
    main()
