#include "adjoint/residual.hpp"
#include "thermal/eos_pt_table.hpp"
#include "tpmshx/adjoint_lu.h"
#include "tpmshx/ports.hpp"
#include "tpmshx/pressure_reference.hpp"
#include <algorithm>
#include <cmath>
#include <iomanip>
#include <iostream>
#include <memory>
#include <stdexcept>

namespace tpmshx::adjoint {
Output capture(Full2DProblem, Full2DControl, const Options &, State *);
Output capture(Full3DInput, Full3DControl, const Options &, State *);
} // namespace tpmshx::adjoint

namespace {
using namespace tpmshx;
using namespace tpmshx::adjoint;

void check(bool ok, const std::string &message) {
    if (!ok)
        throw std::runtime_error(message);
}

struct Fixture {
    Values x, y, z, epsilon, half, k, cf, solid, area, diameter, length, ratio;
    std::array<Values, 2> opening, slip, row_k, row_f, prepared;
    Full2DProblem plane{};
    Full3DInput volume{};
    Full2DControl c2{};
    Full3DControl c3{};
    Options options;

    Fixture(bool flat, Fluid b) {
        x = {.008, .011, .009, .010, .012, .010};
        y = {.006, .008, .007, .009};
        z = flat ? Values{1.} : Values{.009, .011, .010};
        const size_t nx = x.size(), ny = y.size(), nz = z.size();
        const size_t n = nx * ny * nz;
        epsilon.assign(n, .74);
        half.assign(n, .37);
        k.assign(n, 2e-8);
        cf.assign(n, 350.);
        solid.assign(n, 4.);
        for (size_t p = 0; p < n; ++p)
            area.push_back(650. * (1. + .12 * std::sin(1.7 * p + .4)));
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
            const Fluid fluid = j ? b : Fluid::sco2;
            u.fluid = v.fluid = fluid;
            u.direction = v.direction = j ? 3 : 0;
            v.solver_axes = j ? std::array<int, 3>{0, 1, 2} : std::array<int, 3>{1, 0, 2};
            u.inlet_pressure = v.inlet_pressure = fluid == Fluid::sco2 ? 12e6 : 2e6;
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
        c2.enthalpy.temperature_update_tolerance = c3.enthalpy.temperature_update_tolerance = 1e-10;
        c2.enthalpy.coupled_energy_tolerance = c3.enthalpy.coupled_energy_tolerance = 1e-10;
        c2.enthalpy.equation_energy_tolerance = c3.enthalpy.equation_energy_tolerance = 1e-10;
    }
};

// Give each independent coefficient and each mass face a separate test column.
struct Columns {
    std::array<int, 2> k{}, hv{}, pref{};
    std::array<std::array<int, 3>, 2> mass{};
    int size;
    explicit Columns(const System &sys) : size(sys.variables + sys.inputs) {
        for (size_t j = 0; j < 2; ++j) {
            pref[j] = size++;
            k[j] = size;
            size += static_cast<int>(sys.state.count());
            hv[j] = size;
            size += static_cast<int>(sys.state.count());
            for (size_t d = 0; d < 3; ++d) {
                mass[j][d] = size;
                size += static_cast<int>(sys.state.sides[j].mass[d].size());
            }
        }
    }
};

void populate(System &sys, const Columns &col, bool derivatives) {
    const auto &s = sys.state;
    EnthalpyEOS eos;
    sys.residual = Vector::Zero(sys.variables);
    for (size_t j = 0; j < 2; ++j) {
        const auto &a = s.sides[j];
        auto &f = sys.flow[j];
        const Mesh grid(f.grid);
        f.h.resize(s.count());
        f.cp.resize(s.count());
        f.k.resize(s.count());
        f.hv.resize(s.count());
        for (size_t p = 0; p < s.count(); ++p) {
            const auto q = a.physical(grid.coord(p), s.shape);
            const auto t = sys.temperature(j, q);
            const auto pressure = sys.variable(f.pressure + static_cast<int>(p)) + Scalar(a.pref, col.pref[j]);
            f.h[q] = a.h[q];
            f.cp[q] = a.cp[q];
            f.k[q] = Scalar(a.k[q], col.k[j] + static_cast<int>(q));
            f.hv[q] = Scalar(a.hv[q], col.hv[j] + static_cast<int>(q));
            if (!derivatives)
                continue;
            if (a.uses_true_h) {
                const auto pt = eos.evaluate_adjoint_state(a.fluid, t.v, pressure.v);
                f.h[q] = pt.h;
                f.cp[q] = pt.cp;
                f.h[q].add(pressure, pt.dh_dP);
                Scalar k(pt.k);
                k.add(t, pt.dk_dT);
                k.add(pressure, pt.dk_dP);
                f.k[q] = sys.field(2 + j, q) * k;
                f.k[q].terms.push_back({col.k[j] + static_cast<int>(q), 1.});
            } else {
                const auto &coeff = model_h_coefficients(a.fluid);
                f.h[q] = model_enthalpy(t.v, coeff);
                f.cp[q] = model_heat_capacity(t.v, coeff);
            }
            f.h[q].add(t, f.cp[q].v);
            check(f.h[q].v == a.h[q] && f.cp[q].v == a.cp[q] && f.k[q].v == a.k[q], "PT replay");
        }
        for (size_t d = 0; d < 3; ++d)
            for (size_t i = 0; i < a.mass[d].size(); ++i) {
                const double m = a.mass[d][i];
                f.mass[d].push_back(m == 0. ? Scalar(0.) : Scalar(m, col.mass[j][d] + static_cast<int>(i)));
            }
    }
}

// Independent forward audit. It reports the negative of the adjoint residual.
Vector audit(const State &s) {
    const size_t n = s.count();
    const Mesh mesh(s.grid);
    Vector result = Vector::Zero(3 * n + metric_names.size());
    auto metrics = result.tail(metric_names.size());
    const Values zeros(2 * n);
    std::array<FluidEnergyView, 2> fluids;
    EnthalpyEOS eos;
    for (size_t j = 0; j < 2; ++j) {
        const auto &a = s.sides[j];
        const auto relation = a.uses_true_h ? EnergyRelation::eos_h_TP : EnergyRelation::integral_cp_T;
        const auto hin = eos.evaluate_state(a.fluid, a.tin, a.pin, "audit", relation, true).enthalpy;
        fluids[j] = {view(a.h), view(s.t[j]), view(a.hv), view(a.k), view(a.mass[0]), view(a.mass[1]),
                     view(s.plane ? zeros : a.mass[2]), hin};
        const auto &w = a.widths;
        const GridView grid{w[0].size(), w[1].size(), w[2].size(), view(w[0]), view(w[1]), view(w[2])};
        const auto port = inlet_pressure_state(grid, view(a.p), view(a.opening), view(a.outlet), 0., a.pin);
        metrics[2 + j] = port.realized_Pa - port.outlet_Pa;
        double heat = 0., mass = 0.;
        const size_t axis = a.axes[1];
        const int sign = a.direction % 2 ? -1 : 1;
        for (size_t p = 0; p < n; ++p) {
            const auto c = mesh.coord(p);
            if (!mesh.inside(c, axis, sign) && a.outlet[mesh.patch(axis, c)] > 0.) {
                const auto m = std::max(0., sign * a.mass[axis][mesh.face(axis, p, sign)]);
                heat += m * s.t[j][p];
                mass += m;
            }
            if (!j)
                metrics[6] += mesh.volume(c) * a.hv[p] * (s.t[j][p] - s.t[2][p]);
        }
        metrics[4 + j] = heat / mass;
    }
    Values ra(n), rb(n), rs(n);
    const auto balance = thermal_energy_audit_sou(s.grid, fluids[0], fluids[1], view(s.t[2]), view(s.field[8]),
                                                   {ra.data(), n}, {rb.data(), n}, {rs.data(), n});
    metrics[0] = balance.q_a;
    metrics[1] = balance.q_b;
    for (size_t p = 0; p < n; ++p)
        result.segment<3>(3 * p) << -ra[p], -rb[p], -rs[p];
    return result;
}

void verify_forward(const System &sys, const Vector &reference) {
    const int rows = static_cast<int>(3 * sys.state.count());
    const auto &d = sys.out.diagnostics;
    std::cout << " replay=" << d.at("replay_thermal_A") << "/" << d.at("replay_thermal_B")
              << "/" << d.at("replay_solid") << " balances=" << d.at("energy_balance")
              << "/" << d.at("energy_exchange_balance_A") << " metric replay=" << d.at("replay_metric_A")
              << "/" << d.at("replay_metric_B") << " branches=" << sys.out.branches << std::endl;
    for (const auto *name : {"replay_thermal_A", "replay_thermal_B", "replay_solid", "replay_metric_A",
                             "replay_metric_B"})
        check(d.at(name) <= 1e-10, name);
    for (const auto *name : {"enthalpy_minmod_0", "enthalpy_minmod_1", "enthalpy_minmod_2",
                             "enthalpy_upwind_0", "enthalpy_upwind_1"})
        check(d.at(name) > 0., name);
    check(d.at("energy_balance") <= 1e-8 && d.at("energy_exchange_balance_A") <= 1e-8, "energy balance");
    check(sys.metrics[0].v > 0. && sys.metrics[1].v < 0., "duty sign");
    check((sys.residual.segment(sys.thermal, rows) - reference.head(rows)).lpNorm<Eigen::Infinity>() < 1e-9,
          "forward residual");
    std::cout << std::setprecision(12);
    for (size_t i = 0; i < metric_names.size(); ++i) {
        const double expected = reference[rows + i];
        check(std::abs(sys.metrics[i].v - expected) <= 1e-10 * std::max(1., std::abs(expected)), metric_names[i]);
        std::cout << " " << metric_names[i] << "=" << sys.metrics[i].v;
    }
    std::cout << std::setprecision(6) << std::endl;
}

void verify_driver(const System &sys, const Fixture &f) {
    AdjointEosCapture trace;
    const auto compare = [&](size_t i, double value) {
        check(std::abs(sys.metrics[i].v - value) <= 1e-10 * std::max(1., std::abs(value)), metric_names[i]);
    };
    const auto ports = [&](const auto &result) {
        check(result.converged && result.thermal.temperature == sys.state.t, "fresh forward state");
        for (size_t j = 0; j < 2; ++j) {
            double duty = 0.;
            for (const auto &face : result.thermal.enthalpy_boundary_power[j])
                for (double power : face)
                    duty -= power;
            compare(j, duty);
            compare(4 + j, result.outlet_temperature[j]);
        }
    };
    if (sys.state.plane) {
        auto control = f.c2;
        control.context = &trace;
        control.cancel = AdjointEosCapture::cancelled;
        const auto result = solve_full_2d(f.plane, control);
        ports(result);
        // The 2D summary uses row means. The result metric extrapolates to the physical ports.
        for (size_t j = 0; j < 2; ++j) {
            const auto &a = f.plane.sides[j];
            const auto port = inlet_pressure_state(sys.flow[j].grid, view(result.flow[j].pressure),
                                                   a.inlet_geometry, a.outlet_geometry, 0., a.inlet_pressure);
            compare(2 + j, port.realized_Pa - port.outlet_Pa);
        }
        double exchange = 0.;
        const Mesh mesh(sys.state.grid);
        const auto &t = result.thermal.temperature;
        for (size_t q = 0; q < mesh.cells(); ++q)
            exchange += result.thermal.hv[0][q] * (t[0][q] - t[2][q]) * mesh.volume(mesh.coord(q));
        compare(6, exchange);
    } else {
        auto control = f.c3;
        control.context = &trace;
        control.cancel = AdjointEosCapture::cancelled;
        const auto result = solve_full_3d(f.volume, control);
        ports(result);
        compare(2, result.pressure_drop[0]);
        compare(3, result.pressure_drop[1]);
        compare(6, -result.solid_exchange[0]);
    }
}

void verify_frozen(const System &sys, const Columns &col) {
    const auto &block = sys.inner_t;
    const int n = static_cast<int>(3 * sys.state.count());
    check(block.rows() == n && block.cols() == n && block.nonZeros() > 0, "frozen block extent");
    Matrix matrix = block;
    tpmshx_lu *raw = nullptr;
    size_t fill = 0;
    tpmshx_superlu_result info{};
    constexpr size_t budget = size_t(64) << 20;
    const int status = tpmshx_lu_factor(n, static_cast<int>(matrix.nonZeros()), matrix.outerIndexPtr(),
                                       matrix.innerIndexPtr(), matrix.valuePtr(), 1000000, budget, &raw, &fill, &info);
    std::unique_ptr<tpmshx_lu, decltype(&tpmshx_lu_free)> factor(raw, tpmshx_lu_free);
    check(!status && !info.info && factor && fill > 0, "SuperLU factor");
    const auto identity = Eigen::MatrixXd::Identity(n, n);
    Eigen::MatrixXd inverse = identity;
    check(!tpmshx_lu_solve_many(raw, n, inverse.data(), budget, &info) && !info.info, "SuperLU inverse");
    check((block * inverse - identity).norm() < 1e-10 && (inverse * block - identity).norm() < 1e-10,
          "frozen row or column rank");

    // Remove the only temperature feedback in the test coefficients, then compare all entries.
    Output out;
    System frozen(sys.state, sys.options, out);
    populate(frozen, col, true);
    for (auto &f : frozen.flow)
        for (auto &k : f.k)
            k.terms.clear();
    frozen.thermal_rows();
    Matrix all(col.size, sys.variables);
    all.setFromTriplets(frozen.entries.begin(), frozen.entries.end());
    const Matrix dt = all.block(sys.thermal, sys.thermal, n, n);
    check((dt - block).norm() <= 1e-12 * block.norm(), "frozen SOU transpose");
}

// Recompute the perturbed physical state without the property derivative kernel.
Vector sample(const System &sys, const Columns &col, const Vector &dx, const std::string &name) {
    State s = sys.state;
    EnthalpyEOS eos;
    for (size_t q = 0; q < s.count(); ++q) {
        for (size_t j = 0; j < 3; ++j)
            s.t[j][q] += dx[sys.thermal + 3 * q + j];
        s.field[8][q] += dx[sys.variables + 8 * s.count() + q];
    }
    for (size_t j = 0; j < 2; ++j) {
        auto &a = s.sides[j];
        a.pref += dx[col.pref[j]];
        const auto &f = sys.flow[j];
        const Mesh grid(f.grid);
        for (size_t p = 0; p < s.count(); ++p) {
            const auto q = a.physical(grid.coord(p), s.shape);
            a.p[p] += dx[f.pressure + p];
            a.report[q] = a.p[p] + a.pref;
            if (a.uses_true_h) {
                const auto pt = eos.evaluate_state(a.fluid, s.t[j][q], a.report[q], "FD",
                                                   EnergyRelation::eos_h_TP, true);
                a.h[q] = pt.enthalpy;
                a.cp[q] = pt.cp;
                a.k[q] = (s.field[2 + j][q] + dx[sys.variables + (2 + j) * s.count() + q]) * pt.conductivity;
            } else {
                const auto &coeff = model_h_coefficients(a.fluid);
                a.h[q] = model_enthalpy(s.t[j][q], coeff);
                a.cp[q] = model_heat_capacity(s.t[j][q], coeff);
            }
            a.k[q] += dx[col.k[j] + q];
            a.hv[q] += dx[col.hv[j] + q];
        }
        for (size_t d = 0; d < 3; ++d)
            for (size_t i = 0; i < a.mass[d].size(); ++i)
                a.mass[d][i] += dx[col.mass[j][d] + i];
    }
    Output out;
    System trial(s, sys.options, out);
    populate(trial, col, false);
    trial.initialized = true;
    trial.true_h_rows();
    if (sys.out.branches != out.branches || sys.out.active != out.active) {
        const auto &base = sys.out.diagnostics;
        std::cerr << "max step=" << dx.cwiseAbs().maxCoeff() << " minmod margin="
                  << base.at("enthalpy_minmod_margin") << " -> " << out.diagnostics.at("enthalpy_minmod_margin")
                  << std::endl;
        throw std::runtime_error(name + " crossed a branch");
    }
    const Vector ref = audit(s);
    const int rows = static_cast<int>(3 * s.count());
    check((trial.residual.segment(sys.thermal, rows) - ref.head(rows)).lpNorm<Eigen::Infinity>() < 1e-9,
          name + " perturbed residual");
    for (size_t i = 0; i < metric_names.size(); ++i)
        check(std::abs(trial.metrics[i].v - ref[rows + i]) < 1e-8, name + " perturbed " + metric_names[i]);
    return ref;
}

void derivatives(const System &sys, const Columns &col) {
    const auto &s = sys.state;
    const int rows = static_cast<int>(3 * s.count());
    const int outputs = rows + static_cast<int>(metric_names.size());
    std::vector<Triplet> terms;
    for (const auto &e : sys.entries)
        terms.emplace_back(e.row(), e.col() - sys.thermal, e.value());
    for (size_t i = 0; i < metric_names.size(); ++i)
        for (const auto &t : sys.metrics[i].terms)
            terms.emplace_back(t.col, rows + static_cast<int>(i), t.d);
    Matrix jt(col.size, outputs);
    jt.setFromTriplets(terms.begin(), terms.end());
    // Internal fluxes cancel for every independent column, including the design inputs.
    Vector total = Vector::Zero(outputs), side_a = total;
    total.head(rows).setOnes();
    total[rows] = total[rows + 1] = 1.;
    for (int r = 0; r < rows; r += 3)
        side_a[r] = 1.;
    side_a[rows] = 1.;
    side_a[rows + 6] = -1.;
    for (const auto &balance : {total, side_a}) {
        const Vector sum = jt * balance;
        const Vector scale = jt.cwiseAbs() * balance.cwiseAbs();
        check((sum.cwiseAbs().array() <= 1e-10 * scale.array().max(1.)).all(), "differential energy balance");
    }
    Vector w(outputs);
    for (int i = 0; i < outputs; ++i)
        w[i] = std::cos(1.83 * i + .1);
    double max_fd = 0., max_metric = 0., max_dot = 0.;
    const auto verify = [&](const std::string &name, const Vector &v, double step) {
        Vector jv = Vector::Zero(outputs);
        for (const auto &t : terms)
            jv[t.col()] += t.value() * v[t.row()];
        const double left = jv.dot(w), right = v.dot(jt * w);
        const double dot = std::abs(left - right) / std::max({1., std::abs(left), std::abs(right)});
        check(dot <= 1e-10, name + " transpose dot");
        max_dot = std::max(max_dot, dot);
        for (const double h : {step, .5 * step}) {
            const Vector fd = (sample(sys, col, h * v, name) - sample(sys, col, -h * v, name)) / (2. * h);
            const double denom = std::max(jv.head(rows).norm(), fd.head(rows).norm());
            const double error = denom > 0. ? (fd - jv).head(rows).norm() / denom : 0.;
            if (!(error <= 1e-6))
                std::cerr << name << " h=" << h << " error=" << error << " norm=" << denom << std::endl;
            check(error <= 1e-6, name + " thermal derivative");
            max_fd = std::max(max_fd, error);
            for (int i = rows; i < outputs; ++i) {
                const double diff = std::abs(fd[i] - jv[i]) / std::max({1., std::abs(fd[i]), std::abs(jv[i])});
                check(diff <= 1e-6, name + " derivative of " + metric_names[i - rows]);
                max_metric = std::max(max_metric, diff);
            }
        }
    };
    const auto wave = [](size_t i) { return std::sin(1.23 * i + .57); };
    for (size_t j = 0; j < 3; ++j) {
        const std::string suffix = j == 0 ? "_A" : j == 1 ? "_B" : "_solid";
        Vector dt = Vector::Zero(col.size), dk = dt;
        for (size_t q = 0; q < s.count(); ++q) {
            dt[sys.thermal + 3 * q + j] = wave(q);
            if (j < 2)
                dk[col.k[j] + q] = s.sides[j].k[q] * wave(q);
            else
                dk[sys.variables + 8 * s.count() + q] = s.field[8][q] * wave(q);
        }
        verify("T" + suffix, dt, 2.5e-5);
        verify("k" + suffix, dk, 5e-4);
        if (j == 2)
            continue;
        const auto &a = s.sides[j];
        Vector dp = Vector::Zero(col.size), dm = dp, dhv = dp, deps = dp;
        for (size_t q = 0; q < s.count(); ++q) {
            dp[sys.flow[j].pressure + q] = wave(q);
            dhv[col.hv[j] + q] = a.hv[q] * wave(q);
            deps[sys.variables + (2 + j) * s.count() + q] = s.field[2 + j][q] * wave(q);
        }
        for (size_t d = 0; d < 3; ++d)
            for (size_t i = 0; i < a.mass[d].size(); ++i)
                dm[col.mass[j][d] + i] = a.mass[d][i] * wave(i + d);
        verify("p" + suffix, dp, 5.);
        verify("mass" + suffix, dm, 1e-4);
        verify("hv" + suffix, dhv, 1e-4);
        if (a.uses_true_h) {
            verify("eps" + suffix, deps, 5e-4);
            verify("pref" + suffix, Vector::Unit(col.size, col.pref[j]), 5.);
        }
    }
    std::cout << "  thermal FD=" << max_fd << " metric FD=" << max_metric << " dot=" << max_dot << std::endl;
}

void rejections(const System &base, const Columns &col) {
    auto reject = [&](const State &s, const std::string &status, const std::string &reason, auto setup) {
        Output out;
        Options options = base.options;
        System sys(s, options, out);
        setup(sys, options);
        try {
            sys.thermal_rows();
        } catch (const Failure &e) {
            check(e.status == status && e.reason == reason, "unexpected rejection " + e.status + " " + e.reason);
            return;
        }
        throw std::runtime_error("missing rejection " + reason);
    };
    reject(base.state, "unsupported_mode", "true-h property rows not assembled", [](System &, Options &) {});
    {
        Output out;
        Options options = base.options;
        options.branch_policy = "reject";
        System sys(base.state, options, out);
        sys.branch(0, "enthalpy_minmod", 0, 0., false);
        sys.branch(0, "enthalpy_minmod", 1, .25, true);
        check(out.diagnostics.at("enthalpy_minmod_margin") == 0. &&
                  out.diagnostics.at("enthalpy_minmod_active_margin") == .25 &&
                  out.diagnostics.at("enthalpy_minmod_roundoff") == 1.,
              "roundoff contaminated the active margin");
    }
    reject(base.state, "nonsmooth", "enthalpy_minmod side=A active_margin=0", [&](System &sys, Options &options) {
        options.branch_policy = "reject";
        populate(sys, col, false);
        // At the second internal x face the upstream slope is zero and the next is nonzero.
        const Mesh mesh(sys.state.grid);
        const auto dx = mesh.stride[0];
        auto &f = sys.flow[0];
        f.h[dx].v = f.h[0].v;
        check(f.h[2 * dx].v != f.h[dx].v && f.mass[0][mesh.face(0, dx, 1)].v > 1.e-12,
              "expected an active limiter kink");
    });
    reject(base.state, "nonsmooth", "unknown enthalpy inflow", [&](System &sys, Options &) {
        populate(sys, col, false);
        sys.flow[0].mass[0].back().v *= -1.;
    });
    State altered = base.state;
    const auto load = [&](System &sys, Options &) { populate(sys, col, false); };
    altered.sides[0].hv[0] *= 1.1;
    reject(altered, "primal_not_stationary", "true-h energy balance", load);
    altered = base.state;
    altered.sides[1].mass[1][0] *= 1.01;
    reject(altered, "primal_not_stationary", "true-h energy balance", load);
}

void run(bool plane, Fluid b) {
    Fixture f(plane, b);
    State s;
    const auto result = plane ? capture(f.plane, f.c2, f.options, &s) : capture(f.volume, f.c3, f.options, &s);
    std::cout << (plane ? "2D " : "3D ") << (b == Fluid::water ? "SW" : "SS") << std::flush;
    check(result.status == "ok", result.status + " " + result.reason);
    Output out;
    System sys(s, f.options, out);
    const Columns col(sys);
    populate(sys, col, true);
    sys.true_h_rows();
    verify_forward(sys, audit(s));
    verify_driver(sys, f);
    verify_frozen(sys, col);
    derivatives(sys, col);
    if (plane && b == Fluid::water)
        rejections(sys, col);
}
} // namespace

int main() {
    try {
        for (bool plane : {true, false})
            for (auto fluid : {tpmshx::Fluid::water, tpmshx::Fluid::sco2})
                run(plane, fluid);
    } catch (const tpmshx::adjoint::Failure &e) {
        std::cerr << e.status << " " << e.reason << std::endl;
        return 1;
    } catch (const std::exception &e) {
        std::cerr << e.what() << std::endl;
        return 1;
    }
}
