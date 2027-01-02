#include "adjoint/residual.hpp"

namespace tpmshx::adjoint {
using namespace model_h_coupled;
namespace {
Values values(const Row &row) {
    Values result;
    result.reserve(row.size());
    for (const auto &x : row)
        result.push_back(x.v);
    return result;
}
Scalar inlet_flux(const Mesh &m, const CoupledSideView &side, const Row &k, const Values &t, size_t p,
                  size_t axis, int sign) {
    const auto c = m.coord(p);
    const double opening = side.opening(m.patch(axis, c));
    const double h = m.width[axis][c[axis]], dt = t[p] - side.boundary.inlet_temperature;
    const auto g = 2. * k[p] * m.face_area(axis, c) * opening / h;
    if (!side.strict_boundary || m.count[axis] == 1 || !opening)
        return g * dt;
    const auto q = m.neighbor(p, axis, -sign);
    const double hn = m.width[axis][m.coord(q)[axis]];
    // Both resistance normalizers cancel in these ratios.
    const auto rp = h / k[p], rn = hn / k[q];
    const auto den = 2. * h * rp + (3. * h + hn) * rn;
    return g * ((1. + h * (rp + rn) / den) * dt + h * rp / den * (t[p] - t[q]));
}
} // namespace
void System::thermal_rows() {
#ifdef TPMSHX_ADJOINT_TRUE_H_ROWS
    if (uses_true_h()) {
        true_h_rows();
        return;
    }
#endif
    const Mesh m(state.grid);
    const size_t n = m.cells();
    std::array<Values, 3> t;
    std::array<CoupledSideView, 2> sides{};
    std::array<Values, 2> hv, k;
    std::array<std::array<Values, 3>, 2> mass;
    Values solid(n);
    Row ks(n);
    for (auto &v : t)
        v.resize(n);
    for (size_t p = 0; p < n; ++p) {
        for (size_t j = 0; j < 3; ++j)
            t[j][p] = temperature(j, p).v;
        ks[p] = field(8, p);
        solid[p] = ks[p].v;
    }
    for (size_t j = 0; j < 2; ++j) {
        const auto &a = state.sides[j];
        const auto &f = flow[j];
        auto &side = sides[j];
        side.fluid = a.fluid;
        side.cp = &model_h_coefficients(a.fluid);
        hv[j] = values(f.hv);
        k[j] = values(f.k);
        side.hv = view(hv[j]);
        side.conductivity = view(k[j]);
        side.boundary = {a.direction, a.tin, {}, view(a.opening), {}};
        side.second_order = !(state.plane && state.strict && j == 1);
        side.strict_boundary = state.strict;
        for (size_t d = 0; d < 3; ++d) {
            mass[j][d] = state.plane && d == 2 ? Values(2 * n, 0.) : values(f.mass[d]);
            side.mass[d] = view(mass[j][d]);
        }
    }
    CoupledModelHSystem system(state.grid, sides[0], sides[1], view(solid), {}, {});
    const TemperatureStateView temps{{t[0].data(), n}, {t[1].data(), n}, {t[2].data(), n}};
    const auto ledger = system.evaluate_ledger(temps);
    if (!ledger.boundary_complete)
        throw Failure{"nonsmooth", "unknown inflow"};
    residual.segment(thermal, system.dof()) = -system.pack_residual(ledger);
    system.assemble_exact_jacobian(temps);
    inner_t = system.active_jacobian().transpose();
    for (int r = 0; r < inner_t.outerSize(); ++r) {
        double scale = 0.;
        for (Matrix::InnerIterator it(inner_t, r); it; ++it) {
            if (!it.value())
                continue;
            entries.emplace_back(thermal + static_cast<int>(it.row()), thermal + r, it.value());
            scale += std::abs(it.value() * x[thermal + it.row()]);
        }
        defect("thermal", residual[thermal + r], scale);
    }
    const auto dims = state.plane ? 2u : 3u;
    for (size_t j = 0; j < 3; ++j) {
        const auto &conductivity = j == 2 ? ks : flow[j].k;
        for (size_t p = 0; p < n; ++p) {
            if (!(p % 256))
                options.poll();
            const auto c = m.coord(p);
            const int row = thermal + static_cast<int>(3 * p + j);
            if (j < 2) {
                const auto v = m.volume(c) * (t[j][p] - t[2][p]) * flow[j].hv[p];
                add(row, v);
                add(row + 2 - static_cast<int>(j), v, -1.);
                if (j == 0)
                    metrics[6] += m.volume(c) * flow[j].hv[p] * (temperature(j, p) - temperature(2, p));
            }
            for (size_t d = 0; d < dims; ++d) {
                if (m.inside(c, d, 1)) {
                    const auto q = m.neighbor(p, d, 1);
                    const auto g = m.face_area(d, c) / (.5 * m.width[d][c[d]] / conductivity[p] +
                                                        .5 * m.width[d][c[d] + 1] / conductivity[q]);
                    const double dt = t[j][p] - t[j][q];
                    add(row, g, dt);
                    add(thermal + static_cast<int>(3 * q + j), g, -dt);
                }
                if (j == 2)
                    continue;
                const auto &side = sides[j];
                for (int sign : {-1, 1}) {
                    if (!m.inside(c, d, sign) && side.boundary.direction == static_cast<int>(2 * d + (sign > 0)))
                        add(row, inlet_flux(m, side, conductivity, t[j], p, d, sign));
                    if (sign < 0 && c[d])
                        continue;
                    const auto &flux = flow[j].mass[d][m.face(d, p, sign)];
                    if (!flux.v && flux.terms.empty())
                        continue;
                    Index fc = c;
                    fc[d] += sign > 0;
                    const auto face = reconstruct_face_derivative(m, side, view(t[j]), d, fc, flux.v);
                    if (face.unknown_inflow)
                        throw Failure{"nonsmooth", "unknown inflow"};
                    if (m.inside(c, d, sign)) {
                        const auto &a = state.sides[j];
                        const bool active = std::abs(flux.v) > 1.e-13 * a.u * a.inlet.rho * m.face_area(d, c);
                        branch("thermal_upwind", flux.v >= 0., std::abs(flux.v), active);
                        if (face.limiter >= 0)
                            branch("thermal_minmod", face.limiter, face.limiter_margin, active);
                        ++out.diagnostics[face.count > 1 ? "thermal_reconstructed" : "thermal_first_order"];
                    }
                    const double enthalpy = model_enthalpy(face.temperature, *side.cp);
                    add(row, flux, sign * enthalpy);
                    if (m.inside(c, d, sign)) {
                        const auto next = m.neighbor(p, d, sign);
                        add(thermal + static_cast<int>(3 * next + j), flux, -sign * enthalpy);
                    }
                }
            }
        }
        if (j < 2)
            objectives(j, sides[j], t[j]);
    }
}
} // namespace tpmshx::adjoint
