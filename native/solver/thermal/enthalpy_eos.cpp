#include "tpmshx/enthalpy_eos.hpp"
#include "tpmshx/model_coefficients.hpp"

#include <CoolProp/AbstractState.h>
#include <CoolProp/Exceptions.h>

#include <algorithm>
#include <cmath>
#include <limits>
#include <sstream>

namespace tpmshx {
namespace {

std::size_t index(Fluid fluid) {
    switch (fluid) {
        case Fluid::air: return 0;
        case Fluid::water: return 1;
        case Fluid::sco2: return 2;
        case Fluid::co2: return 3;
    }
    throw std::invalid_argument("unsupported true-h fluid");
}

bool integral(Fluid fluid,EnergyRelation energy) {
    if(energy==EnergyRelation::eos_h_TP)return false;
    if(energy!=EnergyRelation::integral_cp_T)
        throw std::invalid_argument("unsupported energy relation");
    model_h_coefficients(fluid);
    return true;
}


void positive(double temperature, double pressure) {
    if (!std::isfinite(temperature) || !std::isfinite(pressure)
        || temperature <= 0. || pressure <= 0.)
        throw std::invalid_argument("true-h EOS requires finite positive K and Pa(abs)");
}
}  // namespace

EnthalpyEOS::EnthalpyEOS() = default;
EnthalpyEOS::~EnthalpyEOS() = default;

CoolProp::AbstractState& EnthalpyEOS::heos(Fluid fluid) {
    const auto i = index(fluid);
    const char* names[] = {"Air","Water","CO2","CO2"};
    if (!heos_[i]) heos_[i] = make_eos_state("HEOS",names[i]);
    return *heos_[i];
}

void EnthalpyEOS::validate(Fluid fluid, double temperature, double pressure,
                         const std::string& where) {
    const auto slot = index(fluid);
    if (fluid == Fluid::water) {
        try { detail::check_water_pt(heos_[slot],temperature,pressure); }
        catch (const WaterStateError& error) {
            std::ostringstream message;
            message << where << ": water T=" << temperature << " K, P_abs=" << pressure
                    << " Pa: " << error.what();
            throw WaterStateError(message.str());
        }
        return;
    }
    positive(temperature,pressure);
    if (fluid == Fluid::co2) detail::check_co2_pt(heos_[slot],temperature,pressure);
    if (fluid == Fluid::sco2) {
        const auto& tr = model_coefficients::sco2_temperature_range;
        const auto& pr = model_coefficients::sco2_pressure_range;
        if (temperature < tr[0] || temperature > tr[1])
            throw std::invalid_argument(where+": sCO2 temperature must be within "+model_coefficients::sco2_temperature_limits);
        if (pressure < pr[0] || pressure > pr[1])
            throw std::invalid_argument(where+": sCO2 pressure must be within "+model_coefficients::sco2_pressure_limits);
    }
}

bool EnthalpyEOS::is_verified_supercritical_box(Fluid fluid, const double* temperature,
                                                const double* pressure, std::size_t n) {
    if (!uses_co2_eos(fluid) || n == 0) return false;
    double t_min = std::numeric_limits<double>::infinity();
    double t_max = -std::numeric_limits<double>::infinity();
    double p_min = std::numeric_limits<double>::infinity();
    double p_max = -std::numeric_limits<double>::infinity();
    for (std::size_t i = 0; i < n; ++i) {
        const double t = temperature[i], p = pressure[i];
        if (!std::isfinite(t) || !std::isfinite(p) || t <= 0. || p <= 0.) return false;
        if (t < t_min) t_min = t;
        if (t > t_max) t_max = t;
        if (p < p_min) p_min = p;
        if (p > p_max) p_max = p;
    }
    if (fluid == Fluid::sco2) {
        const auto& tr = model_coefficients::sco2_temperature_range;
        const auto& pr = model_coefficients::sco2_pressure_range;
        return t_min >= tr[0] && t_max <= tr[1] && p_min >= pr[0] && p_max <= pr[1];
    }
    auto& state = heos(Fluid::co2);
    const double p_crit = state.p_critical();
    const double t_triple = state.Ttriple();
    // Above critical pressure, CO2 has no vapor-liquid boundary and its melting
    // temperature increases strictly with pressure.
    if (p_min > p_crit + 1.0e3 && p_max < 7.99e8 && t_min > t_triple + 1.0 && t_max < 1999.0) {
        try {
            const double t_melt_hi = state.has_melting_line()
                ? state.melting_line(CoolProp::iT, CoolProp::iP, p_max)
                : std::numeric_limits<double>::quiet_NaN();
            if (std::isfinite(t_melt_hi) && t_min > t_melt_hi + 1.0) {
                return true;
            }
        } catch (const CoolProp::CoolPropBaseError&) {
            return false;
        }
    }
    return false;
}

void EnthalpyEOS::validate_field(Fluid fluid, const double* temperature,
                                 const double* pressure, std::size_t n,
                                 const std::string& where) {
    if (fluid == Fluid::co2 && is_verified_supercritical_box(fluid, temperature, pressure, n)) {
        return;
    }
    for (std::size_t i = 0; i < n; ++i) validate(fluid, temperature[i], pressure[i], where);
}

void EnthalpyEOS::evaluate_supercritical_range(
    Fluid fluid, const double* temperature, const double* pressure, std::size_t count,
    double* h_out, double* cp_out, double* k_out,
    bool need_conductivity, const std::string& where) {
    auto& state = heos(fluid);
    const double t_crit = state.T_critical();
    struct PhaseGuard {
        CoolProp::AbstractState& s;
        ~PhaseGuard() { s.unspecify_phase(); }
    } guard{state};
    CoolProp::phases imposed = CoolProp::iphase_not_imposed;

    for (std::size_t i = 0; i < count; ++i) {
        const double t = temperature[i];
        const double p = pressure[i];
        const CoolProp::phases want = (t > t_crit + 1.0e-3)
            ? CoolProp::iphase_supercritical
            : ((t < t_crit - 1.0e-3) ? CoolProp::iphase_supercritical_liquid
                                     : CoolProp::iphase_not_imposed);
        if (want != imposed) {
            if (want == CoolProp::iphase_not_imposed) state.unspecify_phase();
            else state.specify_phase(want);
            imposed = want;
        }
        state.update(CoolProp::PT_INPUTS, p, t);
        if (state.phase() == CoolProp::iphase_twophase)
            throw std::invalid_argument(where + ": conservative energy requires a single-phase state");
        const double h = state.hmass();
        const double cp = state.cpmass();
        const double k = need_conductivity ? state.conductivity() : 0.;
        if (!std::isfinite(h) || !std::isfinite(cp) || cp <= 0.
            || (need_conductivity && (!std::isfinite(k) || k <= 0.)))
            throw std::domain_error(where + ": invalid actual PT energy state");
        h_out[i] = h;
        cp_out[i] = cp;
        if (need_conductivity) k_out[i] = k;
    }
}

CoolProp::AbstractState& EnthalpyEOS::transport_state(Fluid fluid, double temperature, double pressure) {
    // The actual-state caller has checked water phase. Keep transport on
    // that property path and check the CO2 project domain here.
    if (uses_co2_eos(fluid)) validate(fluid,temperature,pressure,"enthalpy property field");
    else positive(temperature,pressure);
    auto& state = heos(fluid);
    if (fluid != Fluid::co2) state.update(CoolProp::PT_INPUTS,pressure,temperature);
    return state;
}

EnthalpyProperties EnthalpyEOS::evaluate(Fluid fluid, double temperature, double pressure,
                                       EnergyRelation energy) {
    if(integral(fluid,energy)) {
        const auto properties=models_.transport(fluid,temperature,pressure);
        return {properties.cp,properties.k};
    }
    auto& state = transport_state(fluid,temperature,pressure);
    const EnthalpyProperties result{state.cpmass(),state.conductivity()};
    if (!std::isfinite(result.cp) || result.cp <= 0.
        || !std::isfinite(result.conductivity) || result.conductivity <= 0.)
        throw std::domain_error("nonfinite or nonpositive true-h EOS property");
    return result;
}

EnthalpyPTState EnthalpyEOS::evaluate_state(Fluid fluid, double temperature, double pressure,
                                          const std::string& where,EnergyRelation energy) {
    const bool model=integral(fluid,energy);
    validate(fluid,temperature,pressure,where);
    if(model) {
        const auto properties=models_.transport(fluid,temperature,pressure);
        const double h=model_enthalpy(temperature,model_h_coefficients(fluid));
        if(!std::isfinite(h))throw std::domain_error(where+": invalid integral enthalpy state");
        return {h,properties.cp,properties.k};
    }
    auto& state = heos(fluid);
    if (fluid != Fluid::water && fluid != Fluid::co2)
        state.update(CoolProp::PT_INPUTS,pressure,temperature);
    if (state.phase() == CoolProp::iphase_twophase)
        throw std::invalid_argument(where+": conservative energy requires a single-phase state");
    const EnthalpyPTState result{state.hmass(),state.cpmass(),state.conductivity()};
    if (!std::isfinite(result.enthalpy) || !std::isfinite(result.cp) || result.cp <= 0.
        || !std::isfinite(result.conductivity) || result.conductivity <= 0.)
        throw std::domain_error(where+": invalid actual PT energy state");
    return result;
}

double EnthalpyEOS::conductivity(Fluid fluid, double temperature, double pressure,EnergyRelation energy) {
    if(integral(fluid,energy))return models_.transport(fluid,temperature,pressure).k;
    const double result = transport_state(fluid,temperature,pressure).conductivity();
    if (!std::isfinite(result) || result <= 0.)
        throw std::domain_error("nonfinite or nonpositive true-h EOS conductivity");
    return result;
}

double EnthalpyEOS::bracket_enthalpy(Fluid fluid, double temperature, double pressure,EnergyRelation energy) {
    positive(temperature,pressure);
    if(integral(fluid,energy)) {
        const double result=model_enthalpy(temperature,model_h_coefficients(fluid));
        if(!std::isfinite(result))throw std::domain_error("nonfinite model bracket enthalpy");
        return result;
    }
    auto& state = heos(fluid);
    state.update(CoolProp::PT_INPUTS,pressure,temperature);
    const double result = state.hmass();
    if (!std::isfinite(result)) throw std::domain_error("nonfinite true-h bracket enthalpy");
    return result;
}
}  // namespace tpmshx
