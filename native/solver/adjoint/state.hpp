#pragma once
#include "tpmshx/full_2d.hpp"
#include "tpmshx/full_3d.hpp"
#include <algorithm>
#include <atomic>
#include <cstdint>
#include <map>

namespace tpmshx::adjoint {
using Values = std::vector<double>;
using View = ArrayView<const double>;
using Index = std::array<size_t, 3>;
using Fields = std::map<std::string, Values>;
using Numbers = std::map<std::string, double>;
inline View view(const Values &v) { return {v.data(), v.size()}; }
inline constexpr std::array<const char *, 14> field_names{
    "K",    "cF",   "eps_A", "eps_B",     "A0_A",      "A0_B",      "Dh_A",
    "Dh_B", "k_ss", "L",     "scale_F_A", "scale_F_B", "scale_K_A", "scale_K_B"};
inline constexpr std::array<const char *, 7> metric_names{
    "Q_adv_A", "Q_adv_B", "dP_A", "dP_B", "T_out_A", "T_out_B", "exchange_A_to_solid"};
struct Failure {
    std::string status, reason;
};
inline constexpr std::array<const char *, 10> reference_names{
    "L_ref",          "D_ref",     "side_A0_A", "side_Dh_A",      "reference_A0_A",
    "reference_Dh_A", "side_A0_B", "side_Dh_B", "reference_A0_B", "reference_Dh_B"};
struct Objective {
    std::string id, unit;
    std::array<double, 7> weights{};
};
struct Options {
    static constexpr size_t normal_flow_dof = 14000, normal_total_dof = 38000, normal_cells = 3456;
    std::string backend = "auto", branch_policy = "one_sided", source = "prepared";
    std::string preconditioner = "frozen";
    double replay_tol = 1e-10, rtol = 1e-11;
    int max_steps = 80;
    size_t memory_bytes = size_t(2) << 30;
    double max_flow_dof_per_side = 0.;
    size_t flow_dof_limit = normal_flow_dof, total_dof_limit = normal_total_dof, cell_limit = normal_cells;
    bool benchmark = false, return_fields = false, values_only = false, sou = false;
    std::array<bool, 2> fixed_mass{};
    std::array<Values, 2> plane_sf;
    std::array<double, 2> plane_sk{1., 1.}, u_shift{};
    Fields overrides;
    std::vector<Objective> objectives;
    const std::atomic<bool> *cancel = nullptr;
    bool valid_preconditioner() const {
        return preconditioner == "frozen" || preconditioner == "continuity_shift";
    }
    // Count MAC faces, pressure rows and open exits before the forward solve.
    size_t check_budget(const GridView &grid, std::array<View, 2> outlets, std::array<bool, 2> pressure_border) {
        constexpr size_t benchmark_limit = 27000;
        const auto max_cells = benchmark ? benchmark_limit : std::min(cell_limit, normal_cells);
        const auto max_flow = benchmark ? benchmark_limit : std::min(flow_dof_limit, normal_flow_dof);
        max_flow_dof_per_side = 0.;
        size_t cells = 1;
        for (const auto width : {grid.nx, grid.ny, grid.nz}) {
            if (!width)
                throw Failure{"unsupported_mode", "empty grid"};
            if (cells > max_cells / width)
                throw Failure{"resource_limit", "cell limit"};
            cells *= width;
        }
        size_t common = cells;
        for (const auto width : {grid.nx, grid.ny, grid.nz})
            common += cells - cells / width;
        size_t total = 3 * cells + (grid.nz == 1 ? 2 : 0);
        for (size_t j = 0; j < outlets.size(); ++j) {
            size_t flow = common + pressure_border[j];
            for (size_t i = 0; i < outlets[j].size; ++i)
                flow += outlets[j][i] > 0.;
            max_flow_dof_per_side = std::max(max_flow_dof_per_side, static_cast<double>(flow));
            if (flow > max_flow)
                throw Failure{"resource_limit", "flow DOF limit"};
            total += flow;
        }
        // The benchmark retains the ABI 1 cell and per-side limits.
        if (!benchmark && total > std::min(total_dof_limit, normal_total_dof))
            throw Failure{"resource_limit", "total DOF limit"};
        return total;
    }
    void poll() const {
        if (cancel && cancel->load(std::memory_order_relaxed))
            throw Failure{"cancelled", "cancel requested"};
        // ABI 1 must not solve with the frozen block for a different request.
        if (preconditioner != "frozen")
            throw Failure{"unsupported_mode", "ABI 1 supports only the frozen preconditioner"};
    }
};
struct Output {
    std::string status = "ok", reason;
    Index shape{};
    Numbers values, diagnostics;
    std::map<std::string, std::string> meta;
    Fields fields;
    std::map<std::string, Fields> gradients;
    std::map<std::string, std::array<double, 2>> partial;
    std::map<std::string, Numbers> partial_reference;
    std::uint64_t branches = 1469598103934665603ULL;
    std::uint64_t active = 1469598103934665603ULL;
    bool has_partial_gradient = false;
    void prepare_for_export(bool values_only) {
        meta["branch_fingerprint_str"] = std::to_string(branches);
        meta["active_fingerprint_str"] = std::to_string(active);
        if (status == "ok" && has_partial_gradient) {
            status = "linear_failed";
            reason = "incomplete adjoint gradient";
            values.clear();
        }
        if (status != "ok" || values_only) {
            gradients.clear();
            partial.clear();
            partial_reference.clear();
            has_partial_gradient = false;
        }
    }
};
struct Side {
    Fluid fluid{};
    int direction{};
    Index axes{};
    double tin{}, pin{}, u{}, taper = 1., pref{}, dispersion{}, split = .5;
    FluidProperties inlet{};
    std::array<double, 4> ratio{};
    std::array<Values, 3> widths, velocity, mass;
    Values opening, outlet, profile, slip_x, slip_z, p, rho, mu, hv, k, report;
    Values capacity_gradient;
    bool uses_true_h = false, has_pressure_border = false, local_pressure_transport = false;
    // Store the final energy fields in physical cell order.
    Values h, cp, kf_actual;
    std::string energy_relation = "integral_cp_T", pressure_source_flow = "inlet",
                pressure_source_nu = "inlet", pressure_source_h = "local", eos_backend = "model";
    bool exact_final = true;
    double mass_flow_set = 0.;
    bool air() const { return fluid == Fluid::air; }
    size_t physical(const Index &c, const Index &n, int face = -1) const {
        Index q{};
        for (size_t a = 0; a < 3; ++a)
            q[axes[a]] = c[a];
        if (direction % 2)
            q[axes[1]] = n[axes[1]] - 1 + (face == 1) - c[1];
        return (q[0] * (n[1] + (face >= 0 && axes[face] == 1)) + q[1]) * (n[2] + (face >= 0 && axes[face] == 2)) +
               q[2];
    }
};
struct State {
    GridView grid{};
    Index shape{};
    Topology topology{};
    bool plane = false, sou = false, strict = false, legacy = false, asymmetric = false, shooting = true;
    std::array<Side, 2> sides;
    std::array<Values, 3> t;
    std::array<Values, 14> field;
    double ref_length{}, ref_diameter{};
    size_t count() const { return shape[0] * shape[1] * shape[2]; }
};
Output solve(Full2DProblem, Full2DControl, const Options &);
Output solve(Full3DInput, Full3DControl, const Options &);
void evaluate(State &, const Options &, Output &);
} // namespace tpmshx::adjoint
