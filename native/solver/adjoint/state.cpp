#include "adjoint/state.hpp"
#include "thermal/eos_pt_table.hpp"
#include <algorithm>
#include <cmath>
#include <numeric>
#ifndef TPMSHX_ADJOINT_TRUE_H_ROWS
#error "Adjoint ABI 2 requires the true-h rows"
#endif
#ifdef _WIN32
#define NOMINMAX
#include <windows.h>
#else
#include <unistd.h>
#endif

namespace tpmshx::adjoint {
namespace {
void require(bool test, const char *reason) {
    if (!test)
        throw Failure{"unsupported_mode", reason};
}
Values copy(View x) { return x.size ? Values(x.data, x.data + x.size) : Values{}; }
size_t available() {
#ifdef _WIN32
    MEMORYSTATUSEX info{};
    info.dwLength = sizeof(info);
    if (!GlobalMemoryStatusEx(&info))
        throw Failure{"resource_limit", "cannot read free memory"};
    return static_cast<size_t>(info.ullAvailPhys);
#elif defined(_SC_AVPHYS_PAGES)
    const auto pages = sysconf(_SC_AVPHYS_PAGES);
    return pages > 0 ? static_cast<size_t>(pages) * static_cast<size_t>(sysconf(_SC_PAGESIZE)) : 0;
#else
    return static_cast<size_t>(sysconf(_SC_PHYS_PAGES)) * static_cast<size_t>(sysconf(_SC_PAGESIZE));
#endif
}
bool pressure_border(Fluid fluid) { return fluid == Fluid::air || uses_co2_eos(fluid); }
State start(GridView grid, Topology topology, bool plane, bool legacy, bool asymmetric,
            std::array<View, 2> outlets, std::array<Fluid, 2> fluids, Options &options, Output &out) {
    options.poll();
    State s;
    s.grid = grid;
    s.shape = {grid.nx, grid.ny, grid.nz};
    out.shape = s.shape;
    s.topology = topology;
    s.plane = plane;
    s.sou = plane || options.sou;
    s.legacy = legacy;
    s.asymmetric = asymmetric;
    require(grid.nx >= 2 && grid.ny >= 2 && (plane ? grid.nz == 1 : grid.nz >= 2), "invalid active grid");
    const auto variables = options.check_budget(grid, outlets, {pressure_border(fluids[0]), pressure_border(fluids[1])});
    out.diagnostics["variables"] = static_cast<double>(variables);
    out.diagnostics["max_flow_dof_per_side"] = options.max_flow_dof_per_side;
    options.memory_bytes = std::min({options.memory_bytes, size_t(2) << 30, available() / 4});
    if (options.memory_bytes < (size_t(1) << 20) + s.count() * 32768)
        throw Failure{"resource_limit", "assembly and Krylov workspace"};
    for (auto &f : s.field)
        f.resize(s.count());
    return s;
}
template <class Input>
void init_side(State &s, size_t j, const Input &in, View inlet, View outlet) {
    auto &a = s.sides[j];
    a.fluid = in.fluid;
    a.direction = in.direction;
    a.pin = in.inlet_pressure;
    a.tin = in.inlet_temperature;
    a.u = in.inlet_velocity;
    require(a.u > 0., "positive forward inlet speed required");
    a.uses_true_h = uses_co2_eos(a.fluid);
    a.has_pressure_border = pressure_border(a.fluid);
    a.inlet = a.uses_true_h ? EnthalpyEOS{}.adjoint_transport(a.fluid, a.tin, a.pin)
                            : PropertyEvaluator{}.transport(a.fluid, a.tin, a.pin);
    a.opening = copy(inlet);
    a.outlet = copy(outlet);
    const View width[] = {s.grid.dx, s.grid.dy, s.grid.dz};
    for (size_t k = 0; k < 3; ++k)
        a.widths[k] = copy(width[a.axes[k]]);
    if (a.direction % 2)
        std::reverse(a.widths[1].begin(), a.widths[1].end());
}
void apply(State &s, const Options &options, Values &total, Output &out) {
    const size_t n = s.count();
    const auto original = std::array<Values, 2>{s.field[2], s.field[3]};
    for (const auto &[name, x] : options.overrides) {
        const auto it = std::find(field_names.begin(), field_names.end(), name);
        require(it != field_names.end() && x.size() == n && options.source != "prepared",
                "invalid research field");
        s.field[it - field_names.begin()] = x;
    }
    for (size_t f = 0; f < s.field.size(); ++f) {
        require(s.field[f].size() == n, "design extent");
        for (double v : s.field[f])
            require(std::isfinite(v) && (v > 0. || (f == 1 && v == 0.)), "nonphysical design field");
        if (options.return_fields)
            out.fields.emplace(field_names[f], s.field[f]);
    }
    total.resize(n);
    for (size_t p = 0; p < n; ++p) {
        total[p] = s.field[2][p] + s.field[3][p];
        require(total[p] < 1., "porosity sum");
        if (s.legacy)
            require(std::abs(s.field[2][p] - s.sides[0].split * total[p]) < 1e-12 &&
                        s.field[4][p] == s.field[5][p] && s.field[6][p] == s.field[7][p],
                    "legacy requires shared geometry and fixed split");
    }
    for (size_t j = 0; j < 2; ++j) {
        auto &a = s.sides[j];
        a.capacity_gradient.assign(n, 0.);
        if (options.fixed_mass[j]) {
            double before = 0., after = 0.;
            for (size_t i = 0; i < a.widths[0].size(); ++i)
                for (size_t k = 0; k < a.widths[2].size(); ++k) {
                    const auto p = a.physical({i, 0, k}, s.shape);
                    // Density, depth and taper cancel from the capacity ratio.
                    const double weight = a.profile[i * a.widths[2].size() + k] * a.widths[0][i] * a.widths[2][k];
                    before += weight * original[j][p];
                    after += weight * s.field[2 + j][p];
                    a.capacity_gradient[p] = weight;
                }
            require(after > 0., "no inlet capacity");
            // The 2D solver uses unit depth. Apply its profile scale after SIMPLE.
            a.mass_flow_set = a.inlet.rho * a.u * before;
            a.u *= before / after;
            for (double &d : a.capacity_gradient)
                d *= -a.u / after;
        }
        a.u += options.u_shift[j];
        require(a.u > 0. && std::isfinite(a.u), "invalid inlet speed");
        out.diagnostics[j ? "u_in_B" : "u_in_A"] = a.u;
    }
}
bool cancelled(void *arg) {
    const auto *opt = static_cast<Options *>(arg);
    return opt->cancel && opt->cancel->load(std::memory_order_relaxed);
}
template <class Control>
bool configure_capture(Control &c, const State &s, Options &opt, AdjointEosCapture &capture) {
    const bool real = s.sides[0].uses_true_h || s.sides[1].uses_true_h;
    require(opt.valid_preconditioner() && (real || opt.preconditioner == "frozen"), "invalid thermal preconditioner");
    if (real) {
        capture.cancel = opt.cancel;
        c.cancel = AdjointEosCapture::cancelled;
        c.context = &capture;
        c.enthalpy.skip_final_heos_refresh = false;
    } else {
        c.cancel = cancelled;
        c.context = &opt;
    }
    return real;
}
void capture_energy(State &s, size_t j, const SidePhysics &physics, Values h, Values k,
                    AdjointEosCapture &capture, Output &out) {
    auto &a = s.sides[j];
    a.energy_relation = physics.eos_energy() ? "eos_h_TP" : "integral_cp_T";
    a.pressure_source_flow = s.plane || a.air() || a.local_pressure_transport ? "local" : "inlet";
    a.pressure_source_nu = physics.current_flow_pressure_heat_transfer() ? "local" : "inlet";
    a.pressure_source_h = "local";
    a.eos_backend = physics.eos_energy() ? "heos" : "model";
    a.exact_final = capture.exact_energy && (!capture.transport[j].hits || capture.locked);
    a.h = std::move(h);
    a.cp = std::move(capture.cp[j]);
    a.kf_actual = std::move(k);
    a.k = a.kf_actual;
    if (!a.exact_final || s.t[j].size() != s.count() || a.h.size() != s.count() || a.cp.size() != s.count() ||
        a.k.size() != s.count() || a.report.size() != s.count() || a.hv.size() != s.count() ||
        !(a.pref > 0.) || !std::isfinite(a.pref))
        throw Failure{"primal_not_stationary", "incomplete exact energy state"};
    const std::string suffix = j ? "_B" : "_A";
    const auto [t_min, t_max] = std::minmax_element(s.t[j].begin(), s.t[j].end());
    const auto [p_min, p_max] = std::minmax_element(a.report.begin(), a.report.end());
    out.diagnostics["temperature_min_K" + suffix] = *t_min;
    out.diagnostics["temperature_max_K" + suffix] = *t_max;
    out.diagnostics["pressure_min_Pa" + suffix] = *p_min;
    out.diagnostics["pressure_max_Pa" + suffix] = *p_max;
    out.meta["energy_relation" + suffix] = a.energy_relation;
    out.meta["pressure_source_flow" + suffix] = a.pressure_source_flow;
    out.meta["pressure_source_nu" + suffix] = a.pressure_source_nu;
    out.meta["pressure_source_h" + suffix] = a.pressure_source_h;
    out.meta["eos_backend" + suffix] = a.eos_backend;
    out.diagnostics["exact_final" + suffix] = a.exact_final;
    out.diagnostics["mass_flow_set" + suffix] = a.mass_flow_set;
    out.diagnostics["local_pressure_transport" + suffix] = a.local_pressure_transport;
    out.diagnostics["exact_coupled_polish"] = capture.locked;
    auto record = [&](const std::string &name, const AdjointEosCapture::Table &t) {
        out.meta[name + "_shape" + suffix] = std::to_string(t.nt) + "x" + std::to_string(t.np);
        out.diagnostics[name + "_builds" + suffix] = static_cast<double>(t.builds);
        out.diagnostics[name + "_hits" + suffix] = static_cast<double>(t.hits.load());
        out.diagnostics[name + "_misses" + suffix] = static_cast<double>(t.misses.load());
        out.diagnostics[name + "_switches" + suffix] = static_cast<double>(t.switches);
    };
    record("energy_table", capture.energy[j]);
    record("transport_table", capture.transport[j]);
}
void finish(State &s, const Options &opt, Output &out, State *snapshot) {
    opt.poll();
    if (snapshot) {
        *snapshot = std::move(s);
        return;
    }
    evaluate(s, opt, out);
}
template <class Work> Output run(Work work) {
    Output out;
    try {
        work(out);
    } catch (const Failure &e) {
        out.status = e.status;
        out.reason = e.reason;
    } catch (const PropertyDerivativeError &e) {
        out.status = e.status;
        out.reason = e.what();
    } catch (const std::bad_alloc &) {
        out.status = "resource_limit";
        out.reason = "allocation failed";
    } catch (const std::invalid_argument &e) {
        out.status = "unsupported_mode";
        out.reason = e.what();
    } catch (const std::exception &e) {
        out.status = "primal_not_stationary";
        out.reason = e.what();
    }
    if (out.status != "ok") {
        out.gradients.clear();
        out.partial.clear();
        out.partial_reference.clear();
        out.values.clear();
    }
    return out;
}
void check(bool converged, bool clipped, Output &out) {
    out.diagnostics["pressure_clipped"] = clipped;
    if (clipped)
        throw Failure{"nonsmooth", "pressure clipped"};
    if (!converged)
        throw Failure{"primal_not_stationary", "forward solve did not converge"};
}
} // namespace

Output capture(Full2DProblem p, Full2DControl c, const Options &input, State *snapshot) {
    return run([&](Output &out) {
        Options opt = input;
        auto s = start(p.grid, p.topology, true, !p.sides[0].hx_area.size, p.asymmetric,
                       {p.sides[0].outlet_geometry, p.sides[1].outlet_geometry},
                       {p.sides[0].fluid, p.sides[1].fluid}, opt, out);
        require(c.flow.massflux_inlet, "2D mass flux inlet required");
        s.strict = p.thermal_mode == Full2DThermalMode::temperature;
        s.ref_length = p.reference_cell_length;
        s.field[8] = copy(p.solid_conductivity);
        s.field[9] = copy(p.cell_length);
        for (size_t j = 0; j < 2; ++j) {
            auto &a = s.sides[j];
            const auto &b = p.sides[j];
            a.axes = b.direction < 2 ? Index{1, 0, 2} : Index{0, 1, 2};
            init_side(s, j, b, b.inlet_geometry, b.outlet_geometry);
            if (b.fluid == Fluid::sco2)
                out.diagnostics[j ? "sco2_nu_multiplier_B" : "sco2_nu_multiplier_A"] = p.sco2_nu_multiplier;
            a.profile = copy(b.inlet_profile);
            a.slip_x = copy(b.outlet_u_fraction);
            a.split = j ? 1. - p.split_a : p.split_a;
            a.ratio = {b.side_area_density, b.side_hydraulic_diameter, b.reference_area_density,
                       b.reference_hydraulic_diameter};
            s.field[4 + j] = copy(s.legacy ? p.area_density : b.hx_area);
            s.field[6 + j] = copy(s.legacy ? p.hydraulic_diameter : b.hx_diameter);
            const auto &sf = opt.plane_sf[j];
            require(sf.size() == s.count() || sf.size() == 1, "plane side scale");
            for (size_t i = 0; i < a.widths[0].size(); ++i)
                for (size_t l = 0; l < a.widths[1].size(); ++l) {
                    const auto q = a.physical({i, l, 0}, s.shape), k = i * a.widths[1].size() + l;
                    s.field[2 + j][q] = s.legacy ? p.total_porosity[q] * a.split : b.hx_porosity[q];
                    const double sk = s.field[12 + j][q] = opt.plane_sk[j],
                                 sc = s.field[10 + j][q] = sf.size() == 1 ? sf[0] : sf[q];
                    const double K = (b.permeability.size ? b.permeability[k] : b.row_permeability[l]) / sk;
                    const double F = (b.forchheimer.size ? b.forchheimer[k] : b.row_forchheimer[l]) / sc;
                    if (!j) {
                        s.field[0][q] = K;
                        s.field[1][q] = F;
                    } else
                        require(std::abs(K - s.field[0][q]) <= 1e-11 * K &&
                                    std::abs(F - s.field[1][q]) <= 1e-11 * F,
                                "inconsistent side drag");
                }
        }
        Values total, ratio(s.count());
        apply(s, opt, total, out);
        std::array<Values, 2> ks, fs, kff, rows_k, rows_f;
        if (!opt.overrides.empty()) {
            p.spatial_geometry = true;
            p.total_porosity = view(total);
            p.solid_conductivity = view(s.field[8]);
            p.cell_length = view(s.field[9]);
            p.area_density = view(s.field[4]);
            p.hydraulic_diameter = view(s.field[6]);
            for (size_t q = 0; q < s.count(); ++q)
                ratio[q] = s.field[6][q] / s.field[9][q];
            p.nu_geometry_ratio = view(ratio);
        }
        for (size_t j = 0; j < 2; ++j) {
            auto &b = p.sides[j];
            auto &a = s.sides[j];
            b.inlet_velocity = a.u;
            if (opt.overrides.empty())
                continue;
            if (!s.legacy) {
                b.hx_porosity = view(s.field[2 + j]);
                b.hx_area = view(s.field[4 + j]);
                b.hx_diameter = view(s.field[6 + j]);
            }
            const auto cross = a.widths[0].size(), stream = a.widths[1].size();
            ks[j].resize(s.count());
            fs[j].resize(s.count());
            kff[j].resize(s.count());
            rows_k[j].resize(stream);
            rows_f[j].resize(stream);
            for (size_t i = 0; i < cross; ++i)
                for (size_t l = 0; l < stream; ++l) {
                    const auto q = a.physical({i, l, 0}, s.shape), k = i * stream + l;
                    kff[j][q] = (s.legacy ? .5 * total[q] : s.field[2 + j][q]) * a.inlet.k;
                    ks[j][k] = s.field[0][q] * s.field[12 + j][q];
                    fs[j][k] = s.field[1][q] * s.field[10 + j][q];
                    rows_k[j][l] += ks[j][k] / cross;
                    rows_f[j][l] += fs[j][k] / cross;
                }
            p.fluid_conductivity[j] = view(kff[j]);
            b.permeability = view(ks[j]);
            b.forchheimer = view(fs[j]);
            b.row_permeability = view(rows_k[j]);
            b.row_forchheimer = view(rows_f[j]);
            b.seed_permeability = rows_k[j][0];
            b.seed_forchheimer = rows_f[j][0];
        }
        AdjointEosCapture trace;
        const bool real = configure_capture(c, s, opt, trace);
        require(real == (p.thermal_mode == Full2DThermalMode::true_h), "inconsistent 2D energy relation");
        c.progress = nullptr;
        c.residual = nullptr;
        s.shooting = c.pressure_shooting;
        // The true-h driver has no Richardson pass. Keep its full pair balance gate.
        auto r = real ? solve_full_2d(p, c) : solve_full_2d_coarse(p, c);
        // The coarse driver stops before Richardson and the combined report gate.
        const auto *model = std::get_if<ModelHResult2D>(&r.thermal.result);
        const bool coarse = r.outer_converged && r.flow[0].result.converged && r.flow[1].result.converged &&
                            r.envelope[0].valid && r.envelope[1].valid && (!model || model->audit.passed);
        opt.poll();
        check(real ? r.converged : coarse, r.flow[0].result.pressure_clip_hits || r.flow[1].result.pressure_clip_hits, out);
        s.t = std::move(r.thermal.temperature);
        out.diagnostics["outer_iterations"] = static_cast<double>(r.iterations);
        for (size_t j = 0; j < 2; ++j) {
            auto &a = s.sides[j];
            auto &f = r.flow[j];
            a.taper = f.taper_flux_scale;
            a.mass_flow_set *= a.taper;
            a.pref = f.reference_pressure;
            a.p = std::move(f.pressure);
            a.report = std::move(r.thermal.pressure[j]);
            a.velocity = {std::move(f.u), std::move(f.v), {}};
            a.mass = {std::move(r.thermal.mass_x[j]), std::move(r.thermal.mass_y[j]), {}};
            a.rho = std::move(f.density);
            a.mu = std::move(f.viscosity);
            a.hv = std::move(r.thermal.hv[j]);
            if (real)
                capture_energy(s, j, resolve_full_2d_physics(p)[j], std::move(j ? r.thermal.h_b : r.thermal.h_a),
                               std::move(r.thermal.actual_conductivity[j]), trace, out);
            else
                a.k = std::move(r.thermal.conductivity[j]);
        }
        finish(s, opt, out, snapshot);
    });
}

Output capture(Full3DInput p, Full3DControl c, const Options &input, State *snapshot) {
    return run([&](Output &out) {
        Options opt = input;
        auto &g = p.geometry;
        auto s = start(g.grid, p.topology, false, !p.a.hx_area.size, g.asymmetric,
                       {p.a.outlet_opening, p.b.outlet_opening}, {p.a.fluid, p.b.fluid}, opt, out);
        require(p.solve_b && c.variable_rho_cp && c.conservative && c.simple.massflux_inlet,
                "3D two-sided conservative flow required");
        for (auto source : p.sources)
            require(!source.size, "source terms unsupported");
        s.strict = (s.legacy && g.asymmetric) || (p.a.fluid == Fluid::water && p.b.fluid == Fluid::water);
        s.ref_length = g.reference_cell_length;
        s.ref_diameter = g.reference_hydraulic_diameter;
        s.field[0] = copy(g.permeability);
        s.field[1] = copy(g.forchheimer);
        s.field[8] = copy(g.solid_conductivity);
        s.field[9] = copy(g.cell_length);
        for (size_t j = 0; j < 2; ++j) {
            auto &a = s.sides[j];
            const auto &b = j ? p.b : p.a;
            for (size_t k = 0; k < 3; ++k)
                a.axes[k] = static_cast<size_t>(b.solver_axes[k]);
            init_side(s, j, b, b.inlet_opening, b.outlet_opening);
            if (b.fluid == Fluid::sco2)
                out.diagnostics[j ? "sco2_nu_multiplier_B" : "sco2_nu_multiplier_A"] = b.sco2_nusselt_multiplier;
            a.local_pressure_transport = !j && b.fluid == Fluid::sco2 && c.sco2_local_pressure_a;
            require(snapshot || !a.local_pressure_transport, "3D local pressure transport");
            a.profile = a.opening;
            a.ratio = b.heat_transfer_geometry;
            a.dispersion = std::max(0., b.dispersion);
            s.field[2 + j] = copy(j ? g.epsilon_b : g.epsilon_a);
            a.split = s.field[2 + j][0] / g.epsilon[0];
            s.field[4 + j] = copy(s.legacy ? g.area_density : b.hx_area);
            s.field[6 + j] = copy(s.legacy ? g.hydraulic_diameter : b.hx_diameter);
            s.field[10 + j] = b.forchheimer_scale_field.size ? copy(b.forchheimer_scale_field)
                                                             : Values(s.count(), b.forchheimer_scale);
            s.field[12 + j].assign(s.count(), b.permeability_scale);
        }
        Values total;
        apply(s, opt, total, out);
        if (!opt.overrides.empty()) {
            g.spatial = true;
            g.epsilon = view(total);
            g.epsilon_a = view(s.field[2]);
            g.epsilon_b = view(s.field[3]);
            g.permeability = view(s.field[0]);
            g.forchheimer = view(s.field[1]);
            g.area_density = view(s.field[4]);
            g.hydraulic_diameter = view(s.field[6]);
            g.solid_conductivity = view(s.field[8]);
            g.cell_length = view(s.field[9]);
            if (!s.legacy)
                g.asymmetric = s.field[2] != s.field[3];
        }
        for (size_t j = 0; j < 2; ++j) {
            auto &b = j ? p.b : p.a;
            b.inlet_velocity = s.sides[j].u;
            if (opt.overrides.empty())
                continue;
            if (!s.legacy) {
                b.hx_area = view(s.field[4 + j]);
                b.hx_diameter = view(s.field[6 + j]);
            }
            b.forchheimer_scale = 1.;
            b.forchheimer_scale_field = view(s.field[10 + j]);
            b.permeability_scale = s.field[12 + j][0];
            for (double v : s.field[12 + j])
                require(v == b.permeability_scale, "3D permeability scale is scalar");
        }
        AdjointEosCapture trace;
        const bool real = configure_capture(c, s, opt, trace);
        c.progress = nullptr;
        c.outer_iteration = nullptr;
        s.shooting = c.pressure_shooting;
        c.simple.second_order_upwind = s.sou;
        if (s.sou)
            c.simple.ordering = Simple3DOrdering::natural;
        auto r = solve_full_3d(p, c);
        opt.poll();
        check(r.converged, r.flow[0].last.pressure_clip_hits || r.flow[1].last.pressure_clip_hits, out);
        s.t = std::move(r.thermal.temperature);
        out.diagnostics["outer_iterations"] = static_cast<double>(r.outer.size());
        for (size_t j = 0; j < 2; ++j) {
            auto &a = s.sides[j];
            auto &f = r.flow[j];
            a.pref = f.pressure_reference;
            a.p = std::move(f.pressure);
            a.report = std::move(r.thermal.pressure[j]);
            a.slip_x = std::move(f.outlet_u_fraction);
            a.slip_z = std::move(f.outlet_w_fraction);
            a.velocity = {std::move(f.u), std::move(f.v), std::move(f.w)};
            a.mass = std::move(r.thermal.mass[j]);
            a.rho = std::move(f.density);
            a.mu = std::move(f.viscosity);
            a.hv = std::move(r.thermal.hv[j]);
            if (real)
                capture_energy(s, j, resolve_full_3d_physics(p, c)[j], std::move(r.thermal.enthalpy[j]),
                               std::move(r.thermal.actual_conductivity[j]), trace, out);
            else
                a.k = std::move(r.thermal.conductivity[j]);
        }
        finish(s, opt, out, snapshot);
    });
}

Output solve(Full2DProblem p, Full2DControl c, const Options &input) {
    return capture(p, c, input, nullptr);
}
Output solve(Full3DInput p, Full3DControl c, const Options &input) {
    return capture(p, c, input, nullptr);
}
} // namespace tpmshx::adjoint
