#pragma once

#include "tpmshx/side_physics.hpp"

#include <array>
#include <cstddef>
#include <memory>
#include <string>

namespace tpmshx {

struct EnthalpyProperties {
    double cp, conductivity;
};

struct EnthalpyPTState {
    double enthalpy, cp, conductivity;
};

// One evaluator belongs to each run. Direct callers retain HEOS by default.
// An integral relation uses the existing air/water model and phase guards.
class EnthalpyEOS {
public:
    EnthalpyEOS();
    ~EnthalpyEOS();
    EnthalpyEOS(const EnthalpyEOS&) = delete;
    EnthalpyEOS& operator=(const EnthalpyEOS&) = delete;

    void validate(Fluid fluid, double temperature, double pressure,
                  const std::string& where);
    void validate_field(Fluid fluid, const double* temperature,
                        const double* pressure, std::size_t count,
                        const std::string& where);
    // Check whether every cell lies strictly inside the verified single-phase
    // supercritical CO2/sCO2 envelope.
    bool is_verified_supercritical_box(Fluid fluid, const double* temperature,
                                       const double* pressure, std::size_t count);
    // Evaluate exact CoolProp HEOS PT_INPUTS states across a verified
    // supercritical range with imposed supercritical phase (bit-for-bit
    // identical to evaluate_state / PropsSI).
    void evaluate_supercritical_range(Fluid fluid, const double* temperature,
                                      const double* pressure, std::size_t count,
                                      double* h_out, double* cp_out, double* k_out,
                                      bool need_conductivity, const std::string& where);
    EnthalpyProperties evaluate(Fluid fluid, double temperature, double pressure,
                                EnergyRelation energy=EnergyRelation::eos_h_TP);
    // Actual single-phase PT state, including the project water/CO2 guards.
    // Unlike mathematical bracket evaluation, this can certify a T update.
    EnthalpyPTState evaluate_state(Fluid fluid, double temperature, double pressure,
                                  const std::string& where,
                                  EnergyRelation energy=EnergyRelation::eos_h_TP);
    double conductivity(Fluid fluid, double temperature, double pressure,
                        EnergyRelation energy=EnergyRelation::eos_h_TP);
    // Mathematical scalar bracket evaluation, intentionally outside the
    // actual-state project guard. Caller validates physical inlet/warm states.
    double bracket_enthalpy(Fluid fluid, double temperature, double pressure,
                            EnergyRelation energy=EnergyRelation::eos_h_TP);

private:
    CoolProp::AbstractState& heos(Fluid fluid);
    CoolProp::AbstractState& transport_state(Fluid fluid, double temperature, double pressure);
    PropertyEvaluator models_;
    std::array<std::unique_ptr<CoolProp::AbstractState>,4> heos_;
};

}  // namespace tpmshx
