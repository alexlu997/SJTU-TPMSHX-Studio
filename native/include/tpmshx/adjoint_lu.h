#pragma once
#include "tpmshx/superlu_solve.h"

#ifdef __cplusplus
extern "C" {
#endif
typedef struct tpmshx_lu tpmshx_lu;

/* The caller owns the factor. It borrows the CSC arrays only during factorization.
 * Each RHS occupies one column of n doubles. Do not share a factor concurrently. */
int tpmshx_lu_factor(int n, int nnz, const int *ptr, const int *idx, double *values, size_t max_nnz,
                     size_t max_bytes, tpmshx_lu **out, size_t *fill, tpmshx_superlu_result *result);
int tpmshx_lu_solve_many(tpmshx_lu *factor, int count, double *rhs, size_t max_bytes,
                         tpmshx_superlu_result *result);
void tpmshx_lu_free(tpmshx_lu *factor);
#ifdef __cplusplus
}
#endif
