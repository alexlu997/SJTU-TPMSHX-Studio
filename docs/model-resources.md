# Model resources and calibration provenance

Single-source model parameters live in `src/tm1/model_configs/`:
- `model_parameters_v1.json`: TPMS geometry correlations, Nu coefficients, applicability envelopes, and solver defaults.
- `preparation_df_v1.json`: Darcy-Forchheimer resistance surrogate parameters and experimental `s_F` calibration factors.
- `desktop_hx_v1.json`: desktop `desktop_hx_v1` experimental calibration policy, campaign bindings, and evidence rules.
- `sco2_effective_nu.json`: supercritical CO₂ effective Nu closure parameters and validity windows.
- `co2_segment2_v1.json`: CO₂ segment-2 resistance and geometry model parameters.
- `shanghai_baseline.json`: reference Shanghai TPMS heat exchanger baseline definition.
- `diagnostic_codes_v1.json`: canonical diagnostic code registry (sync C++ headers via `engineering/scripts/generate_diagnostic_codes.py`).
- `src/tm1/physical_models/df_surrogate/_prebuilt/*.csv`: prebuilt surrogate lookup tables.

After editing JSON model parameters or diagnostic codes, regenerate C++ headers with:

```bash
python engineering/scripts/generate_native_model_coefficients.py
python -m engineering.scripts.generate_diagnostic_codes
```

## Calibration notes

- **Desktop `desktop_hx_v1` policy**: desktop runs (templates, workbench, AI harness, Quick Design, and BO studies) run under `desktop_hx_v1` with `CalibrationEvidence/v1` provenance and explicit extrapolation disclosure whenever no approved measurement campaign record covers the active operating point. Legacy `cfd_smooth` archives remain read-only on reload.
- **Air & Water**: Darcy-Forchheimer resistance supports both `cfd_smooth` and `experimental` modes; Gyroid air resistance uses the Shanghai experimental rig `s_F` calibration and water uses the fixed HX experimental calibration.
- **sCO₂ / CO₂**: real-gas properties come from CoolProp via `native/numerics/fluid_properties.cpp` (with cached EOS lookups in `_tm1_preparation` and P-T acceleration tables in `_tm1_solver`); sCO₂ effective Nu closures support selectable modes configured in `ComputeConfig.sco2_nu`.
- **TPMS topologies**: `Gyroid` and `Diamond`, including uniform, zoned, continuous graded `(L_cell, t)`, and asymmetric offset porosity (`delta_levelset`).
