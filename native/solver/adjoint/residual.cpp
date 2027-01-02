#include "adjoint/residual.hpp"
#include "drivers/full_3d_internal.hpp"
#include "tpmshx/enthalpy_eos.hpp"
#include "tpmshx/model_coefficients.hpp"
#include <algorithm>
#include <numeric>

namespace tpmshx::adjoint {
namespace mc = model_coefficients;
System::System(const State &s, const Options &o, Output &result) : state(s), options(o), out(result) {
    const auto n = s.count();
    std::vector<double> values;
    const auto next = [&]() { return static_cast<int>(values.size()); };
    for (size_t j = 0; j < 2; ++j) {
        auto &f = flow[j];
        const auto &a = s.sides[j];
        const auto &w = a.widths;
        f.grid = {w[0].size(), w[1].size(), w[2].size(), view(w[0]), view(w[1]), view(w[2])};
        const Mesh m(f.grid);
        f.begin = next();
        for (size_t d = 0; d < (s.plane ? 2u : 3u); ++d) {
            f.index[d].assign(a.velocity[d].size(), -1);
            for (size_t k = 0; k < n; ++k) {
                const auto c = m.coord(k);
                if (!m.inside(c, d, 1) && !(d == 1 && a.outlet[m.patch(1, c)] > 0.))
                    continue;
                const auto face = m.face(d, k, 1);
                f.index[d][face] = next();
                values.push_back(a.velocity[d][face]);
            }
        }
        f.pressure = next();
        values.insert(values.end(), a.p.begin(), a.p.end());
        if (has_pressure_border(j))
            values.push_back(a.pref);
        f.end = next();
        out.diagnostics[j ? "dof_B" : "dof_A"] = f.end - f.begin;
    }
    thermal = next();
    for (size_t p = 0; p < n; ++p)
        for (const auto &t : s.t)
            values.push_back(t[p]);
    if (s.plane)
        values.resize(values.size() + 2);
    variables = next();
    for (const auto &f : s.field)
        values.insert(values.end(), f.begin(), f.end());
    values.push_back(s.ref_length);
    values.push_back(s.ref_diameter);
    for (const auto &a : s.sides)
        values.insert(values.end(), a.ratio.begin(), a.ratio.end());
    for (const auto &a : s.sides)
        values.push_back(a.u);
    inputs = next() - variables;
    x = Eigen::Map<Vector>(values.data(), next());
}
void System::add(int row, const Scalar &v, double scale) {
    for (const auto &t : v.terms)
        if (t.d != 0.)
            entries.emplace_back(t.col, row, t.d * scale);
}
void System::defect(const std::string &key, double value, double scale) {
    auto &d = out.diagnostics;
    auto &peak = d["replay_" + key];
    const double relative = std::abs(value) / std::max(std::abs(scale), 1.e-300);
    if (!std::isfinite(relative) || !std::isfinite(scale))
        throw Failure{"primal_not_stationary", key};
    auto &count = d["samples_" + key];
    if (!count || relative > peak) {
        peak = relative;
        d["peak_sample_" + key] = count;
        d["peak_scale_" + key] = std::abs(scale);
    }
    ++count;
}
void System::branch(size_t side, const char *name, int choice, double margin, bool active) {
    auto &d = out.diagnostics;
    const std::string key(name);
    ++d[key + "_" + std::to_string(choice)];
    const auto min_key = key + "_margin";
    if (!d.count(min_key) || d[min_key] > margin)
        d[min_key] = margin;
    out.branches = (out.branches ^ static_cast<unsigned>(choice + 1)) * 1099511628211ULL;
    if (!active) {
        ++d[key + "_roundoff"];
        return;
    }
    out.active = (out.active ^ static_cast<unsigned>(choice + 1)) * 1099511628211ULL;
    const auto active_key = key + "_active_margin";
    if (!d.count(active_key) || d[active_key] > margin)
        d[active_key] = margin;
    if (margin == 0. && options.branch_policy == "reject") {
        out.meta["branch"] = key;
        out.meta["side"] = side ? "B" : "A";
        throw Failure{"nonsmooth", key + " side=" + out.meta["side"] + " active_margin=0"};
    }
}
void System::limiter(size_t side, const char *name, const model_h_coupled::FaceDerivative &face, double flux,
                     double roundoff) {
    if (face.limiter < 0)
        return;
    const bool active = std::abs(flux) > roundoff;
    if (active && face.limiter_margin == 0. && options.branch_policy == "reject") {
        out.diagnostics["branch_flux_kg_s"] = flux;
        out.diagnostics["branch_roundoff_kg_s"] = roundoff;
        out.diagnostics["branch_choice"] = face.limiter;
    }
    branch(side, name, face.limiter, face.limiter_margin, active);
}
namespace {
Scalar viscosity(Fluid fluid, const Scalar &t, double value) {
    Scalar mu(value);
    if (fluid == Fluid::air)
        mu.add(t, value * (1.5 / t.v - 1. / (t.v + mc::air_sutherland[2])));
    else {
        const auto &m = mc::water_viscosity;
        const double z = t.v - m[3];
        if (z > m[4])
            mu.add(t, -value * std::log(m[1]) * m[2] / (z * z));
    }
    return mu;
}
Scalar property(double value, const Scalar &t, double dt, const Scalar &p = {}, double dp = 0.) {
    Scalar result(value);
    result.add(t, dt);
    result.add(p, dp);
    return result;
}
} // namespace

Scalar nusselt(System &sys, size_t j, Fluid fluid, const Scalar &re, const Scalar &pr, const Scalar &dh,
               const Scalar &L, double multiplier) {
    const auto t = sys.state.topology;
    const auto row = t == Topology::diamond ? 0 : 1;
    const double r = std::max(re.v, 1.);
    const double raw = fluid_nusselt(fluid, t, r, pr.v, L.v, dh.v, multiplier);
    const double floor = nusselt_floor(fluid);
    sys.branch(j, "Re_floor", re.v < 1., std::abs(re.v - 1.));
    sys.branch(j, "Nu_floor", raw < floor, std::abs(raw - floor));
    if (raw <= floor)
        return floor;
    // Logarithmic slopes of the same correlation that supplied the value.
    double dr, dp = 1. / 3., dg = 0.;
    if (fluid == Fluid::co2) {
        const auto &b = mc::nu_co2[row];
        dr = b[1] + 2. * b[4] * std::log(r / 1.e4);
        dp = b[2];
        dg = b[3];
    } else if (fluid == Fluid::water) {
        dr = mc::nu_water[row][1];
    } else {
        const auto &b = fluid == Fluid::air ? mc::nu_air[row] : mc::nu_sco2[row];
        dr = b[1];
        dg = b[2];
        if (fluid == Fluid::air)
            dp = 0.;
    }
    Scalar nu(raw);
    if (re.v > 1.)
        nu.add(re, raw * dr / r);
    nu.add(pr, raw * dp / pr.v);
    nu.add(dh, raw * dg / dh.v);
    nu.add(L, -raw * dg / L.v);
    return nu;
}

namespace {
// Replay the driver's copy of the raw faces, including the outlet before scaling.
// On a full desktop grid Dm = R_cont/2 and O-I = sum(R_cont)/2. At a stationary
// state, d(gamma) = -sum(dR_cont)/(2 O). With the projection skipped, the change
// to any heat row or objective from using raw faces is a continuity row update.
full3d_detail::Faces replay_projection(System &sys, size_t j, const std::string &suffix) {
    const auto &s = sys.state;
    const auto &a = s.sides[j];
    const auto &eps = s.field[2 + j];
    const Mesh flow(sys.flow[j].grid);
    const auto full = [&](const Values &port) {
        return port.size() == flow.line_count(1) && std::all_of(port.begin(), port.end(), [](double x) {
            return std::abs(x - 1.) <= 1.e-14;
        });
    };
    if (s.legacy || !full(a.opening) || !full(a.outlet) || a.axes[1] != static_cast<size_t>(a.direction / 2))
        throw Failure{"unsupported_mode", "3D true-h MAC requires full desktop ports" + suffix};
    Full3DSide side{};
    side.direction = a.direction;
    for (size_t d = 0; d < 3; ++d)
        side.solver_axes[d] = static_cast<int>(a.axes[d]);
    full3d_detail::Faces velocity;
    for (size_t d = 0; d < 3; ++d) {
        const double sign = d == 1 && a.direction % 2 ? -1. : 1.;
        velocity[a.axes[d]] = full3d_detail::to_real(s.grid, side, view(a.velocity[d]), static_cast<int>(d), sign);
    }
    const auto rho = full3d_detail::to_real(s.grid, side, view(a.rho));
    const auto coefficient = full3d_detail::multiply(view(eps), view(rho));
    MacOutflow rates;
    try {
        rates = mac_outflow(s.grid, a.direction, view(coefficient), velocity);
    } catch (const std::domain_error &e) {
        throw Failure{"nonsmooth", e.what() + suffix};
    }
    auto &d = sys.out.diagnostics;
    d["mass_in" + suffix] = rates.inlet;
    d["mass_out" + suffix] = rates.outlet;
    d["outflow_scale" + suffix] = rates.scale();
    sys.defect("outflow" + suffix, rates.outlet - rates.inlet, rates.inlet);
    detail::balance_outflow(s.grid, a.direction, velocity, coefficient);
    const auto result = MacFaceProjector{}.project_capacity_faces(
        s.grid, view(eps), view(rho), full3d_detail::views(velocity));
    d["mac_skipped" + suffix] = result.info.skipped;
    d["mac_flux_scale" + suffix] = result.flux_scale;
    d["mac_divergence" + suffix] = result.max_divergence;
    sys.branch(j, "mac_projection", !result.info.skipped,
               std::abs(result.max_divergence / result.flux_scale - mac_projection_skip_tolerance));
    if (!result.info.skipped)
        throw Failure{"primal_not_stationary", "active MAC projection" + suffix};
    ThreadPool serial(1);
    return full3d_detail::mass_faces(s.grid, result.velocity, view(eps), rho, serial);
}
} // namespace

void System::properties(size_t j) {
    auto &f = flow[j];
    const auto &a = state.sides[j];
    const auto n = state.count();
    const Mesh m(f.grid);
    const auto dims = state.plane ? 2u : 3u;
    const std::string suffix = j ? "_B" : "_A";
    if (a.local_pressure_transport)
        throw Failure{"unsupported_mode", "3D local pressure transport"};
    const bool coupled = uses_true_h();
    const auto border = has_pressure_border(j);
    auto &meta = out.meta;
    meta["energy_relation" + suffix] = a.energy_relation;
    meta["pressure_source_flow" + suffix] =
        coupled ? a.pressure_source_flow : (state.plane || a.air() ? "local" : "inlet");
    meta["pressure_source_nu" + suffix] =
        coupled ? a.pressure_source_nu : (!state.plane && a.air() ? "local" : "inlet");
    meta["pressure_source_h" + suffix] = a.pressure_source_h;
    meta["eos_backend" + suffix] = a.eos_backend;
    meta["exact_final" + suffix] = a.exact_final ? "true" : "false";
    meta["property_derivative_method"] =
        coupled ? "heos_analytic_rho_h_cp_central_mu_k_model_analytic" : "model_analytic";
    out.diagnostics["exact_final" + suffix] = a.exact_final;
    if (coupled) {
        if (!a.exact_final || a.h.size() != n || a.cp.size() != n || a.kf_actual.size() != n ||
            a.report.size() != n || (a.uses_true_h && !border))
            throw Failure{"primal_not_stationary", "incomplete exact pressure or energy state" + suffix};
        f.h.resize(n);
        f.cp.resize(n);
        f.kf_actual.resize(n);
    }
    // Preserve the selected multiplier before the Nu floor. The native default is one.
    const double multiplier = a.fluid == Fluid::sco2
        ? out.diagnostics.try_emplace("sco2_nu_multiplier" + suffix, 1.).first->second : 1.;
    const auto u = u0(j);
    const auto pref = border ? variable(f.end - 1) : Scalar(a.pref);
    PropertyEvaluator props;
    EnthalpyEOS eos;
    Scalar sum_rho, sum_mu, sum_t;
    double volume = 0.;
    Row kf(n), pr(n), nu_rho(a.uses_true_h ? n : 0), nu_mu(nu_rho.size());
    f.eps.resize(n);
    f.rho.resize(n);
    f.mu.resize(n);
    f.drag.resize(n);
    f.permeability.resize(n);
    for (size_t p = 0; p < n; ++p) {
        if (!(p % 128))
            options.poll();
        const auto c = m.coord(p);
        const auto q = a.physical(c, state.shape);
        const auto t = temperature(j, q), pressure = variable(f.pressure + static_cast<int>(p)) + pref;
        if (a.air() && pressure.v <= mc::pressure_floor_pa)
            throw Failure{"nonsmooth", "pressure floor"};
        auto &mu = f.mu[p];
        auto &rho = f.rho[p];
        const double vol = m.volume(c);
        if (a.uses_true_h) {
            const auto local = eos.evaluate_adjoint_state(a.fluid, t.v, pressure.v);
            const auto inlet = eos.evaluate_adjoint_state(a.fluid, t.v, a.pin);
            f.h[q] = property(local.h, t, local.cp, pressure, local.dh_dP);
            f.cp[q] = property(local.cp, t, local.dcp_dT, pressure, local.dcp_dP);
            f.kf_actual[q] = property(local.k, t, local.dk_dT, pressure, local.dk_dP);
            // Nu always samples the inlet pressure. Only planar flow samples local pressure.
            nu_rho[q] = property(inlet.rho, t, inlet.drho_dT);
            nu_mu[q] = property(inlet.mu, t, inlet.dmu_dT);
            const auto cp = property(inlet.cp, t, inlet.dcp_dT);
            kf[q] = property(inlet.k, t, inlet.dk_dT);
            pr[q] = cp * nu_mu[q] / kf[q];
            rho = state.plane ? property(local.rho, t, local.drho_dT, pressure, local.drho_dP) : nu_rho[q];
            mu = state.plane ? property(local.mu, t, local.dmu_dT, pressure, local.dmu_dP) : nu_mu[q];
        } else {
            const auto v = props.transport(a.fluid, t.v, a.pin);
            mu = viscosity(a.fluid, t, v.mu);
            if (a.air())
                rho = pressure / (mc::envelope_r_air * t);
            else {
                const auto dt = t.v - mc::model_h_water[3];
                rho = property(v.rho, t, -mc::water_density[1] - 2. * mc::water_density[2] * dt);
            }
            if (state.plane) {
                const Scalar outer = a.air() ? pressure * mc::air_molar_mass / (mc::gas_constant * t) : rho;
                sum_rho += outer * vol;
                kf[q] = a.inlet.k;
                pr[q] = a.inlet.pr;
            } else {
                kf[q] = property(v.k, t, a.air() ? v.k * mc::air_conductivity[2] / t.v : mc::water_conductivity[1]);
                pr[q] = a.air() ? Scalar(mc::pr_air) : v.cp * mu / kf[q];
            }
            if (coupled) {
                const auto &b = model_h_coefficients(a.fluid);
                const double cp = model_heat_capacity(t.v, b);
                f.h[q] = property(model_enthalpy(t.v, b), t, cp);
                f.cp[q] = property(cp, t, b[1] + 2. * b[2] * (t.v - b[3]));
                f.kf_actual[q] = kf[q];
            }
            sum_t += t * vol;
            sum_mu += mu * vol;
            volume += vol;
        }
        if (coupled) {
            defect("pressure" + suffix, pressure.v - a.report[q], a.pin);
            defect("h" + suffix, f.h[q].v - a.h[q], f.h[q].v);
            defect("cp" + suffix, f.cp[q].v - a.cp[q], f.cp[q].v);
        }
        defect("rho" + suffix, rho.v - a.rho[p], rho.v);
        defect("mu" + suffix, mu.v - a.mu[p], mu.v);
        f.eps[p] = state.legacy ? field(2, q) + field(3, q) : 2. * field(2 + j, q);
        f.permeability[p] = field(0, q) * field(12 + j, q);
        f.drag[p] = field(1, q) * field(10 + j, q);
    }
    // Normalize the extra mean row. Its elimination gives the exact rank-one update.
    if (state.plane) {
        const int row = variables - 2 + static_cast<int>(j);
        const double scale = a.inlet.rho / a.inlet.mu;
        // The 2D layout reserves both slots. Real-fluid Nu needs no mean.
        const Scalar mean = a.uses_true_h ? Scalar() : sum_rho / sum_mu / scale;
        if (!initialized)
            x[row] = mean.v;
        const auto eq = variable(row) - mean;
        residual[row] = eq.v;
        add(row, eq);
        f.mean_ratio = variable(row) * scale;
    }
    if (border || coupled) {
        Scalar eq = pref - a.pin;
        if (!a.air() || state.shooting) {
            double area = 0.;
            Scalar pin;
            const double r = m.width[1][0] / (m.width[1][0] + m.width[1][1]);
            for (size_t k = 0; k < a.opening.size(); ++k) {
                const auto p = m.line_start(1, k);
                const double w = a.opening[k] * m.face_area(1, m.coord(p));
                const auto idx = f.pressure + static_cast<int>(p);
                area += w;
                pin += w * ((1. + r) * variable(idx) - r * variable(idx + static_cast<int>(m.stride[1])));
            }
            if (!(area > 0.))
                throw Failure{"nonsmooth", "no inlet area" + suffix};
            eq += pin / area;
        } else {
            const Scalar t = state.plane ? Scalar(a.tin) : sum_t / volume;
            const Scalar mu =
                state.plane ? sum_mu / volume : viscosity(a.fluid, t, props.transport(a.fluid, t.v, a.pin).mu);
            const Scalar flux = (state.plane ? a.pin / (mc::envelope_r_air * a.tin) : a.inlet.rho) * u;
            const size_t rows = state.plane ? m.count[1] : 1;
            Scalar drag;
            for (size_t l = 0; l < rows; ++l) {
                Scalar k, cf;
                for (size_t b = 0; b < n / rows; ++b) {
                    const auto p = b * rows + l;
                    k += f.permeability[p];
                    cf += f.drag[p];
                }
                k = k / static_cast<double>(n / rows);
                cf = cf / static_cast<double>(n / rows);
                drag += mu * flux / (k.v > 1.e-16 ? k : Scalar(1.e-16)) + cf * flux * flux;
            }
            const double length = std::accumulate(a.widths[1].begin(), a.widths[1].end(), 0.);
            const Scalar sq =
                a.pin * a.pin - 2. * mc::envelope_r_air * t * drag * length / static_cast<double>(rows);
            if (sq.v > mc::pressure_floor_pa * mc::pressure_floor_pa)
                eq = pref - root(sq);
        }
        if (border) {
            add(f.end - 1, eq);
            residual[f.end - 1] = eq.v;
        }
        defect("anchor" + suffix, eq.v, a.pin);
    }
    for (size_t d = 0; d < dims; ++d) {
        auto &v = f.velocity[d];
        v.resize(f.index[d].size());
        const auto axis = a.axes[d];
        f.mass[axis].resize(a.mass[axis].size());
        for (size_t k = 0; k < v.size(); ++k)
            v[k] = f.index[d][k] < 0 ? Scalar(0.) : variable(f.index[d][k]);
    }
    for (size_t k = 0; k < a.profile.size(); ++k) {
        const auto p = m.line_start(1, k), face = m.face(1, p, -1);
        auto &v = f.velocity[1][face];
        v = u * (a.inlet.rho * a.taper * a.profile[k]) / f.rho[p];
        defect("inlet" + suffix, v.v - a.velocity[1][face], a.u);
    }
    f.hv.resize(n);
    f.k.resize(n);
    const bool projected = coupled && !state.plane;
    const auto projected_faces = projected ? replay_projection(*this, j, suffix) : full3d_detail::Faces{};
    Scalar correction = 1.;
    if (state.legacy && state.asymmetric) {
        const auto reduced = [&](size_t offset) {
            const auto area = reference(2 + 4 * j + offset);
            auto diameter = reference(3 + 4 * j + offset);
            if (!state.plane && diameter.v < 1.e-12)
                diameter = 1.e-12;
            const Scalar re = a.inlet.rho * u * diameter / a.inlet.mu;
            return area * nusselt(*this, j, a.fluid, re, a.inlet.pr, diameter, reference(0), multiplier) / diameter;
        };
        const auto den = reduced(2);
        if (den.v > 0.)
            correction = reduced(0) / den;
    }
    for (size_t p = 0; p < n; ++p) {
        if (!(p % 128))
            options.poll();
        const auto c = m.coord(p);
        const auto q = a.physical(c, state.shape);
        Scalar speed2;
        for (size_t d = 0; d < dims; ++d) {
            const auto &v = f.velocity[d];
            const auto cc = .5 * (v[m.face(d, p, -1)] + v[m.face(d, p, 1)]);
            speed2 += cc * cc;
            for (int sign : {-1, 1}) {
                if (sign < 0 && c[d])
                    continue;
                const auto axis = a.axes[d];
                const auto ep = [&](size_t cell) {
                    return f.rho[cell] * field(2 + j, a.physical(m.coord(cell), state.shape));
                };
                const auto w = m.inside(c, d, sign) ? .5 * (ep(p) + ep(m.neighbor(p, d, sign))) : ep(p);
                Index face = c;
                face[d] += sign > 0;
                const auto idx = a.physical(face, state.shape, static_cast<int>(d));
                auto &flux = f.mass[axis][idx];
                flux = (d == 1 && a.direction % 2 ? -1. : 1.) * w * v[m.face(d, p, sign)] * m.face_area(d, c);
                const double scale = a.inlet.rho * a.u * m.face_area(d, c);
                defect("mass_face" + suffix, flux.v - a.mass[axis][idx], scale);
                if (projected)
                    defect("projected_face" + suffix, projected_faces[axis][idx] - a.mass[axis][idx], scale);
            }
        }
        const auto speed = root(speed2) + (state.plane && a.uses_true_h ? 0. : 1.e-12);
        const auto dh = field(6 + j, q);
        const auto re = a.uses_true_h ? nu_rho[q] * speed * dh / nu_mu[q]
                                     : (state.plane ? f.mean_ratio : f.rho[p] / f.mu[p]) * speed * dh;
        const auto nu = nusselt(*this, j, a.fluid, re, pr[q], dh, field(9, q), multiplier);
        const auto area = field(4 + j, q);
        f.hv[q] = (a.uses_true_h && !state.plane ? area * (nu * kf[q] / dh) : area * nu * kf[q] / dh) * correction;
        if (a.uses_true_h)
            f.k[q] = field(2 + j, q) * f.kf_actual[q];
        else
            f.k[q] = field(2 + j, q) * kf[q] + a.dispersion * a.inlet.rho * a.inlet.cp * u * reference(1);
        defect("hv" + suffix, f.hv[q].v - a.hv[q], f.hv[q].v);
        defect("kff" + suffix, f.k[q].v - a.k[q], f.k[q].v);
        if (coupled)
            defect("actual_kff" + suffix, f.k[q].v - a.kf_actual[q], f.k[q].v);
    }
}
void System::assemble() {
    residual = Vector::Zero(variables);
    entries.clear();
    entries.reserve(state.count() * 260);
    metrics = {};
    for (size_t j = 0; j < 2; ++j) {
        options.poll();
        properties(j);
        momentum(j);
    }
    options.poll();
    thermal_rows();
    Matrix all(variables + inputs, variables);
    all.setFromTriplets(entries.begin(), entries.end());
    all.prune(0.);
    jacobian_t = all.topRows(variables);
    design_t = all.bottomRows(inputs);
    initialized = true;
}
} // namespace tpmshx::adjoint
