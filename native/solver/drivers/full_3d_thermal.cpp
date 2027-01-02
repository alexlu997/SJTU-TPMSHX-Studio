#include "tpmshx/kernel_timer.hpp"
#include "drivers/full_3d_internal.hpp"
#include "tpmshx/port_check.hpp"
#include "tpmshx/conservative_energy.hpp"
#include "tpmshx/model_coefficients.hpp"
#include "thermal/true_h_preparation.hpp"
#include "thermal/model_h_common.hpp"
#include "drivers/full_3d_thermal_controls.hpp"
#include "drivers/engineering_evidence_helper.hpp"

#include <utility>

namespace tpmshx::full3d_detail {

bool ThermalRun::use_relaxed_intermediate_thermal(std::size_t outer, double& prev_max_dt) const {
    prev_max_dt = std::numeric_limits<double>::infinity();
    const auto& g = input.geometry.grid;
    const std::size_t n = g.nx * g.ny * g.nz;
    if (n < 16384 || g.nz <= 1 || control.max_outer <= 1 || outer + 1 >= control.max_outer) return false;
    if (control.model_h_iterations.active()) return false;
    if (outer == 0) return true;
    if (outer == 1) {
        prev_max_dt = 10.0;
        return true;
    }
    if (result.outer.empty()) return false;
    const auto& dt = result.outer.back().temperature_change;
    prev_max_dt = std::max({dt[0], dt[1], dt[2]});
    if (!std::isfinite(prev_max_dt)) return false;
    if (prev_max_dt > 1.0) return true;
    // For true-h runs, keep intermediate thermal steps relaxed while the previous
    // outer update is still well above the outer tolerance and the extrapolated
    // next update remains above it.
    if (mode == Full3DThermalMode::true_h
        && prev_max_dt > 10.0 * control.outer_temperature_tolerance
        && result.outer.size() >= 2) {
        const auto& dt_prev = result.outer[result.outer.size() - 2].temperature_change;
        const double prev2_dt = std::max({dt_prev[0], dt_prev[1], dt_prev[2]});
        if (std::isfinite(prev2_dt) && prev2_dt > 0.) {
            const double ratio = std::clamp(prev_max_dt / prev2_dt, 0.05, 0.90);
            if (prev_max_dt * ratio > 0.8 * control.outer_temperature_tolerance) return true;
        }
    }
    return false;
}

void ThermalRun::initialize_side(std::size_t s) {
    const auto& g = input.geometry.grid;
    const auto n = g.nx * g.ny * g.nz;
    const auto& a = side(s);
    record_property_samples(result.property_sampling, s, -1, "initialize",
                            uses_co2_eos(a.fluid) ? "HEOS" : "model_resource", "inlet", "inlet", "scalar_evaluation",
                            {"density", "viscosity", "conductivity", "rho_cp", "dispersion"});
    conductivity[s].resize(n);
    rho_cp[s].assign(n, properties.inlet[s].rho * properties.inlet[s].cp);
    hv[s].assign(n, 0.);
    dispersion[s] = a.dispersion > 0.
        ? a.dispersion * properties.inlet[s].rho * properties.inlet[s].cp * std::abs(a.inlet_velocity) * input.geometry.reference_hydraulic_diameter : 0.;
    for (std::size_t p = 0; p < n; ++p) conductivity[s][p] = epsilon(s)[p] * properties.inlet[s].k + dispersion[s];
    if (input.geometry.asymmetric && !a.hx_area.size) {
        const auto& z = a.heat_transfer_geometry;
        ranges.property(s, "property", "inlet", "scalar-hv-property", {}, {&a.inlet_temperature, 1}, a.fluid == Fluid::air ? 6 : 15);
        std::size_t geometry_call = 0;
        auto coefficient = [&](double area, double diameter) {
            diameter = std::max(diameter, 1e-12);
            const double re = properties.inlet[s].rho * std::max(std::abs(a.inlet_velocity), 0.) * diameter
                / std::max(properties.inlet[s].mu, 1e-30);
            const char* layout = geometry_call++ ? "scalar-geometry-side" : "scalar-geometry-reference";
            auto raw = ranges.nu(s, "nu_raw", "inlet", layout, {});
            observe_range_value(raw, re, 0);
            merge_range_observation(result.range_observations, std::move(raw));
            auto source = ranges.nu(s, "nu", "inlet", layout, {});
            observe_range_value(source, std::max(re, 1.), 0);
            merge_range_observation(result.range_observations, std::move(source));
            const double nu = std::max(fluid_nusselt(a.fluid, input.topology, std::max(re, 1.), properties.inlet[s].pr,
                                                     input.geometry.reference_cell_length, diameter, a.sco2_nusselt_multiplier),
                                       nusselt_floor(a.fluid));
            return area * nu / diameter;
        };
        const double reference = coefficient(z[2], z[3]);
        hv_ratio[s] = reference > 0. ? coefficient(z[0], z[1]) / reference : 1.;
    }
}

void ThermalRun::initialize_temperature() {
    const auto& g = input.geometry.grid;
    const auto n = g.nx * g.ny * g.nz;
    temperature[0].assign(n, input.a.inlet_temperature);
    temperature[1].assign(n, input.b.inlet_temperature);
    temperature[2].assign(n, control.initial_solid_temperature.value_or(.5 * (input.a.inlet_temperature + input.b.inlet_temperature)));
}

void ThermalRun::heat_transfer(std::size_t s, bool warm) {
    if (!active(s)) return;
    const auto& a = side(s);
    const auto& geo = input.geometry;
    const auto& velocity = result.flow[s].velocity_real;
    const auto& g = geo.grid;
    const bool local = physics[s].local_heat_transfer(warm);
    const bool current_flow_pressure = physics[s].current_flow_pressure_heat_transfer();
    const bool observe_eos_nu = uses_co2_eos(a.fluid) && local;
    if (local && !uses_co2_eos(a.fluid))
        ranges.property(s, "property", "main", "real-cell(x,y,z)-hv-property",
                        {g.nx, g.ny, g.nz}, view(temperature[s]), a.fluid == Fluid::air ? 6 : 15);
    else
        ranges.property(s, "property", "main", "scalar-hv-property", {}, {&a.inlet_temperature, 1}, a.fluid == Fluid::air ? 6 : 15);
    auto raw_range = ranges.nu(s, "nu_raw", "main", "real-cell(x,y,z)-hv-speed", {g.nx, g.ny, g.nz});
    auto source_range = ranges.nu(s, "nu", "main", "real-cell(x,y,z)-hv-speed", {g.nx, g.ny, g.nz});
    auto pr_range = source_range;
    pr_range.view = "nu_pr";
    pr_range.bounds = model_coefficients::co2_nu_pr_range;
    auto& observation = result.nu_observations[s];
    if (observe_eos_nu) {
        observation = {};
        observation.available = true;
        observation.cells = hv[s].size();
        observation.pressure = a.inlet_pressure;
        observation.raw_min = observation.re_min = observation.pr_min = observation.temperature_min = std::numeric_limits<double>::infinity();
        observation.raw_max = observation.re_max = observation.pr_max = observation.temperature_max = -std::numeric_limits<double>::infinity();
    }
    if (local) properties.prefetch_parallel(s, temperature[s], control.enthalpy.cpu_threads);
    auto& pool = properties.pool;
    const bool use_prefetch = local && hv[s].size() >= 8192 && control.enthalpy.cpu_threads > 1;
    const bool parallel = pool.thread_count() > 1 && hv[s].size() >= 8192 && (!local || use_prefetch);
    auto init_nu_obs = [&](NuObservation& obs) {
        obs = {};
        if (!observe_eos_nu) return;
        obs.available = true;
        obs.cells = hv[s].size();
        obs.pressure = a.inlet_pressure;
        obs.raw_min = obs.re_min = obs.pr_min = obs.temperature_min = std::numeric_limits<double>::infinity();
        obs.raw_max = obs.re_max = obs.pr_max = obs.temperature_max = -std::numeric_limits<double>::infinity();
    };
    auto compute = [&](std::size_t lo, std::size_t hi, RangeObservation& raw,
                       RangeObservation& source, RangeObservation& pr_obs, NuObservation& nu_obs) {
        for (std::size_t p = lo; p < hi; ++p) {
            auto property = properties.inlet[s];
            if (local) property = parallel ? properties.sampled_values[s][p] : properties.sample(s, p, temperature[s]);
            if (current_flow_pressure) {
                const double absolute = result.flow[s].pressure_real[p];
                property.rho = absolute / (model_coefficients::envelope_r_air * temperature[s][p]);
            }
            const double speed = std::abs(std::sqrt(velocity[0][p] * velocity[0][p] + velocity[1][p] * velocity[1][p]
                                                    + velocity[2][p] * velocity[2][p])) + 1e-12;
            const auto diameter=a.hx_diameter.size?a.hx_diameter[p]:geo.hydraulic_diameter[p];
            const auto area=a.hx_area.size?a.hx_area[p]:geo.area_density[p];
            const double re = property.rho * speed * diameter / property.mu;
            observe_range_value(raw, re, p);
            observe_range_value(source, std::max(re, 1.), p);
            if (a.fluid == Fluid::co2) observe_range_value(pr_obs, property.pr, p);
            const double raw_nu = fluid_nusselt(a.fluid, input.topology, std::max(re, 1.), property.pr,
                                                geo.cell_length[p], diameter, a.sco2_nusselt_multiplier);
            const double nu = std::max(raw_nu, nusselt_floor(a.fluid));
            if (nu_obs.available) {
                nu_obs.floor_cells += raw_nu < nusselt_floor(a.fluid);
                nu_obs.raw_min = std::min(nu_obs.raw_min, raw_nu);
                nu_obs.raw_max = std::max(nu_obs.raw_max, raw_nu);
                nu_obs.re_min = std::min(nu_obs.re_min, re);
                nu_obs.re_max = std::max(nu_obs.re_max, re);
                nu_obs.pr_min = std::min(nu_obs.pr_min, property.pr);
                nu_obs.pr_max = std::max(nu_obs.pr_max, property.pr);
                nu_obs.temperature_min = std::min(nu_obs.temperature_min, temperature[s][p]);
                nu_obs.temperature_max = std::max(nu_obs.temperature_max, temperature[s][p]);
            }
            const double value = area * (nu * property.k / diameter);
            hv[s][p] = value * hv_ratio[s];
        }
    };
    if (parallel) {
        const auto lanes = pool.thread_count();
        std::vector<RangeObservation> raw(lanes, raw_range), source(lanes, source_range), pr_parts(lanes, pr_range);
        std::vector<NuObservation> nu_parts(lanes);
        for (auto& part : nu_parts) init_nu_obs(part);
        std::vector<std::exception_ptr> errors(lanes);
        pool.parallel_for_chunks(0, hv[s].size(), 4096, [&](std::size_t lo, std::size_t hi, std::size_t lane) {
            try { compute(lo, hi, raw[lane], source[lane], pr_parts[lane], nu_parts[lane]); }
            catch (...) { errors[lane] = std::current_exception(); }
        });
        // Combine chunk snapshots in index order. Strict comparisons keep the first index on ties.
        auto append = [](RangeObservation& all, const RangeObservation& part) {
            if (part.have_finite) {
                if (!all.have_finite || part.minimum < all.minimum) {
                    all.minimum = part.minimum;
                    all.minimum_index = part.minimum_index;
                }
                if (!all.have_finite || part.maximum > all.maximum) {
                    all.maximum = part.maximum;
                    all.maximum_index = part.maximum_index;
                }
                all.have_finite = true;
            }
            all.low += part.low;
            all.high += part.high;
            all.size += part.size;
            all.nonfinite += part.nonfinite;
        };
        for (std::size_t lane = 0; lane < lanes; ++lane) {
            if (errors[lane]) std::rethrow_exception(errors[lane]);
            append(raw_range, raw[lane]);
            append(source_range, source[lane]);
            if (a.fluid == Fluid::co2) append(pr_range, pr_parts[lane]);
            if (observe_eos_nu) {
                observation.floor_cells += nu_parts[lane].floor_cells;
                observation.raw_min = std::min(observation.raw_min, nu_parts[lane].raw_min);
                observation.raw_max = std::max(observation.raw_max, nu_parts[lane].raw_max);
                observation.re_min = std::min(observation.re_min, nu_parts[lane].re_min);
                observation.re_max = std::max(observation.re_max, nu_parts[lane].re_max);
                observation.pr_min = std::min(observation.pr_min, nu_parts[lane].pr_min);
                observation.pr_max = std::max(observation.pr_max, nu_parts[lane].pr_max);
                observation.temperature_min = std::min(observation.temperature_min, nu_parts[lane].temperature_min);
                observation.temperature_max = std::max(observation.temperature_max, nu_parts[lane].temperature_max);
            }
        }
    } else {
        compute(0, hv[s].size(), raw_range, source_range, pr_range, observation);
    }
    merge_range_observation(result.range_observations, std::move(raw_range));
    merge_range_observation(result.range_observations, std::move(source_range));
    if (a.fluid == Fluid::co2) merge_range_observation(result.range_observations, std::move(pr_range));
}

Full3DThermalEvidence ThermalRun::prepare(bool warm, std::size_t outer) {
    TPMSHX_TIMER(thermal_prepare);
    Full3DThermalEvidence e;
    const auto& geo = input.geometry;
    const auto& g = geo.grid;
    e.mode = mode;
    const bool true_h = mode == Full3DThermalMode::true_h, model_h = mode == Full3DThermalMode::model_h;
    const bool cc = cell_centered;
    if (warm) ranges.temperature(temperature, "main", "real-cell(x,y,z)-warm");
    for (std::size_t s = 0; s < 2; ++s) if (active(s)) e.pressure[s] = result.flow[s].pressure_real;
    if (!true_h) properties.check_water(temperature, e.pressure[0], e.pressure[1]);
    for (const auto& t : temperature) if (!finite(t)) throw std::domain_error("nonfinite full 3D thermal warm start");
    for (std::size_t s = 0; s < 2; ++s) {
        heat_transfer(s, warm);
        e.hv[s] = hv[s];
        e.conductivity[s] = conductivity[s];
        if (!active(s)) {
            e.face_velocity[s] = empty_faces(g);
            e.rho_cp[s] = rho_cp[s];
            if (cc) {
                e.mass[s] = empty_faces(g);
                e.temperature_cp_coefficients[s].fill(std::numeric_limits<double>::quiet_NaN());
            }
            continue;
        }
        const auto& a = side(s);
        const auto& flow = result.flow[s];
        e.face_velocity[s] = flow.face_velocity_real;
        const auto sample_index = static_cast<std::int64_t>(outer);
        const char* provider = physics[s].transport_provider();
        record_property_samples(e.property_sampling, s, sample_index, "thermal_hv", provider,
                                physics[s].local_heat_transfer(warm) ? "previous_thermal_or_seed" : "inlet",
                                physics[s].current_flow_pressure_heat_transfer() ? "current_flow" : "inlet",
                                physics[s].local_heat_transfer(warm) ? "local_evaluation" : "scalar_evaluation",
                                {"density", "viscosity", "conductivity", "Pr"});
        record_property_samples(e.property_sampling, s, sample_index, true_h ? "thermal_prepare" : "thermal",
                                "outer_property_state", outer ? "previous_thermal_return" : "inlet", "inlet", "copy", {"conductivity"});
        if (control.variable_rho_cp && a.fluid == Fluid::air)
            record_property_samples(e.property_sampling, s, sample_index, true_h ? "thermal_prepare" : "thermal",
                                    "model_resource", warm ? "previous_thermal_or_seed" : "inlet", "inlet",
                                    "current_SIMPLE_density_times_cp", {"rho_cp"});
        else if (!model_h && (!cc || true_h))
            record_property_samples(e.property_sampling, s, sample_index, true_h ? "thermal_prepare" : "thermal",
                                    "outer_property_state", outer ? "previous_thermal_return" : "inlet", "inlet", "copy", {"rho_cp"});
        if (physics[s].energy == EnergyRelation::integral_cp_T)
            record_property_samples(e.property_sampling, s, sample_index, "thermal", "model_resource",
                                    "current_thermal_iterate", nullptr, "integral_cp_T", {"energy_relation"});
        else if (!true_h)
            record_property_samples(e.property_sampling, s, sample_index, "thermal", "outer_property_state",
                                    outer ? "previous_thermal_return" : "inlet", nullptr, "frozen_capacity_temperature", {"energy_relation"});
        if (model_h || cc) e.mass[s] = mass_faces(g, e.face_velocity[s], epsilon(s), flow.density_real, properties.pool);
        e.inlet_capacity[s] = inlet_capacity(g, a.direction, e.face_velocity[s], epsilon(s), flow.density_real, properties.inlet[s].cp);
        if (control.variable_rho_cp && a.fluid == Fluid::air) {
            properties.pool.parallel_for(0, rho_cp[s].size(), 8192, [&](std::size_t lo, std::size_t hi) {
                PropertyEvaluator local;
                const double cp = warm ? 0. : local.transport(a.fluid, a.inlet_temperature, a.inlet_pressure).cp;
                for (std::size_t p = lo; p < hi; ++p) {
                    const double sample = warm ? local.transport(a.fluid, temperature[s][p], a.inlet_pressure).cp : cp;
                    rho_cp[s][p] = flow.density_real[p] * sample;
                }
            });
        }
        if (control.variable_rho_cp && a.fluid == Fluid::air)
            ranges.property(s, "property", "property-refresh", "real-cell(x,y,z)-thermal-cp",
                            warm ? std::vector<std::size_t>{g.nx, g.ny, g.nz} : std::vector<std::size_t>{},
                            warm ? view(temperature[s]) : ArrayView<const double>{&a.inlet_temperature, 1}, 8);
        e.rho_cp[s] = rho_cp[s];
        if (cc || model_h) {
            if (!control.variable_rho_cp) e.temperature_cp_coefficients[s] = {properties.inlet[s].cp, 0., 0., 0., 0.};
            else if (a.fluid == Fluid::air) e.temperature_cp_coefficients[s] = model_coefficients::model_h_air;
            else if (a.fluid == Fluid::water) e.temperature_cp_coefficients[s] = model_coefficients::model_h_water;
            else throw std::invalid_argument("full CC model enthalpy requires air or water on solved sides");
        }
    }
    return e;
}

void ThermalRun::begin(std::size_t outer) {
    TPMSHX_TIMER(thermal_begin);
    pending.emplace();
    auto& run = *pending;
    run.evidence = prepare(outer > 0 || control.initial_solid_temperature.has_value(), outer);
    run.record.outer_index = outer;
    run.evidence.outer_index = outer;
    run.initial = temperature;
    if (outer == 0 && mode != Full3DThermalMode::true_h && input.solve_b
        && input.geometry.grid.nz > 1 && !control.initial_solid_temperature.has_value()) {
        const std::array<double, 2> ccp{
            (mode == Full3DThermalMode::model_h || control.variable_rho_cp) ? 0. : properties.inlet[0].cp,
            (mode == Full3DThermalMode::model_h || control.variable_rho_cp) ? 0. : properties.inlet[1].cp
        };
        const bool strict = (mode == Full3DThermalMode::model_h) ? strict_model_h(input) : true;
        TPMSHX_TIMER(coarse_warm);
        warm_start_model_h_coarse(input, control, run.evidence, conductivity, hv, ccp, strict, temperature);
    }
    const bool uses_mh = uses_coupled_model_h_route(input, control);
    run.remaining = uses_mh ? model_h_3d_budget(control)
        : detail::volume_thermal_controls(control.thermal_iterations, control.model_h_iterations.max_iterations,
                                          control.thermal_relaxation).max_iterations;
    run.startup_attempt = 0;
    run.startup_alpha_max = 1.;
    run.budget = mode == Full3DThermalMode::true_h ? 0 : run.remaining;
    start();
}

void ThermalRun::start(const Full3DThermalRunState* saved) {
    auto& run = *pending;
    auto& e = run.evidence;
    const auto& g = input.geometry.grid;
    const auto& geo = input.geometry;
    const bool true_h = mode == Full3DThermalMode::true_h;
    if (saved && saved->enthalpy) { start_enthalpy(&*saved->enthalpy); return; }
    const bool uses_mh = uses_coupled_model_h_route(input, control);
    auto tc = detail::volume_thermal_controls(control.thermal_iterations, control.model_h_iterations.max_iterations,
                                              control.thermal_relaxation);
    const auto total = uses_mh ? model_h_3d_budget(control) : tc.max_iterations;
    tc.max_iterations = run.budget; tc.cancel = control.cancel; tc.context = control.context;
    std::array<TemperatureBoundary, 2> bc;
    for (std::size_t s = 0; s < 2; ++s)
        bc[s] = {active(s) ? side(s).direction : 3, side(s).inlet_temperature, {},
                 active(s) ? side(s).inlet_opening : ArrayView<const double>{}, view(e.inlet_capacity[s])};
    const TemperatureStateView fields{writable(temperature[0]), writable(temperature[1]), writable(temperature[2])};
    const auto prescribed = input.solve_b ? ArrayView<const double>{} : view(run.initial[1]);
    if (true_h) {
        if (std::any_of(input.sources.begin(), input.sources.end(), [](auto source) {
                return source.size && std::any_of(source.data, source.data + source.size, [](double x) { return x != 0.; });
            }))
            throw std::invalid_argument("full 3D true-h energy does not support physical sources");
        for (const auto& t : temperature) if (!finite(t)) throw std::domain_error("nonfinite full 3D thermal return");
        ranges.temperature(temperature, "main", "real-cell(x,y,z)-return");
        start_enthalpy();
        return;
    }
    auto ba = bc[0], bb = bc[1];
    ba.capacity_flux = {}; bb.capacity_flux = {};
    auto* audit = &e.physical_audit.emplace();
    if (g.nz == 1 && mode != Full3DThermalMode::model_h) {
        for (std::size_t s = 0; s < 2; ++s)
            if (active(s) && std::any_of(e.mass[s][2].begin(), e.mass[s][2].end(), [](double value) { return value != 0.; }))
                throw std::invalid_argument("Nz=1 model enthalpy requires zero mass on both z boundaries");
        const double depth = sum(g.dz);
        const GridView planar{g.nx, g.ny, 1, g.dx, g.dy, {&unit_depth, 1}};
        for (std::size_t s = 0; s < 2; ++s)
            for (std::size_t axis = 0; axis < 2; ++axis) {
                planar_mass[s][axis] = e.mass[s][axis];
                for (double& value : planar_mass[s][axis]) value /= depth;
            }
        ModelHControl2D mc;
        mc.max_iterations = run.budget;
        mc.q_relative_tolerance = 2e-8;
        mc.warm_start = true;
        mc.cancel = control.cancel;
        mc.context = control.context;
        mc.second_order_b = false;
        mc.strict_energy_balance = true;
        mc.step_limit = run.startup_alpha_max;
        mc.cpu_threads = control.enthalpy.cpu_threads;
        const auto settings = model_h_common::apply_iteration_tolerances(mc, control.model_h_iterations, total);
        if (!saved) run.record.model_h_iterations.push_back(settings);
        const ModelHFluid2D a{input.a.fluid, view(conductivity[0]), view(hv[0]), view(planar_mass[0][0]), view(planar_mass[0][1]), ba};
        const ModelHFluid2D b{input.b.fluid, view(conductivity[1]), view(hv[1]), view(planar_mass[1][0]), view(planar_mass[1][1]), bb};
        if (saved) {
            auto state = *saved->model_h_2d;
            state.iteration.temperature = temperature;
            model_h_2d = std::make_unique<ModelHRun2D>(planar, a, b, geo.solid_conductivity, fields, mc, state, prescribed, audit);
        } else {
            model_h_2d = std::make_unique<ModelHRun2D>(planar, a, b, geo.solid_conductivity, fields, mc, prescribed, audit);
        }
    } else {
        ModelHControl3D mc;
        mc.max_iterations = run.budget;
        mc.q_relative_tolerance = 1e-4;
        mc.warm_start = true;
        mc.cancel = control.cancel;
        mc.context = control.context;
        mc.cpu_threads = control.enthalpy.cpu_threads;
        mc.strict_energy_balance = (mode == Full3DThermalMode::model_h) ? strict_model_h(input) : true;
        mc.step_limit = run.startup_alpha_max;
        const auto settings = model_h_common::apply_iteration_tolerances(mc, control.model_h_iterations, total);
        if (!saved) run.record.model_h_iterations.push_back(settings);
        double prev_dt = 0.;
        const bool relaxed = use_relaxed_intermediate_thermal(run.record.outer_index, prev_dt);
        last_thermal_was_strict = !relaxed;
        if (relaxed) {
            if (run.record.outer_index == 0) {
                mc.temperature_tolerance = 5e-2;
                mc.q_relative_tolerance = 2e-3;
                mc.energy_ratio_tolerance = 5e-4;
            } else {
                mc.temperature_tolerance = std::clamp(5e-3 * prev_dt, 1e-3, 2e-2);
                mc.q_relative_tolerance = 5e-4;
                mc.energy_ratio_tolerance = 1e-4;
            }
        }
        const double cp_a = (mode == Full3DThermalMode::model_h || control.variable_rho_cp) ? 0. : properties.inlet[0].cp;
        const double cp_b = (mode == Full3DThermalMode::model_h || control.variable_rho_cp) ? 0. : properties.inlet[1].cp;
        const ModelHFluid3D a{input.a.fluid, view(conductivity[0]), view(hv[0]), view(e.mass[0][0]), view(e.mass[0][1]), view(e.mass[0][2]), ba, input.sources[0], cp_a};
        const ModelHFluid3D b{input.b.fluid, view(conductivity[1]), view(hv[1]), view(e.mass[1][0]), view(e.mass[1][1]), view(e.mass[1][2]), bb, input.sources[1], cp_b};
        if (saved) {
            auto state = *saved->model_h_3d;
            state.iteration.temperature = temperature;
            model_h_3d = std::make_unique<ModelHRun3D>(g, a, b, geo.solid_conductivity, input.sources[2], fields, mc, state, prescribed, audit);
        } else {
            model_h_3d = std::make_unique<ModelHRun3D>(g, a, b, geo.solid_conductivity, input.sources[2], fields, mc, prescribed, audit);
        }
    }
    if ((model_h_3d && model_h_3d->phase() == ModelHPhase::cancelled)
        || (model_h_2d && model_h_2d->phase() == ModelHPhase::cancelled)) throw Cancelled{};
}

void ThermalRun::start_enthalpy(const EnthalpyRunState* saved) {
    auto& run = *pending;
    auto& e = run.evidence;
    const auto& g = input.geometry.grid;
    if (!saved) {
        for (std::size_t s = 0; s < 2; ++s) {
            auto faces = e.face_velocity[s];
            detail::balance_outflow(g, side(s).direction, faces, multiply(epsilon(s), view(result.flow[s].density_real), &properties.pool));
            const auto projected = mac_projector.project_capacity_faces(g, epsilon(s), view(result.flow[s].density_real), views(faces), control.enthalpy.cpu_threads);
            e.mass[s] = mass_faces(g, projected.velocity, epsilon(s), result.flow[s].density_real, properties.pool);
            if (const auto* error = port_check::energy_error(g, side(s), e.mass[s])) throw std::invalid_argument(error);
            e.enthalpy[s].resize(temperature[s].size());
        }
        if (run.record.outer_index == 0 && !control.initial_solid_temperature.has_value())
            warm_start_true_h_coarse(input, control, physics, e, hv, temperature);
        for (std::size_t s = 0; s < 2; ++s) {
            record_property_samples(e.property_sampling, s, static_cast<std::int64_t>(run.record.outer_index), "thermal",
                                    physics[s].eos_energy() ? "HEOS" : "model_resource", "current_thermal_iterate",
                                    physics[s].eos_energy() ? "last_thermal_input_absolute" : nullptr,
                                    physics[s].eos_energy() ? "local_evaluation" : "integral_cp_T", {"energy_relation"});
            if (physics[s].conductivity == ConductivitySource::local_eos)
                record_property_samples(e.property_sampling, s, static_cast<std::int64_t>(run.record.outer_index), "thermal", "HEOS",
                                        "current_thermal_iterate", "last_thermal_input_absolute", "local_evaluation", {"conductivity"});
            else
                record_property_samples(e.property_sampling, s, static_cast<std::int64_t>(run.record.outer_index), "thermal",
                                        "outer_property_state", run.record.outer_index ? "previous_thermal_return" : "inlet", "inlet", "copy", {"conductivity"});
        }
    }
    auto c = control.enthalpy;
    c.cancel = control.cancel;
    c.context = control.context;
    c.reference_independent_update = true;
    double prev_dt = 0.;
    const bool relaxed = !(properties.capture && properties.capture->locked)
        && use_relaxed_intermediate_thermal(run.record.outer_index, prev_dt);
    last_thermal_was_strict = !relaxed;
    if (relaxed) {
        c.skip_final_heos_refresh = true;
        if (run.record.outer_index == 0) {
            c.temperature_update_tolerance = std::max(c.temperature_update_tolerance, 5e-1);
            c.update_tolerance = std::max(c.update_tolerance, 5e-3);
            c.coupled_energy_tolerance = 2e-3;
            c.equation_energy_tolerance = 1e-3;
        } else if (run.record.outer_index == 1) {
            c.temperature_update_tolerance = std::max(c.temperature_update_tolerance, 2e-2);
            c.update_tolerance = std::max(c.update_tolerance, 5e-4);
            c.coupled_energy_tolerance = 5e-4;
            c.equation_energy_tolerance = 2e-4;
        } else if (prev_dt > 0.35) {
            c.temperature_update_tolerance = std::max(c.temperature_update_tolerance, std::clamp(5e-3 * prev_dt, 2e-3, 2e-2));
            c.update_tolerance = std::max(c.update_tolerance, std::clamp(1e-4 * prev_dt, 5e-5, 5e-4));
            c.coupled_energy_tolerance = 1e-3;
            c.equation_energy_tolerance = 5e-4;
        } else {
            c.temperature_update_tolerance = std::max(c.temperature_update_tolerance, std::clamp(5e-3 * prev_dt, 5e-4, 2e-3));
            c.update_tolerance = std::max(c.update_tolerance, std::clamp(1e-4 * prev_dt, 2e-5, 2e-4));
            c.coupled_energy_tolerance = 5e-4;
            c.equation_energy_tolerance = 1e-4;
        }
    }
    const EnthalpySideView a{input.a.fluid, input.a.inlet_temperature, input.a.inlet_pressure, view(e.pressure[0]), epsilon(0), view(hv[0]),
                             view(e.mass[0][0]), view(e.mass[0][1]), view(e.mass[0][2]), input.a.direction,
                             physics[0].energy, physics[0].conductivity,
                             physics[0].conductivity == ConductivitySource::local_eos ? ArrayView<const double>{} : view(e.conductivity[0])};
    const EnthalpySideView b{input.b.fluid, input.b.inlet_temperature, input.b.inlet_pressure, view(e.pressure[1]), epsilon(1), view(hv[1]),
                             view(e.mass[1][0]), view(e.mass[1][1]), view(e.mass[1][2]), input.b.direction,
                             physics[1].energy, physics[1].conductivity,
                             physics[1].conductivity == ConductivitySource::local_eos ? ArrayView<const double>{} : view(e.conductivity[1])};
    const EnthalpyStateView fields{writable(e.enthalpy[0]), writable(e.enthalpy[1]),
                                   writable(temperature[0]), writable(temperature[1]), writable(temperature[2]), true, true, true};
    auto* audit = &e.physical_audit.emplace();
    if (saved) {
        auto state = *saved;
        state.fields = {e.enthalpy[0], e.enthalpy[1], temperature[0], temperature[1], temperature[2]};
        enthalpy = std::make_unique<EnthalpyRun>(g, a, b, input.geometry.solid_conductivity, fields, c, state, audit);
    } else {
        enthalpy = std::make_unique<EnthalpyRun>(g, a, b, input.geometry.solid_conductivity, fields, c, audit);
    }
    if (enthalpy->phase() == EnthalpyPhase::cancelled) throw Cancelled{};
}

bool ThermalRun::advance() {
    TPMSHX_TIMER(thermal_advance);
    auto& run = *pending;
    auto& e = run.evidence;
    auto& record = run.record;
    const auto& g = input.geometry.grid;
    if (enthalpy) {
        if (enthalpy->phase() == EnthalpyPhase::active && enthalpy->advance() == EnthalpyPhase::active) return false;
        e.true_h = enthalpy->take_result(&e.actual_conductivity);
        enthalpy.reset();
        const auto& r = *e.true_h;
        if (r.stop == EnthalpyStop::cancelled) throw Cancelled{};
        if (!r.final_audit || !r.final_audit->fluid_equations_computed) e.physical_audit.reset();
        if (e.physical_audit)
            for (std::size_t s = 0; s < 2; ++s)
                e.physical_audit->boundary_complete = e.physical_audit->boundary_complete && !port_check::energy_error(g, side(s), e.mass[s]);
        record.thermal_converged = r.stop == EnthalpyStop::converged;
        record.thermal_iterations = r.iterations;
        record.thermal_residual = r.residual;
        properties.check_water(temperature, e.pressure[0], e.pressure[1]);
        for (const auto& t : temperature) if (!finite(t)) throw std::domain_error("nonfinite full 3D true-h return");
        ranges.temperature(temperature, "main", "real-cell(x,y,z)-return");
        for (std::size_t s = 0; s < 2; ++s)
            e.enthalpy_boundary_power[s] = enthalpy_boundary_power(g, view(e.enthalpy[s]), views(e.mass[s]), r.inlet_enthalpy[s], true);
        finish();
        return true;
    }
    TemperatureResult solved{};
    if (model_h_3d) {
        if (model_h_3d->phase() == ModelHPhase::active && model_h_3d->advance() == ModelHPhase::active) return false;
        auto value = model_h_3d->take_result();
        model_h_3d.reset();
        solved = {value.stop, value.iterations, value.residual, value.q_b};
        if (value.stop != TemperatureStop::cancelled) {
            const bool call_boundary_complete = e.physical_audit
                ? e.physical_audit->boundary_complete
                : (!value.audit_available || value.audit.boundary_complete);
            record.model_h_coupled_calls.push_back({
                value.total_krylov_steps, value.max_step_krylov_steps, value.factorizations,
                value.max_step_true_residual, call_boundary_complete, value.linear_steps
            });
        }
        if (!value.physical_audit_available) e.physical_audit.reset();
        if (mode == Full3DThermalMode::model_h) {
            if (strict_model_h(input)) e.temperature_algorithm = "model_h_tface_sou_sou_strict_newton_gmres_ilut_v1";
            e.model_h = std::move(value);
        } else {
            e.temperature_algorithm = "model_h_tface_sou_sou_strict_newton_gmres_ilut_v1";
        }
    } else if (model_h_2d) {
        if (model_h_2d->phase() == ModelHPhase::active && model_h_2d->advance() == ModelHPhase::active) return false;
        const auto value = model_h_2d->take_result();
        model_h_2d.reset();
        solved = {value.stop, value.iterations, value.residual, value.q_b};
        if (value.stop != TemperatureStop::cancelled) {
            const bool call_boundary_complete = e.physical_audit
                ? e.physical_audit->boundary_complete
                : (!value.audit_available || value.audit.boundary_complete);
            record.model_h_coupled_calls.push_back({
                value.total_krylov_steps, value.max_step_krylov_steps, value.factorizations,
                value.max_step_true_residual, call_boundary_complete, value.linear_steps
            });
        }
        if (!value.physical_audit_available) e.physical_audit.reset();
        e.temperature_algorithm = "model_h_tface_sou_fou_strict_newton_gmres_ilut_v1";
        if (e.physical_audit) {
            auto& audit = *e.physical_audit;
            const double depth = sum(g.dz);
            for (auto& phase : audit.advective_out) for (auto& plane : phase) for (double& v : plane) v *= depth;
            for (auto& phase : audit.diffusive_out) for (auto& plane : phase) for (double& v : plane) v *= depth;
            for (auto& phase : audit.residual) for (double& v : phase) v *= depth;
            for (double& v : audit.source_integral) v *= depth;
            audit.prescribed_b_power *= depth;
        }
    } else {
        throw std::logic_error("full 3D thermal run has no active solver");
    }
    if (solved.stop == TemperatureStop::cancelled) throw Cancelled{};
    record.thermal_converged = solved.stop == TemperatureStop::converged;
    record.thermal_iterations = solved.iterations;
    record.thermal_residual = solved.residual;
    const bool startup = mode == Full3DThermalMode::model_h
        && (input.a.fluid == Fluid::water || input.b.fluid == Fluid::water) && record.outer_index == 0;
    try {
        properties.check_water(temperature, e.pressure[0], e.pressure[1]);
        for (const auto& t : temperature) if (!finite(t)) throw std::domain_error("nonfinite full 3D thermal return");
    } catch (const WaterStateError& error) {
        if (!startup || !std::all_of(temperature.begin(), temperature.end(), finite)) throw;
        run.remaining -= std::min(run.remaining, record.thermal_iterations);
        const double next_alpha = 0.5 * run.startup_alpha_max;
        if (!run.remaining || next_alpha < water_startup_alpha_min * 0.999999) throw;
        record.rejected_startup_iterations.push_back(record.thermal_iterations);
        record.rejected_startup_reasons.push_back(error.what());
        ++run.startup_attempt;
        run.startup_alpha_max = next_alpha;
        run.budget = 1;
        temperature = run.initial;
        start();
        return false;
    }
    if (startup) {
        run.remaining -= std::min(run.remaining, record.thermal_iterations);
        const auto total = model_h_3d_budget(control);
        record.startup_total_iterations = total - run.remaining;
    }
    ranges.temperature(temperature, "main", "real-cell(x,y,z)-return");
    finish();
    return true;
}

void ThermalRun::finish() {
    auto& e = pending->evidence;
    auto& record = pending->record;
    e.temperature = temperature;
    if (e.model_h) {
        record.model_h = e.model_h;
        auto& audit = record.model_h->audit;
        Values{}.swap(audit.solid_residual);
        for (auto& s : audit.sides) {
            Values{}.swap(s.residual);
            Values{}.swap(s.inlet_diffusion);
            for (auto& b : s.boundaries) Values{}.swap(b.enthalpy_faces);
        }
    }
    record.true_h = e.true_h;
    for (std::size_t s = 0; s < 2; ++s)
        if (active(s)) {
            record.pressure_reference[s] = result.flow[s].pressure_reference;
            record.pressure_range[s] = {*std::min_element(e.pressure[s].begin(), e.pressure[s].end()),
                                        *std::max_element(e.pressure[s].begin(), e.pressure[s].end())};
        }
}

void ThermalRun::refresh_properties(std::size_t outer, bool defer_a_density) {
    evaluate_properties(outer, defer_a_density, conductivity, rho_cp, result.property_sampling, ranges);
}

void ThermalRun::evaluate_properties(std::size_t outer, bool defer_a_density,
                                     std::array<Values, 2>& next_conductivity,
                                     std::array<Values, 2>& next_rho_cp,
                                     std::vector<PropertySample>& sampling,
                                     RangeRecorder& observations) {
    const auto& g = input.geometry.grid;
    for (std::size_t s = 0; s < 2; ++s) {
        const auto& a = side(s);
        record_property_samples(sampling, s, static_cast<std::int64_t>(outer), "property_post",
                                uses_co2_eos(a.fluid) ? "HEOS" : "model_resource", "current_thermal_return", "inlet",
                                "side_porosity_times_k_plus_inlet_dispersion", {"conductivity"});
        if (!(control.variable_rho_cp && a.fluid == Fluid::air && active(s)))
            record_property_samples(sampling, s, static_cast<std::int64_t>(outer), "property_post",
                                    uses_co2_eos(a.fluid) ? "HEOS" : "model_resource", "current_thermal_return", "inlet",
                                    s == 0 && control.variable_rho_cp ? "current_SIMPLE_density_times_cp" : "local_rho_times_cp", {"rho_cp"});
        unsigned mask = 4;
        if (s == 0 || !(control.variable_rho_cp && a.fluid == Fluid::air && active(s))) mask |= 8;
        if ((s == 0 && !control.variable_rho_cp) || (s == 1 && !(control.variable_rho_cp && a.fluid == Fluid::air && active(s)))) mask |= 1;
        observations.property(s, "property", "property-refresh", "real-cell(x,y,z)", {g.nx, g.ny, g.nz}, view(temperature[s]), mask);
        properties.prefetch_parallel(s, temperature[s], control.enthalpy.cpu_threads);
        properties.pool.parallel_for(0, temperature[s].size(), 8192, [&](std::size_t lo, std::size_t hi) {
            for (std::size_t p = lo; p < hi; ++p) {
                const auto property = properties.pool.thread_count() > 1
                        ? properties.sampled_values[s][p] : properties.sample(s, p, temperature[s]);
                next_conductivity[s][p] = epsilon(s)[p] * property.k + dispersion[s];
                if (s == 0 && control.variable_rho_cp && a.fluid != Fluid::air) {
                    next_rho_cp[s][p] = defer_a_density ? property.cp : result.flow[s].density_real[p] * property.cp;
                } else if (!(control.variable_rho_cp && a.fluid == Fluid::air && active(s))) {
                    next_rho_cp[s][p] = property.rho * property.cp;
                }
            }
        });
    }
}

void ThermalRun::finish_deferred_a_density() {
    if (!control.variable_rho_cp || input.a.fluid == Fluid::air) return;
    for (std::size_t p = 0; p < rho_cp[0].size(); ++p)
        rho_cp[0][p] = result.flow[0].density_real[p] * rho_cp[0][p];
}

void ThermalRun::snapshot(Full3DRunState& state) const {
    state.dispersion = dispersion; state.hv_ratio = hv_ratio;
    state.conductivity = conductivity; state.rho_cp = rho_cp; state.hv = hv;
    state.temperature = temperature;
    if (pending) {
        state.thermal = pending;
        auto& saved = *state.thermal;
        saved.strict = last_thermal_was_strict;
        if (enthalpy) { saved.enthalpy = enthalpy->snapshot(); saved.enthalpy->fields = {}; }
        else if (model_h_2d) { saved.model_h_2d = model_h_2d->snapshot(); saved.model_h_2d->iteration.temperature = {}; }
        else if (model_h_3d) { saved.model_h_3d = model_h_3d->snapshot(); saved.model_h_3d->iteration.temperature = {}; }
    }
}

void ThermalRun::restore_fields(const Full3DRunState& state) {
    dispersion = state.dispersion; hv_ratio = state.hv_ratio;
    conductivity = state.conductivity; rho_cp = state.rho_cp; hv = state.hv;
    temperature = state.temperature;
}

void ThermalRun::restore_active(const std::optional<Full3DThermalRunState>& state) {
    if (state) {
        pending = state;
        start(&*state);
        if (state->strict != last_thermal_was_strict)
            throw std::invalid_argument("saved thermal mode differs");
        pending->model_h_2d.reset();
        pending->model_h_3d.reset();
        pending->enthalpy.reset();
    }
}

void finish_result(const Full3DInput& input, const Full3DControl& control,
                   Full3DResult& result, TransportProperties& properties,
                   ThermalRun& thermal, RangeRecorder& ranges) {
    const auto& temperature = thermal.temperature;
    const auto& hv = thermal.hv;
    const auto mode = thermal.mode;
    const auto& physics = thermal.physics;
    auto& eos = thermal.eos;
    const auto side = [&](std::size_t s) -> const Full3DSide& { return s ? input.b : input.a; };
    const auto active = [&](std::size_t s) { return !s || input.solve_b; };
    const auto epsilon = [&](std::size_t s) { return s ? input.geometry.epsilon_b : input.geometry.epsilon_a; };
    const auto& g = input.geometry.grid;
    const bool true_h_pair = uses_co2_eos(input.a.fluid) || uses_co2_eos(input.b.fluid);
    const bool candidate = result.thermal.true_h.has_value();
    if (!true_h_pair || mode == Full3DThermalMode::true_h)
        ranges.temperature(temperature, "final", "real-cell(x,y,z)");
    result.finite_fields = std::all_of(temperature.begin(), temperature.end(), finite);
    result.simple_ok = true;
    result.envelope_ok = true;
    const auto n = shape(g);
    double core_volume = 0., area_vol_int = 0., dh_vol_int = 0.;
    std::array<double, 2> eps_vol_int{}, hv_vol_int{}, side_area{}, side_dh{};
    const auto& geo = input.geometry;
    for (std::size_t i = 0; i < g.nx; ++i)
        for (std::size_t j = 0; j < g.ny; ++j)
            for (std::size_t k = 0; k < g.nz; ++k) {
                const std::array<std::size_t, 3> cell{i, j, k};
                const auto p = index(n, cell);
                const double vol = g.dx[i] * g.dy[j] * g.dz[k];
                core_volume += vol;
                area_vol_int += geo.area_density[p] * vol;
                dh_vol_int += geo.hydraulic_diameter[p] * vol;
                for (std::size_t s = 0; s < 2; ++s) {
                    const double cell_hv = (candidate || result.thermal.hv[s].size() == hv[s].size())
                        ? result.thermal.hv[s][p] : hv[s][p];
                    const double exchange = ((candidate ? result.thermal.hv[s][p] : hv[s][p])
                        * (temperature[2][p] - temperature[s][p])) * vol;
                    result.solid_exchange[s] += exchange;
                    if (active(s)) {
                        if (side(s).hx_area.size) {
                            side_area[s]+=side(s).hx_area[p]*vol;
                            side_dh[s]+=side(s).hx_diameter[p]*vol;
                        }
                        eps_vol_int[s] += epsilon(s)[p] * vol;
                        hv_vol_int[s] += cell_hv * vol;
                        if (cell[side(s).direction / 2] > 0 && cell[side(s).direction / 2] + 1 < n[side(s).direction / 2])
                            result.interior_exchange[s] += exchange;
                    }
                }
            }
    double domain_len[3]{0., 0., 0.};
    for (std::size_t i = 0; i < g.nx; ++i) domain_len[0] += g.dx[i];
    for (std::size_t j = 0; j < g.ny; ++j) domain_len[1] += g.dy[j];
    for (std::size_t k = 0; k < g.nz; ++k) domain_len[2] += g.dz[k];
    result.engineering = {};
    result.engineering.dimension = 3;
    std::array<double, 2> port_in_pa{}, port_out_pa{};
    result.energy_imbalance = std::abs(result.solid_exchange[0] + result.solid_exchange[1])
        / (std::abs(result.solid_exchange[0]) + std::abs(result.solid_exchange[1]) + 1e-30);
    result.interior_duty = result.interior_exchange[1] != 0.
        ? .5 * (std::abs(result.interior_exchange[0]) + std::abs(result.interior_exchange[1]))
        : std::abs(result.interior_exchange[0]);
    result.interior_imbalance = std::abs(std::abs(result.interior_exchange[0]) - std::abs(result.interior_exchange[1]))
        / std::max({std::abs(result.interior_exchange[0]), std::abs(result.interior_exchange[1]), 1e-30});
    for (std::size_t s = 0; s < 2; ++s) {
        if (!active(s)) {
            result.outlet_temperature[s] = std::numeric_limits<double>::quiet_NaN();
            result.inlet_mass[s] = std::numeric_limits<double>::quiet_NaN();
            continue;
        }
        const auto& a = side(s);
        auto& f = result.flow[s];
        const auto sg = grid(f);
        const auto reporting_energy = mode == Full3DThermalMode::true_h ? physics[s].energy : EnergyRelation::eos_h_TP;
        if (uses_co2_eos(a.fluid) && temperature[s].size() >= 8192 && properties.pool.thread_count() > 1) {
            const std::size_t lanes = properties.pool.thread_count();
            std::vector<std::exception_ptr> errors(lanes);
            properties.pool.parallel_for_chunks(0, temperature[s].size(), 4096, [&](std::size_t lo, std::size_t hi, std::size_t lane) {
                try {
                    EnthalpyEOS local_eos;
                    local_eos.validate_field(
                        a.fluid,
                        temperature[s].data() + lo,
                        f.pressure_real.data() + lo,
                        hi - lo,
                        "3D final report state");
                } catch (...) {
                    if (!errors[lane]) errors[lane] = std::current_exception();
                }
            });
            for (auto& err : errors) if (err) std::rethrow_exception(err);
        } else if (uses_co2_eos(a.fluid)) {
            eos.validate_field(a.fluid, temperature[s].data(), f.pressure_real.data(),
                               temperature[s].size(), "3D final report state");
        } else if (a.fluid == Fluid::water) {
            properties.check_water(temperature, result.flow[0].pressure_real, result.flow[1].pressure_real);
        }
        f.inlet_pressure = inlet_state(a, f);
        const auto port = inlet_pressure_state(sg, view(f.pressure), view(f.inlet_opening), view(f.outlet_opening), f.pressure_reference, a.inlet_pressure);
        result.pressure_drop[s] = port.realized_Pa - port.outlet_Pa;
        port_in_pa[s] = port.realized_Pa;
        port_out_pa[s] = port.outlet_Pa;
        const auto local_temperature = to_solver(g, a, view(temperature[s]), &properties.pool);
        const auto eps = to_solver(g, a, epsilon(s), &properties.pool);
        double mass_in = 0., mass_out = 0., signed_in = 0., signed_out = 0., weighted_t = 0., weighted_h = 0., plain_t = 0., plain_h = 0.;
        for (std::size_t i = 0; i < sg.nx; ++i)
            for (std::size_t k = 0; k < sg.nz; ++k) {
                const auto in = (i * sg.ny) * sg.nz + k, out = (i * sg.ny + sg.ny - 1) * sg.nz + k;
                const auto vin = i * (sg.ny + 1) * sg.nz + k, vout = (i * (sg.ny + 1) + sg.ny) * sg.nz + k;
                const double area = sg.dx[i] * sg.dz[k];
                const double m_in = f.density[in] * f.v[vin] * area, m_out = f.density[out] * f.v[vout] * area;
                signed_in += m_in * eps[in]; signed_out += m_out * eps[out];
                result.physical_mass_in[s] += std::abs(m_in); result.physical_mass_out[s] += std::abs(m_out);
                mass_in += ((f.density[in] * std::abs(f.v[vin])) * area) * eps[in];
                const double weight = ((f.density[out] * std::abs(f.v[vout])) * area) * eps[out];
                mass_out += weight; weighted_t += local_temperature[out] * weight; plain_t += local_temperature[out];
                if (true_h_pair && !candidate) {
                    const double pressure = f.pressure_reference + f.pressure[out];
                    eos.validate(a.fluid, local_temperature[out], pressure, "3D final outlet enthalpy");
                    const double h = eos.bracket_enthalpy(a.fluid, local_temperature[out], pressure, reporting_energy);
                    weighted_h += h * weight; plain_h += h;
                }
            }
        result.inlet_mass[s] = mass_in;
        result.mass_imbalance[s] = std::abs(signed_in - signed_out) / (std::abs(signed_in) + 1e-30);
        result.outlet_temperature[s] = mass_out < 1e-30 ? plain_t / static_cast<double>(sg.nx * sg.nz) : weighted_t / mass_out;
        if (!true_h_pair) {
            Values outlet(sg.nx * sg.nz);
            for (std::size_t i = 0; i < sg.nx; ++i)
                for (std::size_t k = 0; k < sg.nz; ++k)
                    outlet[i * sg.nz + k] = local_temperature[(i * sg.ny + sg.ny - 1) * sg.nz + k];
            ranges.property(s, "property_state", "final", "outlet-cell-face(real-transverse-axes)", {sg.nx, sg.nz}, view(outlet), 15);
        }
        if (candidate || (result.thermal.temperature_algorithm && result.thermal.physical_audit)) {
            const auto& evidence = result.thermal;
            const int axis = a.direction / 2;
            const bool reverse = a.direction % 2;
            double thermal_in = 0., thermal_out = 0., thermal_temperature = 0.;
            boundary(g, axis, reverse, [&](std::size_t, std::size_t, std::size_t f, double) {
                thermal_in += std::max((reverse ? -1. : 1.) * evidence.mass[s][axis][f], 0.);
            });
            boundary(g, axis, !reverse, [&](std::size_t, std::size_t p, std::size_t f, double) {
                const double weight = std::max((reverse ? -1. : 1.) * evidence.mass[s][axis][f], 0.);
                thermal_out += weight;
                thermal_temperature += weight * evidence.temperature[s][p];
            });
            result.inlet_mass[s] = thermal_in;
            result.outlet_temperature[s] = thermal_out > 0. ? thermal_temperature / thermal_out : std::numeric_limits<double>::quiet_NaN();
            if (evidence.temperature_algorithm && evidence.physical_audit) {
                double q = 0.;
                for (const auto& plane : evidence.physical_audit->advective_out[s])
                    for (double value : plane) q -= value;
                result.duty[s] = evidence.physical_audit->boundary_complete ? std::abs(q) : std::numeric_limits<double>::quiet_NaN();
            } else {
                result.duty[s] = std::abs(s == 0 ? evidence.true_h->q_a : evidence.true_h->q_b);
            }
        } else if (true_h_pair) {
            eos.validate(a.fluid, a.inlet_temperature, a.inlet_pressure, "3D final inlet enthalpy");
            const double hin = eos.bracket_enthalpy(a.fluid, a.inlet_temperature, a.inlet_pressure, reporting_energy);
            const double hout = mass_out < 1e-30 ? plain_h / static_cast<double>(sg.nx * sg.nz) : weighted_h / mass_out;
            result.duty[s] = std::abs(mass_in * (hin - hout));
        } else {
            result.duty[s] = std::abs(mass_in * properties.inlet[s].cp * (a.inlet_temperature - result.outlet_temperature[s]));
        }
        if (result.thermal.model_h) {
            const auto& audit = result.thermal.model_h->audit.sides[s];
            result.duty[s] = audit.boundary_complete && std::isfinite(audit.advective_in)
                ? std::abs(audit.advective_in) : std::numeric_limits<double>::quiet_NaN();
        }
        auto& speed = f.speed_real;
        speed.resize(f.density.size());
        for (std::size_t p = 0; p < speed.size(); ++p)
            speed[p] = std::sqrt(f.velocity_real[0][p] * f.velocity_real[0][p]
                                 + f.velocity_real[1][p] * f.velocity_real[1][p]
                                 + f.velocity_real[2][p] * f.velocity_real[2][p]);
        result.finite_fields = result.finite_fields && finite(speed);
        result.simple_ok = result.simple_ok && f.last.stop == SimpleStop::tol;
        result.minimum_pressure[s] = *std::min_element(f.pressure_real.begin(), f.pressure_real.end());
        if (a.fluid == Fluid::air) {
            result.maximum_mach[s] = mach_field_max(view(speed), view(temperature[s]));
            const auto envelope = gate_solution(result.minimum_pressure[s], *std::max_element(speed.begin(), speed.end()),
                                                a.inlet_temperature, control.envelope_mode == 0 ? "raise" : (control.envelope_mode == 1 ? "warn" : "off"),
                                                s ? "3D-B" : "3D-A", 1., result.maximum_mach[s]);
            result.envelope_ok = result.envelope_ok && envelope.valid;
            for (const auto& why : envelope.reasons) result.envelope_reasons.push_back(std::string(s ? "[B] " : "[A] ") + why);
        }
    }
    if (input.solve_b && true_h_pair && result.duty[0] > 1. && result.duty[1] > 1.)
        result.enthalpy_imbalance = std::abs(result.duty[0] - result.duty[1]) / std::max(result.duty[0], result.duty[1]);
    result.thermal_ok = !result.outer.empty() && result.outer.back().thermal_converged;
    result.converged = result.simple_ok && result.thermal_ok && result.outer_ok && result.finite_fields && result.envelope_ok;
    result.final_conductivity = std::move(thermal.conductivity);
    result.final_rho_cp = std::move(thermal.rho_cp);
    for (std::size_t s = 0; s < 2; ++s) {
        result.inlet_cp[s] = properties.inlet[s].cp;
        if (!active(s) || core_volume <= 0.) continue;
        const auto& a = side(s);
        const auto& z = a.heat_transfer_geometry;
        const double area_scale = (geo.asymmetric && z[2] > 0. && z[0] > 0.) ? (z[0] / z[2]) : 1.;
        const double dh_scale = (geo.asymmetric && z[3] > 0. && z[1] > 0.) ? (z[1] / z[3]) : 1.;
        auto& ev = result.engineering.sides[s];
        ev.available = true;
        ev.direction = a.direction;
        ev.core_volume = core_volume;
        ev.wetted_area = a.hx_area.size?side_area[s]:area_vol_int * area_scale;
        ev.flow_length = domain_len[a.direction / 2];
        ev.hydraulic_diameter = a.hx_area.size?side_dh[s]/core_volume:(dh_vol_int / core_volume) * dh_scale;
        ev.porosity = eps_vol_int[s] / core_volume;
        ev.hv_volume_mean = hv_vol_int[s] / core_volume;
        ev.inlet_temperature = a.inlet_temperature;
        ev.outlet_temperature = result.outlet_temperature[s];
        ev.inlet_pressure = port_in_pa[s];
        ev.outlet_pressure = port_out_pa[s];
        tpmshx::detail::fill_engineering_thermodynamics(
            ev, a.fluid, a.inlet_pressure, input.solve_b, side(1 - s).inlet_temperature,
            properties.evaluator, eos);
    }
}

}  // namespace tpmshx::full3d_detail
