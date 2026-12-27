"""Share design defaults without loading the sizing and search algorithms."""

from tm1.model_configs.df_domain import TRAIN_L_NODES, TRAIN_T_NODES
from tm1.model_configs.model_parameters import load_model_parameters, load_quick_design_parameters

DEFAULT_ARRANGEMENT, DEFAULT_PROP_MODEL = 'cross', 'mean'
NODES = {"topo": ["Diamond", "Gyroid"], "l": list(TRAIN_L_NODES), "t": list(TRAIN_T_NODES)}
_MODEL_PARAMETERS = load_model_parameters()
_DESKTOP_QUICK_FLUIDS = ('air', 'water', 'sco2', 'co2')
_QUICK_FLUIDS = tuple(n for n in ('air', 'water', 'sco2') if f'{n}_re_range' in _MODEL_PARAMETERS['nu'])
_QUICK_PARAMETERS = load_quick_design_parameters()
K_STEEL = _QUICK_PARAMETERS['k_s']
RHO_S = 7900.0
