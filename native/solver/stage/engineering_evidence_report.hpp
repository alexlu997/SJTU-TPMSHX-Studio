#pragma once

#include "tpmshx/engineering_evidence.hpp"
#include "tpmshx/recorded_report.hpp"

#include <cmath>
#include <cstdint>
#include <string>

namespace tpmshx::stages {

inline result::stage::Report engineering_evidence_report(const tpmshx::EngineeringEvidence& ev) {
    using Report = result::stage::Report;
    auto finite_or_null = [](double v) -> Report {
        return std::isfinite(v) ? Report(v) : Report();
    };
    Report::Object sides;
    for (std::size_t s = 0; s < 2; ++s) {
        const auto& side = ev.sides[s];
        const char* key = s ? "B" : "A";
        if (!side.available) {
            sides.emplace(key, Report());
            continue;
        }
        Report::Object row{
            {"direction", static_cast<std::int64_t>(side.direction)},
            {"core_volume_m3", finite_or_null(side.core_volume)},
            {"wetted_area_m2", finite_or_null(side.wetted_area)},
            {"flow_length_m", finite_or_null(side.flow_length)},
            {"hydraulic_diameter_m", finite_or_null(side.hydraulic_diameter)},
            {"porosity", finite_or_null(side.porosity)},
            {"hv_volume_mean_W_m3K", finite_or_null(side.hv_volume_mean)},
            {"inlet_temperature_K", finite_or_null(side.inlet_temperature)},
            {"outlet_temperature_K", finite_or_null(side.outlet_temperature)},
            {"inlet_pressure_Pa", finite_or_null(side.inlet_pressure)},
            {"outlet_pressure_Pa", finite_or_null(side.outlet_pressure)},
            {"ref_temperature_K", finite_or_null(side.ref_temperature)},
            {"ref_pressure_Pa", finite_or_null(side.ref_pressure)},
            {"ref_properties_valid", side.ref_properties_valid},
            {"ref_rho_kg_m3", side.ref_properties_valid ? finite_or_null(side.ref_rho) : Report()},
            {"ref_mu_Pa_s", side.ref_properties_valid ? finite_or_null(side.ref_mu) : Report()},
            {"ref_k_W_mK", side.ref_properties_valid ? finite_or_null(side.ref_k) : Report()},
            {"ref_cp_J_kgK", side.ref_properties_valid ? finite_or_null(side.ref_cp) : Report()},
            {"ref_pr", side.ref_properties_valid ? finite_or_null(side.ref_pr) : Report()},
            {"max_enthalpy_valid", side.max_enthalpy_valid},
            {"max_enthalpy_span_J_kg", side.max_enthalpy_valid ? finite_or_null(side.max_enthalpy_span) : Report()},
        };
        sides.emplace(key, std::move(row));
    }
    Report flow_arrangement;
    const int max_dir = ev.dimension * 2;
    if (ev.sides[0].available && ev.sides[1].available
        && ev.sides[0].direction >= 0 && ev.sides[0].direction < max_dir
        && ev.sides[1].direction >= 0 && ev.sides[1].direction < max_dir) {
        if (ev.sides[0].direction == ev.sides[1].direction) {
            flow_arrangement = Report("parallel");
        } else if ((ev.sides[0].direction / 2) == (ev.sides[1].direction / 2)) {
            flow_arrangement = Report("counter");
        } else {
            flow_arrangement = Report("cross");
        }
    }
    return Report::Object{
        {"version", "engineering_h30_v1"},
        {"dimension", static_cast<std::int64_t>(ev.dimension)},
        {"flow_arrangement", std::move(flow_arrangement)},
        {"sides", std::move(sides)},
    };
}

}  // namespace tpmshx::stages
