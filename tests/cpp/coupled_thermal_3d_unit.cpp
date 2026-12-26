#include "tpmshx/conservative_energy.hpp"
#include "tpmshx/enthalpy_eos.hpp"
#include "tpmshx/model_h_3d.hpp"
#include "tpmshx/thread_pool.hpp"
#include "linalg/simd_kernels.hpp"
#include "thermal/coupled_thermal_linear.hpp"
#include "thermal/enthalpy_jacobian.hpp"

#include <Eigen/SparseCore>

#include <algorithm>
#include <array>
#include <cmath>
#include <cstdint>
#include <iostream>
#include <stdexcept>
#include <string>
#include <vector>

namespace {

tpmshx::ArrayView<const double> cview(const std::vector<double>& a) {
    return {a.data(), a.size()};
}

tpmshx::ArrayView<double> mview(std::vector<double>& a) {
    return {a.data(), a.size()};
}

struct UniformCase3D {
    std::size_t nx, ny, nz;
    std::vector<double> dx, dy, dz;
    std::vector<double> k_a, k_b, k_ss, hv_a, hv_b;
    std::vector<double> mx_a, my_a, mz_a, mx_b, my_b, mz_b;
    std::vector<double> ta, tb, ts;
    tpmshx::Fluid fluid_a, fluid_b;
    int dir_a, dir_b;
    double t_in_a, t_in_b;
    double const_cp_a = 0.0, const_cp_b = 0.0;

    static UniformCase3D make(std::size_t nx_, std::size_t ny_, std::size_t nz_,
                              tpmshx::Fluid fa, tpmshx::Fluid fb,
                              int da, int db, double mdot_a, double mdot_b,
                              double tin_a, double tin_b, double cp_a = 0.0, double cp_b = 0.0) {
        UniformCase3D c{};
        c.nx = nx_;
        c.ny = ny_;
        c.nz = nz_;
        c.fluid_a = fa;
        c.fluid_b = fb;
        c.dir_a = da;
        c.dir_b = db;
        c.t_in_a = tin_a;
        c.t_in_b = tin_b;
        c.const_cp_a = cp_a;
        c.const_cp_b = cp_b;

        const double lx = 0.08, ly = 0.06, lz = 0.04;
        c.dx.assign(nx_, lx / static_cast<double>(nx_));
        c.dy.assign(ny_, ly / static_cast<double>(ny_));
        c.dz.assign(nz_, lz / static_cast<double>(nz_));

        const std::size_t n = nx_ * ny_ * nz_;
        c.k_a.assign(n, 0.03);
        c.k_b.assign(n, fb == tpmshx::Fluid::water ? 0.45 : 0.03);
        c.k_ss.assign(n, 4.5);
        c.hv_a.assign(n, 8.0e4);
        c.hv_b.assign(n, fb == tpmshx::Fluid::water ? 4.0e5 : 8.0e4);

        c.mx_a.assign((nx_ + 1) * ny_ * nz_, 0.0);
        c.my_a.assign(nx_ * (ny_ + 1) * nz_, 0.0);
        c.mz_a.assign(nx_ * ny_ * (nz_ + 1), 0.0);
        c.mx_b.assign((nx_ + 1) * ny_ * nz_, 0.0);
        c.my_b.assign(nx_ * (ny_ + 1) * nz_, 0.0);
        c.mz_b.assign(nx_ * ny_ * (nz_ + 1), 0.0);

        const auto fill_uniform = [&](int dir, double mdot,
                                      std::vector<double>& mx, std::vector<double>& my, std::vector<double>& mz) {
            if (dir == 0 || dir == 1) {
                const double sgn = (dir == 0) ? 1.0 : -1.0;
                const double per_face = sgn * mdot / static_cast<double>(ny_ * nz_);
                std::fill(mx.begin(), mx.end(), per_face);
            } else if (dir == 2 || dir == 3) {
                const double sgn = (dir == 2) ? 1.0 : -1.0;
                const double per_face = sgn * mdot / static_cast<double>(nx_ * nz_);
                std::fill(my.begin(), my.end(), per_face);
            } else {
                const double sgn = (dir == 4) ? 1.0 : -1.0;
                const double per_face = sgn * mdot / static_cast<double>(nx_ * ny_);
                std::fill(mz.begin(), mz.end(), per_face);
            }
        };
        fill_uniform(da, mdot_a, c.mx_a, c.my_a, c.mz_a);
        fill_uniform(db, mdot_b, c.mx_b, c.my_b, c.mz_b);

        const double t_mid = 0.5 * (tin_a + tin_b);
        c.ta.assign(n, t_mid);
        c.tb.assign(n, t_mid);
        c.ts.assign(n, t_mid);
        return c;
    }

    tpmshx::ModelHResult3D run() {
        const tpmshx::GridView grid{nx, ny, nz, cview(dx), cview(dy), cview(dz)};
        const tpmshx::ModelHFluid3D fa{
            fluid_a, cview(k_a), cview(hv_a), cview(mx_a), cview(my_a), cview(mz_a),
            {dir_a, t_in_a, {}, {}, {}}, {}, const_cp_a};
        const tpmshx::ModelHFluid3D fb{
            fluid_b, cview(k_b), cview(hv_b), cview(mx_b), cview(my_b), cview(mz_b),
            {dir_b, t_in_b, {}, {}, {}}, {}, const_cp_b};
        tpmshx::TemperatureStateView state{mview(ta), mview(tb), mview(ts)};
        tpmshx::ModelHControl3D control{};
        control.max_iterations = 40;
        control.strict_energy_balance = true;
        control.second_order_a = true;
        control.second_order_b = true;
        control.temperature_tolerance = 1e-4;
        control.q_relative_tolerance = 1e-6;
        control.energy_ratio_tolerance = 1e-9;
        return tpmshx::solve_model_h_3d(grid, fa, fb, cview(k_ss), {}, state, control);
    }
};

void test_isothermal_invariance_3d() {
    auto c = UniformCase3D::make(6, 6, 4, tpmshx::Fluid::air, tpmshx::Fluid::air,
                                 0, 1, 0.015, 0.015, 350.0, 350.0);
    const auto res = c.run();
    if (res.stop != tpmshx::TemperatureStop::converged || !res.audit_available || !res.audit.passed) {
        throw std::runtime_error("3D isothermal coupled thermal solve did not converge/pass audit");
    }
    for (std::size_t i = 0; i < c.ta.size(); ++i) {
        if (std::abs(c.ta[i] - 350.0) > 1e-9 || std::abs(c.tb[i] - 350.0) > 1e-9 || std::abs(c.ts[i] - 350.0) > 1e-9) {
            throw std::runtime_error("3D isothermal invariance violated");
        }
    }
    const double qa = res.audit.sides[0].advective_in + res.audit.sides[0].diffusion_in;
    const double qb = res.audit.sides[1].advective_in + res.audit.sides[1].diffusion_in;
    if (std::abs(qa) > 1e-9 || std::abs(qb) > 1e-9) {
        throw std::runtime_error("3D isothermal duty is nonzero");
    }
}

void test_counterflow_air_water_conservation_and_bounds_3d() {
    auto c = UniformCase3D::make(8, 8, 6, tpmshx::Fluid::air, tpmshx::Fluid::water,
                                 0, 1, 0.018, 0.08, 400.0, 300.0);
    const auto res = c.run();
    if (res.stop != tpmshx::TemperatureStop::converged || !res.audit_available || !res.audit.passed) {
        throw std::runtime_error("3D counterflow Air/Water coupled thermal solve failed audit");
    }
    if (res.total_krylov_steps == 0) {
        throw std::runtime_error("3D coupled thermal solver reported zero Krylov steps");
    }
    const double qa = res.audit.sides[0].advective_in + res.audit.sides[0].diffusion_in;
    const double qb = res.audit.sides[1].advective_in + res.audit.sides[1].diffusion_in;
    const double q_scale = std::max(std::abs(qa), std::abs(qb));
    if (!(qa > 10.0) || !(qb < -10.0)) {
        throw std::runtime_error("3D counterflow Air/Water heat duty has wrong sign or magnitude");
    }
    if (std::abs(qa + qb) / q_scale > 1e-9) {
        throw std::runtime_error("3D counterflow Air/Water violated global energy conservation");
    }
    for (std::size_t i = 0; i < c.ta.size(); ++i) {
        if (c.tb[i] < 300.0 - 1e-6 || c.ta[i] > 400.0 + 1e-6 || c.ts[i] < c.tb[i] - 1e-5 || c.ts[i] > c.ta[i] + 1e-5) {
            throw std::runtime_error("3D counterflow Air/Water violated physical temperature ordering");
        }
    }
}

void test_crossflow_constant_cp_3d() {
    auto c = UniformCase3D::make(6, 6, 4, tpmshx::Fluid::air, tpmshx::Fluid::air,
                                 0, 2, 0.012, 0.016, 420.0, 310.0, 1007.0, 1005.0);
    const auto res = c.run();
    if (res.stop != tpmshx::TemperatureStop::converged || !res.audit_available || !res.audit.passed) {
        throw std::runtime_error("3D crossflow constant-cp coupled thermal solve failed audit");
    }
    const double qa = res.audit.sides[0].advective_in + res.audit.sides[0].diffusion_in;
    const double qb = res.audit.sides[1].advective_in + res.audit.sides[1].diffusion_in;
    const double q_scale = std::max(std::abs(qa), std::abs(qb));
    if (!(qa > 10.0) || std::abs(qa + qb) / q_scale > 1e-9) {
        throw std::runtime_error("3D crossflow constant-cp violated energy conservation");
    }
}

void test_krylov_kernels() {
    using namespace tpmshx::simd;
    // Cross two full tiles. Exercise incomplete row and column vectors.
    constexpr std::size_t n = 8199;
    constexpr int cols = 11;
    std::vector<double> basis(n * cols), w(n), trial, h(cols), reference(cols), dots(4 * cols);
    for (std::size_t i = 0; i < basis.size(); ++i) basis[i] = static_cast<double>(i % 103) / 113.;
    for (std::size_t i = 0; i < n; ++i) w[i] = static_cast<double>(i % 29) / 31.;
    for (int j = 0; j < cols; ++j) h[j] = (j - 3) / 7.;
    trial = w;
    const auto norm = arnoldi_axpy_sqnorm_f64_range(basis.data(), n, h.data(), cols, 2, n, w.data());
    arnoldi_dots_f64_range(basis.data(), n, w.data(), cols, 2, n, reference.data());
    const auto fused = arnoldi_axpy_sqnorm_f64_range(basis.data(), n, h.data(), cols, 2, n, trial.data(), dots.data());
    if (fused != norm || w != trial || !std::equal(reference.begin(), reference.end(), dots.begin()))
        throw std::runtime_error("Arnoldi reorthogonalization changed the result");

    constexpr int rows = 9;
    int outer[rows + 1], inner[rows * rows];
    std::int16_t relative[rows * rows];
    float matrix[rows * rows];
    for (int i = 0; i < rows; ++i) {
        outer[i] = i * rows;
        for (int j = 0; j < rows; ++j) {
            const auto k = i * rows + j;
            inner[k] = j;
            relative[k] = static_cast<std::int16_t>(j - i);
            matrix[k] = static_cast<float>(basis[k]);
        }
    }
    outer[rows] = rows * rows;
    std::vector<double> absolute(rows), compact(rows);
    csr_spmv_f64_range(outer, inner, basis.data(), w.data(), absolute.data(), 0, rows);
    csr_spmv_f64_range(outer, inner, basis.data(), w.data(), compact.data(), 0, rows, relative);
    if (absolute != compact) throw std::runtime_error("compact CSR product changed the result");
    csr_residual_f32_range(outer, inner, matrix, w.data(), h.data(), absolute.data(), 0, rows);
    csr_residual_f32_range(outer, inner, matrix, w.data(), h.data(), compact.data(), 0, rows, relative);
    if (absolute != compact) throw std::runtime_error("compact CSR residual changed the result");
}

void test_enthalpy_jacobian_directional_derivative() {
    constexpr std::size_t nx = 6, ny = 5, nz = 4;
    constexpr std::size_t n = nx * ny * nz;
    std::vector<double> dx{0.004, 0.006, 0.005, 0.007, 0.005, 0.004};
    std::vector<double> dy{0.005, 0.004, 0.006, 0.005, 0.007};
    std::vector<double> dz{0.006, 0.005, 0.004, 0.007};
    const tpmshx::GridView grid{nx, ny, nz, cview(dx), cview(dy), cview(dz)};

    std::vector<double> ta(n), tb(n), ts(n), ha(n), hb(n), cpa(n), cpb(n);
    std::vector<double> ka(n), kb(n), ks(n), hva(n), hvb(n);
    std::array<std::vector<double>, 3> ma{
        std::vector<double>((nx + 1) * ny * nz, 0.),
        std::vector<double>(nx * (ny + 1) * nz, 0.),
        std::vector<double>(nx * ny * (nz + 1), 0.)
    };
    auto mb = ma;

    for (std::size_t i = 0; i < nx; ++i)
        for (std::size_t j = 0; j < ny; ++j)
            for (std::size_t k = 0; k < nz; ++k) {
                const std::size_t p = (i * ny + j) * nz + k;
                // Strictly monotone field keeps all minmod slopes away from tie switches.
                const double x = static_cast<double>(i), y = static_cast<double>(j), z = static_cast<double>(k);
                ta[p] = 390.0 - 4.2 * x - 1.7 * y - 0.9 * z - 0.08 * x * x;
                tb[p] = 305.0 + 3.1 * x + 1.9 * y + 1.1 * z + 0.05 * y * y;
                ts[p] = 0.55 * ta[p] + 0.45 * tb[p] + 0.25 * x - 0.15 * z;
                cpa[p] = 1350.0 + 11.0 * x + 7.0 * y;
                cpb[p] = 4180.0 - 5.0 * x + 4.0 * z;
                ha[p] = 400000.0 + cpa[p] * (ta[p] - 350.0);
                hb[p] = 120000.0 + cpb[p] * (tb[p] - 300.0);
                ka[p] = 0.045 + 0.002 * static_cast<double>((p % 5U) + 1U);
                kb[p] = 0.58 + 0.01 * static_cast<double>((p % 4U) + 1U);
                ks[p] = 14.0 + 0.4 * static_cast<double>((p % 6U) + 1U);
                hva[p] = 4.0e4 * (1.0 + 0.05 * x);
                hvb[p] = 9.0e4 * (1.0 + 0.04 * y);
            }
    for (std::size_t f = 0; f < ma[0].size(); ++f) {
        ma[0][f] = 3.5e-3 * (1.0 + 0.03 * static_cast<double>(f % 5U));
        mb[0][f] = -2.8e-3 * (1.0 + 0.04 * static_cast<double>(f % 4U));
    }
    for (std::size_t f = 0; f < ma[1].size(); ++f) {
        ma[1][f] = 1.1e-3 * (1.0 + 0.02 * static_cast<double>(f % 3U));
        mb[1][f] = -1.4e-3 * (1.0 + 0.03 * static_cast<double>(f % 5U));
    }
    for (std::size_t f = 0; f < ma[2].size(); ++f) {
        ma[2][f] = -0.7e-3 * (1.0 + 0.02 * static_cast<double>(f % 4U));
        mb[2][f] = 0.9e-3 * (1.0 + 0.02 * static_cast<double>(f % 3U));
    }
    const double hin_a = 400000.0 + 1350.0 * (400.0 - 350.0);
    const double hin_b = 120000.0 + 4180.0 * (300.0 - 300.0);

    tpmshx::ThreadPool pool(4);
    const std::array<tpmshx::enthalpy_detail::EnthalpyJacobianSide, 2> sides{{
        {cview(hva), {cview(ma[0]), cview(ma[1]), cview(ma[2])}, cview(ha), cview(cpa), cview(ka), hin_a},
        {cview(hvb), {cview(mb[0]), cview(mb[1]), cview(mb[2])}, cview(hb), cview(cpb), cview(kb), hin_b}
    }};

    Eigen::SparseMatrix<double, Eigen::RowMajor> jac;
    tpmshx::enthalpy_detail::build_enthalpy_jacobian_pattern(grid, sides, jac, pool);
    tpmshx::enthalpy_detail::assemble_enthalpy_jacobian(grid, sides, cview(ks), true, jac, pool);

    // Verify J == -dR/dT along a deterministic direction away from minmod switches.
    Eigen::VectorXd v(3 * static_cast<Eigen::Index>(n));
    for (std::size_t p = 0; p < n; ++p) {
        v[static_cast<Eigen::Index>(3 * p + 0)] = std::sin(0.13 * static_cast<double>(p) + 0.4);
        v[static_cast<Eigen::Index>(3 * p + 1)] = std::cos(0.17 * static_cast<double>(p) + 0.2);
        v[static_cast<Eigen::Index>(3 * p + 2)] = std::sin(0.23 * static_cast<double>(p) - 0.3);
    }
    const double eps = 1.0e-6;
    auto eval_residual = [&](double step) {
        std::vector<double> tap = ta, tbp = tb, tsp = ts, hap = ha, hbp = hb;
        for (std::size_t p = 0; p < n; ++p) {
            const double dta = step * v[static_cast<Eigen::Index>(3 * p + 0)];
            const double dtb = step * v[static_cast<Eigen::Index>(3 * p + 1)];
            const double dts = step * v[static_cast<Eigen::Index>(3 * p + 2)];
            tap[p] += dta;
            tbp[p] += dtb;
            tsp[p] += dts;
            hap[p] += cpa[p] * dta;
            hbp[p] += cpb[p] * dtb;
        }
        std::vector<double> ra(n), rb(n), rs(n);
        const tpmshx::FluidEnergyView fa{cview(hap), cview(tap), cview(hva), cview(ka),
            cview(ma[0]), cview(ma[1]), cview(ma[2]), hin_a};
        const tpmshx::FluidEnergyView fb{cview(hbp), cview(tbp), cview(hvb), cview(kb),
            cview(mb[0]), cview(mb[1]), cview(mb[2]), hin_b};
        tpmshx::thermal_energy_audit_sou(grid, fa, fb, cview(tsp), cview(ks),
            mview(ra), mview(rb), mview(rs), &pool);
        Eigen::VectorXd r(3 * static_cast<Eigen::Index>(n));
        for (std::size_t p = 0; p < n; ++p) {
            r[static_cast<Eigen::Index>(3 * p + 0)] = ra[p];
            r[static_cast<Eigen::Index>(3 * p + 1)] = rb[p];
            r[static_cast<Eigen::Index>(3 * p + 2)] = rs[p];
        }
        return r;
    };
    const Eigen::VectorXd r_plus = eval_residual(+eps);
    const Eigen::VectorXd r_minus = eval_residual(-eps);
    const Eigen::VectorXd fd_neg_dr = -(r_plus - r_minus) / (2.0 * eps);
    const Eigen::VectorXd jv = jac * v;
    const double rel_err = (fd_neg_dr - jv).norm() / std::max(1.0, jv.norm());
    if (!std::isfinite(rel_err) || rel_err > 1.0e-8) {
        throw std::runtime_error("SOU enthalpy Jacobian finite-difference mismatch: rel_err=" + std::to_string(rel_err));
    }

    // Re-verify after reversing x-fluxes and rebuilding pattern.
    for (double& f : ma[0]) f = -f;
    for (double& f : mb[0]) f = -f;
    tpmshx::enthalpy_detail::build_enthalpy_jacobian_pattern(grid, sides, jac, pool);
    tpmshx::enthalpy_detail::assemble_enthalpy_jacobian(grid, sides, cview(ks), true, jac, pool);
    const Eigen::VectorXd fd_rev = -(eval_residual(+eps) - eval_residual(-eps)) / (2.0 * eps);
    const Eigen::VectorXd jv_rev = jac * v;
    const double rel_rev = (fd_rev - jv_rev).norm() / std::max(1.0, jv_rev.norm());
    if (!std::isfinite(rel_rev) || rel_rev > 1.0e-8) {
        throw std::runtime_error("Reversed-flux SOU Jacobian mismatch: rel_err=" + std::to_string(rel_rev));
    }
}

void test_block_thermal_gmg_skew_sou_and_coarse_reuse() {
    constexpr std::size_t nx = 16, ny = 16, nz = 10;
    constexpr std::size_t n = nx * ny * nz;
    std::vector<double> dx(nx, 0.08 / static_cast<double>(nx));
    std::vector<double> dy(ny, 0.06 / static_cast<double>(ny));
    std::vector<double> dz(nz, 0.04 / static_cast<double>(nz));
    const tpmshx::GridView grid{nx, ny, nz, cview(dx), cview(dy), cview(dz)};
    const tpmshx::detail::EnergyMesh mesh(grid);

    std::vector<double> ta(n, 360.), tb(n, 310.), ts(n, 335.);
    std::vector<double> cpa(n, 1400.), cpb(n, 4180.), ha(n), hb(n);
    std::vector<double> ka(n, 0.05), kb(n, 0.6), ks(n, 14.0), hva(n, 5.0e4), hvb(n, 1.5e5);
    std::array<std::vector<double>, 3> ma{
        std::vector<double>((nx + 1) * ny * nz, 0.02 / static_cast<double>(ny * nz)),
        std::vector<double>(nx * (ny + 1) * nz, 0.),
        std::vector<double>(nx * ny * (nz + 1), 0.)
    };
    std::array<std::vector<double>, 3> mb{
        std::vector<double>((nx + 1) * ny * nz, -0.05 / static_cast<double>(ny * nz)),
        std::vector<double>(nx * (ny + 1) * nz, 0.),
        std::vector<double>(nx * ny * (nz + 1), 0.)
    };
    for (std::size_t p = 0; p < n; ++p) {
        const double frac = static_cast<double>(p) / static_cast<double>(n);
        ta[p] = 380.0 - 20.0 * frac;
        tb[p] = 305.0 + 15.0 * frac;
        ts[p] = 0.5 * (ta[p] + tb[p]);
        ha[p] = cpa[p] * ta[p];
        hb[p] = cpb[p] * tb[p];
    }
    const double hin_a = 1400.0 * 380.0, hin_b = 4180.0 * 305.0;
    const std::array<tpmshx::enthalpy_detail::EnthalpyJacobianSide, 2> sides{{
        {cview(hva), {cview(ma[0]), cview(ma[1]), cview(ma[2])}, cview(ha), cview(cpa), cview(ka), hin_a},
        {cview(hvb), {cview(mb[0]), cview(mb[1]), cview(mb[2])}, cview(hb), cview(cpb), cview(kb), hin_b}
    }};

    tpmshx::ThreadPool pool(4);
    Eigen::SparseMatrix<double, Eigen::RowMajor> jac;
    tpmshx::enthalpy_detail::build_enthalpy_jacobian_pattern(grid, sides, jac, pool);
    tpmshx::enthalpy_detail::assemble_enthalpy_jacobian(grid, sides, cview(ks), true, jac, pool);

    tpmshx::model_h_coupled::CoupledSideView sv_a{}, sv_b{};
    sv_a.fluid = tpmshx::Fluid::sco2;
    sv_a.conductivity = cview(ka);
    sv_a.hv = cview(hva);
    sv_a.mass = {cview(ma[0]), cview(ma[1]), cview(ma[2])};
    sv_a.boundary = {0, 380., {}, {}, {}};
    sv_b.fluid = tpmshx::Fluid::water;
    sv_b.conductivity = cview(kb);
    sv_b.hv = cview(hvb);
    sv_b.mass = {cview(mb[0]), cview(mb[1]), cview(mb[2])};
    sv_b.boundary = {1, 305., {}, {}, {}};

    const std::array<tpmshx::ArrayView<const double>, 3> cur{cview(ta), cview(tb), cview(ts)};
    tpmshx::model_h_coupled::CoupledThermalLinearSolver linear;
    linear.prepare_pattern(jac, pool);
    if (!linear.build_preconditioner(grid, mesh, sv_a, sv_b, cview(ks), true, cur, jac, cview(cpa), cview(cpb), pool)) {
        throw std::runtime_error("BlockThermalGmg initial build failed");
    }
    if (linear.reused_coarse()) {
        throw std::runtime_error("BlockThermalGmg reported coarse reuse on initial build");
    }

    // Solve a nonzero RHS and verify compact-offset GMRES true residual.
    Eigen::VectorXd rhs(3 * static_cast<Eigen::Index>(n));
    for (Eigen::Index i = 0; i < rhs.size(); ++i) rhs[i] = std::sin(0.01 * static_cast<double>(i + 1));
    tpmshx::model_h_coupled::GmresPolicy policy{};
    policy.true_residual_limit = 1.0e-5;
    policy.max_krylov = 120;
    policy.restart = 30;
    const auto never_cancel = [] { return false; };
    const auto noop_rebuild = [] {};
    const auto out = linear.solve(jac, rhs, policy, false, noop_rebuild, never_cancel, {}, pool);
    const double check_res1 = (rhs - jac * out.delta).norm() / rhs.norm();
    if (!(out.true_residual <= 1.0e-5) || !(check_res1 <= 1.0e-5) || out.krylov_steps == 0) {
        throw std::runtime_error("BlockThermalGmg GMRES solve did not reach target true residual");
    }

    // Small cp change keeps coarse hierarchy valid and exercises on-demand FOU row path.
    linear.invalidate(true);
    for (double& c : cpa) c *= 1.02;
    tpmshx::enthalpy_detail::assemble_enthalpy_jacobian(grid, sides, cview(ks), true, jac, pool);
    if (!linear.build_preconditioner(grid, mesh, sv_a, sv_b, cview(ks), true, cur, jac, cview(cpa), cview(cpb), pool)) {
        throw std::runtime_error("BlockThermalGmg coarse-reuse rebuild failed");
    }
    if (!linear.reused_coarse()) {
        throw std::runtime_error("BlockThermalGmg did not reuse coarse hierarchy on 2% cp drift");
    }
    const auto out2 = linear.solve(jac, rhs, policy, false, noop_rebuild, never_cancel, {}, pool);
    const double check_res2 = (rhs - jac * out2.delta).norm() / rhs.norm();
    if (!(out2.true_residual <= 1.0e-5) || !(check_res2 <= 1.0e-5)) {
        throw std::runtime_error("BlockThermalGmg coarse-reuse GMRES solve failed");
    }

    // Large (>25%) diagonal drift forces coarse rebuild.
    linear.invalidate(true);
    for (double& c : cpa) c *= 1.6;
    tpmshx::enthalpy_detail::assemble_enthalpy_jacobian(grid, sides, cview(ks), true, jac, pool);
    if (!linear.build_preconditioner(grid, mesh, sv_a, sv_b, cview(ks), true, cur, jac, cview(cpa), cview(cpb), pool)) {
        throw std::runtime_error("BlockThermalGmg rebuild after large cp drift failed");
    }
    if (linear.reused_coarse()) {
        throw std::runtime_error("BlockThermalGmg reused coarse hierarchy past 25% diagonal drift");
    }
}

void test_supercritical_co2_eos_range_bit_exact() {
    tpmshx::EnthalpyEOS eos_range, eos_ref;
    const std::vector<double> temps{295.0, 303.5, 304.1282, 305.0, 315.0, 350.0, 420.0, 495.0};
    const std::vector<double> press{8.0e6, 8.2e6, 8.5e6, 9.0e6, 10.0e6, 12.0e6, 14.0e6, 15.0e6};

    if (!eos_range.is_verified_supercritical_box(tpmshx::Fluid::co2, temps.data(), press.data(), temps.size())) {
        throw std::runtime_error("Supercritical CO2 box was rejected");
    }
    if (eos_range.is_verified_supercritical_box(tpmshx::Fluid::air, temps.data(), press.data(), temps.size())) {
        throw std::runtime_error("Air was accepted as supercritical CO2 box");
    }
    const std::vector<double> subcrit_p(temps.size(), 5.0e6);
    if (eos_range.is_verified_supercritical_box(tpmshx::Fluid::co2, temps.data(), subcrit_p.data(), temps.size())) {
        throw std::runtime_error("Subcritical CO2 pressure was accepted as supercritical box");
    }

    std::vector<double> h(temps.size()), cp(temps.size()), k(temps.size());
    eos_range.evaluate_supercritical_range(tpmshx::Fluid::co2, temps.data(), press.data(),
                                           temps.size(), h.data(), cp.data(), k.data(), true, "unit");
    for (std::size_t i = 0; i < temps.size(); ++i) {
        const auto ref = eos_ref.evaluate_state(tpmshx::Fluid::co2, temps[i], press[i], "unit");
        if (h[i] != ref.enthalpy || cp[i] != ref.cp || k[i] != ref.conductivity) {
            throw std::runtime_error("evaluate_supercritical_range differed from exact evaluate_state at i="
                                     + std::to_string(i));
        }
    }

    // Verify sCO2 envelope box acceptance and out-of-envelope rejection.
    const std::vector<double> sco2_t{310.0, 350.0, 450.0, 500.0};
    const std::vector<double> sco2_p{8.5e6, 10.0e6, 12.0e6, 15.0e6};
    if (!eos_range.is_verified_supercritical_box(tpmshx::Fluid::sco2, sco2_t.data(), sco2_p.data(), sco2_t.size())) {
        throw std::runtime_error("Valid sCO2 box was rejected");
    }
    const std::vector<double> sco2_low_t{250.0, 350.0, 450.0, 500.0};
    if (eos_range.is_verified_supercritical_box(tpmshx::Fluid::sco2, sco2_low_t.data(), sco2_p.data(), sco2_t.size())) {
        throw std::runtime_error("Out-of-envelope sCO2 temperature was accepted");
    }
}

}  // namespace

int main() {
    try {
        test_krylov_kernels();
        test_isothermal_invariance_3d();
        test_counterflow_air_water_conservation_and_bounds_3d();
        test_crossflow_constant_cp_3d();
        test_enthalpy_jacobian_directional_derivative();
        test_block_thermal_gmg_skew_sou_and_coarse_reuse();
        test_supercritical_co2_eos_range_bit_exact();
        std::cout << "Coupled thermal 3D unit: Krylov, isothermal, Air/Water, crossflow, SOU Jacobian FD, Block-GMG reuse, and supercritical CO2 EOS passed\n";
        return 0;
    } catch (const std::exception& e) {
        std::cerr << e.what() << '\n';
        return 1;
    }
}
