#pragma once

#include <cstddef>

namespace tpmshx::simd {

// Runtime check: true when the running x86_64 CPU supports AVX2 + FMA3.
bool has_avx2_fma() noexcept;

// All pointers refer to k=0 in the current (i,j) row. The caller checks the
// interior stencil and dispatches red-black updates or read-only F2 evaluation.
struct MomentumLine {
    std::ptrdiff_t ny, nz;
    const double* widths[3];
    double* velocity[3];
    double* correction;
    const double *density, *viscosity, *effective, *permeability, *forchheimer, *pressure;
};
int momentum_line(const MomentumLine& line, int axis, int first, bool consistent, double alpha,
                  int& finite, double* numerator, double* denominator) noexcept;

void pressure_pack(const double* r, const float* inv_diag, float* b, float* x,
                   double scale, std::size_t lo, std::size_t hi) noexcept;
void pressure_unpack_line(std::size_t base, std::size_t nz, std::size_t sx, std::size_t sy,
                          std::size_t parity, const float* b, const float* inv_diag,
                          const float* cx, const float* cy, const float* cz, const float* x,
                          double scale, double* dst) noexcept;

// Convert float64[lo..hi) -> float32[lo..hi).
void f64_to_f32_range(const double* src, float* dst, std::size_t lo, std::size_t hi) noexcept;

// Exact float64 CSR matrix-vector product y[r] = sum_k vals[k] * x[inner[k]] for r in [r_lo, r_hi).
void csr_spmv_f64_range(const int* outer, const int* inner, const double* vals,
                        const double* x, double* y,
                        std::size_t r_lo, std::size_t r_hi) noexcept;

// Preconditioner fine residual out[r] = rhs[r] - sum_k vals_f32[k] * x[inner[k]]
// for r in [r_lo, r_hi), reading half-width float32 matrix values with float64 accumulation.
void csr_residual_f32_range(const int* outer, const int* inner, const float* vals_f32,
                            const double* x, const double* rhs, double* out,
                            std::size_t r_lo, std::size_t r_hi) noexcept;

// In-place forward/backward unit-L / U triangular solve in float32 for RAS-ILU(0).
void ras_ilu0_trisolve_f32(int m, const int* lower, const int* ci, const int* upper,
                           const float* lv, const float* id, float* x) noexcept;

// Interior line float64 7-point structured 3D pressure SpMV for k in [1, nz-1).
void pressure_spmv_line_f64(std::size_t base, std::size_t nz, std::size_t sx, std::size_t sy,
                            const double* dp, const double* cx, const double* cy, const double* cz,
                            const double* xp, double* op) noexcept;

// Interior line float32 7-point structured 3D RB-GS sweep (stride-2 along k) for k in [k_begin, nz-1).
void pressure_rb_gs_line_f32(std::size_t base, std::size_t k_begin, std::size_t nz,
                             std::size_t sx, std::size_t sy,
                             const float* bp, const float* idp,
                             const float* cx, const float* cy, const float* cz,
                             float* xp) noexcept;

// Compute partial dot products h_out[j] = sum_{i=lo}^{hi-1} V[j*n + i] * w[i] for j in [0, cols).
void arnoldi_dots_f64_range(const double* V, std::size_t col_stride, const double* w,
                            int cols, std::size_t lo, std::size_t hi, double* h_out) noexcept;

// Update w[i] -= sum_{j=0}^{cols-1} V[j*n + i] * h[j] for i in [lo, hi) and return sum w[i]^2.
double arnoldi_axpy_sqnorm_f64_range(const double* V, std::size_t col_stride, const double* h,
                                     int cols, std::size_t lo, std::size_t hi, double* w) noexcept;

}  // namespace tpmshx::simd
