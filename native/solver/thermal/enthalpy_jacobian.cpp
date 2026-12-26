#include "thermal/enthalpy_jacobian.hpp"
#include "thermal/energy_fv_rows.hpp"
#include "tpmshx/conservative_energy.hpp"

#include <algorithm>
#include <cmath>
#include <vector>

namespace tpmshx::enthalpy_detail {
namespace {

struct EnthalpyFaceDeriv {
    int count = 0;
    std::array<std::size_t, 2> cells{};
    std::array<double, 2> weights{};
};

std::size_t face_idx_3d(const GridView& g, std::size_t axis,
                        std::size_t i, std::size_t j, std::size_t k) noexcept {
    return (i * (g.ny + (axis == 1)) + j) * (g.nz + (axis == 2)) + k;
}

// Active-branch dh_f / dh_k derivative matching conservative_energy.cpp's
// enthalpy_gradients + enthalpy_sou_correction + inward_boundary_power.
inline EnthalpyFaceDeriv reconstruct_enthalpy_face_deriv(
    const GridView& g,
    const std::array<std::size_t, 3>& count_arr,
    const std::array<std::size_t, 3>& stride_arr,
    const std::array<ArrayView<const double>, 3>& width_arr,
    const std::array<ArrayView<const double>, 3>& mass,
    const double* h,
    double h_in,
    std::size_t axis,
    std::size_t fi, std::size_t fj, std::size_t fk,
    double m) noexcept {
    EnthalpyFaceDeriv out;
    const std::size_t pos = (axis == 0) ? fi : ((axis == 1) ? fj : fk);
    const std::size_t count = count_arr[axis];
    if ((pos == 0 && m > 0.) || (pos == count && m < 0.)) {
        return out;  // Prescribed inlet enthalpy h_in -> zero derivative.
    }
    const std::size_t u = (m >= 0.) ? (pos == 0 ? 0 : pos - 1) : std::min(pos, count - 1);
    const std::size_t ui = (axis == 0) ? u : fi;
    const std::size_t uj = (axis == 1) ? u : fj;
    const std::size_t uk = (axis == 2) ? u : fk;
    const std::size_t up_cell = ui * stride_arr[0] + uj * stride_arr[1] + uk;
    if (count == 1) {
        out.count = 1;
        out.cells[0] = up_cell;
        out.weights[0] = 1.;
        return out;
    }

    const double* width = width_arr[axis].data;
    const double d = width[u];
    const double offset = (m >= 0. ? 0.5 : -0.5) * d;
    const std::size_t stride = stride_arr[axis];
    const double hu = h[up_cell];

    bool have_left = false, left_inlet = false;
    bool have_right = false, right_inlet = false;
    double left = 0., right = 0., dm = 0., dp = 0.;

    if (u > 0) {
        dm = 0.5 * (d + width[u - 1]);
        left = (hu - h[up_cell - stride]) / dm;
        have_left = true;
    } else {
        const std::size_t fl = face_idx_3d(g, axis, ui, uj, uk);
        if (mass[axis][fl] > 0.) {
            dm = 0.5 * d;
            left = (hu - h_in) / dm;
            have_left = true;
            left_inlet = true;
        }
    }
    if (u + 1 < count) {
        dp = 0.5 * (d + width[u + 1]);
        right = (h[up_cell + stride] - hu) / dp;
        have_right = true;
    } else {
        const std::size_t fh = face_idx_3d(g, axis, ui, uj, uk) + stride;
        if (mass[axis][fh] < 0.) {
            dp = 0.5 * d;
            right = (h_in - hu) / dp;
            have_right = true;
            right_inlet = true;
        }
    }

    int branch = 0;  // 0=zero grad, 1=left, 2=right
    if (have_left && have_right) {
        if ((left > 0. && right > 0.) || (left < 0. && right < 0.)) {
            branch = (std::abs(left) <= std::abs(right)) ? 1 : 2;
        }
    } else if (have_left) {
        branch = 1;
    } else if (have_right) {
        branch = 2;
    }

    if (branch == 0) {
        out.count = 1;
        out.cells[0] = up_cell;
        out.weights[0] = 1.;
    } else if (branch == 1) {
        const double s = offset / dm;
        if (left_inlet) {
            out.count = 1;
            out.cells[0] = up_cell;
            out.weights[0] = 1. + s;
        } else {
            out.count = 2;
            out.cells[0] = up_cell;
            out.weights[0] = 1. + s;
            out.cells[1] = up_cell - stride;
            out.weights[1] = -s;
        }
    } else {
        const double s = offset / dp;
        if (right_inlet) {
            out.count = 1;
            out.cells[0] = up_cell;
            out.weights[0] = 1. - s;
        } else {
            out.count = 2;
            out.cells[0] = up_cell;
            out.weights[0] = 1. - s;
            out.cells[1] = up_cell + stride;
            out.weights[1] = s;
        }
    }
    return out;
}

}  // namespace

void build_enthalpy_jacobian_pattern(
    const GridView& grid,
    const std::array<EnthalpyJacobianSide, 2>& sides,
    Eigen::SparseMatrix<double, Eigen::RowMajor>& jacobian,
    ThreadPool& pool) {
    const std::size_t n = grid.nx * grid.ny * grid.nz;
    const int dof = static_cast<int>(3 * n);
    const detail::EnergyMesh mesh(grid);
    const std::size_t est_per_cell = grid.nz > 1 ? 36U : 24U;
    jacobian.resize(dof, dof);

    auto fill_cell_cols = [&](std::size_t p, std::array<std::array<int, 48>, 3>& cols, std::array<int, 3>& cnts) {
        const auto c = mesh.coord(p);
        const int base = static_cast<int>(3 * p);
        auto add_col = [](std::array<int, 48>& buf, int& cnt, int col) {
            for (int i = 0; i < cnt; ++i) if (buf[static_cast<std::size_t>(i)] == col) return;
            buf[static_cast<std::size_t>(cnt++)] = col;
        };
        for (int s = 0; s < 2; ++s) {
            int cnt = 0;
            const int row = base + s;
            add_col(cols[static_cast<std::size_t>(s)], cnt, row);
            add_col(cols[static_cast<std::size_t>(s)], cnt, base + 2);
            for (std::size_t ax = 0; ax < 3; ++ax) {
                if (mesh.inside(c, ax, -1)) add_col(cols[static_cast<std::size_t>(s)], cnt, static_cast<int>(3 * mesh.neighbor(p, ax, -1)) + s);
                if (mesh.inside(c, ax, 1)) add_col(cols[static_cast<std::size_t>(s)], cnt, static_cast<int>(3 * mesh.neighbor(p, ax, 1)) + s);
            }
            const auto& mass = sides[static_cast<std::size_t>(s)].mass;
            for (std::size_t ax = 0; ax < 3; ++ax) {
                const std::size_t count = mesh.count[ax];
                for (std::size_t sf = 0; sf < 2; ++sf) {
                    auto fc = c;
                    fc[ax] = c[ax] + sf;
                    const double m = mass[ax][face_idx_3d(grid, ax, fc[0], fc[1], fc[2])];
                    if (m == 0.) continue;
                    const std::size_t pos = fc[ax];
                    if ((pos == 0 && m > 0.) || (pos == count && m < 0.)) continue;
                    const std::size_t u = (m >= 0.) ? (pos == 0 ? 0 : pos - 1) : std::min(pos, count - 1);
                    auto uc = fc;
                    uc[ax] = u;
                    const std::size_t up_cell = uc[0] * mesh.stride[0] + uc[1] * mesh.stride[1] + uc[2];
                    add_col(cols[static_cast<std::size_t>(s)], cnt, static_cast<int>(3 * up_cell) + s);
                    if (u > 0) add_col(cols[static_cast<std::size_t>(s)], cnt, static_cast<int>(3 * (up_cell - mesh.stride[ax])) + s);
                    if (u + 1 < count) add_col(cols[static_cast<std::size_t>(s)], cnt, static_cast<int>(3 * (up_cell + mesh.stride[ax])) + s);
                }
            }
            std::sort(cols[static_cast<std::size_t>(s)].begin(), cols[static_cast<std::size_t>(s)].begin() + cnt);
            cnts[static_cast<std::size_t>(s)] = cnt;
        }
        int cnt = 0;
        add_col(cols[2], cnt, base + 0);
        add_col(cols[2], cnt, base + 1);
        add_col(cols[2], cnt, base + 2);
        for (std::size_t ax = 0; ax < 3; ++ax) {
            if (mesh.inside(c, ax, -1)) add_col(cols[2], cnt, static_cast<int>(3 * mesh.neighbor(p, ax, -1)) + 2);
            if (mesh.inside(c, ax, 1)) add_col(cols[2], cnt, static_cast<int>(3 * mesh.neighbor(p, ax, 1)) + 2);
        }
        std::sort(cols[2].begin(), cols[2].begin() + cnt);
        cnts[2] = cnt;
    };

    if (pool.thread_count() > 1 && n >= 8192) {
        std::vector<int> row_counts(static_cast<std::size_t>(dof), 0);
        pool.parallel_for(0, n, 2048, [&](std::size_t lo, std::size_t hi) {
            std::array<std::array<int, 48>, 3> cols{};
            std::array<int, 3> cnts{};
            for (std::size_t p = lo; p < hi; ++p) {
                fill_cell_cols(p, cols, cnts);
                row_counts[3 * p + 0] = cnts[0];
                row_counts[3 * p + 1] = cnts[1];
                row_counts[3 * p + 2] = cnts[2];
            }
        });
        int running = 0;
        int* outer = jacobian.outerIndexPtr();
        for (int r = 0; r < dof; ++r) {
            outer[r] = running;
            running += row_counts[static_cast<std::size_t>(r)];
        }
        outer[dof] = running;
        jacobian.resizeNonZeros(running);
        int* inner = jacobian.innerIndexPtr();
        double* vals = jacobian.valuePtr();
        pool.parallel_for(0, n, 2048, [&](std::size_t lo, std::size_t hi) {
            std::array<std::array<int, 48>, 3> cols{};
            std::array<int, 3> cnts{};
            for (std::size_t p = lo; p < hi; ++p) {
                fill_cell_cols(p, cols, cnts);
                for (int s = 0; s < 3; ++s) {
                    const int pos = outer[3 * p + static_cast<std::size_t>(s)];
                    const int cnt = cnts[static_cast<std::size_t>(s)];
                    for (int q = 0; q < cnt; ++q) {
                        inner[pos + q] = cols[static_cast<std::size_t>(s)][static_cast<std::size_t>(q)];
                        vals[pos + q] = 0.;
                    }
                }
            }
        });
    } else {
        jacobian.reserve(static_cast<Eigen::Index>(est_per_cell * n));
        std::array<std::array<int, 48>, 3> cols{};
        std::array<int, 3> cnts{};
        for (std::size_t p = 0; p < n; ++p) {
            fill_cell_cols(p, cols, cnts);
            for (int s = 0; s < 3; ++s) {
                const int row = static_cast<int>(3 * p) + s;
                jacobian.startVec(row);
                for (int q = 0; q < cnts[static_cast<std::size_t>(s)]; ++q) {
                    jacobian.insertBackByOuterInner(row, cols[static_cast<std::size_t>(s)][static_cast<std::size_t>(q)]) = 0.;
                }
            }
        }
        jacobian.finalize();
        jacobian.makeCompressed();
    }
}

void assemble_enthalpy_jacobian(
    const GridView& grid,
    const std::array<EnthalpyJacobianSide, 2>& sides,
    ArrayView<const double> k_ss,
    bool second_order,
    Eigen::SparseMatrix<double, Eigen::RowMajor>& jacobian,
    ThreadPool& pool) {
    const std::size_t nx = grid.nx, ny = grid.ny, nz = grid.nz;
    const std::size_t n = nx * ny * nz;
    const std::size_t sx = ny * nz;
    const std::size_t sy = nz;
    const std::array<std::size_t, 3> count_arr{nx, ny, nz};
    const std::array<std::size_t, 3> stride_arr{sx, sy, 1};
    const std::array<ArrayView<const double>, 3> width_arr{grid.dx, grid.dy, grid.dz};
    const double* dx = grid.dx.data;
    const double* dy = grid.dy.data;
    const double* dz = grid.dz.data;
    const double* ks = k_ss.data;
    const int* outer = jacobian.outerIndexPtr();
    const int* inner = jacobian.innerIndexPtr();
    double* vals = jacobian.valuePtr();

    auto run_slabs = [&](std::size_t i_lo, std::size_t i_hi) {
        for (std::size_t i = i_lo; i < i_hi; ++i) {
            const double dxi = dx[i];
            const double hdxi = 0.5 * dxi;
            const double hdxm = (i > 0) ? 0.5 * dx[i - 1] : 0.;
            const double hdxp = (i + 1 < nx) ? 0.5 * dx[i + 1] : 0.;
            const bool has_xm = i > 0;
            const bool has_xp = i + 1 < nx;
            for (std::size_t j = 0; j < ny; ++j) {
                const double dyj = dy[j];
                const double hdyj = 0.5 * dyj;
                const double hdym = (j > 0) ? 0.5 * dy[j - 1] : 0.;
                const double hdyp = (j + 1 < ny) ? 0.5 * dy[j + 1] : 0.;
                const bool has_ym = j > 0;
                const bool has_yp = j + 1 < ny;
                const double area_z = dxi * dyj;
                const std::size_t fy_row = (i * (ny + 1) + j) * nz;
                const std::size_t fz_row = (i * ny + j) * (nz + 1);

                // Seed the -z face at k=0 so each interior z-face is reconstructed once.
                std::array<double, 2> prev_mz{
                    sides[0].mass[2][fz_row], sides[1].mass[2][fz_row]
                };
                std::array<EnthalpyFaceDeriv, 2> prev_zfd{};
                if (second_order) {
                    for (int s = 0; s < 2; ++s) {
                        if (prev_mz[static_cast<std::size_t>(s)] != 0.) {
                            const auto& sd = sides[static_cast<std::size_t>(s)];
                            prev_zfd[static_cast<std::size_t>(s)] = reconstruct_enthalpy_face_deriv(
                                grid, count_arr, stride_arr, width_arr, sd.mass,
                                sd.h.data, sd.hin, 2, i, j, 0, prev_mz[static_cast<std::size_t>(s)]);
                        }
                    }
                }

                for (std::size_t k = 0; k < nz; ++k) {
                    const double dzk = dz[k];
                    const double hdzk = 0.5 * dzk;
                    const double area_x = dyj * dzk;
                    const double area_y = dxi * dzk;
                    const double vol = dxi * area_x;
                    const bool has_zm = k > 0;
                    const bool has_zp = k + 1 < nz;
                    const std::size_t p = (i * ny + j) * nz + k;
                    const double ha = sides[0].hv[p] * vol;
                    const double hb = sides[1].hv[p] * vol;
                    const int base = static_cast<int>(3 * p);

                    std::fill(vals + outer[base], vals + outer[base + 3], 0.);

                    for (int s = 0; s < 2; ++s) {
                        const int row = base + s;
                        const int beg = outer[row];
                        const int len = outer[row + 1] - beg;
                        const int* r_in = inner + beg;
                        double* r_va = vals + beg;
                        auto add_row = [r_in, r_va, len](int col, double v) noexcept {
                            for (int q = 0; q < len; ++q) {
                                if (r_in[q] == col) {
                                    r_va[q] += v;
                                    return;
                                }
                            }
                        };

                        const auto& sd = sides[static_cast<std::size_t>(s)];
                        const double* kf = sd.k.data;
                        const double kp = kf[p];
                        const double exch = (s == 0) ? ha : hb;
                        double diag = exch;
                        if (has_xm) {
                            const double G = detail::diffusion_conductance(kp, kf[p - sx], hdxi, hdxm) * area_x;
                            if (G != 0.) { diag += G; add_row(base - static_cast<int>(3 * sx) + s, -G); }
                        }
                        if (has_xp) {
                            const double G = detail::diffusion_conductance(kp, kf[p + sx], hdxi, hdxp) * area_x;
                            if (G != 0.) { diag += G; add_row(base + static_cast<int>(3 * sx) + s, -G); }
                        }
                        if (has_ym) {
                            const double G = detail::diffusion_conductance(kp, kf[p - sy], hdyj, hdym) * area_y;
                            if (G != 0.) { diag += G; add_row(base - static_cast<int>(3 * sy) + s, -G); }
                        }
                        if (has_yp) {
                            const double G = detail::diffusion_conductance(kp, kf[p + sy], hdyj, hdyp) * area_y;
                            if (G != 0.) { diag += G; add_row(base + static_cast<int>(3 * sy) + s, -G); }
                        }
                        if (has_zm) {
                            const double G = detail::diffusion_conductance(kp, kf[p - 1], hdzk, 0.5 * dz[k - 1]) * area_z;
                            if (G != 0.) { diag += G; add_row(base - 3 + s, -G); }
                        }
                        if (has_zp) {
                            const double G = detail::diffusion_conductance(kp, kf[p + 1], hdzk, 0.5 * dz[k + 1]) * area_z;
                            if (G != 0.) { diag += G; add_row(base + 3 + s, -G); }
                        }
                        int diag_q = 0;
                        for (int q = 0; q < len; ++q) {
                            if (r_in[q] == row) { diag_q = q; break; }
                        }
                        r_va[diag_q] += diag;
                        if (exch != 0.) add_row(base + 2, -exch);

                        const double* h_ptr = sd.h.data;
                        const double* cp_ptr = sd.cp.data;
                        auto apply_face_deriv = [&](const EnthalpyFaceDeriv& fd, double out_m) noexcept {
                            for (int q = 0; q < fd.count; ++q) {
                                const std::size_t col_cell = fd.cells[static_cast<std::size_t>(q)];
                                const double contrib = out_m * fd.weights[static_cast<std::size_t>(q)] * cp_ptr[col_cell];
                                const int col = static_cast<int>(3 * col_cell) + s;
                                if (col == row) r_va[diag_q] += contrib;
                                else add_row(col, contrib);
                            }
                        };
                        auto apply_face_fou = [&](std::size_t ax, std::size_t pos, double m, double out_sign) noexcept {
                            const std::size_t count = count_arr[ax];
                            if ((pos == 0 && m > 0.) || (pos == count && m < 0.)) return;
                            const std::size_t u = (m >= 0.) ? (pos == 0 ? 0 : pos - 1) : std::min(pos, count - 1);
                            const std::size_t up_cell = (ax == 0 ? u : i) * sx + (ax == 1 ? u : j) * sy + (ax == 2 ? u : k);
                            const int col = static_cast<int>(3 * up_cell) + s;
                            const double contrib = out_sign * m * cp_ptr[up_cell];
                            if (col == row) r_va[diag_q] += contrib;
                            else add_row(col, contrib);
                        };

                        // X faces
                        for (std::size_t sf = 0; sf < 2; ++sf) {
                            const double m = sd.mass[0][p + sf * sx];
                            if (m == 0.) continue;
                            const double out_sign = (sf == 1) ? 1. : -1.;
                            if (second_order) {
                                apply_face_deriv(reconstruct_enthalpy_face_deriv(
                                    grid, count_arr, stride_arr, width_arr, sd.mass,
                                    h_ptr, sd.hin, 0, i + sf, j, k, m), out_sign * m);
                            } else {
                                apply_face_fou(0, i + sf, m, out_sign);
                            }
                        }
                        // Y faces
                        for (std::size_t sf = 0; sf < 2; ++sf) {
                            const double m = sd.mass[1][fy_row + sf * nz + k];
                            if (m == 0.) continue;
                            const double out_sign = (sf == 1) ? 1. : -1.;
                            if (second_order) {
                                apply_face_deriv(reconstruct_enthalpy_face_deriv(
                                    grid, count_arr, stride_arr, width_arr, sd.mass,
                                    h_ptr, sd.hin, 1, i, j + sf, k, m), out_sign * m);
                            } else {
                                apply_face_fou(1, j + sf, m, out_sign);
                            }
                        }
                        // Z faces: reuse -z face from k-1, compute +z face and carry to k+1.
                        {
                            const double m_lo = prev_mz[static_cast<std::size_t>(s)];
                            if (m_lo != 0.) {
                                if (second_order) {
                                    apply_face_deriv(prev_zfd[static_cast<std::size_t>(s)], -m_lo);
                                } else {
                                    apply_face_fou(2, k, m_lo, -1.);
                                }
                            }
                            const double m_hi = sd.mass[2][fz_row + k + 1];
                            prev_mz[static_cast<std::size_t>(s)] = m_hi;
                            if (m_hi != 0.) {
                                if (second_order) {
                                    const auto zfd = reconstruct_enthalpy_face_deriv(
                                        grid, count_arr, stride_arr, width_arr, sd.mass,
                                        h_ptr, sd.hin, 2, i, j, k + 1, m_hi);
                                    prev_zfd[static_cast<std::size_t>(s)] = zfd;
                                    apply_face_deriv(zfd, m_hi);
                                } else {
                                    apply_face_fou(2, k + 1, m_hi, 1.);
                                }
                            }
                        }
                    }

                    // Solid row: entries are emitted in strictly increasing column order.
                    const int rs_row = base + 2;
                    const int sbeg = outer[rs_row];
                    const int* sr_in = inner + sbeg;
                    double* sr_va = vals + sbeg;
                    int cur = 0;
                    auto add_solid = [sr_in, sr_va, &cur](int col, double v) noexcept {
                        while (sr_in[cur] < col) ++cur;
                        sr_va[cur] += v;
                    };
                    const double ksp = ks[p];
                    double sdiag = ha + hb;
                    if (has_xm) {
                        const double G = detail::diffusion_conductance(ksp, ks[p - sx], hdxi, hdxm) * area_x;
                        if (G != 0.) { sdiag += G; add_solid(base - static_cast<int>(3 * sx) + 2, -G); }
                    }
                    if (has_ym) {
                        const double G = detail::diffusion_conductance(ksp, ks[p - sy], hdyj, hdym) * area_y;
                        if (G != 0.) { sdiag += G; add_solid(base - static_cast<int>(3 * sy) + 2, -G); }
                    }
                    if (has_zm) {
                        const double G = detail::diffusion_conductance(ksp, ks[p - 1], hdzk, 0.5 * dz[k - 1]) * area_z;
                        if (G != 0.) { sdiag += G; add_solid(base - 3 + 2, -G); }
                    }
                    if (ha != 0.) add_solid(base + 0, -ha);
                    if (hb != 0.) add_solid(base + 1, -hb);
                    add_solid(rs_row, sdiag);
                    const int sdiag_cur = cur;
                    if (has_zp) {
                        const double G = detail::diffusion_conductance(ksp, ks[p + 1], hdzk, 0.5 * dz[k + 1]) * area_z;
                        if (G != 0.) { sdiag += G; add_solid(base + 3 + 2, -G); }
                    }
                    if (has_yp) {
                        const double G = detail::diffusion_conductance(ksp, ks[p + sy], hdyj, hdyp) * area_y;
                        if (G != 0.) { sdiag += G; add_solid(base + static_cast<int>(3 * sy) + 2, -G); }
                    }
                    if (has_xp) {
                        const double G = detail::diffusion_conductance(ksp, ks[p + sx], hdxi, hdxp) * area_x;
                        if (G != 0.) { sdiag += G; add_solid(base + static_cast<int>(3 * sx) + 2, -G); }
                    }
                    sr_va[sdiag_cur] = sdiag;
                }
            }
        }
    };
    if (pool.thread_count() > 1 && n >= 8192) pool.parallel_for(0, nx, 2, run_slabs);
    else run_slabs(0, nx);
}

}  // namespace tpmshx::enthalpy_detail
