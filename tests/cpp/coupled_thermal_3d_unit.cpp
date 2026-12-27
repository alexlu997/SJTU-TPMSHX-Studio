#include "tpmshx/conservative_energy.hpp"
#include "tpmshx/enthalpy_driver.hpp"
#include "tpmshx/enthalpy_eos.hpp"
#include "tpmshx/fluid_properties.hpp"
#include "tpmshx/model_h_3d.hpp"
#include "tpmshx/thread_pool.hpp"
#include "linalg/simd_kernels.hpp"
#include "thermal/coupled_thermal_linear.hpp"
#include "thermal/enthalpy_jacobian.hpp"
#include "thermal/eos_pt_table.hpp"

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

    // P5S-R5: single-cell >25% diagonal drop on side B must also invalidate coarse reuse.
    linear.invalidate(true);
    const std::size_t p_b = (3U * ny + 2U) * nz + 2U;
    const double saved_cpb = cpb[p_b], saved_hb = hb[p_b];
    cpb[p_b] *= 0.45;
    hb[p_b] = cpb[p_b] * tb[p_b];
    tpmshx::enthalpy_detail::assemble_enthalpy_jacobian(grid, sides, cview(ks), true, jac, pool);
    if (!linear.build_preconditioner(grid, mesh, sv_a, sv_b, cview(ks), true, cur, jac, cview(cpa), cview(cpb), pool)) {
        throw std::runtime_error("BlockThermalGmg rebuild after side-B local drift failed");
    }
    if (linear.reused_coarse()) {
        throw std::runtime_error("BlockThermalGmg reused coarse hierarchy across 55% side-B local cp drop");
    }
    cpb[p_b] = saved_cpb;
    hb[p_b] = saved_hb;
    tpmshx::enthalpy_detail::assemble_enthalpy_jacobian(grid, sides, cview(ks), true, jac, pool);
    if (!linear.build_preconditioner(grid, mesh, sv_a, sv_b, cview(ks), true, cur, jac, cview(cpa), cview(cpb), pool)) {
        throw std::runtime_error("BlockThermalGmg restore after side-B test failed");
    }

    // Large (>25%) diagonal drift on side A forces coarse rebuild.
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

void test_co2_single_phase_box_and_saturation_table_rejection() {
    // P5S-R1 / P5S-R4: verify continuous CO2 single-phase box certification.
    constexpr double p_sat_probe = 5974000.0;
    constexpr double t_sat = 294.9412747638863;

    if (!tpmshx::is_certified_single_phase_co2_box(tpmshx::Fluid::co2, 300.0, 450.0, 8.0e6, 8.5e6)) {
        throw std::runtime_error("Valid supercritical CO2 box was rejected");
    }
    if (!tpmshx::is_certified_single_phase_co2_box(tpmshx::Fluid::co2, 240.0, 280.0, 5.95e6, 6.05e6)) {
        throw std::runtime_error("Valid pure subcooled liquid CO2 box was rejected");
    }
    if (!tpmshx::is_certified_single_phase_co2_box(tpmshx::Fluid::co2, 310.0, 380.0, 5.95e6, 6.05e6)) {
        throw std::runtime_error("Valid pure superheated gas CO2 box was rejected");
    }
    if (tpmshx::is_certified_single_phase_co2_box(tpmshx::Fluid::co2, t_sat - 10.0, t_sat + 10.0, 5.95e6, 6.05e6)) {
        throw std::runtime_error("Saturation-crossing CO2 box was accepted");
    }
    if (tpmshx::is_certified_single_phase_co2_box(tpmshx::Fluid::co2, 250.0, t_sat - 0.3, 5.95e6, 6.05e6)) {
        throw std::runtime_error("Near-saturation CO2 liquid box within 0.5 K margin was accepted");
    }
    if (tpmshx::is_certified_single_phase_co2_box(tpmshx::Fluid::co2, 300.0, 350.0, 7.37e6, 7.38e6)) {
        throw std::runtime_error("Critical-pressure-straddling CO2 box was accepted");
    }
    if (tpmshx::is_certified_single_phase_co2_box(tpmshx::Fluid::co2, 210.0, 320.0, 8.0e6, 8.5e6)) {
        throw std::runtime_error("Below-melting CO2 box was accepted");
    }

    tpmshx::ThreadPool pool(4);
    tpmshx::EosPtTable tbl;
    for (const std::size_t np : {std::size_t{1}, std::size_t{3}, std::size_t{9}}) {
        const double p_lo = (np == 1) ? p_sat_probe : 5.95e6;
        const double p_hi = (np == 1) ? p_sat_probe : 6.05e6;
        if (tbl.build_energy(tpmshx::Fluid::co2, tpmshx::EnergyRelation::eos_h_TP,
                             t_sat - 10.0, t_sat + 10.0, p_lo, p_hi, pool, 1025, np)) {
            throw std::runtime_error("EosPtTable::build_energy accepted saturation-crossing CO2 box");
        }
        if (tbl.build_transport(tpmshx::Fluid::co2, t_sat - 10.0, t_sat + 10.0, p_lo, p_hi, pool, 513, np)) {
            throw std::runtime_error("EosPtTable::build_transport accepted saturation-crossing CO2 box");
        }
    }
    // P5S-R4 cross-phase fallback: after build_transport rejects, per-cell transport must reject Ts.
    {
        tpmshx::PropertyEvaluator prop_eval;
        bool sat_rejected = false;
        try {
            (void)prop_eval.transport(tpmshx::Fluid::co2, t_sat, p_sat_probe);
        } catch (const std::exception&) {
            sat_rejected = true;
        }
        if (!sat_rejected) {
            throw std::runtime_error("PropertyEvaluator::transport accepted saturated CO2 point");
        }
    }
    // P5S-R1 inter-column pressure & P5S-R4 32768-cell single-pressure transport cross-phase check.
    {
        constexpr double p_inter = 5987000.0;
        const double t_lo_r4 = 291.31;
        const double t_hi_r4 = 291.31 + 0.892 * 14.0;
        if (tbl.build_energy(tpmshx::Fluid::co2, tpmshx::EnergyRelation::eos_h_TP,
                             t_sat - 10.0, t_sat + 10.0, 5.95e6, 6.05e6, pool, 1025, 9)
            || tbl.build_energy(tpmshx::Fluid::co2, tpmshx::EnergyRelation::eos_h_TP,
                                t_sat - 10.0, t_sat + 10.0, 5.50e6, 6.50e6, pool, 513, 9)
            || tbl.build_transport(tpmshx::Fluid::co2, t_lo_r4, t_hi_r4, p_sat_probe, p_sat_probe, pool, 513, 1)
            || tpmshx::is_certified_single_phase_co2_box(tpmshx::Fluid::co2, t_sat - 1.0, t_sat + 1.0, p_inter, p_inter)) {
            throw std::runtime_error("Inter-column or wide-span saturation-crossing CO2 table was accepted");
        }
    }

    // P5S-R3: verify 513x9 sCO2 transport table stays within 1e-3 max relative error
    // across the near-pseudocritical box 300-320 K x 7.901-8.059 MPa (4141 points).
    {
        tpmshx::EosPtTable t_tbl;
        if (!t_tbl.build_transport(tpmshx::Fluid::sco2, 300.0, 320.0, 7.901e6, 8.059e6, pool, 513, 9)) {
            throw std::runtime_error("EosPtTable::build_transport failed on valid sCO2 box");
        }
        tpmshx::PropertyEvaluator prop_eval;
        double max_rho_rel = 0.0, max_mu_rel = 0.0;
        for (int i = 0; i <= 100; ++i) {
            const double T = 304.0 + 0.06 * static_cast<double>(i);
            for (int j = 0; j <= 40; ++j) {
                const double P = 7901000.0 + 3950.0 * static_cast<double>(j);
                tpmshx::FluidProperties approx{};
                if (!t_tbl.lookup_transport(T, P, approx)) {
                    throw std::runtime_error("EosPtTable::lookup_transport missed interior sCO2 point");
                }
                const auto exact = prop_eval.transport(tpmshx::Fluid::sco2, T, P);
                max_rho_rel = std::max(max_rho_rel, std::abs(approx.rho - exact.rho) / exact.rho);
                max_mu_rel = std::max(max_mu_rel, std::abs(approx.mu - exact.mu) / exact.mu);
            }
        }
        if (!(max_rho_rel < 1.0e-3) || !(max_mu_rel < 1.0e-3)) {
            throw std::runtime_error("513x9 sCO2 transport table exceeded 0.1% relative error: rho="
                                     + std::to_string(max_rho_rel) + " mu=" + std::to_string(max_mu_rel));
        }
    }

    // Verify EnthalpyRun rejects saturation cell at Ts on both 4096 and 16384 cells,
    // both strict and relaxed, and both side orderings (A=CO2 and B=CO2).
    tpmshx::EnthalpyEOS ref_eos;
    const double h_liq = ref_eos.evaluate_state(tpmshx::Fluid::co2, t_sat - 1e-4, p_sat_probe, "ref").enthalpy;
    const double h_gas = ref_eos.evaluate_state(tpmshx::Fluid::co2, t_sat + 1e-4, p_sat_probe, "ref").enthalpy;
    for (const std::size_t nx : {std::size_t{32}, std::size_t{128}}) {
        constexpr std::size_t ny = 16, nz = 8;
        const std::size_t n = nx * ny * nz;
        std::vector<double> dx(nx, 0.001), dy(ny, 0.001), dz(nz, 0.001);
        const tpmshx::GridView grid{nx, ny, nz, cview(dx), cview(dy), cview(dz)};
        std::vector<double> eps(n, 0.5), hv(n, 1.0e4), ks(n, 16.0);
        std::vector<double> p_co2(n, 6.05e6), p_wat(n, 0.2e6);
        p_co2[0] = 5.95e6;
        p_co2[42] = p_sat_probe;
        std::vector<double> mx_pos((nx + 1) * ny * nz, 1.0e-4), mx_neg((nx + 1) * ny * nz, -1.0e-4);
        std::vector<double> my(nx * (ny + 1) * nz, 0.0), mz(nx * ny * (nz + 1), 0.0);

        for (const bool relaxed : {false, true}) {
            for (const bool swap_sides : {false, true}) {
                tpmshx::EnthalpySideView s_co2{};
                s_co2.fluid = tpmshx::Fluid::co2;
                s_co2.energy = tpmshx::EnergyRelation::eos_h_TP;
                s_co2.conductivity_source = tpmshx::ConductivitySource::local_eos;
                s_co2.inlet_direction = swap_sides ? 1 : 0;
                s_co2.inlet_temperature = t_sat + 10.0;
                s_co2.inlet_pressure = 6.05e6;
                s_co2.pressure = cview(p_co2);
                s_co2.epsilon = cview(eps);
                s_co2.hv = cview(hv);
                s_co2.mass_x = cview(swap_sides ? mx_neg : mx_pos);
                s_co2.mass_y = cview(my);
                s_co2.mass_z = cview(mz);

                tpmshx::EnthalpySideView s_wat{};
                s_wat.fluid = tpmshx::Fluid::water;
                s_wat.energy = tpmshx::EnergyRelation::integral_cp_T;
                s_wat.conductivity_source = tpmshx::ConductivitySource::local_eos;
                s_wat.inlet_direction = swap_sides ? 0 : 1;
                s_wat.inlet_temperature = t_sat - 10.0;
                s_wat.inlet_pressure = 0.2e6;
                s_wat.pressure = cview(p_wat);
                s_wat.epsilon = cview(eps);
                s_wat.hv = cview(hv);
                s_wat.mass_x = cview(swap_sides ? mx_pos : mx_neg);
                s_wat.mass_y = cview(my);
                s_wat.mass_z = cview(mz);

                tpmshx::EnthalpyControl ctrl = tpmshx::full_enthalpy_control(3);
                ctrl.cpu_threads = 4;
                ctrl.skip_final_heos_refresh = relaxed;

                // Cell 42 at exact saturation temperature Ts must fail immediately.
                std::vector<double> ha(n), hb(n), ta(n, t_sat + 10.0), tb(n, t_sat - 10.0), ts(n, t_sat);
                if (swap_sides) {
                    ta.assign(n, t_sat - 10.0);
                    tb.assign(n, t_sat + 10.0);
                    tb[42] = t_sat;
                } else {
                    ta[42] = t_sat;
                }
                tpmshx::EnthalpyStateView st{mview(ha), mview(hb), mview(ta), mview(tb), mview(ts), true, true, false};
                bool rejected = false;
                try {
                    tpmshx::EnthalpyRun run(grid, swap_sides ? s_wat : s_co2, swap_sides ? s_co2 : s_wat,
                                            cview(ks), st, ctrl);
                } catch (const std::exception&) {
                    rejected = true;
                }
                if (!rejected) {
                    throw std::runtime_error("EnthalpyRun accepted saturated CO2 cell");
                }

                // Adjacent single-phase points Ts +/- 1e-4 K must initialize to exact HEOS h (never table average).
                if (nx == 32 && !swap_sides && !relaxed) {
                    for (const double offset : {-1e-4, +1e-4}) {
                        ta.assign(n, t_sat + 10.0);
                        ta[42] = t_sat + offset;
                        tpmshx::EnthalpyStateView st_ok{mview(ha), mview(hb), mview(ta), mview(tb), mview(ts), true, true, false};
                        tpmshx::EnthalpyRun run(grid, s_co2, s_wat, cview(ks), st_ok, ctrl);
                        const auto snap = run.snapshot();
                        if (snap.table_enabled[0]) {
                            throw std::runtime_error("Saturation-crossing CO2 run enabled energy table");
                        }
                        const double expected_h = (offset < 0.) ? h_liq : h_gas;
                        if (ha[42] != expected_h) {
                            throw std::runtime_error("CO2 state near saturation differed from exact HEOS");
                        }
                    }
                }
            }
        }
    }
    // Wide pressure span (>2%, 5.5-6.5 MPa) relaxed intermediate step must also reject saturated CO2.
    {
        constexpr std::size_t nx = 32, ny = 16, nz = 8;
        constexpr std::size_t n = nx * ny * nz;
        std::vector<double> dx(nx, 0.001), dy(ny, 0.001), dz(nz, 0.001);
        const tpmshx::GridView grid{nx, ny, nz, cview(dx), cview(dy), cview(dz)};
        std::vector<double> eps(n, 0.5), hv(n, 1.0e4), ks(n, 16.0);
        std::vector<double> p_co2(n, 6.50e6), p_wat(n, 0.2e6);
        p_co2[0] = 5.50e6;
        p_co2[42] = p_sat_probe;
        std::vector<double> mx_pos((nx + 1) * ny * nz, 1.0e-4), mx_neg((nx + 1) * ny * nz, -1.0e-4);
        std::vector<double> my(nx * (ny + 1) * nz, 0.0), mz(nx * ny * (nz + 1), 0.0);
        tpmshx::EnthalpySideView s_co2{};
        s_co2.fluid = tpmshx::Fluid::co2;
        s_co2.energy = tpmshx::EnergyRelation::eos_h_TP;
        s_co2.conductivity_source = tpmshx::ConductivitySource::local_eos;
        s_co2.inlet_direction = 0;
        s_co2.inlet_temperature = t_sat + 10.0;
        s_co2.inlet_pressure = 6.50e6;
        s_co2.pressure = cview(p_co2);
        s_co2.epsilon = cview(eps);
        s_co2.hv = cview(hv);
        s_co2.mass_x = cview(mx_pos);
        s_co2.mass_y = cview(my);
        s_co2.mass_z = cview(mz);
        tpmshx::EnthalpySideView s_wat{};
        s_wat.fluid = tpmshx::Fluid::water;
        s_wat.energy = tpmshx::EnergyRelation::integral_cp_T;
        s_wat.conductivity_source = tpmshx::ConductivitySource::local_eos;
        s_wat.inlet_direction = 1;
        s_wat.inlet_temperature = t_sat - 10.0;
        s_wat.inlet_pressure = 0.2e6;
        s_wat.pressure = cview(p_wat);
        s_wat.epsilon = cview(eps);
        s_wat.hv = cview(hv);
        s_wat.mass_x = cview(mx_neg);
        s_wat.mass_y = cview(my);
        s_wat.mass_z = cview(mz);
        tpmshx::EnthalpyControl ctrl = tpmshx::full_enthalpy_control(3);
        ctrl.cpu_threads = 4;
        ctrl.skip_final_heos_refresh = true;
        std::vector<double> ha(n), hb(n), ta(n, t_sat + 10.0), tb(n, t_sat - 10.0), ts(n, t_sat);
        ta[42] = t_sat;
        tpmshx::EnthalpyStateView st{mview(ha), mview(hb), mview(ta), mview(tb), mview(ts), true, true, false};
        bool rejected = false;
        try {
            tpmshx::EnthalpyRun run(grid, s_co2, s_wat, cview(ks), st, ctrl);
        } catch (const std::exception&) {
            rejected = true;
        }
        if (!rejected) {
            throw std::runtime_error("Wide-span relaxed EnthalpyRun accepted saturated CO2 cell");
        }
    }
}

void test_coupled_gmres_ill_conditioned_dgks_07() {
    // P5S-R6: exercise multi-threaded cache_dots + DGKS 0.7 on a stiff non-symmetric n=16384 matrix.
    constexpr int n = 16384;
    std::vector<Eigen::Triplet<double>> trips;
    trips.reserve(static_cast<std::size_t>(n) * 3);
    for (int i = 0; i < n; ++i) {
        const double diag = 4.0 + 9996.0 * (static_cast<double>(i % 64) / 63.0);
        trips.emplace_back(i, i, diag);
        if (i > 0) trips.emplace_back(i, i - 1, -0.45 * diag);
        if (i + 1 < n) trips.emplace_back(i, i + 1, 0.25 * diag);
    }
    tpmshx::model_h_coupled::SparseMatrix A(n, n);
    A.setFromTriplets(trips.begin(), trips.end());
    A.makeCompressed();

    Eigen::VectorXd x_true(n);
    for (int i = 0; i < n; ++i) {
        x_true[i] = std::sin(0.017 * static_cast<double>(i + 1)) + 0.1 * std::cos(0.31 * static_cast<double>(i));
    }
    const Eigen::VectorXd rhs = A * x_true;
    Eigen::VectorXd inv_diag(n);
    for (int i = 0; i < n; ++i) inv_diag[i] = 1.0 / A.coeff(i, i);

    tpmshx::model_h_coupled::GmresPolicy pol;
    pol.restart = 25;
    pol.max_krylov = 250;
    pol.mid_rebuild_krylov = 125;
    pol.slow_invalidate_krylov = 250;
    pol.true_residual_limit = 1e-8;

    tpmshx::ThreadPool pool(4);
    tpmshx::model_h_coupled::GmresWorkspace ws;
    const auto out = tpmshx::model_h_coupled::solve_coupled_gmres(
        rhs, pol, false, A,
        [&](const double* in, Eigen::VectorXd& z) {
            z.resize(n);
            for (int i = 0; i < n; ++i) z[i] = in[i] * inv_diag[i];
        },
        []() {}, []() { return false; },
        tpmshx::model_h_coupled::GmresDiagnosticContext{"unit", 1}, &pool, &ws, nullptr);
    const double exact_rel = (rhs - A * out.delta).norm() / rhs.norm();
    if (!(exact_rel <= 1e-8) || !(out.true_residual <= 1e-8) || !out.delta.allFinite()) {
        throw std::runtime_error("Ill-conditioned GMRES DGKS 0.7 failed true residual check: "
                                 + std::to_string(exact_rel));
    }
    const double err = (out.delta - x_true).norm() / x_true.norm();
    if (!(err < 1e-7)) {
        throw std::runtime_error("Ill-conditioned GMRES solution accuracy degraded: " + std::to_string(err));
    }
}

void test_enthalpy_run_direct_restore_physics_rejection() {
    // P5S-R2 Layer-1: direct EnthalpyRun restore (without full_run_state seal) must reject
    // tampered transport properties, enthalpy, factor anchor, temperature_update, and audit.
    constexpr std::size_t nx = 16, ny = 16, nz = 16;
    constexpr std::size_t n = nx * ny * nz;
    std::vector<double> dx(nx, 0.004), dy(ny, 0.002), dz(nz, 0.002);
    const tpmshx::GridView grid{nx, ny, nz, cview(dx), cview(dy), cview(dz)};
    std::vector<double> eps(n, 0.5), hv_a(n, 4.0e4), hv_b(n, 8.0e4), ks(n, 16.0);
    std::vector<double> pa(n, 10.0e6), pb(n, 0.2e6);
    std::vector<double> mxa((nx + 1) * ny * nz, 0.02 / static_cast<double>(ny * nz));
    std::vector<double> mxb((nx + 1) * ny * nz, -0.05 / static_cast<double>(ny * nz));
    std::vector<double> my(nx * (ny + 1) * nz, 0.0), mz(nx * ny * (nz + 1), 0.0);

    tpmshx::EnthalpySideView sa{};
    sa.fluid = tpmshx::Fluid::sco2;
    sa.energy = tpmshx::EnergyRelation::eos_h_TP;
    sa.conductivity_source = tpmshx::ConductivitySource::local_eos;
    sa.inlet_direction = 0;
    sa.inlet_temperature = 380.0;
    sa.inlet_pressure = 10.0e6;
    sa.pressure = cview(pa);
    sa.epsilon = cview(eps);
    sa.hv = cview(hv_a);
    sa.mass_x = cview(mxa);
    sa.mass_y = cview(my);
    sa.mass_z = cview(mz);

    tpmshx::EnthalpySideView sb{};
    sb.fluid = tpmshx::Fluid::water;
    sb.energy = tpmshx::EnergyRelation::integral_cp_T;
    sb.conductivity_source = tpmshx::ConductivitySource::local_eos;
    sb.inlet_direction = 1;
    sb.inlet_temperature = 300.0;
    sb.inlet_pressure = 0.2e6;
    sb.pressure = cview(pb);
    sb.epsilon = cview(eps);
    sb.hv = cview(hv_b);
    sb.mass_x = cview(mxb);
    sb.mass_y = cview(my);
    sb.mass_z = cview(mz);

    tpmshx::EnthalpyControl ctrl = tpmshx::full_enthalpy_control(3);
    ctrl.cpu_threads = 4;
    std::vector<double> ha(n), hb(n), ta(n, 380.0), tb(n, 300.0), ts(n, 340.0);
    tpmshx::EnthalpyStateView st{mview(ha), mview(hb), mview(ta), mview(tb), mview(ts), false, false, false};
    tpmshx::EnthalpyRun run(grid, sa, sb, cview(ks), st, ctrl);
    run.advance();
    const auto saved = run.snapshot();

    // Clean restore must succeed.
    {
        std::vector<double> ha2(n), hb2(n), ta2(n), tb2(n), ts2(n);
        tpmshx::EnthalpyStateView st2{mview(ha2), mview(hb2), mview(ta2), mview(tb2), mview(ts2), false, false, false};
        tpmshx::EnthalpyRun restored(grid, sa, sb, cview(ks), st2, ctrl, saved);
        if (restored.phase() != tpmshx::EnthalpyPhase::active) {
            throw std::runtime_error("Clean EnthalpyRun restore was not active");
        }
    }

    auto expect_reject = [&](tpmshx::EnthalpyRunState broken, const char* label) {
        std::vector<double> ha2(n), hb2(n), ta2(n), tb2(n), ts2(n);
        tpmshx::EnthalpyStateView st2{mview(ha2), mview(hb2), mview(ta2), mview(tb2), mview(ts2), false, false, false};
        bool rejected = false;
        try {
            tpmshx::EnthalpyRun restored(grid, sa, sb, cview(ks), st2, ctrl, broken);
        } catch (const std::invalid_argument&) {
            rejected = true;
        }
        if (!rejected) throw std::runtime_error(std::string("Direct EnthalpyRun restore accepted tampered ") + label);
    };

    { auto b = saved; b.sides[0].transport[0][0] *= 1.2; expect_reject(std::move(b), "cp"); }
    { auto b = saved; b.sides[0].transport[1][0] *= 1.1; expect_reject(std::move(b), "dh"); }
    { auto b = saved; b.fields[0][0] += 1.0; expect_reject(std::move(b), "h_a"); }
    { auto b = saved; b.factor->inputs[1][0] *= 1.4; expect_reject(std::move(b), "factor.inputs"); }
    { auto b = saved; b.result.temperature_update = *b.result.temperature_update + 1e-9; expect_reject(std::move(b), "temperature_update"); }
    { auto b = saved; b.result.final_audit->equation_ratio = std::nextafter(b.result.final_audit->equation_ratio, 1.0); expect_reject(std::move(b), "equation_ratio"); }
    { auto b = saved; b.result.q_a += 1e-6; expect_reject(std::move(b), "q_a"); }
    {
        // iterations == 0 must still reject any saved factor.
        auto b = saved;
        b.result.iterations = 0;
        b.result.temperature_update.reset();
        b.result.final_audit.reset();
        b.acceleration.x.clear();
        b.acceleration.r.clear();
        expect_reject(std::move(b), "iter0_with_factor");
    }
}

void test_enthalpy_run_step1_dual_anchor_and_factor_validation() {
    // P5S-R2a + P5S-R2b:
    // 1) nx=32 (n=8192) with warm_solid=true at 1050 K / 1200 K legitimately produces
    //    iterations==1 with both fine SOU factor and coarse FOU factor; direct restore
    //    must accept it across 1/8/16 threads and converge bit-identically on same thread.
    // 2) Factor array length/finiteness/domain must be validated before any indexing for
    //    prepared and outer_transport conductivity sources across both sides and anchors.
    constexpr std::size_t nx = 32, ny = 16, nz = 16;
    constexpr std::size_t n = nx * ny * nz;
    std::vector<double> dx(nx, 0.004), dy(ny, 0.002), dz(nz, 0.002);
    const tpmshx::GridView grid{nx, ny, nz, cview(dx), cview(dy), cview(dz)};
    std::vector<double> eps(n, 0.5), hv_a(n, 4.0e4), hv_b(n, 8.0e4), ks(n, 16.0);
    std::vector<double> pa(n, 10.0e6), pb(n, 0.2e6);
    std::vector<double> keff_a(n, 0.05), keff_b(n, 0.30);
    std::vector<double> mxa((nx + 1) * ny * nz, 0.02 / static_cast<double>(ny * nz));
    std::vector<double> mxb((nx + 1) * ny * nz, -0.05 / static_cast<double>(ny * nz));
    std::vector<double> my(nx * (ny + 1) * nz, 0.0), mz(nx * ny * (nz + 1), 0.0);

    auto make_sides = [&](tpmshx::ConductivitySource src_a, tpmshx::ConductivitySource src_b) {
        tpmshx::EnthalpySideView sa{};
        sa.fluid = tpmshx::Fluid::sco2;
        sa.energy = tpmshx::EnergyRelation::eos_h_TP;
        sa.conductivity_source = src_a;
        sa.inlet_direction = 0;
        sa.inlet_temperature = 380.0;
        sa.inlet_pressure = 10.0e6;
        sa.pressure = cview(pa);
        sa.epsilon = cview(eps);
        sa.hv = cview(hv_a);
        if (src_a != tpmshx::ConductivitySource::local_eos) sa.effective_conductivity = cview(keff_a);
        sa.mass_x = cview(mxa);
        sa.mass_y = cview(my);
        sa.mass_z = cview(mz);

        tpmshx::EnthalpySideView sb{};
        sb.fluid = tpmshx::Fluid::water;
        sb.energy = tpmshx::EnergyRelation::integral_cp_T;
        sb.conductivity_source = src_b;
        sb.inlet_direction = 1;
        sb.inlet_temperature = 300.0;
        sb.inlet_pressure = 0.2e6;
        sb.pressure = cview(pb);
        sb.epsilon = cview(eps);
        sb.hv = cview(hv_b);
        if (src_b != tpmshx::ConductivitySource::local_eos) sb.effective_conductivity = cview(keff_b);
        sb.mass_x = cview(mxb);
        sb.mass_y = cview(my);
        sb.mass_z = cview(mz);
        return std::pair{sa, sb};
    };

    // Part 1 (P5S-R2a): warm_solid=true at 340 K (control), 1050 K, and 1200 K.
    const auto [sa_loc, sb_loc] = make_sides(tpmshx::ConductivitySource::local_eos,
                                             tpmshx::ConductivitySource::local_eos);
    for (const double ts_init : {340.0, 1050.0, 1200.0}) {
        tpmshx::EnthalpyControl ctrl = tpmshx::full_enthalpy_control(30);
        ctrl.cpu_threads = 8;
        std::vector<double> ha(n), hb(n), ta(n, 380.0), tb(n, 300.0), ts(n, ts_init);
        tpmshx::EnthalpyStateView st{mview(ha), mview(hb), mview(ta), mview(tb), mview(ts), false, false, true};
        tpmshx::EnthalpyRun direct(grid, sa_loc, sb_loc, cview(ks), st, ctrl);
        direct.advance();
        if (direct.phase() != tpmshx::EnthalpyPhase::active) {
            throw std::runtime_error("Expected active phase after step 1 for ts_init=" + std::to_string(ts_init));
        }
        const auto saved = direct.snapshot();
        if (saved.result.iterations != 1 || !saved.factor || !saved.factor_valid) {
            throw std::runtime_error("Unexpected step-1 snapshot factor state");
        }
        if (ts_init >= 1000.0) {
            if (!saved.factor->second_order || !saved.coarse_factor || saved.coarse_factor->second_order) {
                throw std::runtime_error("Expected step-1 dual-anchor (SOU fine + FOU coarse) at ts_init="
                                         + std::to_string(ts_init));
            }
        }
        while (direct.phase() == tpmshx::EnthalpyPhase::active) direct.advance();
        const auto ref_res = direct.take_result();
        if (ref_res.stop != tpmshx::EnthalpyStop::converged) {
            throw std::runtime_error("Direct warm-solid run did not converge at ts_init=" + std::to_string(ts_init));
        }

        for (const std::size_t target_threads : {std::size_t{1}, std::size_t{8}, std::size_t{16}}) {
            auto rctrl = ctrl;
            rctrl.cpu_threads = target_threads;
            std::vector<double> ha2(n), hb2(n), ta2(n), tb2(n), ts2(n);
            tpmshx::EnthalpyStateView st2{mview(ha2), mview(hb2), mview(ta2), mview(tb2), mview(ts2), false, false, true};
            tpmshx::EnthalpyRun resumed(grid, sa_loc, sb_loc, cview(ks), st2, rctrl, saved);
            if (resumed.phase() != tpmshx::EnthalpyPhase::active) {
                throw std::runtime_error("Restored step-1 dual-anchor run was not active");
            }
            while (resumed.phase() == tpmshx::EnthalpyPhase::active) resumed.advance();
            const auto res2 = resumed.take_result();
            if (res2.stop != tpmshx::EnthalpyStop::converged) {
                throw std::runtime_error("Restored step-1 dual-anchor run did not converge");
            }
            if (target_threads == ctrl.cpu_threads) {
                if (res2.iterations != ref_res.iterations || res2.q_a != ref_res.q_a || res2.q_b != ref_res.q_b
                    || ta2 != ta || tb2 != tb || ts2 != ts) {
                    throw std::runtime_error("Same-thread restored step-1 dual-anchor run differed from direct");
                }
            }
        }

        // Layer-1 must still reject tampered step-1 coarse_factor anchor.
        if (saved.coarse_factor) {
            auto bad = saved;
            bad.coarse_factor->inputs[1][0] *= 1.4;
            std::vector<double> ha2(n), hb2(n), ta2(n), tb2(n), ts2(n);
            tpmshx::EnthalpyStateView st2{mview(ha2), mview(hb2), mview(ta2), mview(tb2), mview(ts2), false, false, true};
            bool rejected = false;
            try {
                tpmshx::EnthalpyRun r(grid, sa_loc, sb_loc, cview(ks), st2, ctrl, bad);
            } catch (const std::invalid_argument&) {
                rejected = true;
            }
            if (!rejected) throw std::runtime_error("Step-1 tampered coarse_factor cp was accepted");
        }
    }

    // Part 2 (P5S-R2b): validate all 6 arrays of fine and coarse factor anchors before indexing
    // for both prepared and outer_transport conductivity sources on both sides A and B.
    for (const auto src : {tpmshx::ConductivitySource::prepared, tpmshx::ConductivitySource::outer_transport}) {
        const auto ext_sides = make_sides(src, src);
        tpmshx::EnthalpyControl ctrl = tpmshx::full_enthalpy_control(30);
        ctrl.cpu_threads = 4;
        std::vector<double> ha(n), hb(n), ta(n, 380.0), tb(n, 300.0), ts(n, 1050.0);
        tpmshx::EnthalpyStateView st{mview(ha), mview(hb), mview(ta), mview(tb), mview(ts), false, false, true};
        tpmshx::EnthalpyRun run(grid, ext_sides.first, ext_sides.second, cview(ks), st, ctrl);
        run.advance();
        const auto saved = run.snapshot();
        if (!saved.factor || !saved.coarse_factor) {
            throw std::runtime_error("Expected both fine and coarse factors for R2b validation test");
        }
        auto expect_bad = [&](tpmshx::EnthalpyRunState broken, const char* label) {
            std::vector<double> ha2(n), hb2(n), ta2(n), tb2(n), ts2(n);
            tpmshx::EnthalpyStateView st2{mview(ha2), mview(hb2), mview(ta2), mview(tb2), mview(ts2), false, false, true};
            bool rejected = false;
            try {
                tpmshx::EnthalpyRun restored(grid, ext_sides.first, ext_sides.second, cview(ks), st2, ctrl, broken);
            } catch (const std::invalid_argument&) {
                rejected = true;
            }
            if (!rejected) throw std::runtime_error(std::string("R2b failed to reject ") + label);
        };
        for (const bool use_coarse : {false, true}) {
            for (std::size_t s = 0; s < 2; ++s) {
                for (std::size_t slot = 0; slot < 3; ++slot) {
                    const std::size_t idx = 3 * s + slot;
                    { auto b = saved; (use_coarse ? b.coarse_factor : b.factor)->inputs[idx].clear(); expect_bad(std::move(b), "empty"); }
                    { auto b = saved; (use_coarse ? b.coarse_factor : b.factor)->inputs[idx].resize(n - 1); expect_bad(std::move(b), "short"); }
                    { auto b = saved; (use_coarse ? b.coarse_factor : b.factor)->inputs[idx].push_back(1.0); expect_bad(std::move(b), "long"); }
                    { auto b = saved; (use_coarse ? b.coarse_factor : b.factor)->inputs[idx][0] = std::numeric_limits<double>::quiet_NaN(); expect_bad(std::move(b), "nan"); }
                }
                { auto b = saved; (use_coarse ? b.coarse_factor : b.factor)->inputs[3 * s + 1][0] = 0.0; expect_bad(std::move(b), "nonpositive_cp"); }
                { auto b = saved; (use_coarse ? b.coarse_factor : b.factor)->inputs[3 * s + 2][0] = -1.0; expect_bad(std::move(b), "negative_k"); }
                { auto b = saved; (use_coarse ? b.coarse_factor : b.factor)->inputs[3 * s + 2][0] += 1e-6; expect_bad(std::move(b), "tampered_ext_k"); }
            }
        }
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
        test_co2_single_phase_box_and_saturation_table_rejection();
        test_coupled_gmres_ill_conditioned_dgks_07();
        test_enthalpy_run_direct_restore_physics_rejection();
        test_enthalpy_run_step1_dual_anchor_and_factor_validation();
        std::cout << "Coupled thermal 3D unit: Krylov, isothermal, Air/Water, crossflow, SOU Jacobian FD, Block-GMG reuse, supercritical CO2 EOS, saturation rejection, direct restore guards, step-1 dual-anchor restore, and factor array pre-validation passed\n";
        return 0;
    } catch (const std::exception& e) {
        std::cerr << e.what() << '\n';
        return 1;
    }
}
