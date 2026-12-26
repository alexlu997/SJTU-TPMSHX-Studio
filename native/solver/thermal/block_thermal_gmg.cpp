#include "tpmshx/kernel_timer.hpp"
#include "thermal/block_thermal_gmg.hpp"
#include "linalg/simd_kernels.hpp"

#include <algorithm>
#include <cmath>
#include <limits>
#include <utility>

namespace tpmshx::model_h_coupled {

bool BlockThermalGmg::build_with_cp_arrays(const GridView& g, const detail::EnergyMesh& mesh,
                                           const CoupledSideView& side_a, const CoupledSideView& side_b,
                                           ArrayView<const double> ks, bool solve_b,
                                           const std::array<ArrayView<const double>, 3>& anchor_views,
                                           const SparseMatrix& active_sou,
                                           ArrayView<const double> cp_a, ArrayView<const double> cp_b,
                                           ThreadPool& pool, double& row_scale_min, double& row_scale_max) {
    const std::size_t n = g.nx * g.ny * g.nz;
    if (n == 0 || g.nz <= 1) return false;
    const int P = solve_b ? 3 : 2;

    const EnergyPhase epa{side_a.conductivity, side_a.hv, side_a.source, {},
                          side_a.boundary, true, side_a.strict_boundary};
    const EnergyPhase epb{side_b.conductivity, side_b.hv, side_b.source, {},
                          side_b.boundary, true, side_b.strict_boundary};
    const FouRowContext fou_ctx{g, mesh, side_a, side_b, ks, solve_b, anchor_views, cp_a, cp_b, epa, epb};

    // 1. Check whether the existing coarse hierarchy can be reused without
    // allocating/assembling the 92 MB fine FOU level.
    std::array<double, 3> flux_a{0., 0., 0.}, flux_b{0., 0., 0.};
    double max_diag = 0.;
    bool reuse_coarse = coarse_ready_
        && coarse_nx_ == g.nx && coarse_ny_ == g.ny && coarse_nz_ == g.nz
        && solve_b_ == solve_b && !coarse_levels_.empty()
        && coarse_ref_max_diag_ > 0.
        && coarse_ref_d0_.size() == n
        && (!solve_b || coarse_ref_d1_.size() == n);
    if (reuse_coarse) {
        double max_rel = 0.;
        if (check_reuse_coarse_diags(fou_ctx, coarse_ref_d0_, coarse_ref_d1_, pool,
                                     row_scale_min, row_scale_max, max_diag, max_rel)
            && max_diag > 0. && std::isfinite(max_diag)
            && std::abs(max_diag - coarse_ref_max_diag_) <= 0.25 * coarse_ref_max_diag_
            && max_rel <= 0.25) {
            flux_a = cached_flux_a_;
            flux_b = cached_flux_b_;
        } else {
            reuse_coarse = false;
        }
    }
    bool fine_assembled = false;
    if (!reuse_coarse) {
        if (!assemble_fine_fou(g, mesh, side_a, side_b, ks, solve_b, anchor_views,
                               cp_a, cp_b, pool, fine_, row_scale_min, row_scale_max,
                               flux_a, flux_b, max_diag)) {
            clear();
            return false;
        }
        if (!(max_diag > 0.) || !std::isfinite(max_diag)) {
            clear();
            return false;
        }
        cached_flux_a_ = flux_a;
        cached_flux_b_ = flux_b;
        fine_assembled = true;
    }

    solve_b_ = solve_b;
    phases_ = P;
    dof_ = static_cast<int>(n) * P;

    reused_coarse_ = reuse_coarse;
    if (!reuse_coarse) {
        coarse_levels_.clear();
        coarse_ready_ = false;
        coarse_nx_ = g.nx; coarse_ny_ = g.ny; coarse_nz_ = g.nz;
        coarse_ref_max_diag_ = max_diag;

        // Build exact float64 Galerkin coarse hierarchy from Level 0 (<= 1/8th mesh
        // so it fits in L3 cache while avoiding float32 cancellation on 2000x ratios).
        coarse_levels_.reserve(12);
        Level* prev_ptr = &fine_;
        while (coarse_levels_.size() < 15 && prev_ptr->n > 144) {
            Level next;
            if (!coarsen_level(*prev_ptr, next, pool)) break;
            if (next.n >= prev_ptr->n) break;
            coarse_levels_.push_back(std::move(next));
            prev_ptr = &coarse_levels_.back();
        }
        if (coarse_levels_.empty()) {
            clear();
            return false;
        }
        lv0_coarsen_ = fine_.coarsen;

        // Factorize coarsest level in double precision with dense PartialPivLU.
        {
            const auto& c = coarse_levels_.back();
            const int cdof = static_cast<int>(c.n) * P;
            Eigen::MatrixXd dense = Eigen::MatrixXd::Zero(cdof, cdof);
            for (std::size_t i = 0; i < c.nx; ++i) {
                for (std::size_t j = 0; j < c.ny; ++j) {
                    for (std::size_t k = 0; k < c.nz; ++k) {
                        const std::size_t p = (i * c.ny + j) * c.nz + k;
                        const int base = static_cast<int>(p) * P;
                        if (P == 3) {
                            dense(base + 0, base + 0) = c.d0[p];
                            dense(base + 0, base + 2) = -c.ha[p];
                            dense(base + 1, base + 1) = c.d1[p];
                            dense(base + 1, base + 2) = -c.hb[p];
                            dense(base + 2, base + 0) = -c.ha[p];
                            dense(base + 2, base + 1) = -c.hb[p];
                            dense(base + 2, base + 2) = c.d2[p];
                        } else {
                            dense(base + 0, base + 0) = c.d0[p];
                            dense(base + 0, base + 1) = -c.ha[p];
                            dense(base + 1, base + 0) = -c.ha[p];
                            dense(base + 1, base + 1) = c.d2[p];
                        }
                        for (int s = 0; s < P; ++s) {
                            const int row = base + s;
                            if (i > 0 && c.xm[s][p] != 0.)
                                dense(row, static_cast<int>(p - c.sx) * P + s) = c.xm[s][p];
                            if (i + 1 < c.nx && c.xp[s][p] != 0.)
                                dense(row, static_cast<int>(p + c.sx) * P + s) = c.xp[s][p];
                            if (j > 0 && c.ym[s][p] != 0.)
                                dense(row, static_cast<int>(p - c.sy) * P + s) = c.ym[s][p];
                            if (j + 1 < c.ny && c.yp[s][p] != 0.)
                                dense(row, static_cast<int>(p + c.sy) * P + s) = c.yp[s][p];
                            if (k > 0 && c.zm[s][p] != 0.)
                                dense(row, static_cast<int>(p - 1) * P + s) = c.zm[s][p];
                            if (k + 1 < c.nz && c.zp[s][p] != 0.)
                                dense(row, static_cast<int>(p + 1) * P + s) = c.zp[s][p];
                        }
                    }
                }
            }
            coarse_lu_.compute(dense);
            if (coarse_lu_.rcond() <= 1e-14 || !std::isfinite(coarse_lu_.rcond())) {
                clear();
                return false;
            }
            coarse_rhs_.resize(cdof);
            coarse_sol_.resize(cdof);
        }

        for (auto& lv : coarse_levels_) {
            prepare_coarse_level(lv, pool);
        }

        // Snapshot fine diagonal references (both active fluid sides) for reuse checks.
        coarse_ref_d0_.resize(n);
        if (solve_b) coarse_ref_d1_.resize(n);
        else coarse_ref_d1_.clear();
        pool.parallel_for(0, n, 8192, [&](std::size_t lo, std::size_t hi) {
            for (std::size_t p = lo; p < hi; ++p) {
                coarse_ref_d0_[p] = static_cast<float>(fine_.d0[p]);
                if (solve_b) coarse_ref_d1_[p] = static_cast<float>(fine_.d1[p]);
            }
        });
        coarse_ready_ = true;
    }

    // 2. Build flux-aware parallel RAS subdomain partition (keep partition when reusing coarse).
    const std::array<std::size_t, 3> dims{g.nx, g.ny, g.nz};
    const std::array<ArrayView<const double>, 3> widths{g.dx, g.dy, g.dz};
    const double max_fa = std::max({flux_a[0], flux_a[1], flux_a[2]});
    const double max_fb = std::max({flux_b[0], flux_b[1], flux_b[2]});
    std::array<double, 3> axis_flux{0., 0., 0.};
    for (std::size_t ax = 0; ax < 3; ++ax) {
        if (max_fa > 0.) axis_flux[ax] += flux_a[ax] / max_fa;
        if (max_fb > 0.) axis_flux[ax] += flux_b[ax] / max_fb;
    }
    const double max_flux = std::max({axis_flux[0], axis_flux[1], axis_flux[2]});
    int cut_axis = 0;
    {
        int best_low = -1;
        std::size_t best_low_dim = 0;
        for (int ax = 0; ax < 3; ++ax) {
            if (dims[static_cast<std::size_t>(ax)] < 4) continue;
            if (max_flux == 0. || axis_flux[static_cast<std::size_t>(ax)] <= 0.02 * max_flux) {
                if (dims[static_cast<std::size_t>(ax)] > best_low_dim) {
                    best_low_dim = dims[static_cast<std::size_t>(ax)];
                    best_low = ax;
                }
            }
        }
        if (best_low >= 0) {
            cut_axis = best_low;
        } else {
            double best_f = std::numeric_limits<double>::infinity();
            for (int ax = 0; ax < 3; ++ax) {
                if (dims[static_cast<std::size_t>(ax)] < 4) continue;
                if (axis_flux[static_cast<std::size_t>(ax)] < best_f) {
                    best_f = axis_flux[static_cast<std::size_t>(ax)];
                    cut_axis = ax;
                }
            }
        }
    }
    const std::size_t cut_dim = dims[static_cast<std::size_t>(cut_axis)];
    const auto cut_w = widths[static_cast<std::size_t>(cut_axis)];
    const bool cross_flow_cut = max_flux > 0. && axis_flux[static_cast<std::size_t>(cut_axis)] > 0.02 * max_flux;
    const std::size_t min_planes = cross_flow_cut ? 6 : 2;
    const std::size_t max_sub = (n >= 100000 && !cross_flow_cut && cut_dim >= 16)
        ? std::min<std::size_t>(8, std::max<std::size_t>(1, pool.thread_count()))
        : std::max<std::size_t>(1, pool.thread_count());
    const std::size_t n_sub = std::min<std::size_t>(
        max_sub,
        std::max<std::size_t>(1, cut_dim / min_planes));
    const std::size_t overlap = (n >= 100000 && !cross_flow_cut && cut_dim >= 16)
        ? 1U
        : ((cross_flow_cut || (cut_dim / n_sub >= 6)) ? 2U : 1U);

    subdomains_.resize(n_sub);
    std::vector<std::size_t> cuts(n_sub + 1, 0);
    cuts[0] = 0;
    cuts[n_sub] = cut_dim;
    const std::size_t half_win = std::max<std::size_t>(1, cut_dim / (4 * n_sub));
    const std::size_t min_step = std::max<std::size_t>(1, min_planes / 2);
    for (std::size_t t = 1; t < n_sub; ++t) {
        const std::size_t ideal = (cut_dim * t) / n_sub;
        const std::size_t min_lo = cuts[t - 1] + min_step;
        const std::size_t max_hi = cut_dim - min_step * (n_sub - t);
        const std::size_t lo = std::max<std::size_t>(min_lo, ideal > half_win ? ideal - half_win : min_lo);
        const std::size_t hi = std::min<std::size_t>(max_hi, ideal + half_win);
        std::size_t best_c = std::clamp(ideal, min_lo, max_hi);
        if (lo <= hi) {
            double best_w = -1.;
            for (std::size_t c = lo; c <= hi; ++c) {
                const double w = cut_w[c - 1] + cut_w[c];
                if (w > best_w) { best_w = w; best_c = c; }
            }
        }
        cuts[t] = best_c;
    }
    const std::size_t other_cells = n / cut_dim;
    for (std::size_t t = 0; t < n_sub; ++t) {
        const std::size_t c0 = cuts[t];
        const std::size_t c1 = cuts[t + 1];
        const std::size_t ec0 = (c0 > overlap) ? c0 - overlap : 0;
        const std::size_t ec1 = std::min(cut_dim, c1 + overlap);
        auto& sd = subdomains_[t];
        sd.cut_axis = cut_axis;
        sd.nx = g.nx; sd.ny = g.ny; sd.nz = g.nz;
        sd.phases = P;
        sd.own_c0 = c0; sd.own_c1 = c1;
        sd.ext_c0 = ec0; sd.ext_c1 = ec1;
        sd.m = static_cast<int>((ec1 - ec0) * other_cells) * P;
    }

    // Per-subdomain independent 3-tier cascade:
    // Tier 0: skew-aware SOU (beta=1.0; skips stabilizing upper-triangle central
    //         entries and floors lower-triangle upwind damping at 0.75),
    // Tier 1: blended SOU/FOU (beta=0.70 with full positive-off-diagonal damping),
    // Tier 2: pure FOU.
    constexpr double kTierBeta[2]{1.0, 0.70};
    constexpr bool kTierAdaptive[2]{true, true};
    constexpr double kTierOmega[3]{1.0, 0.85, 2. / 3.};
    std::vector<unsigned char> need_fou_fallback(n_sub, 0);
    const Level* fine_ptr = fine_assembled ? &fine_ : nullptr;
    int ilu_ok = pool.parallel_reduce(
        0, n_sub, 1, 1,
        [&](std::size_t t_lo, std::size_t t_hi) -> int {
            for (std::size_t t = t_lo; t < t_hi; ++t) {
                auto& sd = subdomains_[t];
                bool ok = false;
                for (int tier = 0; tier < 2 && !ok; ++tier) {
                    if (factorize_subdomain_sou(active_sou, fine_ptr, fou_ctx, sd, kTierBeta[tier], kTierAdaptive[tier])) {
                        sd.tier = tier;
                        sd.omega = kTierOmega[tier];
                        ok = true;
                    }
                }
                if (!ok) {
                    if (fine_ptr) {
                        if (factorize_subdomain_fou(*fine_ptr, sd)) {
                            sd.tier = 2;
                            sd.omega = kTierOmega[2];
                            ok = true;
                        }
                    } else {
                        need_fou_fallback[t] = 1;
                        ok = true;
                    }
                }
                if (!ok) return 0;
            }
            return 1;
        },
        [](int u, int v) { return u && v ? 1 : 0; });

    if (ilu_ok && !fine_assembled) {
        bool any_fallback = false;
        for (std::size_t t = 0; t < n_sub; ++t) if (need_fou_fallback[t]) { any_fallback = true; break; }
        if (any_fallback) {
            std::array<double, 3> fa_tmp{}, fb_tmp{};
            double md_tmp = 0., rmin_tmp = 1., rmax_tmp = 1.;
            if (!assemble_fine_fou(g, mesh, side_a, side_b, ks, solve_b, anchor_views,
                                   cp_a, cp_b, pool, fine_, rmin_tmp, rmax_tmp,
                                   fa_tmp, fb_tmp, md_tmp)) {
                clear();
                return false;
            }
            ilu_ok = pool.parallel_reduce(
                0, n_sub, 1, 1,
                [&](std::size_t t_lo, std::size_t t_hi) -> int {
                    for (std::size_t t = t_lo; t < t_hi; ++t) {
                        if (!need_fou_fallback[t]) continue;
                        auto& sd = subdomains_[t];
                        if (!factorize_subdomain_fou(fine_, sd)) return 0;
                        sd.tier = 2;
                        sd.omega = kTierOmega[2];
                    }
                    return 1;
                },
                [](int u, int v) { return u && v ? 1 : 0; });
        }
    }

    if (!ilu_ok) {
        clear();
        return false;
    }

    std::size_t damped_count = 0;
    bool any_fou = false;
    for (const auto& sd : subdomains_) {
        if (sd.tier >= 1) ++damped_count;
        if (sd.tier >= 2) any_fou = true;
    }
    need_post_smooth_ = any_fou || (damped_count * 4 >= n_sub);

    res_buf_.resize(static_cast<std::size_t>(dof_));
    subdomains_ready_ = true;

    total_nnz_ = 0;
    for (const auto& sd : subdomains_) total_nnz_ += sd.lu_val.size() + sd.inv_diag.size();
    for (const auto& clv : coarse_levels_) total_nnz_ += clv.stencil_nnz();
    return true;
}

bool BlockThermalGmg::build(const GridView& g, const detail::EnergyMesh& mesh,
                            const CoupledSideView& side_a, const CoupledSideView& side_b,
                            ArrayView<const double> ks, bool solve_b,
                            const std::array<ArrayView<const double>, 3>& anchor_views,
                            const SparseMatrix& active_sou,
                            ThreadPool& pool, double& row_scale_min, double& row_scale_max) {
    return build_with_cp_arrays(g, mesh, side_a, side_b, ks, solve_b, anchor_views,
                                active_sou, {}, {}, pool, row_scale_min, row_scale_max);
}

void BlockThermalGmg::prepare_sou_f32(const SparseMatrix& active_sou, ThreadPool& pool) {
    const std::size_t nnz = static_cast<std::size_t>(active_sou.nonZeros());
    sou_vals_f32_.resize(nnz);
    const double* src = active_sou.valuePtr();
    float* dst = sou_vals_f32_.data();
    if (pool.thread_count() > 1 && nnz >= 65536) {
        pool.parallel_for(0, nnz, 16384, [&](std::size_t lo, std::size_t hi) {
            simd::f64_to_f32_range(src, dst, lo, hi);
        });
    } else {
        simd::f64_to_f32_range(src, dst, 0, nnz);
    }
    sou_vals_f32_ready_ = true;
}

void BlockThermalGmg::apply(const double* rhs_in, const SparseMatrix& active_sou,
                            Eigen::VectorXd& out, ThreadPool& pool, const std::int16_t* offsets) {
    const std::size_t dof = static_cast<std::size_t>(dof_);
    out.resize(dof_);

    // 1. Pre-smooth: parallel float32 RAS-ILU(0) directly from rhs_in into owned slice of out.
    const std::size_t n_sub = subdomains_.size();
    pool.parallel_for(0, n_sub, 1, [&](std::size_t t_lo, std::size_t t_hi) {
        for (std::size_t t = t_lo; t < t_hi; ++t) {
            solve_ras_from_ptr(subdomains_[t], rhs_in, out.data(), subdomains_[t].loc_buf, false);
        }
    });

    // 2. Fine residual r = b - A_sou * x using float32 cached values + AVX2/FMA
    // (float64 accumulation) and restriction into coarse_levels_[0].
    const int* outer = active_sou.outerIndexPtr();
    const int* inner = active_sou.innerIndexPtr();
    const double* vals = active_sou.valuePtr();
    const float* vals_f32 = (sou_vals_f32_ready_ && sou_vals_f32_.size() == static_cast<std::size_t>(active_sou.nonZeros()))
        ? sou_vals_f32_.data() : nullptr;
    const double* xp = out.data();
    double* rp = res_buf_.data();
    // GMRES passes a basis column or a separate work vector. Only out is mutable.
    const double* bp_full = rhs_in;

    auto compute_residual = [&]() {
        pool.parallel_for(0, dof, 4096, [&](std::size_t r_lo, std::size_t r_hi) {
            if (vals_f32) {
                simd::csr_residual_f32_range(outer, inner, vals_f32, xp, bp_full, rp, r_lo, r_hi, offsets);
            } else {
                for (std::size_t row = r_lo; row < r_hi; ++row) {
                    double ax = 0.;
                    const int b = outer[row], e = outer[row + 1];
                    for (int k = b; k < e; ++k) ax += vals[k] * xp[inner[k]];
                    rp[row] = bp_full[row] - ax;
                }
            }
        });
    };
    compute_residual();
    {
        auto& lv1 = coarse_levels_[0];
        const auto cf = lv0_coarsen_;
        const int P = phases_;
        const std::size_t nx = coarse_nx_, ny = coarse_ny_, nz = coarse_nz_, sy = coarse_nz_;
        double* c_rhs = lv1.rhs.data();

        pool.parallel_for(0, lv1.nx, 2, [&](std::size_t I_lo, std::size_t I_hi) {
            for (std::size_t I = I_lo; I < I_hi; ++I) {
                const std::size_t i0 = I * cf[0], i1 = std::min(i0 + cf[0], nx);
                for (std::size_t J = 0; J < lv1.ny; ++J) {
                    const std::size_t j0 = J * cf[1], j1 = std::min(j0 + cf[1], ny);
                    const std::size_t c_base = (I * lv1.ny + J) * lv1.nz;
                    for (std::size_t K = 0; K < lv1.nz; ++K) {
                        const std::size_t co = (c_base + K) * static_cast<std::size_t>(P);
                        const std::size_t k0 = K * cf[2], k1 = std::min(k0 + cf[2], nz);
                        double acc0 = 0., acc1 = 0., acc2 = 0.;
                        for (std::size_t i = i0; i < i1; ++i) {
                            for (std::size_t j = j0; j < j1; ++j) {
                                const std::size_t f_base = (i * ny + j) * sy;
                                for (std::size_t k = k0; k < k1; ++k) {
                                    const std::size_t o = (f_base + k) * static_cast<std::size_t>(P);
                                    acc0 += rp[o + 0];
                                    acc1 += rp[o + 1];
                                    if (P == 3) acc2 += rp[o + 2];
                                }
                            }
                        }
                        c_rhs[co + 0] = acc0;
                        c_rhs[co + 1] = acc1;
                        if (P == 3) c_rhs[co + 2] = acc2;
                    }
                }
            }
        });

        // 3. Two coarse V-cycles in exact float64 from coarse_levels_[0] down to dense LU.
        v_cycle(0, lv1.rhs, lv1.x, pool);
        if (coarse_levels_.size() >= 2) {
            compute_coarse_residual(lv1, lv1.rhs, lv1.x, lv1.rhs2, pool);
            v_cycle(0, lv1.rhs2, lv1.x2, pool);
            const std::size_t cn_dof = lv1.x.size();
            auto add_corr = [&](std::size_t lo, std::size_t hi) {
                double* cx = lv1.x.data();
                const double* dx = lv1.x2.data();
                for (std::size_t q = lo; q < hi; ++q) cx[q] += dx[q];
            };
            if (pool.thread_count() > 1 && cn_dof >= 65536) pool.parallel_for(0, cn_dof, 16384, add_corr);
            else add_corr(0, cn_dof);
        }

        // 4. Prolongate coarse correction back into out.
        const double* ec = lv1.x.data();
        double* x_out = out.data();
        pool.parallel_for(0, lv1.nx, 2, [&](std::size_t I_lo, std::size_t I_hi) {
            for (std::size_t I = I_lo; I < I_hi; ++I) {
                const std::size_t i0 = I * cf[0], i1 = std::min(i0 + cf[0], nx);
                for (std::size_t J = 0; J < lv1.ny; ++J) {
                    const std::size_t j0 = J * cf[1], j1 = std::min(j0 + cf[1], ny);
                    const std::size_t c_base = (I * lv1.ny + J) * lv1.nz;
                    for (std::size_t K = 0; K < lv1.nz; ++K) {
                        const std::size_t co = (c_base + K) * static_cast<std::size_t>(P);
                        const double e0 = ec[co + 0];
                        const double e1 = ec[co + 1];
                        const double e2 = (P == 3) ? ec[co + 2] : 0.;
                        const std::size_t k0 = K * cf[2], k1 = std::min(k0 + cf[2], nz);
                        for (std::size_t i = i0; i < i1; ++i) {
                            for (std::size_t j = j0; j < j1; ++j) {
                                const std::size_t f_base = (i * ny + j) * sy;
                                for (std::size_t k = k0; k < k1; ++k) {
                                    const std::size_t o = (f_base + k) * static_cast<std::size_t>(P);
                                    x_out[o + 0] += e0;
                                    x_out[o + 1] += e1;
                                    if (P == 3) x_out[o + 2] += e2;
                                }
                            }
                        }
                    }
                }
            }
        });
    }

    // 5. Post-smooth when subdomains dropped to damped/pure FOU.
    if (need_post_smooth_) {
        compute_residual();
        pool.parallel_for(0, n_sub, 1, [&](std::size_t t_lo, std::size_t t_hi) {
            for (std::size_t t = t_lo; t < t_hi; ++t) {
                solve_ras_from_ptr(subdomains_[t], rp, out.data(), subdomains_[t].loc_buf, true);
            }
        });
    }
}

void BlockThermalGmg::invalidate_subdomains() {
    // Keep subdomain vector capacities warm across Newton rebuilds.
    subdomains_ready_ = false;
    total_nnz_ = 0;
}

void BlockThermalGmg::clear() {
    fine_ = Level{};
    coarse_levels_.clear();
    coarse_ref_d0_.clear();
    coarse_ref_d1_.clear();
    subdomains_.clear();
    sou_vals_f32_.clear();
    sou_vals_f32_ready_ = false;
    coarse_ready_ = false;
    subdomains_ready_ = false;
    total_nnz_ = 0;
    coarse_nx_ = coarse_ny_ = coarse_nz_ = 0;
    coarse_ref_max_diag_ = 0.;
    cached_flux_a_ = {0., 0., 0.};
    cached_flux_b_ = {0., 0., 0.};
}

std::size_t BlockThermalGmg::face_idx(const GridView& g, std::size_t axis,
                            std::size_t i, std::size_t j, std::size_t k) noexcept {
    return (i * (g.ny + (axis == 1)) + j) * (g.nz + (axis == 2)) + k;
}

bool BlockThermalGmg::invert_3x3(const double m[9], double inv[9]) noexcept {
    const double c00 = m[4] * m[8] - m[5] * m[7];
    const double c01 = m[5] * m[6] - m[3] * m[8];
    const double c02 = m[3] * m[7] - m[4] * m[6];
    const double det = m[0] * c00 + m[1] * c01 + m[2] * c02;
    if (!std::isfinite(det) || std::abs(det) <= 1e-300) return false;
    const double idet = 1. / det;
    inv[0] = c00 * idet;
    inv[1] = (m[2] * m[7] - m[1] * m[8]) * idet;
    inv[2] = (m[1] * m[5] - m[2] * m[4]) * idet;
    inv[3] = c01 * idet;
    inv[4] = (m[0] * m[8] - m[2] * m[6]) * idet;
    inv[5] = (m[2] * m[3] - m[0] * m[5]) * idet;
    inv[6] = c02 * idet;
    inv[7] = (m[1] * m[6] - m[0] * m[7]) * idet;
    inv[8] = (m[0] * m[4] - m[1] * m[3]) * idet;
    return true;
}

bool BlockThermalGmg::invert_2x2(const double m[4], double inv[4]) noexcept {
    const double det = m[0] * m[3] - m[1] * m[2];
    if (!std::isfinite(det) || std::abs(det) <= 1e-300) return false;
    const double idet = 1. / det;
    inv[0] = m[3] * idet;
    inv[1] = -m[1] * idet;
    inv[2] = -m[2] * idet;
    inv[3] = m[0] * idet;
    return true;
}

// Complete in-place IKJ ILU(0) in float64 + conditioning probe, then pack
// well-conditioned row-equilibrated factors into float32 inside sd.
bool BlockThermalGmg::finish_ilu0_and_probe(SubdomainIlu0& sd,
                                            double pivot_rel_floor, double max_probe,
                                            bool stabilize_pivots, int max_dist) {
    const int m = sd.m;
    const int* rp = sd.row_ptr.data();
    const int* ci = sd.col_tmp.data();
    const int* dp = sd.diag_pos.data();
    double* lv = sd.lu_tmp.data();
    sd.id_tmp.resize(static_cast<std::size_t>(m));
    double* id = sd.id_tmp.data();

    for (int i = 0; i < m; ++i) {
        const int row_beg = rp[i];
        const int row_diag = dp[i];
        const int row_end = rp[i + 1];
        const double orig_d = lv[row_diag];
        for (int ki = row_beg; ki < row_diag; ++ki) {
            const int k = ci[ki];
            const double lik = lv[ki] * id[k];
            if (!std::isfinite(lik)) return false;
            lv[ki] = lik;
            int jk = dp[k] + 1;
            const int k_end = rp[k + 1];
            int ji = ki + 1;
            while (jk < k_end && ji < row_end) {
                const int ck = ci[jk], cj = ci[ji];
                if (ck == cj) {
                    lv[ji] -= lik * lv[jk];
                    ++jk; ++ji;
                } else if (ck < cj) {
                    ++jk;
                } else {
                    ++ji;
                }
            }
        }
        double uii = lv[row_diag];
        const double min_piv = pivot_rel_floor * std::abs(orig_d);
        if (!std::isfinite(uii)) return false;
        if (std::abs(uii) < min_piv || (stabilize_pivots && uii * orig_d <= 0.)) {
            if (!stabilize_pivots) return false;
            uii = std::copysign(min_piv, orig_d);
            lv[row_diag] = uii;
        }
        id[i] = 1. / uii;
        if (!std::isfinite(id[i])) return false;
    }

    // Dimensionless conditioning probe on row-equilibrated L U probe = 1.
    sd.probe_tmp.assign(static_cast<std::size_t>(m), 1.);
    double* probe = sd.probe_tmp.data();
    for (int i = 0; i < m; ++i) {
        double s = probe[static_cast<std::size_t>(i)];
        for (int k = rp[i]; k < dp[i]; ++k) s -= lv[k] * probe[static_cast<std::size_t>(ci[k])];
        probe[static_cast<std::size_t>(i)] = s;
    }
    double max_p = 0.;
    for (int i = m - 1; i >= 0; --i) {
        double s = probe[static_cast<std::size_t>(i)];
        for (int k = dp[i] + 1; k < rp[i + 1]; ++k) s -= lv[k] * probe[static_cast<std::size_t>(ci[k])];
        const double val = s * id[i];
        if (!std::isfinite(val)) return false;
        probe[static_cast<std::size_t>(i)] = val;
        max_p = std::max(max_p, std::abs(val));
    }
    if (!(max_p < max_probe)) {
        return false;
    }

    // Pack validated factors directly in solve order using persistent buffers.
    sd.lower_tmp.resize(static_cast<std::size_t>(m) + 1);
    sd.upper_tmp.resize(static_cast<std::size_t>(m) + 1);
    int* lower = sd.lower_tmp.data();
    int* upper = sd.upper_tmp.data();
    const std::size_t off_nnz = sd.lu_tmp.size() - static_cast<std::size_t>(m);
    sd.lu_val.resize(off_nnz);
    float* lu_out = sd.lu_val.data();
    int next = 0;
    if (max_dist <= std::numeric_limits<std::int16_t>::max()) {
        sd.col_idx.clear();
        sd.col_offset.resize(off_nnz);
        std::int16_t* off_out = sd.col_offset.data();
        for (int i = 0; i < m; ++i) {
            lower[i] = next;
            for (int k = rp[i]; k < dp[i]; ++k) {
                off_out[next] = static_cast<std::int16_t>(ci[k] - i);
                lu_out[next++] = static_cast<float>(lv[k]);
            }
        }
        lower[m] = next;
        for (int i = m - 1; i >= 0; --i) {
            upper[i + 1] = next;
            for (int k = dp[i] + 1; k < rp[i + 1]; ++k) {
                off_out[next] = static_cast<std::int16_t>(ci[k] - i);
                lu_out[next++] = static_cast<float>(lv[k]);
            }
        }
        upper[0] = next;
    } else {
        sd.col_offset.clear();
        sd.col_idx.resize(off_nnz);
        int* col_out = sd.col_idx.data();
        for (int i = 0; i < m; ++i) {
            lower[i] = next;
            for (int k = rp[i]; k < dp[i]; ++k) {
                col_out[next] = ci[k];
                lu_out[next++] = static_cast<float>(lv[k]);
            }
        }
        lower[m] = next;
        for (int i = m - 1; i >= 0; --i) {
            upper[i + 1] = next;
            for (int k = dp[i] + 1; k < rp[i + 1]; ++k) {
                col_out[next] = ci[k];
                lu_out[next++] = static_cast<float>(lv[k]);
            }
        }
        upper[0] = next;
    }
    sd.row_ptr.swap(sd.lower_tmp);
    sd.diag_pos.swap(sd.upper_tmp);
    sd.inv_diag.resize(static_cast<std::size_t>(m));
    float* inv_out = sd.inv_diag.data();
    for (int i = 0; i < m; ++i) inv_out[i] = static_cast<float>(id[i]);
    return true;
}

double BlockThermalGmg::fou_entry(const Level& lv0, std::size_t p, int s, int gcell, int gs) noexcept {
    const int P = lv0.phases;
    const std::size_t q = static_cast<std::size_t>(gcell);
    if (q == p) {
        if (gs == s) {
            if (s == 0) return lv0.d0[p];
            if (P == 3 && s == 1) return lv0.d1[p];
            return lv0.d2[p];
        }
        if (P == 3) {
            if ((s == 0 && gs == 2) || (s == 2 && gs == 0)) return -lv0.ha[p];
            if ((s == 1 && gs == 2) || (s == 2 && gs == 1)) return -lv0.hb[p];
            return 0.;
        }
        return -lv0.ha[p];
    }
    if (gs != s) return 0.;
    if (q + lv0.sx == p) return lv0.xm[s][p];
    if (q == p + lv0.sx) return lv0.xp[s][p];
    if (q + lv0.sy == p) return lv0.ym[s][p];
    if (q == p + lv0.sy) return lv0.yp[s][p];
    if (q + 1 == p) return lv0.zm[s][p];
    if (q == p + 1) return lv0.zp[s][p];
    return 0.;
}

BlockThermalGmg::FouRow BlockThermalGmg::compute_fou_row(
    const FouRowContext& ctx, std::size_t i, std::size_t j, std::size_t k,
    std::size_t p, int s) noexcept {
    FouRow out{};
    const auto& g = ctx.g;
    const std::size_t nx = g.nx, ny = g.ny, nz = g.nz;
    const std::size_t sx = ny * nz, sy = nz;
    const int solid_slot = ctx.solve_b ? 2 : 1;
    const double vol = g.dx[i] * g.dy[j] * g.dz[k];
    out.ha = ctx.side_a.hv[p] * vol;
    out.hb = ctx.solve_b ? ctx.side_b.hv[p] * vol : 0.;

    const std::array<std::size_t, 3> c{i, j, k};
    auto accum_diff = [&](const detail::EnergyDiffusion& diff) noexcept {
        for (std::size_t axis = 0; axis < 3; ++axis) {
            for (int sign : {-1, 1}) {
                const double G = diff.face[2 * axis + (sign > 0)];
                if (ctx.mesh.inside(c, axis, sign)) {
                    if (G != 0.) {
                        out.diag += G;
                        if (axis == 0) (sign < 0 ? out.xm : out.xp) -= G;
                        else if (axis == 1) (sign < 0 ? out.ym : out.yp) -= G;
                        else (sign < 0 ? out.zm : out.zp) -= G;
                    }
                } else if (G != 0.) {
                    out.diag += G;
                }
            }
        }
        if (diff.inlet.neighbor > 0.) {
            out.diag += diff.inlet.neighbor;
            const std::size_t nb = diff.inlet.neighbor_cell;
            if (nb + sx == p) out.xm -= diff.inlet.neighbor;
            else if (nb == p + sx) out.xp -= diff.inlet.neighbor;
            else if (nb + sy == p) out.ym -= diff.inlet.neighbor;
            else if (nb == p + sy) out.yp -= diff.inlet.neighbor;
            else if (nb + 1 == p) out.zm -= diff.inlet.neighbor;
            else if (nb == p + 1) out.zp -= diff.inlet.neighbor;
        }
    };

    if (s == solid_slot) {
        out.diag = out.ha + (ctx.solve_b ? out.hb : ctx.side_b.hv[p] * vol);
        accum_diff(detail::energy_diffusion(ctx.mesh, ctx.ks, p));
        return out;
    }

    const CoupledSideView& side = (s == 0) ? ctx.side_a : ctx.side_b;
    const ArrayView<const double>& cp_view = (s == 0) ? ctx.cp_a : ctx.cp_b;
    auto cell_cp = [&](std::size_t cell) noexcept -> double {
        if (cp_view.size > 0) return cp_view[cell];
        return model_heat_capacity(ctx.anchor_views[static_cast<std::size_t>(s)][cell], *side.cp);
    };

    out.diag = (s == 0) ? out.ha : out.hb;
    accum_diff(detail::energy_diffusion(ctx.mesh, (s == 0) ? ctx.epa : ctx.epb, p));

    const std::size_t dims[3]{nx, ny, nz};
    for (std::size_t axis = 0; axis < 3; ++axis) {
        const std::size_t count = dims[axis];
        for (std::size_t sf = 0; sf < 2; ++sf) {
            const std::size_t fi = i + (axis == 0 ? sf : 0);
            const std::size_t fj = j + (axis == 1 ? sf : 0);
            const std::size_t fk = k + (axis == 2 ? sf : 0);
            const double mass = side.mass[axis][face_idx(g, axis, fi, fj, fk)];
            if (mass == 0.) continue;
            const std::size_t pos = c[axis] + sf;
            if (pos > 0 && pos < count) {
                const std::size_t u = mass >= 0. ? pos - 1 : pos;
                const std::size_t ui = axis == 0 ? u : i;
                const std::size_t uj = axis == 1 ? u : j;
                const std::size_t uk = axis == 2 ? u : k;
                const std::size_t up_cell = (ui * ny + uj) * nz + uk;
                const double val = (sf == 1 ? 1. : -1.) * mass * cell_cp(up_cell);
                if (up_cell == p) {
                    out.diag += val;
                } else {
                    if (axis == 0) (sf == 0 ? out.xm : out.xp) += val;
                    else if (axis == 1) (sf == 0 ? out.ym : out.yp) += val;
                    else (sf == 0 ? out.zm : out.zp) += val;
                }
            } else {
                const double outward = (pos == 0 ? -1. : 1.) * mass;
                if (outward > 0.) out.diag += outward * cell_cp(p);
            }
        }
    }
    return out;
}

double BlockThermalGmg::fou_row_entry(const FouRow& row, std::size_t p, int s,
                                      int gcell, int gs, std::size_t sx, std::size_t sy, int P) noexcept {
    const std::size_t q = static_cast<std::size_t>(gcell);
    if (q == p) {
        if (gs == s) return row.diag;
        if (P == 3) {
            if ((s == 0 && gs == 2) || (s == 2 && gs == 0)) return -row.ha;
            if ((s == 1 && gs == 2) || (s == 2 && gs == 1)) return -row.hb;
            return 0.;
        }
        return -row.ha;
    }
    if (gs != s) return 0.;
    if (q + sx == p) return row.xm;
    if (q == p + sx) return row.xp;
    if (q + sy == p) return row.ym;
    if (q == p + sy) return row.yp;
    if (q + 1 == p) return row.zm;
    if (q == p + 1) return row.zp;
    return 0.;
}

bool BlockThermalGmg::check_reuse_coarse_diags(const FouRowContext& ctx,
                                               const std::vector<float>& ref_d0,
                                               const std::vector<float>& ref_d1,
                                               ThreadPool& pool,
                                               double& row_scale_min, double& row_scale_max,
                                               double& max_diag_out, double& max_rel_out) {
    const auto& g = ctx.g;
    const std::size_t nx = g.nx, ny = g.ny, nz = g.nz;
    const std::size_t sx = ny * nz, sy = nz;
    const double* dx = g.dx.data;
    const double* dy = g.dy.data;
    const double* dz = g.dz.data;
    const double* ks = ctx.ks.data;
    const double* ka = ctx.side_a.conductivity.data;
    const double* kb = ctx.solve_b ? ctx.side_b.conductivity.data : nullptr;
    const double* hva = ctx.side_a.hv.data;
    const double* hvb = ctx.side_b.hv.data;
    const bool has_inlet_a = ctx.side_a.boundary.direction >= 0;
    const bool has_inlet_b = ctx.solve_b && ctx.side_b.boundary.direction >= 0;
    const float* ref0 = ref_d0.data();
    const float* ref1 = (ctx.solve_b && ref_d1.size() == ref_d0.size()) ? ref_d1.data() : nullptr;

    auto cell_cp = [&](int s, std::size_t cell) noexcept -> double {
        const auto& cpv = (s == 0) ? ctx.cp_a : ctx.cp_b;
        if (cpv.size > 0) return cpv[cell];
        const auto& sd = (s == 0) ? ctx.side_a : ctx.side_b;
        return model_heat_capacity(ctx.anchor_views[static_cast<std::size_t>(s)][cell], *sd.cp);
    };

    struct DiagCheck {
        double s_min = std::numeric_limits<double>::infinity(), s_max = 0., d_max = 0., m_rel = 0.;
        int ok = 1;
    };
    const DiagCheck res = pool.parallel_reduce(
        0, nx, 2, DiagCheck{},
        [&](std::size_t i_lo, std::size_t i_hi) {
            DiagCheck loc;
            for (std::size_t i = i_lo; i < i_hi && loc.ok; ++i) {
                const double dxi = dx[i];
                const double hdxi = 0.5 * dxi;
                const double hdxm = (i > 0) ? 0.5 * dx[i - 1] : 0.;
                const double hdxp = (i + 1 < nx) ? 0.5 * dx[i + 1] : 0.;
                const bool has_xm = i > 0, has_xp = i + 1 < nx;
                const bool bnd_x = !has_xm || !has_xp;
                for (std::size_t j = 0; j < ny && loc.ok; ++j) {
                    const double dyj = dy[j];
                    const double hdyj = 0.5 * dyj;
                    const double hdym = (j > 0) ? 0.5 * dy[j - 1] : 0.;
                    const double hdyp = (j + 1 < ny) ? 0.5 * dy[j + 1] : 0.;
                    const bool has_ym = j > 0, has_yp = j + 1 < ny;
                    const bool bnd_xy = bnd_x || !has_ym || !has_yp;
                    const double area_z = dxi * dyj;
                    const std::size_t fy_row = (i * (ny + 1) + j) * nz;
                    const std::size_t fz_row = (i * ny + j) * (nz + 1);
                    const std::size_t row_base = (i * ny + j) * nz;
                    for (std::size_t k = 0; k < nz; ++k) {
                        const std::size_t p = row_base + k;
                        const double dzk = dz[k];
                        const double hdzk = 0.5 * dzk;
                        const double area_x = dyj * dzk;
                        const double area_y = dxi * dzk;
                        const double vol = dxi * area_x;
                        const bool has_zm = k > 0, has_zp = k + 1 < nz;
                        const bool on_bnd = bnd_xy || !has_zm || !has_zp;
                        const double ha = hva[p] * vol;
                        const double hb = hvb[p] * vol;

                        auto diff_diag = [&](const double* kf) noexcept -> double {
                            const double kp = kf[p];
                            double d = 0.;
                            if (has_xm) d += detail::diffusion_conductance(kp, kf[p - sx], hdxi, hdxm) * area_x;
                            if (has_xp) d += detail::diffusion_conductance(kp, kf[p + sx], hdxi, hdxp) * area_x;
                            if (has_ym) d += detail::diffusion_conductance(kp, kf[p - sy], hdyj, hdym) * area_y;
                            if (has_yp) d += detail::diffusion_conductance(kp, kf[p + sy], hdyj, hdyp) * area_y;
                            if (has_zm) d += detail::diffusion_conductance(kp, kf[p - 1], hdzk, 0.5 * dz[k - 1]) * area_z;
                            if (has_zp) d += detail::diffusion_conductance(kp, kf[p + 1], hdzk, 0.5 * dz[k + 1]) * area_z;
                            return d;
                        };
                        auto adv_diag = [&](int s_idx, const CoupledSideView& sd) noexcept -> double {
                            const double cp_p = cell_cp(s_idx, p);
                            double d = 0.;
                            const double mx0 = sd.mass[0][p];
                            if (mx0 < 0.) d += (-mx0) * cp_p;
                            const double mx1 = sd.mass[0][p + sx];
                            if (mx1 > 0.) d += mx1 * cp_p;
                            const double my0 = sd.mass[1][fy_row + k];
                            if (my0 < 0.) d += (-my0) * cp_p;
                            const double my1 = sd.mass[1][fy_row + nz + k];
                            if (my1 > 0.) d += my1 * cp_p;
                            const double mz0 = sd.mass[2][fz_row + k];
                            if (mz0 < 0.) d += (-mz0) * cp_p;
                            const double mz1 = sd.mass[2][fz_row + k + 1];
                            if (mz1 > 0.) d += mz1 * cp_p;
                            return d;
                        };

                        double da = ha + diff_diag(ka) + adv_diag(0, ctx.side_a);
                        if (has_inlet_a && on_bnd) {
                            const auto idiff = detail::energy_diffusion(ctx.mesh, ctx.epa, p);
                            const std::array<std::size_t, 3> c{i, j, k};
                            for (std::size_t ax = 0; ax < 3; ++ax) for (int sg : {-1, 1})
                                if (!ctx.mesh.inside(c, ax, sg)) da += idiff.face[2 * ax + (sg > 0)];
                            da += idiff.inlet.neighbor;
                        }
                        if (!(da > 0.) || !std::isfinite(da)) { loc.ok = 0; break; }
                        const double ref = static_cast<double>(ref0[p]);
                        if (ref > 0.) loc.m_rel = std::max(loc.m_rel, std::abs(da - ref) / ref);

                        double db = da;
                        if (ctx.solve_b) {
                            db = hb + diff_diag(kb) + adv_diag(1, ctx.side_b);
                            if (has_inlet_b && on_bnd) {
                                const auto idiff = detail::energy_diffusion(ctx.mesh, ctx.epb, p);
                                const std::array<std::size_t, 3> c{i, j, k};
                                for (std::size_t ax = 0; ax < 3; ++ax) for (int sg : {-1, 1})
                                    if (!ctx.mesh.inside(c, ax, sg)) db += idiff.face[2 * ax + (sg > 0)];
                                db += idiff.inlet.neighbor;
                            }
                            if (!(db > 0.) || !std::isfinite(db)) { loc.ok = 0; break; }
                            if (ref1) {
                                const double ref_b = static_cast<double>(ref1[p]);
                                if (ref_b > 0.) loc.m_rel = std::max(loc.m_rel, std::abs(db - ref_b) / ref_b);
                            }
                        }

                        const double ds = ha + hb + diff_diag(ks);
                        if (!(ds > 0.) || !std::isfinite(ds)) { loc.ok = 0; break; }

                        for (double dval : {da, db, ds}) {
                            loc.d_max = std::max(loc.d_max, dval);
                            const double sc = 1. / dval;
                            loc.s_min = std::min(loc.s_min, sc);
                            loc.s_max = std::max(loc.s_max, sc);
                        }
                    }
                }
            }
            return loc;
        },
        [](const DiagCheck& a, const DiagCheck& b) {
            return DiagCheck{
                std::min(a.s_min, b.s_min),
                std::max(a.s_max, b.s_max),
                std::max(a.d_max, b.d_max),
                std::max(a.m_rel, b.m_rel),
                a.ok && b.ok ? 1 : 0};
        });
    if (!res.ok) return false;
    row_scale_min = std::isfinite(res.s_min) ? res.s_min : 1.;
    row_scale_max = res.s_max > 0. ? res.s_max : 1.;
    max_diag_out = res.d_max;
    max_rel_out = res.m_rel;
    return true;
}

// Per-row adaptive SOU/FOU blending: on Tier 0 (beta_base >= 1.0), skip
// stabilizing skew-symmetric upper-triangle central entries (inner[k] > gr)
// and floor upwind damping at 0.75 so the preconditioner preserves the SOU
// spectrum while eliminating ILU(0) pivot growth. Fallback tiers damp all
// positive off-diagonals exceeding 0.45 * diag.
double BlockThermalGmg::row_adaptive_beta(int gr, int s, int solid_slot, double beta_base,
                                const int* outer, const int* inner, const double* vals) noexcept {
    if (s == solid_slot) return 1.0;
    const bool skew_tier = (beta_base >= 1.0);
    double diag = 0., pos_off = 0.;
    for (int k = outer[gr]; k < outer[gr + 1]; ++k) {
        const double v = vals[k];
        if (inner[k] == gr) diag = v;
        else if (v > 0.) {
            if (skew_tier && inner[k] > gr) continue;
            pos_off += v;
        }
    }
    if (!(diag > 0.)) return 0.;
    if (pos_off <= 0.45 * diag) return beta_base;
    const double raw = std::min(beta_base, 0.45 * diag / pos_off);
    return skew_tier ? std::max(0.75, raw) : raw;
}

bool BlockThermalGmg::factorize_subdomain_sou(const SparseMatrix& a, const Level* lv0,
                                    const FouRowContext& fou_ctx,
                                    SubdomainIlu0& sd, double beta_base, bool adaptive) {
    const int m = sd.m;
    if (m <= 0) return true;
    const int P = sd.phases;
    const int solid_slot = (P == 3) ? 2 : 1;
    const std::size_t nx = sd.nx, ny = sd.ny, nz = sd.nz;
    const std::size_t sx = ny * nz, sy = nz;
    const int ax = sd.cut_axis;
    const std::size_t ec0 = sd.ext_c0, ec1 = sd.ext_c1, d_ext = ec1 - ec0;
    const int* outer = a.outerIndexPtr();
    const int* inner = a.innerIndexPtr();
    const double* vals = a.valuePtr();

    sd.row_ptr.resize(static_cast<std::size_t>(m) + 1);
    sd.diag_pos.resize(static_cast<std::size_t>(m));
    sd.row_scale.resize(static_cast<std::size_t>(m));
    sd.col_tmp.clear();
    if (sd.col_tmp.capacity() < static_cast<std::size_t>(m) * 10)
        sd.col_tmp.reserve(static_cast<std::size_t>(m) * 10);
    sd.lu_tmp.clear();
    if (sd.lu_tmp.capacity() < static_cast<std::size_t>(m) * 10)
        sd.lu_tmp.reserve(static_cast<std::size_t>(m) * 10);
    int max_dist = 0;

    auto split_col = [P](int gc, int& gcell, int& gs) noexcept {
        if (P == 3) { gcell = gc / 3; gs = gc - gcell * 3; }
        else { gcell = gc >> 1; gs = gc & 1; }
    };

    if (ax == 0) {
        const int r0 = static_cast<int>(ec0 * sx) * P;
        const int r1 = r0 + m;
        for (int i = 0; i < m; ++i) {
            const int gr = r0 + i;
            int p_int = 0, s = 0;
            split_col(gr, p_int, s);
            const std::size_t p = static_cast<std::size_t>(p_int);
            const double b_row = adaptive
                ? row_adaptive_beta(gr, s, solid_slot, beta_base, outer, inner, vals)
                : beta_base;
            FouRow frow{};
            const bool need_ondemand = (b_row < 1.) && (lv0 == nullptr);
            if (need_ondemand) {
                const std::size_t ci = p / sx;
                const std::size_t rem = p - ci * sx;
                frow = compute_fou_row(fou_ctx, ci, rem / nz, rem % nz, p, s);
            }
            auto entry_val = [&](int gc, double v_sou) noexcept -> double {
                if (b_row >= 1.) return v_sou;
                int gcell = 0, gs = 0;
                split_col(gc, gcell, gs);
                const double vf = lv0 ? fou_entry(*lv0, p, s, gcell, gs)
                                      : fou_row_entry(frow, p, s, gcell, gs, sx, sy, P);
                return b_row * v_sou + (1. - b_row) * vf;
            };
            double row_max = 0.;
            for (int k = outer[gr]; k < outer[gr + 1]; ++k) {
                const double av = std::abs(entry_val(inner[k], vals[k]));
                if (!std::isfinite(av)) return false;
                if (av > row_max) row_max = av;
            }
            if (!(row_max > 0.)) return false;
            const double sc = 1. / row_max;
            sd.row_scale[static_cast<std::size_t>(i)] = static_cast<float>(sc);
            sd.row_ptr[static_cast<std::size_t>(i)] = static_cast<int>(sd.col_tmp.size());
            int dpos = -1;
            for (int k = outer[gr]; k < outer[gr + 1]; ++k) {
                const int gc = inner[k];
                if (gc < r0 || gc >= r1) continue;
                const int lc = gc - r0;
                const int dist = std::abs(lc - i);
                if (dist > max_dist) max_dist = dist;
                if (lc == i) dpos = static_cast<int>(sd.col_tmp.size());
                sd.col_tmp.push_back(lc);
                sd.lu_tmp.push_back(entry_val(gc, vals[k]) * sc);
            }
            if (dpos < 0 || sd.lu_tmp[static_cast<std::size_t>(dpos)] == 0.) return false;
            sd.diag_pos[static_cast<std::size_t>(i)] = dpos;
        }
    } else {
        const std::size_t j0 = (ax == 1) ? ec0 : 0, j1 = (ax == 1) ? ec1 : ny;
        const std::size_t k0 = (ax == 2) ? ec0 : 0, k1 = (ax == 2) ? ec1 : nz;
        const int i_nz = static_cast<int>(nz), i_2nz = 2 * i_nz;
        const int i_sx = static_cast<int>(sx), i_2sx = 2 * i_sx;
        int lr = 0;
        for (std::size_t i = 0; i < nx; ++i) {
            for (std::size_t j = j0; j < j1; ++j) {
                const std::size_t ij_p = i * ny + j;
                const std::size_t p_row = ij_p * nz;
                for (std::size_t k = k0; k < k1; ++k) {
                    const std::size_t p = p_row + k;
                    const int gbase = static_cast<int>(p) * P;
                    for (int s = 0; s < P; ++s, ++lr) {
                        const int gr = gbase + s;
                        const double b_row = adaptive
                            ? row_adaptive_beta(gr, s, solid_slot, beta_base, outer, inner, vals)
                            : beta_base;
                        FouRow frow{};
                        const bool need_ondemand = (b_row < 1.) && (lv0 == nullptr);
                        if (need_ondemand) {
                            frow = compute_fou_row(fou_ctx, i, j, k, p, s);
                        }
                        auto entry_val_split = [&](int gcell, int gs, double v_sou) noexcept -> double {
                            if (b_row >= 1.) return v_sou;
                            const double vf = lv0 ? fou_entry(*lv0, p, s, gcell, gs)
                                                  : fou_row_entry(frow, p, s, gcell, gs, sx, sy, P);
                            return b_row * v_sou + (1. - b_row) * vf;
                        };
                        const int beg = outer[gr], end = outer[gr + 1];
                        double row_max = 0.;
                        if (b_row >= 1.) {
                            for (int idx = beg; idx < end; ++idx) {
                                const double av = std::abs(vals[idx]);
                                if (!std::isfinite(av)) return false;
                                if (av > row_max) row_max = av;
                            }
                        } else {
                            for (int idx = beg; idx < end; ++idx) {
                                int gcell = 0, gs = 0;
                                split_col(inner[idx], gcell, gs);
                                const double av = std::abs(entry_val_split(gcell, gs, vals[idx]));
                                if (!std::isfinite(av)) return false;
                                if (av > row_max) row_max = av;
                            }
                        }
                        if (!(row_max > 0.)) return false;
                        const double sc = 1. / row_max;
                        sd.row_scale[static_cast<std::size_t>(lr)] = static_cast<float>(sc);
                        sd.row_ptr[static_cast<std::size_t>(lr)] = static_cast<int>(sd.col_tmp.size());
                        int dpos = -1;
                        for (int idx = beg; idx < end; ++idx) {
                            const int gc = inner[idx];
                            int gcell = 0, gs = 0;
                            split_col(gc, gcell, gs);
                            int lc = -1;
                            if (ax == 2) {
                                const int dcell = gcell - static_cast<int>(p);
                                std::size_t ij = ij_p, gk = k;
                                if (dcell == 0) {
                                } else if (dcell == -1 && k >= 1) {
                                    gk = k - 1;
                                } else if (dcell == 1 && k + 1 < nz) {
                                    gk = k + 1;
                                } else if (dcell == -i_nz && j >= 1) {
                                    ij = ij_p - 1;
                                } else if (dcell == i_nz && j + 1 < ny) {
                                    ij = ij_p + 1;
                                } else if (dcell == -i_sx && i >= 1) {
                                    ij = ij_p - ny;
                                } else if (dcell == i_sx && i + 1 < nx) {
                                    ij = ij_p + ny;
                                } else if (dcell == -2 && k >= 2) {
                                    gk = k - 2;
                                } else if (dcell == 2 && k + 2 < nz) {
                                    gk = k + 2;
                                } else if (dcell == -i_2nz && j >= 2) {
                                    ij = ij_p - 2;
                                } else if (dcell == i_2nz && j + 2 < ny) {
                                    ij = ij_p + 2;
                                } else if (dcell == -i_2sx && i >= 2) {
                                    ij = ij_p - 2 * ny;
                                } else if (dcell == i_2sx && i + 2 < nx) {
                                    ij = ij_p + 2 * ny;
                                } else {
                                    ij = static_cast<std::size_t>(gcell) / nz;
                                    gk = static_cast<std::size_t>(gcell) - ij * nz;
                                }
                                if (gk < ec0 || gk >= ec1) continue;
                                lc = static_cast<int>(ij * d_ext + (gk - ec0)) * P + gs;
                            } else {
                                const int dcell = gcell - static_cast<int>(p);
                                std::size_t gi = i, gj = j, gk = k;
                                if (dcell == 0) {
                                } else if (dcell == -1 && k >= 1) {
                                    gk = k - 1;
                                } else if (dcell == 1 && k + 1 < nz) {
                                    gk = k + 1;
                                } else if (dcell == -i_nz && j >= 1) {
                                    gj = j - 1;
                                } else if (dcell == i_nz && j + 1 < ny) {
                                    gj = j + 1;
                                } else if (dcell == -i_sx && i >= 1) {
                                    gi = i - 1;
                                } else if (dcell == i_sx && i + 1 < nx) {
                                    gi = i + 1;
                                } else if (dcell == -2 && k >= 2) {
                                    gk = k - 2;
                                } else if (dcell == 2 && k + 2 < nz) {
                                    gk = k + 2;
                                } else if (dcell == -i_2nz && j >= 2) {
                                    gj = j - 2;
                                } else if (dcell == i_2nz && j + 2 < ny) {
                                    gj = j + 2;
                                } else if (dcell == -i_2sx && i >= 2) {
                                    gi = i - 2;
                                } else if (dcell == i_2sx && i + 2 < nx) {
                                    gi = i + 2;
                                } else {
                                    gi = static_cast<std::size_t>(gcell) / sx;
                                    const std::size_t rem = static_cast<std::size_t>(gcell) - gi * sx;
                                    gj = rem / nz;
                                    gk = rem - gj * nz;
                                }
                                if (gj < ec0 || gj >= ec1) continue;
                                lc = static_cast<int>((gi * d_ext + (gj - ec0)) * nz + gk) * P + gs;
                            }
                            const int dist = std::abs(lc - lr);
                            if (dist > max_dist) max_dist = dist;
                            if (lc == lr) dpos = static_cast<int>(sd.col_tmp.size());
                            sd.col_tmp.push_back(lc);
                            sd.lu_tmp.push_back(entry_val_split(gcell, gs, vals[idx]) * sc);
                        }
                        if (dpos < 0 || sd.lu_tmp[static_cast<std::size_t>(dpos)] == 0.) return false;
                        sd.diag_pos[static_cast<std::size_t>(lr)] = dpos;
                    }
                }
            }
        }
    }
    sd.row_ptr[static_cast<std::size_t>(m)] = static_cast<int>(sd.col_tmp.size());

    const bool damped_tier = beta_base < 1.;
    // Keep a tighter conditioning probe on <=100-span grids so unstable
    // non-M-matrix SOU factors drop cleanly to blended/FOU, while keeping
    // float32-safe Tier 0 SOU factors (probe < 1e6) intact on longer spans.
    const std::size_t n_span = std::max({sd.nx, sd.ny, sd.nz});
    const double probe_cap = (n_span <= 100U) ? 5e4 : (damped_tier ? 2e5 : 1.5e6);
    const double piv_floor = damped_tier ? 0.05 : 0.03;
    return finish_ilu0_and_probe(sd, piv_floor, probe_cap, true, max_dist);
}

bool BlockThermalGmg::factorize_subdomain_fou(const Level& lv0, SubdomainIlu0& sd) {
    const int P = lv0.phases;
    const int m = sd.m;
    if (m <= 0) return true;
    const int ax = sd.cut_axis;
    const std::size_t ec0 = sd.ext_c0, ec1 = sd.ext_c1, d_ext = ec1 - ec0;
    const std::size_t i0 = (ax == 0) ? ec0 : 0, i1 = (ax == 0) ? ec1 : lv0.nx;
    const std::size_t j0 = (ax == 1) ? ec0 : 0, j1 = (ax == 1) ? ec1 : lv0.ny;
    const std::size_t k0 = (ax == 2) ? ec0 : 0, k1 = (ax == 2) ? ec1 : lv0.nz;
    const std::size_t lny = (ax == 1) ? d_ext : lv0.ny;
    const std::size_t lnz = (ax == 2) ? d_ext : lv0.nz;
    const int lsx_dof = static_cast<int>(lny * lnz) * P;
    const int lsy_dof = static_cast<int>(lnz) * P;

    sd.row_ptr.resize(static_cast<std::size_t>(m) + 1);
    sd.diag_pos.resize(static_cast<std::size_t>(m));
    sd.row_scale.resize(static_cast<std::size_t>(m));
    sd.col_tmp.clear();
    if (sd.col_tmp.capacity() < static_cast<std::size_t>(m) * 9)
        sd.col_tmp.reserve(static_cast<std::size_t>(m) * 9);
    sd.lu_tmp.clear();
    if (sd.lu_tmp.capacity() < static_cast<std::size_t>(m) * 9)
        sd.lu_tmp.reserve(static_cast<std::size_t>(m) * 9);
    int max_dist = 0;

    std::array<std::pair<int, double>, 12> row_buf{};
    int base_l = 0;
    for (std::size_t i = i0; i < i1; ++i) {
        for (std::size_t j = j0; j < j1; ++j) {
            for (std::size_t k = k0; k < k1; ++k, base_l += P) {
                const std::size_t p = (i * lv0.ny + j) * lv0.nz + k;
                for (int s = 0; s < P; ++s) {
                    const int lr = base_l + s;
                    int cnt = 0;
                    auto add = [&](int lc, double v) {
                        if (lc < 0 || lc >= m || v == 0.) return;
                        row_buf[static_cast<std::size_t>(cnt++)] = {lc, v};
                    };
                    if (i > i0) add(lr - lsx_dof, lv0.xm[s][p]);
                    if (j > j0) add(lr - lsy_dof, lv0.ym[s][p]);
                    if (k > k0) add(lr - P, lv0.zm[s][p]);

                    if (P == 3) {
                        if (s == 0) {
                            add(lr, lv0.d0[p]);
                            if (lv0.ha[p] != 0.) add(base_l + 2, -lv0.ha[p]);
                        } else if (s == 1) {
                            add(lr, lv0.d1[p]);
                            if (lv0.hb[p] != 0.) add(base_l + 2, -lv0.hb[p]);
                        } else {
                            if (lv0.ha[p] != 0.) add(base_l + 0, -lv0.ha[p]);
                            if (lv0.hb[p] != 0.) add(base_l + 1, -lv0.hb[p]);
                            add(lr, lv0.d2[p]);
                        }
                    } else {
                        if (s == 0) {
                            add(lr, lv0.d0[p]);
                            if (lv0.ha[p] != 0.) add(base_l + 1, -lv0.ha[p]);
                        } else {
                            if (lv0.ha[p] != 0.) add(base_l + 0, -lv0.ha[p]);
                            add(lr, lv0.d2[p]);
                        }
                    }

                    if (k + 1 < k1) add(lr + P, lv0.zp[s][p]);
                    if (j + 1 < j1) add(lr + lsy_dof, lv0.yp[s][p]);
                    if (i + 1 < i1) add(lr + lsx_dof, lv0.xp[s][p]);

                    std::sort(row_buf.begin(), row_buf.begin() + cnt,
                              [](const auto& u, const auto& v) { return u.first < v.first; });
                    double rmax = 0.;
                    for (int q = 0; q < cnt; ++q) rmax = std::max(rmax, std::abs(row_buf[static_cast<std::size_t>(q)].second));
                    if (!(rmax > 0.)) return false;
                    const double sc = 1. / rmax;
                    sd.row_scale[static_cast<std::size_t>(lr)] = static_cast<float>(sc);
                    sd.row_ptr[static_cast<std::size_t>(lr)] = static_cast<int>(sd.col_tmp.size());
                    int dpos = -1;
                    for (int q = 0; q < cnt; ++q) {
                        const int lc = row_buf[static_cast<std::size_t>(q)].first;
                        const int dist = std::abs(lc - lr);
                        if (dist > max_dist) max_dist = dist;
                        if (lc == lr) dpos = static_cast<int>(sd.col_tmp.size());
                        sd.col_tmp.push_back(lc);
                        sd.lu_tmp.push_back(row_buf[static_cast<std::size_t>(q)].second * sc);
                    }
                    if (dpos < 0) return false;
                    sd.diag_pos[static_cast<std::size_t>(lr)] = dpos;
                }
            }
        }
    }
    sd.row_ptr[static_cast<std::size_t>(m)] = static_cast<int>(sd.col_tmp.size());

    return finish_ilu0_and_probe(sd, 1e-10, 1e8, false, max_dist);
}

void BlockThermalGmg::solve_ras_from_ptr(const SubdomainIlu0& sd, const double* rhs_in,
                                         double* dst, std::vector<float>& loc,
                                         bool accumulate) {
    TPMSHX_TIMER(thermal_ras);
    const int m = sd.m;
    const int P = sd.phases;
    const int ax = sd.cut_axis;
    const std::size_t nx = sd.nx, ny = sd.ny, nz = sd.nz;
    const std::size_t ec0 = sd.ext_c0, ec1 = sd.ext_c1, d_ext = ec1 - ec0;
    const int* rp = sd.row_ptr.data();
    const int* ci = sd.col_idx.data();
    const int* dp = sd.diag_pos.data();
    const float* rs = sd.row_scale.data();
    const float* lv = sd.lu_val.data();
    const float* id = sd.inv_diag.data();
    const double omega = sd.omega;
    loc.resize(static_cast<std::size_t>(m));
    float* x = loc.data();

    // Each cut selects a contiguous segment from one or more equal strides.
    const auto width = static_cast<std::size_t>(P) * (ax == 0 ? ny * nz : ax == 1 ? nz : 1);
    const auto rows = ax == 0 ? 1 : ax == 1 ? nx : nx * ny;
    const auto stride = width * (ax == 0 ? nx : ax == 1 ? ny : nz);
    const auto length = d_ext * width;
    const auto* source = rhs_in + ec0 * width;
    const double rhs_max = simd::ras_gather(source, rows, stride, length, rs, x);
    double out_scale = omega;
    if (!std::isfinite(rhs_max) || rhs_max == 0.) {
        out_scale = 0.;
        std::fill_n(x, m, 0.f);
    } else if (rhs_max > 1e15 || rhs_max < 1e-15) {
        const double inv_s = 1. / rhs_max;
        out_scale = rhs_max * omega;
        for (std::size_t i = 0; i < rows; ++i)
            for (std::size_t j = 0; j < length; ++j) {
                const auto q = i * length + j;
                x[q] = static_cast<float>(source[i * stride + j] * static_cast<double>(rs[q]) * inv_s);
            }
    }
    if (sd.col_offset.empty()) simd::ras_ilu0_trisolve_f32(m, rp, ci, dp, lv, id, x);
    else simd::ras_ilu0_trisolve_f32(m, rp, sd.col_offset.data(), dp, lv, id, x);
    simd::ras_scatter(x + (sd.own_c0 - ec0) * width, dst + sd.own_c0 * width,
                      rows, length, stride, (sd.own_c1 - sd.own_c0) * width, out_scale, accumulate);
}

void BlockThermalGmg::prepare_coarse_level(Level& lv, ThreadPool& pool) {
    const int P = lv.phases;
    const std::size_t n = lv.n;
    const std::size_t bsz = static_cast<std::size_t>(P * P);
    lv.inv_blk.assign(n * bsz, 0.);
    lv.x.assign(n * static_cast<std::size_t>(P), 0.);
    lv.rhs.assign(n * static_cast<std::size_t>(P), 0.);
    lv.x2.assign(n * static_cast<std::size_t>(P), 0.);
    lv.rhs2.assign(n * static_cast<std::size_t>(P), 0.);

    auto run = [&](std::size_t lo, std::size_t hi) {
        for (std::size_t p = lo; p < hi; ++p) {
            double* inv_d = &lv.inv_blk[p * bsz];
            if (P == 3) {
                const double m[9]{lv.d0[p], 0., -lv.ha[p], 0., lv.d1[p], -lv.hb[p],
                                  -lv.ha[p], -lv.hb[p], lv.d2[p]};
                if (!invert_3x3(m, inv_d)) {
                    std::fill_n(inv_d, 9, 0.);
                    inv_d[0] = lv.d0[p] > 0. ? 1. / lv.d0[p] : 0.;
                    inv_d[4] = lv.d1[p] > 0. ? 1. / lv.d1[p] : 0.;
                    inv_d[8] = lv.d2[p] > 0. ? 1. / lv.d2[p] : 0.;
                }
            } else {
                const double m[4]{lv.d0[p], -lv.ha[p], -lv.ha[p], lv.d2[p]};
                if (!invert_2x2(m, inv_d)) {
                    std::fill_n(inv_d, 4, 0.);
                    inv_d[0] = lv.d0[p] > 0. ? 1. / lv.d0[p] : 0.;
                    inv_d[3] = lv.d2[p] > 0. ? 1. / lv.d2[p] : 0.;
                }
            }
        }
    };
    if (pool.thread_count() > 1 && n >= 16384) pool.parallel_for(0, n, 4096, run);
    else run(0, n);
}

bool BlockThermalGmg::assemble_fine_fou(const GridView& g, const detail::EnergyMesh& mesh,
                                        const CoupledSideView& side_a, const CoupledSideView& side_b,
                                        ArrayView<const double> ks, bool solve_b,
                                        const std::array<ArrayView<const double>, 3>& anchor_views,
                                        ArrayView<const double> cp_a, ArrayView<const double> cp_b,
                                        ThreadPool& pool, Level& lv,
                                        double& row_scale_min, double& row_scale_max,
                                        std::array<double, 3>& flux_a,
                                        std::array<double, 3>& flux_b,
                                        double& max_diag_out) {
    const ArrayView<const double> cp_views[]{cp_a, cp_b};
    const CoupledSideView* cp_sides[]{&side_a, &side_b};
    auto cell_cp = [&](int s, std::size_t cell) noexcept -> double {
        if (cp_views[s].size > 0) return cp_views[s][cell];
        return model_heat_capacity(anchor_views[static_cast<std::size_t>(s)][cell], *cp_sides[s]->cp);
    };
    const std::size_t nx = g.nx, ny = g.ny, nz = g.nz;
    const std::size_t n = nx * ny * nz;
    const int P = solve_b ? 3 : 2;
    const int solid_slot = solve_b ? 2 : 1;

    lv.nx = nx; lv.ny = ny; lv.nz = nz;
    lv.n = n; lv.sx = ny * nz; lv.sy = nz;
    lv.phases = P;
    lv.d0.assign(n, 0.);
    lv.d1.assign(solve_b ? n : 0, 0.);
    lv.d2.assign(n, 0.);
    lv.ha.assign(n, 0.);
    lv.hb.assign(solve_b ? n : 0, 0.);
    for (int s = 0; s < P; ++s) {
        lv.xm[s].assign(n, 0.); lv.xp[s].assign(n, 0.);
        lv.ym[s].assign(n, 0.); lv.yp[s].assign(n, 0.);
        lv.zm[s].assign(n, 0.); lv.zp[s].assign(n, 0.);
    }

    const EnergyPhase epa{side_a.conductivity, side_a.hv, side_a.source, {},
                          side_a.boundary, true, side_a.strict_boundary};
    const EnergyPhase epb{side_b.conductivity, side_b.hv, side_b.source, {},
                          side_b.boundary, true, side_b.strict_boundary};
    const CoupledSideView* sides[]{&side_a, &side_b};
    const std::size_t sx = lv.sx, sy = lv.sy;
    const double* dx = g.dx.data;
    const double* dy = g.dy.data;
    const double* dz = g.dz.data;
    const double* ka = side_a.conductivity.data;
    const double* kb = solve_b ? side_b.conductivity.data : nullptr;
    const double* ksp = ks.data;
    const bool has_inlet_a = side_a.boundary.direction >= 0;
    const bool has_inlet_b = solve_b && side_b.boundary.direction >= 0;

    struct ScaleBounds {
        double s_min = std::numeric_limits<double>::infinity(), s_max = 0., d_max = 0.;
        std::array<double, 3> fa{0., 0., 0.}, fb{0., 0., 0.};
        int ok = 1;
    };
    const ScaleBounds bounds = pool.parallel_reduce(
        0, nx, 2, ScaleBounds{},
        [&](std::size_t i_lo, std::size_t i_hi) {
            ScaleBounds loc;
            auto fill_inlet_diff = [&](std::size_t p, const std::array<std::size_t, 3>& c,
                                       int slot, const EnergyPhase& ep, double& diag_out) {
                const auto diff = detail::energy_diffusion(mesh, ep, p);
                for (std::size_t axis = 0; axis < 3; ++axis) {
                    for (int sign : {-1, 1}) {
                        if (!mesh.inside(c, axis, sign)) {
                            const double G = diff.face[2 * axis + (sign > 0)];
                            if (G != 0.) diag_out += G;
                        }
                    }
                }
                if (diff.inlet.neighbor > 0.) {
                    diag_out += diff.inlet.neighbor;
                    const std::size_t nb = diff.inlet.neighbor_cell;
                    if (nb + sx == p) lv.xm[slot][p] -= diff.inlet.neighbor;
                    else if (nb == p + sx) lv.xp[slot][p] -= diff.inlet.neighbor;
                    else if (nb + sy == p) lv.ym[slot][p] -= diff.inlet.neighbor;
                    else if (nb == p + sy) lv.yp[slot][p] -= diff.inlet.neighbor;
                    else if (nb + 1 == p) lv.zm[slot][p] -= diff.inlet.neighbor;
                    else if (nb == p + 1) lv.zp[slot][p] -= diff.inlet.neighbor;
                }
            };

            auto fill_fluid_adv = [&](std::size_t p, std::size_t i, std::size_t j, std::size_t k,
                                      std::size_t fy_row, std::size_t fz_row,
                                      int side_idx, int slot, double& diag_out) -> bool {
                const auto& side = *sides[side_idx];
                const double cp_p = cell_cp(side_idx, p);
                auto& flux = (side_idx == 0) ? loc.fa : loc.fb;
                // X faces
                for (std::size_t sf = 0; sf < 2; ++sf) {
                    const double mass = side.mass[0][p + sf * sx];
                    if (mass == 0.) continue;
                    const std::size_t pos = i + sf;
                    if (pos > 0 && pos < nx) {
                        const bool from_p = (sf == 1) ? (mass >= 0.) : (mass < 0.);
                        const std::size_t up_cell = from_p ? p : ((sf == 0) ? p - sx : p + sx);
                        const double m_cp = mass * (from_p ? cp_p : cell_cp(side_idx, up_cell));
                        if (!std::isfinite(m_cp)) return false;
                        flux[0] += std::abs(m_cp);
                        const double val = (sf == 1 ? 1. : -1.) * m_cp;
                        if (from_p) diag_out += val;
                        else (sf == 0 ? lv.xm[slot][p] : lv.xp[slot][p]) += val;
                    } else {
                        const double outward = (pos == 0 ? -1. : 1.) * mass;
                        if (outward > 0.) {
                            const double val = outward * cp_p;
                            if (!std::isfinite(val)) return false;
                            diag_out += val;
                        }
                    }
                }
                // Y faces
                for (std::size_t sf = 0; sf < 2; ++sf) {
                    const double mass = side.mass[1][fy_row + sf * nz + k];
                    if (mass == 0.) continue;
                    const std::size_t pos = j + sf;
                    if (pos > 0 && pos < ny) {
                        const bool from_p = (sf == 1) ? (mass >= 0.) : (mass < 0.);
                        const std::size_t up_cell = from_p ? p : ((sf == 0) ? p - sy : p + sy);
                        const double m_cp = mass * (from_p ? cp_p : cell_cp(side_idx, up_cell));
                        if (!std::isfinite(m_cp)) return false;
                        flux[1] += std::abs(m_cp);
                        const double val = (sf == 1 ? 1. : -1.) * m_cp;
                        if (from_p) diag_out += val;
                        else (sf == 0 ? lv.ym[slot][p] : lv.yp[slot][p]) += val;
                    } else {
                        const double outward = (pos == 0 ? -1. : 1.) * mass;
                        if (outward > 0.) {
                            const double val = outward * cp_p;
                            if (!std::isfinite(val)) return false;
                            diag_out += val;
                        }
                    }
                }
                // Z faces
                for (std::size_t sf = 0; sf < 2; ++sf) {
                    const double mass = side.mass[2][fz_row + k + sf];
                    if (mass == 0.) continue;
                    const std::size_t pos = k + sf;
                    if (pos > 0 && pos < nz) {
                        const bool from_p = (sf == 1) ? (mass >= 0.) : (mass < 0.);
                        const std::size_t up_cell = from_p ? p : ((sf == 0) ? p - 1 : p + 1);
                        const double m_cp = mass * (from_p ? cp_p : cell_cp(side_idx, up_cell));
                        if (!std::isfinite(m_cp)) return false;
                        flux[2] += std::abs(m_cp);
                        const double val = (sf == 1 ? 1. : -1.) * m_cp;
                        if (from_p) diag_out += val;
                        else (sf == 0 ? lv.zm[slot][p] : lv.zp[slot][p]) += val;
                    } else {
                        const double outward = (pos == 0 ? -1. : 1.) * mass;
                        if (outward > 0.) {
                            const double val = outward * cp_p;
                            if (!std::isfinite(val)) return false;
                            diag_out += val;
                        }
                    }
                }
                return true;
            };

            for (std::size_t i = i_lo; i < i_hi && loc.ok; ++i) {
                const double dxi = dx[i];
                const double hdxi = 0.5 * dxi;
                const double hdxm = (i > 0) ? 0.5 * dx[i - 1] : 0.;
                const double hdxp = (i + 1 < nx) ? 0.5 * dx[i + 1] : 0.;
                const bool has_xm = i > 0, has_xp = i + 1 < nx;
                const bool bnd_x = !has_xm || !has_xp;
                for (std::size_t j = 0; j < ny && loc.ok; ++j) {
                    const double dyj = dy[j];
                    const double hdyj = 0.5 * dyj;
                    const double hdym = (j > 0) ? 0.5 * dy[j - 1] : 0.;
                    const double hdyp = (j + 1 < ny) ? 0.5 * dy[j + 1] : 0.;
                    const bool has_ym = j > 0, has_yp = j + 1 < ny;
                    const bool bnd_xy = bnd_x || !has_ym || !has_yp;
                    const double area_z = dxi * dyj;
                    const std::size_t row_base = (i * ny + j) * nz;
                    const std::size_t fy_row = (i * (ny + 1) + j) * nz;
                    const std::size_t fz_row = (i * ny + j) * (nz + 1);
                    for (std::size_t k = 0; k < nz; ++k) {
                        const std::size_t p = row_base + k;
                        const double dzk = dz[k];
                        const double hdzk = 0.5 * dzk;
                        const double area_x = dyj * dzk;
                        const double area_y = dxi * dzk;
                        const double vol = dxi * area_x;
                        const bool has_zm = k > 0, has_zp = k + 1 < nz;
                        const bool on_bnd = bnd_xy || !has_zm || !has_zp;
                        const double ha = side_a.hv[p] * vol;
                        const double hb = side_b.hv[p] * vol;
                        lv.ha[p] = ha;
                        if (solve_b) lv.hb[p] = hb;

                        auto fill_interior_diff = [&](const double* kf, int slot, double& diag_out) noexcept {
                            const double kp = kf[p];
                            double d = 0.;
                            if (has_xm) { const double G = detail::diffusion_conductance(kp, kf[p - sx], hdxi, hdxm) * area_x; if (G != 0.) { d += G; lv.xm[slot][p] -= G; } }
                            if (has_xp) { const double G = detail::diffusion_conductance(kp, kf[p + sx], hdxi, hdxp) * area_x; if (G != 0.) { d += G; lv.xp[slot][p] -= G; } }
                            if (has_ym) { const double G = detail::diffusion_conductance(kp, kf[p - sy], hdyj, hdym) * area_y; if (G != 0.) { d += G; lv.ym[slot][p] -= G; } }
                            if (has_yp) { const double G = detail::diffusion_conductance(kp, kf[p + sy], hdyj, hdyp) * area_y; if (G != 0.) { d += G; lv.yp[slot][p] -= G; } }
                            if (has_zm) { const double G = detail::diffusion_conductance(kp, kf[p - 1], hdzk, 0.5 * dz[k - 1]) * area_z; if (G != 0.) { d += G; lv.zm[slot][p] -= G; } }
                            if (has_zp) { const double G = detail::diffusion_conductance(kp, kf[p + 1], hdzk, 0.5 * dz[k + 1]) * area_z; if (G != 0.) { d += G; lv.zp[slot][p] -= G; } }
                            diag_out += d;
                        };

                        double da = ha;
                        fill_interior_diff(ka, 0, da);
                        if (has_inlet_a && on_bnd) fill_inlet_diff(p, {i, j, k}, 0, epa, da);
                        if (!fill_fluid_adv(p, i, j, k, fy_row, fz_row, 0, 0, da)) { loc.ok = 0; break; }
                        if (!(da > 0.)) { loc.ok = 0; break; }
                        lv.d0[p] = da;

                        double db = 0.;
                        if (solve_b) {
                            db = hb;
                            fill_interior_diff(kb, 1, db);
                            if (has_inlet_b && on_bnd) fill_inlet_diff(p, {i, j, k}, 1, epb, db);
                            if (!fill_fluid_adv(p, i, j, k, fy_row, fz_row, 1, 1, db)) { loc.ok = 0; break; }
                            if (!(db > 0.)) { loc.ok = 0; break; }
                            lv.d1[p] = db;
                        }

                        double ds = ha + hb;
                        fill_interior_diff(ksp, solid_slot, ds);
                        if (!(ds > 0.)) { loc.ok = 0; break; }
                        lv.d2[p] = ds;

                        for (double dval : {da, solve_b ? db : da, ds}) {
                            loc.d_max = std::max(loc.d_max, dval);
                            const double sc = 1. / dval;
                            loc.s_min = std::min(loc.s_min, sc);
                            loc.s_max = std::max(loc.s_max, sc);
                        }
                    }
                }
            }
            return loc;
        },
        [](const ScaleBounds& a, const ScaleBounds& b) {
            return ScaleBounds{
                std::min(a.s_min, b.s_min),
                std::max(a.s_max, b.s_max),
                std::max(a.d_max, b.d_max),
                {a.fa[0] + b.fa[0], a.fa[1] + b.fa[1], a.fa[2] + b.fa[2]},
                {a.fb[0] + b.fb[0], a.fb[1] + b.fb[1], a.fb[2] + b.fb[2]},
                a.ok && b.ok ? 1 : 0};
        });

    if (!bounds.ok) return false;
    row_scale_min = std::isfinite(bounds.s_min) ? bounds.s_min : 1.;
    row_scale_max = bounds.s_max > 0. ? bounds.s_max : 1.;
    max_diag_out = bounds.d_max;
    flux_a = bounds.fa;
    flux_b = bounds.fb;
    return true;
}

bool BlockThermalGmg::coarsen_level(Level& fine, Level& coarse, ThreadPool& pool) {
    const int P = fine.phases;
    // Measure per-phase directional coupling so a heavy phase (e.g. sCO2 or Water
    // with 200-2000x larger mdot*cp) cannot drown out the lighter phase's flow axis
    // and force 1D-only coarsening ({2,1,1}) with huge coarse grids.
    struct Means {
        std::array<double, 3> sx{}, sy{}, sz{};
        std::size_t cx = 0, cy = 0, cz = 0;
    };
    auto scan_means = [&](std::size_t i_lo, std::size_t i_hi) {
        Means loc;
        for (std::size_t i = i_lo; i < i_hi; ++i) {
            for (std::size_t j = 0; j < fine.ny; ++j) {
                const std::size_t base = (i * fine.ny + j) * fine.sy;
                for (std::size_t k = 0; k < fine.nz; ++k) {
                    const std::size_t p = base + k;
                    if (i + 1 < fine.nx) {
                        for (int s = 0; s < P; ++s)
                            loc.sx[static_cast<std::size_t>(s)] += std::abs(fine.xp[s][p]) + std::abs(fine.xm[s][p + fine.sx]);
                        ++loc.cx;
                    }
                    if (j + 1 < fine.ny) {
                        for (int s = 0; s < P; ++s)
                            loc.sy[static_cast<std::size_t>(s)] += std::abs(fine.yp[s][p]) + std::abs(fine.ym[s][p + fine.sy]);
                        ++loc.cy;
                    }
                    if (k + 1 < fine.nz) {
                        for (int s = 0; s < P; ++s)
                            loc.sz[static_cast<std::size_t>(s)] += std::abs(fine.zp[s][p]) + std::abs(fine.zm[s][p + 1]);
                        ++loc.cz;
                    }
                }
            }
        }
        return loc;
    };
    const Means m = (pool.thread_count() > 1 && fine.n >= 16384)
        ? pool.parallel_reduce(0, fine.nx, 4, Means{}, scan_means,
            [](const Means& a, const Means& b) {
                Means out;
                for (std::size_t s = 0; s < 3; ++s) {
                    out.sx[s] = a.sx[s] + b.sx[s];
                    out.sy[s] = a.sy[s] + b.sy[s];
                    out.sz[s] = a.sz[s] + b.sz[s];
                }
                out.cx = a.cx + b.cx; out.cy = a.cy + b.cy; out.cz = a.cz + b.cz;
                return out;
            })
        : scan_means(0, fine.nx);

    double mx = 0., my = 0., mz = 0.;
    for (int s = 0; s < P; ++s) {
        const std::size_t idx = static_cast<std::size_t>(s);
        const double ax = (fine.nx >= 2 && m.cx > 0) ? m.sx[idx] / static_cast<double>(m.cx) : 0.;
        const double ay = (fine.ny >= 2 && m.cy > 0) ? m.sy[idx] / static_cast<double>(m.cy) : 0.;
        const double az = (fine.nz >= 2 && m.cz > 0) ? m.sz[idx] / static_cast<double>(m.cz) : 0.;
        const double smax = std::max({ax, ay, az});
        if (smax > 0.) {
            mx = std::max(mx, ax / smax);
            my = std::max(my, ay / smax);
            mz = std::max(mz, az / smax);
        }
    }
    const double mmax = std::max({mx, my, mz});
    if (!(mmax > 0.)) return false;

    std::array<std::size_t, 3> cf{
        (fine.nx >= 2 && mx >= 0.12 * mmax) ? 2U : 1U,
        (fine.ny >= 2 && my >= 0.12 * mmax) ? 2U : 1U,
        (fine.nz >= 2 && mz >= 0.12 * mmax) ? 2U : 1U
    };
    if (cf[0] == 1 && cf[1] == 1 && cf[2] == 1) {
        if (mx >= my && mx >= mz && fine.nx >= 2) cf[0] = 2;
        else if (my >= mz && fine.ny >= 2) cf[1] = 2;
        else if (fine.nz >= 2) cf[2] = 2;
        else return false;
    }
    fine.coarsen = cf;

    const std::size_t cnx = (fine.nx + cf[0] - 1) / cf[0];
    const std::size_t cny = (fine.ny + cf[1] - 1) / cf[1];
    const std::size_t cnz = (fine.nz + cf[2] - 1) / cf[2];
    const std::size_t cn = cnx * cny * cnz;

    coarse.nx = cnx; coarse.ny = cny; coarse.nz = cnz;
    coarse.n = cn; coarse.sx = cny * cnz; coarse.sy = cnz;
    coarse.phases = P;
    coarse.d0.assign(cn, 0.);
    coarse.d1.assign(P == 3 ? cn : 0, 0.);
    coarse.d2.assign(cn, 0.);
    coarse.ha.assign(cn, 0.);
    coarse.hb.assign(P == 3 ? cn : 0, 0.);
    for (int s = 0; s < P; ++s) {
        coarse.xm[s].assign(cn, 0.); coarse.xp[s].assign(cn, 0.);
        coarse.ym[s].assign(cn, 0.); coarse.yp[s].assign(cn, 0.);
        coarse.zm[s].assign(cn, 0.); coarse.zp[s].assign(cn, 0.);
    }

    const int solid_slot = P == 3 ? 2 : 1;
    auto run_coarsen = [&](std::size_t I_lo, std::size_t I_hi) {
        for (std::size_t I = I_lo; I < I_hi; ++I) {
            const std::size_t i0 = I * cf[0], i1 = std::min(i0 + cf[0], fine.nx);
            for (std::size_t J = 0; J < cny; ++J) {
                const std::size_t j0 = J * cf[1], j1 = std::min(j0 + cf[1], fine.ny);
                const std::size_t c_base = (I * cny + J) * cnz;
                for (std::size_t K = 0; K < cnz; ++K) {
                    const std::size_t k0 = K * cf[2], k1 = std::min(k0 + cf[2], fine.nz);
                    const std::size_t C = c_base + K;

                    double d_acc[3]{0., 0., 0.};
                    double ha_acc = 0., hb_acc = 0.;
                    double cxm[3]{0., 0., 0.}, cxp[3]{0., 0., 0.};
                    double cym[3]{0., 0., 0.}, cyp[3]{0., 0., 0.};
                    double czm[3]{0., 0., 0.}, czp[3]{0., 0., 0.};

                    for (std::size_t i = i0; i < i1; ++i) {
                        for (std::size_t j = j0; j < j1; ++j) {
                            const std::size_t f_base = (i * fine.ny + j) * fine.sy;
                            for (std::size_t k = k0; k < k1; ++k) {
                                const std::size_t p = f_base + k;
                                d_acc[0] += fine.d0[p];
                                if (P == 3) d_acc[1] += fine.d1[p];
                                d_acc[solid_slot] += fine.d2[p];
                                ha_acc += fine.ha[p];
                                if (P == 3) hb_acc += fine.hb[p];

                                for (int s = 0; s < P; ++s) {
                                    if (i > i0) d_acc[s] += fine.xm[s][p];
                                    else if (I > 0) cxm[s] += fine.xm[s][p];
                                    if (i + 1 < i1) d_acc[s] += fine.xp[s][p];
                                    else if (I + 1 < cnx) cxp[s] += fine.xp[s][p];

                                    if (j > j0) d_acc[s] += fine.ym[s][p];
                                    else if (J > 0) cym[s] += fine.ym[s][p];
                                    if (j + 1 < j1) d_acc[s] += fine.yp[s][p];
                                    else if (J + 1 < cny) cyp[s] += fine.yp[s][p];

                                    if (k > k0) d_acc[s] += fine.zm[s][p];
                                    else if (K > 0) czm[s] += fine.zm[s][p];
                                    if (k + 1 < k1) d_acc[s] += fine.zp[s][p];
                                    else if (K + 1 < cnz) czp[s] += fine.zp[s][p];
                                }
                            }
                        }
                    }

                    coarse.d0[C] = d_acc[0];
                    if (P == 3) coarse.d1[C] = d_acc[1];
                    coarse.d2[C] = d_acc[solid_slot];
                    coarse.ha[C] = ha_acc;
                    if (P == 3) coarse.hb[C] = hb_acc;
                    for (int s = 0; s < P; ++s) {
                        coarse.xm[s][C] = cxm[s]; coarse.xp[s][C] = cxp[s];
                        coarse.ym[s][C] = cym[s]; coarse.yp[s][C] = cyp[s];
                        coarse.zm[s][C] = czm[s]; coarse.zp[s][C] = czp[s];
                    }
                }
            }
        }
    };
    if (pool.thread_count() > 1 && fine.n >= 16384) pool.parallel_for(0, cnx, 2, run_coarsen);
    else run_coarsen(0, cnx);
    return true;
}

void BlockThermalGmg::smooth_point_rb(const Level& lv, const std::vector<double>& rhs,
                            std::vector<double>& x, int color, bool zero_x_first,
                            ThreadPool& pool) {
    const int P = lv.phases;
    const std::size_t nx = lv.nx, ny = lv.ny, nz = lv.nz, sx = lv.sx, sy = lv.sy;
    const std::size_t bsz = static_cast<std::size_t>(P * P);
    const double* bp = rhs.data();
    const double* inv = lv.inv_blk.data();
    double* xp = x.data();

    if (zero_x_first) {
        auto run_zero = [&](std::size_t i_lo, std::size_t i_hi) {
            for (std::size_t i = i_lo; i < i_hi; ++i) {
                for (std::size_t j = 0; j < ny; ++j) {
                    const std::size_t base = (i * ny + j) * sy;
                    const std::size_t k_start = ((i + j) & 1U) == static_cast<std::size_t>(color) ? 0U : 1U;
                    if (P == 3) {
                        for (std::size_t k = k_start; k < nz; k += 2) {
                            const std::size_t p = base + k;
                            const std::size_t o = p * 3;
                            const double* im = inv + p * 9;
                            const double r0 = bp[o + 0], r1 = bp[o + 1], r2 = bp[o + 2];
                            xp[o + 0] = im[0] * r0 + im[1] * r1 + im[2] * r2;
                            xp[o + 1] = im[3] * r0 + im[4] * r1 + im[5] * r2;
                            xp[o + 2] = im[6] * r0 + im[7] * r1 + im[8] * r2;
                        }
                    } else {
                        for (std::size_t k = k_start; k < nz; k += 2) {
                            const std::size_t p = base + k;
                            const std::size_t o = p * 2;
                            const double* im = inv + p * 4;
                            const double r0 = bp[o + 0], r1 = bp[o + 1];
                            xp[o + 0] = im[0] * r0 + im[1] * r1;
                            xp[o + 1] = im[2] * r0 + im[3] * r1;
                        }
                    }
                }
            }
        };
        if (pool.thread_count() > 1 && lv.n >= 2048U) pool.parallel_for(0, nx, 2, run_zero);
        else run_zero(0, nx);
        return;
    }

    const double* xm0 = lv.xm[0].data(), *xp0 = lv.xp[0].data();
    const double* ym0 = lv.ym[0].data(), *yp0 = lv.yp[0].data();
    const double* zm0 = lv.zm[0].data(), *zp0 = lv.zp[0].data();
    const double* xm1 = lv.xm[1].data(), *xp1 = lv.xp[1].data();
    const double* ym1 = lv.ym[1].data(), *yp1 = lv.yp[1].data();
    const double* zm1 = lv.zm[1].data(), *zp1 = lv.zp[1].data();
    const double* xm2 = (P == 3) ? lv.xm[2].data() : nullptr;
    const double* xp2 = (P == 3) ? lv.xp[2].data() : nullptr;
    const double* ym2 = (P == 3) ? lv.ym[2].data() : nullptr;
    const double* yp2 = (P == 3) ? lv.yp[2].data() : nullptr;
    const double* zm2 = (P == 3) ? lv.zm[2].data() : nullptr;
    const double* zp2 = (P == 3) ? lv.zp[2].data() : nullptr;

    auto run_range = [&](std::size_t i_lo, std::size_t i_hi) {
        const std::size_t sx3 = sx * 3, sy3 = sy * 3;
        for (std::size_t i = i_lo; i < i_hi; ++i) {
            const bool has_w = i > 0, has_e = i + 1 < nx;
            for (std::size_t j = 0; j < ny; ++j) {
                const bool has_s = j > 0, has_n = j + 1 < ny;
                const std::size_t base = (i * ny + j) * sy;
                const std::size_t k_start = ((i + j) & 1U) == static_cast<std::size_t>(color) ? 0U : 1U;
                if (P == 3 && has_w && has_e && has_s && has_n && nz >= 3) {
                    std::size_t k = k_start;
                    if (k == 0) {
                        const std::size_t p = base;
                        const std::size_t o = p * 3;
                        const double* im = inv + p * 9;
                        const double r0 = bp[o + 0] - xm0[p] * xp[o - sx3] - xp0[p] * xp[o + sx3]
                            - ym0[p] * xp[o - sy3] - yp0[p] * xp[o + sy3] - zp0[p] * xp[o + 3];
                        const double r1 = bp[o + 1] - xm1[p] * xp[o - sx3 + 1] - xp1[p] * xp[o + sx3 + 1]
                            - ym1[p] * xp[o - sy3 + 1] - yp1[p] * xp[o + sy3 + 1] - zp1[p] * xp[o + 4];
                        const double r2 = bp[o + 2] - xm2[p] * xp[o - sx3 + 2] - xp2[p] * xp[o + sx3 + 2]
                            - ym2[p] * xp[o - sy3 + 2] - yp2[p] * xp[o + sy3 + 2] - zp2[p] * xp[o + 5];
                        xp[o + 0] = im[0] * r0 + im[1] * r1 + im[2] * r2;
                        xp[o + 1] = im[3] * r0 + im[4] * r1 + im[5] * r2;
                        xp[o + 2] = im[6] * r0 + im[7] * r1 + im[8] * r2;
                        k = 2;
                    }
                    for (; k + 1 < nz; k += 2) {
                        const std::size_t p = base + k;
                        const std::size_t o = p * 3;
                        const double* im = inv + p * 9;
                        const double r0 = bp[o + 0] - xm0[p] * xp[o - sx3] - xp0[p] * xp[o + sx3]
                            - ym0[p] * xp[o - sy3] - yp0[p] * xp[o + sy3]
                            - zm0[p] * xp[o - 3] - zp0[p] * xp[o + 3];
                        const double r1 = bp[o + 1] - xm1[p] * xp[o - sx3 + 1] - xp1[p] * xp[o + sx3 + 1]
                            - ym1[p] * xp[o - sy3 + 1] - yp1[p] * xp[o + sy3 + 1]
                            - zm1[p] * xp[o - 2] - zp1[p] * xp[o + 4];
                        const double r2 = bp[o + 2] - xm2[p] * xp[o - sx3 + 2] - xp2[p] * xp[o + sx3 + 2]
                            - ym2[p] * xp[o - sy3 + 2] - yp2[p] * xp[o + sy3 + 2]
                            - zm2[p] * xp[o - 1] - zp2[p] * xp[o + 5];
                        xp[o + 0] = im[0] * r0 + im[1] * r1 + im[2] * r2;
                        xp[o + 1] = im[3] * r0 + im[4] * r1 + im[5] * r2;
                        xp[o + 2] = im[6] * r0 + im[7] * r1 + im[8] * r2;
                    }
                    if (k == nz - 1) {
                        const std::size_t p = base + k;
                        const std::size_t o = p * 3;
                        const double* im = inv + p * 9;
                        const double r0 = bp[o + 0] - xm0[p] * xp[o - sx3] - xp0[p] * xp[o + sx3]
                            - ym0[p] * xp[o - sy3] - yp0[p] * xp[o + sy3] - zm0[p] * xp[o - 3];
                        const double r1 = bp[o + 1] - xm1[p] * xp[o - sx3 + 1] - xp1[p] * xp[o + sx3 + 1]
                            - ym1[p] * xp[o - sy3 + 1] - yp1[p] * xp[o + sy3 + 1] - zm1[p] * xp[o - 2];
                        const double r2 = bp[o + 2] - xm2[p] * xp[o - sx3 + 2] - xp2[p] * xp[o + sx3 + 2]
                            - ym2[p] * xp[o - sy3 + 2] - yp2[p] * xp[o + sy3 + 2] - zm2[p] * xp[o - 1];
                        xp[o + 0] = im[0] * r0 + im[1] * r1 + im[2] * r2;
                        xp[o + 1] = im[3] * r0 + im[4] * r1 + im[5] * r2;
                        xp[o + 2] = im[6] * r0 + im[7] * r1 + im[8] * r2;
                    }
                    continue;
                }
                for (std::size_t k = k_start; k < nz; k += 2) {
                    const std::size_t p = base + k;
                    const std::size_t o = p * static_cast<std::size_t>(P);
                    const double* im = inv + p * bsz;
                    if (P == 3) {
                        double r0 = bp[o + 0], r1 = bp[o + 1], r2 = bp[o + 2];
                        if (has_w) { const std::size_t q = o - sx3; r0 -= xm0[p] * xp[q]; r1 -= xm1[p] * xp[q + 1]; r2 -= xm2[p] * xp[q + 2]; }
                        if (has_e) { const std::size_t q = o + sx3; r0 -= xp0[p] * xp[q]; r1 -= xp1[p] * xp[q + 1]; r2 -= xp2[p] * xp[q + 2]; }
                        if (has_s) { const std::size_t q = o - sy3; r0 -= ym0[p] * xp[q]; r1 -= ym1[p] * xp[q + 1]; r2 -= ym2[p] * xp[q + 2]; }
                        if (has_n) { const std::size_t q = o + sy3; r0 -= yp0[p] * xp[q]; r1 -= yp1[p] * xp[q + 1]; r2 -= yp2[p] * xp[q + 2]; }
                        if (k > 0) { const std::size_t q = o - 3; r0 -= zm0[p] * xp[q]; r1 -= zm1[p] * xp[q + 1]; r2 -= zm2[p] * xp[q + 2]; }
                        if (k + 1 < nz) { const std::size_t q = o + 3; r0 -= zp0[p] * xp[q]; r1 -= zp1[p] * xp[q + 1]; r2 -= zp2[p] * xp[q + 2]; }
                        xp[o + 0] = im[0] * r0 + im[1] * r1 + im[2] * r2;
                        xp[o + 1] = im[3] * r0 + im[4] * r1 + im[5] * r2;
                        xp[o + 2] = im[6] * r0 + im[7] * r1 + im[8] * r2;
                    } else {
                        double r0 = bp[o + 0], r1 = bp[o + 1];
                        if (has_w) { const std::size_t q = (p - sx) * 2; r0 -= xm0[p] * xp[q]; r1 -= xm1[p] * xp[q + 1]; }
                        if (has_e) { const std::size_t q = (p + sx) * 2; r0 -= xp0[p] * xp[q]; r1 -= xp1[p] * xp[q + 1]; }
                        if (has_s) { const std::size_t q = (p - sy) * 2; r0 -= ym0[p] * xp[q]; r1 -= ym1[p] * xp[q + 1]; }
                        if (has_n) { const std::size_t q = (p + sy) * 2; r0 -= yp0[p] * xp[q]; r1 -= yp1[p] * xp[q + 1]; }
                        if (k > 0) { const std::size_t q = (p - 1) * 2; r0 -= zm0[p] * xp[q]; r1 -= zm1[p] * xp[q + 1]; }
                        if (k + 1 < nz) { const std::size_t q = (p + 1) * 2; r0 -= zp0[p] * xp[q]; r1 -= zp1[p] * xp[q + 1]; }
                        xp[o + 0] = im[0] * r0 + im[1] * r1;
                        xp[o + 1] = im[2] * r0 + im[3] * r1;
                    }
                }
            }
        }
    };
    if (pool.thread_count() > 1 && lv.n >= 2048U) pool.parallel_for(0, nx, 2, run_range);
    else run_range(0, nx);
}

void BlockThermalGmg::compute_coarse_residual(const Level& lv, const std::vector<double>& rhs,
                                    const std::vector<double>& x, std::vector<double>& res_out,
                                    ThreadPool& pool) {
    const int P = lv.phases;
    const std::size_t nx = lv.nx, ny = lv.ny, nz = lv.nz, sx = lv.sx, sy = lv.sy;
    const double* xp = x.data();
    const double* bp = rhs.data();
    double* rp = res_out.data();

    auto run = [&](std::size_t i_lo, std::size_t i_hi) {
        for (std::size_t i = i_lo; i < i_hi; ++i) {
            const bool has_w = i > 0, has_e = i + 1 < nx;
            for (std::size_t j = 0; j < ny; ++j) {
                const bool has_s = j > 0, has_n = j + 1 < ny;
                const std::size_t f_base = (i * ny + j) * sy;
                for (std::size_t k = 0; k < nz; ++k) {
                    const std::size_t p = f_base + k;
                    const std::size_t o = p * static_cast<std::size_t>(P);
                    double ax[3];
                    if (P == 3) {
                        ax[0] = lv.d0[p] * xp[o + 0] - lv.ha[p] * xp[o + 2];
                        ax[1] = lv.d1[p] * xp[o + 1] - lv.hb[p] * xp[o + 2];
                        ax[2] = -lv.ha[p] * xp[o + 0] - lv.hb[p] * xp[o + 1] + lv.d2[p] * xp[o + 2];
                    } else {
                        ax[0] = lv.d0[p] * xp[o + 0] - lv.ha[p] * xp[o + 1];
                        ax[1] = -lv.ha[p] * xp[o + 0] + lv.d2[p] * xp[o + 1];
                    }
                    for (int s = 0; s < P; ++s) {
                        double v = ax[s];
                        if (has_w) v += lv.xm[s][p] * xp[(p - sx) * static_cast<std::size_t>(P) + static_cast<std::size_t>(s)];
                        if (has_e) v += lv.xp[s][p] * xp[(p + sx) * static_cast<std::size_t>(P) + static_cast<std::size_t>(s)];
                        if (has_s) v += lv.ym[s][p] * xp[(p - sy) * static_cast<std::size_t>(P) + static_cast<std::size_t>(s)];
                        if (has_n) v += lv.yp[s][p] * xp[(p + sy) * static_cast<std::size_t>(P) + static_cast<std::size_t>(s)];
                        if (k > 0) v += lv.zm[s][p] * xp[(p - 1) * static_cast<std::size_t>(P) + static_cast<std::size_t>(s)];
                        if (k + 1 < nz) v += lv.zp[s][p] * xp[(p + 1) * static_cast<std::size_t>(P) + static_cast<std::size_t>(s)];
                        rp[o + static_cast<std::size_t>(s)] = bp[o + static_cast<std::size_t>(s)] - v;
                    }
                }
            }
        }
    };
    if (pool.thread_count() > 1 && lv.n >= 2048U) pool.parallel_for(0, nx, 2, run);
    else run(0, nx);
}

void BlockThermalGmg::v_cycle(std::size_t idx, const std::vector<double>& rhs, std::vector<double>& x,
             ThreadPool& pool) {
    TPMSHX_TIMER(thermal_cycle);
    auto& lv = coarse_levels_[idx];
    const int P = lv.phases;
    if (idx + 1 == coarse_levels_.size()) {
        const int cdof = static_cast<int>(lv.n) * P;
        std::copy_n(rhs.data(), cdof, coarse_rhs_.data());
        coarse_sol_.noalias() = coarse_lu_.solve(coarse_rhs_);
        std::copy_n(coarse_sol_.data(), cdof, x.data());
        return;
    }

    smooth_point_rb(lv, rhs, x, 0, true, pool);
    smooth_point_rb(lv, rhs, x, 1, false, pool);
    smooth_point_rb(lv, rhs, x, 0, false, pool);
    smooth_point_rb(lv, rhs, x, 1, false, pool);

    auto& coarse = coarse_levels_[idx + 1];
    const auto cf = lv.coarsen;
    const std::size_t nx = lv.nx, ny = lv.ny, nz = lv.nz, sx = lv.sx, sy = lv.sy;
    const double* xp = x.data();
    const double* bp = rhs.data();
    double* c_rhs = coarse.rhs.data();
    const int solid_slot = P == 3 ? 2 : 1;

    // After sweeping color 1, all color-1 cells have identically zero residual.
    auto run_restrict = [&](std::size_t I_lo, std::size_t I_hi) {
        for (std::size_t I = I_lo; I < I_hi; ++I) {
            const std::size_t i0 = I * cf[0], i1 = std::min(i0 + cf[0], nx);
            for (std::size_t J = 0; J < coarse.ny; ++J) {
                const std::size_t j0 = J * cf[1], j1 = std::min(j0 + cf[1], ny);
                const std::size_t c_base = (I * coarse.ny + J) * coarse.nz;
                for (std::size_t K = 0; K < coarse.nz; ++K) {
                    const std::size_t C = c_base + K;
                    const std::size_t k0 = K * cf[2], k1 = std::min(k0 + cf[2], nz);
                    double r_acc[3]{0., 0., 0.};
                    for (std::size_t i = i0; i < i1; ++i) {
                        const bool has_w = i > 0, has_e = i + 1 < nx;
                        for (std::size_t j = j0; j < j1; ++j) {
                            const bool has_s = j > 0, has_n = j + 1 < ny;
                            const std::size_t f_base = (i * ny + j) * sy;
                            std::size_t k = k0;
                            if (((i + j + k) & 1U) != 0U) ++k;
                            for (; k < k1; k += 2) {
                                const std::size_t p = f_base + k;
                                const std::size_t o = p * static_cast<std::size_t>(P);
                                double ax[3];
                                if (P == 3) {
                                    ax[0] = lv.d0[p] * xp[o + 0] - lv.ha[p] * xp[o + 2];
                                    ax[1] = lv.d1[p] * xp[o + 1] - lv.hb[p] * xp[o + 2];
                                    ax[2] = -lv.ha[p] * xp[o + 0] - lv.hb[p] * xp[o + 1] + lv.d2[p] * xp[o + 2];
                                } else {
                                    ax[0] = lv.d0[p] * xp[o + 0] - lv.ha[p] * xp[o + 1];
                                    ax[1] = -lv.ha[p] * xp[o + 0] + lv.d2[p] * xp[o + 1];
                                }
                                for (int s = 0; s < P; ++s) {
                                    double v = ax[s];
                                    if (has_w) v += lv.xm[s][p] * xp[(p - sx) * static_cast<std::size_t>(P) + static_cast<std::size_t>(s)];
                                    if (has_e) v += lv.xp[s][p] * xp[(p + sx) * static_cast<std::size_t>(P) + static_cast<std::size_t>(s)];
                                    if (has_s) v += lv.ym[s][p] * xp[(p - sy) * static_cast<std::size_t>(P) + static_cast<std::size_t>(s)];
                                    if (has_n) v += lv.yp[s][p] * xp[(p + sy) * static_cast<std::size_t>(P) + static_cast<std::size_t>(s)];
                                    if (k > 0) v += lv.zm[s][p] * xp[(p - 1) * static_cast<std::size_t>(P) + static_cast<std::size_t>(s)];
                                    if (k + 1 < nz) v += lv.zp[s][p] * xp[(p + 1) * static_cast<std::size_t>(P) + static_cast<std::size_t>(s)];
                                    r_acc[s] += bp[o + static_cast<std::size_t>(s)] - v;
                                }
                            }
                        }
                    }
                    const std::size_t co = C * static_cast<std::size_t>(P);
                    c_rhs[co + 0] = r_acc[0];
                    if (P == 3) c_rhs[co + 1] = r_acc[1];
                    c_rhs[co + static_cast<std::size_t>(solid_slot)] = r_acc[solid_slot];
                }
            }
        }
    };
    if (pool.thread_count() > 1 && lv.n >= 2048U) pool.parallel_for(0, coarse.nx, 2, run_restrict);
    else run_restrict(0, coarse.nx);

    v_cycle(idx + 1, coarse.rhs, coarse.x, pool);

    const double* ec = coarse.x.data();
    double* x_out = x.data();
    auto run_prolong = [&](std::size_t I_lo, std::size_t I_hi) {
        for (std::size_t I = I_lo; I < I_hi; ++I) {
            const std::size_t i0 = I * cf[0], i1 = std::min(i0 + cf[0], nx);
            for (std::size_t J = 0; J < coarse.ny; ++J) {
                const std::size_t j0 = J * cf[1], j1 = std::min(j0 + cf[1], ny);
                const std::size_t c_base = (I * coarse.ny + J) * coarse.nz;
                for (std::size_t K = 0; K < coarse.nz; ++K) {
                    const std::size_t co = (c_base + K) * static_cast<std::size_t>(P);
                    const double e0 = ec[co + 0];
                    const double e1 = ec[co + 1];
                    const double e2 = (P == 3) ? ec[co + 2] : 0.;
                    const std::size_t k0 = K * cf[2], k1 = std::min(k0 + cf[2], nz);
                    for (std::size_t i = i0; i < i1; ++i) {
                        for (std::size_t j = j0; j < j1; ++j) {
                            const std::size_t f_base = (i * ny + j) * sy;
                            for (std::size_t k = k0; k < k1; ++k) {
                                const std::size_t o = (f_base + k) * static_cast<std::size_t>(P);
                                x_out[o + 0] += e0;
                                x_out[o + 1] += e1;
                                if (P == 3) x_out[o + 2] += e2;
                            }
                        }
                    }
                }
            }
        }
    };
    if (pool.thread_count() > 1 && lv.n >= 2048U) pool.parallel_for(0, coarse.nx, 2, run_prolong);
    else run_prolong(0, coarse.nx);

    smooth_point_rb(lv, rhs, x, 1, false, pool);
    smooth_point_rb(lv, rhs, x, 0, false, pool);
    smooth_point_rb(lv, rhs, x, 1, false, pool);
    smooth_point_rb(lv, rhs, x, 0, false, pool);
}

}  // namespace tpmshx::model_h_coupled
