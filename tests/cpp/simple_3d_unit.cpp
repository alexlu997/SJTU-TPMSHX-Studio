#include "tpmshx/simple_3d.hpp"
#include "tpmshx/simple_pressure.hpp"
#include "tpmshx/thread_pool.hpp"
#include <atomic>

#include <cmath>
#include <iostream>
#include <stdexcept>
#include <vector>

namespace {

tpmshx::ArrayView<const double> cview(const std::vector<double>& a) {
    return {a.data(), a.size()};
}

tpmshx::ArrayView<double> mview(std::vector<double>& a) {
    return {a.data(), a.size()};
}

void test_analytic_3d_darcy_brinkman_channel() {
    constexpr std::size_t nx = 1, ny = 8, nz = 1;
    const double width = 0.02, height = 0.025, length = 0.032;
    const double velocity = 0.005, mu = 0.001, epsilon = 0.6, permeability = 1e-7;
    std::vector<double> dx(nx, width), dy(ny, length / static_cast<double>(ny)), dz(nz, height);
    const tpmshx::GridView grid{nx, ny, nz, cview(dx), cview(dy), cview(dz)};
    std::vector<unsigned char> outlet(nx * nz, 1);

    const std::size_t n = nx * ny * nz;
    std::vector<double> eps(n, epsilon), viscosity(n, mu), effective(n, mu / epsilon);
    std::vector<double> k(n, permeability), cf(n, 0.0), temperature(n, 300.0);
    std::vector<double> u((nx + 1) * ny * nz, 0.0);
    std::vector<double> v(nx * (ny + 1) * nz, velocity);
    std::vector<double> w(nx * ny * (nz + 1), 0.0);
    std::vector<double> p(n, 0.0), pp(n, 0.0);
    std::vector<double> du(u.size(), 0.0), dv(v.size(), 0.0), dw(w.size(), 0.0);
    std::vector<double> rho(n, 1000.0), inlet(nx * nz, velocity);
    std::vector<double> outlet_u((nx + 1) * nz, 1.0), outlet_w(nx * (nz + 1), 1.0);

    const tpmshx::Simple3DMaterialView material{
        cview(eps), cview(viscosity), cview(effective), cview(k), cview(cf), cview(temperature)};
    const tpmshx::Simple3DStateView state{
        mview(u), mview(v), mview(w), mview(p), mview(pp),
        mview(du), mview(dv), mview(dw), mview(rho), mview(inlet)};
    const tpmshx::Simple3DBoundaryView boundary{cview(outlet_u), cview(outlet_w)};

    tpmshx::Simple3DControl control{};
    control.max_iterations = 2000;
    control.inner_sweeps = 2;
    control.pressure_rebuild_every = 10;
    control.alpha_velocity = 0.7;
    control.alpha_pressure = 0.3;
    control.alpha_density = 0.3;
    control.pressure_reference_absolute = 101325.0;
    control.gas_constant = 287.05;
    control.pressure_diagonal_drift = 0.1;
    control.ideal_gas = false;
    control.massflux_inlet = false;
    control.second_order_upwind = false;
    control.convergence = {1e-9, 1e-10, 1e-10, 0.0, 1e-4, 1e-3, 2, 5, 60};

    tpmshx::Simple3DSolver solver(grid, {outlet.data(), outlet.size()});
    const auto result = solver.solve(material, boundary, state, control);
    if (!result.converged || !result.post_closure_certified) {
        throw std::runtime_error("3D analytic SIMPLE channel did not converge");
    }

    // One 3D cross-stream CV has four no-slip half-width viscous walls (x-/x+, z-/z+).
    const double mu_eff = mu / epsilon;
    const double gradient = (mu / permeability + 4.0 * mu_eff / (width * width)
                             + 4.0 * mu_eff / (height * height)) * velocity;
    for (std::size_t j = 0; j < ny; ++j) {
        const double expected = gradient * dy[0] * static_cast<double>(ny - 1 - j);
        if (std::abs(p[j] - expected) > 1e-6 || std::abs(v[j] - velocity) > 1e-11) {
            throw std::runtime_error("3D SIMPLE differs from independent Darcy-Brinkman equation");
        }
    }
    if (std::abs(v[ny] - velocity) > 1e-11 || p.back() != 0.0) {
        throw std::runtime_error("3D SIMPLE outlet velocity or pressure pin failed");
    }

    // Warm restart should confirm rapidly without losing certification.
    const auto warm = solver.solve(material, boundary, state, control);
    if (!warm.converged || !warm.post_closure_certified || warm.iterations > 40) {
        throw std::runtime_error("3D SIMPLE warm restart failed or exceeded budget");
    }
}

void test_multicell_3d_forchheimer_mass_and_symmetry() {
    constexpr std::size_t nx = 4, ny = 6, nz = 4;
    const double lx = 0.04, ly = 0.06, lz = 0.04;
    const double velocity = 0.25, rho_val = 1.2, mu = 1.8e-5, epsilon = 0.72;
    const double permeability = 2e-7, forchheimer = 80.0;
    std::vector<double> dx(nx, lx / static_cast<double>(nx));
    std::vector<double> dy(ny, ly / static_cast<double>(ny));
    std::vector<double> dz(nz, lz / static_cast<double>(nz));
    const tpmshx::GridView grid{nx, ny, nz, cview(dx), cview(dy), cview(dz)};
    std::vector<unsigned char> outlet(nx * nz, 1);

    const std::size_t n = nx * ny * nz;
    std::vector<double> eps(n, epsilon), viscosity(n, mu), effective(n, mu / epsilon);
    std::vector<double> k(n, permeability), cf(n, forchheimer), temperature(n, 320.0);
    std::vector<double> u((nx + 1) * ny * nz, 0.0);
    std::vector<double> v(nx * (ny + 1) * nz, velocity);
    std::vector<double> w(nx * ny * (nz + 1), 0.0);
    std::vector<double> p(n, 0.0), pp(n, 0.0);
    std::vector<double> du(u.size(), 0.0), dv(v.size(), 0.0), dw(w.size(), 0.0);
    std::vector<double> rho(n, rho_val), inlet(nx * nz, velocity);
    std::vector<double> outlet_u((nx + 1) * nz, 1.0), outlet_w(nx * (nz + 1), 1.0);

    const tpmshx::Simple3DMaterialView material{
        cview(eps), cview(viscosity), cview(effective), cview(k), cview(cf), cview(temperature)};
    const tpmshx::Simple3DStateView state{
        mview(u), mview(v), mview(w), mview(p), mview(pp),
        mview(du), mview(dv), mview(dw), mview(rho), mview(inlet)};
    const tpmshx::Simple3DBoundaryView boundary{cview(outlet_u), cview(outlet_w)};

    tpmshx::Simple3DControl control{};
    control.max_iterations = 800;
    control.inner_sweeps = 2;
    control.pressure_rebuild_every = 10;
    control.alpha_velocity = 0.65;
    control.alpha_pressure = 0.3;
    control.alpha_density = 0.3;
    control.pressure_reference_absolute = 101325.0;
    control.gas_constant = 287.05;
    control.pressure_diagonal_drift = 0.1;
    control.ideal_gas = false;
    control.massflux_inlet = true;
    control.second_order_upwind = true;
    control.consistent_pressure_coupling = true;
    control.convergence = {1e-8, 1e-8, 1e-8, 0.0, 1e-4, 1e-3, 2, 5, 40};

    tpmshx::Simple3DSolver solver(grid, {outlet.data(), outlet.size()});
    const auto result = solver.solve(material, boundary, state, control);
    if (!result.converged || !result.post_closure_certified) {
        throw std::runtime_error("3D multi-cell Forchheimer SIMPLE did not converge");
    }

    // Verify global mass conservation across inlet (j=0) and outlet (j=ny) faces.
    double m_in = 0.0, m_out = 0.0;
    for (std::size_t i = 0; i < nx; ++i) {
        for (std::size_t k_idx = 0; k_idx < nz; ++k_idx) {
            const double area = dx[i] * dz[k_idx];
            m_in += rho_val * v[(i * (ny + 1) + 0) * nz + k_idx] * area;
            m_out += rho_val * v[(i * (ny + 1) + ny) * nz + k_idx] * area;
        }
    }
    if (std::abs(m_in - m_out) / std::abs(m_in) > 1e-8) {
        throw std::runtime_error("3D multi-cell SIMPLE violated global mass conservation");
    }

    // Verify monotonic pressure decrease along flow direction +y on center line.
    const auto at = [](std::size_t i, std::size_t j, std::size_t k_idx,
                       std::size_t n_y, std::size_t n_z) {
        return (i * n_y + j) * n_z + k_idx;
    };
    for (std::size_t j = 0; j + 1 < ny; ++j) {
        if (!(p[at(1, j, 1, ny, nz)] > p[at(1, j + 1, 1, ny, nz)])) {
            throw std::runtime_error("3D multi-cell SIMPLE pressure did not decrease monotonically");
        }
    }
    // Verify x/z mirror symmetry of pressure field.
    for (std::size_t i = 0; i < nx; ++i) {
        for (std::size_t j = 0; j < ny; ++j) {
            for (std::size_t k_idx = 0; k_idx < nz; ++k_idx) {
                const double p_sym = p[at(nx - 1 - i, j, nz - 1 - k_idx, ny, nz)];
                if (std::abs(p[at(i, j, k_idx, ny, nz)] - p_sym) > 1e-7 * std::max(1.0, std::abs(p[0]))) {
                    throw std::runtime_error("3D multi-cell SIMPLE lost geometric symmetry");
                }
            }
        }
    }
}

void test_logical_partitions() {
    tpmshx::ThreadPool pool;
    constexpr std::size_t size = 104729;
    for (const std::size_t lanes : {1u, 4u, 2u, 8u, 1u}) {
        pool.resize(lanes, 16);
        const auto partitions = pool.thread_count() > 1 ? pool.reduction_partitions() : 1;
        auto sum = [](std::size_t lo, std::size_t hi) {
            double total = 0.;
            for (auto p = lo; p < hi; ++p) total += 1. / (1. + static_cast<double>(p));
            return total;
        };
        double reference = 0.;
        for (std::size_t i = 0; i < partitions; ++i)
            reference += sum(size * i / partitions, size * (i + 1) / partitions);
        for (int step = 0; step < 64; ++step) {
            const double actual = pool.parallel_reduce(0, size, 1024, 0., sum, [](double a, double b) { return a + b; });
            if (actual != reference) throw std::runtime_error("changed pressure reduction order");
            bool caught = false;
            try {
                pool.parallel_for(0, 31, 1, [](std::size_t lo, std::size_t) {
                    if (lo == 0) throw std::domain_error("chunk error");
                });
            } catch (const std::domain_error&) { caught = true; }
            if (!caught) throw std::runtime_error("lost a worker exception");
            std::atomic<std::size_t> visits{0};
            pool.parallel_for(0, 37, 1, [&](std::size_t lo, std::size_t hi) {
                pool.parallel_for(lo, hi, 1, [&](std::size_t a, std::size_t b) { visits += b - a; });
            });
            if (visits != 37) throw std::runtime_error("lost a nested chunk");
        }
    }
}

void test_lazy_pressure_csr_pattern() {
    constexpr std::size_t nx = 16, ny = 16, nz = 10;
    constexpr std::size_t n = nx * ny * nz;
    std::vector<double> dx(nx, 0.005), dy(ny, 0.005), dz(nz, 0.004);
    const tpmshx::GridView grid{nx, ny, nz, cview(dx), cview(dy), cview(dz)};
    std::vector<unsigned char> outlet(nx * nz, 1);

    tpmshx::SimplePressureAssembly assembly(3, grid, {outlet.data(), outlet.size()});
    if (!assembly.system().values.empty()) {
        throw std::runtime_error("3D SimplePressureAssembly eagerly allocated CSR values for n > 2000");
    }

    std::vector<double> u((nx + 1) * ny * nz, 0.0);
    std::vector<double> v(nx * (ny + 1) * nz, 0.2);
    std::vector<double> w(nx * ny * (nz + 1), 0.0);
    std::vector<double> du(u.size(), 1.0e-5), dv(v.size(), 1.0e-5), dw(w.size(), 1.0e-5);
    std::vector<double> rho_eps(n, 500.0);
    const tpmshx::SimpleFacesView<const double> vel{cview(u), cview(v), cview(w)};
    const tpmshx::SimpleFacesView<const double> d{cview(du), cview(dv), cview(dw)};

    tpmshx::StructuredPressure3D structured{};
    tpmshx::ThreadPool pool(4);
    if (!assembly.assemble_structured_3d_unchecked(grid, vel, d, cview(rho_eps), structured, &pool)) {
        throw std::runtime_error("Structured 3D pressure assembly rejected valid non-degenerate system");
    }
    if (!assembly.system().values.empty()) {
        throw std::runtime_error("Structured 3D pressure assembly unexpectedly materialized CSR storage");
    }

    const auto& csr = assembly.assemble_unchecked(grid, vel, d, cview(rho_eps), &pool);
    if (csr.values.empty() || csr.row_offsets.size() != n + 1) {
        throw std::runtime_error("Fallback CSR assembly failed to materialize CSR pattern");
    }
    for (std::size_t p = 0; p < n; ++p) {
        if (std::abs(csr.rhs[p] - structured.rhs[p]) > 1.0e-12) {
            throw std::runtime_error("Structured and CSR pressure RHS disagreed");
        }
    }
}

void test_heterogeneous_3d_face_drag_all_axes() {
    constexpr std::size_t nx = 2, ny = 2, nz = 2;
    const std::vector<double> dx = {0.011, 0.017};
    const std::vector<double> dy = {0.012, 0.019};
    const std::vector<double> dz = {0.013, 0.023};
    const tpmshx::GridView grid{nx, ny, nz, cview(dx), cview(dy), cview(dz)};
    std::vector<unsigned char> outlet(nx * nz, 1);
    const std::size_t n = nx * ny * nz;
    const auto cell = [&](std::size_t i, std::size_t j, std::size_t k) { return (i * ny + j) * nz + k; };
    const auto vidx = [&](std::size_t i, std::size_t j, std::size_t k) { return (i * (ny + 1) + j) * nz + k; };
    const auto widx = [&](std::size_t i, std::size_t j, std::size_t k) { return (i * ny + j) * (nz + 1) + k; };

    auto run_axis = [&](int axis, double k_m, double k_p, double cf_m, double cf_p,
                        double vel, tpmshx::Simple3DOrdering order) -> std::pair<double, double> {
        std::vector<double> eps(n, 0.72), mu(n, 1.0), eff(n, 1.0e-12);
        std::vector<double> k(n, 2.0), cf(n, 5.0), temp(n, 300.0);
        std::vector<double> rho(n, 2.5), p(n, 0.0), pp(n, 0.0);
        const std::size_t p_m = cell(0, 0, 0);
        const std::size_t p_p = axis == 0 ? cell(1, 0, 0) : (axis == 1 ? cell(0, 1, 0) : cell(0, 0, 1));
        k[p_m] = k_m;
        k[p_p] = k_p;
        cf[p_m] = cf_m;
        cf[p_p] = cf_p;

        std::vector<double> u((nx + 1) * ny * nz, 0.0);
        std::vector<double> v(nx * (ny + 1) * nz, 0.0);
        std::vector<double> w(nx * ny * (nz + 1), 0.0);
        std::vector<double> du(u.size(), 0.0), dv(v.size(), 0.0), dw(w.size(), 0.0);
        std::vector<double> inlet(nx * nz, 0.0);
        std::vector<double> outlet_u((nx + 1) * nz, 1.0), outlet_w(nx * (nz + 1), 1.0);
        if (axis == 0) u[cell(1, 0, 0)] = vel;
        if (axis == 1) v[vidx(0, 1, 0)] = vel;
        if (axis == 2) w[widx(0, 0, 1)] = vel;

        const tpmshx::Simple3DMaterialView mat{cview(eps), cview(mu), cview(eff), cview(k), cview(cf), cview(temp)};
        const tpmshx::Simple3DBoundaryView bc{cview(outlet_u), cview(outlet_w)};

        std::vector<double> u_r = u, v_r = v, w_r = w;
        tpmshx::Simple3DStateView st_r{mview(u_r), mview(v_r), mview(w_r), mview(p), mview(pp),
                                       mview(du), mview(dv), mview(dw), mview(rho), mview(inlet)};
        const auto res = tpmshx::simple_3d_momentum_residual(grid, mat, bc, st_r, false);

        tpmshx::Simple3DStateView st_p{mview(u), mview(v), mview(w), mview(p), mview(pp),
                                       mview(du), mview(dv), mview(dw), mview(rho), mview(inlet)};
        tpmshx::simple_3d_predictor(grid, {outlet.data(), outlet.size()}, mat, bc, st_p, 1.0, 1, false, order);
        const double ap = axis == 0 ? (dy[0] * dz[0] / du[cell(1, 0, 0)])
                        : (axis == 1 ? (dx[0] * dz[0] / dv[vidx(0, 1, 0)])
                                     : (dx[0] * dy[0] / dw[widx(0, 0, 1)]));
        return {ap, res.numerator[static_cast<std::size_t>(axis)]};
    };

    const double vols[3] = {
        0.5 * (dx[0] + dx[1]) * dy[0] * dz[0],
        dx[0] * 0.5 * (dy[0] + dy[1]) * dz[0],
        dx[0] * dy[0] * 0.5 * (dz[0] + dz[1]),
    };
    for (int axis = 0; axis < 3; ++axis) {
        const double vol = vols[axis];
        for (auto order : {tpmshx::Simple3DOrdering::natural, tpmshx::Simple3DOrdering::red_black}) {
            // Low-speed Darcy-only branch: speed = 0 and 5e-11 (< 1e-10).
            for (double spd : {0.0, 5.0e-11}) {
                const auto [ap_14, num_14] = run_axis(axis, 1.0, 4.0, 10.0, 80.0, spd, order);
                const auto [ap_41, num_41] = run_axis(axis, 4.0, 1.0, 80.0, 10.0, spd, order);
                const auto [ap_24, _] = run_axis(axis, 2.0, 4.0, 10.0, 80.0, spd, order);
                const double exp_14 = (1.0 / 2.5) * vol;
                const double exp_24 = (1.0 / 3.0) * vol;
                if (std::abs(ap_14 - exp_14) > 1e-9 || std::abs(ap_41 - ap_14) > 1e-12) {
                    throw std::runtime_error("3D low-speed K face mean or swap symmetry failed");
                }
                if (std::abs((ap_24 - ap_14) - (exp_24 - exp_14)) > 1e-9) {
                    throw std::runtime_error("3D negative-side K perturbation disagreed with face mean");
                }
                if (spd > 0.0 && (std::abs(num_14 - exp_14 * spd) > 1e-18 || std::abs(num_14 - num_41) > 1e-22)) {
                    throw std::runtime_error("3D low-speed residual disagreed with Darcy-only K face mean");
                }
            }
            // Exact threshold 1e-10 enters full Darcy-Forchheimer branch.
            const auto [ap_thr, _t] = run_axis(axis, 2.0, 2.0, 1e10, 3e10, 1e-10, order);
            const double exp_thr = (1.0 / 2.0 + 2.5 * 2e10 * 1e-10) * vol;
            if (std::abs(ap_thr - exp_thr) > 1e-8) {
                throw std::runtime_error("3D exact 1e-10 threshold did not enter full branch");
            }
            // Positive and negative velocities: verify cF negative-side shift and swap invariance.
            for (double vel : {0.35, -0.35}) {
                const auto [ap_a, num_a] = run_axis(axis, 2.0, 2.0, 4.0, 20.0, vel, order);
                const auto [ap_b, num_b] = run_axis(axis, 2.0, 2.0, 20.0, 4.0, vel, order);
                const auto [ap_c, num_c] = run_axis(axis, 2.0, 2.0, 8.0, 20.0, vel, order);
                const double exp_delta = (2.5 * 2.0 * std::abs(vel)) * vol;
                if (std::abs(ap_a - ap_b) > 1e-12 || std::abs(num_a - num_b) > 1e-12) {
                    throw std::runtime_error("3D nonzero-velocity cF swap symmetry failed");
                }
                if (std::abs((ap_c - ap_a) - exp_delta) > 1e-9 || std::abs((num_c - num_a) - exp_delta * std::abs(vel)) > 1e-9) {
                    throw std::runtime_error("3D negative-side cF perturbation disagreed with face mean");
                }
            }
        }
    }
}

void test_sou_xz_wall_symmetry() {
    // 5x5x5 closed-wall x vs z SOU high-wall/low-wall symmetry (Astra D2 case).
    constexpr std::size_t nx = 5, ny = 5, nz = 5;
    constexpr std::size_t n = nx * ny * nz;
    std::vector<double> dx(nx, 1.0), dy(ny, 1.0), dz(nz, 1.0);
    const tpmshx::GridView grid{nx, ny, nz, cview(dx), cview(dy), cview(dz)};
    std::vector<unsigned char> outlet(nx * nz, 1);
    std::vector<double> eps(n, 0.7), mu(n, 1.0), eff(n, 1.0), k(n, 1.0), cf(n, 0.0), temp(n, 300.0);
    std::vector<double> rho(n, 1.0), p(n, 0.0), pp(n, 0.0), inlet(nx * nz, 0.0);
    std::vector<double> outlet_u((nx + 1) * nz, 1.0), outlet_w(nx * (nz + 1), 1.0);
    const tpmshx::Simple3DMaterialView mat{cview(eps), cview(mu), cview(eff), cview(k), cview(cf), cview(temp)};
    const tpmshx::Simple3DBoundaryView bc{cview(outlet_u), cview(outlet_w)};

    const auto uidx = [&](std::size_t i, std::size_t j, std::size_t kk) { return (i * ny + j) * nz + kk; };
    const auto widx = [&](std::size_t i, std::size_t j, std::size_t kk) { return (i * ny + j) * (nz + 1) + kk; };

    const double profiles[4][6] = {
        {0.0, 2.0, 2.0, 2.0, 1.0, 0.0},
        {0.0, 1.0, 2.0, 2.0, 2.0, 0.0},
        {0.0, -2.0, -2.0, -2.0, -1.0, 0.0},
        {0.0, -1.0, -2.0, -2.0, -2.0, 0.0},
    };
    for (int pi = 0; pi < 4; ++pi) {
        const auto& prof = profiles[pi];
        for (bool sou : {false, true}) {
            // x-axis velocity profile: u(i, j, k) = prof[i], v = w = 0.
            std::vector<double> ux((nx + 1) * ny * nz, 0.0), vx(nx * (ny + 1) * nz, 0.0), wx(nx * ny * (nz + 1), 0.0);
            std::vector<double> dux(ux.size(), 0.0), dvx(vx.size(), 0.0), dwx(wx.size(), 0.0);
            for (std::size_t i = 0; i <= nx; ++i)
                for (std::size_t j = 0; j < ny; ++j)
                    for (std::size_t kk = 0; kk < nz; ++kk)
                        ux[uidx(i, j, kk)] = prof[i];
            tpmshx::Simple3DStateView stx{mview(ux), mview(vx), mview(wx), mview(p), mview(pp),
                                          mview(dux), mview(dvx), mview(dwx), mview(rho), mview(inlet)};
            const auto res_x = tpmshx::simple_3d_momentum_residual(grid, mat, bc, stx, sou);
            tpmshx::simple_3d_predictor(grid, {outlet.data(), outlet.size()}, mat, bc, stx, 1.0, 1, sou,
                                        tpmshx::Simple3DOrdering::natural);

            // z-axis velocity profile: w(i, j, k) = prof[k], u = v = 0.
            std::vector<double> uz((nx + 1) * ny * nz, 0.0), vz(nx * (ny + 1) * nz, 0.0), wz(nx * ny * (nz + 1), 0.0);
            std::vector<double> duz(uz.size(), 0.0), dvz(vz.size(), 0.0), dwz(wz.size(), 0.0);
            for (std::size_t i = 0; i < nx; ++i)
                for (std::size_t j = 0; j < ny; ++j)
                    for (std::size_t kk = 0; kk <= nz; ++kk)
                        wz[widx(i, j, kk)] = prof[kk];
            tpmshx::Simple3DStateView stz{mview(uz), mview(vz), mview(wz), mview(p), mview(pp),
                                          mview(duz), mview(dvz), mview(dwz), mview(rho), mview(inlet)};
            const auto res_z = tpmshx::simple_3d_momentum_residual(grid, mat, bc, stz, sou);
            tpmshx::simple_3d_predictor(grid, {outlet.data(), outlet.size()}, mat, bc, stz, 1.0, 1, sou,
                                        tpmshx::Simple3DOrdering::natural);

            if (std::abs(res_x.numerator[0] - res_z.numerator[2]) > 1e-12
                    || std::abs(res_x.denominator[0] - res_z.denominator[2]) > 1e-12) {
                throw std::runtime_error("3D x/z wall SOU residual asymmetry detected");
            }
            for (std::size_t m = 1; m < nx; ++m) {
                const double u_val = ux[uidx(m, 2, 2)];
                const double w_val = wz[widx(2, 2, m)];
                const double du_val = dux[uidx(m, 2, 2)];
                const double dw_val = dwz[widx(2, 2, m)];
                if (std::abs(u_val - w_val) > 1e-12 || std::abs(du_val - dw_val) > 1e-12) {
                    throw std::runtime_error("3D x/z wall SOU predictor asymmetry detected");
                }
            }
            if (pi == 0 && sou) {
                // With tiny alpha=1e-9, upstream faces stay frozen while d=area/ap is alpha-independent.
                // Exact high-wall face u(4,2,2) == w(2,2,4): base=7.0, drag=1.0, comp=1.0 => ap=9.0 (buggy was 9.25).
                std::vector<double> uzf((nx + 1) * ny * nz, 0.0), vzf(nx * (ny + 1) * nz, 0.0), wzf(nx * ny * (nz + 1), 0.0);
                std::vector<double> duzf(uzf.size(), 0.0), dvzf(vzf.size(), 0.0), dwzf(wzf.size(), 0.0);
                for (std::size_t i = 0; i < nx; ++i)
                    for (std::size_t j = 0; j < ny; ++j)
                        for (std::size_t kk = 0; kk <= nz; ++kk)
                            wzf[widx(i, j, kk)] = prof[kk];
                tpmshx::Simple3DStateView stzf{mview(uzf), mview(vzf), mview(wzf), mview(p), mview(pp),
                                               mview(duzf), mview(dvzf), mview(dwzf), mview(rho), mview(inlet)};
                tpmshx::simple_3d_predictor(grid, {outlet.data(), outlet.size()}, mat, bc, stzf, 1e-9, 1, true,
                                            tpmshx::Simple3DOrdering::natural);
                const double ap_w = 1.0 / dwzf[widx(2, 2, 4)];
                // FOU base diagonal at (2,2,4) with u=v=0, w=[0,2,2,2,1,0]:
                // dw=de=ds=dn=1, db=dt=1, fb=1.5, ft=0.5 => base = 6 + 0.5 + 0 = 6.5?
                // Let's compare directly against FOU on the exact same frozen state (must match FOU when hi_pos is off!).
                std::vector<double> uz0((nx + 1) * ny * nz, 0.0), vz0(nx * (ny + 1) * nz, 0.0), wz0(nx * ny * (nz + 1), 0.0);
                std::vector<double> duz0(uz0.size(), 0.0), dvz0(vz0.size(), 0.0), dwz0(wz0.size(), 0.0);
                for (std::size_t i = 0; i < nx; ++i)
                    for (std::size_t j = 0; j < ny; ++j)
                        for (std::size_t kk = 0; kk <= nz; ++kk)
                            wz0[widx(i, j, kk)] = prof[kk];
                tpmshx::Simple3DStateView stz0{mview(uz0), mview(vz0), mview(wz0), mview(p), mview(pp),
                                               mview(duz0), mview(dvz0), mview(dwz0), mview(rho), mview(inlet)};
                tpmshx::simple_3d_predictor(grid, {outlet.data(), outlet.size()}, mat, bc, stz0, 1e-9, 1, false,
                                            tpmshx::Simple3DOrdering::natural);
                const double ap_w_fou = 1.0 / dwz0[widx(2, 2, 4)];
                if (std::abs(ap_w - ap_w_fou) > 1e-6 || std::abs(wzf[widx(2, 2, 4)] - wz0[widx(2, 2, 4)]) > 1e-12) {
                    throw std::runtime_error("3D high-wall SOU w(2,2,4) added unwanted high-wall limiter slope");
                }
            }
        }
    }
}

}  // namespace

int main() {
    try {
        test_logical_partitions();
        test_lazy_pressure_csr_pattern();
        test_heterogeneous_3d_face_drag_all_axes();
        test_sou_xz_wall_symmetry();
        test_analytic_3d_darcy_brinkman_channel();
        test_multicell_3d_forchheimer_mass_and_symmetry();
        std::cout << "SIMPLE 3D unit: partitions, lazy CSR, heterogeneous face drag, SOU x/z wall symmetry, analytic Darcy-Brinkman, warm restart, mass conservation and symmetry passed\n";
        return 0;
    } catch (const std::exception& e) {
        std::cerr << e.what() << '\n';
        return 1;
    }
}
