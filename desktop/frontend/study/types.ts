import type {Evidence as Calibration,Overall} from '../calibration'
import type {Case, Topology, fluidNames} from '../data'

export type Code = 'nonsmooth'|'adjoint_unsupported'|'research_ack_required'|'handoff_disabled'|'invalid'|'unsupported'|'missing_dependency'|'busy'|'closing'|'stale_generation'|
  'stale_revision'|'stale_source'|'request_conflict'|'action_unsupported'|'not_found'|'not_ready'|
  'build_changed'|'capacity'|'evidence_invalid'|'point_limit'|'depth_required'|'path_denied'|
  'destination_exists'|'disk_full'|'io'|'publish_unknown'|'internal'
  |'engine_untrusted'|'engine_unavailable'|'template_missing'|'template_mismatch'|'schema_mismatch'
  |'credential_required'|'untrusted_transport'|'remote_unreachable'|'submit_unknown'|'cancel_unknown'
  |'cancelled'|'save_cancelled'|'download_pending'|'build_timeout'|'output_invalid'|'volume_failed'|'probe_failed'|'delivery_unverified'
export type ProbeMetric='xyz'|'phase'|'gradient'|'surface'|'foot_points'|'diagnostics'|'schema'
export type VolumeCondition='count'|'shape'|'outer_box'|'closure'|'ordering'|'non_positive'
export type AuditDetails=({metric:ProbeMetric;row_index?:number}|{condition:VolumeCondition;expected_count?:number;actual_count?:number})&
  {observed?:number;limit?:number}
export type StagingHint='unverified'|'none'|`.tm1-${string}`
export type Err = {code:Code; message_zh:string; field:string|null; retryable:boolean; current_revision:number|null
  nonsmooth?:{stage:'geometry'|'flow'|'thermal'|'enthalpy'|'replay';branch:string;branch_policy:'reject'|'one_sided'
    side?:'A'|'B';active_margin?:number;flux_kg_s?:number;roundoff_kg_s?:number;axis?:'L'|'t';coefficient?:'K'|'cF'|'air'
    node_distance_mm?:number;affected_cells?:number;left_derivative?:number;right_derivative?:number;jump?:number}
  details?:AuditDetails;recovery_code?:Code;staging?:StagingHint}
export type Reply<T> = {v:1;ok:true;data:T}|{v:1;ok:false;error:Err}
export type Family = 'quick'|'parametric'|'continuous'|'adjoint'
export type Mode = 'pareto_q_dp'|'min_mass'|'min_volume'
export type Action = 'pause'|'cancel'
export type Kind = Task['kind']|'export'|'ntop_check'|'ntop_build'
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
  study_id:string;family:Family;mode:Mode|'adjoint_q_dp'|null;revision:number;updated_utc:string;state:State
  head:Ref|null;last_attempt_id:string;label_zh:string;integrity:'unchecked'|'valid'|'invalid';diagnostic_zh?:string
}
export type Page<T> = {items:T[];next_cursor:string|null}
export type Availability = {enabled:boolean;reason_zh:string|null}
export type Caps = {
  contract:'tm1.desktop-study/1';owner:Owner;active:JobKey|null
  adjoint?:AdjointCaps;ntop_build_v1?:NtopCaps
  features:Record<'quick'|'quick_verify'|'parametric'|'continuous'|'bo'|'sobol'|'fine'|'continuous_fine'|'ntop'|'phase_v2'|'phase_qc'|'study_mesh'|'study_fields'|'implicit'|'desktop_hx_v1'|'spline_gradient_v1'|'full_3d',Availability>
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
export type AdjointSettings = {
  initial_mm:Range;min_wall_mm:number;filter_radius_m:Range;smooth_weight:number;penalty:number
  pressure_factor:Range;steps:number;max_evaluations:number;branch_policy:'reject'|'one_sided';qc:'on_demand'|'after_solve'
}
type AdjointInputs={
  field_spec:FieldSpec&{n_ctrl_z:number;symmetric_y:false;spline_order:1}
  smoothness:Smoothness;adjoint:AdjointSettings
}
export type Adjoint=AdjointInputs&{kind:'adjoint';base:Base;topology:Topology}
export type AdjointCaps=Availability&{
  interface_version:number|null;fluids:Fluid[];energy_models:string[];preconditioners:string[];dimensions:number[]
  topologies:Topology[];inlet_modes:('mass'|'velocity')[]
  limits:Record<'max_cells'|'max_flow_dof_per_side'|'max_total_dof'|'memory_bytes'|
    'control_axis'|'decision_dim'|'adjoint_max_cells'|'adjoint_max_flow_dof_per_side'|'adjoint_max_total_dof'|
    'adjoint_max_steps'|'adjoint_max_evaluations'|'adjoint_trace_page_limit',number>
  default_settings:AdjointInputs&{grid:Grid;inlet_mode:'mass'|'velocity'}
  trace:boolean;readonly_design:boolean;certification:boolean;research_handoff:boolean;phase_v2:boolean
}
export type AdjointStates={
  recompute:'pending'|'running'|'passed'|'failed'
  comparison:'improved'|'no_gain'|'constraint_failed'|'unavailable'
  physical:'passed'|'failed'|'unverified';design:'eligible'|'rejected'|'unverified'
  qc:'not_run'|'pass'|'warn'|'fail'|'unresolved'
  handoff:'disabled'|'ready'|'research_only'|'pending'|'published'|'unknown'
}
export type Role='baseline'|'candidate'
export type DesignGate={status:AdjointStates['design'];eligible:boolean;reasons:string[]}
type Sides={A:number;B:number}
export type Certification={
  states:AdjointStates;design:DesignGate;watermark:'research_unqualified'|null
  comparison:{status:AdjointStates['comparison'];improvement_W?:number;limits_Pa?:Record<string,number>
    margin_Pa?:Record<string,number>;difference?:Record<string,number>;relative?:Record<string,number|null>
    inlet_mass_change_kg_s?:Sides;pressure_factor?:Range}
  handoff_if_qc_passes:'disabled'|'research_only'|'ready';calibration_verified:boolean
  physical:Record<Role,{passed?:boolean;status?:string;reasons?:string[]}>;design_by_role:Record<Role,Partial<DesignGate>>
  calibration:Record<Role,Partial<Overall>>;evidence_sha256:Record<Role,string|null>;qc_sha256?:string
}
export type AdjointStage='preparing'|'primal'|'replay'|'adjoint'|'line_search'|'checkpoint'|'official_baseline'|'official_candidate'|'qc'|'sealing'
type Budget={accepted_steps:number;max_steps:number;evaluations:number;max_evaluations:number}
export type AdjointProgress=Budget&{
  phase?:never;job:JobKey;attempt_id:string;seq:number;stage:AdjointStage;stage_zh:string;message_zh:string
  last_committed_seq:number;supported_actions:Action[];elapsed_ms:number;restart_count:number;curvature_reset:boolean;percent:number|null
}
export type TraceRow={
  seq:number;step:number;evaluation:number;source:'geometry_surrogate_v1';elapsed_ms:number
  control_sha256:string;sampled_sha256:string;Q_adv_A_W:number;Q_adv_B_W:number;dP_A_Pa:number;dP_B_Pa:number
  T_out_A_K:number;T_out_B_K:number;metrics:Record<string,number>;merit:number;heat_objective:number
  feasible:boolean;pressure_residuals:Range;penalties:{smooth:number;pressure:number};max_grad_L:number;max_grad_t:number
  df_side:'right'|null;df_patches:{L_mm:Range;t_mm:Range;cells:number}[];node_distance_mm:Range;df_crossings:number;snap_changes:number
  backtracks:number;replay_defect:number;linear_residual:number;iterations_by_rhs:Record<string,number>
  active_fingerprint:string;branch_fingerprint:string
}
export type TracePage={attempt_id:string;watermark:number;last_committed_seq:number;rows:TraceRow[];has_more:boolean}
export type TraceSource={job:JobKey;ref?:never}|{ref:Ref;job?:never}
export type DesignTicket={
  study_token:string;pick:Pick;config_sha256:string;result_id:string;expires_utc:string
  read_capabilities:Record<'export_field_block'|'export_field_group'|'cached_quality'|'export_study_mesh',boolean>
}
export type StudyReference = {kind:'study';pick:Pick;config_sha256:string}&(
  {result_id:null;result_sha256:null;metrics_sha256:null}|{result_id:string;result_sha256:string;metrics_sha256:string})
export type Pick = {
  key:Key;condition_id:string;grid:'screening'|'coarse'|'fine';variant:'screening'|'raw'|'rounded'|'field'|'verified'
}
export type RunRef = {kind:'run';job_id:string;row_version:number;result_id:string}
export type Source = RunRef|{kind:'candidate';pick:Pick}
export type Sample = {route:'phase_v2';counts:Grid;sampling:'boundaries';extrusion_depth_mm?:number;implicit_counts?:Grid;min_wall_mm?:number}
export type Task = {kind:'seed';base:Base}|Quick|Param|Continuous|Adjoint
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
  phase?:never
  stage_zh:string;percent:number|null;n_evaluated:number|null;design_budget:number|null;n_usable:number|null
  n_failed:number|null;n_pareto:number|null;elapsed_s:number|null;eta_s:number|null;report_rev:number|null
  last_sample_age_ms:number|null;conditions_total:number
  conditions_visible:{condition_id:string;status_zh:string;stage_zh:string}[];axes:[Axis,Axis]|null;points:Live[]
}
export type Snap = {
  job:JobKey;kind:Kind;study_id:string|null;attempt_id:string|null;revision:number|null;state:State;settled:boolean
  seq:number;last_seq:number;actions:Action[];pause_requested:boolean;cancel_requested:boolean;cpu_limit:number|null
  effective_threads:number|null;progress:Progress|AdjointProgress|{phase:NtopPhase;stage_zh?:never;percent?:never}|null
  original_request_id?:string;warnings_zh:string[];error:Err|null;result:Result|null
}
export type Result = {type:'record';item:Tiny}|{type:'seed';value:Seed}|{type:'load';value:Load}
  | {type:'preview';value:Preview}|{type:'export';value:Receipt}
  | {type:'ntop_check';value:NtopCheckResult}|{type:'ntop_build';value:NtopBuildReceipt}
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
  role?:Role;source?:'official';source_step?:number;states?:AdjointStates;config_sha256?:string
  control_sha256?:string;sampled_sha256?:string;result_id?:string
  calibration?:{condition_id:string;grid:Pick['grid'];variant:Pick['variant'];calibration_evidence:Overall|null;exploration_eligible:boolean|null}[]
  key:Key;label_zh:string;status:'completed'|'failed'|'rejected'|'partial';topology:Topology
  domain_mm:Vec|null;L_mm:number|null;t_mm:number|null;volume_m3:number|null;mass_kg:number|null
  dp_hot_frac:number|null;dp_cold_frac:number|null;rank:Rank|null;mark:Mark;reason_zh:string|null
}
export type View = Policy & {
  format?:'optimization_adjoint_v1';mode?:'adjoint_q_dp';certification?:Certification;budget?:Budget&{used_budget:number}
  termination?:string;reason?:string|null;restart_count?:number;curvature_reset?:boolean;selected_index?:1|null
  last_committed_seq?:number;trace_sha256?:string
  smoothness?:Smoothness;proposal_policy?:string
  item:Tiny;attempt_id:string;ref:Ref|null;projection_ref:Ref;attempt_state:State;can_resume:boolean;partial:boolean
  input:Quick|Param|Continuous|Adjoint|null;conditions:string[];search:Search|null;recommendation_revision:number|null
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
export type Choice = {pick:Pick;read?:Availability;handoff?:AdjointStates['handoff'];load:Availability;export:Availability}
export type Detail = Policy & {
  certification?:Certification;inlet_mass_kg_s?:Sides;inlet_velocity_m_s?:Sides
  qualification?:{convergence:{passed:boolean};physical:Certification['physical'][Role];design:DesignGate}
  quality?:{qc:Quality;sample:Sample;qc_sha256:string;row_sha256:string;phase_plan_sha256:string;plan_sha256:string|null
    counts:Grid;domain_mm:Vec;depth_source:'archive';ports:Port[]}|null
  smoothness_checks?:{L?:GradientCheck;t?:GradientCheck}
  row:Row;params:Metric[];rounded_params:Metric[];metrics:Evidence[];choices:Choice[];verify:Availability
  flip_reasons_zh:string[];rounding_applied:boolean|null;low_re_share:[number|null,number|null];warnings_zh:string[]
}
export type Origin = {kind:'study';label:string;pick:Pick;config_sha256:string}
export type Load = {
  base_revision:number;source:Origin;shape:Grid;domain_mm:Vec;topology:Topology
  ports:Port[];L_range_mm:Range;t_range_mm:Range;warnings_zh:string[]
} & ({mode:'editable';config:Case}|{mode:'locked';study_token:string;expires_utc:string;result_id:string|null;geometry_only:true
    thermal?:{inletsK:[number,number];converged:boolean;result_sha256:string;metrics_sha256:string}})
export type Port = {
  side:'A'|'B';role:'inlet'|'outlet';face:'x_min'|'x_max'|'y_min'|'y_max'|'z_min'|'z_max'
  flow:Vec;center_mm:Vec;ranges_mm:[Range,Range,Range];full_face:boolean
}
export type Stamp = {
  role?:Role;source_step?:number
  source:Source;config_sha256:string;source_sha256:string;result_sha256:string|null;metrics_sha256:string|null
  case_id:string|null;result_id:string|null;integrity:'result_verified'|'screening_verified'
  converged:boolean|null;check:Check|null;track:Track|null;warnings_zh:string[]
}
type Material='A'|'B'|'S'
type Tube={
  method:'global_h2'|'local_h2';min_margin_lower_mm:number;global_reach_lower_mm:number;nonpositive_count:number
}
type ContinuousTopology={
  scope:'full_box_continuous_v1';certified:boolean;boxes_evaluated:number;volume_boxes?:number;max_depth:number
  leaf_counts:Record<string,number>;represented_leaves?:number;components_continuous:Partial<Record<Material,number>>
  unresolved_boxes:number;reason:string|null;code?:string;failures?:string[]
  regions?:{phase:Material;face_mask:number;face:Port['face']|null;face_radius_lower_mm:number}[]
  openings?:{port_index:number;side:string;root:number;xyz_mm:Vec;radius_lower_mm:number}[]
}
type FragmentAudit={
  halo_schedule:number[];failures:string[];reason?:string
  records:{phase:Material;first:number;outcome:'rejoined_main'|'clipped'|'split_clipped'|'unresolved'
    reason:string;roots?:number[];attempts:{halo:number;scale:number;physical_mask:number;escape_mask:number}[]
    face_witness?:{root:number;face:Port['face'];radius_lower_mm:number}[]}[]
}
export type Quality={
  state:string;core:string;coverage:string;boundary:string;manifold_seal:string;port_scope:string;export_allowed:boolean
  warnings:string[];failures:string[];unresolved:string[];checked_counts?:Grid
  wall?:{state:string;min_normal_mm?:number;min_clearance_mm?:number;min_required_mm?:number;certified?:boolean
    reach_lower_mm?:number;worst_xyz_mm?:Vec;min_normal_xyz_mm?:Vec;clearance_pair_mm?:[Vec,Vec]|null;clearance_lower_mm?:number|null;reason_zh?:string;tube?:Tube}
  fragment_audit?:FragmentAudit;continuous_topology?:ContinuousTopology
  distortion?:{checks?:Record<string,{state:string;observed:unknown;limit:unknown;reason_zh:string;worst_xyz_mm:Vec}>}
  components?:Record<string,Record<string,{count:number;internal:number;boundary_fragments:number;mixed_roots:number;fragments?:{first:number;first_xyz_mm?:Vec;bbox_mm?:[Vec,Vec]}[]}>>
  ports?:{side:string;role:string;face:string;connected_mm2:number;opposite_mm2:number;own_mm2:number}[]
  refinement?:{direction:string;passed:boolean;max_phase_rad:number;relative_J:number;relative_t:number}
}
export type Implicit={requested:boolean;eligible:boolean;required_counts:(number|string)[]|null;required_points:number|string|null
  over_limit:boolean;allowed_step_mm:number|null;actual_step_mm:Vec|null;reasons_zh:string[];qc?:{state?:string;reason_zh?:string}|null}
type HandoffEvidence={states?:AdjointStates;design?:DesignGate;watermark?:'research_unqualified'|null;disclaimer_zh?:string}
export type Preview = HandoffEvidence & {
  route?:'phase_v2';certification?:Certification;research_acknowledgment_sha256?:string
  export_allowed:boolean;warning_sha256:string|null;reason_zh?:string;ordered_names:string[];qc:Quality;implicit:Implicit
  phase_plan_sha256:string;source_dimension:2|3;control_dimension:2|3;geometry_dimension:3
  preview_token:string|null;plan_sha256:string;expires_utc:string;stamp:Stamp;dimension:2|3
  sample:Sample;topology:Topology;domain_mm:Vec;origin_mm:[0,0,0];ranges_mm:[Range,Range,Range]
  depth_source:'archive'|'user_extrusion';point_count:number;control_count:number;estimated_bytes:number
  envelope_volume_mm3:number;L_range_mm:Range;t_range_mm:Range;port_count:number;ports:Port[]
  checks:Record<'source'|'domain'|'coordinates'|'fields'|'ports'|'geometry',boolean>;warnings_zh:string[]
}
export type File = {name:string;bytes:number;sha256:string}
export type Receipt = HandoffEvidence & {
  format?:string|null;include_implicit?:boolean|null;warning_sha256?:string|null
  request_id:string;folder_label:string;plan_sha256:string;provenance_sha256:string;files:File[]
  reveal_token:string|null;warnings_zh:string[]
}

export type Request = {op:'caps'}|{op:'list';limit:number;cursor:string|null}
  | {op:'open';study_id:string;revision:number;attempt_id:string|null;limit:number;cursor:string|null}
  | ({op:'trace';after_seq:number;limit:number}&TraceSource)|{op:'open_design';pick:Pick}
  | {op:'detail';key:Key}|{op:'submit';request_id:string;task:Task}
  | {op:'lookup';request_id:string}|{op:'status';job:JobKey}|{op:'control';job:JobKey;action:Action}
export type Save = {confirmed_warning_sha256?:string;preview_token:string;plan_sha256:string;request_id:string}
export type ResearchSave=Save&{route:'phase_v2';research_handoff:true;research_acknowledgment_sha256:string}
export type NtopMode='local'|'remote'
export type NtopTarget={stage:'phase_ntop'}|{stage:'shell_ntop';t_shell_mm:number}
export type NtopCaps={
  modes:NtopMode[];stages:NtopTarget['stage'][];policy_sha256:string;check_ttl_s:number
  limits:Record<'bundle_bytes'|'model_bytes'|'evidence_bytes'|'total_bytes'|'output_json_bytes'|'upload_bytes'|'timeout_s',number>
  pending:boolean;pending_request_ids:string[]
}
export type NtopPhase='checking'|'revalidating'|'packing'|'uploading'|'queued'|'modeling'|'downloading'|'auditing'|'publishing'|'reconciling'
export type NtopProfile={mode:NtopMode;profile_id:string;label:string;configured:boolean;credential_present:boolean;revision:number}
export type NtopConfigure={mode:NtopMode;action:'inspect'|'forget'|'choose_exe'|'choose_templates'|'set_endpoint'|'credential';profile_id?:string}
export type NtopCheck={
  request_id:string;preview_token:string;plan_sha256:string;profile_id:string;mode:NtopMode;target:NtopTarget
}
export type NtopBuild=NtopCheck & {check_id:string;execution_sha256:string;confirmed_warning_sha256?:string;confirmed_transfer_sha256?:string}
export type NtopRecover={request_id:string;action:'inspect'|'fetch'|'cancel'|'reconcile'}
export type NtopRecoverView={
  request_id:string;profile_id:string;job:JobKey;mode:NtopMode;pending:boolean;state:State;code:Code|null
  staging?:StagingHint
}
export type NtopCheckResult={
  check_id:string;expires_utc:string;mode:NtopMode;stage:NtopTarget['stage'];target:NtopTarget;topology:Topology
  engine_version:string;template:string;template_sha256:string;schema_sha256:string;execution_sha256:string
  policy_sha256:string;template_verified:true;schema_verified:true;transfer_sha256?:string;plan_K:number;template_K:number
}
export type NtopBuildReceipt=NtopTarget & {
  format:'tm1.ntop-build/1';request_id:string;mode:NtopMode;topology:Topology;engine_version:string;template_sha256:string
  plan_sha256:string;execution_sha256:string;tree_sha256:string;receipt_sha256:string;provenance_sha256:string
  bundle_count:14|15;model_bytes:number;folder_label:string;reveal_token:string|null;warnings_zh:string[]
  volumes_mm3:number[];closure_rel:number
  probes:{count:number;passed:true;diagnostics:boolean;foot_points:boolean
    max_xyz_mm:number;max_phase_rad:number;max_grad_rel:number;max_surface_frac:number
    max_error_rows:Record<'xyz'|'gradient'|'phase'|'surface',number>}
}
export type Responses = {caps:Caps;list:Page<Tiny>;open:View;detail:Detail;trace:TracePage;open_design:DesignTicket;submit:Snap;lookup:Snap|null;status:Snap;control:Snap}
