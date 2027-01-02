#include "adjoint/residual.hpp"
#include "tpmshx/result_metrics.hpp"

namespace tpmshx::adjoint {
namespace rm = result::metrics;
using result::arithmetic::Tensor;
namespace {
Tensor tensor(const Values &v) {
    Tensor t({v.size()});
    t.values = v;
    return t;
}

// true_h_rows differentiates the same face powers and exchanges as the residual.
// Check the replay before reporting the captured powers with the result reducer.
void enthalpy_objectives(System &sys, size_t j, const model_h_coupled::CoupledSideView &side,
                         result::Diagnostics &diag) {
    if (!sys.initialized) {
        const auto &s = sys.state;
        const auto &a = s.sides[j];
        auto mass = side.mass;
        for (size_t d = 0; d < (s.plane ? 2u : 3u); ++d)
            mass[d] = view(a.mass[d]);
        const auto powers = enthalpy_boundary_power(s.grid, view(a.h), mass, side.inlet(0), true);
        std::array<Tensor, 6> planes;
        std::vector<result::Array> faces;
        for (size_t i = 0; i < powers.size(); ++i) {
            planes[i] = tensor(powers[i]);
            faces.push_back(planes[i].array());
        }
        const double duty = rm::plane_duty(faces, diag);
        const double scale = std::max(1., std::abs(duty));
        sys.defect(j ? "metric_B" : "metric_A", sys.metrics[j].v - duty, scale);
        sys.metrics[j].v = duty;
        if (!j) {
            const Mesh mesh(s.grid);
            double exchange = 0.;
            for (size_t p = 0; p < mesh.cells(); ++p)
                exchange += a.hv[p] * (s.t[0][p] - s.t[2][p]) * mesh.volume(mesh.coord(p));
            sys.defect("metric_A", sys.metrics[6].v - exchange, scale);
            sys.metrics[6].v = exchange;
        }
    }
    if (j == 1) {
        const double qa = sys.metrics[0].v, scale = std::max(1., std::abs(qa));
        const double net = qa + sys.metrics[1].v, exchange = qa - sys.metrics[6].v;
        auto &d = sys.out.diagnostics;
        d["energy_net"] = net;
        d["energy_A_minus_exchange"] = exchange;
        d["energy_balance"] = std::abs(net) / scale;
        d["energy_exchange_balance_A"] = std::abs(exchange) / scale;
        if (!sys.initialized && !(d["energy_balance"] <= 1.e-8 && d["energy_exchange_balance_A"] <= 1.e-8))
            throw Failure{"primal_not_stationary", "true-h energy balance"};
    }
}
} // namespace
void System::objectives(size_t j, const model_h_coupled::CoupledSideView &side, const Values &t) {
    const auto &a = state.sides[j];
    const auto &f = flow[j];
    const Mesh m(state.grid), flow_mesh(f.grid);
    const size_t axis = a.axes[1];
    const bool reverse = a.direction % 2 != 0;
    result::Diagnostics diag{};
    // Take reported values from the captured faces. Differentiate the live replay.
    if (uses_true_h()) {
        enthalpy_objectives(*this, j, side, diag);
    } else {
        std::array<Tensor, 6> powers;
        std::vector<result::Array> faces;
        auto &duty = metrics[j];
        const size_t dims = state.plane ? 2 : 3;
        for (size_t d = 0; d < dims; ++d)
            for (int sign : {-1, 1}) {
                auto &power = powers[2 * d + (sign > 0)];
                power = Tensor({m.line_count(d)});
                for (size_t k = 0; k < m.line_count(d); ++k) {
                    const auto p = m.line_start(d, k) + (sign > 0 ? (m.count[d] - 1) * m.stride[d] : 0);
                    auto c = m.coord(p);
                    c[d] += sign > 0;
                    const auto face = m.face(d, p, sign);
                    const auto &mass = f.mass[d][face];
                    const double saved = initialized ? mass.v : a.mass[d][face];
                    if (!saved && mass.terms.empty())
                        continue;
                    const auto fd = model_h_coupled::reconstruct_face_derivative(m, side, view(t), d, c, saved);
                    if (fd.unknown_inflow)
                        throw Failure{"nonsmooth", "outlet backflow"};
                    const double h = model_enthalpy(fd.temperature, *side.cp);
                    power.values[k] = (state.plane ? 1. : sign) * saved * h;
                    duty.add(mass, -sign * h);
                    const double dh = model_heat_capacity(fd.temperature, *side.cp);
                    for (int b = 0; b < fd.count; ++b)
                        duty.add(temperature(j, fd.cells[b]), -sign * mass.v * dh * fd.weights[b]);
                }
                faces.push_back(power.array());
            }
        duty.v = state.plane ? rm::staggered_power_duty_2d({faces[0], faces[1], faces[2], faces[3]}, diag)
                             : rm::plane_duty(faces, diag);
    }

    const auto count = m.line_count(axis);
    Tensor outlet({count}), weights({count});
    Scalar sum, flowing;
    for (size_t k = 0; k < count; ++k) {
        const auto p = m.line_start(axis, k) + (reverse ? 0 : (m.count[axis] - 1) * m.stride[axis]);
        const auto face = m.face(axis, p, reverse ? -1 : 1);
        const auto &flux = f.mass[axis][face];
        const auto w = reverse ? -flux : flux;
        outlet.values[k] = t[p];
        weights.values[k] = initialized ? flux.v : a.mass[axis][face];
        if (w.v > 0. && (!state.plane || a.outlet[k] > 0.)) {
            sum += w * temperature(j, p);
            flowing += w;
        }
    }
    if (!(flowing.v > 0.))
        throw Failure{"nonsmooth", "no flowing outlet"};
    auto &tout = metrics[4 + j];
    tout = sum / flowing;
    const double replayed_outlet = tout.v;
    tout.v = state.plane ? rm::outlet_temperature_2d(outlet.array(), weights.array(), tensor(a.outlet).array(),
                                                     reverse, diag)
                         : rm::outlet_temperature_3d(outlet.array(), weights.array(), reverse, diag);
    if (uses_true_h() && !initialized)
        defect(j ? "metric_B" : "metric_A", replayed_outlet - tout.v, tout.v);

    const auto nx = f.grid.nx, nz = f.grid.nz, ny = f.grid.ny;
    Tensor in({nx, nz}), outlet_open({nx, nz});
    in.values = a.opening;
    outlet_open.values = a.outlet;
    const auto areas = rm::port_weights(tensor(a.widths[0]).array(), tensor(a.widths[2]).array(), in.array(),
                                        outlet_open.array(), diag);
    auto &dp = metrics[2 + j];
    for (size_t end = 0; end < 2; ++end) {
        const size_t b = end ? ny - 1 : 0, l = end ? ny - 2 : 1;
        const auto ratio =
            rm::pressure_ratio(tensor({a.widths[1][b]}).array(), tensor({a.widths[1][l]}).array(), diag);
        const double r = ratio.values[0];
        Tensor first({nx, nz}), second({nx, nz});
        Scalar gauge;
        double area = 0.;
        for (size_t k = 0; k < count; ++k) {
            const auto sample = [&](size_t y, double scale) {
                const auto p = flow_mesh.line_start(1, k) + y * nz;
                const auto pressure = variable(f.pressure + static_cast<int>(p));
                gauge.add(pressure, scale * areas[end].values[k]);
                if (state.plane) {
                    const auto q = a.physical(flow_mesh.coord(p), state.shape);
                    return a.report[q] + (pressure.v - a.p[p]);
                }
                return pressure.v;
            };
            first.values[k] = sample(b, 1. + r);
            second.values[k] = sample(l, -r);
            area += areas[end].values[k];
        }
        const auto face = rm::pressure_face(first.array(), second.array(), ratio.array(), diag);
        const double sign = end ? -1. : 1.;
        dp.v += sign * rm::weighted_mean(face.array(), areas[end].array(), diag);
        dp.add(gauge, sign / area);
    }
}
} // namespace tpmshx::adjoint
