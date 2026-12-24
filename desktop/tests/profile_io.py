"""Measure nested HDF5 reads in a separate installed-runtime export, not a desktop frame."""
import json
from pathlib import Path
import sys
from time import perf_counter_ns

from tm1.applications.worker import field_exchange
from tm1.file_io.result_io import ResultFieldReader

root = Path.cwd().resolve()
assert Path(sys.executable).resolve().is_relative_to(root)
v1 = root.parent / 'data/v1'
job = Path(sys.argv[1]).resolve(strict=True)
assert job.is_relative_to(v1 / 'runs')
record = json.loads(job.read_text(encoding='utf8'))
terminal = json.loads(job.with_name('terminal.json').read_text(encoding='utf8'))
assert record['route'] == 'run.full' and terminal['state'] == 'completed'
folder = job.parents[2] / record['idempotency_key']
assert folder.resolve(strict=True).parent == job.parents[2]
snapshot = dict(terminal, job_id=record['job_id'], route=record['route'],
                outputs=dict(metrics=folder/'metrics.json', result=folder/'results.h5'))
spans = {}


def wrap(owner, name):
    original = getattr(owner, name)

    def timed(*args, **kwargs):
        start = perf_counter_ns()
        result = original(*args, **kwargs)
        spans.setdefault(name, []).append((perf_counter_ns()-start)/1e6)
        return result

    setattr(owner, name, timed)


wrap(ResultFieldReader, 'load_field')
wrap(field_exchange, 'load_metrics')
exchange = field_exchange.FieldExchange(v1/'exchange')
try:
    start = perf_counter_ns()
    desc = exchange.export_job(snapshot)
    elapsed = (perf_counter_ns()-start)/1e6
    assert len(spans['load_field']) == 3
    hdf5 = sum(spans['load_field'])
    assert exchange.release(desc['resource_id']) == {'released': True}
    assert exchange._reserved_bytes == 0
    print(json.dumps(dict(job=desc['job_id'], result=desc['result_id'], size=desc['byte_length'],
                          export_ms=elapsed, field_read_ms=hdf5, spans=spans)))
finally:
    exchange.close()
