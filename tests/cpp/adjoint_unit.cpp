#include "adjoint/residual.hpp"
#include "tpmshx/adjoint_lu.h"
#include <iostream>
#include <stdexcept>
#include <string>

namespace {
using namespace tpmshx;
using namespace tpmshx::adjoint;
void check(bool passed, const std::string &message) {
    if (!passed)
        throw std::runtime_error(message);
}

void factor_reuse() {
    int ptr[]{0, 2, 5, 7}, row[]{0, 1, 0, 1, 2, 1, 2};
    double value[]{4, 1, -1, 3, 1, 2, 5};
    tpmshx_lu *f = nullptr;
    tpmshx_superlu_result result{};
    size_t fill = 0;
    const size_t cap = 1 << 20;
    auto factor = [&](size_t nnz, size_t bytes) {
        return tpmshx_lu_factor(3, 7, ptr, row, value, nnz, bytes, &f, &fill, &result);
    };
    for (size_t bytes : {1u, 2048u, 4096u}) {
        check(factor(100, bytes) == TPMSHX_SUPERLU_ALLOCATION && !f && !result.outstanding_blocks,
              "allocation guard");
    }
    check(factor(6, cap) == TPMSHX_SUPERLU_ALLOCATION && !f, "input NNZ guard");
    check(factor(7, cap) == TPMSHX_SUPERLU_ALLOCATION && !f && fill > 7, "fill guard");
    check(!factor(100, cap) && f && !result.info && result.outstanding_bytes, "factorization");
    for (double &v : value)
        v = 0.;
    double trial[]{2, 13, 17};
    check(tpmshx_lu_solve_many(f, 1, trial, 1, &result) == TPMSHX_SUPERLU_ALLOCATION, "backsolve guard");
    for (int repeat = 0; repeat < 3; ++repeat) {
        double rhs[]{2, 13, 17, 4, 1, 0};
        check(!tpmshx_lu_solve_many(f, 2, rhs, cap, &result) && !result.info, "two RHS");
        const double expected[]{1, 2, 3, 1, 0, 0};
        for (size_t i = 0; i < 6; ++i)
            check(std::abs(rhs[i] - expected[i]) < 1.e-13, "solution");
    }
    tpmshx_lu_free(f);
    check(!factor(100, cap) && result.info > 0 && !f && !result.outstanding_blocks, "singular cleanup");
    tpmshx_lu_free(nullptr);
}

struct Fixture {
    Values x{.018, .02, .022}, y{.006, .008, .009, .007}, z{.008, .01, .012};
    GridView grid{3, 4, 3, view(x), view(y), view(z)};
    const size_t n = 36;
    Values total = Values(n, .74), a = Values(n, .36), b = Values(n, .38), k = Values(n, 2.e-8),
           cf = Values(n, 350.), ks = Values(n, 4.), L = Values(n, .006), area = Values(n, 650.),
           dh = Values(n, .003);
    Values opening_a = Values(12, 1.), opening_b = Values(9, 1.);
    Full3DInput data{};
    Fixture() {
        for (size_t i = 0; i < n; ++i) {
            k[i] *= 1. + .15 * std::sin(.3 * i);
            cf[i] *= 1. + .05 * std::cos(.4 * i);
        }
        data.geometry = {grid,    view(total), view(a),  view(b), view(k), view(cf), view(ks),
                         view(L), view(area),  view(dh), .006,    .003,    true,     true};
        data.topology = Topology::gyroid;
        data.a.fluid = Fluid::air;
        data.a.direction = 0;
        data.a.solver_axes = {1, 0, 2};
        data.a.inlet_temperature = 350.;
        data.a.inlet_pressure = 2.e5;
        data.a.inlet_velocity = 6.;
        data.a.inlet_rectangle = data.a.outlet_rectangle = {0., .03, 0., .03};
        data.a.inlet_opening = data.a.outlet_opening = view(opening_a);
        data.b.fluid = Fluid::water;
        data.b.direction = 3;
        data.b.solver_axes = {0, 1, 2};
        data.b.inlet_temperature = 320.;
        data.b.inlet_pressure = 2.e6;
        data.b.inlet_velocity = .1;
        data.b.inlet_rectangle = data.b.outlet_rectangle = {0., .06, 0., .03};
        data.b.inlet_opening = data.b.outlet_opening = view(opening_b);
        for (auto *side : {&data.a, &data.b}) {
            side->hx_area = view(area);
            side->hx_diameter = view(dh);
        }
    }
    State state(bool plane, bool sou) const {
        State s;
        const size_t cells = plane ? 12 : n;
        s.grid = grid;
        if (plane) {
            s.grid.nz = 1;
            s.grid.dz = {z.data(), 1};
        }
        s.shape = {3, 4, s.grid.nz};
        s.plane = plane;
        s.sou = sou;
        s.strict = !plane;
        s.topology = data.topology;
        s.ref_diameter = .003;
        s.ref_length = .006;
        s.legacy = s.asymmetric = !sou;
        s.field = {
            k, cf, a, b, area, area, dh, dh, ks, L, Values(n, 1.2), Values(n, 1.3), Values(n, 1.), Values(n, 1.)};
        for (auto &field : s.field)
            field.resize(cells);
        for (size_t j = 0; j < 3; ++j) {
            for (size_t i = 0; i < cells; ++i)
                s.t[j].push_back(340. - 7. * j + 4. * std::sin(i * 1.21 + .4 * j));
            if (j == 2)
                continue;
            auto &side = s.sides[j];
            const auto &in = j ? data.b : data.a;
            side.fluid = in.fluid;
            side.tin = in.inlet_temperature;
            side.pin = in.inlet_pressure;
            side.pref = side.pin - 200.;
            side.inlet = PropertyEvaluator{}.transport(side.fluid, side.tin, side.pin);
            side.u = in.inlet_velocity;
            side.direction = in.direction;
            side.axes = j ? Index{0, 1, 2} : Index{1, 0, 2};
            side.widths = {j ? x : y, j ? y : x, z};
            if (j)
                std::reverse(side.widths[1].begin(), side.widths[1].end());
            side.widths[2].resize(s.grid.nz);
            const auto nx = side.widths[0].size(), nz = s.grid.nz;
            side.opening = side.outlet = side.profile = Values(nx * nz, 1.);
            side.slip_x.resize((nx + 1) * nz, .7);
            side.slip_z.resize(nx * (nz + 1), .6);
            side.dispersion = plane ? 0. : .01;
            side.ratio = {640., .0035, 660., .003};
            for (size_t d = 0; d < (plane ? 2u : 3u); ++d) {
                side.mass[side.axes[d]].resize(cells + cells / side.widths[d].size(),
                                               d == 1 ? (j ? -.1 : .2) : 0.);
                for (size_t i = 0; i < side.mass[side.axes[d]].size(); ++i)
                    side.velocity[d].push_back(side.u *
                                               ((d == 1 ? .95 : 0.) + .31 * std::sin(.23 + 2.21 * i + .37 * d)));
            }
            for (size_t i = 0; i < cells; ++i)
                side.p.push_back(100. + 50. * std::cos(.31 * i));
            side.report = side.p;
            side.rho = side.mu = side.k = side.hv = Values(cells, 1.);
        }
        return s;
    }
};

void contract() {
    Fixture fixture;
    Options options;
    check(options.preconditioner == "frozen" && options.valid_preconditioner(), "frozen default");
    check(options.flow_dof_limit == 14000 && options.total_dof_limit == 38000 && options.cell_limit == 3456 &&
              options.max_flow_dof_per_side == 0., "default budget");
    options.preconditioner = "shift";
    check(!options.valid_preconditioner(), "unknown preconditioner");
    options.preconditioner = "continuity_shift";
    check(options.valid_preconditioner(), "reserved preconditioner");
    const auto pending = solve(fixture.data, Full3DControl{}, options);
    check(pending.status == "unsupported_mode" && pending.gradients.empty(), "no implicit substitution");
    options.preconditioner = "frozen";

    const std::array<View, 2> exits{view(fixture.opening_a), view(fixture.opening_b)};
    const std::array<bool, 2> borders{true, false};
    check(options.check_budget(fixture.grid, exits, borders) == 352 && options.max_flow_dof_per_side == 124.,
          "MAC count with pressure border");
    auto reject = [&](Options limited, const GridView &grid, const char *reason) {
        try {
            limited.check_budget(grid, exits, borders);
            check(false, "budget exceeded");
        } catch (const Failure &error) {
            check(error.status == "resource_limit" && error.reason == reason, error.reason);
        }
    };
    auto limited = options;
    limited.flow_dof_limit = 123;
    reject(limited, fixture.grid, "flow DOF limit");
    limited = options;
    limited.total_dof_limit = 351;
    reject(limited, fixture.grid, "total DOF limit");
    const GridView large{24, 12, 13, {}, {}, {}};
    limited = options;
    limited.cell_limit = 27000;
    reject(limited, large, "cell limit");
    limited.benchmark = true;
    limited.check_budget(large, exits, borders);
    reject(limited, {32, 16, 16, {}, {}, {}}, "flow DOF limit");

    auto state = fixture.state(false, false);
    const auto &water = state.sides[1];
    check(!water.uses_true_h && !water.has_pressure_border && !water.local_pressure_transport &&
              water.h.empty() && water.cp.empty() && water.kf_actual.empty() && water.mass_flow_set == 0. &&
              water.energy_relation == "integral_cp_T" && water.pressure_source_flow == "inlet" &&
              water.pressure_source_nu == "inlet" && water.pressure_source_h == "local" &&
              water.eos_backend == "model" && water.exact_final, "ordinary side defaults");
    Output out;
    System sys(state, options, out);
    check(!sys.uses_true_h() && sys.has_pressure_border(0) && !sys.has_pressure_border(1), "air border");
    check(!sys.uses_continuity_shift(), "frozen thermal preconditioner");
    options.preconditioner = "continuity_shift";
    check(sys.uses_continuity_shift(), "shift request");
    state.sides[1].uses_true_h = state.sides[1].has_pressure_border = true;
    check(sys.uses_true_h() && sys.has_pressure_border(1), "explicit pressure border");

    out.branches = 18446744073709551615ULL;
    out.active = 9007199254740993ULL;
    out.meta["phase"] = "test";
    out.gradients["a"]["K"] = {1.};
    out.partial["a"] = {1., 2.};
    out.partial_reference["a"]["L_ref"] = 1.;
    out.has_partial_gradient = true;
    out.prepare_for_export(false);
    check(out.status == "linear_failed" && !out.has_partial_gradient && out.gradients.empty() &&
              out.partial.empty() && out.partial_reference.empty(), "incomplete gradient");
    check(out.meta.at("phase") == "test" && out.meta.at("branch_fingerprint_str") == "18446744073709551615" &&
              out.meta.at("active_fingerprint_str") == "9007199254740993", "exact fingerprint strings");
}

void residual_dot(bool plane, bool sou) {
    Fixture fixture;
    const State state = fixture.state(plane, sou);
    Output output;
    Options options;
    System sys(state, options, output);
    sys.assemble();
    const Vector x = sys.x;
    const int m = sys.variables;
    const Matrix jt = sys.jacobian_t, bt = sys.design_t;
    Vector w(m), v(x.size());
    for (int i = 0; i < m; ++i)
        w[i] = std::cos(.11 + .41 * i);
    for (int group = 0; group < 3; ++group) {
        for (int i = 0; i < x.size(); ++i) {
            const bool enabled = group == 0 ? i < sys.thermal : group == 1 ? i >= sys.thermal && i < m : i >= m;
            v[i] = enabled ? x[i] * std::sin(.37 + 1.29 * i) : 0.;
        }
        constexpr double h = 1.e-6;
        sys.x = x + h * v;
        sys.assemble();
        const Vector plus = sys.residual;
        sys.x = x - h * v;
        sys.assemble();
        const Vector fd = (plus - sys.residual) / (2. * h);
        const Vector jv = jt.transpose() * v.head(m) + bt.transpose() * v.tail(sys.inputs);
        const std::array<int, 5> offsets{0, sys.flow[1].begin, sys.thermal,
                                         sys.thermal + static_cast<int>(3 * state.count()), m};
        for (size_t i = 1; i < offsets.size(); ++i) {
            const auto b = offsets[i - 1], len = offsets[i] - b;
            const auto diff = (jv - fd).segment(b, len).norm();
            check(diff <= 2.e-7 * fd.segment(b, len).norm() + 1.e-8, "Jv residual block " + std::to_string(i));
        }
        const double transpose = v.head(m).dot(jt * w) + v.tail(sys.inputs).dot(bt * w);
        check(std::abs(w.dot(fd) - transpose) < 2.e-7 * fd.norm() * w.norm(), "independent VJP dot");
    }
}

void invalid_states() {
    Fixture fixture;
    for (bool pressure : {false, true}) {
        auto s = fixture.state(false, true);
        if (pressure)
            s.sides[0].pref = 0.;
        else
            s.sides[0].velocity[1].back() = -1.;
        Options options;
        Output out;
        try {
            System system(s, options, out);
            system.assemble();
            check(false, "invalid state admitted");
        } catch (const Failure &error) {
            check(error.status == "nonsmooth" && error.reason == (pressure ? "pressure floor" : "unknown inflow"),
                  error.reason);
        }
    }
}

void coupled() {
    Fixture fixture;
    Full3DControl c{};
    c.max_outer = 100;
    c.outer_temperature_tolerance = 1.e-12;
    c.model_h_iterations = {0, 1.e-12, 1.e-12};
    c.simple.second_order_upwind = true;
    auto &conv = c.simple.convergence;
    conv.momentum_tolerance = conv.local_mass_tolerance = conv.global_mass_tolerance = 1.e-12;
    Options o;
    o.sou = true;
    o.backend = "fgmres";
    for (size_t k = 0; k < metric_names.size(); ++k) {
        Objective obj;
        obj.id = metric_names[k];
        obj.weights[k] = 1.;
        o.objectives.push_back(obj);
    }
    const auto a = solve(fixture.data, c, o);
    check(a.status == "ok", a.status + " " + a.reason);
    check(a.diagnostics.at("sou") == 1. && a.diagnostics.at("momentum_minmod_1") > 0., "direct SOU");
    o.backend = "lu";
    const auto b = solve(fixture.data, c, o);
    check(b.status == "ok", b.status + " " + b.reason);
    for (const auto &[id, fields] : a.gradients)
        for (const auto &[name, g] : fields) {
            const auto &h = b.gradients.at(id).at(name);
            const auto u = Eigen::Map<const Vector>(g.data(), g.size()),
                       v = Eigen::Map<const Vector>(h.data(), h.size());
            check((u - v).norm() <= 1.e-7 * std::max(u.norm(), v.norm()) + 1.e-11,
                  "LU parity " + id + " " + name);
        }
    o.backend = "auto";
    o.sou = false;
    c.simple.second_order_upwind = false;
    const auto first = solve(fixture.data, c, o);
    check(first.status == "ok" && first.values.at("dP_A") != a.values.at("dP_A"), "FOU vs SOU");
}
} // namespace

int main(int argc, char **argv) {
    try {
        if (argc != 2)
            return 2;
        const std::string suite = argv[1];
        if (suite == "contract")
            contract();
        else if (suite == "lu")
            factor_reuse();
        else if (suite == "vjp") {
            residual_dot(true, true);
            residual_dot(false, false);
            residual_dot(false, true);
            invalid_states();
        } else if (suite == "schur")
            coupled();
        else
            return 2;
    } catch (const std::exception &error) {
        std::cerr << error.what() << '\n';
        return 1;
    } catch (const tpmshx::adjoint::Failure &e) {
        std::cerr << e.status << " " << e.reason << '\n';
        return 1;
    }
    return 0;
}
