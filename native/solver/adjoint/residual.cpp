#include "adjoint/residual.hpp"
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
        if (a.air())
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
    auto &peak = out.diagnostics["replay_" + key];
    if (!std::isfinite(value) || !std::isfinite(scale))
        throw Failure{"primal_not_stationary", key};
    peak = std::max(peak, std::abs(value) / std::max(std::abs(scale), 1.e-300));
}
void System::branch(const char *name, int choice, double margin, bool active) {
    auto &d = out.diagnostics;
    const std::string key(name);
    ++d[key + "_" + std::to_string(choice)];
    const auto min_key = key + "_margin";
    if (!d.count(min_key) || d[min_key] > margin)
        d[min_key] = margin;
    out.branches = (out.branches ^ static_cast<unsigned>(choice + 1)) * 1099511628211ULL;
    if (active)
        out.active = (out.active ^ static_cast<unsigned>(choice + 1)) * 1099511628211ULL;
    else
        ++d[key + "_roundoff"];
    if (margin == 0. && options.branch_policy == "reject")
        throw Failure{"nonsmooth", key};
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
Scalar nusselt(System &sys, const Side &a, const Scalar &re, const Scalar &pr, const Scalar &dh,
               const Scalar &L) {
    const auto t = sys.state.topology;
    const auto row = t == Topology::diamond ? 0 : 1;
    const double raw = fluid_nusselt(a.fluid, t, std::max(re.v, 1.), pr.v, L.v, dh.v);
    const double floor = nusselt_floor(a.fluid);
    sys.branch("Re_floor", re.v < 1., std::abs(re.v - 1.));
    sys.branch("Nu_floor", raw < floor, std::abs(raw - floor));
    Scalar nu(std::max(raw, floor));
    if (raw > floor) {
        if (re.v > 1.)
            nu.add(re, raw * (a.air() ? mc::nu_air[row][1] : mc::nu_water[row][1]) / re.v);
        if (a.air()) {
            const double b = raw * mc::nu_air[row][2];
            nu.add(dh, b / dh.v);
            nu.add(L, -b / L.v);
        } else
            nu.add(pr, raw / (3. * pr.v));
    }
    return nu;
}
} // namespace
void System::properties(size_t j) {
    auto &f = flow[j];
    const auto &a = state.sides[j];
    const auto n = state.count();
    const Mesh m(f.grid);
    const auto dims = state.plane ? 2u : 3u;
    const std::string suffix = j ? "_B" : "_A";
    const auto u = u0(j);
    const auto pref = a.air() ? variable(f.end - 1) : Scalar(a.pref);
    PropertyEvaluator props;
    Scalar sum_rho, sum_mu, sum_t;
    double volume = 0.;
    Row kf(n), pr(n);
    f.eps.resize(n);
    f.rho.resize(n);
    f.mu.resize(n);
    f.drag.resize(n);
    f.permeability.resize(n);
    for (size_t p = 0; p < n; ++p) {
        const auto c = m.coord(p);
        const auto q = a.physical(c, state.shape);
        const auto t = temperature(j, q), pressure = variable(f.pressure + static_cast<int>(p)) + pref;
        const auto v = props.transport(a.fluid, t.v, a.pin);
        if (a.air() && pressure.v <= mc::pressure_floor_pa)
            throw Failure{"nonsmooth", "pressure floor"};
        auto &mu = f.mu[p];
        mu = viscosity(a.fluid, t, v.mu);
        auto &rho = f.rho[p];
        if (a.air())
            rho = pressure / (mc::envelope_r_air * t);
        else {
            rho = Scalar(v.rho);
            rho.add(t, -mc::water_density[1] - 2. * mc::water_density[2] * (t.v - mc::model_h_water[3]));
        }
        defect("rho" + suffix, rho.v - a.rho[p], rho.v);
        defect("mu" + suffix, mu.v - a.mu[p], mu.v);
        f.eps[p] = state.legacy ? field(2, q) + field(3, q) : 2. * field(2 + j, q);
        f.permeability[p] = field(0, q) * field(12 + j, q);
        f.drag[p] = field(1, q) * field(10 + j, q);
        const double vol = m.volume(c);
        if (state.plane) {
            const Scalar outer = a.air() ? pressure * mc::air_molar_mass / (mc::gas_constant * t) : rho;
            sum_rho += outer * vol;
            kf[q] = a.inlet.k;
            pr[q] = a.inlet.pr;
        } else {
            kf[q] = v.k;
            kf[q].add(t, a.air() ? v.k * mc::air_conductivity[2] / t.v : mc::water_conductivity[1]);
            pr[q] = a.air() ? Scalar(mc::pr_air) : v.cp * mu / kf[q];
        }
        sum_t += t * vol;
        sum_mu += mu * vol;
        volume += vol;
    }
    // Normalize the extra mean row. Its elimination gives the exact rank-one update.
    if (state.plane) {
        const int row = variables - 2 + static_cast<int>(j);
        const double scale = a.inlet.rho / a.inlet.mu;
        const Scalar mean = sum_rho / sum_mu / scale;
        if (!initialized)
            x[row] = mean.v;
        const auto eq = variable(row) - mean;
        residual[row] = eq.v;
        add(row, eq);
        f.mean_ratio = variable(row) * scale;
    }
    if (a.air()) {
        Scalar eq = pref - a.pin;
        if (state.shooting) {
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
        add(f.end - 1, eq);
        residual[f.end - 1] = eq.v;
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
    Scalar correction = 1.;
    if (state.legacy && state.asymmetric) {
        const auto reduced = [&](size_t offset) {
            const auto area = reference(2 + 4 * j + offset);
            auto diameter = reference(3 + 4 * j + offset);
            if (!state.plane && diameter.v < 1.e-12)
                diameter = 1.e-12;
            const Scalar re = a.inlet.rho * u * diameter / a.inlet.mu;
            return area * nusselt(*this, a, re, a.inlet.pr, diameter, reference(0)) / diameter;
        };
        const auto den = reduced(2);
        if (den.v > 0.)
            correction = reduced(0) / den;
    }
    for (size_t p = 0; p < n; ++p) {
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
                defect("mass_face" + suffix, flux.v - a.mass[axis][idx], a.inlet.rho * a.u * m.face_area(d, c));
            }
        }
        const auto speed = root(speed2) + 1.e-12;
        const auto dh = field(6 + j, q);
        const auto re = (state.plane ? f.mean_ratio : f.rho[p] / f.mu[p]) * speed * dh;
        const auto nu = nusselt(*this, a, re, pr[q], dh, field(9, q));
        f.hv[q] = field(4 + j, q) * nu * kf[q] / dh * correction;
        f.k[q] = field(2 + j, q) * kf[q] + a.dispersion * a.inlet.rho * a.inlet.cp * u * reference(1);
        defect("hv" + suffix, f.hv[q].v - a.hv[q], f.hv[q].v);
        defect("kff" + suffix, f.k[q].v - a.k[q], f.k[q].v);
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
