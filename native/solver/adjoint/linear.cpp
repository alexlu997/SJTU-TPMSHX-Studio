#include "adjoint/residual.hpp"
#include "tpmshx/adjoint_lu.h"
#include <algorithm>
#include <memory>

namespace tpmshx::adjoint {
namespace {
using Dense = Eigen::MatrixXd;
struct Budget {
    System &sys;
    size_t reserved, peak = 0, live = 0;
    size_t remaining() const {
        sys.options.poll();
        if (live + reserved >= sys.options.memory_bytes)
            throw Failure{"resource_limit", "solver memory ceiling"};
        return sys.options.memory_bytes - reserved - live;
    }
    void check(int status, const tpmshx_superlu_result &info) {
        peak = std::max(peak, live + info.peak_bytes);
        auto &d = sys.out.diagnostics;
        d["lu_peak_bytes"] = static_cast<double>(peak);
        d["reserved_bytes"] = static_cast<double>(reserved);
        d["peak_bytes_bound"] = static_cast<double>(reserved + peak);
        if (status == TPMSHX_SUPERLU_ALLOCATION)
            throw Failure{"resource_limit", "COLAMD allocation or fill ceiling"};
        if (status || info.info)
            throw Failure{"linear_failed", "SuperLU factor or solve failed"};
    }
};
class Factor {
    Budget &budget;
    std::unique_ptr<tpmshx_lu, decltype(&tpmshx_lu_free)> factor{nullptr, tpmshx_lu_free};
    Vector row, col;
    Vector border, response;
    double pivot = 0.;
    Vector back(Vector b) const {
        tpmshx_superlu_result info{};
        b.array() *= row.array();
        const int status = tpmshx_lu_solve_many(factor.get(), 1, b.data(), budget.remaining(), &info);
        budget.check(status, info);
        ++budget.sys.out.diagnostics["backsolves"];
        b.array() *= col.array();
        return b;
    }

  public:
    Factor(Budget &b, const Matrix &mat, const std::string &name, bool air = false) : budget(b) {
        const int n = static_cast<int>(mat.rows()) - air;
        Matrix core = mat.topLeftCorner(n, n);
        core.prune(0.);
        core.makeCompressed();
        row = Vector::Zero(n);
        col = Vector::Zero(n);
        for (int j = 0; j < n; ++j)
            for (Matrix::InnerIterator it(core, j); it; ++it)
                row[it.row()] = std::max(row[it.row()], std::abs(it.value()));
        if (!row.allFinite() || row.minCoeff() <= 0.)
            throw Failure{"linear_failed", "empty row"};
        row = row.cwiseInverse();
        for (int j = 0; j < n; ++j) {
            for (Matrix::InnerIterator it(core, j); it; ++it) {
                it.valueRef() *= row[it.row()];
                col[j] = std::max(col[j], std::abs(it.value()));
            }
            if (!col[j])
                throw Failure{"linear_failed", "empty column"};
            col[j] = 1. / col[j];
            for (Matrix::InnerIterator it(core, j); it; ++it)
                it.valueRef() *= col[j];
        }
        tpmshx_lu *raw = nullptr;
        size_t fill = 0;
        tpmshx_superlu_result info{};
        const auto limit = budget.sys.options.benchmark ? 32000000u : 16000000u;
        const int status =
            tpmshx_lu_factor(n, static_cast<int>(core.nonZeros()), core.outerIndexPtr(), core.innerIndexPtr(),
                             core.valuePtr(), limit, budget.remaining(), &raw, &fill, &info);
        factor.reset(raw);
        budget.check(status, info);
        budget.live += info.outstanding_bytes;
        auto &d = budget.sys.out.diagnostics;
        d["nnz_" + name] = static_cast<double>(core.nonZeros());
        d["fill_" + name] = static_cast<double>(fill);
        if (air) {
            // Eliminate the scalar p_ref after factoring the sparse MAC block.
            border = Vector(mat.bottomLeftCorner(1, n).transpose());
            response = back(Vector(mat.topRightCorner(n, 1)));
            pivot = mat.coeff(n, n) - border.dot(response);
            if (!std::isfinite(pivot) || std::abs(pivot) < 1.e-14)
                throw Failure{"linear_failed", "pressure border"};
        }
    }
    Vector solve(const Vector &rhs) const {
        const auto n = row.size();
        Vector x = back(rhs.head(n));
        if (border.size()) {
            const double y = (rhs[n] - border.dot(x)) / pivot;
            x -= response * y;
            x.conservativeResize(n + 1);
            x[n] = y;
        }
        return x;
    }
};

template <class Operator, class Precondition>
Vector fgmres(const Vector &rhs, const Operator &apply, const Precondition &precondition, const Options &options,
              int &steps) {
    const auto n = rhs.size();
    const int restart = std::min(32, options.max_steps);
    Dense v(n, restart + 1), z(n, restart), h(restart + 1, restart);
    Vector x = Vector::Zero(n), g(restart + 1), cs(restart), sn(restart);
    const double tolerance = rhs.norm() * std::min(1.e-13, options.rtol * .01);
    Vector r = rhs;
    while (steps < options.max_steps && r.norm() > tolerance) {
        h.setZero();
        g.setZero();
        g[0] = r.norm();
        v.col(0) = r / g[0];
        int k = 0;
        for (; k < restart && steps < options.max_steps;) {
            options.poll();
            z.col(k) = precondition(v.col(k));
            Vector w = apply(z.col(k));
            for (int pass = 0; pass < 2; ++pass) {
                for (int i = 0; i <= k; ++i) {
                    const double alpha = v.col(i).dot(w);
                    h(i, k) += alpha;
                    w.noalias() -= alpha * v.col(i);
                }
            }
            h(k + 1, k) = w.norm();
            if (h(k + 1, k) > 0.)
                v.col(k + 1) = w / h(k + 1, k);
            for (int i = 0; i < k; ++i) {
                const double a = h(i, k), b = h(i + 1, k);
                h(i, k) = cs[i] * a + sn[i] * b;
                h(i + 1, k) = cs[i] * b - sn[i] * a;
            }
            const double length = std::hypot(h(k, k), h(k + 1, k));
            if (!(length > 0.))
                throw Failure{"linear_failed", "FGMRES breakdown"};
            cs[k] = h(k, k) / length;
            sn[k] = h(k + 1, k) / length;
            h(k, k) = length;
            g[k + 1] = -sn[k] * g[k];
            g[k] *= cs[k];
            ++steps;
            ++k;
            if (std::abs(g[k]) <= tolerance)
                break;
        }
        const Vector y = h.topLeftCorner(k, k).triangularView<Eigen::Upper>().solve(g.head(k));
        x.noalias() += z.leftCols(k) * y;
        r = rhs - apply(x);
        if (!r.allFinite())
            throw Failure{"linear_failed", "nonfinite Arnoldi residual"};
    }
    return x;
}
class Schur {
    const System &sys;
    std::array<std::unique_ptr<Factor>, 2> flow;
    std::array<Matrix, 2> bt, ct;
    Matrix dt;
    Factor heat;

  public:
    explicit Schur(Budget &b) : sys(b.sys), heat(b, sys.inner_t, "inner") {
        const int nt = sys.variables - sys.thermal;
        dt = sys.jacobian_t.bottomRightCorner(nt, nt);
        for (size_t j = 0; j < 2; ++j) {
            const auto &f = sys.flow[j];
            const int n = f.end - f.begin;
            flow[j] = std::make_unique<Factor>(b, sys.jacobian_t.block(f.begin, f.begin, n, n), j ? "B" : "A",
                                               sys.state.sides[j].air());
            bt[j] = sys.jacobian_t.block(sys.thermal, f.begin, nt, n);
            ct[j] = sys.jacobian_t.block(f.begin, sys.thermal, n, nt);
        }
    }
    Vector solve(const Vector &rhs, int &steps) const {
        Vector reduced = rhs.tail(dt.rows());
        for (size_t j = 0; j < 2; ++j) {
            const auto &f = sys.flow[j];
            reduced -= bt[j] * flow[j]->solve(rhs.segment(f.begin, f.end - f.begin));
        }
        auto apply = [&](const Vector &x) {
            Vector y = dt * x;
            for (size_t j = 0; j < 2; ++j)
                y -= bt[j] * flow[j]->solve(ct[j] * x);
            return y;
        };
        auto precondition = [&](const Vector &x) {
            Vector y = x;
            y.head(sys.inner_t.rows()) = heat.solve(x.head(sys.inner_t.rows()));
            return y;
        };
        const auto t = fgmres(reduced, apply, precondition, sys.options, steps);
        Vector result(sys.variables);
        result.tail(t.size()) = t;
        for (size_t j = 0; j < 2; ++j) {
            const auto &f = sys.flow[j];
            result.segment(f.begin, f.end - f.begin) =
                flow[j]->solve(rhs.segment(f.begin, f.end - f.begin) - ct[j] * t);
        }
        return result;
    }
};
} // namespace

void linear(System &sys) {
    const auto n = sys.state.count();
    Budget budget{sys, (size_t(1) << 20) + n * 32768};
    std::unique_ptr<Factor> direct;
    std::unique_ptr<Schur> schur;
    if (sys.options.backend == "lu") {
        if (sys.variables > 6000)
            throw Failure{"resource_limit", "full LU is a small-grid reference"};
        direct = std::make_unique<Factor>(budget, sys.jacobian_t, "full");
    } else
        schur = std::make_unique<Schur>(budget);
    auto &out = sys.out;
    for (const auto &obj : sys.options.objectives) {
        sys.options.poll();
        Vector g = Vector::Zero(sys.variables + sys.inputs);
        for (size_t k = 0; k < sys.metrics.size(); ++k)
            for (auto t : sys.metrics[k].terms)
                g[t.col] += obj.weights[k] * t.d;
        const Vector rhs = g.head(sys.variables);
        const double norm = rhs.norm();
        Vector residual = rhs, lambda = Vector::Zero(sys.variables);
        int steps = 0;
        double err = norm ? 1. : 0.;
        for (int pass = 0; pass < 4 && err > sys.options.rtol; ++pass) {
            lambda += direct ? direct->solve(residual) : schur->solve(residual, steps);
            residual = rhs - sys.jacobian_t * lambda;
            err = residual.norm() / norm;
        }
        out.diagnostics["linear_" + obj.id] = err;
        out.diagnostics["iterations_" + obj.id] = steps;
        auto &maximum = out.diagnostics["linear_residual"];
        maximum = std::max(maximum, err);
        if (!std::isfinite(err) || err > sys.options.rtol)
            throw Failure{"linear_failed", "coupled transpose residual"};
        const Vector grad = g.tail(sys.inputs) - sys.design_t * lambda;
        if (!grad.allFinite())
            throw Failure{"linear_failed", "nonfinite sensitivity"};
        auto &fields = out.gradients[obj.id];
        for (size_t k = 0; k < reference_names.size(); ++k)
            out.partial_reference[obj.id][reference_names[k]] = grad[field_names.size() * n + k];
        for (size_t k = 0; k < field_names.size(); ++k) {
            const auto name = (k >= 10 ? "d_" : std::string{}) + field_names[k];
            fields[name] = Values(grad.data() + k * n, grad.data() + (k + 1) * n);
        }
        for (size_t j = 0; j < 2; ++j) {
            const double du = grad[sys.inputs - 2 + j];
            out.partial[obj.id][j] = du;
            auto &eps = fields[field_names[2 + j]];
            for (size_t p = 0; p < n; ++p)
                eps[p] += du * sys.state.sides[j].capacity_gradient[p];
        }
    }
}
} // namespace tpmshx::adjoint
