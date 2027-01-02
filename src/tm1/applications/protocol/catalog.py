from importlib import import_module
from math import isfinite

from .framing import ProtocolError

_OPERATIONS = {
    'case.normalize_config': ('tm1.applications.worker.query.normalize_config', ('config',)),
    'case.preflight': ('tm1.applications.worker.query.preflight', ('config',)),
    'case.preview_grid': ('tm1.applications.worker.query.preview_grid', ('config',)),
    'case.resolve_inlet_flow': ('tm1.applications.worker.query.resolve_inlet_flow', ('config',)),
    'case.suggest_grid_from_config': ('tm1.applications.worker.query.suggest_grid_from_config', ('config',)),
    'design.sensitivity_sweep': ('tm1.applications.design.sensitivity.sweep', ('topology', 'fixed', 'x_axis', 'y_axis', 'metric', 'steps')),
    'geometry.export_lattice_mesh': ('tm1.applications.worker.surface_mesh.export_lattice_mesh_handler', ('config', 'phase')),
    'job.cancel': ('tm1.applications.worker.control.cancel', ('job_id',)),
    'job.events': ('tm1.applications.worker.job_store.events', ('job_id', 'after_seq', 'until_seq', 'limit')),
    'job.pause': ('tm1.applications.worker.control.pause', ('job_id',)),
    'job.status': ('tm1.applications.worker.job_store.status', ('job_id',)),
    'job.submit': ('tm1.applications.worker.control.submit', ('route', 'idempotency_key', 'cpu_limit')),
    'model.suggest_grid': ('tm1.applications.worker.query.suggest_grid', ()),
    'model.tpms_geometry': ('tm1.applications.worker.query.geometry', ('topology', 'L_cell_mm', 't_wall_mm', 'k_s_W_mK', 'geometry_model')),
    'model.tpms_point': ('tm1.applications.worker.query.tpms_point', ('topology', 'L_cell_mm', 't_wall_mm', 'k_s_W_mK', 'u_mps', 'T_in_K', 'P_in_Pa', 'fluid', 'sco2_nu', 'co2_geometry', 'df_mode')),
    'optimization.load_design': ('tm1.applications.optimization.optimization_job.load_design', ('study_dir', 'design_index', 'current_config')),
    'protocol.hello': ('tm1.applications.worker.control.hello', ('client', 'protocols')),
    'result.export_field_block': ('tm1.applications.worker.field_exchange.export_field_block', ('job_id',)),
    'result.export_field_group': ('tm1.applications.worker.field_exchange.export_field_group', ('job_id', 'expected_result_id', 'group')),
    'result.export_surface_mesh': ('tm1.applications.worker.surface_mesh.export_surface_mesh_handler', ('job_id', 'expected_result_id', 'phase', 'field')),
    'result.release_block': ('tm1.applications.worker.field_exchange.release_block', ('resource_id',)),
}

_STRICT_ALLOWED = {
    'case.normalize_config': {'config'},
    'case.preview_grid': {'config'},
    'case.preflight': {'config'},
    'case.resolve_inlet_flow': {'config', 'include_mass_flows'},
    'model.tpms_point': set(_OPERATIONS['model.tpms_point'][1]),
    'case.suggest_grid_from_config': {'config'},
    'geometry.export_lattice_mesh': {'config', 'phase', 'detail'},
    'result.export_field_block': {'job_id', 'expected_result_id'},
    'result.export_field_group': {'job_id', 'expected_result_id', 'group'},
    'result.export_surface_mesh': {'job_id', 'expected_result_id', 'phase', 'field', 'detail'},
    'result.release_block': {'resource_id'},
}

_DESKTOP_OPERATIONS = {
    'history.compute_settings': ('tm1.applications.worker.compute_settings.compute_settings', ('action',)),
    'history.thread_list': ('tm1.applications.worker.history_store.history_thread_list', ()),
    'history.thread_open': ('tm1.applications.worker.thread_index.open_thread', ('id',)),
    'history.batch': ('tm1.applications.worker.history_store.history_batch', ('job_ids',)),
    'history.list': ('tm1.applications.worker.history_store.history_list', ('visibility',)),
    'history.lookup': ('tm1.applications.worker.history_store.history_lookup', ('request_id',)),
    'history.report_facts': ('tm1.applications.worker.report_facts.report_facts', ('job_id', 'row_version')),
    'history.open': ('tm1.applications.worker.history_store.history_open', ('job_id', 'row_version')),
    'history.parameters': ('tm1.applications.worker.history_store.history_parameters', ('job_id', 'row_version')),
    'history.rebuild': ('tm1.applications.worker.history_store.history_rebuild', ()),
    'history.resume_check': ('tm1.applications.worker.history_store.history_resume_check', ('job_id', 'row_version')),
    'history.set_hidden': ('tm1.applications.worker.history_store.history_set_hidden', ('job_id', 'hidden', 'row_version')),
    'history.submit': ('tm1.applications.worker.history_store.history_submit', ('request_id', 'kind')),
}

_DESKTOP_STRICT_ALLOWED = {
    'history.compute_settings': {'action', 'choice', 'expected_revision', 'cell_count', 'dimension'},
    'history.thread_list': set(),
    'history.thread_open': {'id', 'expected_hash'},
    'history.batch': {'job_ids'},
    'history.list': {'visibility', 'limit', 'cursor'},
    'history.lookup': {'request_id'},
    'history.report_facts': {'job_id', 'row_version', 'expected_result_id', 'expected_sha256'},
    'history.open': {'job_id', 'row_version', 'pin_fields'},
    'history.parameters': {'job_id', 'row_version'},
    'history.rebuild': set(),
    'history.resume_check': {'job_id', 'row_version'},
    'history.set_hidden': {'job_id', 'hidden', 'row_version'},
    'history.submit': {
        'request_id', 'kind', 'config', 'resolved', 'source', 'cpu_limit', 'compute_meta',
        'grid_summary', 'physics', 'preflight_warnings', 'parent_job_id', 'parent_row_version',
    },
}

_ROUTES = {
    'optimization.export_ntop': 'tm1.applications.optimization.export_ntop_csv.export_ntop',
    'optimization.fine_check': 'tm1.applications.optimization.optimization_job.fine_check',
    'optimization.repeat': 'tm1.applications.optimization.optimization_job.repeat',
    'optimization.resume': 'tm1.applications.optimization.optimization_job.resume',
    'optimization.study': 'tm1.applications.optimization.optimization_job.study',
    'quick_design.search': 'tm1.applications.design.workflow.search',
    'run.full': 'tm1.applications.recovery.full',
    'run.resume': 'tm1.applications.recovery.resume',
}

MCP_ROUTES = {
    'design.multi_fidelity': 'tm1.mcp.routes.multi_fidelity',
    'geometry.lattice_qc': 'tm1.mcp.routes.lattice_qc',
    'optimization.continuous_fine': 'tm1.mcp.routes.continuous_fine',
    'geometry.phase_bundle': 'tm1.mcp.routes.phase_bundle',
}

_PRIVATE = {
    'child.cancel': (),
    'child.event': (),
    'child.pause': (),
    'child.ready': (),
    'child.start': ('pause_requested', 'cancel_requested', 'host'),
    'child.terminal': (),
    'job.event': (),
    'sys.shutdown': (),
}


def _study_dispatch(service, request):
    """Require a desktop HX store for official evidence and research consent."""
    from tm1.applications.worker.study_protocol import reject

    task = request.get('task', {})
    if not getattr(getattr(service, 'studies', None), 'hx', False):
        if request['op'] in ('trace', 'open_design') or task.get('kind') == 'adjoint':
            reject('adjoint_unsupported')
        if 'research_handoff' in task:
            reject('handoff_disabled')
    from tm1.applications.worker.study_api import dispatch

    return dispatch(service, request)


def validate_event_page(after_seq, until_seq, limit):
    for key, value, minimum in (('after_seq', after_seq, 0), ('until_seq', until_seq, 0), ('limit', limit, 1)):
        if type(value) is not int or value < minimum:
            path = f'params.{key}'
            raise ProtocolError(-32602, 'protocol.invalid_arguments', f'{path}: expected integer >= {minimum}', path=path)


def _check_finite(value, path):
    if isinstance(value, float) and not isfinite(value):
        raise ProtocolError(-32602, 'protocol.invalid_arguments', f'{path}: nonfinite number', path=path)
    if isinstance(value, dict):
        for k, v in value.items():
            _check_finite(v, f'{path}.{k}')
    elif isinstance(value, list):
        for i, v in enumerate(value):
            _check_finite(v, f'{path}.{i}')

class Catalog:
    def __init__(self, *, desktop_history: bool = False, desktop_hx: bool = False, mcp_routes: bool = False):
        self.mcp_routes = mcp_routes and not (desktop_history or desktop_hx)
        routes = _ROUTES | MCP_ROUTES if self.mcp_routes else _ROUTES
        ops = dict(_OPERATIONS)
        strict = dict(_STRICT_ALLOWED)
        if desktop_history and desktop_hx:
            mesh = 'geometry.export_study_mesh'
            keys = ('study_token', 'pick', 'config_sha256', 'phase', 'detail')
            ops[mesh] = ('tm1.applications.worker.surface_mesh.export_study_mesh', keys)
            strict[mesh] = set(keys)
            for op in ('export_field_block', 'export_field_group', 'cached_quality', 'export_paraview'):
                ops['study.' + op] = ('tm1.applications.worker.study_api.design_read', ('request',))
                strict['study.' + op] = {'request'}
            for op in ('export_paraview', 'cancel_paraview', 'release_paraview'):
                args = ('request_id',)
                if op == 'export_paraview':
                    args += ('job_id', 'expected_result_id', 'result_sha256', 'metrics_sha256', 'options')
                ops['result.' + op] = ('tm1.applications.worker.control.' + op, args)
                strict['result.' + op] = set(args)
            for op in ('report_facts', 'report_basis', 'report_lookup'):
                ops['study.' + op] = ('tm1.applications.worker.study_api.dispatch', ('request',))
                strict['study.' + op] = {'request'}
            for op in ('ntop_bind', 'ntop_publish_ack', 'ntop_recover'):
                ops['study.' + op] = ('tm1.applications.worker.study_api.' + op, ('request',))
                strict['study.' + op] = {'request'}
        if desktop_history:
            ops.pop('job.submit', None)
            ops.pop('optimization.load_design')
            for op in ('caps', 'list', 'open', 'detail', 'status', 'lookup', 'control', 'publish_ack'):
                ops['study.' + op] = ('tm1.applications.worker.study_api.dispatch', ('request',))
                strict['study.' + op] = {'request'}
            hx_ops = ('trace', 'open_design', 'report_plan', 'report_submit') if desktop_hx else ()
            for op in ('submit', *hx_ops):
                ops['study.' + op] = ('tm1.applications.protocol.catalog._study_dispatch', ('request',))
                strict['study.' + op] = {'request'}
            ops.update(_DESKTOP_OPERATIONS)
            strict.update(_DESKTOP_STRICT_ALLOWED)
        if desktop_history and desktop_hx:
            for op in ('geometry.export_lattice_mesh', 'geometry.export_study_mesh', 'result.export_surface_mesh'):
                strict[op] = strict[op] | {'view_id', 'epoch', 'generation'}
        self.operations = sorted(ops)
        self.routes = sorted(routes)
        self.handlers = {k: v[0] for k, v in ops.items()} | routes
        self._required = {k: v[1] for k, v in ops.items()} | _PRIVATE
        self._strict_allowed = strict
        self._loaded = {}

    def validate(self, name, part, value):
        if name not in self._required and name not in self.routes:
            raise ProtocolError(-32602, 'protocol.invalid_arguments', f'{part}: unknown operation {name}', path=part)
        if name == 'study.lookup' and part == 'result' and value is None:
            return
        if not isinstance(value, dict):
            raise ProtocolError(-32602, 'protocol.invalid_arguments', f'{part}: expected object', path=part)
        if part == 'args' or (part == 'params' and name == 'job.submit'):
            args = value if part == 'args' else value.get('args')
            route = name if part == 'args' else value.get('route')
            task = args.get('task') if isinstance(args, dict) else None
            research = {'research_handoff', 'research_acknowledgment_sha256'}
            kinds = ('ntop_check', 'ntop_build')
            if isinstance(args, dict) and (
                    args.keys() & {'desktop_study', 'ntop_action', 'ntop_private', 'desktop_plan',
                                   'adjoint_study', 'adjoint_qc'}
                    or args.keys() & research
                    or args.get('kind') in kinds
                    or isinstance(task, dict) and (task.get('kind') in kinds or task.keys() & research)):
                raise ProtocolError(-32602, 'protocol.invalid_arguments', 'Private desktop operation', path='params.args')
            if route == 'optimization.study' and isinstance(args, dict):
                from tm1.applications.worker.study_protocol import ADJOINT_REPORT_FORMAT, reject, validate_adjoint_job
                if args.get('kind') == 'adjoint' or 'adjoint' in args or args.get('format') == ADJOINT_REPORT_FORMAT:
                    validate_adjoint_job(args)
                    # Only the desktop adapter owns frozen inputs and study attempts.
                    if 'study.trace' not in self.operations:
                        reject('adjoint_unsupported')
        if part == 'params':
            for key in self._required.get(name, ()):
                if key not in value:
                    raise ProtocolError(-32602, 'protocol.invalid_arguments', f'{part}.{key}: required', path=f'{part}.{key}')
            if name == 'job.events':
                validate_event_page(value['after_seq'], value['until_seq'], value['limit'])
            if 'view_id' in self._strict_allowed.get(name, ()) and value.keys() & {'view_id', 'epoch', 'generation'}:
                view = value.get('view_id')
                if (not isinstance(view, str) or not 0 < len(view) <= 128
                        or any(type(value.get(k)) is not int or not 0 < value[k] <= limit
                               for k, limit in (('generation', 2**32 - 1), ('epoch', 2**53 - 1)))):
                    raise ProtocolError(-32602, 'protocol.invalid_arguments', 'Invalid mesh identity', path=part)
            if name.startswith('result.') and name.endswith('_paraview'):
                from tm1.applications.worker.study_protocol import validate, reject
                if name == 'result.export_paraview':
                    validate(value, 'ResultExport', 'params')
                    fields = value['options']['fields']
                    if len(set(fields)) != len(fields):
                        reject(field='params.options.fields')
                else:
                    validate(value['request_id'], 'ID', 'params.request_id')
            if name == 'geometry.export_study_mesh':
                from tm1.applications.worker.study_protocol import validate
                for key, spec in zip(self._required[name], ('H', 'Pick', 'H', 'A|B|S', 'low|medium|high')):
                    validate(value[key], spec, 'params.' + key)
            if name.startswith('study.'):
                from tm1.applications.worker.study_protocol import validate_request
                request = value['request']
                if (name == 'study.submit' and isinstance(request, dict)
                        and isinstance(request.get('task'), dict) and request['task'].get('kind') == 'repeat'):
                    from tm1.applications.worker.study_protocol import reject
                    reject('unsupported')
                validate_request(name, value['request'])
                if (name == 'study.submit' and value['request']['task']['kind'] in ('ntop_check', 'ntop_build')
                        and 'study.ntop_bind' not in self.operations):
                    from tm1.applications.worker.study_protocol import reject
                    reject('unsupported')
            if name == 'history.submit':
                fields = {'cpu_limit', 'compute_meta'} & value.keys()
                meta = value.get('compute_meta')
                is_auto = isinstance(meta, dict) and meta.get('mode') == 'auto'
                valid_compute = (
                    not fields
                    or (fields == {'compute_meta'} and is_auto)
                    or (fields == {'cpu_limit', 'compute_meta'} and not is_auto
                        and value['cpu_limit'] is not None and meta is not None)
                )
                if (not valid_compute
                        or (value.get('kind') == 'resume' and
                            value.keys() - {'request_id', 'kind', 'parent_job_id', 'parent_row_version'})
                        or (value.get('kind') == 'full' and value.keys() & {'parent_job_id', 'parent_row_version'})):
                    raise ProtocolError(-32602, 'protocol.invalid_arguments', 'Invalid submission arguments', path=part)
            if (allowed := self._strict_allowed.get(name)) is not None:
                for key in sorted(set(value) - allowed):
                    raise ProtocolError(-32602, 'protocol.invalid_arguments', f'{part}.{key}: unknown parameter', path=f'{part}.{key}')
        _check_finite(value, part)

    def handler(self, name):
        if name not in self._loaded:
            module, function = self.handlers[name].rsplit('.', 1)
            self._loaded[name] = getattr(import_module(module), function)
        return self._loaded[name]
