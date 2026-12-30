#pragma once
#include "tpmshx/full_2d.hpp"
#include "tpmshx/full_3d.hpp"
#include <atomic>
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
    std::string backend = "auto", branch_policy = "one_sided", source = "prepared";
    double replay_tol = 1e-10, rtol = 1e-11;
    int max_steps = 80;
    size_t memory_bytes = size_t(2) << 30;
    bool benchmark = false, return_fields = false, values_only = false, sou = false;
    std::array<bool, 2> fixed_mass{};
    std::array<Values, 2> plane_sf;
    std::array<double, 2> plane_sk{1., 1.}, u_shift{};
    Fields overrides;
    std::vector<Objective> objectives;
    const std::atomic<bool> *cancel = nullptr;
    void poll() const {
        if (cancel && cancel->load(std::memory_order_relaxed))
            throw Failure{"cancelled", "cancel requested"};
    }
};
struct Output {
    std::string status = "ok", reason;
    Index shape{};
    Numbers values, diagnostics;
    Fields fields;
    std::map<std::string, Fields> gradients;
    std::map<std::string, std::array<double, 2>> partial;
    std::map<std::string, Numbers> partial_reference;
    std::uint64_t branches = 1469598103934665603ULL;
    std::uint64_t active = 1469598103934665603ULL;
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
