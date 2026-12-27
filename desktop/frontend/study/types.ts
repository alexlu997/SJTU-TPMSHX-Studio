import type {Evidence as Calibration,Overall} from '../calibration'
import type {Case, Topology, fluidNames} from '../data'

export type Code = 'invalid'|'unsupported'|'missing_dependency'|'busy'|'closing'|'stale_generation'|
  'stale_revision'|'stale_source'|'request_conflict'|'action_unsupported'|'not_found'|'not_ready'|
  'build_changed'|'capacity'|'evidence_invalid'|'point_limit'|'depth_required'|'path_denied'|
  'destination_exists'|'disk_full'|'io'|'publish_unknown'|'internal'
export type Err = {code:Code; message_zh:string; field:string|null; retryable:boolean; current_revision:number|null}
export type Reply<T> = {v:1;ok:true;data:T}|{v:1;ok:false;error:Err}
export type Family = 'quick'|'parametric'|'continuous'
export type Mode = 'pareto_q_dp'|'min_mass'|'min_volume'
export type Action = 'pause'|'cancel'
export type Kind = Task['kind']|'export'
export type Owner = 'idle'|'run'|'run_paused'|'sweep'|'study'|'publishing'|'closing'|'recovering'
export type State = 'submitted'|'running'|'stopping'|'settling'|'publishing'|'completed'|'paused'|'cancelled'|'failed'|'interrupted'|'lost'
export type Ref = {study_id:string;attempt_id:string;revision:number;evidence_sha256:string}
export type Key = {ref:Ref;index:number;row_sha256:string}
export type JobKey = {request_id:string;job_id:string}
export type Base = {revision:number;config:Case}
export type Axis = {key:string;label_zh:string;unit:string;better:'min'|'max'}
export type XY = {x:number;y:number}
type Policy={physics_label?:string;read_only?:boolean}
type HX={desktop_hx_v1:true;parameter_version:string;resources_sha256:string}
export type Tiny = Policy & {
  study_id:string;family:Family;mode:Mode|null;revision:number;updated_utc:string;state:State
  head:Ref|null;last_attempt_id:string;label_zh:string;integrity:'unchecked'|'valid'|'invalid';diagnostic_zh?:string
}
export type Page<T> = {items:T[];next_cursor:string|null}
export type Availability = {enabled:boolean;reason_zh:string|null}
export type Caps = {
  contract:'tm1.desktop-study/1';owner:Owner;active:JobKey|null
  features:Record<'quick'|'quick_verify'|'parametric'|'continuous'|'bo'|'sobol'|'fine'|'continuous_fine'|'ntop'|'phase_v2'|'phase_qc'|'study_mesh'|'implicit'|'desktop_hx_v1'|'spline_gradient_v1'|'full_3d',Availability>
  limits:Record<'max_export_points'|'quick_combinations'|'design_budget'|'conditions'|'control_axis'|'decision_dim'|'max_phase_points'|'max_package_bytes'|'max_implicit_points'|'max_qc_voxels'|'token_ttl_s',number>
  defaults:Defaults|null
}
export type Defaults = HX & {
  nodes:Nodes;topologies:Topology[];quick_fluids:Fluid[];prop_models:Prop[]
  k_s_W_mK:number;rho_s_kg_m3:number;prop_model:Prop;arrangement:Arrangement
  min_cells_per_axis:number;min_port_width_m:number;solid_density_kg_m3:number;material_label:string
  field_2d:FieldSpec;field_3d:FieldSpec;search:Search
}
export type Grid = [number,number,number]
export type Range = [number,number]
export type Vec = [number,number,number]
export type Fluid = keyof typeof fluidNames
export type Prop = 'const'|'mean'
export type Arrangement = 'cross'|'counter'
export type Cell = {topology:Topology;L_cell_mm:number;t_wall_mm:number}
export type Nodes = {topologies:Topology[];L_cell_mm:number[];t_wall_mm:number[]}
export type PortSide = {
  dir:number;in_ctr_frac:number;in_w_frac:number;out_ctr_frac:number;out_w_frac:number
  in_z_ctr_frac?:number;in_z_w_frac?:number;out_z_ctr_frac?:number;out_z_w_frac?:number
}
export type Template = {kind:'full_open'}|{kind:'shanghai_staggered'}|{kind:'partial_template';side_A:PortSide;side_B:PortSide}
export type QuickRow = {
  case:number;hot_fluid:Fluid;T_in_hot_K:number;P_in_hot_Pa:number;mdot_hot_kg_s:number
  cold_fluid:Fluid;T_in_cold_K:number;P_in_cold_Pa:number;mdot_cold_kg_s:number
  Q_W:number|null;dT_hot_K:number|null;dP_hot_limit_frac:number;dP_cold_limit_frac:number
}
export type Quick = HX & {
  kind:'quick';cases:QuickRow[];arrangement:Arrangement;rho_s_kg_m3:number;k_s_W_mK:number
  prop_model:Prop;height_m:number|null;max_span_m:number|null;max_length_m:number|null
  port_template:Template;based_on_sha256:string|null
} & ({mode:'auto';nodes:Nodes;refine:boolean}|{mode:'fixed';cell:Cell;refine:false}
  |{mode:'full_3d';evaluation:'full_3d';template_config:Case;envelopes_m:Vec[];coarse_grid?:Grid;fine_grid?:Grid;refine:false})
export type Cond = {
  condition_id:string;T_in_A_K:number;P_in_A_Pa:number;mass_flow_A_kg_s:number
  T_in_B_K:number;P_in_B_Pa:number;mass_flow_B_kg_s:number
}
export type Search = {method:'qlognehvi'|'qlognei'|'sobol';n_init:number;n_iter:number;q_batch:number;seed:number}
type Common = {base:Base;topology:Topology;conditions:Cond[]|null;search:Search}
export type Var = 'L_dom_m'|'H_dom_m'|'Lz_m'|'L_cell_mm'|'t_wall_mm'|'w_frac'|'in_ctr_frac'|'out_ctr_frac'
export type Space = {
  variables:Var[];bounds:Range[];port_template:Template;arrangement:Arrangement
  min_cells_per_axis:number;min_port_width_m:number
}
export type Limits = {
  dP_A_max_Pa:number;dP_B_max_Pa:number;Q_min_W?:number;T_out_A_min_K?:number;T_out_A_max_K?:number
  T_out_B_min_K?:number;T_out_B_max_K?:number;P_out_A_min_Pa?:number;P_out_A_max_Pa?:number
  P_out_B_min_Pa?:number;P_out_B_max_Pa?:number
}
export type Requirements = {
  objective_mode:Mode;heat_aggregation:'worst_ratio'|'mean_ratio';solid_density_kg_m3:number
  material_label:string;M_max_kg?:number;V_max_m3?:number;Q_ref_W?:number;conditions:Record<string,Limits>
}
export type FieldSpec = {
  n_ctrl_x:number;n_ctrl_y:number;n_ctrl_z?:number;symmetric_y:boolean;spline_order:1|2|3
  L_bounds:Range;t_bounds:Range
}
export type Mass = {
  solid_density_kg_m3:number
  conditions:Record<string,{Q_min_W:number;dP_A_max_Pa:number;dP_B_max_Pa:number}>
}
export type Param = Common & {kind:'parametric';parametric_space:Space;parametric_requirements:Requirements}
export type Smoothness={kind:'spline_gradient_v1';max_grad_L?:number;max_grad_t?:number}
type GradientCheck={max_edge_slope:number;grad_upper:number;worst_span:number[];limit:number;reduction_factor:number;feasible:boolean}
export type Continuous = Common & {kind:'continuous';field_spec:FieldSpec;smoothness?:Smoothness} & (
  {objective_mode:'pareto_q_dp';mass_requirements:null}|{objective_mode:'min_mass';mass_requirements:Mass})
export type Pick = {
  key:Key;condition_id:string;grid:'screening'|'coarse'|'fine';variant:'screening'|'raw'|'rounded'|'field'|'verified'
}
export type RunRef = {kind:'run';job_id:string;row_version:number;result_id:string}
export type Source = RunRef|{kind:'candidate';pick:Pick}
export type Sample = {route:'phase_v2';counts:Grid;sampling:'boundaries';extrusion_depth_mm?:number;implicit_counts?:Grid;min_wall_mm?:number}
export type Task = {kind:'seed';base:Base}|Quick|Param|Continuous
  | {kind:'quick_verify';key:Key;coarse_grid:Grid|null;fine_grid:Grid|null}
  | {kind:'resume';ref:Ref}
  | {kind:'fine';key:Key;recommendation_revision:number|null;fine_grid:Grid|null}
  | {kind:'load';pick:Pick;base:Base}
  | {kind:'preview';source:Source;sample:Sample}

export type Track = 'formal'|'exploration'|'not_final_checked'|'pending_fine_check'|'none'
export type Check = 'pending_fine_check'|'passed_formal'|'passed_exploration'|'flipped'|'fine_failed_physical'|
  'fine_missing_or_corrupt'|'not_run'|'recomputed'
export type Live = {index:number;xy:XY|null;feasible:boolean|null;front:boolean}
export type Progress = {
  stage_zh:string;percent:number|null;n_evaluated:number|null;design_budget:number|null;n_usable:number|null
  n_failed:number|null;n_pareto:number|null;elapsed_s:number|null;eta_s:number|null;report_rev:number|null
  last_sample_age_ms:number|null;conditions_total:number
  conditions_visible:{condition_id:string;status_zh:string;stage_zh:string}[];axes:[Axis,Axis]|null;points:Live[]
}
export type Snap = {
  job:JobKey;kind:Kind;study_id:string|null;attempt_id:string|null;revision:number|null;state:State;settled:boolean
  seq:number;last_seq:number;actions:Action[];pause_requested:boolean;cancel_requested:boolean;cpu_limit:number|null
  effective_threads:number|null;progress:Progress|null;warnings_zh:string[];error:Err|null;result:Result|null
}
export type Result = {type:'record';item:Tiny}|{type:'seed';value:Seed}|{type:'load';value:Load}
  | {type:'preview';value:Preview}|{type:'export';value:Receipt}
export type Seed = HX & {
  base_revision:number;base_sha256:string;topology:Topology;hot_fluid:Fluid;cold_fluid:Fluid
  T_in_hot_K:number;P_in_hot_Pa:number;mdot_hot_kg_s:number|null
  T_in_cold_K:number;P_in_cold_Pa:number;mdot_cold_kg_s:number|null
  k_s_W_mK:number;arrangement:Arrangement|null;port_template:Template|null;warnings_zh:string[]
}
export type Mark = {
  feasible:boolean|null;coarse_front:boolean;formal_front:boolean;verified_front:boolean;recommended:boolean
  formal_eligible:boolean|null;exploration_eligible:boolean|null;check:Check|null
}
export type LayerMark = {
  feasible:boolean|null;formal_eligible:boolean|null;exploration_eligible:boolean|null;front:boolean;formal_front:boolean;exploration_front:boolean
}
export type Dot = {key:Key;raw:XY|null;rounded:XY|null;fine:XY|null;mark:Mark;layers:Record<'raw'|'rounded'|'fine',LayerMark|null>}
export type Rank = {
  volume:number|null;mass:number|null;dp_hot:number|null;dp_cold:number|null
  best:boolean;tags:('min-V'|'min-wt'|'min-dP')[]
}
export type Row = {
  calibration?:{condition_id:string;grid:Pick['grid'];variant:Pick['variant'];calibration_evidence:Overall|null;exploration_eligible:boolean|null}[]
  key:Key;label_zh:string;status:'completed'|'failed'|'rejected'|'partial';topology:Topology
  domain_mm:Vec|null;L_mm:number|null;t_mm:number|null;volume_m3:number|null;mass_kg:number|null
  dp_hot_frac:number|null;dp_cold_frac:number|null;rank:Rank|null;mark:Mark;reason_zh:string|null
}
export type View = Policy & {
  smoothness?:Smoothness;proposal_policy?:string
  item:Tiny;attempt_id:string;ref:Ref|null;projection_ref:Ref;attempt_state:State;can_resume:boolean;partial:boolean
  input:Quick|Param|Continuous|null;conditions:string[];search:Search|null;recommendation_revision:number|null
  track:Track|null;coverage:'none'|'partial'|'complete'|null;verified_scope:'checked_subset_only'|null
  counts:{total:number;usable:number;feasible:number|null;failed:number;front:number;checked:number}
  axes:[Axis,Axis]|null;points:Dot[];front_order:number[];verified_order:number[];rows:Page<Row>
  attempts:{attempt_id:string;kind:Kind;state:State;updated_utc:string}[];warnings_zh:string[]
}
export type Metric = {
  key:string;label_zh:string;value:number|null;unit:string;limit:number|null;residual:number|null;reason_zh:string|null
}
export type Evidence = {
  calibration_evidence?:Calibration|null;exploration_eligible?:boolean|null
  condition_id:string;grid:Pick['grid'];variant:Pick['variant'];shape:Grid|null;case_id:string|null
  result_id:string|null;eligible:boolean|null;metrics:Metric[];reasons_zh:string[]
}
export type Choice = {pick:Pick;load:Availability;export:Availability}
export type Detail = Policy & {
  smoothness_checks?:{L?:GradientCheck;t?:GradientCheck}
  row:Row;params:Metric[];rounded_params:Metric[];metrics:Evidence[];choices:Choice[];verify:Availability
  flip_reasons_zh:string[];rounding_applied:boolean|null;low_re_share:[number|null,number|null];warnings_zh:string[]
}
export type Origin = {kind:'study';label:string;pick:Pick;config_sha256:string}
export type Load = {
  base_revision:number;source:Origin;shape:Grid;domain_mm:Vec;topology:Topology
  ports:Port[];L_range_mm:Range;t_range_mm:Range;warnings_zh:string[]
} & ({mode:'editable';config:Case}|{mode:'locked';study_token:string;expires_utc:string;result_id:string|null;geometry_only:true})
export type Port = {
  side:'A'|'B';role:'inlet'|'outlet';face:'x_min'|'x_max'|'y_min'|'y_max'|'z_min'|'z_max'
  flow:Vec;center_mm:Vec;ranges_mm:[Range,Range,Range];full_face:boolean
}
export type Stamp = {
  source:Source;config_sha256:string;source_sha256:string;result_sha256:string|null;metrics_sha256:string|null
  case_id:string|null;result_id:string|null;integrity:'result_verified'|'screening_verified'
  converged:boolean|null;check:Check|null;track:Track|null;warnings_zh:string[]
}
export type Quality={
  state:string;core:string;coverage:string;boundary:string;manifold_seal:string;port_scope:string;export_allowed:boolean
  warnings:string[];failures:string[];unresolved:string[];checked_counts?:Grid
  wall?:{state:string;min_normal_mm?:number;min_clearance_mm?:number;min_required_mm?:number;certified?:boolean
    reach_lower_mm?:number;worst_xyz_mm?:Vec;min_normal_xyz_mm?:Vec;clearance_lower_mm?:number;reason_zh?:string}
  distortion?:{checks?:Record<string,{state:string;observed:unknown;limit:unknown;reason_zh:string;worst_xyz_mm:Vec}>}
  components?:Record<string,Record<string,{count:number;internal:number;boundary_fragments:number;mixed_roots:number}>>
  ports?:{side:string;role:string;face:string;connected_mm2:number;opposite_mm2:number;own_mm2:number}[]
  refinement?:{direction:string;passed:boolean;max_phase_rad:number;relative_J:number;relative_t:number}
}
export type Implicit={requested:boolean;eligible:boolean;required_counts:(number|string)[]|null;required_points:number|string|null
  over_limit:boolean;allowed_step_mm:number|null;actual_step_mm:Vec|null;reasons_zh:string[];qc?:{state?:string;reason_zh?:string}|null}
export type Preview = {
  export_allowed:boolean;warning_sha256:string|null;reason_zh?:string;ordered_names:string[];qc:Quality;implicit:Implicit
  phase_plan_sha256:string;source_dimension:2|3;control_dimension:2|3;geometry_dimension:3
  preview_token:string|null;plan_sha256:string;expires_utc:string;stamp:Stamp;dimension:2|3
  sample:Sample;topology:Topology;domain_mm:Vec;origin_mm:[0,0,0];ranges_mm:[Range,Range,Range]
  depth_source:'archive'|'user_extrusion';point_count:number;control_count:number;estimated_bytes:number
  envelope_volume_mm3:number;L_range_mm:Range;t_range_mm:Range;port_count:number;ports:Port[]
  checks:Record<'source'|'domain'|'coordinates'|'fields'|'ports'|'geometry',boolean>;warnings_zh:string[]
}
export type File = {name:string;bytes:number;sha256:string}
export type Receipt = {
  format?:string|null;include_implicit?:boolean|null;warning_sha256?:string|null
  request_id:string;folder_label:string;plan_sha256:string;provenance_sha256:string;files:File[]
  reveal_token:string|null;warnings_zh:string[]
}

export type Request = {op:'caps'}|{op:'list';limit:number;cursor:string|null}
  | {op:'open';study_id:string;revision:number;attempt_id:string|null;limit:number;cursor:string|null}
  | {op:'detail';key:Key}|{op:'submit';request_id:string;task:Task}
  | {op:'lookup';request_id:string}|{op:'status';job:JobKey}|{op:'control';job:JobKey;action:Action}
export type Save = {confirmed_warning_sha256?:string;preview_token:string;plan_sha256:string;request_id:string}
export type Responses = {caps:Caps;list:Page<Tiny>;open:View;detail:Detail;submit:Snap;lookup:Snap|null;status:Snap;control:Snap}
