import type {Case} from '../data'
import type {Form} from './SetupInspector'

export function fields(c: Case) {
  return {
    tpms: c.geometry.tpms, cell: c.geometry.L_cell_mm, wall: c.geometry.t_wall_mm,
    nx: c.solver.Nx, ny: c.solver.Ny, nz: c.solver.Nz,
    ta: c.fluid_A.T_in_K, tb: c.fluid_B.T_in_K,
    ua: c.fluid_A.mass_flow_kg_s ?? c.fluid_A.u_mps, ub: c.fluid_B.mass_flow_kg_s ?? c.fluid_B.u_mps,
  }
}

// Patch only edited properties. Never use compact display values as input.
export function candidate({config,raw}: {config:Case;raw:Form}) {
  const c=structuredClone(config)
  for (const [key,value] of Object.entries(raw)) {
    const text=value.trim()
    if (key==='tpms' && (text==='Gyroid'||text==='Diamond')) {c.geometry.tpms=text;continue}
    if (/^\+?\d+$/.test(text) && !Number.isSafeInteger(Number(text))) throw Error('整数超出安全范围。')
    const n=Number(text)
    if (!Number.isFinite(n)||n<=0) throw Error('请输入有效的正数。')
    if (key==='nx'||key==='ny'||key==='nz') {
      if (!Number.isSafeInteger(n)||key==='nz'&&n<2) throw Error('网格数量须为正整数，三维 Nz 至少为 2。')
      c.solver[key==='nx'?'Nx':key==='ny'?'Ny':'Nz']=n
    } else if (key==='cell') c.geometry.L_cell_mm=n
    else if (key==='wall') c.geometry.t_wall_mm=n
    else {
      const side=key.endsWith('a')?c.fluid_A:c.fluid_B
      if (key==='ta'||key==='tb') side.T_in_K=n
      else if (key==='ua'||key==='ub') {
        if (side.mass_flow_kg_s===null) side.u_mps=n
        else side.mass_flow_kg_s=n
      } else throw Error('未知输入项')
    }
  }
  return c
}
