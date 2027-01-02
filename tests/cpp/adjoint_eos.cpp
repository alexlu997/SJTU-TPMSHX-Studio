#include "adjoint/state.hpp"
#include "drivers/full_3d_internal.hpp"
#include "thermal/eos_pt_table.hpp"
#include "tpmshx/ports.hpp"
#include <CoolProp/AbstractState.h>
#include <algorithm>
#include <cmath>
#include <iostream>
#include <limits>
#include <stdexcept>
#include <string_view>

namespace tpmshx::adjoint {
// Internal test entry points. These stop before residual assembly.
Output capture(Full2DProblem, Full2DControl, const Options &, State *);
Output capture(Full3DInput, Full3DControl, const Options &, State *);
}

namespace {
using namespace tpmshx;
using namespace tpmshx::adjoint;

void check(bool ok, const std::string &message) {
    if (!ok) throw std::runtime_error(message);
}
double relative(double x, double ref) {
    check(std::isfinite(x) && std::isfinite(ref), "nonfinite value");
    return std::abs(x - ref) / std::max(std::abs(ref), 1e-24);
}

void derivatives(Fluid fluid, double pressure) {
    EnthalpyEOS eos;
    auto direct = make_eos_state("HEOS", "CO2");
    auto sample = [&](double t, double p) {
        direct->update(CoolProp::PT_INPUTS, p, t);
        // Recompute at the PT density through a different input pair.
        direct->update(CoolProp::DmolarT_INPUTS, direct->rhomolar(), t);
        check(relative(direct->p(), p) <= 1e-10, "reference pressure mismatch");
        return std::array<double, 5>{direct->rhomass(), direct->hmass(), direct->cpmass(),
                                     direct->viscosity(), direct->conductivity()};
    };
    std::array<Values, 6> errors;
    double identity = 0., transport = 0.;
    auto point = [&](double t) {
        const auto v = eos.evaluate_adjoint_state(fluid, t, pressure);
        const auto values = sample(t, pressure);
        const std::array<double, 5> center{v.rho, v.h, v.cp, v.mu, v.k};
        for (size_t i = 0; i < center.size(); ++i)
            check(relative(values[i], center[i]) <= 1e-10, "HEOS state mismatch");
        identity = std::max({identity, relative(v.dh_dT, v.cp),
                             relative(v.dh_dP, (1. + t * v.drho_dT / v.rho) / v.rho)});
        const std::array<double, 5> dT{v.drho_dT, v.dh_dT, v.dcp_dT, v.dmu_dT, v.dk_dT};
        const std::array<double, 5> dP{v.drho_dP, v.dh_dP, v.dcp_dP, v.dmu_dP, v.dk_dP};
        for (size_t j = 0; j < 2; ++j) {
            const auto &d = j ? dP : dT;
            const double step = 2. * (j ? v.transport_step_P : v.transport_step_T);
            const double dt = j ? 0. : step, dp = j ? step : 0.;
            const auto hi = sample(t + dt, pressure + dp), lo = sample(t - dt, pressure - dp);
            const auto h2 = sample(t + dt / 2., pressure + dp / 2.);
            const auto l2 = sample(t - dt / 2., pressure - dp / 2.);
            // Resolve the narrow cp extrema separately from the transport test.
            const double delta = j ? 1. : 1.25e-5;
            const auto plus = sample(t + (j ? 0. : delta), pressure + (j ? delta : 0.));
            const auto minus = sample(t - (j ? 0. : delta), pressure - (j ? delta : 0.));
            double worst = 0.;
            for (size_t i = 0; i < d.size(); ++i) {
                const double coarse = (hi[i] - lo[i]) / (2. * step);
                if (i < 3) {
                    errors[3 * j + i].push_back(relative((plus[i] - minus[i]) / (2. * delta), d[i]));
                } else {
                    const double fine = (h2[i] - l2[i]) / step;
                    check(relative(d[i], fine) <= 1e-12, "wrong transport derivative");
                    worst = std::max(worst, relative(coarse, fine));
                }
            }
            check(std::abs(worst - (j ? v.transport_error_P : v.transport_error_T)) < 1e-12, "transport check mismatch");
            transport = std::max(transport, worst);
        }
    };
    for (int i = 0; i <= 350; ++i) point(305. + i * .1);
    if (pressure == 8e6)
        for (int i = -100; i <= 100; ++i) point(307.8 + i * .001);
    if (pressure == 5e6) {
        point(295.);
        point(300.);
    }
    check(identity <= 1e-8 && transport <= 2e-4, "derivative consistency");
    std::cout << (fluid == Fluid::sco2 ? "sCO2 " : "CO2 ") << pressure << " n=" << errors[0].size()
              << " identity=" << identity << " transport=" << transport << " p95/max";
    for (auto &e : errors) {
        std::sort(e.begin(), e.end());
        const double p95 = e[(95 * e.size() - 1) / 100];
        std::cout << " " << p95 << "/" << e.back();
        check(p95 <= 1e-5 && e.back() <= 1e-3, "thermodynamic derivative mismatch");
    }
    std::cout << std::endl;
}

void rejections() {
    EnthalpyEOS eos;
    auto reject = [&](Fluid fluid, double t, double p) {
        try {
            (void)eos.evaluate_adjoint_state(fluid, t, p);
        } catch (const PropertyDerivativeError &e) {
            check(e.status == "property_derivative_unavailable" || e.status == "nonsmooth", "error status");
            return;
        }
        throw std::runtime_error("invalid PT stencil accepted");
    };
    auto ref = make_eos_state("HEOS", "CO2");
    ref->update(CoolProp::PQ_INPUTS, 5e6, .5);
    reject(Fluid::co2, ref->T(), 5e6);
    reject(Fluid::co2, ref->T() + 5e-5, 5e6);
    reject(Fluid::co2, 300., -1.);
    reject(Fluid::co2, std::numeric_limits<double>::quiet_NaN(), 5e6);
    reject(Fluid::sco2, 320., 5e6);
    reject(Fluid::sco2, 320., model_coefficients::sco2_pressure_range[0]);
    reject(Fluid::sco2, 750., 8e6);
    reject(Fluid::water, 320., 5e6);
    reject(Fluid::co2, 307.7649, 8e6); // No stable conductivity pair within the step budget.
    check(eos.evaluate_adjoint_state(Fluid::co2, 307.765, 8e6).transport_step_T < 5e-5,
          "sharp peak did not refine the stencil");
}

struct Fixture {
    Values x, y, z, epsilon, half, k, cf, solid, area, diameter, length, ratio;
    std::array<Values, 2> opening, slip, row_k, row_f, prepared;
    Full2DProblem plane{};
    Full3DInput volume{};
    Full2DControl c2{};
    Full3DControl c3{};
    Options options;

    Fixture(Fluid a, Fluid b, size_t nx, size_t ny, size_t nz) {
        const size_t n = nx * ny * nz;
        x.assign(nx, .06 / nx);
        y.assign(ny, .03 / ny);
        z.assign(nz, nz == 1 ? 1. : .03 / nz);
        epsilon.assign(n, .74);
        half.assign(n, .37);
        k.assign(n, 2e-8);
        cf.assign(n, 350.);
        solid.assign(n, 4.);
        area.assign(n, 650.);
        diameter.assign(n, .003);
        length.assign(n, .006);
        ratio.assign(n, .5);
        plane.grid = {nx, ny, nz, view(x), view(y), view(z)};
        plane.topology = volume.topology = Topology::gyroid;
        plane.thermal_mode = Full2DThermalMode::true_h;
        plane.solid_conductivity = view(solid);
        plane.total_porosity = view(epsilon);
        plane.area_density = view(area);
        plane.hydraulic_diameter = view(diameter);
        plane.cell_length = view(length);
        plane.nu_geometry_ratio = view(ratio);
        plane.reference_cell_length = length[0];
        plane.reference_porosity = epsilon[0];
        plane.split_a = .5;
        plane.sco2_nu_multiplier = 1.;
        volume.geometry = {plane.grid, view(epsilon), view(half), view(half), view(k), view(cf),
                           view(solid), view(length), view(area), view(diameter), length[0], diameter[0]};
        for (size_t j = 0; j < 2; ++j) {
            auto &u = plane.sides[j];
            auto &v = j ? volume.b : volume.a;
            const Fluid fluid = j ? b : a;
            u.fluid = v.fluid = fluid;
            u.direction = v.direction = j ? 3 : 0;
            v.solver_axes = j ? std::array<int, 3>{0, 1, 2} : std::array<int, 3>{1, 0, 2};
            u.inlet_pressure = v.inlet_pressure = fluid == Fluid::sco2 ? 12e6 : fluid == Fluid::co2 ? 5e6 : 2e6;
            u.inlet_temperature = v.inlet_temperature = j ? 320. : 350.;
            u.inlet_velocity = v.inlet_velocity = uses_co2_eos(fluid) ? .3 : .1;
            const auto inlet = PropertyEvaluator{}.evaluate(fluid, u.inlet_temperature, u.inlet_pressure);
            u.initial_viscosity = inlet.mu;
            u.hx_porosity = view(half);
            u.hx_area = v.hx_area = view(area);
            u.hx_diameter = v.hx_diameter = view(diameter);
            u.seed_permeability = k[0];
            u.seed_forchheimer = cf[0];
            row_k[j].assign(j ? ny : nx, k[0]);
            row_f[j].assign(j ? ny : nx, cf[0]);
            u.row_permeability = view(row_k[j]);
            u.row_forchheimer = view(row_f[j]);
            u.uniform_inlet = true;
            u.inlet_hi = u.outlet_hi = j ? .06 : .03;
            v.inlet_rectangle = v.outlet_rectangle = {0., u.inlet_hi, 0., .03};
            opening[j].assign((j ? nx : ny) * nz, 1.);
            v.inlet_opening = v.outlet_opening = view(opening[j]);
            u.inlet_geometry = u.outlet_geometry = u.inlet_profile = u.outlet_profile = view(opening[j]);
            slip[j] = port_overlap_1d(j ? view(x) : view(y), 0., u.outlet_hi, true);
            u.outlet_u_fraction = view(slip[j]);
            prepared[j].assign(n, half[0] * inlet.k);
            plane.fluid_conductivity[j] = view(prepared[j]);
            options.plane_sf[j] = {1.};
            options.fixed_mass[j] = true;
        }
        c2.flow = {3000, 2, .7, .3, .3, 0., model_coefficients::envelope_r_air, 0., true, true, true,
                   {1e-8, 1e-9, 1e-9, simple_f2_backflow_maximum, 1e-7, 1e-3, 2, 5, 60}};
        c2.outer_iterations = c3.max_outer = 60;
        c2.thermal_iterations = 1500;
        c2.outer_temperature_tolerance = c3.outer_temperature_tolerance = 1e-8;
        c2.outer_density_tolerance = 1e-8;
        c2.outer_relaxation = .7;
        c2.thermal_q_tolerance = 1e-6;
        c2.pressure_shooting = true;
        c2.envelope_mode = "raise";
        c2.enthalpy.cpu_threads = 1;
        c3.simple.convergence = c2.flow.convergence;
        c2.enthalpy.temperature_update_tolerance = c3.enthalpy.temperature_update_tolerance = 1e-9;
    }
};

void verify_fields(const State &s, const Output &out, const std::array<Values, 2> &cp,
                   const std::array<double, 2> &inlet_mass) {
    EnthalpyEOS eos;
    size_t total = 3 * s.count() + (s.plane ? 2 : 0);
    for (size_t j = 0; j < 2; ++j) {
        const auto &a = s.sides[j];
        const bool real = uses_co2_eos(a.fluid);
        const bool border = real || a.air();
        check(a.uses_true_h == real && a.has_pressure_border == border, "pressure row or energy flag");
        check(a.energy_relation == (real ? "eos_h_TP" : "integral_cp_T") &&
              a.eos_backend == (real ? "heos" : "model") && a.exact_final, "energy source");
        check(a.pressure_source_flow == (s.plane || a.local_pressure_transport ? "local" : "inlet") &&
              a.pressure_source_h == "local" && a.pressure_source_nu == "inlet", "pressure sources");
        check(a.h.size() == s.count() && a.cp == cp[j] && a.cp.size() == s.count() &&
              a.k == a.kf_actual && a.k.size() == s.count() && a.hv.size() == s.count() &&
              a.report.size() == s.count(), "energy field extent");
        check(a.pref > 0. && a.pref < a.pin && relative(a.mass_flow_set, inlet_mass[j]) < 1e-9, "inlet target");
        total += s.count() + a.outlet.size() + border;
        for (size_t d = 0; d < 3; ++d) {
            total += s.count() - s.count() / s.shape[d];
            if (s.plane && d == 2) continue;
            check(a.mass[d].size() == s.count() + s.count() / s.shape[d], "face extent");
            for (double mass : a.mass[d]) check(std::isfinite(mass), "nonfinite face");
        }
        for (size_t q = 0; q < s.count(); ++q) {
            const auto v = eos.evaluate_state(a.fluid, s.t[j][q], a.report[q], "snapshot",
                real ? EnergyRelation::eos_h_TP : EnergyRelation::integral_cp_T, true);
            check(relative(a.h[q], v.enthalpy) < 1e-12 && relative(a.cp[q], v.cp) < 1e-12, "h or cp replay");
            check(std::isfinite(a.hv[q]) && a.hv[q] > 0. && std::isfinite(a.k[q]) && a.k[q] > 0., "heat transfer");
            if (real) check(relative(a.k[q], s.field[2 + j][q] * v.conductivity) < 1e-12, "local k replay");
            const size_t ny = a.widths[1].size(), nz = a.widths[2].size();
            const size_t p = a.physical({q / (ny * nz), (q / nz) % ny, q % nz}, s.shape);
            check(a.report[p] == a.p[q] + a.pref, "physical pressure reference");
        }
    }
    check(out.diagnostics.at("variables") == static_cast<double>(total), "joint budget");
}

void snapshots(Fluid a, Fluid b, bool local = false) {
    for (bool plane : {true, false}) {
        if (local && plane) continue;
        Fixture f(a, b, 6, 4, plane ? 1 : 4);
        f.c3.sco2_local_pressure_a = local;
        State s;
        const auto out = plane ? capture(f.plane, f.c2, f.options, &s) : capture(f.volume, f.c3, f.options, &s);
        check(out.status == "ok", out.status + " " + out.reason);
        check(s.sides[0].local_pressure_transport == local && !s.sides[1].local_pressure_transport, "local flag");
        check(out.diagnostics.at("exact_coupled_polish") == 0., "small grid used a table");
        AdjointEosCapture trace;
        if (plane) {
            f.c2.context = &trace;
            f.c2.cancel = AdjointEosCapture::cancelled;
            const auto r = solve_full_2d(f.plane, f.c2);
            check(r.converged && r.thermal.temperature == s.t, "2D forward state");
            verify_fields(s, out, trace.cp, r.inlet_mass);
            for (size_t j = 0; j < 2; ++j) {
                const auto &side = s.sides[j];
                check(side.h == (j ? r.thermal.h_b : r.thermal.h_a) && side.hv == r.thermal.hv[j] &&
                      side.k == r.thermal.actual_conductivity[j] && side.report == r.thermal.pressure[j] &&
                      side.mass[0] == r.thermal.mass_x[j] && side.mass[1] == r.thermal.mass_y[j] &&
                      side.rho == r.flow[j].density && side.mu == r.flow[j].viscosity, "2D captured fields");
            }
        } else {
            f.c3.context = &trace;
            f.c3.cancel = AdjointEosCapture::cancelled;
            const auto r = solve_full_3d(f.volume, f.c3);
            check(r.converged && r.thermal.temperature == s.t, "3D forward state");
            verify_fields(s, out, trace.cp, r.inlet_mass);
            for (size_t j = 0; j < 2; ++j) {
                const auto &side = s.sides[j];
                check(side.h == r.thermal.enthalpy[j] && side.hv == r.thermal.hv[j] &&
                      side.k == r.thermal.actual_conductivity[j] && side.report == r.thermal.pressure[j] &&
                      side.mass == r.thermal.mass[j] && side.pref == r.flow[j].pressure_reference &&
                      side.rho == r.flow[j].density && side.mu == r.flow[j].viscosity, "3D captured fields");
            }
        }
        std::cout << (plane ? "2D " : "3D ") << static_cast<int>(a) << "/" << static_cast<int>(b)
                  << " local=" << local << " iterations=" << out.diagnostics.at("outer_iterations")
                  << " variables=" << out.diagnostics.at("variables") << std::endl;
        auto limited = f.options;
        limited.total_dof_limit = static_cast<size_t>(out.diagnostics.at("variables")) - 1;
        const auto denied = plane ? solve(f.plane, f.c2, limited) : solve(f.volume, f.c3, limited);
        check(denied.status == "resource_limit" && denied.reason == "total DOF limit", "direct budget bypass");
#ifndef TPMSHX_ADJOINT_TRUE_H_ROWS
        const auto pending = plane ? solve(f.plane, f.c2, f.options) : solve(f.volume, f.c3, f.options);
        check(pending.status == "unsupported_mode" && pending.gradients.empty() && pending.values.empty() &&
              pending.partial.empty() && pending.partial_reference.empty() &&
              pending.reason == (local ? "3D local pressure transport" : "true-h adjoint assembly pending"),
              "true-h reached model-h assembly");
#endif
    }
}

void tables() {
    ThreadPool workers(2);
    EosPtTable table;
    AdjointEosCapture trace;
    EnthalpyPTState left{}, right{};
    check(table.build_energy(Fluid::sco2, EnergyRelation::eos_h_TP, 305., 340., 7.91e6, 8.3e6,
                             workers, 1025, 9), "wide energy table");
    table.observe(trace.energy[0]);
    // The two lookups use different quadratic pressure stencils.
    check(table.lookup_energy(307.8, 7978250. - 1e-4, left) &&
          table.lookup_energy(307.8, 7978250. + 1e-4, right) &&
          std::abs(left.enthalpy - right.enthalpy) > 1., "expected table jump");
    check(!table.lookup_energy(299.999, 8e6, left) && trace.energy[0].misses == 1 &&
          trace.energy[0].hits == 2 && trace.energy[0].np == 9, "energy table counts");
    check(table.build_energy(Fluid::sco2, EnergyRelation::eos_h_TP, 305., 340., 7999997., 8000003.,
                             workers, 1025, 3), "narrow energy table");
    table.observe(trace.energy[1]);
    check(trace.energy[1].np == 1 && table.lookup_energy(307.8, 7999999., left) &&
          table.lookup_energy(307.8, 8000001., right) && left.enthalpy == right.enthalpy &&
          EnthalpyEOS{}.evaluate_adjoint_state(Fluid::sco2, 307.8, 8e6).dh_dP != 0., "single pressure column");
    check(table.build_energy(Fluid::sco2, EnergyRelation::eos_h_TP, 305., 340., 7.99e6, 8e6, workers, 1025, 3)
          && table.lookup_energy(300., 7996404., left) && table.lookup_energy(345., 7996404., right)
          && !table.lookup_energy(345.001, 7996404., right), "three-column energy table limits");
    FluidProperties v{};
    check(table.build_transport(Fluid::sco2, 305., 340., 7.91e6, 8.3e6, workers, 513, 9)
          && table.lookup_transport(307.8, 7971659., v) && !table.lookup_transport(307.8, 7.9e6, v),
          "wide transport table limits");
    for (size_t n : {8191u, 8192u}) {
        for (size_t threads : {1u, 2u}) {
            Full3DInput input{};
            input.geometry.grid = {n, 1, 1, {}, {}, {}};
            input.a.fluid = Fluid::sco2;
            input.a.inlet_pressure = 8e6;
            Full3DControl c;
            AdjointEosCapture capture;
            c.cancel = AdjointEosCapture::cancelled;
            c.context = &capture;
            c.enthalpy.cpu_threads = threads;
            full3d_detail::TransportProperties properties(input, c);
            const Values t(n, 307.82);
            properties.prefetch_parallel(0, t, threads);
            const auto &usage = capture.transport[0];
            const bool enabled = n == 8192 && threads > 1;
            check(usage.hits == (enabled ? n : 0) && usage.np == (enabled ? 1u : 0u), "transport threshold");
            if (enabled) {
                check(capture.start_polish() && !capture.start_polish(), "repeat transport switch");
                properties.prefetch_parallel(0, Values(n, 307.83), threads);
                const auto exact = EnthalpyEOS{}.adjoint_transport(Fluid::sco2, 307.83, 8e6);
                check(usage.hits == n && usage.switches == 1 && properties.sampled_values[0][0].k == exact.k,
                      "transport lock");
            }
        }
    }
}

void coupled_polish() {
    Fixture f(Fluid::sco2, Fluid::water, 16, 16, 16);
    f.options.benchmark = true;
    f.c3.enthalpy.cpu_threads = 2;
    State s;
    const auto out = capture(f.volume, f.c3, f.options, &s);
    check(out.status == "ok", "4096 cells: " + out.status + " " + out.reason);
    const auto &d = out.diagnostics;
    check(d.at("energy_table_hits_A") > 0. && d.at("energy_table_switches_A") > 0. &&
          d.at("exact_coupled_polish") == 1. && s.sides[0].exact_final, "missing direct coupled pass");
    EnthalpyEOS eos;
    const auto &a = s.sides[0];
    for (size_t p = 0; p < s.count(); ++p) {
        const auto v = eos.evaluate_state(a.fluid, s.t[0][p], a.report[p], "final HEOS", EnergyRelation::eos_h_TP, true);
        check(a.h[p] == v.enthalpy && a.cp[p] == v.cp && a.k[p] == f.half[p] * v.conductivity, "table residue");
    }
    std::cout << "4096 cells: " << out.meta.at("energy_table_shape_A") << " hits=" << d.at("energy_table_hits_A")
              << " switches=" << d.at("energy_table_switches_A") << " outer=" << d.at("outer_iterations") << std::endl;
}

// Run the larger forward comparisons separately from the default CTest.
void table_parity(size_t nx, size_t ny, size_t nz, size_t threads) {
    Fixture f(Fluid::sco2, Fluid::water, nx, ny, nz);
    const auto n = nx * ny * nz;
    auto solve_with = [&](AdjointEosCapture &trace) {
        auto run = [&](auto problem, auto control, auto solver) {
            control.enthalpy.cpu_threads = threads;
            control.cancel = AdjointEosCapture::cancelled;
            control.context = &trace;
            const auto r = solver(problem, control);
            check(r.converged && trace.exact_energy, "forward parity case did not converge");
            return std::array<double, 4>{r.duty[0], r.duty[1], r.pressure_drop[0], r.pressure_drop[1]};
        };
        return nz == 1 ? run(f.plane, f.c2, solve_full_2d) : run(f.volume, f.c3, solve_full_3d);
    };
    AdjointEosCapture automatic, direct;
    direct.locked = true;
    std::cout << nx << "x" << ny << "x" << nz << " threads=" << threads << std::flush;
    const auto a = solve_with(automatic);
    const auto e = automatic.energy[0].hits.load(), t = automatic.transport[0].hits.load();
    std::cout << " energy=" << e << " transport=" << t << std::flush;
    check((e > 0) == (n >= 4096) && (t > 0) == (nz > 1 && n >= 8192 && threads > 1)
          && automatic.locked == (e + t > 0), "incorrect table selection");
    const auto b = solve_with(direct);
    check(!direct.energy[0].hits && !direct.transport[0].hits, "unexpected table use");
    const auto q = std::max(relative(a[0], b[0]), relative(a[1], b[1]));
    const auto dp = std::max(relative(a[2], b[2]), relative(a[3], b[3]));
    std::cout << " duty_rel=" << q << " dp_rel=" << dp << std::endl;
    check(q <= 1e-6 && dp <= 1e-6, "table parity");
}
} // namespace

int main(int argc, char **argv) {
    try {
        if (argc == 2 && std::string_view(argv[1]) == "--table-parity") {
            for (size_t threads : {2u, 1u}) {
                table_parity(32, 16, 16, threads);
                table_parity(16, 16, 16, threads);
                table_parity(15, 13, 21, threads);
                table_parity(64, 64, 1, threads);
            }
            return 0;
        }
        for (double p : {5e6, 7.4e6, 8e6}) derivatives(Fluid::co2, p);
        derivatives(Fluid::sco2, 8e6);
        rejections();
        snapshots(Fluid::sco2, Fluid::water);
        snapshots(Fluid::sco2, Fluid::sco2);
        snapshots(Fluid::co2, Fluid::water);
        snapshots(Fluid::water, Fluid::co2);
        snapshots(Fluid::sco2, Fluid::water, true);
        tables();
        coupled_polish();
    } catch (const std::exception &e) {
        std::cerr << e.what() << std::endl;
        return 1;
    }
}
