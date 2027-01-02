#include "adjoint/state.hpp"
#include "solver_plane_input.hpp"
#include "solver_volume_input.hpp"
#include <nanobind/stl/array.h>
#include <nanobind/stl/map.h>
#include <nanobind/stl/string.h>
#include <nanobind/stl/vector.h>
#include <algorithm>
#include <cmath>
#include <set>

namespace tpmshx::bindings {
namespace {
namespace ad = tpmshx::adjoint;
struct Cancel {
    std::atomic<bool> flag{false};
};
template <class T> T get(nb::dict d, const char *key, T fallback) {
    if (!d.contains(key))
        return fallback;
    nb::handle value = d[key];
    return nb::cast<T>(value, false);
}
void validate(bool test, const char *message) {
    if (!test)
        throw nb::value_error(message);
}
void read_options(ad::Options &o, nb::dict options, nb::list objectives, bool plane) {
    const std::set<std::string> known{"backend",       "rtol",       "max_steps",    "memory_bytes",
                                      "return_fields", "replay_tol", "branch_policy", "preconditioner"};
    for (auto item : options)
        validate(known.count(nb::cast<std::string>(item.first)) != 0, "unknown adjoint option");
    o.backend = get(options, "backend", o.backend);
    o.rtol = get(options, "rtol", o.rtol);
    o.max_steps = get(options, "max_steps", o.max_steps);
    o.replay_tol = get(options, "replay_tol", o.replay_tol);
    o.memory_bytes = get(options, "memory_bytes", o.memory_bytes);
    o.return_fields = get(options, "return_fields", false);
    o.branch_policy = get(options, "branch_policy", o.branch_policy);
    if (options.contains("preconditioner"))
        validate(nb::try_cast(options["preconditioner"], o.preconditioner, false) && o.valid_preconditioner(),
                 "invalid adjoint preconditioner");
    validate(o.backend == "auto" || o.backend == "fgmres" || o.backend == "lu", "invalid adjoint backend");
    validate(o.branch_policy == "one_sided" || o.branch_policy == "reject", "invalid branch policy");
    validate(o.replay_tol > 0. && o.replay_tol <= 1.e-10 && o.rtol > 0. && o.rtol <= 1.e-10 && o.max_steps >= 1 &&
                 o.max_steps <= 2000,
             "invalid adjoint tolerances or budget");
    validate(objectives.size() > 0 && objectives.size() <= 8, "expected 1 to 8 objectives");
    std::set<std::string> ids;
    for (auto item : objectives) {
        const auto d = nb::cast<nb::dict>(item);
        ad::Objective obj;
        obj.id = nb::cast<std::string>(d["id"]);
        validate(!obj.id.empty() && obj.id.size() <= 128 && obj.id.find('\0') == std::string::npos &&
                     ids.insert(obj.id).second,
                 "duplicate or invalid objective id");
        bool nonzero = false;
        for (auto [key, value] : nb::cast<nb::dict>(d["weights"])) {
            const auto name = nb::cast<std::string>(key);
            auto it = std::find(ad::metric_names.begin(), ad::metric_names.end(), name);
            validate(it != ad::metric_names.end(), "unknown metric");
            const double w = nb::cast<double>(value);
            validate(std::isfinite(w), "nonfinite objective weight");
            obj.weights[it - ad::metric_names.begin()] = w;
            nonzero = nonzero || w != 0.;
        }
        validate(nonzero, "empty objective");
        for (size_t k = 0; k < ad::metric_names.size(); ++k)
            if (obj.id == ad::metric_names[k]) {
                validate(obj.weights[k] == 1. && std::count(obj.weights.begin(), obj.weights.end(), 0.) == 6,
                         "reserved metric id");
                obj.unit = k < 2 || k == 6 ? (plane ? "W/m" : "W") : k < 4 ? "Pa" : "K";
            }
        if (obj.unit.empty())
            obj.unit = get(d, "unit", std::string{});
        validate(!obj.unit.empty(), "weighted objective requires unit");
        o.objectives.push_back(std::move(obj));
    }
}
nb::dict box_fields(const ad::Fields &fields, nb::tuple shape) {
    nb::dict d;
    const auto from = nb::module_::import_("numpy").attr("frombuffer");
    for (const auto &[key, v] : fields) {
        d[key.c_str()] =
            from(nb::bytes(v.data(), v.size() * sizeof(double)), "float64").attr("reshape")(shape).attr("copy")();
    }
    return d;
}
nb::dict call(nb::dict prepared, nb::dict controls, nb::list objectives, nb::dict options, Cancel *cancel) {
    const bool plane = !prepared.contains("shape");
    ad::Options o;
    if (cancel)
        o.cancel = &cancel->flag;
    read_options(o, options, objectives, plane);
    o.fixed_mass = nb::cast<std::array<bool, 2>>(controls["fixed_mass"], false);
    o.sou = get(controls, "second_order_upwind", plane);
    o.benchmark = get(controls, "controlled_benchmark", false);
    const auto threads = get<size_t>(controls, "cpu_threads", 1);
    validate(threads > 0 && threads <= 64, "invalid CPU thread limit");
    o.source = get(prepared, "adjoint_source", std::string("prepared"));
    const auto widths = nb::cast<nb::tuple>(prepared["widths"]);
    validate(widths.size() == (plane ? 2u : 3u), "invalid width count");
    std::vector<size_t> shape;
    for (auto w : widths)
        shape.push_back(nb::cast<Input>(w, false).size());
    if (o.source != "prepared") {
        validate(o.source == "test_perturbation_v1" || o.source == "geometry_surrogate_v1",
                 "invalid adjoint source");
        for (auto [key, value] : nb::cast<nb::dict>(prepared["adjoint_fields"])) {
            const auto array = nb::cast<Input>(value, false);
            validate(dimensions(array) == shape && !(reinterpret_cast<uintptr_t>(array.data()) % alignof(double)),
                     "expected aligned physical float64 field");
            o.overrides.emplace(nb::cast<std::string>(key),
                                ad::Values(array.data(), array.data() + array.size()));
        }
        if (o.source == "test_perturbation_v1")
            o.u_shift = get(prepared, "test_u_shift", std::array<double, 2>{});
        else
            for (size_t i = 0; i < 10; ++i)
                validate(o.overrides.count(ad::field_names[i]) != 0,
                         "surrogate requires all ten physical fields");
        o.values_only = get(prepared, "values_only", false);
    } else
        validate(!prepared.contains("adjoint_fields") && !prepared.contains("test_u_shift") &&
                     !prepared.contains("values_only"),
                 "field overrides require a research source");

    const auto identity = nb::module_::import_("tm1.solvers.adjoint").attr("_identity");
    const auto settings = identity(nb::make_tuple(controls, objectives, options));
    const auto primal = identity(nb::make_tuple(prepared, controls));
    ad::Output result;
    size_t variables = 0;
    try {
        if (cancel && cancel->flag.load()) {
            result.status = "cancelled";
            result.reason = "cancel requested";
        } else if ((plane && !o.sou) || (!plane && !get(prepared, "solve_b", true))) {
            result.status = "unsupported_mode";
            result.reason = plane ? "2D requires second-order momentum" : "two active fluids required";
        } else if (plane) {
            PlaneInput holder(prepared, controls);
            const stages::PlaneControl host{"adjoint", nullptr, threads, {}};
            stages::SavedPlaneRun stage(holder.saved, holder.request, host, nullptr);
            Full2DProblem data{};
            Full2DControl c{};
            stage.adjoint_input(data, c);
            const auto design = nb::cast<nb::dict>(prepared["design"]);
            for (size_t j = 0; j < 2; ++j) {
                const auto &drag = holder.prepared.sides[j].drag_evidence;
                o.plane_sk[j] = drag.scale_permeability;
                if (data.spatial_geometry && data.sides[j].hx_area.size) {
                    auto sf = nb::cast<Input>(design[j ? "forchheimer_scale_B" : "forchheimer_scale_A"], false);
                    o.plane_sf[j].assign(sf.data(), sf.data() + sf.size());
                } else
                    o.plane_sf[j] = {drag.scale_forchheimer};
            }
            nb::gil_scoped_release release;
            variables = o.check_budget(data.grid, {data.sides[0].outlet_geometry, data.sides[1].outlet_geometry},
                                       {data.sides[0].fluid == Fluid::air, data.sides[1].fluid == Fluid::air});
            result = ad::solve(data, c, o);
        } else {
            VolumeInputHolder holder(prepared, controls);
            const stages::VolumeHostControl host{"adjoint", nullptr, threads, {}};
            stages::SavedVolumeRun stage(holder.saved, holder.request, host, nullptr);
            Full3DInput data{};
            Full3DControl c{};
            stage.adjoint_input(data, c);
            nb::gil_scoped_release release;
            variables = o.check_budget(data.geometry.grid, {data.a.outlet_opening, data.b.outlet_opening},
                                       {data.a.fluid == Fluid::air, data.b.fluid == Fluid::air});
            result = ad::solve(data, c, o);
        }
    } catch (const ad::Failure &e) {
        result.status = e.status;
        result.reason = e.reason;
    } catch (const std::bad_alloc &) {
        result.status = "resource_limit";
    } catch (const stages::PlaneError &e) {
        result.status = "unsupported_mode";
        result.reason = e.what();
    } catch (const stages::VolumeError &e) {
        result.status = "unsupported_mode";
        result.reason = e.what();
    }
    result.prepare_for_export(o.values_only);
    result.meta["preconditioner"] = o.preconditioner;
    if (variables && result.diagnostics.count("dof_B")) {
        result.diagnostics["max_flow_dof_per_side"] = o.max_flow_dof_per_side;
        result.diagnostics["variables"] = static_cast<double>(variables);
    }
    nb::dict answer, gradients, units;
    const auto extent = nb::tuple(nb::cast(shape));
    answer["abi"] = 1;
    answer["status"] = result.status;
    answer["reason"] = result.reason;
    answer["shape"] = extent;
    answer["source"] = o.source;
    answer["settings_sha256"] = settings;
    answer["primal_id"] = primal;
    answer["values"] = result.values;
    answer["meta"] = result.meta;
    answer["has_partial_gradient"] = result.has_partial_gradient;
    for (const auto &obj : o.objectives)
        units[obj.id.c_str()] = obj.unit;
    answer["units"] = units;
    for (const auto &[id, fields] : result.gradients)
        gradients[id.c_str()] = box_fields(fields, extent);
    answer["gradients"] = gradients;
    answer["partial_u_in"] = result.partial;
    answer["partial_reference"] = result.partial_reference;
    const auto diagnostics = nb::cast<nb::dict>(nb::cast(result.diagnostics));
    diagnostics["branch_fingerprint"] = result.branches;
    diagnostics["active_fingerprint"] = result.active;
    answer["diagnostics"] = diagnostics;
    answer["fields"] = box_fields(result.fields, extent);
    return answer;
}
} // namespace
void bind_adjoint(nb::module_ &module) {
    using namespace nb::literals;
    nb::class_<Cancel>(module, "AdjointCancel").def(nb::init<>()).def("cancel", [](Cancel &token) {
        token.flag.store(true, std::memory_order_relaxed);
    });
    module.def("adjoint_v1", &call, "prepared"_a, "controls"_a, "objectives"_a, "options"_a,
               "cancel"_a.none() = nb::none());
}
} // namespace tpmshx::bindings
