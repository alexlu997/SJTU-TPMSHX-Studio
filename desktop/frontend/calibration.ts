export type Reason = {
  code:string; target:string; side:string; observed:unknown; reference:unknown
  unit:string; count:number; sample_index:unknown
}
export type Overall = {status:string; reasons:Reason[]; evidence_sha256:string}
export type EvidenceSide = {
  fluid:string; source_fluid:string; role:string; topology:string; resolved_u_mps:number
  measured_match:boolean; campaign_record_id:string|null; reasons:Reason[]
  calibration_u_mps:number[]|null; runtime_u_mps:number[]|null; application_u_mps:number[]|null
  window_match:Record<string,boolean|null>
  drag:{mode:string;campaign:string;scope:string;transfer_law:string;sK:number;sF_or_range:number|number[]}
  thermal:{base_model:string;mode:string;alpha_applied:boolean;alpha:unknown;parameter_version:string|null}
}
export const stages={prepared:'预检预测',screening:'方案筛选',solved:'求解终态'}
export type Evidence={
  version:'CalibrationEvidence/v1';stage:keyof typeof stages;policy_id:string;formula_version:string
  resources_sha256:string;overall:Overall;sides:Record<'A'|'B',EvidenceSide>
}
export type Physics={physics_label?:string;read_only?:boolean;calibration_evidence?:Evidence|null;physics_note?:string}
export type LegacyCO2 = {sides:string[];verified:boolean;application_version?:string;scale_K?:number;scale_F?:number;
  pressure_multiplier?:number;nu_multiplier?:number;nu_floor_multiplier?:number}
export const reasons:Record<string,string>={
  velocity:'入口速度超出标定窗',geometry:'胞元尺寸或壁厚偏离标定样件',specimen_clamp:'样件趋势取边界值',
  size:'芯体尺寸不同',asymmetry:'非零等值面偏置',continuous_field:'连续控制场',fluid_transfer:'借用其他工质标定',
  fluid_pair:'工质配对不同',side_role:'侧别或冷热角色不同',port:'端口布置不同',topology_transfer:'跨拓扑迁移',
  dimension:'求解维度不同',grid:'网格不同',solver_settings:'求解设置不同',measurement_unverified:'实测组合未核实',
  nu_re:'努塞尔数关联式的雷诺数超出范围',nu_pr:'努塞尔数关联式的普朗特数超出范围'
}
export const APPROVED_MEASURED_INDEX = false
export const LEGACY_CO2_NOTE = '含普通 CO₂。历史光滑口径可能含固定修正，请在历史详情核对原档倍率。'
export function summaryLabel(o?:Overall|null){
  if(o?.status==='extrapolated')
    return o.reasons.some(r=>r.code==='measurement_unverified')?'实验标定外推（实测组合未核实）':'实验标定外推'
  return '实验口径未核实'
}
export function calibrationLabel({calibration_evidence:e,physics_label,read_only}:Physics){
  if(e===null&&read_only)
    return physics_label==='历史原口径 · cfd_smooth'?physics_label:'历史只读归档（口径未核实）'
  if(!e||e.version!=='CalibrationEvidence/v1'||!Object.hasOwn(stages,e.stage))return '实验口径未核实'
  if(e.overall.status==='measured'){
    if(!APPROVED_MEASURED_INDEX)return '实验口径未核实'
    return e.overall.reasons?.length===0&&[e.sides?.A,e.sides?.B].every(s=>
      s?.measured_match===true&&typeof s.campaign_record_id==='string'&&s.campaign_record_id.trim()&&s.reasons?.length===0)
      ?'原实测标定内':'实验口径未核实'
  }
  return summaryLabel(e.overall)
}
export const qualificationText=(v?:boolean|null)=>v===true?'通过':v===false?'未通过':'未核实'
