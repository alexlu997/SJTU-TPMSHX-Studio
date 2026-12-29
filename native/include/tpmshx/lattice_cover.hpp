#pragma once

#include "tpmshx/phase_wall.hpp"
#include <vector>

namespace tpmshx::geometry {

// First three columns give a point in B. The last column gives its expected phase.
using CoverProbe = std::array<double, 4>;
using CoverRow = std::array<double, 12>;
using CoverBounds = std::array<double, 7>;

struct CoverOptions {
    // Uniform normal radius, Hessian upper bound, gradient lower bound,
    // half-thickness Lipschitz bound, remaining time and phase shift error.
    // The last entry encloses both signs of a constant half-wall perturbation.
    CoverBounds bounds;
    std::size_t boxes, bytes, depth, threads;
};

// Header, component rows and probe rows. All identifiers follow spatial order.
std::vector<CoverRow> lattice_cover(const PhaseGridView &grid, const CoverOptions &options,
                                    const std::vector<CoverProbe> &probes, const std::atomic<bool> *cancel);
} // namespace tpmshx::geometry
