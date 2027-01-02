#include "adjoint/residual.hpp"
#include <algorithm>

namespace tpmshx::adjoint {
namespace {
Scalar increment(System &s, size_t j, const Scalar &x, const Scalar &y, const Scalar &z, double dx, double dy,
                 double offset, double flux, double scale, double velocity) {
    auto a = (y - x) / dx, b = (z - y) / dy;
    const auto l = std::abs(a.v), r = std::abs(b.v);
    const int choice = a.v * b.v <= 0. ? 0 : l <= r ? 1 : 2;
    const bool active = std::abs(flux) > scale && std::max(l * dx, r * dy) > 1.e-13 * velocity;
    s.branch(j, "momentum_minmod", choice, choice ? std::min({l, r, std::abs(l - r)}) : std::min(l, r), active);
    if (!choice)
        return 0.;
    return offset * (choice == 1 ? a : b);
}
Scalar correction(System &s, const Mesh &m, size_t j, size_t p, size_t d, size_t axis, const Scalar &lo,
                  const Scalar &hi, double scale, double velocity) {
    const auto w = m.width[axis];
    const size_t i = m.coord(p)[axis], n = w.size;
    const bool staggered = d == axis;
    const auto face = m.face(d, p, -1);
    const size_t stride = m.stride[axis] + (d > axis ? m.stride[axis] / m.count[d] : 0);
    const auto &v = s.flow[j].velocity[d];
    const auto width = [&](int delta) {
        return w[std::clamp(static_cast<int>(i) + delta, 0, static_cast<int>(n) - 1)];
    };
    const auto distance = [&](int offset) {
        return staggered ? width(offset) : .5 * (width(offset) + width(offset + 1));
    };
    const bool both = staggered ? i > 1 && (d == 1 || i + 1 < n) : i > 0 && i + 1 < n;
    Scalar left, right;
    if (lo.v >= 0.) {
        if (i > (staggered ? 2u : 1u))
            left = increment(s, j, v[face - 2 * stride], v[face - stride], v[face], distance(-2), distance(-1),
                             .5 * width(-1), lo.v, scale, velocity);
    } else if (staggered ? i > 1 : both) {
        left = increment(s, j, v[face - stride], v[face], v[face + stride], distance(-1), distance(0),
                         -.5 * width(staggered ? -1 : 0), lo.v, scale, velocity);
    }
    if (hi.v >= 0.) {
        if (both)
            right = increment(s, j, v[face - stride], v[face], v[face + stride], distance(-1), distance(0),
                              .5 * width(0), hi.v, scale, velocity);
    } else if (staggered ? i + 2 <= n : i + 2 < n) {
        right = increment(s, j, v[face], v[face + stride], v[face + 2 * stride], distance(0), distance(1),
                          -.5 * width(staggered ? 0 : 1), hi.v, scale, velocity);
    }
    return lo * left - hi * right;
}
} // namespace

void System::momentum(size_t j) {
    const auto &f = flow[j];
    const auto &a = state.sides[j];
    const std::string suffix = j ? "_B" : "_A";
    const Mesh m(f.grid);
    const auto dims = state.plane ? 2u : 3u;
    const bool coupled = uses_true_h();
    const bool shared_faces = coupled && !state.legacy;
    std::array<Row, 3> mass;
    for (size_t d = 0; d < dims; ++d) {
        mass[d].resize(f.velocity[d].size());
        for (size_t p = 0; p < m.cells(); ++p) {
            if (!(p % 128))
                options.poll();
            const auto c = m.coord(p);
            for (int sign : {-1, 1}) {
                if (sign < 0 && c[d])
                    continue;
                const auto face = m.face(d, p, sign);
                if (shared_faces) {
                    // Use the same unprojected mass and EOS derivatives on both meshes.
                    // SIMPLE uses twice the side porosity and flux per unit area.
                    Index fc = c;
                    fc[d] += sign > 0;
                    const auto idx = a.physical(fc, state.shape, static_cast<int>(d));
                    const double factor = d == 1 && a.direction % 2 ? -2. : 2.;
                    mass[d][face] = f.mass[a.axes[d]][idx] * (factor / m.face_area(d, c));
                    continue;
                }
                const auto next = m.inside(c, d, sign) ? m.neighbor(p, d, sign) : p;
                mass[d][face] = .5 * (f.rho[p] * f.eps[p] + f.rho[next] * f.eps[next]) * f.velocity[d][face];
            }
        }
    }
    for (size_t p = 0; p < m.cells(); ++p) {
        if (!(p % 128))
            options.poll();
        const auto c = m.coord(p);
        Scalar continuity;
        for (size_t d = 0; d < dims; ++d)
            continuity += (mass[d][m.face(d, p, 1)] - mass[d][m.face(d, p, -1)]) * m.face_area(d, c);
        int row = f.pressure + static_cast<int>(p);
        if (c[1] + 1 == m.count[1] && a.outlet[m.patch(1, c)] > 0.) {
            if (coupled && !(f.velocity[1][m.face(1, p, 1)].v > 0.))
                throw Failure{"nonsmooth", "outlet backflow" + suffix};
            const auto pin = variable(row);
            residual[row] = pin.v;
            add(row, pin);
            defect("pin" + suffix, pin.v, a.pin);
            row = f.index[1][m.face(1, p, 1)];
        }
        residual[row] = continuity.v;
        add(row, continuity);
        defect("continuity" + suffix, continuity.v, a.u * a.inlet.rho * f.eps[p].v * m.face_area(1, c));

        for (size_t d = 0; d < dims; ++d) {
            if (!c[d])
                continue;
            const auto face = m.face(d, p, -1);
            const auto l = p - m.stride[d];
            const auto &q = f.velocity[d][face];
            const double wl = .5 * m.width[d][c[d] - 1], wr = .5 * m.width[d][c[d]], area = m.face_area(d, c);
            const auto ec = .5 * (f.eps[l] + f.eps[p]);
            const auto pressure =
                variable(f.pressure + static_cast<int>(p)) - variable(f.pressure + static_cast<int>(l));
            Scalar eq = area * pressure, speed2 = q * q;
            double scale = std::abs(eq.v);
            for (size_t b = 0; b < dims; ++b) {
                if (d != b) {
                    const auto &v = f.velocity[b];
                    const auto cross = .25 * (v[m.face(b, l, -1)] + v[m.face(b, p, -1)] + v[m.face(b, l, 1)] +
                                              v[m.face(b, p, 1)]);
                    speed2 += cross * cross;
                }
                const auto w = m.width[b];
                const double roundoff = 1.e-13 * a.inlet.rho * a.u * m.face_area(b, c);
                Scalar flux[2];
                for (int sign : {-1, 1}) {
                    Scalar neighbor, diff;
                    auto &F = flux[sign > 0];
                    if (b == d) {
                        const auto cell = sign < 0 ? l : p;
                        const auto other = m.face(d, cell, sign);
                        neighbor = f.velocity[d][other];
                        diff = f.mu[cell] / ec * area / w[c[b] - (sign < 0)];
                        F = .5 * (mass[d][face] + mass[d][other]) * area / ec;
                    } else {
                        const double depth = m.width[3 - d - b][c[3 - d - b]];
                        const double h = w[c[b]];
                        F = (wl * mass[b][m.face(b, l, sign)] + wr * mass[b][m.face(b, p, sign)]) * depth / ec;
                        if (m.inside(c, b, sign)) {
                            const auto next = m.neighbor(p, b, sign);
                            neighbor = f.velocity[d][m.face(d, next, -1)];
                            const double hn = w[sign < 0 ? c[b] - 1 : c[b] + 1];
                            const auto conductance = [&](size_t cell) {
                                return 1. / (.5 * h / f.mu[cell] + .5 * hn / f.mu[m.neighbor(cell, b, sign)]);
                            };
                            diff = (wl * conductance(l) + wr * conductance(p)) * depth / ec;
                        } else {
                            double wall = 1.;
                            if (b == 1 && sign > 0)
                                wall -= d == 0 ? a.slip_x[c[0] * m.count[2] + c[2]]
                                               : a.slip_z[c[0] * (m.count[2] + 1) + c[2]];
                            diff = 2. * (wl * f.mu[l] + wr * f.mu[p]) * depth * wall / (h * ec);
                        }
                    }
                    if (!F.terms.empty())
                        branch(j, "momentum_upwind", F.v >= 0., std::abs(F.v), std::abs(F.v) > roundoff);
                    const auto &upwind = sign * F.v >= 0. ? q : neighbor;
                    eq += diff * (q - neighbor) + sign * F * upwind;
                    scale += coupled ? std::abs(diff.v * (q.v - neighbor.v)) + std::abs(F.v * upwind.v)
                                     : (diff.v + std::abs(F.v)) * a.u;
                }
                if (state.sou) {
                    const auto sou = correction(*this, m, j, p, d, b, flux[0], flux[1], roundoff, a.u);
                    eq -= sou;
                    if (coupled)
                        scale += std::abs(sou.v);
                }
            }
            const Scalar speed = root(speed2);
            Scalar drag = (f.mu[l] + f.mu[p]) / (f.permeability[l] + f.permeability[p]);
            branch(j, "darcy_only", speed.v < 1.e-10, std::abs(speed.v - 1.e-10));
            if (speed.v >= 1.e-10)
                drag += .25 * (f.rho[l] + f.rho[p]) * (f.drag[l] + f.drag[p]) * speed;
            const double volume = (wl + wr) * area;
            eq += q * volume * drag;
            const int id = f.index[d][face];
            residual[id] = eq.v;
            add(id, eq);
            scale += volume * drag.v * (coupled ? std::abs(q.v) : a.u);
            if (coupled) {
                // A symmetry plane can have zero transverse forces. Apply the SIMPLE 1e-3
                // component floor to the local drag force at the inlet velocity.
                const double floor = 1.e-3 * volume * drag.v * a.u;
                if (scale < floor)
                    ++out.diagnostics["momentum_scale_floor" + suffix];
                scale = std::max(scale, floor);
            }
            defect("momentum" + suffix, eq.v, scale);
        }
    }
}
} // namespace tpmshx::adjoint
