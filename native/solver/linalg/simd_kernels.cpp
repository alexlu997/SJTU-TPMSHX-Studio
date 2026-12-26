#include "linalg/simd_kernels.hpp"

#include <algorithm>
#include <cmath>
#include <cstdint>
#include <limits>

// Force the scalar path in tests on hosts that support AVX2.
#if defined(TPMSHX_FORCE_SCALAR)
#define TPMSHX_HAS_X86_AVX2_INTRIN 0
#elif defined(_MSC_VER) && (defined(_M_X64) || defined(_M_AMD64))
#include <immintrin.h>
#include <intrin.h>
#define TPMSHX_HAS_X86_AVX2_INTRIN 1
#elif (defined(__x86_64__) || defined(__amd64__)) && defined(__AVX2__) && defined(__FMA__)
#include <cpuid.h>
#include <immintrin.h>
#define TPMSHX_HAS_X86_AVX2_INTRIN 1
#else
#define TPMSHX_HAS_X86_AVX2_INTRIN 0
#endif

namespace tpmshx::simd {
namespace {

bool detect_avx2_fma() noexcept {
#if TPMSHX_HAS_X86_AVX2_INTRIN
#if defined(_MSC_VER)
    int info[4]{0, 0, 0, 0};
    __cpuid(info, 0);
    if (info[0] < 7) return false;
    __cpuid(info, 1);
    const bool osxsave = (info[2] & (1 << 27)) != 0;
    const bool avx = (info[2] & (1 << 28)) != 0;
    const bool fma = (info[2] & (1 << 12)) != 0;
    if (!osxsave || !avx || !fma) return false;
    const unsigned long long xcr0 = _xgetbv(0);
    if ((xcr0 & 0x6ULL) != 0x6ULL) return false;
    __cpuidex(info, 7, 0);
    return (info[1] & (1 << 5)) != 0;
#else
    unsigned int eax = 0, ebx = 0, ecx = 0, edx = 0;
    if (!__get_cpuid(1, &eax, &ebx, &ecx, &edx)) return false;
    const bool osxsave = (ecx & (1u << 27)) != 0;
    const bool avx = (ecx & (1u << 28)) != 0;
    const bool fma = (ecx & (1u << 12)) != 0;
    if (!osxsave || !avx || !fma) return false;
    unsigned int xcr0_lo = 0, xcr0_hi = 0;
    __asm__ __volatile__("xgetbv" : "=a"(xcr0_lo), "=d"(xcr0_hi) : "c"(0));
    if ((xcr0_lo & 0x6u) != 0x6u) return false;
    if (!__get_cpuid_count(7, 0, &eax, &ebx, &ecx, &edx)) return false;
    return (ebx & (1u << 5)) != 0;
#endif
#else
    return false;
#endif
}

#if TPMSHX_HAS_X86_AVX2_INTRIN
inline void add_lanes(double& sum, __m256d v) noexcept {
    double values[4];
    _mm256_storeu_pd(values, v);
    for (double value : values) sum += value;
}

inline double hsum256_pd(__m256d v) noexcept {
    const __m128d lo = _mm256_castpd256_pd128(v);
    const __m128d hi = _mm256_extractf128_pd(v, 1);
    const __m128d s = _mm_add_pd(lo, hi);
    const __m128d shuf = _mm_unpackhi_pd(s, s);
    return _mm_cvtsd_f64(_mm_add_sd(s, shuf));
}
#endif

}  // namespace

bool has_avx2_fma() noexcept {
    static const bool supported = detect_avx2_fma();
    return supported;
}

#if TPMSHX_HAS_X86_AVX2_INTRIN
namespace {
#include "linalg/momentum_line.inc"
}
#endif

int momentum_line(const MomentumLine& line, int axis, int first, bool consistent, double alpha,
                  int& finite, double* numerator, double* denominator) noexcept {
#if TPMSHX_HAS_X86_AVX2_INTRIN
    if (has_avx2_fma()) {
        switch (axis) {
        case 0: return run_momentum_line<0>(line, first, consistent, alpha, finite, numerator, denominator);
        case 1: return run_momentum_line<1>(line, first, consistent, alpha, finite, numerator, denominator);
        case 2: return run_momentum_line<2>(line, first, consistent, alpha, finite, numerator, denominator);
        }
    }
#else
    (void)line; (void)axis; (void)consistent; (void)alpha;
    (void)finite; (void)numerator; (void)denominator;
#endif
    return first;
}

double dot_range(const double* a, const double* b, std::size_t n) noexcept {
    std::size_t i = 0;
    double sum = 0.;
#if TPMSHX_HAS_X86_AVX2_INTRIN
    if (has_avx2_fma()) {
        for (; i + 4 <= n; i += 4)
            add_lanes(sum, _mm256_mul_pd(_mm256_loadu_pd(a + i), _mm256_loadu_pd(b + i)));
    }
#endif
    for (; i < n; ++i) sum += a[i] * b[i];
    return sum;
}

double fcg_step(double* x, double* r, const double* p, const double* ap,
                double alpha, std::size_t n) noexcept {
    std::size_t i = 0;
    double sum = 0.;
#if TPMSHX_HAS_X86_AVX2_INTRIN
    if (has_avx2_fma()) {
        const auto a = _mm256_set1_pd(alpha);
        for (; i + 4 <= n; i += 4) {
            const auto xn = _mm256_add_pd(_mm256_loadu_pd(x + i), _mm256_mul_pd(a, _mm256_loadu_pd(p + i)));
            const auto rn = _mm256_sub_pd(_mm256_loadu_pd(r + i), _mm256_mul_pd(a, _mm256_loadu_pd(ap + i)));
            _mm256_storeu_pd(x + i, xn);
            _mm256_storeu_pd(r + i, rn);
            add_lanes(sum, _mm256_mul_pd(rn, rn));
        }
    }
#endif
    for (; i < n; ++i) {
        x[i] += alpha * p[i];
        r[i] -= alpha * ap[i];
        sum += r[i] * r[i];
    }
    return sum;
}

double fcg_direction(double* p, const double* z, const double* prev, const double* r,
                     double b1, double b2, bool second, std::size_t n) noexcept {
    std::size_t i = 0;
    double sum = 0.;
#if TPMSHX_HAS_X86_AVX2_INTRIN
    if (has_avx2_fma()) {
        const auto a = _mm256_set1_pd(b1), b = _mm256_set1_pd(b2);
        for (; i + 4 <= n; i += 4) {
            auto pn = _mm256_add_pd(_mm256_loadu_pd(z + i), _mm256_mul_pd(a, _mm256_loadu_pd(prev + i)));
            if (second) pn = _mm256_add_pd(pn, _mm256_mul_pd(b, _mm256_loadu_pd(p + i)));
            _mm256_storeu_pd(p + i, pn);
            add_lanes(sum, _mm256_mul_pd(_mm256_loadu_pd(r + i), pn));
        }
    }
#endif
    for (; i < n; ++i) {
        const double v = z[i] + b1 * prev[i];
        p[i] = second ? v + b2 * p[i] : v;
        sum += r[i] * p[i];
    }
    return sum;
}

OrthoDots fcg_ortho(const double* z, const double* r, const double* ap, const double* prev,
                    std::size_t n) noexcept {
    std::size_t i = 0;
    OrthoDots result;
#if TPMSHX_HAS_X86_AVX2_INTRIN
    if (has_avx2_fma()) {
        for (; i + 4 <= n; i += 4) {
            const auto v = _mm256_loadu_pd(z + i);
            add_lanes(result.r_z, _mm256_mul_pd(_mm256_loadu_pd(r + i), v));
            add_lanes(result.z_ap, _mm256_mul_pd(v, _mm256_loadu_pd(ap + i)));
            if (prev) add_lanes(result.z_ap_prev, _mm256_mul_pd(v, _mm256_loadu_pd(prev + i)));
        }
    }
#endif
    for (; i < n; ++i) {
        result.r_z += r[i] * z[i];
        result.z_ap += z[i] * ap[i];
        if (prev) result.z_ap_prev += z[i] * prev[i];
    }
    return result;
}

bool scaled_copy(double* dst, const double* src, double scale, std::size_t n) noexcept {
    std::size_t i = 0;
    bool valid = true;
#if TPMSHX_HAS_X86_AVX2_INTRIN
    if (has_avx2_fma()) {
        const auto factor = _mm256_set1_pd(scale);
        const auto exp_mask = _mm256_set1_pd(std::numeric_limits<double>::infinity());
        auto invalid = _mm256_setzero_pd();
        for (; i + 4 <= n; i += 4) {
            const auto v = _mm256_mul_pd(_mm256_loadu_pd(src + i), factor);
            if (dst) _mm256_storeu_pd(dst + i, v);
            invalid = _mm256_or_pd(invalid, _mm256_cmp_pd(_mm256_and_pd(v, exp_mask), exp_mask, _CMP_EQ_OQ));
        }
        valid = !_mm256_movemask_pd(invalid);
    }
#endif
    for (; i < n; ++i) {
        const double v = scale * src[i];
        if (dst) dst[i] = v;
        if (!std::isfinite(v)) valid = false;
    }
    return valid;
}

void combine(double* dst, const double* a, const double* b, bool subtract, std::size_t n) noexcept {
    std::size_t i = 0;
#if TPMSHX_HAS_X86_AVX2_INTRIN
    if (has_avx2_fma()) {
        for (; i + 4 <= n; i += 4) {
            const auto x = _mm256_loadu_pd(a + i);
            const auto y = _mm256_loadu_pd(b + i);
            _mm256_storeu_pd(dst + i, subtract ? _mm256_sub_pd(x, y) : _mm256_add_pd(x, y));
        }
    }
#endif
    for (; i < n; ++i) dst[i] = subtract ? a[i] - b[i] : a[i] + b[i];
}

double squared_norm(const double* p, std::size_t n, double sum) noexcept {
    std::size_t i = 0;
#if TPMSHX_HAS_X86_AVX2_INTRIN
    if (has_avx2_fma()) {
        for (; i + 4 <= n; i += 4) {
            const auto v = _mm256_loadu_pd(p + i);
            add_lanes(sum, _mm256_mul_pd(v, v));
        }
    }
#endif
    for (; i < n; ++i) sum += p[i] * p[i];
    return sum;
}

void f64_to_f32_range(const double* src, float* dst, std::size_t lo, std::size_t hi) noexcept {
    std::size_t i = lo;
#if TPMSHX_HAS_X86_AVX2_INTRIN
    if (has_avx2_fma()) {
        for (; i + 8 <= hi; i += 8) {
            const __m128 f0 = _mm256_cvtpd_ps(_mm256_loadu_pd(src + i));
            const __m128 f1 = _mm256_cvtpd_ps(_mm256_loadu_pd(src + i + 4));
            _mm_storeu_ps(dst + i, f0);
            _mm_storeu_ps(dst + i + 4, f1);
        }
    }
#endif
    for (; i < hi; ++i) dst[i] = static_cast<float>(src[i]);
}

template<class Value, class Index>
static void csr_rows(const int* outer, const Index* index, const Value* vals, const double* x,
                     const double* rhs, double* out, std::size_t lo, std::size_t hi) noexcept {
    auto store = [&](std::size_t r, double v) {
        if constexpr (sizeof(Value) == sizeof(float)) out[r] = rhs[r] - v;
        else out[r] = v;
    };
#if TPMSHX_HAS_X86_AVX2_INTRIN
    if (has_avx2_fma()) {
        for (std::size_t r = lo; r < hi; ++r) {
            const auto* row = sizeof(Index) == sizeof(int) ? x : x + r;
            const int e = outer[r + 1];
            int k = outer[r];
            __m256d acc = _mm256_setzero_pd();
            for (; k + 4 <= e; k += 4) {
                __m256d av;
                if constexpr (sizeof(Value) == sizeof(double)) av = _mm256_loadu_pd(vals + k);
                else av = _mm256_cvtps_pd(_mm_loadu_ps(vals + k));
                const auto xv = _mm256_set_pd(row[index[k + 3]], row[index[k + 2]], row[index[k + 1]], row[index[k]]);
                acc = _mm256_fmadd_pd(av, xv, acc);
            }
            double sum = hsum256_pd(acc);
            for (; k < e; ++k) sum = std::fma(static_cast<double>(vals[k]), row[index[k]], sum);
            store(r, sum);
        }
        return;
    }
#endif
    for (std::size_t r = lo; r < hi; ++r) {
        const auto* row = sizeof(Index) == sizeof(int) ? x : x + r;
        double sum = 0.;
        for (int k = outer[r]; k < outer[r + 1]; ++k) sum += static_cast<double>(vals[k]) * row[index[k]];
        store(r, sum);
    }
}

void csr_spmv_f64_range(const int* outer, const int* inner, const double* vals,
                        const double* x, double* y,
                        std::size_t r_lo, std::size_t r_hi, const std::int16_t* offsets) noexcept {
    if (offsets) csr_rows(outer, offsets, vals, x, nullptr, y, r_lo, r_hi);
    else csr_rows(outer, inner, vals, x, nullptr, y, r_lo, r_hi);
}

void csr_residual_f32_range(const int* outer, const int* inner, const float* vals_f32,
                            const double* x, const double* rhs, double* out,
                            std::size_t r_lo, std::size_t r_hi, const std::int16_t* offsets) noexcept {
    if (offsets) csr_rows(outer, offsets, vals_f32, x, rhs, out, r_lo, r_hi);
    else csr_rows(outer, inner, vals_f32, x, rhs, out, r_lo, r_hi);
}

double ras_gather(const double* src, std::size_t rows, std::size_t stride, std::size_t length,
                  const float* scale, float* dst) noexcept {
    double largest = 0.;
#if TPMSHX_HAS_X86_AVX2_INTRIN
    if (has_avx2_fma()) {
        __m256d peak = _mm256_setzero_pd();
        for (std::size_t i = 0; i < rows; ++i) {
            std::size_t j = 0;
            for (; j + 4 <= length; j += 4) {
                const auto q = i * length + j;
                const auto v = _mm256_mul_pd(_mm256_loadu_pd(src + i * stride + j),
                                             _mm256_cvtps_pd(_mm_loadu_ps(scale + q)));
                _mm_storeu_ps(dst + q, _mm256_cvtpd_ps(v));
                peak = _mm256_max_pd(_mm256_andnot_pd(_mm256_set1_pd(-0.), v), peak);
            }
            for (; j < length; ++j) {
                const auto q = i * length + j;
                const double v = src[i * stride + j] * static_cast<double>(scale[q]);
                largest = std::max(largest, std::abs(v));
                dst[q] = static_cast<float>(v);
            }
        }
        double lanes[4];
        _mm256_storeu_pd(lanes, peak);
        for (double value : lanes) largest = std::max(largest, value);
        return largest;
    }
#endif
    for (std::size_t i = 0; i < rows; ++i) {
        for (std::size_t j = 0; j < length; ++j) {
            const auto q = i * length + j;
            const double v = src[i * stride + j] * static_cast<double>(scale[q]);
            largest = std::max(largest, std::abs(v));
            dst[q] = static_cast<float>(v);
        }
    }
    return largest;
}

void ras_scatter(const float* src, double* dst, std::size_t rows, std::size_t src_stride,
                 std::size_t dst_stride, std::size_t length, double scale, bool add) noexcept {
#if TPMSHX_HAS_X86_AVX2_INTRIN
    const bool vectorize = has_avx2_fma();
#endif
    for (std::size_t i = 0; i < rows; ++i) {
        const auto* in = src + i * src_stride;
        auto* out = dst + i * dst_stride;
        std::size_t j = 0;
#if TPMSHX_HAS_X86_AVX2_INTRIN
        if (vectorize) {
            for (; j + 4 <= length; j += 4) {
                auto v = _mm256_mul_pd(_mm256_cvtps_pd(_mm_loadu_ps(in + j)), _mm256_set1_pd(scale));
                if (add) v = _mm256_add_pd(v, _mm256_loadu_pd(out + j));
                _mm256_storeu_pd(out + j, v);
            }
        }
#endif
        for (; j < length; ++j) {
            const double v = static_cast<double>(in[j]) * scale;
            if (add) out[j] += v;
            else out[j] = v;
        }
    }
}

template<class Index>
static void solve_packed_triangles(int m, const int* lower, const Index* ci, const int* upper,
                           const float* lv, const float* id, float* x) noexcept {
    auto at = [&](int i, int k) {
        if constexpr (sizeof(Index) == 2) return x[i + ci[k]];
        else return x[ci[k]];
    };

#if TPMSHX_HAS_X86_AVX2_INTRIN
    if (has_avx2_fma()) {
        for (int i = 0; i < m; ++i) {
            float s = x[i];
            const int b = lower[i], d = lower[i + 1];
            int k = b;
            for (; k + 4 <= d; k += 4) {
                const float t0 = lv[k] * at(i, k) + lv[k + 1] * at(i, k + 1);
                const float t1 = lv[k + 2] * at(i, k + 2) + lv[k + 3] * at(i, k + 3);
                s -= (t0 + t1);
            }
            for (; k < d; ++k) s -= lv[k] * at(i, k);
            x[i] = s;
        }
        for (int i = m - 1; i >= 0; --i) {
            float s = x[i];
            const int d = upper[i + 1], e = upper[i];
            int k = d;
            for (; k + 4 <= e; k += 4) {
                const float t0 = lv[k] * at(i, k) + lv[k + 1] * at(i, k + 1);
                const float t1 = lv[k + 2] * at(i, k + 2) + lv[k + 3] * at(i, k + 3);
                s -= (t0 + t1);
            }
            for (; k < e; ++k) s -= lv[k] * at(i, k);
            x[i] = s * id[i];
        }
        return;
    }
#endif
    for (int i = 0; i < m; ++i) {
        float s = x[i];
        const int b = lower[i], d = lower[i + 1];
        for (int k = b; k < d; ++k) s -= lv[k] * at(i, k);
        x[i] = s;
    }
    for (int i = m - 1; i >= 0; --i) {
        float s = x[i];
        const int d = upper[i + 1], e = upper[i];
        for (int k = d; k < e; ++k) s -= lv[k] * at(i, k);
        x[i] = s * id[i];
    }
}

void ras_ilu0_trisolve_f32(int m, const int* lower, const int* ci, const int* upper,
                           const float* lv, const float* id, float* x) noexcept {
    solve_packed_triangles(m, lower, ci, upper, lv, id, x);
}

void ras_ilu0_trisolve_f32(int m, const int* lower, const std::int16_t* ci, const int* upper,
                           const float* lv, const float* id, float* x) noexcept {
    solve_packed_triangles(m, lower, ci, upper, lv, id, x);
}

#if TPMSHX_HAS_X86_AVX2_INTRIN
namespace {
inline __m256 free_lanes(const unsigned char* pin) noexcept {
    const auto pins = _mm_loadl_epi64(reinterpret_cast<const __m128i*>(pin));
    return _mm256_castsi256_ps(_mm256_cmpeq_epi32(_mm256_cvtepu8_epi32(pins), _mm256_setzero_si256()));
}

inline __m256 stencil8(const FloatStencil& a, const float* x, std::size_t p) noexcept {
    auto ax = _mm256_mul_ps(_mm256_loadu_ps(a.diag + p), _mm256_loadu_ps(x + p));
    auto subtract = [&](const float* c, const float* v) {
        ax = _mm256_sub_ps(ax, _mm256_mul_ps(_mm256_loadu_ps(c), _mm256_loadu_ps(v)));
    };
    subtract(a.cx + p - a.sx, x + p - a.sx);
    subtract(a.cx + p, x + p + a.sx);
    subtract(a.cy + p - a.sy, x + p - a.sy);
    subtract(a.cy + p, x + p + a.sy);
    subtract(a.cz + p - 1, x + p - 1);
    subtract(a.cz + p, x + p + 1);
    return ax;
}
}  // namespace
#endif

std::size_t spmv_interior(const FloatStencil& a, const float* x, float* out,
                          std::size_t p, std::size_t end) noexcept {
#if TPMSHX_HAS_X86_AVX2_INTRIN
    if (has_avx2_fma()) {
        for (; p + 8 <= end; p += 8) {
            const auto sum = stencil8(a, x, p);
            _mm256_storeu_ps(out + p, _mm256_and_ps(sum, free_lanes(a.pin + p)));
        }
    }
#else
    (void)a; (void)x; (void)out; (void)end;
#endif
    return p;
}

std::size_t restrict_octets(const FloatStencil& a, const float* x, const float* rhs,
                            std::size_t base, std::size_t nz, float* dst, const unsigned char* coarse_pin) noexcept {
    std::size_t k = 1;
#if TPMSHX_HAS_X86_AVX2_INTRIN
    if (has_avx2_fma()) {
        auto residual = [&](std::size_t p) {
            const auto r = _mm256_sub_ps(_mm256_loadu_ps(rhs + p), stencil8(a, x, p));
            return _mm256_and_ps(r, free_lanes(a.pin + p));
        };
        for (; 2 * k + 8 < nz; k += 4) {
            const auto p = base + 2 * k;
            // The four color-zero points contribute in i, j, k order.
            auto sum = residual(p);
            sum = _mm256_add_ps(sum, _mm256_movehdup_ps(residual(p + a.sy)));
            sum = _mm256_add_ps(sum, _mm256_movehdup_ps(residual(p + a.sx)));
            sum = _mm256_add_ps(sum, residual(p + a.sx + a.sy));
            const auto v = _mm_shuffle_ps(_mm256_castps256_ps128(sum), _mm256_extractf128_ps(sum, 1),
                                           _MM_SHUFFLE(2, 0, 2, 0));
            const auto pins = _mm_cvtepu8_epi32(_mm_loadu_si32(coarse_pin + k));
            const auto active = _mm_castsi128_ps(_mm_cmpeq_epi32(pins, _mm_setzero_si128()));
            _mm_storeu_ps(dst + k, _mm_and_ps(active, v));
        }
    }
#else
    (void)a; (void)x; (void)rhs; (void)base; (void)nz; (void)dst; (void)coarse_pin;
#endif
    return k;
}

std::size_t prolong_octets(const FloatStencil& a, float* x, std::size_t base, std::size_t nz,
                           const float* correction, const unsigned char* coarse_pin) noexcept {
    std::size_t k = 0;
#if TPMSHX_HAS_X86_AVX2_INTRIN
    if (has_avx2_fma()) {
        for (; 2 * k + 8 <= nz; k += 4) {
            const auto pins = _mm_cvtepu8_epi32(_mm_loadu_si32(coarse_pin + k));
            const auto free = _mm_castsi128_ps(_mm_cmpeq_epi32(pins, _mm_setzero_si128()));
            const auto four = _mm_and_ps(_mm_loadu_ps(correction + k), free);
            const auto eight = _mm256_permutevar8x32_ps(_mm256_castps128_ps256(four),
                                                        _mm256_setr_epi32(0, 0, 1, 1, 2, 2, 3, 3));
            auto update = [&](std::size_t p) {
                const auto old = _mm256_loadu_ps(x + p);
                const auto value = _mm256_add_ps(old, _mm256_and_ps(eight, free_lanes(a.pin + p)));
                _mm256_storeu_ps(x + p, value);
            };
            const auto first = base + 2 * k;
            update(first);
            update(first + a.sy);
            update(first + a.sx);
            update(first + a.sx + a.sy);
        }
    }
#else
    (void)a; (void)x; (void)base; (void)nz; (void)correction; (void)coarse_pin;
#endif
    return k;
}

void pressure_pack(const double* r, const float* inv_diag, float* b, float* x,
                   double scale, std::size_t lo, std::size_t hi) noexcept {
    auto i = lo;
#if TPMSHX_HAS_X86_AVX2_INTRIN
    if (has_avx2_fma()) {
        const auto s = _mm256_set1_pd(scale);
        for (; i + 8 <= hi; i += 8) {
            const auto a = _mm256_cvtpd_ps(_mm256_mul_pd(_mm256_loadu_pd(r + i), s));
            const auto c = _mm256_cvtpd_ps(_mm256_mul_pd(_mm256_loadu_pd(r + i + 4), s));
            const auto v = _mm256_insertf128_ps(_mm256_castps128_ps256(a), c, 1);
            _mm256_storeu_ps(b + i, v);
            _mm256_storeu_ps(x + i, _mm256_mul_ps(v, _mm256_loadu_ps(inv_diag + i)));
        }
    }
#endif
    for (; i < hi; ++i) {
        b[i] = static_cast<float>(r[i] * scale);
        x[i] = b[i] * inv_diag[i];
    }
}

void pressure_unpack_line(std::size_t base, std::size_t nz, std::size_t sx, std::size_t sy,
                          std::size_t parity, const float* b, const float* inv_diag,
                          const float* cx, const float* cy, const float* cz, const float* x,
                          double scale, double* dst) noexcept {
    // Only the interior lines have no pins. The source is read-only in this sweep.
    auto single = [&](std::size_t k) {
        const auto p = base + k;
        float v = x[p];
        if ((k & 1U) == parity) {
            v = b[p] + cx[p - sx] * x[p - sx] + cx[p] * x[p + sx]
                     + cy[p - sy] * x[p - sy] + cy[p] * x[p + sy];
            if (k) v += cz[p - 1] * x[p - 1];
            if (k + 1 < nz) v += cz[p] * x[p + 1];
            v *= inv_diag[p];
        }
        dst[p] = static_cast<double>(v) * scale;
    };
    single(0);
    std::size_t k = 1;
#if TPMSHX_HAS_X86_AVX2_INTRIN
    if (has_avx2_fma()) {
        const auto s = _mm256_set1_pd(scale);
        for (; k + 8 < nz; k += 8) {
            const auto p = base + k;
            auto update = [&](const float* c, std::size_t q, __m256 sum) {
                return _mm256_add_ps(sum, _mm256_mul_ps(_mm256_loadu_ps(c), _mm256_loadu_ps(x + q)));
            };
            auto v = _mm256_loadu_ps(b + p);
            v = update(cx + p - sx, p - sx, v);
            v = update(cx + p, p + sx, v);
            v = update(cy + p - sy, p - sy, v);
            v = update(cy + p, p + sy, v);
            v = update(cz + p - 1, p - 1, v);
            v = update(cz + p, p + 1, v);
            v = _mm256_mul_ps(v, _mm256_loadu_ps(inv_diag + p));
            const auto old = _mm256_loadu_ps(x + p);
            const auto z = parity ? _mm256_blend_ps(old, v, 0x55) : _mm256_blend_ps(old, v, 0xaa);
            _mm256_storeu_pd(dst + p, _mm256_mul_pd(s, _mm256_cvtps_pd(_mm256_castps256_ps128(z))));
            _mm256_storeu_pd(dst + p + 4, _mm256_mul_pd(s, _mm256_cvtps_pd(_mm256_extractf128_ps(z, 1))));
        }
    }
#endif
    for (; k < nz; ++k) single(k);
}

void pressure_spmv_line_f64(std::size_t base, std::size_t nz, std::size_t sx, std::size_t sy,
                            const double* dp, const double* cx, const double* cy, const double* cz,
                            const double* xp, double* op) noexcept {
    std::size_t k = 1;
#if TPMSHX_HAS_X86_AVX2_INTRIN
    if (has_avx2_fma()) {
        for (; k + 4 <= nz - 1; k += 4) {
            const std::size_t p = base + k;
            __m256d acc = _mm256_mul_pd(_mm256_loadu_pd(dp + p), _mm256_loadu_pd(xp + p));
            acc = _mm256_fnmadd_pd(_mm256_loadu_pd(cx + p - sx), _mm256_loadu_pd(xp + p - sx), acc);
            acc = _mm256_fnmadd_pd(_mm256_loadu_pd(cx + p), _mm256_loadu_pd(xp + p + sx), acc);
            acc = _mm256_fnmadd_pd(_mm256_loadu_pd(cy + p - sy), _mm256_loadu_pd(xp + p - sy), acc);
            acc = _mm256_fnmadd_pd(_mm256_loadu_pd(cy + p), _mm256_loadu_pd(xp + p + sy), acc);
            acc = _mm256_fnmadd_pd(_mm256_loadu_pd(cz + p - 1), _mm256_loadu_pd(xp + p - 1), acc);
            acc = _mm256_fnmadd_pd(_mm256_loadu_pd(cz + p), _mm256_loadu_pd(xp + p + 1), acc);
            _mm256_storeu_pd(op + p, acc);
        }
    }
#endif
    for (; k + 1 < nz; ++k) {
        const std::size_t p = base + k;
        op[p] = dp[p] * xp[p] - cx[p - sx] * xp[p - sx] - cx[p] * xp[p + sx]
              - cy[p - sy] * xp[p - sy] - cy[p] * xp[p + sy]
              - cz[p - 1] * xp[p - 1] - cz[p] * xp[p + 1];
    }
}

void pressure_rb_gs_line_f32(std::size_t base, std::size_t k_begin, std::size_t nz,
                             std::size_t sx, std::size_t sy,
                             const float* bp, const float* idp,
                             const float* cx, const float* cy, const float* cz,
                             float* xp, bool interior) noexcept {
    (void)interior;
    std::size_t k = k_begin;
#if TPMSHX_HAS_X86_AVX2_INTRIN
    if (has_avx2_fma()) {
        const auto mask = k_begin == 1 ? _mm256_setr_epi32(-1, 0, -1, 0, -1, 0, -1, 0)
                                        : _mm256_setr_epi32(0, -1, 0, -1, 0, -1, 0, -1);
        // Use only matching lanes from the adjacent slab on each shared plane.
        // Masked stores leave the opposite color unchanged.
        for (std::size_t start = 1; start + 8 < nz; start += 8, k += 8) {
            const auto p = base + start;
            auto across = [&](const float* ptr) {
                return interior ? _mm256_loadu_ps(ptr) : _mm256_maskload_ps(ptr, mask);
            };
            auto sum = _mm256_loadu_ps(bp + p);
            sum = _mm256_fmadd_ps(_mm256_loadu_ps(cx + p - sx), across(xp + p - sx), sum);
            sum = _mm256_fmadd_ps(_mm256_loadu_ps(cx + p), across(xp + p + sx), sum);
            sum = _mm256_fmadd_ps(_mm256_loadu_ps(cy + p - sy), _mm256_loadu_ps(xp + p - sy), sum);
            sum = _mm256_fmadd_ps(_mm256_loadu_ps(cy + p), _mm256_loadu_ps(xp + p + sy), sum);
            sum = _mm256_fmadd_ps(_mm256_loadu_ps(cz + p - 1), _mm256_loadu_ps(xp + p - 1), sum);
            sum = _mm256_fmadd_ps(_mm256_loadu_ps(cz + p), _mm256_loadu_ps(xp + p + 1), sum);
            _mm256_maskstore_ps(xp + p, mask, _mm256_mul_ps(sum, _mm256_loadu_ps(idp + p)));
        }
    }
#endif
    for (; k + 1 < nz; k += 2) {
        const std::size_t p = base + k;
        float sum = bp[p];
        sum = std::fma(cx[p - sx], xp[p - sx], sum);
        sum = std::fma(cx[p], xp[p + sx], sum);
        sum = std::fma(cy[p - sy], xp[p - sy], sum);
        sum = std::fma(cy[p], xp[p + sy], sum);
        sum = std::fma(cz[p - 1], xp[p - 1], sum);
        sum = std::fma(cz[p], xp[p + 1], sum);
        xp[p] = sum * idp[p];
    }
}

void arnoldi_dots_f64_range(const double* V, std::size_t col_stride, const double* w,
                            int cols, std::size_t lo, std::size_t hi, double* h_out) noexcept {
#if TPMSHX_HAS_X86_AVX2_INTRIN
    if (has_avx2_fma()) {
        // Tile over i so the work vector w stays resident in L1 cache while
        // preserving exact per-column 4-lane FMA accumulation order.
        constexpr std::size_t tile = 1024;
        constexpr int max_stack_cols = 64;
        if (cols <= max_stack_cols) {
            alignas(32) double acc[max_stack_cols * 4];
            std::fill_n(acc, cols * 4, 0.);
            std::size_t i = lo;
            for (; i + 4 <= hi;) {
                const std::size_t end = i + (std::min(hi - i, tile) / 4) * 4;
                int j = 0;
                for (; j + 4 <= cols; j += 4) {
                    const double* v0 = V + static_cast<std::size_t>(j + 0) * col_stride;
                    const double* v1 = v0 + col_stride;
                    const double* v2 = v1 + col_stride;
                    const double* v3 = v2 + col_stride;
                    __m256d a0 = _mm256_load_pd(acc + 4 * (j + 0));
                    __m256d a1 = _mm256_load_pd(acc + 4 * (j + 1));
                    __m256d a2 = _mm256_load_pd(acc + 4 * (j + 2));
                    __m256d a3 = _mm256_load_pd(acc + 4 * (j + 3));
                    for (std::size_t p = i; p < end; p += 4) {
                        const __m256d wv = _mm256_loadu_pd(w + p);
                        a0 = _mm256_fmadd_pd(_mm256_loadu_pd(v0 + p), wv, a0);
                        a1 = _mm256_fmadd_pd(_mm256_loadu_pd(v1 + p), wv, a1);
                        a2 = _mm256_fmadd_pd(_mm256_loadu_pd(v2 + p), wv, a2);
                        a3 = _mm256_fmadd_pd(_mm256_loadu_pd(v3 + p), wv, a3);
                    }
                    _mm256_store_pd(acc + 4 * (j + 0), a0);
                    _mm256_store_pd(acc + 4 * (j + 1), a1);
                    _mm256_store_pd(acc + 4 * (j + 2), a2);
                    _mm256_store_pd(acc + 4 * (j + 3), a3);
                }
                for (; j < cols; ++j) {
                    const double* vj = V + static_cast<std::size_t>(j) * col_stride;
                    __m256d a0 = _mm256_load_pd(acc + 4 * j);
                    for (std::size_t p = i; p < end; p += 4) {
                        a0 = _mm256_fmadd_pd(_mm256_loadu_pd(vj + p), _mm256_loadu_pd(w + p), a0);
                    }
                    _mm256_store_pd(acc + 4 * j, a0);
                }
                i = end;
            }
            for (int j = 0; j < cols; ++j) {
                double s = hsum256_pd(_mm256_load_pd(acc + 4 * j));
                const double* vj = V + static_cast<std::size_t>(j) * col_stride;
                for (std::size_t p = i; p < hi; ++p) s = std::fma(vj[p], w[p], s);
                h_out[j] = s;
            }
            return;
        }
        int j = 0;
        for (; j + 4 <= cols; j += 4) {
            const double* v0 = V + static_cast<std::size_t>(j + 0) * col_stride;
            const double* v1 = V + static_cast<std::size_t>(j + 1) * col_stride;
            const double* v2 = V + static_cast<std::size_t>(j + 2) * col_stride;
            const double* v3 = V + static_cast<std::size_t>(j + 3) * col_stride;
            __m256d a0 = _mm256_setzero_pd(), a1 = _mm256_setzero_pd();
            __m256d a2 = _mm256_setzero_pd(), a3 = _mm256_setzero_pd();
            std::size_t i = lo;
            for (; i + 4 <= hi; i += 4) {
                const __m256d wv = _mm256_loadu_pd(w + i);
                a0 = _mm256_fmadd_pd(_mm256_loadu_pd(v0 + i), wv, a0);
                a1 = _mm256_fmadd_pd(_mm256_loadu_pd(v1 + i), wv, a1);
                a2 = _mm256_fmadd_pd(_mm256_loadu_pd(v2 + i), wv, a2);
                a3 = _mm256_fmadd_pd(_mm256_loadu_pd(v3 + i), wv, a3);
            }
            double s0 = hsum256_pd(a0), s1 = hsum256_pd(a1), s2 = hsum256_pd(a2), s3 = hsum256_pd(a3);
            for (; i < hi; ++i) {
                const double wi = w[i];
                s0 = std::fma(v0[i], wi, s0);
                s1 = std::fma(v1[i], wi, s1);
                s2 = std::fma(v2[i], wi, s2);
                s3 = std::fma(v3[i], wi, s3);
            }
            h_out[j + 0] = s0; h_out[j + 1] = s1; h_out[j + 2] = s2; h_out[j + 3] = s3;
        }
        for (; j < cols; ++j) {
            const double* vj = V + static_cast<std::size_t>(j) * col_stride;
            __m256d a0 = _mm256_setzero_pd();
            std::size_t i = lo;
            for (; i + 4 <= hi; i += 4) {
                a0 = _mm256_fmadd_pd(_mm256_loadu_pd(vj + i), _mm256_loadu_pd(w + i), a0);
            }
            double s0 = hsum256_pd(a0);
            for (; i < hi; ++i) s0 = std::fma(vj[i], w[i], s0);
            h_out[j] = s0;
        }
        return;
    }
#endif
    for (int j = 0; j < cols; ++j) {
        const double* vj = V + static_cast<std::size_t>(j) * col_stride;
        double s = 0.;
        for (std::size_t i = lo; i < hi; ++i) s += vj[i] * w[i];
        h_out[j] = s;
    }
}

double arnoldi_axpy_sqnorm_f64_range(const double* V, std::size_t col_stride, const double* h,
                                     int cols, std::size_t lo, std::size_t hi, double* w,
                                     double* next) noexcept {
#if TPMSHX_HAS_X86_AVX2_INTRIN
    if (has_avx2_fma()) {
        __m256d nrm_acc = _mm256_setzero_pd();
        std::size_t i = lo;
        // Keep the work vector in cache and stream four basis columns at a time.
        constexpr std::size_t tile = 1024;
        for (; i + 4 <= hi;) {
            const auto start = i;
            const auto end = i + (std::min(hi - i, tile) / 4) * 4;
            int j = 0;
            for (; j + 4 <= cols; j += 4) {
                const auto* v0 = V + static_cast<std::size_t>(j) * col_stride;
                const auto* v1 = v0 + col_stride;
                const auto* v2 = v1 + col_stride;
                const auto* v3 = v2 + col_stride;
                const auto h0 = _mm256_set1_pd(h[j]), h1 = _mm256_set1_pd(h[j + 1]);
                const auto h2 = _mm256_set1_pd(h[j + 2]), h3 = _mm256_set1_pd(h[j + 3]);
                for (auto p = i; p < end; p += 4) {
                    auto a = _mm256_loadu_pd(w + p);
                    a = _mm256_fnmadd_pd(_mm256_loadu_pd(v0 + p), h0, a);
                    a = _mm256_fnmadd_pd(_mm256_loadu_pd(v1 + p), h1, a);
                    a = _mm256_fnmadd_pd(_mm256_loadu_pd(v2 + p), h2, a);
                    a = _mm256_fnmadd_pd(_mm256_loadu_pd(v3 + p), h3, a);
                    _mm256_storeu_pd(w + p, a);
                }
            }
            for (; i < end; i += 4) {
                auto a = _mm256_loadu_pd(w + i);
                for (int k = j; k < cols; ++k) {
                    const auto* v = V + static_cast<std::size_t>(k) * col_stride + i;
                    a = _mm256_fnmadd_pd(_mm256_loadu_pd(v), _mm256_set1_pd(h[k]), a);
                }
                _mm256_storeu_pd(w + i, a);
                nrm_acc = _mm256_fmadd_pd(a, a, nrm_acc);
            }
            // Reuse the same tile while the basis columns still fit in cache.
            // Keep each dot product in its original four FMA lanes across tiles.
            if (next) {
                int group = 0;
                for (; group + 4 <= cols; group += 4) {
                    const double* v0 = V + static_cast<std::size_t>(group + 0) * col_stride;
                    const double* v1 = v0 + col_stride;
                    const double* v2 = v1 + col_stride;
                    const double* v3 = v2 + col_stride;
                    __m256d d0 = _mm256_loadu_pd(next + 4 * (group + 0));
                    __m256d d1 = _mm256_loadu_pd(next + 4 * (group + 1));
                    __m256d d2 = _mm256_loadu_pd(next + 4 * (group + 2));
                    __m256d d3 = _mm256_loadu_pd(next + 4 * (group + 3));
                    for (auto q = start; q < end; q += 4) {
                        const auto wi = _mm256_loadu_pd(w + q);
                        d0 = _mm256_fmadd_pd(_mm256_loadu_pd(v0 + q), wi, d0);
                        d1 = _mm256_fmadd_pd(_mm256_loadu_pd(v1 + q), wi, d1);
                        d2 = _mm256_fmadd_pd(_mm256_loadu_pd(v2 + q), wi, d2);
                        d3 = _mm256_fmadd_pd(_mm256_loadu_pd(v3 + q), wi, d3);
                    }
                    _mm256_storeu_pd(next + 4 * (group + 0), d0);
                    _mm256_storeu_pd(next + 4 * (group + 1), d1);
                    _mm256_storeu_pd(next + 4 * (group + 2), d2);
                    _mm256_storeu_pd(next + 4 * (group + 3), d3);
                }
                for (; group < cols; ++group) {
                    const double* vg = V + static_cast<std::size_t>(group) * col_stride;
                    __m256d dg = _mm256_loadu_pd(next + 4 * group);
                    for (auto q = start; q < end; q += 4) {
                        dg = _mm256_fmadd_pd(_mm256_loadu_pd(vg + q), _mm256_loadu_pd(w + q), dg);
                    }
                    _mm256_storeu_pd(next + 4 * group, dg);
                }
            }
        }
        if (next)
            for (int j = 0; j < cols; ++j) next[j] = hsum256_pd(_mm256_loadu_pd(next + 4 * j));
        double sq = hsum256_pd(nrm_acc);
        for (; i < hi; ++i) {
            double wi = w[i];
            for (int j = 0; j < cols; ++j) wi = std::fma(-V[static_cast<std::size_t>(j) * col_stride + i], h[j], wi);
            w[i] = wi;
            if (next)
                for (int j = 0; j < cols; ++j)
                    next[j] = std::fma(V[static_cast<std::size_t>(j) * col_stride + i], wi, next[j]);
            sq = std::fma(wi, wi, sq);
        }
        return sq;
    }
#endif
    double sq = 0.;
    for (std::size_t i = lo; i < hi; ++i) {
        double wi = w[i];
        for (int j = 0; j < cols; ++j) wi -= V[static_cast<std::size_t>(j) * col_stride + i] * h[j];
        w[i] = wi;
        if (next)
            for (int j = 0; j < cols; ++j) next[j] += V[static_cast<std::size_t>(j) * col_stride + i] * wi;
        sq += wi * wi;
    }
    return sq;
}

}  // namespace tpmshx::simd
