#pragma once

#include "tpmshx/engineering_evidence.hpp"
#include "tpmshx/enthalpy_eos.hpp"
#include "tpmshx/fluid_properties.hpp"

#include <cmath>

namespace tpmshx::detail {

// Populate mean-state reference properties and thermodynamic max enthalpy span
// using the solver's own PropertyEvaluator and EnthalpyEOS.
inline void fill_engineering_thermodynamics(
    EngineeringSideEvidence& ev,
    Fluid fluid,
    double nominal_inlet_pressure,
    bool has_opposite,
    double opposite_inlet_temperature,
    PropertyEvaluator& evaluator,
    EnthalpyEOS& eos) {
    ev.ref_temperature = 0.5 * (ev.inlet_temperature + ev.outlet_temperature);
    ev.ref_pressure = 0.5 * (ev.inlet_pressure + ev.outlet_pressure);
    if (std::isfinite(ev.ref_temperature) && ev.ref_temperature > 0.
        && std::isfinite(ev.ref_pressure) && ev.ref_pressure > 0.) {
        try {
            if (fluid == Fluid::water) evaluator.check_water(ev.ref_temperature, ev.ref_pressure);
            const auto prop = evaluator.transport(fluid, ev.ref_temperature, ev.ref_pressure);
            if (std::isfinite(prop.rho) && prop.rho > 0.
                && std::isfinite(prop.mu) && prop.mu > 0.
                && std::isfinite(prop.k) && prop.k > 0.
                && std::isfinite(prop.cp) && prop.cp > 0.
                && std::isfinite(prop.pr) && prop.pr > 0.) {
                ev.ref_rho = prop.rho;
                ev.ref_mu = prop.mu;
                ev.ref_k = prop.k;
                ev.ref_cp = prop.cp;
                ev.ref_pr = prop.pr;
                ev.ref_properties_valid = true;
            }
        } catch (...) {
            ev.ref_properties_valid = false;
        }
    }
    if (!has_opposite || !std::isfinite(ev.inlet_temperature) || !std::isfinite(opposite_inlet_temperature)) {
        return;
    }
    const double p_eval = (std::isfinite(nominal_inlet_pressure) && nominal_inlet_pressure > 0.)
        ? nominal_inlet_pressure : ev.inlet_pressure;
    const auto fallback_cp_span = [&] {
        if (!ev.ref_properties_valid) return;
        const double span = ev.ref_cp * std::abs(ev.inlet_temperature - opposite_inlet_temperature);
        if (std::isfinite(span)) {
            ev.max_enthalpy_span = span;
            ev.max_enthalpy_valid = true;
        }
    };
    try {
        if (uses_co2_eos(fluid)) {
            const double h_in = eos.evaluate_state(
                fluid, ev.inlet_temperature, p_eval,
                "H30 max enthalpy inlet", EnergyRelation::eos_h_TP).enthalpy;
            const double h_other = eos.evaluate_state(
                fluid, opposite_inlet_temperature, p_eval,
                "H30 max enthalpy opposite", EnergyRelation::eos_h_TP).enthalpy;
            const double span = std::abs(h_in - h_other);
            if (std::isfinite(span)) {
                ev.max_enthalpy_span = span;
                ev.max_enthalpy_valid = true;
            }
        } else if (fluid == Fluid::air) {
            const auto& coeffs = model_h_coefficients(Fluid::air);
            const double span = std::abs(model_enthalpy(ev.inlet_temperature, coeffs)
                                         - model_enthalpy(opposite_inlet_temperature, coeffs));
            if (std::isfinite(span)) {
                ev.max_enthalpy_span = span;
                ev.max_enthalpy_valid = true;
            }
        } else if (fluid == Fluid::water) {
            bool liquid_other = false;
            try {
                evaluator.check_water(opposite_inlet_temperature, p_eval);
                liquid_other = true;
            } catch (...) {
                liquid_other = false;
            }
            if (liquid_other) {
                const auto& coeffs = model_h_coefficients(Fluid::water);
                const double span = std::abs(model_enthalpy(ev.inlet_temperature, coeffs)
                                             - model_enthalpy(opposite_inlet_temperature, coeffs));
                if (std::isfinite(span)) {
                    ev.max_enthalpy_span = span;
                    ev.max_enthalpy_valid = true;
                }
            } else {
                fallback_cp_span();
            }
        }
    } catch (...) {
        fallback_cp_span();
    }
}

}  // namespace tpmshx::detail
