#pragma once
#include "adjoint/state.hpp"
#include "thermal/model_h_system.hpp"
#include <Eigen/SparseCore>
#include <cmath>

namespace tpmshx::adjoint {
using Vector = Eigen::VectorXd;
using Matrix = Eigen::SparseMatrix<double>;
using Triplet = Eigen::Triplet<double>;
using Mesh = detail::EnergyMesh;

// Keep derivatives local to a row. Scatter repeated indices in the sparse assembly.
struct Term {
    int col;
    double d;
};
struct Scalar {
    double v;
    std::vector<Term> terms;
    Scalar(double value = 0.) : v(value) {}
    Scalar(double value, int col) : v(value), terms{{col, 1.}} {}
    void add(const Scalar &x, double scale = 1.) {
        if (scale != 0.)
            for (auto t : x.terms)
                terms.push_back({t.col, t.d * scale});
    }
    Scalar &operator+=(const Scalar &x) {
        v += x.v;
        add(x);
        return *this;
    }
    Scalar &operator-=(const Scalar &x) {
        v -= x.v;
        add(x, -1.);
        return *this;
    }
};
inline Scalar operator+(Scalar a, const Scalar &b) { return a += b; }
inline Scalar operator-(Scalar a, const Scalar &b) { return a -= b; }
inline Scalar operator-(Scalar a) {
    a.v = -a.v;
    for (auto &t : a.terms)
        t.d = -t.d;
    return a;
}
inline Scalar operator*(const Scalar &a, const Scalar &b) {
    Scalar r(a.v * b.v);
    r.add(a, b.v);
    r.add(b, a.v);
    return r;
}
inline Scalar operator/(const Scalar &a, const Scalar &b) {
    Scalar r(a.v / b.v);
    r.add(a, 1. / b.v);
    r.add(b, -r.v / b.v);
    return r;
}
inline Scalar root(const Scalar &x) {
    Scalar r(std::sqrt(x.v));
    if (r.v > 0.)
        r.add(x, .5 / r.v);
    return r;
}
using Row = std::vector<Scalar>;
struct Flow {
    GridView grid{};
    int begin{}, pressure{}, end{};
    std::array<std::vector<int>, 3> index;
    std::array<Row, 3> velocity, mass;
    Row rho, mu, eps, permeability, drag, hv, k;
    Row h, cp, kf_actual;
    Scalar mean_ratio;
};
struct System {
    const State &state;
    const Options &options;
    Output &out;
    std::array<Flow, 2> flow;
    int thermal{}, variables{}, inputs{};
    std::vector<Triplet> entries;
    Matrix jacobian_t, design_t;
    Matrix inner_t; // Keep the thermal preconditioner separate from the exact transpose.
    Vector x, residual;
    std::array<Scalar, 7> metrics;
    bool initialized = false;
    explicit System(const State &, const Options &, Output &);
    void assemble();
    bool uses_true_h() const { return state.sides[0].uses_true_h || state.sides[1].uses_true_h; }
    bool uses_continuity_shift() const { return options.preconditioner == "continuity_shift"; }
    bool has_pressure_border(size_t j) const {
        const auto &side = state.sides[j];
        return side.air() || side.has_pressure_border;
    }
    Scalar variable(int col) const { return {x[col], col}; }
    Scalar field(size_t id, size_t cell) const {
        return variable(variables + static_cast<int>(id * state.count() + cell));
    }
    Scalar u0(size_t side) const { return variable(variables + inputs - 2 + static_cast<int>(side)); }
    Scalar reference(size_t id) const {
        return variable(variables + static_cast<int>(field_names.size() * state.count() + id));
    }
    Scalar temperature(size_t s, size_t p) const { return variable(thermal + static_cast<int>(3 * p + s)); }
    void add(int row, const Scalar &value, double scale = 1.);
    void defect(const std::string &, double, double);
    void branch(size_t side, const char *, int, double, bool active = true);
    void limiter(size_t side, const char *, const model_h_coupled::FaceDerivative &, double flux, double roundoff);
    void properties(size_t);
    void momentum(size_t);
    void thermal_rows();
#ifdef TPMSHX_ADJOINT_TRUE_H_ROWS
    void true_h_rows();
#endif
    void objectives(size_t, const model_h_coupled::CoupledSideView &, const Values &);
};
void linear(System &);
} // namespace tpmshx::adjoint
