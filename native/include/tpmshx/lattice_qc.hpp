#pragma once
#include "tpmshx/geometry.hpp"
#include <memory>

namespace tpmshx::geometry {
// Rows use 0 for A, 1 for B, and 2 for the solid.
class Connectivity {
public:
    using Row = std::array<double, 19>;
    static constexpr std::size_t DEFAULT_MAX_VOXELS = 64'000'000;
    static constexpr std::size_t OFFLINE_MAX_VOXELS = 512'000'000;
    Connectivity(Shape shape, Shape order, std::size_t byte_limit,
                 std::size_t voxel_limit = DEFAULT_MAX_VOXELS);
    ~Connectivity();
    void push(ArrayView<const std::uint8_t> mask, ArrayView<const double> openings);
    std::vector<Row> finish();
private:
    struct State;
    std::unique_ptr<State> state_;
};
}  // namespace tpmshx::geometry
