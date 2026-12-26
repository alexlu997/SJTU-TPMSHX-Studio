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

}  // namespace

int main() {
    try {
        test_logical_partitions();
        test_lazy_pressure_csr_pattern();
        test_analytic_3d_darcy_brinkman_channel();
        test_multicell_3d_forchheimer_mass_and_symmetry();
        std::cout << "SIMPLE 3D unit: partitions, lazy CSR, analytic Darcy-Brinkman, warm restart, mass conservation and symmetry passed\n";
        return 0;
    } catch (const std::exception& e) {
        std::cerr << e.what() << '\n';
        return 1;
    }
}
