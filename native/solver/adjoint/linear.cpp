#include "adjoint/residual.hpp"
#include "tpmshx/adjoint_lu.h"
#include <algorithm>
#include <memory>

namespace tpmshx::adjoint {
namespace {
using Dense = Eigen::MatrixXd;
constexpr int restart_length = 32;

// The public solver checks the ABI in Options::poll before assembly.
void poll_cancel(const Options &options) {
    if (options.cancel && options.cancel->load(std::memory_order_relaxed))
        throw Failure{"cancelled", "cancel requested"};
}

size_t storage(const Matrix &m) {
    return m.data().allocatedSize() * (sizeof(double) + sizeof(int)) +
           (m.outerSize() + 1 + (m.isCompressed() ? 0 : m.outerSize())) * sizeof(int);
}

struct Budget {
    System &sys;
    size_t reserved, peak = 0, live = 0;
    explicit Budget(System &s) : sys(s) {
        const size_t n = s.variables, nt = n - s.thermal, inputs = s.inputs;
        const size_t k = std::min(restart_length, s.options.max_steps);
        const bool direct = s.options.backend == "lu";
        const size_t basis = direct ? 0 : sizeof(double) * ((2 * k + 1) * nt + (k + 1) * k + 4 * k + 1);
        const size_t jac = storage(s.jacobian_t);
        const size_t sparse = jac + storage(s.design_t) + storage(s.inner_t) + s.entries.capacity() * sizeof(Triplet);
        // Bound the block copies, scaled cores and the temporary shift triplets and matrices.
        size_t work = direct ? jac : 2 * jac + storage(s.inner_t);
        if (!direct && s.uses_true_h())
            work += 2 * jac + s.jacobian_t.nonZeros() * sizeof(Triplet);
        // Include scaling, borders, RHS, corrections, sparse products and all output vectors.
        const size_t vectors = sizeof(double) * (20 * n + (3 + s.options.objectives.size()) * inputs);
        const size_t floor = (size_t(1) << 20) + s.state.count() * 32768;
        reserved = std::max(floor, sparse + work + vectors + basis);
        auto &d = sys.out.diagnostics;
        d["sparse_bytes"] = static_cast<double>(sparse);
        d["krylov_bytes"] = static_cast<double>(basis);
        d["reserved_bytes"] = d["peak_bytes_bound"] = static_cast<double>(reserved);
        d["lu_peak_bytes"] = d["backsolves"] = d["preconditioner_switches"] = 0.;
        remaining("workspace");
    }
    size_t remaining(const std::string &name) const {
        poll_cancel(sys.options);
        if (reserved + live >= sys.options.memory_bytes)
            throw Failure{"resource_limit", name + " memory ceiling"};
        return sys.options.memory_bytes - reserved - live;
    }
    void check(int status, const tpmshx_superlu_result &info, const std::string &name) {
        peak = std::max(peak, live + info.peak_bytes);
        auto &d = sys.out.diagnostics;
        d["lu_peak_bytes"] = static_cast<double>(peak);
        d["peak_bytes_bound"] = static_cast<double>(reserved + peak);
        poll_cancel(sys.options);
        if (status == TPMSHX_SUPERLU_ALLOCATION)
            throw Failure{"resource_limit", name + " COLAMD allocation or fill ceiling"};
        if (status || info.info)
            throw Failure{"linear_failed", name + " SuperLU factor or solve failed"};
    }
};
struct Release {
    Budget &budget;
    size_t bytes = 0;
    void operator()(tpmshx_lu *factor) const noexcept {
        tpmshx_lu_free(factor);
        budget.live -= bytes;
    }
};
class Factor {
    Budget &budget;
    std::string name;
    std::unique_ptr<tpmshx_lu, Release> factor;
    Vector row, col;
    Vector border, response;
    double pivot = 0.;
    Vector back(Vector b) const {
        tpmshx_superlu_result info{};
        b.array() *= row.array();
        const int status = tpmshx_lu_solve_many(factor.get(), 1, b.data(), budget.remaining(name), &info);
        budget.check(status, info, name);
        ++budget.sys.out.diagnostics["backsolves"];
        b.array() *= col.array();
        return b;
    }

  public:
    Factor(Budget &b, const Matrix &mat, const std::string &block, bool pressure_border = false)
        : budget(b), name(block), factor(nullptr, Release{b}) {
        const int n = static_cast<int>(mat.rows()) - pressure_border;
        if (n > 27000)
            throw Failure{"resource_limit", name + " SuperLU dimension limit"};
        if (n <= 0 || mat.rows() != mat.cols())
            throw Failure{"linear_failed", name + " invalid factor dimensions"};
        Matrix core = mat.topLeftCorner(n, n);
        core.prune(0.);
        core.makeCompressed();
        auto &d = budget.sys.out.diagnostics;
        d["nnz_" + name] = static_cast<double>(core.nonZeros());
        d["fill_" + name] = 0.;
        row = Vector::Zero(n);
        col = Vector::Zero(n);
        for (int j = 0; j < n; ++j)
            for (Matrix::InnerIterator it(core, j); it; ++it) {
                if (!std::isfinite(it.value()))
                    throw Failure{"linear_failed", name + " nonfinite coefficient"};
                row[it.row()] = std::max(row[it.row()], std::abs(it.value()));
            }
        if (row.minCoeff() <= 0.)
            throw Failure{"linear_failed", name + " empty row"};
        row = row.cwiseInverse();
        for (int j = 0; j < n; ++j) {
            for (Matrix::InnerIterator it(core, j); it; ++it) {
                it.valueRef() *= row[it.row()];
                col[j] = std::max(col[j], std::abs(it.value()));
            }
            if (!col[j])
                throw Failure{"linear_failed", name + " empty column"};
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
                             core.valuePtr(), limit, budget.remaining(name), &raw, &fill, &info);
        factor.reset(raw);
        d["fill_" + name] = static_cast<double>(fill);
        budget.check(status, info, name);
        factor.get_deleter().bytes = info.outstanding_bytes;
        budget.live += info.outstanding_bytes;
        if (pressure_border) {
            // Eliminate the scalar p_ref after factoring the sparse MAC block.
            border = Vector(mat.bottomLeftCorner(1, n).transpose());
            response = back(Vector(mat.topRightCorner(n, 1)));
            pivot = mat.coeff(n, n) - border.dot(response);
            if (!std::isfinite(pivot) || std::abs(pivot) < 1.e-14)
                throw Failure{"linear_failed", name + " pressure border"};
        }
    }
    Eigen::Index size() const { return row.size() + (border.size() != 0); }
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
              int limit, int &steps) {
    const auto n = rhs.size();
    const int restart = std::min(restart_length, options.max_steps);
    Dense v(n, restart + 1), z(n, restart), h(restart + 1, restart);
    Vector x = Vector::Zero(n), g(restart + 1), cs(restart), sn(restart);
    const double tolerance = rhs.norm() * std::min(1.e-13, options.rtol * .01);
    Vector r = rhs;
    while (steps < limit && r.norm() > tolerance) {
        h.setZero();
        g.setZero();
        g[0] = r.norm();
        v.col(0) = r / g[0];
        int k = 0;
        for (; k < restart && steps < limit;) {
            poll_cancel(options);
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
            if (!(length > 0.) || !std::isfinite(length))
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
    Budget &budget;
    const System &sys;
    std::array<std::unique_ptr<Factor>, 2> flow;
    std::array<Matrix, 2> bt, ct;
    Matrix dt;
    std::unique_ptr<Factor> heat;
    bool shifted = false;

    Matrix shifted_thermal() const {
        // Each column of B^T W^T uses one continuity equation in solver coordinates.
        const auto &s = sys.state;
        std::vector<Triplet> entries;
        entries.reserve(bt[0].nonZeros() + bt[1].nonZeros());
        for (size_t j = 0; j < 2; ++j) {
            const auto &f = sys.flow[j];
            const auto &a = s.sides[j];
            const Mesh mesh(f.grid);
            if (a.uses_true_h && a.h.size() != s.count())
                throw Failure{"linear_failed", "missing enthalpy for continuity shift"};
            for (size_t p = 0; p < s.count(); ++p) {
                if (p % 128 == 0)
                    poll_cancel(sys.options);
                const auto c = mesh.coord(p);
                const auto q = a.physical(c, s.shape);
                int row = f.pressure + static_cast<int>(p);
                if (!mesh.inside(c, 1, 1) && a.outlet[mesh.patch(1, c)] > 0.)
                    row = f.index[1][mesh.face(1, p, 1)];
                if (row < f.begin || row >= f.end)
                    throw Failure{"linear_failed", "missing continuity row"};
                const double h = a.uses_true_h ? a.h[q]
                                               : model_enthalpy(s.t[j][q], model_h_coefficients(a.fluid));
                // The flow porosity is twice the energy porosity except for the shared split.
                const double weight = h * (s.legacy ? a.split : .5);
                for (Matrix::InnerIterator it(bt[j], row - f.begin); it; ++it)
                    entries.emplace_back(static_cast<int>(it.row()), static_cast<int>(3 * q + j),
                                         weight * it.value());
            }
        }
        Matrix correction(dt.rows(), dt.cols());
        correction.setFromTriplets(entries.begin(), entries.end());
        return dt - correction;
    }

    void shift() {
        heat.reset();
        budget.remaining("thermal");
        heat = std::make_unique<Factor>(budget, shifted_thermal(), "thermal");
        shifted = true;
        sys.out.meta["preconditioner_used"] = "continuity_shift";
    }

  public:
    explicit Schur(Budget &b) : budget(b), sys(b.sys) {
        const int nt = sys.variables - sys.thermal;
        if (!sys.uses_continuity_shift()) {
            if (sys.inner_t.rows() > nt)
                throw Failure{"linear_failed", "invalid frozen block dimensions"};
            heat = std::make_unique<Factor>(b, sys.inner_t, "thermal");
            auto &d = sys.out.diagnostics;
            d["nnz_inner"] = d.at("nnz_thermal");
            d["fill_inner"] = d.at("fill_thermal");
            sys.out.meta["preconditioner_used"] = "frozen";
        }
        dt = sys.jacobian_t.bottomRightCorner(nt, nt);
        for (size_t j = 0; j < 2; ++j) {
            const auto &f = sys.flow[j];
            const int n = f.end - f.begin;
            flow[j] = std::make_unique<Factor>(b, sys.jacobian_t.block(f.begin, f.begin, n, n), j ? "B" : "A",
                                               sys.has_pressure_border(j));
            bt[j] = sys.jacobian_t.block(sys.thermal, f.begin, nt, n);
            ct[j] = sys.jacobian_t.block(f.begin, sys.thermal, n, nt);
        }
        if (!heat)
            shift();
    }
    void retry(int steps, bool stalled) {
        if (sys.uses_true_h() && !shifted && (steps >= restart_length || stalled)) {
            ++sys.out.diagnostics["preconditioner_switches"];
            shift();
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
            const auto n = heat->size();
            y.head(n) = heat->solve(x.head(n));
            return y;
        };
        // Recover both flow solutions and check the original transpose before a switch.
        const int limit = sys.uses_true_h() && !shifted ? std::min(restart_length, sys.options.max_steps)
                                                       : sys.options.max_steps;
        const auto t = fgmres(reduced, apply, precondition, sys.options, limit, steps);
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

// Keep the last full residual and count completed steps even if a later solve fails.
struct Progress {
    double &iterations, &maximum;
    const double &error;
    int steps = 0;
    ~Progress() {
        iterations = steps;
        maximum = std::max(maximum, error);
    }
};

void solve_objectives(System &sys) {
    poll_cancel(sys.options);
    if (!sys.options.valid_preconditioner() || (sys.uses_continuity_shift() && !sys.uses_true_h()))
        throw Failure{"unsupported_mode", "invalid thermal preconditioner"};
    if (sys.options.backend == "lu" && sys.variables > 6000)
        throw Failure{"resource_limit", "full LU is a small-grid reference"};
    const auto n = sys.state.count();
    Budget budget(sys);
    std::unique_ptr<Factor> direct;
    std::unique_ptr<Schur> schur;
    auto &out = sys.out;
    out.meta["preconditioner_used"] = "none";
    for (const auto &obj : sys.options.objectives) {
        poll_cancel(sys.options);
        Vector g = Vector::Zero(sys.variables + sys.inputs);
        for (size_t k = 0; k < sys.metrics.size(); ++k)
            for (auto t : sys.metrics[k].terms)
                g[t.col] += obj.weights[k] * t.d;
        const Vector rhs = g.head(sys.variables);
        const double norm = rhs.norm();
        if (!std::isfinite(norm) || (norm == 0. && !rhs.isZero(0.)))
            throw Failure{"linear_failed", "invalid objective norm"};
        Vector residual = rhs, lambda = Vector::Zero(sys.variables);
        auto &err = out.diagnostics["linear_" + obj.id];
        err = norm ? 1. : 0.;
        Progress progress{out.diagnostics["iterations_" + obj.id], out.diagnostics["linear_residual"], err};
        auto &steps = progress.steps;
        if (norm && !direct && !schur) {
            if (sys.options.backend == "lu")
                direct = std::make_unique<Factor>(budget, sys.jacobian_t, "full");
            else
                schur = std::make_unique<Schur>(budget);
        }
        for (int pass = 0; pass < 4 && err > sys.options.rtol; ++pass) {
            const double previous = err;
            lambda += direct ? direct->solve(residual) : schur->solve(residual, steps);
            residual = rhs - sys.jacobian_t * lambda;
            const double relative = residual.norm() / norm;
            if (!std::isfinite(relative))
                throw Failure{"linear_failed", "nonfinite transpose residual"};
            err = relative;
            if (err <= sys.options.rtol || steps >= sys.options.max_steps)
                break;
            if (schur && pass < 3)
                schur->retry(steps, err >= previous);
        }
        if (err > sys.options.rtol)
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
            for (size_t p = 0; p < n; ++p) {
                eps[p] += du * sys.state.sides[j].capacity_gradient[p];
                if (!std::isfinite(eps[p]))
                    throw Failure{"linear_failed", "nonfinite capacity sensitivity"};
            }
        }
        poll_cancel(sys.options);
    }
}
} // namespace

void linear(System &sys) {
    auto &out = sys.out;
    auto discard = [&]() {
        out.has_partial_gradient = true;
        out.gradients.clear();
        out.partial.clear();
        out.partial_reference.clear();
    };
    try {
        solve_objectives(sys);
    } catch (const std::bad_alloc &) {
        discard();
        throw Failure{"resource_limit", "linear workspace allocation"};
    } catch (...) {
        discard();
        throw;
    }
}
} // namespace tpmshx::adjoint
