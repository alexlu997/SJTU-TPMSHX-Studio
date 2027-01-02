#include "adjoint/residual.hpp"

namespace tpmshx::adjoint {
void verify_replay(const Options &opt, Output &out) {
    auto &d = out.diagnostics;
    double replay = 0.;
    std::string worst;
    for (const auto &[name, v] : d) {
        if (name.rfind("replay_", 0) != 0 || name == "replay_defect")
            continue;
        if (!std::isfinite(v) || v < 0.)
            throw Failure{"primal_not_stationary", "invalid " + name};
        if (worst.empty() || v > replay) {
            worst = name;
            replay = v;
        }
    }
    d["replay_defect"] = replay;
    out.meta["worst_replay"] = worst;
    opt.poll();
    if (replay > opt.replay_tol)
        throw Failure{"primal_not_stationary", "final replay failed at " + worst};
}

void evaluate(State &state, const Options &opt, Output &out) {
    System sys(state, opt, out);
    sys.assemble();
    auto &d = out.diagnostics;
    d["strict"] = state.strict;
    d["sou"] = state.sou;
    d["legacy"] = state.legacy;
    verify_replay(opt, out);
    for (size_t k = 0; k < sys.metrics.size(); ++k)
        out.values[metric_names[k]] = sys.metrics[k].v;
    for (const auto &obj : opt.objectives) {
        double value = 0.;
        for (size_t k = 0; k < sys.metrics.size(); ++k)
            value += sys.metrics[k].v * obj.weights[k];
        if (!std::isfinite(value))
            throw Failure{"unsupported_mode", "nonfinite objective"};
        out.values[obj.id] = value;
    }
    if (!opt.values_only)
        linear(sys);
    opt.poll();
}
} // namespace tpmshx::adjoint
