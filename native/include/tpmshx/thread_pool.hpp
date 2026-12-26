#pragma once

#include <algorithm>
#include <atomic>
#include <condition_variable>
#include <cstddef>
#include <cstdint>
#include <exception>
#include <mutex>
#include <thread>
#include <vector>

#if defined(_MSC_VER) && (defined(_M_X64) || defined(_M_IX86))
#include <immintrin.h>
#elif defined(__x86_64__) || defined(__i386__)
#include <immintrin.h>
#endif

namespace tpmshx {

namespace detail {
inline void cpu_pause() noexcept {
#if defined(_MSC_VER) && (defined(_M_X64) || defined(_M_IX86))
    _mm_pause();
#elif defined(__x86_64__) || defined(__i386__)
    _mm_pause();
#elif defined(__aarch64__) || defined(_M_ARM64)
#if defined(_MSC_VER)
    __yield();
#else
    asm volatile("yield" ::: "memory");
#endif
#else
    std::this_thread::yield();
#endif
}
}  // namespace detail

// Low-latency persistent C++17 worker pool with zero external runtime
// dependencies (compatible with Windows MSVC and macOS AppleClang).
// Uses generation-counter atomic dispatch with bounded spin-before-sleep
// so tightly spaced multigrid / Krylov barriers avoid OS wakeup overhead
// while idle threads consume zero CPU.
class ThreadPool {
public:
    explicit ThreadPool(std::size_t max_threads = 1) {
        resize(max_threads);
    }

    ~ThreadPool() {
        shutdown();
    }

    ThreadPool(const ThreadPool&) = delete;
    ThreadPool& operator=(const ThreadPool&) = delete;

    std::size_t thread_count() const noexcept {
        return workers_.size() + 1;
    }

    std::size_t reduction_partitions() const noexcept {
        return std::max(thread_count(), reduction_partitions_);
    }

    void resize(std::size_t requested_threads, std::size_t partitions = 0) {
        std::lock_guard<std::mutex> dlock(dispatch_mutex_);
        const std::size_t hw = std::max<std::size_t>(1, std::thread::hardware_concurrency());
        const std::size_t target = std::clamp<std::size_t>(requested_threads, 1, hw);
        reduction_partitions_ = std::min(hw, partitions);
        const std::size_t target_workers = target > 1 ? target - 1 : 0;
        if (target_workers == workers_.size()) return;
        shutdown_locked();
        if (target_workers == 0) return;
        stopping_.store(false, std::memory_order_release);
        workers_.reserve(target_workers);
        for (std::size_t i = 0; i < target_workers; ++i) {
            workers_.emplace_back([this] { worker_loop(); });
        }
    }

    // Execute fn(chunk_begin, chunk_end, chunk_index) across [begin, end).
    // Falls back to serial execution when work is small, pool has 1 thread,
    // or called recursively from inside a worker of the same pool.
    template <class Func>
    void parallel_for_chunks(std::size_t begin, std::size_t end,
                             std::size_t min_chunk_size, Func&& fn, bool independent = false) {
        if (end <= begin) return;
        const std::size_t total = end - begin;
        const std::size_t threads = thread_count();
        if (threads <= 1 || total <= min_chunk_size || active_pool_ == this) {
            fn(begin, end, std::size_t{0});
            return;
        }
        const std::size_t max_chunks = std::max<std::size_t>(1, total / std::max<std::size_t>(1, min_chunk_size));
        const std::size_t num_chunks = std::min<std::size_t>(threads, max_chunks);
        if (num_chunks <= 1) {
            fn(begin, end, std::size_t{0});
            return;
        }

        std::lock_guard<std::mutex> dlock(dispatch_mutex_);
        const std::size_t active_threads = workers_.size() + 1;
        if (active_threads <= 1) {
            fn(begin, end, std::size_t{0});
            return;
        }
        const std::size_t clamped_chunks = independent ? max_chunks : std::min(active_threads, max_chunks);
        if (clamped_chunks <= 1) {
            fn(begin, end, std::size_t{0});
            return;
        }

        using FnType = std::decay_t<Func>;
        const FnType* fn_ptr = &fn;
        auto invoker = [](const void* ctx, std::size_t c_begin, std::size_t c_end, std::size_t c_idx) {
            (*static_cast<const FnType*>(ctx))(c_begin, c_end, c_idx);
        };

        Job job;
        job.begin = begin;
        job.total = total;
        job.num_chunks = clamped_chunks;
        job.ctx = fn_ptr;
        job.invoke = invoker;
        current_job_ = &job;
        remaining_.store(clamped_chunks, std::memory_order_relaxed);
        tickets_.store(static_cast<std::ptrdiff_t>(clamped_chunks), std::memory_order_release);
        const std::uint64_t next_gen = generation_.load(std::memory_order_relaxed) + 1;
        generation_.store(next_gen, std::memory_order_seq_cst);

        if (sleeping_workers_.load(std::memory_order_seq_cst) > 0) {
            std::lock_guard<std::mutex> lk(sleep_mutex_);
            sleep_cv_.notify_all();
        }

        // Caller participates immediately.
        run_job(true);
        for (int spin = 0; spin < 4096; ++spin) {
            if (remaining_.load(std::memory_order_acquire) == 0) break;
            detail::cpu_pause();
        }
        if (remaining_.load(std::memory_order_acquire) != 0) {
            std::unique_lock<std::mutex> lk(done_mutex_);
            done_cv_.wait(lk, [&] { return remaining_.load(std::memory_order_acquire) == 0; });
        }
        current_job_ = nullptr;
        if (job.exception) {
            std::rethrow_exception(job.exception);
        }
    }

    template <class Func>
    void parallel_for(std::size_t begin, std::size_t end,
                      std::size_t min_chunk_size, Func&& fn) {
        parallel_for_chunks(begin, end, min_chunk_size,
            [&](std::size_t c_begin, std::size_t c_end, std::size_t) {
                fn(c_begin, c_end);
            });
    }

    // Deterministic parallel reduction: computes one partial value per chunk
    // and reduces chunks in fixed index order [0..num_chunks-1].
    template <class T, class MapChunk, class Reduce>
    T parallel_reduce(std::size_t begin, std::size_t end,
                      std::size_t min_chunk_size, T identity,
                      MapChunk&& map_chunk, Reduce&& reduce) {
        if (end <= begin) return identity;
        const std::size_t total = end - begin;
        if (thread_count() <= 1 || total <= min_chunk_size || active_pool_ == this) {
            return map_chunk(begin, end);
        }
        const auto num_chunks = std::min(reduction_partitions(), total / std::max<std::size_t>(1, min_chunk_size));
        if (num_chunks <= 1) return map_chunk(begin, end);
        std::vector<T> partials(num_chunks, identity);
        // A paired solve can have fewer lanes than logical partitions.
        // Give each logical partition its own ticket. Unequal teams can then
        // distribute the remainder without changing any reduction boundary.
        parallel_for_chunks(0, num_chunks, 1, [&](std::size_t lo, std::size_t hi, std::size_t) {
            for (std::size_t i = lo; i < hi; ++i)
                partials[i] = map_chunk(begin + total * i / num_chunks, begin + total * (i + 1) / num_chunks);
        }, true);
        T acc = identity;
        for (std::size_t i = 0; i < num_chunks; ++i) {
            acc = reduce(acc, partials[i]);
        }
        return acc;
    }

    // Reduce [begin, end) over a fixed logical partition count independent of
    // physical thread count, so 1-thread and N-thread runs fold identically.
    template <class T, class MapChunk, class Reduce>
    static T deterministic_reduce(ThreadPool* pool, std::size_t begin, std::size_t end,
                                  std::size_t logical_chunks, T identity,
                                  MapChunk&& map_chunk, Reduce&& reduce) {
        if (end <= begin) return identity;
        const std::size_t total = end - begin;
        const std::size_t chunks = std::clamp<std::size_t>(logical_chunks, 1, total);
        if (chunks <= 1) return map_chunk(begin, end);
        if (pool && pool->thread_count() > 1) {
            std::vector<T> partials(chunks, identity);
            pool->parallel_for_chunks(0, chunks, 1, [&](std::size_t lo, std::size_t hi, std::size_t) {
                for (std::size_t i = lo; i < hi; ++i) {
                    partials[i] = map_chunk(begin + total * i / chunks, begin + total * (i + 1) / chunks);
                }
            }, true);
            T acc = identity;
            for (std::size_t i = 0; i < chunks; ++i) acc = reduce(acc, partials[i]);
            return acc;
        }
        T acc = identity;
        for (std::size_t i = 0; i < chunks; ++i) {
            acc = reduce(acc, map_chunk(begin + total * i / chunks, begin + total * (i + 1) / chunks));
        }
        return acc;
    }

private:
    struct Job {
        std::size_t begin = 0;
        std::size_t total = 0;
        std::size_t num_chunks = 0;
        const void* ctx = nullptr;
        void (*invoke)(const void*, std::size_t, std::size_t, std::size_t) = nullptr;
        std::mutex exc_mutex;
        std::exception_ptr exception;
    };

    void run_job(bool is_caller) noexcept {
        ThreadPool* prev = active_pool_;
        active_pool_ = this;
        // A positive ticket protects the stack job until this chunk completes.
        // A late worker can claim work from the next dispatch. It acquires the
        // new job pointer from that dispatch's release store to tickets_.
        while (tickets_.load(std::memory_order_relaxed) > 0) {
            const auto ticket = tickets_.fetch_sub(1, std::memory_order_acquire);
            if (ticket <= 0) break;
            Job* job = current_job_;
            const auto num_chunks = job->num_chunks;
            const auto idx = num_chunks - static_cast<std::size_t>(ticket);
            const auto begin = job->begin, total = job->total;
            const std::size_t c_begin = begin + (total * idx) / num_chunks;
            const std::size_t c_end = begin + (total * (idx + 1)) / num_chunks;
            try {
                job->invoke(job->ctx, c_begin, c_end, idx);
            } catch (...) {
                std::lock_guard<std::mutex> lock(job->exc_mutex);
                if (!job->exception) job->exception = std::current_exception();
            }
            // Never touch job after the release. The wait objects belong to the pool.
            if (remaining_.fetch_sub(1, std::memory_order_acq_rel) == 1 && !is_caller) {
                std::lock_guard<std::mutex> lk(done_mutex_);
                done_cv_.notify_one();
            }
        }
        active_pool_ = prev;
    }

    void worker_loop() {
        std::uint64_t seen_gen = generation_.load(std::memory_order_acquire);
        while (true) {
            // Bounded spin-wait (~40-80 us) to catch consecutive multigrid/Krylov barriers
            // without paying OS condition_variable sleep/wakeup latency.
            std::uint64_t gen = generation_.load(std::memory_order_acquire);
            if (gen == seen_gen && !stopping_.load(std::memory_order_acquire)) {
                for (int spin = 0; spin < 4096; ++spin) {
                    detail::cpu_pause();
                    gen = generation_.load(std::memory_order_acquire);
                    if (gen != seen_gen || stopping_.load(std::memory_order_acquire)) break;
                }
            }
            if (gen == seen_gen) {
                if (stopping_.load(std::memory_order_acquire)) return;
                sleeping_workers_.fetch_add(1, std::memory_order_seq_cst);
                {
                    std::unique_lock<std::mutex> lk(sleep_mutex_);
                    sleep_cv_.wait(lk, [&] {
                        return stopping_.load(std::memory_order_acquire)
                            || generation_.load(std::memory_order_seq_cst) != seen_gen;
                    });
                }
                sleeping_workers_.fetch_sub(1, std::memory_order_acq_rel);
                if (stopping_.load(std::memory_order_acquire)) return;
                gen = generation_.load(std::memory_order_acquire);
            }
            seen_gen = gen;
            run_job(false);
        }
    }

    void shutdown() {
        std::lock_guard<std::mutex> dlock(dispatch_mutex_);
        shutdown_locked();
    }

    void shutdown_locked() {
        if (workers_.empty()) return;
        stopping_.store(true, std::memory_order_release);
        {
            std::lock_guard<std::mutex> lk(sleep_mutex_);
            sleep_cv_.notify_all();
        }
        for (auto& w : workers_) {
            if (w.joinable()) w.join();
        }
        workers_.clear();
        stopping_.store(false, std::memory_order_release);
    }

    static inline thread_local ThreadPool* active_pool_ = nullptr;

    std::size_t reduction_partitions_ = 0;
    std::mutex dispatch_mutex_;
    std::vector<std::thread> workers_;
    std::atomic<std::uint64_t> generation_{0};
    Job* current_job_ = nullptr;
    std::atomic<std::ptrdiff_t> tickets_{0};
    std::atomic<std::size_t> remaining_{0};
    std::mutex done_mutex_;
    std::condition_variable done_cv_;
    std::atomic<std::size_t> sleeping_workers_{0};
    std::atomic<bool> stopping_{false};
    std::mutex sleep_mutex_;
    std::condition_variable sleep_cv_;
};

}  // namespace tpmshx
