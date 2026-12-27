from __future__ import annotations

from dataclasses import dataclass

METRIC_KINDS = {
    'Q_A': 'Q', 'Q_B': 'Q', 'Q_cold': 'Q',
    'Q_richardson_A': 'Q', 'Q_richardson_B': 'Q',
    'dP_A': 'dP', 'dP_B': 'dP', 'T_out_A': 'T_out', 'T_out_B': 'T_out',
    'P_out_A': 'P_out', 'P_out_B': 'P_out',
    'mass_flow_A': 'mass_flow', 'mass_flow_B': 'mass_flow',
    'mass_imbalance_rel_A': 'mass_imbalance_rel',
    'mass_imbalance_rel_B': 'mass_imbalance_rel',
    'h_v_A': 'h_v', 'h_v_B': 'h_v',
    'h_A_A': 'h_A', 'h_A_B': 'h_A',
    'Nu_A': 'Nu', 'Nu_B': 'Nu',
    'Re_A': 'Re', 'Re_B': 'Re',
    'f_D_A': 'f_D', 'f_D_B': 'f_D',
    'f_F_A': 'f_F', 'f_F_B': 'f_F',
}
_CORE_UNITS = {
    'Q': ('W', 'W/m'), 'dP': ('Pa',), 'P_out': ('Pa',), 'T_out': ('K',), 'mass': ('kg', 'kg/m'),
    'mass_flow': ('kg/s', 'kg/(s m)', 'kg/(m s)'), 'mass_imbalance_rel': ('1',),
    'energy_imbalance_rel': ('1',),
    'LMTD': ('K',), 'UA': ('W/K', 'W/(m K)'), 'U': ('W/(m2 K)',),
    'effectiveness': ('1',), 'NTU': ('1',),
    'h_v': ('W/(m3 K)',), 'h_A': ('W/(m2 K)',),
    'Nu': ('1',), 'Re': ('1',), 'f_D': ('1',), 'f_F': ('1',),
}
H30_ENGINEERING_METRICS = (
    'LMTD', 'UA', 'U', 'effectiveness', 'NTU',
    'h_v_A', 'h_v_B', 'h_A_A', 'h_A_B',
    'Nu_A', 'Nu_B', 'Re_A', 'Re_B', 'f_D_A', 'f_D_B', 'f_F_A', 'f_F_B',
)

def full_metric_version(name: str) -> str:
    if name in ('dP_A', 'dP_B', 'P_out_A', 'P_out_B'):
        return 'pressure_face_v1'
    if name in ('Q', 'Q_A', 'Q_B', 'Q_richardson_A', 'Q_richardson_B',
                'T_out_A', 'T_out_B', 'mass_flow_A', 'mass_flow_B',
                'energy_imbalance_rel'):
        return 'native_boundary_v1'
    if name in H30_ENGINEERING_METRICS:
        return 'engineering_h30_v1'
    return 'three_module_v1'

@dataclass(frozen=True)
class MetricSpec:
    name: str
    unit: str
    definition_version: str = "three_module_v1"
    description: str = ""

    def __post_init__(self) -> None:
        expected = _CORE_UNITS.get(METRIC_KINDS.get(self.name, self.name))
        if not self.name or not self.unit or not self.definition_version:
            raise ValueError("MetricSpec requires name, unit and definition_version")
        if expected is not None and self.unit not in expected:
            raise ValueError(f"{self.name} must use {expected}, not {self.unit}")
