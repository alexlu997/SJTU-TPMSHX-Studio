#include "adjoint/residual.hpp"
#include "drivers/full_3d_internal.hpp"
#include "tpmshx/model_coefficients.hpp"
#include "tpmshx/ports.hpp"
#include <algorithm>
#include <cmath>
#include <iostream>
#include <limits>
#include <numeric>
#include <stdexcept>

namespace tpmshx::adjoint {
Output capture(Full2DProblem, Full2DControl, const Options &, State *);
Output capture(Full3DInput, Full3DControl, const Options &, State *);
Scalar nusselt(System &, size_t, Fluid, const Scalar &, const Scalar &, const Scalar &, const Scalar &, double);
void verify_replay(const Options &, Output &);
} // namespace tpmshx::adjoint

namespace {
using namespace tpmshx;
using namespace tpmshx::adjoint;
void check(bool ok, const std::string &what) {
    if (!ok)
        throw std::runtime_error(what);
}

double derivative(const Scalar &s, int col) {
    double value = 0.;
    for (auto term : s.terms)
        if (term.col == col)
            value += term.d;
    return value;
}

void correlations() {
    State state;
    Options options;
    Output out;
    System sys(state, options, out);
    double worst = 0.;
    for (auto topology : {Topology::diamond, Topology::gyroid}) {
        state.topology = topology;
        for (auto fluid : {Fluid::sco2, Fluid::co2}) {
            const double alpha = fluid == Fluid::sco2 ? 2.3 : 1.;
            const auto value = [&](std::array<double, 4> x) {
                return std::max(nusselt_floor(fluid),
                                fluid_nusselt(fluid, topology, std::max(1., x[0]), x[1], x[3], x[2], alpha));
            };
            for (double re : {4200., 38000.}) {
                const std::array<double, 4> x{re, 1.45, .0032, .006};
                const auto nu = nusselt(sys, 0, fluid, {x[0], 0}, {x[1], 1}, {x[2], 2}, {x[3], 3}, alpha);
                check(nu.v == value(x), "Nu value");
                for (int col = 0; col < 4; ++col)
                    for (double h : {1e-5, 5e-6}) {
                        auto lo = x, hi = x;
                        lo[col] -= h * x[col];
                        hi[col] += h * x[col];
                        const double fd = (value(hi) - value(lo)) / (hi[col] - lo[col]);
                        const double error = std::abs(derivative(nu, col) / fd - 1.);
                        check(error <= 1e-7, "Nu partial " + std::to_string(col));
                        worst = std::max(worst, error);
                    }
            }
            const auto floor = nusselt(sys, 0, fluid, {.5, 0}, {.5, 1}, {.003, 2}, {.006, 3}, 1.);
            check(floor.v == nusselt_floor(fluid) && floor.terms.empty(), "Nu floor");
        }
    }
    const auto limited = nusselt(sys, 0, Fluid::sco2, {.5, 0}, {1.5, 1}, {.003, 2}, {.006, 3}, 50.);
    check(!derivative(limited, 0) && derivative(limited, 1) > 0. && out.diagnostics.at("Re_floor_1") > 0. &&
          out.diagnostics.at("Nu_floor_1") > 0., "Re floor blocked Pr");
    std::cout << "Nu partials=" << worst << std::endl;
}

Values widths(size_t n, double length) {
    Values w(n);
    for (size_t i = 0; i < n; ++i)
        w[i] = length * (1. + .18 * ((2. * i + 1.) / n - 1.)) / n;
    return w;
}

void projection() {
    using full3d_detail::Faces;
    const auto x = widths(4, 1.), y = widths(3, .8), z = widths(2, .6);
    const GridView grid{x.size(), y.size(), z.size(), view(x), view(y), view(z)};
    const Mesh m(grid);
    ThreadPool serial(1);
    const Values one(m.cells(), 1.);
    const auto mass = [&](const Faces &u, const Values &c) {
        return full3d_detail::mass_faces(grid, u, view(one), c, serial);
    };
    const auto dot = [](const Faces &a, const Faces &b) {
        double sum = 0.;
        for (size_t d = 0; d < 3; ++d)
            sum = std::inner_product(a[d].begin(), a[d].end(), b[d].begin(), sum);
        return sum;
    };
    double worst_fd = 0., worst_dot = 0.;
    for (int direction = 0; direction < 6; ++direction)
        for (bool skip : {false, true}) {
            const int axis = direction / 2;
            const bool reverse = direction % 2 != 0;
            const double sign = reverse ? -1. : 1.;
            Values c(m.cells()), dc(m.cells());
            for (size_t p = 0; p < c.size(); ++p) {
                c[p] = skip ? 2. : 2. + .3 * std::cos(1.23 * p);
                dc[p] = skip ? .13 : .2 + .1 * std::sin(.79 * p);
            }
            Faces u = full3d_detail::empty_faces(grid), du = u, seed = u;
            for (int d = 0; d < 3; ++d)
                for (size_t i = 0; i < u[d].size(); ++i) {
                    seed[d][i] = std::sin(i + .3 * d);
                    u[d][i] = (d == axis ? sign : 0.) + (skip ? 0. : .09 * std::sin(i + .6));
                    du[d][i] = skip ? .17 * u[d][i] : .11 * std::cos(.57 * i + .3 * d);
                }
            // For the skipped branch, perturb both rates independently. Balance restores plug flow.
            full3d_detail::boundary(grid, axis, !reverse, [&](size_t, size_t, size_t f, double) {
                u[axis][f] *= .8;
                du[axis][f] *= -.4;
            });
            const auto project = [&](const Values &coef, Faces v) {
                detail::balance_outflow(grid, direction, v, coef);
                auto r = MacFaceProjector{}.project_capacity_faces(grid, view(one), view(coef),
                                                                  full3d_detail::views(v));
                check(r.info.skipped == skip, "MAC branch change");
                return r;
            };
            const auto r = project(c, u);
            const auto bar = mac_mass_vjp(grid, direction, view(c), u, r, seed);
            const double vjp = std::inner_product(dc.begin(), dc.end(), bar.coefficient.begin(), dot(du, bar.velocity));
            const auto value = [&](double h) {
                Values ch = c;
                Faces uh = u;
                for (size_t p = 0; p < c.size(); ++p)
                    ch[p] += h * dc[p];
                for (size_t d = 0; d < 3; ++d)
                    for (size_t i = 0; i < u[d].size(); ++i)
                        uh[d][i] += h * du[d][i];
                return dot(seed, mass(project(ch, uh).velocity, ch));
            };
            for (double h : {1e-5, 5e-6}) {
                const double fd = (value(h) - value(-h)) / (2. * h);
                const double error = std::abs(vjp - fd) / std::max(1e-10, std::abs(vjp));
                check(error <= 1e-5, "balanced MAC VJP vs FD");
                worst_fd = std::max(worst_fd, error);
            }
            // Differentiate the mass balance and projection in forward order.
            auto dm = mass(du, c);
            const auto change = mass(u, dc), raw = mass(u, c);
            for (size_t d = 0; d < 3; ++d)
                for (size_t i = 0; i < u[d].size(); ++i)
                    dm[d][i] += change[d][i];
            const auto rates = mac_outflow(grid, direction, view(c), u);
            double dgamma = 0.;
            for (bool inlet : {false, true})
                full3d_detail::boundary(grid, axis, inlet == reverse, [&](size_t, size_t, size_t f, double) {
                    dgamma += sign * (inlet ? 1. : -rates.scale()) * dm[axis][f] / rates.outlet;
                });
            full3d_detail::boundary(grid, axis, !reverse, [&](size_t, size_t, size_t f, double) {
                dm[axis][f] = rates.scale() * dm[axis][f] + dgamma * raw[axis][f];
            });
            if (!skip) {
                Values div(m.cells());
                for (size_t p = 0; p < m.cells(); ++p)
                    for (size_t d = 0; d < 3; ++d)
                        div[p] += dm[d][m.face(d, p, 1)] - dm[d][m.face(d, p, -1)];
                const auto phi = solve_mac_neumann_bordered(grid, view(div));
                // All capacities here exceed 0.01. Adding the denominator shift rounds to c.
                for (size_t p = 0; p < m.cells(); ++p)
                    for (size_t d = 0; d < 3; ++d)
                        if (m.coord(p)[d])
                            dm[d][m.face(d, p, -1)] += phi[p] - phi[p - m.stride[d]];
            }
            const double jvp = dot(seed, dm);
            const double error = std::abs(jvp - vjp) / std::max({1., std::abs(jvp), std::abs(vjp)});
            check(error <= 1e-10, "balanced MAC transpose");
            worst_dot = std::max(worst_dot, error);
        }
    std::cout << "MAC FD=" << worst_fd << " dot=" << worst_dot << std::endl;
}

// Keep the grid views alive after capture. A flows along x and B along -y.
struct Case {
    Values x, y, z;
    State s;
    Options options;
    Output out;

    Case(bool plane, Fluid first, Fluid second, double pressure, bool local = false, double alpha = 1.,
         bool symmetric = false) {
        const size_t nx = plane ? 8 : 6, ny = plane ? 6 : 4, nz = plane ? 1 : symmetric ? 4 : 3;
        const auto n = nx * ny * nz;
        x = widths(nx, .06);
        y = widths(ny, .03);
        z = symmetric ? Values(nz, .03 / nz) : widths(nz, plane ? 1. : .03);
        Values eps(n), half(n), permeability(n, 2e-8), cf(n, 350.), solid(n, 4.), area(n, 650.);
        Values dh(n, .003), length(n, .006), ratio(n, .5);
        for (size_t p = 0; p < n; ++p) {
            eps[p] = .74 + .017 * std::sin(.39 + 1.39 * (symmetric ? p / nz : p));
            half[p] = .5 * eps[p];
        }
        Full2DProblem p2{};
        Full3DInput p3{};
        p2.grid = {nx, ny, nz, view(x), view(y), view(z)};
        p2.spatial_geometry = true;
        p2.topology = p3.topology = pressure == 5e6 ? Topology::diamond : Topology::gyroid;
        p2.thermal_mode = Full2DThermalMode::true_h;
        p2.solid_conductivity = view(solid);
        p2.total_porosity = view(eps);
        p2.area_density = view(area);
        p2.hydraulic_diameter = view(dh);
        p2.cell_length = view(length);
        p2.nu_geometry_ratio = view(ratio);
        p2.reference_cell_length = length.front();
        p2.reference_porosity = eps.front();
        p2.split_a = .5;
        p2.sco2_nu_multiplier = alpha;
        p3.geometry = {p2.grid, view(eps), view(half), view(half), view(permeability), view(cf),
                       view(solid), view(length), view(area), view(dh), length[0], dh[0], true};
        std::array<Values, 2> open, slip, kff, row_k, row_f;
        for (size_t j = 0; j < 2; ++j) {
            auto &u = p2.sides[j];
            auto &v = j ? p3.b : p3.a;
            const auto fluid = j ? second : first;
            u.fluid = v.fluid = fluid;
            v.sco2_nusselt_multiplier = j || alpha == 1. ? alpha : 1.4;
            u.direction = v.direction = j ? 3 : 0;
            v.solver_axes = j ? std::array<int, 3>{0, 1, 2} : std::array<int, 3>{1, 0, 2};
            u.inlet_pressure = v.inlet_pressure = uses_co2_eos(fluid) ? pressure : 2e6;
            u.inlet_temperature = v.inlet_temperature = j ? 314. : 328.;
            u.inlet_velocity = v.inlet_velocity = uses_co2_eos(fluid) ? .3 : fluid == Fluid::air ? 2. : .1;
            const auto inlet = PropertyEvaluator{}.evaluate(fluid, u.inlet_temperature, u.inlet_pressure);
            u.initial_viscosity = inlet.mu;
            u.hx_porosity = view(half);
            u.hx_area = v.hx_area = view(area);
            u.hx_diameter = v.hx_diameter = view(dh);
            u.seed_permeability = permeability[0];
            u.seed_forchheimer = cf[0];
            row_k[j].assign(j ? ny : nx, permeability[0]);
            row_f[j].assign(j ? ny : nx, cf[0]);
            u.row_permeability = view(row_k[j]);
            u.row_forchheimer = view(row_f[j]);
            u.uniform_inlet = true;
            u.inlet_hi = u.outlet_hi = j ? .06 : .03;
            v.inlet_rectangle = v.outlet_rectangle = {0., u.inlet_hi, 0., .03};
            open[j].assign((j ? nx : ny) * nz, 1.);
            v.inlet_opening = v.outlet_opening = view(open[j]);
            u.inlet_geometry = u.outlet_geometry = u.inlet_profile = u.outlet_profile = view(open[j]);
            slip[j] = port_overlap_1d(j ? view(x) : view(y), 0., u.outlet_hi, true);
            u.outlet_u_fraction = view(slip[j]);
            for (double e : half)
                kff[j].push_back(e * inlet.k);
            p2.fluid_conductivity[j] = view(kff[j]);
            options.plane_sf[j] = {1.};
            options.fixed_mass[j] = true;
        }
        Full2DControl c2{};
        Full3DControl c3{};
        constexpr double tol = 1e-12;
        c2.flow = {5000, 2, .7, .3, .3, 0., model_coefficients::envelope_r_air, 0., true, true, true,
                   {tol, tol, tol, simple_f2_backflow_maximum, 1e-7, 1e-3, 2, 5, 60}};
        c2.outer_iterations = c3.max_outer = 100;
        c2.thermal_iterations = 1500;
        c2.outer_temperature_tolerance = c3.outer_temperature_tolerance = tol;
        c2.outer_density_tolerance = tol;
        c2.outer_relaxation = .7;
        c2.thermal_q_tolerance = 1e-6;
        c2.pressure_shooting = true;
        c2.envelope_mode = "raise";
        c3.simple.convergence = c2.flow.convergence;
        c3.sco2_local_pressure_a = local;
        for (auto *e : {&c2.enthalpy, &c3.enthalpy}) {
            e->cpu_threads = 1;
            e->temperature_update_tolerance = tol;
            e->coupled_energy_tolerance = e->equation_energy_tolerance = 5e-12;
        }
        options.sou = plane || first == second;
        out = plane ? capture(p2, c2, options, &s) : capture(p3, c3, options, &s);
        check(out.status == "ok", out.status + " " + out.reason);
    }
};

void assemble_flow(System &sys) {
    sys.residual = Vector::Zero(sys.variables);
    sys.entries.clear();
    for (size_t j = 0; j < 2; ++j) {
        sys.properties(j);
        sys.momentum(j);
    }
    sys.initialized = true;
}

void check_capture(const System &sys, size_t j) {
    const auto &s = sys.state;
    const auto &f = sys.flow[j];
    const auto &a = s.sides[j];
    const auto &d = sys.out.diagnostics;
    const auto &meta = sys.out.meta;
    const std::string id = j ? "_B" : "_A";
    for (const auto key : {"rho", "mu", "cp", "h", "kff", "hv", "pressure", "anchor", "inlet", "pin",
                           "continuity", "momentum", "mass_face"})
        check(d.at(std::string("replay_") + key + id) <= 1e-10, key + id);
    check(meta.at("energy_relation" + id) == a.energy_relation && meta.at("eos_backend" + id) == a.eos_backend &&
          meta.at("pressure_source_flow" + id) == a.pressure_source_flow &&
          meta.at("pressure_source_nu" + id) == a.pressure_source_nu &&
          meta.at("pressure_source_h" + id) == a.pressure_source_h && meta.at("exact_final" + id) == "true" &&
          d.at("exact_final" + id) == 1. && !meta.at("property_derivative_method").empty(), "metadata" + id);
    if (!s.plane)
        check(d.at("mac_skipped" + id) == 1. && d.at("mass_out" + id) > 0. &&
              std::abs(d.at("outflow_scale" + id) - 1.) <= 1e-10 &&
              d.at("replay_projected_face" + id) <= 1e-10, "MAC audit" + id);
    check(f.end - f.pressure == static_cast<int>(s.count()) + (a.air() || a.uses_true_h), "border" + id);
    check(f.h.size() == s.count() && f.cp.size() == s.count() && f.kf_actual.size() == s.count(), "energy extent");
    const Mesh m(f.grid);
    EnthalpyEOS eos;
    for (size_t p = 0; p < s.count(); ++p) {
        const auto q = a.physical(m.coord(p), s.shape);
        const int t = sys.thermal + static_cast<int>(3 * q + j);
        const int gauge = f.pressure + static_cast<int>(p);
        check(derivative(f.h[q], t) == f.cp[q].v, "h_T != cp");
        if (!a.uses_true_h) {
            check(derivative(f.h[q], gauge) == 0. && derivative(f.cp[q], gauge) == 0., "model h_P");
            continue;
        }
        const auto local = eos.evaluate_adjoint_state(a.fluid, sys.x[t], a.report[q]);
        const auto inlet = eos.evaluate_adjoint_state(a.fluid, sys.x[t], a.pin);
        const auto &v = s.plane ? local : inlet;
        check(derivative(f.rho[p], t) == v.drho_dT && derivative(f.mu[p], t) == v.dmu_dT &&
              derivative(f.kf_actual[q], t) == local.dk_dT && derivative(f.cp[q], t) == local.dcp_dT,
              "temperature derivative" + id);
        for (int col : {gauge, f.end - 1}) {
            check(derivative(f.rho[p], col) == (s.plane ? local.drho_dP : 0.) &&
                  derivative(f.mu[p], col) == (s.plane ? local.dmu_dP : 0.), "flow pressure derivative" + id);
            check(derivative(f.h[q], col) == local.dh_dP && derivative(f.cp[q], col) == local.dcp_dP &&
                  derivative(f.kf_actual[q], col) == local.dk_dP &&
                  derivative(f.k[q], col) == s.field[2 + j][q] * local.dk_dP, "energy pressure derivative" + id);
            if (!s.plane || m.coord(p)[1])
                check(derivative(f.hv[q], col) == 0., "Nu pressure leak" + id);
        }
    }
}

Vector heat_transfer(const System &sys, const Vector *direction = nullptr) {
    Vector result(2 * sys.state.count());
    int i = 0;
    for (const auto &f : sys.flow)
        for (const auto &value : f.hv) {
            double y = direction ? 0. : value.v;
            if (direction)
                for (auto term : value.terms)
                    y += term.d * (*direction)[term.col];
            result[i++] = y;
        }
    return result;
}

void tangent(const System &sys) {
    const auto &x = sys.x;
    Matrix transpose(x.size(), sys.variables);
    transpose.setFromTriplets(sys.entries.begin(), sys.entries.end());
    Output out;
    System trial(sys.state, sys.options, out);
    trial.initialized = true;
    double dot_error = 0.;
    for (int group = 0; group < 3; ++group) {
        Vector v = Vector::Zero(x.size());
        for (int i = 0; i < x.size(); ++i) {
            const double wave = std::sin(.23 + i * 1.37);
            if (group == 0 && i < sys.thermal) {
                const auto &f = sys.flow[i >= sys.flow[1].begin];
                v[i] = wave * (i < f.pressure ? .2 * x[i] : 2e3);
            } else if (group == 1 && i >= sys.thermal && i < sys.variables)
                v[i] = 3. * wave;
            else if (group == 2 && i >= sys.variables)
                v[i] = .2 * x[i] * wave;
        }
        Vector jv = Vector::Zero(sys.variables);
        for (const auto &e : sys.entries)
            jv[e.col()] += e.value() * v[e.row()];
        for (size_t j = 0; j < 2; ++j) {
            const auto &f = sys.flow[j];
            Vector w = Vector::Zero(sys.variables);
            for (int i = f.begin; i < f.end; ++i)
                w[i] = std::cos(.31 + i * .93);
            const double a = jv.dot(w), b = v.dot(transpose * w);
            const double error = std::abs(a - b) / std::max({1., std::abs(a), std::abs(b)});
            check(error <= 1e-10, "transpose dot");
            dot_error = std::max(dot_error, error);
        }
        const Vector dhv = heat_transfer(sys, &v);
        const auto evaluate = [&](double h) {
            trial.x = x + h * v;
            out = {};
            assemble_flow(trial);
            check(out.branches == sys.out.branches && out.active == sys.out.active,
                  "flow branch change " + std::to_string(group));
        };
        double worst = 0.;
        for (double h : {2e-6, 1e-6}) {
            evaluate(h);
            const Vector plus = trial.residual, hplus = heat_transfer(trial);
            evaluate(-h);
            const Vector fd = (plus - trial.residual) / (2. * h);
            const Vector fd_hv = (hplus - heat_transfer(trial)) / (2. * h);
            const auto compare = [&](const Vector &exact, const Vector &diff, int begin, int end) {
                const int len = end - begin;
                const auto norm = exact.segment(begin, len).norm();
                const double error = (exact - diff).segment(begin, len).norm() / std::max(1e-12, norm);
                if (!(error <= 1e-5))
                    std::cerr << " start=" << begin << " |Jv|=" << norm << " error=" << error;
                check(error <= 1e-5, "flow FD group " + std::to_string(group));
                worst = std::max(worst, error);
            };
            const int n = static_cast<int>(sys.state.count());
            for (int j = 0; j < 2; ++j) {
                const auto &f = sys.flow[j];
                compare(jv, fd, f.begin, f.pressure);
                compare(jv, fd, f.pressure, f.pressure + n);
                if (sys.has_pressure_border(j))
                    compare(jv, fd, f.end - 1, f.end);
                compare(dhv, fd_hv, j * n, (j + 1) * n);
            }
        }
        std::cout << " " << "ABz"[group] << "=" << worst << std::flush;
    }
    std::cout << " dot=" << dot_error << std::endl;
}

void replay(bool plane, Fluid first, Fluid second, double pressure) {
    std::cout << (plane ? "2D " : "3D ") << static_cast<int>(first) << "/" << static_cast<int>(second)
              << " P=" << pressure << std::flush;
    Case c(plane, first, second, pressure);
    System sys(c.s, c.options, c.out);
    assemble_flow(sys);
    std::cout << " outer=" << c.out.diagnostics.at("outer_iterations");
    verify_replay(c.options, c.out);
    std::cout << " " << c.out.meta.at("worst_replay") << "=" << c.out.diagnostics.at("replay_defect") << std::flush;
    check(sys.variables == c.out.diagnostics.at("variables"), "budget count");
    check_capture(sys, 0);
    check_capture(sys, 1);
    tangent(sys);
}

void refusals() {
    const auto reject = [](const State &s, const Options &options, const std::string &status,
                           const std::string &reason) {
        Output out;
        try {
            System sys(s, options, out);
            assemble_flow(sys);
            verify_replay(options, out);
        } catch (const Failure &e) {
            check(e.status == status && e.reason.find(reason) != std::string::npos,
                  "unexpected rejection " + e.status + " " + e.reason);
            return;
        }
        throw std::runtime_error("missing rejection " + reason);
    };
    Case local(false, Fluid::sco2, Fluid::water, 8e6, true);
    check(local.s.sides[0].local_pressure_transport, "missing local pressure flag");
    reject(local.s, local.options, "unsupported_mode", "3D local pressure transport");
    Case c(false, Fluid::sco2, Fluid::water, 8e6);
    State s = c.s;
    s.sides[0].opening[0] = .5;
    reject(s, c.options, "unsupported_mode", "full desktop ports");
    s = c.s;
    s.legacy = true;
    reject(s, c.options, "unsupported_mode", "full desktop ports");
    s = c.s;
    s.sides[0].velocity[1].back() *= -1.;
    reject(s, c.options, "nonsmooth", "reversed MAC port");
    s = c.s;
    s.sides[0].velocity[1][s.shape[2]] += .01;
    reject(s, c.options, "primal_not_stationary", "active MAC projection");
    s = c.s;
    s.sides[0].mass[0][1] *= 1.01;
    reject(s, c.options, "primal_not_stationary", "face_A");
    s = c.s;
    s.sides[1].cp[2] *= 1.01;
    reject(s, c.options, "primal_not_stationary", "replay_cp_B");
    s = c.s;
    s.sides[0].hv[0] = std::numeric_limits<double>::quiet_NaN();
    reject(s, c.options, "primal_not_stationary", "hv_A");
    s = c.s;
    s.shooting = false;
    Output out;
    System sys(s, c.options, out);
    assemble_flow(sys);
    verify_replay(c.options, out);
    check(out.diagnostics.at("replay_defect") <= 1e-10, "real fluid used the air predictor");
}

void selected_multiplier(bool plane) {
    constexpr double alpha = 2.3;
    Case c(plane, Fluid::sco2, Fluid::sco2, 8e6, false, alpha);
    check(c.out.diagnostics.at("sco2_nu_multiplier_A") == (plane ? alpha : 1.4) &&
              c.out.diagnostics.at("sco2_nu_multiplier_B") == alpha, "captured sCO2 multipliers");
    System sys(c.s, c.options, c.out);
    assemble_flow(sys);
    verify_replay(c.options, c.out);
    check_capture(sys, 0);
    check_capture(sys, 1);
    check(c.out.diagnostics.at("replay_hv_A") <= 1e-10 && c.out.diagnostics.at("replay_hv_B") <= 1e-10,
          "selected sCO2 multipliers");
}

void symmetry_plane() {
    Case c(false, Fluid::sco2, Fluid::water, 8e6, false, 1., true);
    System sys(c.s, c.options, c.out);
    assemble_flow(sys);
    std::cout << "3D symmetric momentum A=" << c.out.diagnostics.at("replay_momentum_A")
              << " B=" << c.out.diagnostics.at("replay_momentum_B") << std::endl;
    check(c.out.diagnostics.at("momentum_scale_floor_A") > 0., "missing symmetry scale floor");
    verify_replay(c.options, c.out);
    // Break the symmetry on one face. The force error must still fail the audit.
    const auto &f = sys.flow[0];
    const Mesh mesh(f.grid);
    sys.x[f.index[2][mesh.face(2, 1, 1)]] += 1e-6;
    sys.out = {};
    assemble_flow(sys);
    check(sys.out.diagnostics.at("replay_momentum_A") > c.options.replay_tol, "masked momentum error");
}
} // namespace

int main() {
    int failures = 0;
    const auto run = [&](auto test) {
        try {
            test();
        } catch (const Failure &e) {
            std::cerr << " " << e.status << " " << e.reason << std::endl;
            ++failures;
        } catch (const std::exception &e) {
            std::cerr << " " << e.what() << std::endl;
            ++failures;
        }
    };
    run(correlations);
    run(projection);
    run(refusals);
    run(symmetry_plane);
    for (bool plane : {true, false}) {
        run([&] { selected_multiplier(plane); });
        for (auto second : {Fluid::water, Fluid::sco2, Fluid::air})
            run([&] { replay(plane, Fluid::sco2, second, 8e6); });
        for (double pressure : {8e6, 5e6})
            run([&] { replay(plane, Fluid::co2, Fluid::water, pressure); });
    }
    return failures ? 1 : 0;
}
