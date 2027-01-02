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

// CoolProp 8 can retain properties from the last density iteration even when
// the returned density has converged. Reuse that root at the same PT input.
void polish(CoolProp::AbstractState& state, double t, double p) {
    const auto phase = state.phase();
    if (phase == CoolProp::iphase_twophase || phase == CoolProp::iphase_critical_point ||
        phase == CoolProp::iphase_unknown)
        throw PropertyDerivativeError("nonsmooth", "HEOS requires a single phase");
    if (t > state.Tmax() || p > state.pmax())
        throw PropertyDerivativeError("property_derivative_unavailable", "outside the HEOS range");
    CoolProp::GuessesStructure guess;
    guess.rhomolar = state.rhomolar();
    state.update_with_guesses(CoolProp::PT_INPUTS, p, t, guess);
    if (state.phase() != phase)
        throw PropertyDerivativeError("nonsmooth", "phase changed during HEOS PT polish");
    if (!std::isfinite(state.p()) || std::abs(state.p() - p) > 1e-10 * p || state.T() != t)
        throw PropertyDerivativeError("property_derivative_unavailable", "HEOS PT polish did not converge");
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
                                          const std::string& where,EnergyRelation energy, bool polish_pt) {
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
    if (polish_pt && uses_co2_eos(fluid)) polish(state, temperature, pressure);
    const EnthalpyPTState result{state.hmass(),state.cpmass(),state.conductivity()};
    if (!std::isfinite(result.enthalpy) || !std::isfinite(result.cp) || result.cp <= 0.
        || !std::isfinite(result.conductivity) || result.conductivity <= 0.)
        throw std::domain_error(where+": invalid actual PT energy state");
    return result;
}

FluidProperties EnthalpyEOS::adjoint_transport(Fluid fluid, double temperature, double pressure) {
    if (!uses_co2_eos(fluid)) throw std::invalid_argument("expected CO2 or sCO2");
    auto& state = transport_state(fluid, temperature, pressure);
    polish(state, temperature, pressure);
    FluidProperties v{state.rhomass(), state.viscosity(), state.conductivity(), state.cpmass(), 0.};
    v.pr = v.mu * v.cp / v.k;
    for (double x : {v.rho, v.mu, v.k, v.cp, v.pr})
        if (!std::isfinite(x) || x <= 0.) throw std::domain_error("invalid HEOS transport property");
    return v;
}

AdjointPTState EnthalpyEOS::evaluate_adjoint_state(Fluid fluid, double temperature, double pressure) {
    using namespace CoolProp;
    constexpr auto unavailable = "property_derivative_unavailable";
    auto error = [&](const char* status, const std::string& reason) {
        std::ostringstream message;
        message.precision(17);
        message << "HEOS PT derivative at T=" << temperature << " K, P=" << pressure << " Pa: " << reason;
        return PropertyDerivativeError(status, message.str());
    };
    if (!uses_co2_eos(fluid)) throw error(unavailable, "expected CO2 or sCO2");
    try {
        auto& state = heos(fluid);
        auto update = [&](double t, double p) {
            transport_state(fluid, t, p);
            polish(state, t, p);
            return state.phase();
        };
        const auto phase = update(temperature, pressure);
        AdjointPTState v{};
        v.rho = state.rhomass();
        v.h = state.hmass();
        v.cp = state.cpmass();
        v.mu = state.viscosity();
        v.k = state.conductivity();
        v.drho_dT = state.first_partial_deriv(iDmass, iT, iP);
        v.drho_dP = state.first_partial_deriv(iDmass, iP, iT);
        v.dh_dT = state.first_partial_deriv(iHmass, iT, iP);
        v.dh_dP = state.first_partial_deriv(iHmass, iP, iT);
        v.dcp_dT = state.first_partial_deriv(iCpmass, iT, iP);
        v.dcp_dP = state.first_partial_deriv(iCpmass, iP, iT);
        for (double x : {v.rho, v.cp, v.mu, v.k})
            if (!std::isfinite(x) || x <= 0.) throw error(unavailable, "invalid property");
        for (double x : {v.h, v.drho_dT, v.drho_dP, v.dh_dT, v.dh_dP, v.dcp_dT, v.dcp_dP})
            if (!std::isfinite(x)) throw error(unavailable, "nonfinite enthalpy or derivative");
        const auto relative = [](double x, double ref) {
            return std::abs(x - ref) / std::max(std::abs(ref), 1e-24);
        };
        const double hp = (1. + temperature * v.drho_dT / v.rho) / v.rho;
        if (!std::isfinite(hp) || relative(v.dh_dT, v.cp) > 1e-8 || relative(v.dh_dP, hp) > 1e-8)
            throw error(unavailable, "enthalpy identity failed");

        // CoolProp does not supply analytic viscosity and conductivity derivatives.
        auto transport = [&](double t, double p) {
            if (update(t, p) != phase) throw error("nonsmooth", "transport stencil crosses a phase boundary");
            const std::array<double, 2> values{state.viscosity(), state.conductivity()};
            for (double x : values)
                if (!std::isfinite(x) || x <= 0.) throw error(unavailable, "invalid transport sample");
            return values;
        };
        auto slopes = [&](double dt, double dp, double& mu, double& k, double& step) {
            const auto central = [&](double scale) {
                const auto hi = transport(temperature + scale * dt, pressure + scale * dp);
                const auto lo = transport(temperature - scale * dt, pressure - scale * dp);
                const double span = 2. * scale * (dt ? dt : dp);
                return std::array<double, 2>{(hi[0] - lo[0]) / span, (hi[1] - lo[1]) / span};
            };
            auto coarse = central(1.);
            for (double scale : {.5, .25, .125, .0625}) {
                const auto fine = central(scale);
                const double em = relative(coarse[0], fine[0]), ek = relative(coarse[1], fine[1]);
                if (!std::isfinite(em) || !std::isfinite(ek)) throw error(unavailable, "nonfinite transport slope");
                if (std::max(em, ek) <= 2e-4) {
                    mu = fine[0];
                    k = fine[1];
                    step = scale * (dt ? dt : dp);
                    return std::max(em, ek);
                }
                coarse = fine;
            }
            throw error(unavailable, dt ? "unstable T transport stencil" : "unstable P transport stencil");
        };
        v.transport_error_T = slopes(1e-4, 0., v.dmu_dT, v.dk_dT, v.transport_step_T);
        v.transport_error_P = slopes(0., 1., v.dmu_dP, v.dk_dP, v.transport_step_P);
        return v;
    } catch (const CoolPropBaseError& e) {
        throw error(unavailable, e.what());
    } catch (const std::invalid_argument& e) {
        throw error(unavailable, e.what());
    }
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
