#include "adjoint/residual.hpp"
#include <iostream>
#include <stdexcept>

namespace {
using namespace tpmshx;
using namespace tpmshx::adjoint;

void check(bool ok, const std::string &what) {
    if (!ok)
        throw std::runtime_error(what);
}

State make_state(bool plane) {
    State s;
    s.plane = plane;
    s.legacy = plane;
    s.shape = {4, 6, plane ? 1u : 2u};
    const auto n = s.count();
    for (auto &field : s.field)
        field.resize(n);
    for (auto &t : s.t)
        t.resize(n, 308.);
    for (size_t j = 0; j < 2; ++j) {
        auto &a = s.sides[j];
        a.fluid = j ? Fluid::co2 : Fluid::sco2;
        a.uses_true_h = a.has_pressure_border = true;
        if (s.legacy)
            a.split = j ? .6 : .4;
        a.axes = j ? Index{1, 0, 2} : Index{0, 1, 2};
        a.direction = j ? 1 : 2;
        for (size_t d = 0; d < 3; ++d) {
            const auto width = s.shape[a.axes[d]];
            a.widths[d].resize(width, .01);
            a.velocity[d].resize(n + n / width);
        }
        a.outlet.resize(n / a.widths[1].size(), 1.);
        a.p.resize(n);
        a.capacity_gradient.resize(n);
        for (size_t q = 0; q < n; ++q) {
            a.h.push_back(340000. + 2500. * std::sin(.37 * q + j));
            a.cp.push_back(30000. + 8000. * std::cos(.61 * q + j));
        }
    }
    return s;
}

// Assemble the transpose independently of the ABI 1 water/air residual builder.
struct Fixture {
    State state;
    Options options;
    Output out;
    System sys;
    Vector rhs;

    explicit Fixture(bool plane = false) : state(make_state(plane)), sys(state, options, out) {
        const int n = static_cast<int>(state.count());
        // One axial flux and one gauge pressure per cell, then p_ref on each side.
        sys.thermal = 2 * (2 * n + 1);
        sys.variables = sys.thermal + 3 * n + (plane ? 2 : 0);
        std::vector<Triplet> jt, frozen;
        auto add = [&](int row, int var, double d) { jt.emplace_back(var, row, d); };
        auto thermal = [&](int row, int var, double d) {
            add(row, var, d);
            frozen.emplace_back(var - sys.thermal, row - sys.thermal, d);
        };
        constexpr double rho = 400., speed = .1, area = 1.e-5, porosity = .8;
        constexpr double mass = speed * area * porosity * rho;
        for (int j = 0; j < 2; ++j) {
            const auto &a = state.sides[j];
            auto &f = sys.flow[j];
            const Mesh m(f.grid);
            f.begin = j * (2 * n + 1);
            f.pressure = f.begin + n;
            f.end = f.pressure + n + 1;
            const int pref = f.end - 1;
            const int stride = static_cast<int>(m.stride[1]);
            const double patch_weight = 1. / a.outlet.size();
            add(pref, pref, 1.);
            for (int p = 0; p < n; ++p) {
                const auto c = m.coord(p);
                const bool exit = c[1] + 1 == m.count[1];
                const int u = f.begin + p, pressure = f.pressure + p;
                f.index[1][m.face(1, p, 1)] = u;
                if (!c[1]) {
                    add(pref, pressure, 1.5 * patch_weight);
                    add(pref, pressure + stride, -.5 * patch_weight);
                }
                if (exit)
                    add(pressure, pressure, 1.);
                else {
                    add(u, u, 30.);
                    add(u, pressure, -1.);
                    add(u, pressure + stride, 1.);
                }
                const int continuity = exit ? u : pressure;
                const auto physical = [&](int cell) {
                    const auto b = m.coord(cell);
                    return j ? static_cast<int>(((state.shape[0] - 1 - b[1]) * state.shape[1] + b[0]) *
                                                state.shape[2] + b[2]) : cell;
                };
                const int q = physical(p), t = sys.thermal + 3 * q + j, solid = t + 2 - j;
                // Linearize m = rho e u A and the energy flux split * m * h at both faces.
                auto face = [&](int cell, double sign) {
                    const int r = physical(cell), y = sys.thermal + 3 * r + j;
                    const double rho_t = -65. - 45. * std::sin(1.39 * r + .7 * j);
                    const double mt = speed * area * porosity * rho_t;
                    const double mp = speed * area * porosity * .0008;
                    const double hp = (1. + 308. * rho_t / rho) / rho;
                    auto flux = [&](int col, double dm) {
                        add(continuity, col, sign * dm);
                        add(t, col, sign * a.split * a.h[r] * dm);
                    };
                    flux(f.begin + cell, mass / speed);
                    flux(f.pressure + cell, mp);
                    flux(pref, mp);
                    flux(y, mt);
                    thermal(t, y, sign * a.split * mass * a.cp[r]);
                    add(t, f.pressure + cell, sign * a.split * mass * hp);
                    add(t, pref, sign * a.split * mass * hp);
                };
                face(p, 1.);
                if (c[1])
                    face(p - stride, -1.);
                thermal(t, t, 2.);
                thermal(t, solid, -2.);
                thermal(solid, t, -2.);
                thermal(solid, solid, 3.);
                const double feedback = 1.2 * std::cos(.83 * q + j);
                add(t, t, feedback);
                add(solid, t, -feedback);
            }
            if (plane) {
                const int mean = sys.variables - 2 + j;
                add(mean, mean, 1.);
                add(mean, sys.thermal + j, .07);
                add(sys.thermal + j, mean, -.05);
            }
        }
        sys.jacobian_t.resize(sys.variables, sys.variables);
        sys.jacobian_t.setFromTriplets(jt.begin(), jt.end());
        sys.inner_t.resize(3 * n, 3 * n);
        sys.inner_t.setFromTriplets(frozen.begin(), frozen.end());
        // With R_z^T = -I padded by zeros, the output exposes every component of lambda.
        sys.design_t.resize(sys.inputs, sys.variables);
        rhs.resize(sys.variables);
        for (int i = 0; i < sys.variables; ++i) {
            sys.design_t.insert(i, i) = -1.;
            rhs[i] = 1. + .3 * std::sin(.7 * i);
            sys.metrics[0].terms.push_back({i, rhs[i]});
        }
        sys.design_t.makeCompressed();
        sys.metrics[1].terms = {{sys.variables, 3.25}, {sys.variables + 14 * n, 1.75},
                                {sys.variables + sys.inputs - 1, -2.}};
        options.objectives = {{"zero", "W", {0., 1.}}, {"probe", "W", {1.}}};
    }

    void use_full_d() {
        const int nt = sys.variables - sys.thermal;
        sys.inner_t = sys.jacobian_t.bottomRightCorner(nt, nt);
    }

    Vector solve() {
        const Matrix jt = sys.jacobian_t, design = sys.design_t, inner = sys.inner_t;
        linear(sys);
        check(!out.has_partial_gradient && (jt - sys.jacobian_t).norm() == 0. &&
                  (design - sys.design_t).norm() == 0. && (inner - sys.inner_t).norm() == 0.,
              "changed exact transpose or frozen block");
        const auto &d = out.diagnostics;
        check(d.at("linear_zero") == 0. && d.at("iterations_zero") == 0. &&
                  out.gradients.at("zero").at("K").front() == 3.25 && out.partial.at("zero")[1] == -2. &&
                  out.partial_reference.at("zero").at("L_ref") == 1.75, "zero RHS direct terms");
        check(d.at("lu_peak_bytes") > 0. && d.at("peak_bytes_bound") <= options.memory_bytes &&
                  d.at("peak_bytes_bound") == d.at("reserved_bytes") + d.at("lu_peak_bytes") &&
                  d.at("backsolves") > 0., "memory or solve accounting");
        if (options.backend != "lu") {
            for (const auto &f : sys.flow) {
                const int core = f.end - f.begin - 1;
                const Matrix block = jt.block(f.begin, f.begin, core, core);
                check(d.at(f.begin ? "nnz_B" : "nnz_A") == block.nonZeros(), "explicit border elimination");
            }
            check(d.at("fill_A") > 0. && d.at("fill_B") > 0. && d.at("fill_thermal") > 0. &&
                      d.at("nnz_thermal") > 0. && d.at("krylov_bytes") > 0., "block diagnostics");
        }
        Vector lambda(sys.variables);
        for (int i = 0; i < sys.variables; ++i)
            lambda[i] = out.gradients.at("probe").at(field_names[i / state.count()])[i % state.count()];
        const Vector residual = rhs - jt * lambda;
        const double error = residual.norm() / rhs.norm();
        check(error <= 1.e-11 && d.at("linear_probe") <= 1.e-11 &&
                  std::abs(error - d.at("linear_probe")) < 1.e-14, "true residual");
        return lambda;
    }

    void expect_failure(const std::string &status, const std::string &reason = {}) {
        try {
            linear(sys);
            check(false, "unexpected success for " + status);
        } catch (const Failure &e) {
            check(e.status == status && e.reason.find(reason) != std::string::npos, e.status + " " + e.reason);
            check(out.has_partial_gradient && out.gradients.empty() && out.partial.empty() &&
                      out.partial_reference.empty(), "partial gradient after " + status);
        }
    }
};

double relative_error(const Vector &actual, const Vector &reference) {
    double maximum = 0.;
    for (int i = 0; i < reference.size(); ++i) {
        const double error = std::abs(actual[i] - reference[i]);
        check(std::isfinite(error) && reference[i] != 0., "invalid component");
        maximum = std::max(maximum, error / std::abs(reference[i]));
    }
    return maximum;
}

void compare(bool plane) {
    Fixture lu(plane), frozen(plane), shift(plane);
    lu.options.backend = "lu";
    shift.options.preconditioner = "continuity_shift";
    const auto reference = lu.solve();
    const double ef = relative_error(frozen.solve(), reference), es = relative_error(shift.solve(), reference);
    const double nf = frozen.out.diagnostics.at("iterations_probe"), ns = shift.out.diagnostics.at("iterations_probe");
    std::cout << (plane ? "2D" : "3D") << " frozen/shift steps " << nf << "/" << ns
              << " component errors " << ef << "/" << es << " true residuals "
              << frozen.out.diagnostics.at("linear_probe") << "/" << shift.out.diagnostics.at("linear_probe") << '\n';
    check(ef <= 1.e-10 && es <= 1.e-10, "componentwise LU parity");
    check(lu.out.meta.at("preconditioner_used") == "none" && lu.out.diagnostics.at("iterations_probe") == 0. &&
              lu.out.diagnostics.at("fill_full") > 0., "direct reference");
    check(frozen.out.meta.at("preconditioner_used") == "frozen" &&
              shift.out.meta.at("preconditioner_used") == "continuity_shift" &&
              shift.out.diagnostics.at("preconditioner_switches") == 0. && ns * 2 <= nf, "thermal acceleration");
}

void restart() {
    Fixture degraded;
    degraded.use_full_d();
    degraded.options.max_steps = 32;
    degraded.expect_failure("linear_failed");
    const auto &d = degraded.out.diagnostics;
    check(d.at("iterations_probe") == 32. && d.at("linear_probe") > 1.e-11 &&
              d.at("preconditioner_switches") == 0., "full D degradation");
    Fixture shifted;
    shifted.options.preconditioner = "continuity_shift";
    shifted.solve();
    // Allow one thermal factor at a time. The next solve must reuse the new factor.
    const auto peak = std::max(d.at("lu_peak_bytes"), shifted.out.diagnostics.at("lu_peak_bytes"));
    Fixture recovered;
    recovered.use_full_d();
    recovered.options.objectives.push_back({"again", "W", {-1.}});
    recovered.options.memory_bytes = static_cast<size_t>(d.at("reserved_bytes") + peak);
    recovered.solve();
    const auto &r = recovered.out.diagnostics;
    std::cout << "full D residual at 32 steps " << d.at("linear_probe") << " switched steps "
              << r.at("iterations_probe") << " residual " << r.at("linear_probe") << " LU peak "
              << r.at("lu_peak_bytes") << " bound " << recovered.options.memory_bytes
              << " backsolves " << r.at("backsolves") << '\n';
    check(r.at("iterations_probe") > 32. && r.at("iterations_probe") <= 80. &&
              r.at("lu_peak_bytes") == peak && r.at("preconditioner_switches") == 1. &&
              recovered.out.meta.at("preconditioner_used") == "continuity_shift", "single switch");
    check(r.at("iterations_again") == shifted.out.diagnostics.at("iterations_probe") &&
              r.at("linear_again") <= 1.e-11, "switch reuse");
    Fixture capped;
    capped.use_full_d();
    capped.options.max_steps = 33;
    capped.expect_failure("linear_failed");
    check(capped.out.diagnostics.at("iterations_probe") == 33. &&
              capped.out.diagnostics.at("preconditioner_switches") == 1., "shared step limit");
    Fixture limited;
    limited.use_full_d();
    limited.options.memory_bytes = static_cast<size_t>(r.at("peak_bytes_bound")) - 1;
    limited.expect_failure("resource_limit", "COLAMD");
    check(limited.out.diagnostics.at("lu_peak_bytes") < peak, "factor allocation ceiling");
    Fixture missing;
    missing.use_full_d();
    missing.state.sides[1].h.clear();
    missing.expect_failure("linear_failed", "missing enthalpy");
    check(missing.out.diagnostics.at("preconditioner_switches") == 1., "switch cleanup");
}

void guards() {
    Fixture zero;
    zero.options.objectives.resize(1);
    linear(zero.sys);
    check(zero.out.diagnostics.at("backsolves") == 0. && zero.out.diagnostics.at("lu_peak_bytes") == 0. &&
              zero.out.gradients.at("zero").at("K").front() == 3.25, "zero RHS without factorization");
    Fixture memory;
    memory.options.memory_bytes = 1024;
    memory.expect_failure("resource_limit");
    Fixture full;
    full.options.backend = "lu";
    full.sys.variables = 6001;
    full.expect_failure("resource_limit");
    Fixture border;
    const int ref = border.sys.flow[0].end - 1;
    border.sys.jacobian_t.col(ref) *= 0.;
    border.expect_failure("linear_failed", "A pressure border");
    Fixture steps;
    steps.options.max_steps = 1;
    steps.expect_failure("linear_failed");
    check(steps.out.diagnostics.at("iterations_probe") == 1. && steps.out.diagnostics.at("linear_zero") == 0.,
          "failure on second RHS");
    std::atomic<bool> token{true};
    Fixture cancelled;
    cancelled.options.preconditioner = "continuity_shift";
    cancelled.options.cancel = &token;
    cancelled.expect_failure("cancelled");
    Fixture fresh;
    fresh.options.cancel = &token;
    token.store(false);
    fresh.solve();
}
} // namespace

int main() {
    try {
        compare(false);
        compare(true);
        restart();
        guards();
    } catch (const Failure &e) {
        std::cerr << e.status << " " << e.reason << '\n';
        return 1;
    } catch (const std::exception &e) {
        std::cerr << e.what() << '\n';
        return 1;
    }
    return 0;
}
