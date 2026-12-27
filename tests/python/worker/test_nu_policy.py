"""Check the desktop display exception against raw and archived qualifications."""
from copy import deepcopy
import hashlib
import json
from uuid import uuid4

import pytest

from tm1.applications.worker.nu_policy import is_nu_only_applicability
from .client import HELLO, ROOT
from .test_p2c_history_store import desktop_worker


@pytest.fixture
def qualification():
    return dict(
        design=dict(status='rejected', reasons=['applicability'],
                    requirements=dict(physical=True, applicability=False, model_scope=True)),
        applicability=dict(status='failed', passed=False, missing=[], checks=[
            dict(source=['nu_raw'], passed=False, status='outside_limit', nonfinite=0),
            dict(source=['nu'], passed=False, status='outside_limit'),
            dict(source=['property'], passed=True, status='within_original')]))


def test_display_only(qualification):
    original = deepcopy(qualification)
    assert is_nu_only_applicability(qualification, True)
    assert original == qualification
    for other in (False, None, 1, 'true'):
        assert not is_nu_only_applicability(qualification, other)
    qualification['applicability']['checks'].pop(0)
    assert is_nu_only_applicability(qualification, True)
    qualification['applicability']['checks'].pop(0)
    assert not is_nu_only_applicability(qualification, True)


@pytest.mark.parametrize('reason', ['model_scope', 'execution', 'physical', 'convergence', 'metrics'])
def test_other_requirement(qualification, reason):
    design = qualification['design']
    design['reasons'].append(reason)
    assert not is_nu_only_applicability(qualification, True)
    design['reasons'].pop()
    design['requirements'][reason] = False
    assert not is_nu_only_applicability(qualification, True)


@pytest.mark.parametrize('patch', [
    dict(status='invalid'), dict(status='nonfinite'), dict(status='unknown'), dict(nonfinite=1),
    dict(nonfinite_count=1), dict(peak_nonfinite=1), dict(nonfinite=None), dict(passed=None),
    dict(source='nu'), dict(source=[]), dict(source=['f']), dict(source=['property']),
    dict(source=['property_state'], passed=True, status='within_margin')])
def test_mixed_checks(qualification, patch):
    qualification['applicability']['checks'][1].update(patch)
    assert not is_nu_only_applicability(qualification, True)


@pytest.mark.parametrize('section,key,value', [
    ('applicability', 'missing', [1]), ('applicability', 'missing', None), ('applicability', 'checks', []),
    ('design', 'reasons', []), ('design', 'status', 'unverified'), ('design', 'status', 'eligible'),
    ('design', 'requirements', {'physical': 1, 'applicability': 0})])
def test_incomplete(qualification, section, key, value):
    qualification[section][key] = value
    assert not is_nu_only_applicability(qualification, True)


@pytest.mark.parametrize('index,mixed', [(2, False), (3, False), (2, True)])
def test_shanghai_restart(tmp_path, index, mixed):
    cfg = json.loads((ROOT / 'tests/python/worker/fixtures/templates_ff8fecfe.json').read_text(encoding='utf8'))[index]['config']
    assert cfg['bc_B']['dir'] in (2, 3)
    cfg['solver'].update(zip(('Nx', 'Ny', 'Nz'), (132, 31, 1) if index == 2 else (53, 24, 24), strict=True))
    if mixed:
        cfg['fluid_A']['T_in_K'] = 440
        cfg['fluid_B'].update(T_in_K=405, P_in_Pa=1_800_000)
    sid, req = f'{uuid4()}-12', str(uuid4())
    with desktop_worker(tmp_path, sid) as (client, _):
        client.call('protocol.hello', HELLO)
        sub = client.call('history.submit', dict(request_id=req, kind='full', config=cfg, resolved=cfg,
                                                source=dict(kind='report', label='上海', id=str(uuid4()))))
        jid = sub['job']['job_id']
        job = client.wait_state(jid, {'completed', 'failed'})
        assert job['state'] == 'completed' and job['summary']['converged'], job
        client.call('sys.shutdown', {})
    session = tmp_path / 'v1' / 'runs' / sid
    path = session / f'run-{req}' / 'metrics.json'
    raw = path.read_bytes()
    qual = json.loads(raw)['qualification']
    assert qual['design']['reasons'] == ['applicability']
    sources = {c['source'][0] for c in qual['applicability']['checks'] if not c['passed']}
    assert {'nu', 'nu_raw'} <= sources and ('property' in sources) == mixed
    history = session / 'jobs' / jid / 'history.json'
    rec = json.loads(history.read_bytes())
    seal = rec['terminal_summary']
    flag = 'nu_only_applicability'
    assert seal[flag] is not mixed and hashlib.sha256(raw).hexdigest() == seal['metrics_sha256']
    with desktop_worker(tmp_path, f'{uuid4()}-13') as (client, exchange):
        client.call('protocol.hello', HELLO)

        def row():
            return client.call('history.list', dict(visibility='visible'))['items'][0]

        item = row()
        assert item[flag] is not mixed and item['eligibility']['design'] == 'rejected'
        facts = client.call('history.report_facts', dict(job_id=jid, row_version=item['row_version']))
        assert facts[flag] is not mixed and facts['eligibility'] == 'rejected'
        assert facts['applicability_ok'] is False and facts['reasons'] == qual['design']['reasons']
        assert any('view=nu_raw,' in d for d in facts['diagnostics'])
        del seal[flag]
        history.write_text(json.dumps(rec), encoding='utf8')
        assert row() == item
        seal[flag] = True
        history.write_text(json.dumps(rec), encoding='utf8')
        assert row() == item
        seal['metrics_sha256'] = '0' * 64
        history.write_text(json.dumps(rec), encoding='utf8')
        assert row()[flag] is False
        assert path.read_bytes() == raw and not list(exchange.rglob('*.bin'))
        client.call('sys.shutdown', {})
