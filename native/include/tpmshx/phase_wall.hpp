#pragma once
#include "tpmshx/geometry.hpp"
#include <atomic>

namespace tpmshx::geometry {
using Point = std::array<double, 3>;
using Matrix = std::array<Point, 3>;

struct PhaseGridView {
    Topology topology;
    Shape shape;
    Point box;
    // C order. Each node has three phases and three gradient rows.
    ArrayView<const double> phase, jacobian, cell, wall;
    double delta, radius, t_min, eps_g, g_max, constant_k, constant_t;
    int iterations;
    void validate() const;
};

struct PhaseSample {
    Point p{};
    Matrix j{};
    double cell{}, wall{}, q{};
    Point gradient{};
};

struct WallSample {
    PhaseSample source;
    Point foot;
    double distance, thickness, residual, tangent;
    bool resolved;
    double low() const { return distance + thickness * 0.5; }
    double high() const { return distance - thickness * 0.5; }
};

PhaseSample phase_at(const PhaseGridView& grid, const Point& x);
WallSample wall_at(const PhaseGridView& grid, const Point& x);
void sample_phase(const PhaseGridView& grid, ArrayView<const double> xyz, ArrayView<double> result,
                  std::size_t columns, std::size_t threads, const std::atomic<bool>* cancel);
}  // namespace tpmshx::geometry
