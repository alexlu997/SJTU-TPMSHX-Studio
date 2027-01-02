#pragma once

#include "tpmshx/finite_volume.hpp"
#include <array>
#include <memory>
#include <vector>

namespace tpmshx {

inline constexpr double mac_projection_skip_tolerance = 1e-9;

struct MacProjectionInfo {
    bool skipped = false, used_bordered_lu = false;
    std::size_t cg_iterations = 0;
    double rhs_mean = 0, residual_relative = 0;
};
struct MacProjectionResult {
    std::array<std::vector<double>, 3> velocity;
    std::vector<double> potential;
    MacProjectionInfo info;
    double max_divergence = 0., flux_scale = 0.;
};

// Use positive rates along the flow direction. Require two fully open ports.
struct MacOutflow {
    double inlet = 0., outlet = 0.;
    double scale() const { return inlet / outlet; }
};
MacOutflow mac_outflow(const GridView& grid, int direction, ArrayView<const double> coefficient,
                       const std::array<std::vector<double>, 3>& velocity);

struct MacMassVjp {
    std::array<std::vector<double>, 3> velocity;
    std::vector<double> coefficient;
};
// Differentiate final mass with respect to raw velocity and cell epsilon*rho.
// The projection must use the same grid and the balanced copy of this velocity.
MacMassVjp mac_mass_vjp(const GridView& grid, int direction, ArrayView<const double> coefficient,
                        const std::array<std::vector<double>, 3>& velocity,
                        const MacProjectionResult& projection,
                        const std::array<std::vector<double>, 3>& mass_seed);

// Mean-zero Neumann fallback [[L,1],[1^T,0]] [phi,mu]=[D,0] using SuperLU.
std::vector<double> solve_mac_neumann_bordered(
    const GridView& grid, ArrayView<const double> divergence);

// Capacity-weighted staggered MAC velocity projection (used by true-h mass faces).
// Uses parallel StructuredPressureGmg PCG on a pinned SPD Laplacian (zero-mean
// shifted) with bordered SuperLU fallback for tiny grids.
class MacFaceProjector {
public:
    MacFaceProjector();
    ~MacFaceProjector();
    MacFaceProjector(const MacFaceProjector&) = delete;
    MacFaceProjector& operator=(const MacFaceProjector&) = delete;

    MacProjectionResult project_capacity_faces(
        const GridView& grid, ArrayView<const double> epsilon,
        ArrayView<const double> rho_cp,
        const std::array<ArrayView<const double>, 3>& velocity,
        std::size_t cpu_threads = 1);
private:
    struct Impl;
    std::unique_ptr<Impl> impl_;
};

}  // namespace tpmshx
