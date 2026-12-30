#include "linalg/simd_kernels.hpp"
#include "tpmshx/simple_3d.hpp"

#include <cmath>
#include <cstdint>
#include <cstring>
#include <fstream>
#include <iomanip>
#include <iostream>
#include <sstream>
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

std::uint64_t fnv_mix_u64(std::uint64_t h, std::uint64_t bits) noexcept {
    for (int shift = 0; shift < 64; shift += 8) {
        h ^= (bits >> shift) & 0xffULL;
        h *= 1099511628211ULL;
    }
    return h;
}

std::uint64_t fnv_mix_double(std::uint64_t h, double value) noexcept {
    if (value == 0.0) value = 0.0;  // Canonicalize -0.0 and +0.0.
    std::uint64_t bits = 0;
    std::memcpy(&bits, &value, sizeof(bits));
    return fnv_mix_u64(h, bits);
}

std::uint64_t fnv_mix_vec(std::uint64_t h, const std::vector<double>& values) noexcept {
    h = fnv_mix_u64(h, static_cast<std::uint64_t>(values.size()));
    for (double v : values) h = fnv_mix_double(h, v);
    return h;
}

struct CaseBuffers {
    std::size_t nx, ny, nz;
    std::vector<double> dx, dy, dz;
    std::vector<unsigned char> outlet;
    std::vector<double> eps, viscosity, effective, k, cf, temperature;
    std::vector<double> u, v, w, p, pp, du, dv, dw, rho, inlet;
    std::vector<double> outlet_u, outlet_w;

    tpmshx::GridView grid() const { return {nx, ny, nz, cview(dx), cview(dy), cview(dz)}; }
    tpmshx::Simple3DMaterialView material() const {
        return {cview(eps), cview(viscosity), cview(effective), cview(k), cview(cf), cview(temperature)};
    }
    tpmshx::Simple3DStateView state() {
        return {mview(u), mview(v), mview(w), mview(p), mview(pp),
                mview(du), mview(dv), mview(dw), mview(rho), mview(inlet)};
    }
    tpmshx::Simple3DBoundaryView boundary() const {
        return {cview(outlet_u), cview(outlet_w)};
    }
};

double det_val(std::size_t idx, double lo, double hi) {
    const std::uint64_t z = (static_cast<std::uint64_t>(idx) * 2654435761ULL + 97ULL) % 1009ULL;
    return lo + (hi - lo) * (static_cast<double>(z) / 1008.0);
}

CaseBuffers make_heterogeneous_case(std::size_t nx, std::size_t ny, std::size_t nz, bool near_zero_zone) {
    CaseBuffers c{};
    c.nx = nx;
    c.ny = ny;
    c.nz = nz;
    c.dx.resize(nx);
    c.dy.resize(ny);
    c.dz.resize(nz);
    for (std::size_t i = 0; i < nx; ++i) c.dx[i] = 0.008 + 0.0011 * static_cast<double>((i * 3 + 1) % 5);
    for (std::size_t j = 0; j < ny; ++j) c.dy[j] = 0.009 + 0.0013 * static_cast<double>((j * 2 + 1) % 5);
    for (std::size_t k = 0; k < nz; ++k) c.dz[k] = 0.007 + 0.0009 * static_cast<double>((k * 4 + 1) % 7);
    c.outlet.assign(nx * nz, 1);

    const std::size_t n = nx * ny * nz;
    c.eps.assign(n, 0.68);  // Uniform epsilon activates AVX2 FOU fast path.
    c.viscosity.resize(n);
    c.effective.resize(n);
    c.k.resize(n);
    c.cf.resize(n);
    c.temperature.assign(n, 320.0);
    c.p.resize(n);
    c.pp.assign(n, 0.0);
    c.rho.resize(n);
    for (std::size_t idx = 0; idx < n; ++idx) {
        c.viscosity[idx] = det_val(idx * 3 + 1, 8.0e-5, 2.5e-4);
        c.effective[idx] = c.viscosity[idx] / 0.68;
        c.k[idx] = det_val(idx * 5 + 2, 1.5e-7, 9.0e-7);
        c.cf[idx] = det_val(idx * 7 + 3, 25.0, 220.0);
        c.rho[idx] = det_val(idx * 11 + 4, 1.0, 6.0);
        c.p[idx] = det_val(idx * 13 + 5, -50.0, 50.0);
    }

    c.u.assign((nx + 1) * ny * nz, 0.0);
    c.v.assign(nx * (ny + 1) * nz, 0.0);
    c.w.assign(nx * ny * (nz + 1), 0.0);
    c.du.assign(c.u.size(), 0.0);
    c.dv.assign(c.v.size(), 0.0);
    c.dw.assign(c.w.size(), 0.0);
    c.inlet.assign(nx * nz, 0.12);
    c.outlet_u.assign((nx + 1) * nz, 1.0);
    c.outlet_w.assign(nx * (nz + 1), 1.0);

    for (std::size_t i = 1; i < nx; ++i)
        for (std::size_t j = 0; j < ny; ++j)
            for (std::size_t k = 0; k < nz; ++k) {
                const std::size_t idx = (i * ny + j) * nz + k;
                const bool low = near_zero_zone && ((i + j + k) % 7 == 0);
                c.u[idx] = low ? 0.0 : det_val(idx * 17 + 6, -0.35, 0.35);
            }
    for (std::size_t i = 0; i < nx; ++i)
        for (std::size_t j = 0; j <= ny; ++j)
            for (std::size_t k = 0; k < nz; ++k) {
                const std::size_t idx = (i * (ny + 1) + j) * nz + k;
                if (j == 0 || j == ny) {
                    c.v[idx] = 0.12;
                } else {
                    const bool low = near_zero_zone && ((i + j + k) % 7 == 0);
                    c.v[idx] = low ? 0.0 : det_val(idx * 19 + 7, -0.25, 0.45);
                }
            }
    for (std::size_t i = 0; i < nx; ++i)
        for (std::size_t j = 0; j < ny; ++j)
            for (std::size_t k = 1; k < nz; ++k) {
                const std::size_t idx = (i * ny + j) * (nz + 1) + k;
                const bool low = near_zero_zone && ((i + j + k) % 7 == 0);
                c.w[idx] = low ? 0.0 : det_val(idx * 23 + 8, -0.30, 0.30);
            }
    return c;
}

void verify_momentum_line_drag_against_analytic() {
    // Direct test of tpmshx::simd::momentum_line on a 5x5x11 heterogeneous grid.
    // Isolates drag diagonal (zero velocity, zero pressure, zero viscosity diffusion
    // except known value) and verifies u, v, w all use 0.5 * (minus + plus) for K and cF.
    constexpr std::size_t nx = 5, ny = 5, nz = 11;
    CaseBuffers c{};
    c.nx = nx;
    c.ny = ny;
    c.nz = nz;
    c.dx.assign(nx, 1.0);
    c.dy.assign(ny, 1.0);
    c.dz.assign(nz, 1.0);
    c.outlet.assign(nx * nz, 1);
    const std::size_t n = nx * ny * nz;
    c.eps.assign(n, 0.7);
    c.viscosity.assign(n, 1.0);
    c.effective.assign(n, 1.0e-12);  // Negligible viscous diffusion to isolate drag cleanly.
    c.k.resize(n);
    c.cf.resize(n);
    for (std::size_t p = 0; p < n; ++p) {
        c.k[p] = 1.0 + static_cast<double>(p % 4);
        c.cf[p] = 2.0 + 3.0 * static_cast<double>((p * 3 + 1) % 5);
    }
    c.temperature.assign(n, 300.0);
    c.p.assign(n, 0.0);
    c.pp.assign(n, 0.0);
    c.rho.assign(n, 1.0);
    c.u.assign((nx + 1) * ny * nz, 0.0);
    c.v.assign(nx * (ny + 1) * nz, 0.0);
    c.w.assign(nx * ny * (nz + 1), 0.0);
    c.du.assign(c.u.size(), 0.0);
    c.dv.assign(c.v.size(), 0.0);
    c.dw.assign(c.w.size(), 0.0);
    c.inlet.assign(nx * nz, 0.0);
    c.outlet_u.assign((nx + 1) * nz, 1.0);
    c.outlet_w.assign(nx * (nz + 1), 1.0);

    const auto cell_idx = [&](std::size_t i, std::size_t j, std::size_t k) {
        return (i * ny + j) * nz + k;
    };
    const auto v_idx = [&](std::size_t i, std::size_t j, std::size_t k) {
        return (i * (ny + 1) + j) * nz + k;
    };
    const auto w_idx = [&](std::size_t i, std::size_t j, std::size_t k) {
        return (i * ny + j) * (nz + 1) + k;
    };

    // Zero velocity: d = area / (base + drag), area = 1.0, volume = 1.0, base = 6 * 1e-12.
    tpmshx::simple_3d_predictor(
        c.grid(), {c.outlet.data(), c.outlet.size()}, c.material(), c.boundary(), c.state(),
        1.0, 1, false, tpmshx::Simple3DOrdering::red_black);
    const double base_approx = 6.0e-12;
    const std::size_t i = 2, j = 2, k = 3;
    const double drag_u = (1.0 / c.du[cell_idx(i, j, k)]) - base_approx;
    const double drag_v = (1.0 / c.dv[v_idx(i, j, k)]) - base_approx;
    const double drag_w = (1.0 / c.dw[w_idx(i, j, k)]) - base_approx;
    const double exp_u = 1.0 / (0.5 * (c.k[cell_idx(i - 1, j, k)] + c.k[cell_idx(i, j, k)]));
    const double exp_v = 1.0 / (0.5 * (c.k[cell_idx(i, j - 1, k)] + c.k[cell_idx(i, j, k)]));
    const double exp_w = 1.0 / (0.5 * (c.k[cell_idx(i, j, k - 1)] + c.k[cell_idx(i, j, k)]));
    if (std::abs(drag_u - exp_u) > 1e-11 || std::abs(drag_v - exp_v) > 1e-11 || std::abs(drag_w - exp_w) > 1e-11) {
        throw std::runtime_error("5x5x11 zero-speed red_black drag disagreed with arithmetic K face mean");
    }

    // Nonzero constant velocity along w (and u, v) via residual (read-only): checks cF face mean.
    const double speed = 0.5;
    c.u.assign(c.u.size(), 0.0);
    c.v.assign(c.v.size(), 0.0);
    c.w.assign(c.w.size(), 0.0);
    c.u[cell_idx(i, j, k)] = speed;
    c.v[v_idx(i, j, k)] = speed;
    c.w[w_idx(i, j, k)] = speed;
    // Check direct momentum_line residual against swapped left/right K & cF invariance
    // and exact negative-side K / cF perturbation deltas on all 3 axes.
    for (int axis = 0; axis < 3; ++axis) {
        auto test_line = [&](double k_m, double k_p, double cf_m, double cf_p) {
            CaseBuffers buf = c;
            const std::size_t p_plus = cell_idx(i, j, k);
            const std::size_t p_minus = axis == 0 ? cell_idx(i - 1, j, k)
                                      : (axis == 1 ? cell_idx(i, j - 1, k) : cell_idx(i, j, k - 1));
            buf.k[p_minus] = k_m;
            buf.k[p_plus] = k_p;
            buf.cf[p_minus] = cf_m;
            buf.cf[p_plus] = cf_p;
            buf.u.assign(buf.u.size(), 0.0);
            buf.v.assign(buf.v.size(), 0.0);
            buf.w.assign(buf.w.size(), 0.0);
            if (axis == 0) buf.u[cell_idx(i, j, k)] = speed;
            if (axis == 1) buf.v[v_idx(i, j, k)] = speed;
            if (axis == 2) buf.w[w_idx(i, j, k)] = speed;
            const auto res = tpmshx::simple_3d_momentum_residual(
                buf.grid(), buf.material(), buf.boundary(), buf.state(), false);
            return res.numerator[static_cast<std::size_t>(axis)];
        };
        const double num_a = test_line(1.0, 4.0, 3.0, 19.0);
        const double num_b = test_line(4.0, 1.0, 19.0, 3.0);
        const double num_cf = test_line(1.0, 4.0, 7.0, 19.0);
        const double num_k = test_line(3.0, 4.0, 3.0, 19.0);
        const double exp_delta_cf = (1.0 * 2.0 * speed) * speed;
        const double exp_delta_k = (1.0 / 3.5 - 1.0 / 2.5) * speed;
        if (std::abs(num_a - num_b) > 1e-12) {
            throw std::runtime_error("5x5x11 momentum_line residual broke minus/plus K,cF swap symmetry");
        }
        if (std::abs((num_cf - num_a) - exp_delta_cf) > 1e-11
                || std::abs((num_k - num_a) - exp_delta_k) > 1e-11) {
            throw std::runtime_error("5x5x11 momentum_line residual disagreed with analytical K,cF face mean");
        }
    }
}

struct ParityDigests {
    std::uint64_t momentum_bit_exact;
    std::uint64_t solver_step_digest;
    std::vector<double> solver_values;
};

void append_finite(std::vector<double>& dst, const std::vector<double>& src, const char* label) {
    dst.reserve(dst.size() + src.size());
    for (double v : src) {
        if (!std::isfinite(v)) {
            throw std::runtime_error(std::string("non-finite solver value in ") + label);
        }
        dst.push_back(v);
    }
}

ParityDigests hash_sweep_and_solver_suite() {
    std::uint64_t mom_digest = 14695981039346656037ULL;
    std::uint64_t sol_digest = 14695981039346656037ULL;
    std::vector<double> solver_values;
    const std::size_t nz_list[] = {10, 11, 12, 13, 17, 18, 21};
    for (std::size_t nz : nz_list) {
        // 1. Pure momentum predictor (red_black, sweeps=2, alpha=0.65) + residual (FOU)
        //    must be BIT-EXACT between AVX2 and TPMSHX_FORCE_SCALAR.
        {
            CaseBuffers c = make_heterogeneous_case(5, 5, nz, true);
            const auto res0 = tpmshx::simple_3d_momentum_residual(
                c.grid(), c.material(), c.boundary(), c.state(), false);
            for (int d = 0; d < 3; ++d) {
                mom_digest = fnv_mix_double(mom_digest, res0.numerator[static_cast<std::size_t>(d)]);
                mom_digest = fnv_mix_double(mom_digest, res0.denominator[static_cast<std::size_t>(d)]);
            }
            tpmshx::simple_3d_predictor(
                c.grid(), {c.outlet.data(), c.outlet.size()}, c.material(), c.boundary(), c.state(),
                0.65, 2, false, tpmshx::Simple3DOrdering::red_black);
            const auto res1 = tpmshx::simple_3d_momentum_residual(
                c.grid(), c.material(), c.boundary(), c.state(), false);
            mom_digest = fnv_mix_vec(mom_digest, c.u);
            mom_digest = fnv_mix_vec(mom_digest, c.v);
            mom_digest = fnv_mix_vec(mom_digest, c.w);
            mom_digest = fnv_mix_vec(mom_digest, c.du);
            mom_digest = fnv_mix_vec(mom_digest, c.dv);
            mom_digest = fnv_mix_vec(mom_digest, c.dw);
            for (int d = 0; d < 3; ++d) {
                mom_digest = fnv_mix_double(mom_digest, res1.numerator[static_cast<std::size_t>(d)]);
                mom_digest = fnv_mix_double(mom_digest, res1.denominator[static_cast<std::size_t>(d)]);
            }
        }
        // 2. Full Simple3DSolver consistent=true advance (exercises consistent momentum_line + PPE).
        {
            CaseBuffers c = make_heterogeneous_case(5, 5, nz, true);
            tpmshx::Simple3DControl ctrl{};
            ctrl.max_iterations = 1;
            ctrl.inner_sweeps = 2;
            ctrl.pressure_rebuild_every = 10;
            ctrl.alpha_velocity = 0.65;
            ctrl.alpha_pressure = 0.3;
            ctrl.alpha_density = 0.3;
            ctrl.pressure_reference_absolute = 101325.0;
            ctrl.gas_constant = 287.05;
            ctrl.pressure_diagonal_drift = 0.1;
            ctrl.ideal_gas = false;
            ctrl.massflux_inlet = false;
            ctrl.second_order_upwind = false;
            ctrl.ordering = tpmshx::Simple3DOrdering::red_black;
            ctrl.consistent_pressure_coupling = true;
            ctrl.cpu_threads = 1;
            ctrl.convergence = {1e-9, 1e-10, 1e-10, 0.0, 1e-4, 1e-3, 2, 5, 60};
            tpmshx::Simple3DSolver solver(c.grid(), {c.outlet.data(), c.outlet.size()});
            (void)solver.start(c.material(), c.boundary(), c.state(), ctrl);
            (void)solver.advance();
            // d_u, d_v, d_w are produced SOLELY by the consistent momentum_line predictor before PPE!
            mom_digest = fnv_mix_vec(mom_digest, c.du);
            mom_digest = fnv_mix_vec(mom_digest, c.dv);
            mom_digest = fnv_mix_vec(mom_digest, c.dw);
            sol_digest = fnv_mix_vec(sol_digest, c.u);
            sol_digest = fnv_mix_vec(sol_digest, c.v);
            sol_digest = fnv_mix_vec(sol_digest, c.w);
            sol_digest = fnv_mix_vec(sol_digest, c.p);
            append_finite(solver_values, c.u, "consistent.u");
            append_finite(solver_values, c.v, "consistent.v");
            append_finite(solver_values, c.w, "consistent.w");
            append_finite(solver_values, c.p, "consistent.p");
        }
    }

    // Parallel threshold >= 8192 cells (16x16x32 = 8192): verify 1 thread == 4 threads.
    for (int consistent_i = 0; consistent_i < 2; ++consistent_i) {
        const bool consistent = consistent_i != 0;
        CaseBuffers c1 = make_heterogeneous_case(16, 16, 32, false);
        CaseBuffers c4 = c1;
        auto run_one = [&](CaseBuffers& c, std::size_t threads) {
            tpmshx::Simple3DControl ctrl{};
            ctrl.max_iterations = 2;
            ctrl.inner_sweeps = 2;
            ctrl.pressure_rebuild_every = 10;
            ctrl.alpha_velocity = 0.65;
            ctrl.alpha_pressure = 0.3;
            ctrl.alpha_density = 0.3;
            ctrl.pressure_reference_absolute = 101325.0;
            ctrl.gas_constant = 287.05;
            ctrl.pressure_diagonal_drift = 0.1;
            ctrl.ideal_gas = false;
            ctrl.massflux_inlet = false;
            ctrl.second_order_upwind = false;
            ctrl.ordering = tpmshx::Simple3DOrdering::red_black;
            ctrl.consistent_pressure_coupling = consistent;
            ctrl.cpu_threads = threads;
            ctrl.convergence = {1e-9, 1e-10, 1e-10, 0.0, 1e-4, 1e-3, 2, 5, 60};
            tpmshx::Simple3DSolver solver(c.grid(), {c.outlet.data(), c.outlet.size()});
            (void)solver.start(c.material(), c.boundary(), c.state(), ctrl);
            (void)solver.advance();
        };
        run_one(c1, 1);
        run_one(c4, 4);
        auto check_close = [](const std::vector<double>& a, const std::vector<double>& b, const char* name) {
            if (a.size() != b.size()) throw std::runtime_error(std::string("size mismatch: ") + name);
            for (std::size_t idx = 0; idx < a.size(); ++idx) {
                if (!std::isfinite(a[idx]) || !std::isfinite(b[idx])) {
                    throw std::runtime_error(std::string("Non-finite 1T/4T value on 8192-cell grid: ") + name);
                }
                const double tol = 1e-12 * std::max(1.0, std::max(std::abs(a[idx]), std::abs(b[idx])));
                if (!(std::abs(a[idx] - b[idx]) <= tol)) {
                    throw std::runtime_error(std::string("1T vs 4T mismatch on 8192-cell grid: ") + name);
                }
            }
        };
        check_close(c1.u, c4.u, "u");
        check_close(c1.v, c4.v, "v");
        check_close(c1.w, c4.w, "w");
        check_close(c1.du, c4.du, "d_u");
        check_close(c1.dv, c4.dv, "d_v");
        check_close(c1.dw, c4.dw, "d_w");
        check_close(c1.p, c4.p, "p");
        // d_u, d_v, d_w from 1T and 4T on 16x16x32 are also produced solely by momentum_line!
        mom_digest = fnv_mix_vec(mom_digest, c1.du);
        mom_digest = fnv_mix_vec(mom_digest, c1.dv);
        mom_digest = fnv_mix_vec(mom_digest, c1.dw);
        mom_digest = fnv_mix_vec(mom_digest, c4.du);
        mom_digest = fnv_mix_vec(mom_digest, c4.dv);
        mom_digest = fnv_mix_vec(mom_digest, c4.dw);
        sol_digest = fnv_mix_vec(sol_digest, c1.u);
        sol_digest = fnv_mix_vec(sol_digest, c1.v);
        sol_digest = fnv_mix_vec(sol_digest, c1.w);
        append_finite(solver_values, c1.u, "par1.u");
        append_finite(solver_values, c1.v, "par1.v");
        append_finite(solver_values, c1.w, "par1.w");
        append_finite(solver_values, c1.p, "par1.p");
        append_finite(solver_values, c4.u, "par4.u");
        append_finite(solver_values, c4.v, "par4.v");
        append_finite(solver_values, c4.w, "par4.w");
        append_finite(solver_values, c4.p, "par4.p");
    }
    return {mom_digest, sol_digest, std::move(solver_values)};
}

void write_doubles(const std::string& path, const std::vector<double>& values) {
    std::ofstream out(path, std::ios::binary | std::ios::trunc);
    if (!out) throw std::runtime_error("Failed to open dump path: " + path);
    const std::uint64_t count = static_cast<std::uint64_t>(values.size());
    out.write(reinterpret_cast<const char*>(&count), sizeof(count));
    if (count > 0) {
        out.write(reinterpret_cast<const char*>(values.data()),
                  static_cast<std::streamsize>(count * sizeof(double)));
    }
    if (!out) throw std::runtime_error("Failed while writing dump path: " + path);
}

std::vector<double> read_doubles(const std::string& path) {
    std::ifstream in(path, std::ios::binary);
    if (!in) throw std::runtime_error("Failed to open dump path: " + path);
    std::uint64_t count = 0;
    in.read(reinterpret_cast<char*>(&count), sizeof(count));
    if (!in) throw std::runtime_error("Failed to read count from: " + path);
    std::vector<double> values(static_cast<std::size_t>(count));
    if (count > 0) {
        in.read(reinterpret_cast<char*>(values.data()),
                static_cast<std::streamsize>(count * sizeof(double)));
        if (!in) throw std::runtime_error("Truncated double payload in: " + path);
    }
    return values;
}

int compare_dump_files(const std::string& path_a, const std::string& path_b) {
    const auto a = read_doubles(path_a);
    const auto b = read_doubles(path_b);
    if (a.empty() || a.size() != b.size()) {
        throw std::runtime_error("Solver value dump size mismatch");
    }
    double max_abs = 0.0;
    double max_rel = 0.0;
    for (std::size_t i = 0; i < a.size(); ++i) {
        if (!std::isfinite(a[i]) || !std::isfinite(b[i])) {
            throw std::runtime_error("Non-finite value in cross-executable solver comparison");
        }
        const double diff = std::abs(a[i] - b[i]);
        const double scale = std::max(1.0, std::max(std::abs(a[i]), std::abs(b[i])));
        const double rel = diff / scale;
        if (diff > max_abs) max_abs = diff;
        if (rel > max_rel) max_rel = rel;
        if (diff > 1e-11 * scale) {
            std::ostringstream msg;
            msg << "Cross-executable solver step tolerance exceeded at index " << i
                << ": a=" << a[i] << " b=" << b[i] << " diff=" << diff << " rel=" << rel;
            throw std::runtime_error(msg.str());
        }
    }
    std::cout << "SOLVER_COMPARE_OK count=" << a.size()
              << " max_abs=" << std::scientific << max_abs
              << " max_rel=" << max_rel << "\n";
    return 0;
}

}  // namespace

int main(int argc, char** argv) {
    try {
        if (argc == 4 && std::string(argv[1]) == "--compare-solver-values") {
            return compare_dump_files(argv[2], argv[3]);
        }
        std::string dump_path;
        if (argc == 3 && std::string(argv[1]) == "--dump-solver-values") {
            dump_path = argv[2];
        } else if (argc != 1) {
            throw std::runtime_error("Unexpected arguments");
        }
        const bool avx2 = tpmshx::simd::has_avx2_fma();
#if defined(TPMSHX_EXPECT_SCALAR_ONLY)
        if (avx2) {
            throw std::runtime_error("TPMSHX_FORCE_SCALAR target unexpectedly reported AVX2 enabled");
        }
#endif
        verify_momentum_line_drag_against_analytic();
        const auto digests = hash_sweep_and_solver_suite();
        if (!dump_path.empty()) {
            write_doubles(dump_path, digests.solver_values);
        }
        std::ostringstream oss;
        oss << std::hex << std::setfill('0') << std::setw(16) << digests.momentum_bit_exact;
        std::ostringstream oss_sol;
        oss_sol << std::hex << std::setfill('0') << std::setw(16) << digests.solver_step_digest;
        std::cout << "AVX2=" << (avx2 ? 1 : 0)
                  << " PARITY_DIGEST=" << oss.str()
                  << " SOLVER_DIGEST=" << oss_sol.str() << "\n";
        return 0;
    } catch (const std::exception& e) {
        std::cerr << e.what() << "\n";
        return 1;
    }
}
