"""Store workstation choices separately from physical inputs and archived results."""
from contextlib import ExitStack
import os

from tm1.applications.protocol.framing import ProtocolError
from .job_store import publish

POLICY_VERSION = 1
MAX_THREADS = 64


def available_threads():
    host = os.cpu_count() or 1
    process = getattr(os, 'process_cpu_count', os.cpu_count)() or host
    return max(1, min(process, host, MAX_THREADS))


def desktop_cpu_limit(canon_res):
    solver = canon_res['solver']
    nx, ny, nz = (solver[key] for key in ('Nx', 'Ny', 'Nz'))
    return _auto_limit(nx * ny * nz, 2 if nz < 2 else 3, available_threads())


def _auto_limit(cells, dimension, maximum):
    if dimension == 2 or cells < 16384:
        return 1
    if cells < 65536:
        return min(maximum, 8)
    if cells < 262144:
        return min(maximum, 16)
    return min(maximum, MAX_THREADS)


def _invalid(message):
    raise ProtocolError(-32602, 'protocol.invalid_arguments', message, path='params')


def require_capacity(limit):
    if type(limit) is not int or not 1 <= limit <= MAX_THREADS:
        _invalid('计算线程数必须为有效的正整数。')
    if limit > available_threads():
        raise ProtocolError(-32000, 'history.cpu_unavailable', '当前可用线程不足，请检查计算设置或原任务线程数。')


def valid_meta(meta):
    return (isinstance(meta, dict) and set(meta) == {'mode', 'policy_version'}
            and meta['mode'] in ('auto', 'manual') and type(meta['policy_version']) is int
            and meta['policy_version'] == POLICY_VERSION)


def _valid_choice(choice):
    return (isinstance(choice, dict) and (choice == {'mode': 'auto'} or (
        choice.get('mode') == 'manual' and set(choice) == {'mode', 'threads'}
        and type(choice['threads']) is int and 1 <= choice['threads'] <= MAX_THREADS)))


def _read(history, path):
    from .history_store import _ensure_local_subtree, _pin_members, _read_bounded_json

    _ensure_local_subtree(history.root, path, allow_missing_tail=True)
    try:
        path.lstat()
    except FileNotFoundError:
        return 0, {'mode': 'auto'}
    with ExitStack() as pins:
        _pin_members(pins, history.root, history._root_final_path, history.v1_dir, (path.name,))
        record = _read_bounded_json(history.root, path)
    if (not isinstance(record, dict) or set(record) != {'revision', 'choice'}
            or type(record['revision']) is not int or record['revision'] < 1
            or not _valid_choice(record['choice'])):
        raise ProtocolError(-32000, 'history.invalid', '计算设置文件已损坏。')
    return record['revision'], record['choice']


def compute_settings(service, *, action, **params):
    # The service thread holds the workspace writer lock for this operation.
    history = service.history
    path = history.v1_dir / 'compute_settings.json'
    if action == 'read':
        if params:
            _invalid('读取计算设置时不能附加参数。')
    elif action == 'preview':
        if (set(params) != {'cell_count', 'dimension'}
                or type(params['cell_count']) is not int or not 1 <= params['cell_count'] < 2**64
                or type(params['dimension']) is not int or params['dimension'] not in (2, 3)):
            _invalid('请提供有效的网格总数和维度。')
    elif action == 'save':
        if (set(params) != {'expected_revision', 'choice'}
                or type(params['expected_revision']) is not int or params['expected_revision'] < 0
                or not _valid_choice(params['choice'])):
            _invalid('计算设置参数无效。')
    else:
        _invalid('未知计算设置操作。')
    revision, choice = _read(history, path)
    if action == 'save':
        if params['expected_revision'] != revision:
            raise ProtocolError(-32000, 'history.conflict', '计算设置已更改，请重新加载。')
        updated = params['choice']
        if 'threads' in updated:
            require_capacity(updated['threads'])
        if choice != updated:
            revision += 1
            choice = updated
            publish(path, dict(revision=revision, choice=choice))
    maximum = available_threads()
    if action == 'preview':
        limit = choice.get('threads')
        if limit is None:
            limit = _auto_limit(params['cell_count'], params['dimension'], maximum)
        else:
            require_capacity(limit)
        return dict(effective_threads=limit, max_threads=maximum, mode=choice['mode'])
    return dict(revision=revision, choice=choice, max_threads=maximum, auto_threads=maximum,
                cpu_limit=choice.get('threads', maximum), policy_version=POLICY_VERSION)


def freeze_compute(service, resolved, limit, meta):
    if limit is None and meta is None:
        choice = compute_settings(service, action='read')['choice']
        limit = choice['threads'] if choice['mode'] == 'manual' else desktop_cpu_limit(resolved)
        meta = dict(mode=choice['mode'], policy_version=POLICY_VERSION)
    elif valid_meta(meta) and meta['mode'] == 'auto':
        if limit is not None:
            _invalid('自动计算模式不能覆盖线程上限。')
        limit = desktop_cpu_limit(resolved)
    if not valid_meta(meta):
        _invalid('计算资源元数据无效。')
    require_capacity(limit)
    return limit, meta
