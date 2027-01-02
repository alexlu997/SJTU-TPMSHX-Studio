#include "adjoint/residual.hpp"
#include "thermal/enthalpy_jacobian.hpp"

namespace tpmshx::adjoint {
namespace {
Values values(const Row &row) {
    Values v;
    v.reserve(row.size());
    for (const auto &x : row)
        v.push_back(x.v);
    return v;
}

// Keep the forward conductance and differentiate both half-cell resistances.
Scalar conductance(double area, double dl, double dr, const Scalar &kl, const Scalar &kr) {
    const double g = detail::diffusion_conductance(kl.v, kr.v, dl, dr);
    Scalar result(area * g);
    if (g > 0.) {
        result.add(kl, area * g * g * dl / (kl.v * kl.v));
        result.add(kr, area * g * g * dr / (kr.v * kr.v));
    }
    return result;
}
} // namespace

void System::true_h_rows() {
    const size_t n = state.count();
    if (flow[0].h.size() != n || flow[1].h.size() != n)
        throw Failure{"unsupported_mode", "true-h property rows not assembled"};
    const Mesh mesh(state.grid);
    const size_t dims = state.plane ? 2 : 3;
    const int dof = static_cast<int>(3 * n);
    residual.segment(thermal, dof).setZero();
    Values scale(3 * n);
    const auto row = [](size_t j, size_t p) { return static_cast<int>(3 * p + j); };
    const auto scatter = [&](int r, const Scalar &power, double sign) {
        residual[thermal + r] += sign * power.v;
        add(thermal + r, power, sign);
        scale[r] += std::abs(power.v);
    };
    Row solid(n);
    for (size_t p = 0; p < n; ++p)
        solid[p] = field(8, p);
    const auto ks = values(solid);
    std::array<Values, 2> h, cp, k, hv, t;
    std::array<std::array<Values, 3>, 2> mass;
    std::array<enthalpy_detail::EnthalpyJacobianSide, 2> frozen{};
    std::array<model_h_coupled::CoupledSideView, 2> sides{};
    EnthalpyEOS eos;
    for (size_t j = 0; j < 3; ++j) {
        if (j < 2) {
            const auto &a = state.sides[j];
            const auto &f = flow[j];
            auto &side = sides[j];
            t[j].resize(n);
            if (f.cp.size() != n || f.k.size() != n || f.hv.size() != n)
                throw Failure{"unsupported_mode", "true-h property rows not assembled"};
            h[j] = values(f.h);
            cp[j] = values(f.cp);
            k[j] = values(f.k);
            hv[j] = values(f.hv);
            for (size_t d = 0; d < 3; ++d) {
                if (d < dims && f.mass[d].size() != n + mesh.line_count(d))
                    throw Failure{"unsupported_mode", "true-h mass faces not assembled"};
                mass[j][d] = d < dims ? values(f.mass[d]) : Values(2 * n, 0.);
                side.mass[d] = view(mass[j][d]);
            }
            const auto relation = a.uses_true_h ? EnergyRelation::eos_h_TP : EnergyRelation::integral_cp_T;
            const double hin = eos.evaluate_state(a.fluid, a.tin, a.pin, "adjoint inlet", relation, true).enthalpy;
            // The strict scalar stencil uses half a cell at the inlet and one slope at the outlet.
            // Supply h and h_in as its scalar data on both sides, including the integral-cp side.
            side.boundary = {a.direction, hin, {}, view(a.opening), {}};
            side.strict_boundary = side.second_order = true;
            frozen[j] = {view(hv[j]), side.mass, view(h[j]), view(cp[j]), view(k[j]), hin};
        }
        const auto &conductivity = j == 2 ? solid : flow[j].k;
        for (size_t p = 0; p < n; ++p) {
            if (p % 128 == 0)
                options.poll();
            const auto c = mesh.coord(p);
            const int r = row(j, p);
            const auto tp = temperature(j, p);
            if (j < 2) {
                t[j][p] = tp.v;
                const auto exchange = flow[j].hv[p] * (tp - temperature(2, p)) * mesh.volume(c);
                scatter(r, exchange, 1.);
                scatter(row(2, p), exchange, -1.);
                if (j == 0)
                    metrics[6] += exchange;
            }
            for (size_t d = 0; d < dims; ++d) {
                const auto width = mesh.width[d];
                if (mesh.inside(c, d, 1)) {
                    const auto q = mesh.neighbor(p, d, 1);
                    const auto g = conductance(mesh.face_area(d, c), .5 * width[c[d]], .5 * width[c[d] + 1],
                                               conductivity[p], conductivity[q]);
                    const auto power = g * (tp - temperature(j, q));
                    scatter(r, power, 1.);
                    scatter(row(j, q), power, -1.);
                }
                if (j == 2)
                    continue;
                const auto &a = state.sides[j];
                const auto &f = flow[j];
                for (int sign : {-1, 1}) {
                    if (sign < 0 && c[d])
                        continue;
                    const auto &flux = f.mass[d][mesh.face(d, p, sign)];
                    if (!flux.v && flux.terms.empty())
                        continue;
                    const bool interior = mesh.inside(c, d, sign);
                    if (!interior && !flux.v)
                        throw Failure{"nonsmooth", "zero boundary mass flow"};
                    const bool active = std::abs(flux.v) > 1.e-13 * a.u * a.inlet.rho * mesh.face_area(d, c);
                    branch("enthalpy_upwind", flux.v >= 0., std::abs(flux.v), active);
                    Index fc = c;
                    fc[d] += sign > 0;
                    const auto face = model_h_coupled::reconstruct_face_derivative(
                        mesh, sides[j], view(h[j]), d, fc, flux.v);
                    if (face.unknown_inflow)
                        throw Failure{"nonsmooth", "unknown enthalpy inflow"};
                    if (face.limiter >= 0)
                        branch("enthalpy_minmod", face.limiter, face.limiter_margin, active);
                    Scalar hf(face.temperature);
                    for (int b = 0; b < face.count; ++b)
                        hf.add(f.h[face.cells[b]], face.weights[b]);
                    const auto power = flux * hf;
                    scatter(r, power, sign);
                    if (interior)
                        scatter(row(j, mesh.neighbor(p, d, sign)), power, -sign);
                    else
                        metrics[j] -= sign * power;
                }
            }
        }
    }
    // Normalize each equation by its incident powers in W (W/m on a plane).
    constexpr const char *names[]{"thermal_A", "thermal_B", "solid"};
    for (int j = 0; j < 3; ++j) {
        const std::string name = names[j];
        auto &peak = out.diagnostics["replay_" + name];
        for (int r = j; r < dof; r += 3) {
            const double old = peak;
            defect(name, residual[thermal + r], scale[r]);
            if (peak > old || (r == j && old == 0.)) {
                out.diagnostics[name + "_peak_cell"] = r / 3;
                out.diagnostics[name + "_peak_power"] = residual[thermal + r];
                out.diagnostics[name + "_peak_scale"] = scale[r];
            }
        }
    }
    for (size_t j = 0; j < 2; ++j)
        objectives(j, sides[j], t[j]);

    // The Newton block holds P, mass, k and hv fixed. It retains cp and the active SOU stencil.
    options.poll();
    ThreadPool pool(1);
    Eigen::SparseMatrix<double, Eigen::RowMajor> jac;
    enthalpy_detail::build_enthalpy_jacobian_pattern(state.grid, frozen, jac, pool);
    enthalpy_detail::assemble_enthalpy_jacobian(state.grid, frozen, view(ks), true, jac, pool);
    inner_t = jac.transpose();
    inner_t.prune(0.);
}
} // namespace tpmshx::adjoint
