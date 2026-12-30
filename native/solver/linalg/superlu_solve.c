#include "linalg/superlu_hooks.h"

#include <limits.h>
#include <setjmp.h>
#include <stdint.h>

_Static_assert(sizeof(int_t) == sizeof(int), "qualified SuperLU uses 32-bit indices");

typedef union Allocation Allocation;
union Allocation {
#if defined(_MSC_VER)
    /* MSVC's C headers omit max_align_t; preserve CRT malloc's 8/16-byte
     * alignment on 32/64-bit targets when returning the payload. */
    _Alignas(2 * sizeof(void*)) unsigned char alignment;
#else
    max_align_t alignment;
#endif
    struct { Allocation* next; size_t bytes; } value;
};

typedef struct {
    jmp_buf jump;
    int armed, status, rowwise;
    const tpmshx_superlu_colamd* ordering;
    Allocation* blocks;
    size_t live_blocks, live_bytes, peak_bytes, attempts;
    size_t byte_limit;
    tpmshx_lu* keep;
#ifdef TPMSHX_SUPERLU_TESTING
    const tpmshx_superlu_test_control* test;
#endif
    tpmshx_superlu_result* output;
} Context;

struct tpmshx_lu {
    Context memory;
    SuperMatrix lower, upper;
    int n, *col, *row;
};

#if defined(_MSC_VER)
#define TPMSHX_THREAD_LOCAL __declspec(thread)
#else
#define TPMSHX_THREAD_LOCAL _Thread_local
#endif
static TPMSHX_THREAD_LOCAL Context* active;

static void message(Context* context, const char* text, int line, const char* file) {
    const int size = snprintf(context->output->message, sizeof(context->output->message),
                              "%s at line %d in file %s", text, line, file);
    context->output->message_truncated = size < 0 || (size_t)size >= sizeof(context->output->message);
}

void tpmshx_superlu_abort_at(const char* text, int line, const char* file) {
    Context* context = active;
    /* Only our protected C caller may enter the private SuperLU API. */
    if (!context || !context->armed) abort();
    if (context->status == TPMSHX_SUPERLU_OK) context->status = TPMSHX_SUPERLU_ABORTED;
    message(context, text, line, file);
    longjmp(context->jump, 1);
}

void tpmshx_superlu_abort(const char* text) {
    tpmshx_superlu_abort_at(text, 0, "SuperLU");
}

void* tpmshx_superlu_malloc(size_t size) {
    Context* context = active;
    Allocation* block;
    if (!context || !context->armed) abort();
    ++context->attempts;
    if (size > SIZE_MAX-sizeof(Allocation)
        || (context->byte_limit && sizeof(Allocation)+size > context->byte_limit-context->live_bytes)
#ifdef TPMSHX_SUPERLU_TESTING
        || (context->test && context->test->fail_allocation == context->attempts)
#endif
    ) {
        context->status = TPMSHX_SUPERLU_ALLOCATION;
        tpmshx_superlu_abort("SuperLU allocation failed");
    }
    block = (Allocation*)malloc(sizeof(Allocation)+size);
    if (!block) {
        context->status = TPMSHX_SUPERLU_ALLOCATION;
        tpmshx_superlu_abort("SuperLU allocation failed");
    }
    block->value.bytes = sizeof(Allocation)+size;
    block->value.next = context->blocks;
    context->blocks = block;
    ++context->live_blocks;
    context->live_bytes += block->value.bytes;
    if (context->live_bytes > context->peak_bytes) context->peak_bytes = context->live_bytes;
    return block+1;
}

void tpmshx_superlu_free(void* pointer) {
    Context* context = active;
    Allocation** link;
    if (!pointer) return;
    if (!context || !context->armed) abort();
    for (link = &context->blocks; *link; link = &(*link)->value.next) {
        Allocation* block = *link;
        if ((void*)(block+1) != pointer) continue;
        *link = block->value.next;
        --context->live_blocks;
        context->live_bytes -= block->value.bytes;
        free(block);
        return;
    }
    tpmshx_superlu_abort("SuperLU attempted to free an unowned or already freed pointer");
}

static void release(Context* context) {
    while (context->blocks) {
        Allocation* block = context->blocks;
        context->blocks = block->value.next;
        --context->live_blocks;
        context->live_bytes -= block->value.bytes;
        free(block);
    }
}

/* Context lives in the outer C frame. This function's unchanged context
 * pointer is safe after longjmp; modified automatic solver descriptors are
 * never inspected on the failure return. No C++ destructor is bypassed. */
static int protected_solve(Context* context, int n, int nnz,
    const int* colptr, const int* rowind, double* values, double* x, int* perm_c, int* perm_r) {
    if (setjmp(context->jump)) return context->status;
    context->armed = 1;
    {
        NCformat column_store = {nnz, values, (int*)rowind, (int*)colptr};
        NRformat row_store = {nnz, values, (int*)rowind, (int*)colptr};
        DNformat rhs_store = {n, x};
        SuperMatrix matrix = {context->rowwise ? SLU_NR : SLU_NC, SLU_D, SLU_GE, n, n,
            context->rowwise ? (void*)&row_store : (void*)&column_store};
        SuperMatrix rhs = {SLU_DN, SLU_D, SLU_GE, n, 1, &rhs_store};
        SuperMatrix lower = {0}, upper = {0};
        superlu_options_t options;
        SuperLUStat_t statistics = {0};
        int_t info = 0;
        set_default_options(&options);
        options.ColPerm = COLAMD;
        options.DiagPivotThresh = 1.;
        options.IterRefine = NOREFINE;
        options.PrintStat = NO;
        StatInit(&statistics);
#ifdef TPMSHX_SUPERLU_TESTING
        if (context->test && context->test->abort_message) {
            if (context->test->abort_file)
                tpmshx_superlu_abort_at(context->test->abort_message, 1, context->test->abort_file);
            else ABORT(context->test->abort_message);
        }
#endif
        if (context->ordering) {
            const tpmshx_superlu_colamd* order = context->ordering;
            /* dgssv factors the NC view of the transpose for CSR input. */
            if (order->computed) {
                SuperMatrix transpose = {SLU_NC, SLU_D, SLU_GE, n, n, &column_store};
                get_perm_c(COLAMD, &transpose, perm_c);
                memcpy(order->computed, perm_c, (size_t)n * sizeof(*perm_c));
            }
            options.ColPerm = MY_PERMC;
        }
        dgssv(&options, &matrix, perm_c, perm_r, &lower, &upper, &rhs, &statistics, &info);
        context->output->info = (int)info;
        StatFree(&statistics);
        if (!info && context->keep) {
            context->keep->lower = lower;
            context->keep->upper = upper;
            return context->status;
        }
        if (lower.Store) Destroy_SuperNode_Matrix(&lower);
        if (upper.Store) Destroy_CompCol_Matrix(&upper);
    }
    return context->status;
}

static int solve_sparse(Context* context, int rowwise,
    int n, int nnz, const int* colptr, const int* rowind, double* values,
    double* x, int* perm_c, int* perm_r, tpmshx_superlu_result* result) {
    int status;
    if (!result) return TPMSHX_SUPERLU_INVALID_ARGUMENT;
    memset(result, 0, sizeof(*result));
    if (active) {
        snprintf(result->message, sizeof(result->message), "SuperLU solve is not reentrant on one thread");
        return TPMSHX_SUPERLU_REENTRANT;
    }
    if (n <= 0 || n == INT_MAX || nnz <= 0 || !colptr || !rowind || !values || !x || !perm_c || !perm_r
        || colptr[0] != 0 || colptr[n] != nnz) {
        snprintf(result->message, sizeof(result->message), "invalid SuperLU sparse arguments");
        return TPMSHX_SUPERLU_INVALID_ARGUMENT;
    }
    if (context->ordering) {
        const int* saved = context->ordering->saved;
        int* computed = context->ordering->computed;
        if ((saved != NULL) == (computed != NULL) || perm_c == perm_r || saved == perm_c || saved == perm_r
            || computed == perm_c || computed == perm_r) {
            snprintf(result->message, sizeof(result->message), "COLAMD needs one separate saved or computed buffer");
            return TPMSHX_SUPERLU_INVALID_ARGUMENT;
        }
        if (saved) {
            /* DOFACT sets perm_r before pivoting, so it can mark used indices here. */
            memset(perm_r, 0, (size_t)n * sizeof(*perm_r));
            for (int i = 0; i < n; ++i) {
                const int col = saved[i];
                if (col < 0 || col >= n || perm_r[col]) {
                    snprintf(result->message, sizeof(result->message), "invalid saved COLAMD permutation");
                    return TPMSHX_SUPERLU_INVALID_ARGUMENT;
                }
                perm_r[col] = 1;
                perm_c[i] = col;
            }
        }
    }
    context->output = result;
    context->rowwise = rowwise;
    active = context;
    status = protected_solve(context, n, nnz, colptr, rowind, values, x, perm_c, perm_r);
    release(context);
    context->armed = 0;
    active = NULL;
    result->allocation_attempts = context->attempts;
    result->peak_bytes = context->peak_bytes;
    result->outstanding_blocks = context->live_blocks;
    result->outstanding_bytes = context->live_bytes;
    return status;
}

void tpmshx_lu_free(tpmshx_lu* factor) {
    if (!factor) return;
    release(&factor->memory);
    free(factor);
}

int tpmshx_lu_factor(int n, int nnz, const int* ptr, const int* idx, double* values,
    size_t max_nnz, size_t max_bytes, tpmshx_lu** out, size_t* fill, tpmshx_superlu_result* result) {
    size_t base;
    tpmshx_lu* f;
    Context* c;
    int status;
    if (!out || !result || !fill) return TPMSHX_SUPERLU_INVALID_ARGUMENT;
    *out = NULL;
    *fill = 0;
    memset(result, 0, sizeof(*result));
    if (active) return TPMSHX_SUPERLU_REENTRANT;
    if (n <= 0 || n > 27000 || nnz <= 0 || !ptr || !idx || !values ||
        ptr[0] != 0 || ptr[n] != nnz) return TPMSHX_SUPERLU_INVALID_ARGUMENT;
    base = sizeof(*f) + (size_t)n * (2*sizeof(int) + sizeof(double));
    if (base >= max_bytes || (size_t)nnz > max_nnz) return TPMSHX_SUPERLU_ALLOCATION;
    for (int j = 0; j < n; ++j) {
        if (ptr[j+1] < ptr[j] || ptr[j+1] > nnz) return TPMSHX_SUPERLU_INVALID_ARGUMENT;
        for (int k = ptr[j]; k < ptr[j+1]; ++k)
            if (idx[k] < 0 || idx[k] >= n || (k > ptr[j] && idx[k] <= idx[k-1]))
                return TPMSHX_SUPERLU_INVALID_ARGUMENT;
    }
    f = (tpmshx_lu*)calloc(1, base);
    if (!f) return TPMSHX_SUPERLU_ALLOCATION;
    f->n = n;
    f->col = (int*)(f+1);
    f->row = f->col+n;
    c = &f->memory;
    c->byte_limit = max_bytes-base;
    c->keep = f;
    c->output = result;
    active = c;
    status = protected_solve(c, n, nnz, ptr, idx, values, (double*)(f->row+n), f->col, f->row);
    active = NULL;
    c->armed = 0;
    c->output = NULL;
    result->peak_bytes = base+c->peak_bytes;
    result->allocation_attempts = c->attempts;
    if (status == TPMSHX_SUPERLU_OK && !result->info) {
        *fill = (size_t)((SCformat*)f->lower.Store)->nnz + (size_t)((NCformat*)f->upper.Store)->nnz;
        if (*fill <= max_nnz) {
            result->outstanding_bytes = base+c->live_bytes;
            result->outstanding_blocks = 1+c->live_blocks;
            *out = f;
            return status;
        }
        status = TPMSHX_SUPERLU_ALLOCATION;
    }
    tpmshx_lu_free(f);
    return status;
}

static int protected_backsolve(Context* c, tpmshx_lu* f, int count, double* rhs) {
    if (setjmp(c->jump)) return c->status;
    c->armed = 1;
    {
        DNformat store = {f->n, rhs};
        SuperMatrix b = {SLU_DN, SLU_D, SLU_GE, f->n, count, &store};
        SuperLUStat_t stat = {0};
        int info = 0;
        StatInit(&stat);
        dgstrs(NOTRANS, &f->lower, &f->upper, f->col, f->row, &b, &stat, &info);
        c->output->info = info;
        StatFree(&stat);
    }
    return c->status;
}

int tpmshx_lu_solve_many(tpmshx_lu* factor, int count, double* rhs, size_t max_bytes,
                         tpmshx_superlu_result* result) {
    Context c = {0};
    int status;
    if (!result || !factor || !rhs || count <= 0 || count > INT_MAX/factor->n)
        return TPMSHX_SUPERLU_INVALID_ARGUMENT;
    memset(result, 0, sizeof(*result));
    if (active) return TPMSHX_SUPERLU_REENTRANT;
    if (!max_bytes) return TPMSHX_SUPERLU_ALLOCATION;
    c.output = result;
    c.byte_limit = max_bytes;
    active = &c;
    status = protected_backsolve(&c, factor, count, rhs);
    active = NULL;
    release(&c);
    result->peak_bytes = c.peak_bytes;
    result->allocation_attempts = c.attempts;
    return status;
}

int tpmshx_superlu_solve_csc(
    int n, int nnz, const int* colptr, const int* rowind, double* values,
    double* x, int* perm_c, int* perm_r, tpmshx_superlu_result* result) {
    Context context = {0};
    return solve_sparse(&context, 0, n, nnz, colptr, rowind, values, x, perm_c, perm_r, result);
}

int tpmshx_superlu_solve_csr(
    int n, int nnz, const int* rowptr, const int* colind, double* values,
    double* x, int* perm_c, int* perm_r, tpmshx_superlu_result* result) {
    return tpmshx_superlu_solve_csr_colamd(n, nnz, rowptr, colind, values, x, perm_c, perm_r, NULL, result);
}

int tpmshx_superlu_solve_csr_colamd(
    int n, int nnz, const int* rowptr, const int* colind, double* values,
    double* x, int* perm_c, int* perm_r, const tpmshx_superlu_colamd* ordering,
    tpmshx_superlu_result* result) {
    Context context = {0};
    context.ordering = ordering;
    return solve_sparse(&context, 1, n, nnz, rowptr, colind, values, x, perm_c, perm_r, result);
}

#ifdef TPMSHX_SUPERLU_TESTING
int tpmshx_superlu_test_solve_csc(
    int n, int nnz, const int* colptr, const int* rowind, double* values,
    double* x, int* perm_c, int* perm_r,
    const tpmshx_superlu_test_control* control, tpmshx_superlu_result* result) {
    Context context = {0};
    context.test = control;
    return solve_sparse(&context, 0, n, nnz, colptr, rowind, values, x, perm_c, perm_r, result);
}

int tpmshx_superlu_test_solve_csr(
    int n, int nnz, const int* rowptr, const int* colind, double* values,
    double* x, int* perm_c, int* perm_r,
    const tpmshx_superlu_test_control* control, tpmshx_superlu_result* result) {
    return tpmshx_superlu_test_solve_csr_colamd(n, nnz, rowptr, colind, values, x,
        perm_c, perm_r, NULL, control, result);
}

int tpmshx_superlu_test_solve_csr_colamd(
    int n, int nnz, const int* rowptr, const int* colind, double* values,
    double* x, int* perm_c, int* perm_r, const tpmshx_superlu_colamd* ordering,
    const tpmshx_superlu_test_control* control, tpmshx_superlu_result* result) {
    Context context = {0};
    context.test = control;
    context.ordering = ordering;
    return solve_sparse(&context, 1, n, nnz, rowptr, colind, values, x, perm_c, perm_r, result);
}
#endif
