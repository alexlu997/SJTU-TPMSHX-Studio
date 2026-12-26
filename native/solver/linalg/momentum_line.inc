// Include only from simd_kernels.cpp. Keep all AVX types inside the dispatched kernel.
// Each lane implements one interior FOU row from simple_3d.cpp.
struct Four {
    __m256d v;
    Four() = default;
    Four(double x) : v(_mm256_set1_pd(x)) {}
    Four(__m256d x) : v(x) {}
};
inline Four operator+(Four a, Four b) { return _mm256_add_pd(a.v, b.v); }
inline Four operator-(Four a, Four b) { return _mm256_sub_pd(a.v, b.v); }
inline Four operator*(Four a, Four b) { return _mm256_mul_pd(a.v, b.v); }
inline Four operator/(Four a, Four b) { return _mm256_div_pd(a.v, b.v); }
inline Four operator-(Four a) { return _mm256_xor_pd(a.v, _mm256_set1_pd(-0.)); }
inline Four fused(Four a, Four b, Four c) { return _mm256_fmadd_pd(a.v, b.v, c.v); }
inline Four positive_part(Four a) { return _mm256_max_pd(_mm256_setzero_pd(), a.v); }

template<int Step>
inline Four load_four(const double* p) {
    if constexpr (Step == 2) {
        const auto pairs = _mm256_shuffle_pd(_mm256_loadu_pd(p), _mm256_loadu_pd(p + 3), 0xA);
        return _mm256_permute4x64_pd(pairs, _MM_SHUFFLE(3, 1, 2, 0));
    }
    else return _mm256_loadu_pd(p);
}

template<int Axis, int Step>
int momentum_cells(const MomentumLine& line, int k, bool consistent, double alpha, int& finite,
                   double* numerator, double* denominator) noexcept {
    using Offset = std::ptrdiff_t;
    const Offset ny = line.ny, nz = line.nz;
    const Offset stride[3]{ny * nz, nz, 1};
    const Offset face[3][3]{{ny * nz, nz, 1}, {(ny + 1) * nz, nz, 1}, {ny * (nz + 1), nz + 1, 1}};
    const auto normal = stride[Axis];
    const double inv_alpha = 1. / alpha;
    if (k + 3 * Step + 1 >= nz) return k;
    while (k + 1 < nz) {
        // Reuse preceding lanes to keep the last vector inside the stencil.
        // Values in those lanes have no effect on the remaining rows.
        const int remaining = 1 + (static_cast<int>(nz) - 2 - k) / Step;
        const int skip = remaining < 4 ? 4 - remaining : 0;
        k -= skip * Step;
        auto cell = [&](const double* p, Offset d = 0) { return load_four<Step>(p + k + d); };
        auto vel = [&](int component, Offset offset = 0) -> Four {
            if constexpr (Step == 2) {
                // A worker on the adjacent plane can change the other lanes.
                if (component == Axis) {
                    const auto* p = line.velocity[component] + k + offset;
                    return _mm256_set_pd(p[6], p[4], p[2], p[0]);
                }
            }
            return cell(line.velocity[component], offset);
        };
        auto rho = [&](Offset d) { return cell(line.density, d); };
        auto mu = [&](Offset d) { return cell(line.effective, d); };
        auto width = [&](int d, int delta = 0) -> Four {
            return d == 2 ? cell(line.widths[d], delta) : Four(line.widths[d][delta]);
        };
        auto density_sum = [&](int d, Offset p) { return rho(p) + rho(p - stride[d]); };
        const Four dx = width(0), dy = width(1), dz = width(2);
        const Four area = Axis == 0 ? dy * dz : (Axis == 1 ? dx * dz : dx * dy);
        const Four wl = .5 * width(Axis, -1), wr = .5 * width(Axis);
        const Four center = vel(Axis);
        Four diff[3][2], flux[3][2], cross[3];
        for (int d = 0; d < 3; ++d) {
            if (d == Axis) {
                diff[d][0] = mu(-normal) * area / width(d, -1);
                diff[d][1] = mu(0) * area / width(d);
                for (int side = 0; side < 2; ++side) {
                    const int dir = side * 2 - 1;
                    const Four speed = vel(d, dir * face[d][d]);
                    const Four r = density_sum(d, dir * stride[d]);
                    if constexpr (Axis == 1)
                        flux[d][side] = fused(speed, r, center * density_sum(d, 0)) * (.25 * area);
                    else
                        flux[d][side] = ((.5 * center) * density_sum(d, 0) + (.5 * speed) * r) * (.5 * area);
                }
                continue;
            }
            const Four span = width(3 - d - Axis);
            const Offset a = face[d][Axis], b = face[d][d];
            const Four v0 = vel(d, -a), v1 = vel(d), v2 = vel(d, b - a), v3 = vel(d, b);
            cross[d] = .25 * (d > Axis ? (v0 + v1) + (v2 + v3) : (v0 + v2) + (v1 + v3));
            for (int side = 0; side < 2; ++side) {
                const int dir = side * 2 - 1;
                const Offset step = dir * stride[d];
                const Four dl = .5 * width(d), dr = .5 * width(d, dir);
                const Four l0 = mu(-normal), l1 = mu(step - normal), r0 = mu(0), r1 = mu(step);
                const Four left = l0 * l1 / fused(dr, l0, dl * l1);
                const Four right = r0 * r1 / fused(dl, r1, dr * r0);
                diff[d][side] = fused(wr, right, wl * left) * span;
                const Four vl = side ? v2 : v0, vr = side ? v3 : v1;
                const Four rl = density_sum(d, side * stride[d] - normal);
                const Four rr = density_sum(d, side * stride[d]);
                flux[d][side] = d == 1
                    ? .5 * fused(wr * vr, rr, (wl * vl) * rl) * span
                    : fused(wr, (.5 * vr) * rr, ((.5 * wl) * vl) * rl) * span;
            }
        }
        const Four low = cross[Axis == 0 ? 1 : 0], high = cross[Axis == 2 ? 1 : 2];
        const Four speed = _mm256_sqrt_pd(fused(high, high, fused(center, center, low * low)).v);
        auto mean = [&](const double* values) { return .5 * (cell(values, -normal) + cell(values)); };
        const Four permeability = Axis == 0 ? mean(line.permeability) : cell(line.permeability);
        const Four cf = Axis == 0 ? mean(line.forchheimer) : cell(line.forchheimer);
        const Four mean_width = .5 * (width(Axis, -1) + width(Axis));
        const Four volume = (Axis == 0 ? mean_width : dx) * (Axis == 1 ? mean_width : dy) * (Axis == 2 ? mean_width : dz);
        const Four linear = mean(line.viscosity) / permeability;
        const Four full = fused(mean(line.density) * cf, speed, linear);
        const Four drag = Four(_mm256_blendv_pd(full.v, linear.v,
                                _mm256_cmp_pd(speed.v, _mm256_set1_pd(1e-10), _CMP_LT_OQ))) * volume;
        const Four dw = diff[0][0], de = diff[0][1], ds = diff[1][0], dn = diff[1][1], db = diff[2][0], dt = diff[2][1];
        const Four fw = flux[0][0], fe = flux[0][1], fs = flux[1][0], fn = flux[1][1], fb = flux[2][0], ft = flux[2][1];
        const Four ex = (positive_part(fe) + de) + (dw + positive_part(-fw));
        Four base;
        if constexpr (Axis == 0)
            base = (ex + positive_part(fn) + ds + positive_part(-fs) + dn) + (dt + positive_part(ft) + db + positive_part(-fb));
        if constexpr (Axis == 1)
            base = (ex + positive_part(ft) + positive_part(-fb)) + (dn + positive_part(fn) + ds + positive_part(-fs) + dt + db);
        if constexpr (Axis == 2)
            base = ((ex + dn) + (positive_part(fn) + ds + positive_part(-fs) + dt)) + (positive_part(ft) + db + positive_part(-fb));
        const Four east = de + positive_part(-fe), west = dw + positive_part(fw);
        const Four north = dn + positive_part(-fn), south = ds + positive_part(fs);
        const auto* f = face[Axis];
        Four rhs;
        if constexpr (Axis == 1) {
            rhs = fused(south, vel(Axis, -f[1]), north * vel(Axis, f[1]));
            rhs = fused(east, vel(Axis, f[0]), rhs);
            rhs = fused(west, vel(Axis, -f[0]), rhs);
        } else {
            rhs = fused(west, vel(Axis, -f[0]), east * vel(Axis, f[0]));
            rhs = fused(north, vel(Axis, f[1]), rhs);
            rhs = fused(south, vel(Axis, -f[1]), rhs);
        }
        rhs = fused(dt + positive_part(-ft), vel(Axis, 1), rhs);
        rhs = fused(db + positive_part(fb), vel(Axis, -1), rhs);
        rhs = fused(cell(line.pressure, -normal) - cell(line.pressure), area, rhs);
        double first[4], second[4];
        if constexpr (Step == 2) {
            const Four comp = positive_part(((fw + fs) - ((fe + fn) + ft)) + fb);
            const Four ap = Axis == 0 ? (base + comp) + drag : base + (drag + comp);
            rhs = fused(ap, (center * (1. - alpha)) * inv_alpha, fused(comp, center, rhs));
            const Four den = consistent ? Four(_mm256_max_pd((.25 * ap).v, (ap * inv_alpha - base).v)) : ap;
            _mm256_storeu_pd(first, (rhs / (ap * inv_alpha)).v);
            _mm256_storeu_pd(second, (area / den).v);
            for (int lane = skip; lane < 4; ++lane) {
                line.velocity[Axis][k + lane * Step] = first[lane];
                line.correction[k + lane * Step] = second[lane];
                if (!std::isfinite(first[lane]) || !std::isfinite(second[lane])) finite = 0;
            }
        } else {
            _mm256_storeu_pd(first, ((base + drag) * center).v);
            _mm256_storeu_pd(second, rhs.v);
            for (int lane = skip; lane < 4; ++lane) {
                *numerator += std::abs(first[lane] - second[lane]);
                *denominator += .5 * (std::abs(first[lane]) + std::abs(second[lane]));
            }
        }
        k += 4 * Step;
    }
    return k;
}

template<int Axis>
int run_momentum_line(const MomentumLine& line, int k, bool consistent, double alpha, int& finite,
                      double* numerator, double* denominator) noexcept {
    if (numerator) return momentum_cells<Axis, 1>(line, k, false, 1., finite, numerator, denominator);
    return momentum_cells<Axis, 2>(line, k, consistent, alpha, finite, nullptr, nullptr);
}
