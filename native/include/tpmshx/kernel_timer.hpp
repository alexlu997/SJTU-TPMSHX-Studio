#pragma once

// Define TPMSHX_KERNEL_TIMING only for diagnostics. Nested calls and concurrent lanes overlap.
#ifdef TPMSHX_KERNEL_TIMING
#include <atomic>
#include <chrono>
#include <cstdio>

namespace tpmshx::profile {
struct Counter {
    const char* name;
    std::atomic<long long> elapsed{0};
    std::atomic<unsigned long long> calls{0};
    explicit Counter(const char* label) : name(label) {}
    ~Counter() {
        std::fprintf(stderr, "kernel %s %llu %.3f ms\n", name, calls.load(), static_cast<double>(elapsed.load()) / 1e6);
    }
};

struct Timer {
    using Clock = std::chrono::steady_clock;
    Counter& counter;
    Clock::time_point start = Clock::now();
    explicit Timer(Counter& c) : counter(c) {}
    ~Timer() {
        counter.elapsed.fetch_add(std::chrono::duration_cast<std::chrono::nanoseconds>(Clock::now() - start).count(),
                                  std::memory_order_relaxed);
        counter.calls.fetch_add(1, std::memory_order_relaxed);
    }
};
}  // namespace tpmshx::profile
#define TPMSHX_TIMER(name) static ::tpmshx::profile::Counter count_##name(#name); \
    ::tpmshx::profile::Timer time_##name(count_##name)
#else
#define TPMSHX_TIMER(name) ((void)0)
#endif
