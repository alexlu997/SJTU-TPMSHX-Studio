#include "drivers/full_3d_internal.hpp"
#include "tpmshx/port_check.hpp"
#include "thermal/eos_pt_table.hpp"
#include "thermal/model_h_common.hpp"
#include "thermal/closure_ranges.hpp"

#include <algorithm>
#include <utility>

namespace tpmshx::full3d_detail {
namespace {

void validate_opening(ArrayView<const double> opening, const std::array<double, 4>& rectangle,
                      ArrayView<const double> dx, ArrayView<const double> dz) {
    const auto x = port_overlap_1d(dx, rectangle[0], rectangle[1]);
    const auto z = port_overlap_1d(dz, rectangle[2], rectangle[3]);
    for (std::size_t i = 0; i < x.size(); ++i)
        for (std::size_t k = 0; k < z.size(); ++k) {
            const double expected = x[i] * z[k];
            if (std::abs(opening[i * z.size() + k] - expected) > 1e-15 + 1e-12 * std::abs(expected))
                throw std::invalid_argument("prepared full 3D openings disagree with rectangles");
        }
}

}  // namespace

void validate(const Full3DInput& in, const Full3DControl& c) {
    const auto& x = in.geometry;
    const auto& g = x.grid;
    const auto n = product(product(g.nx, g.ny), g.nz);
    extent(g.dx, g.nx, true); extent(g.dy, g.ny, true); extent(g.dz, g.nz, true);
    for (auto a : {x.epsilon, x.epsilon_a, x.epsilon_b}) {
        extent(a, n, true);
        for (std::size_t p = 0; p < n; ++p)
            if (a[p] >= 1.) throw std::invalid_argument("full 3D porosity must be below one");
    }
    for (std::size_t p = 0; p < n; ++p)
        if (std::abs(x.epsilon_a[p] + x.epsilon_b[p] - x.epsilon[p]) > 1e-9)
            throw std::invalid_argument("full 3D side porosities must partition total porosity");
    if (!x.asymmetric)
        for (std::size_t p = 0; p < n; ++p)
            if (x.epsilon_a[p] != .5 * x.epsilon[p] || x.epsilon_b[p] != .5 * x.epsilon[p])
                throw std::invalid_argument("symmetric full 3D geometry requires exactly half porosity per side");
    for (auto a : {x.permeability, x.cell_length, x.area_density, x.hydraulic_diameter}) extent(a, n, true);
    extent(x.forchheimer, n, false, true); extent(x.solid_conductivity, n, false, true);
    for (auto source : in.sources) if (source.size) extent(source, n);
    for (const auto* side : {&in.a, &in.b}) {
        const auto& s = *side;
        if (side == &in.b && !in.solve_b) {
            if (s.forchheimer_scale_field.size)
                throw std::invalid_argument("inactive full 3D side B cannot set forchheimer_scale_field");
            if (!std::isfinite(s.inlet_temperature) || s.inlet_temperature <= 0.
                || !std::isfinite(s.inlet_pressure) || s.inlet_pressure <= 0.)
                throw std::invalid_argument("invalid prescribed B inlet state");
            continue;
        }
        if (s.direction < 0 || s.direction > 5 || s.solver_axes[1] != s.direction / 2)
            throw std::invalid_argument("full 3D direction disagrees with prepared axes");
        auto axes = s.solver_axes;
        std::sort(axes.begin(), axes.end());
        if (axes != std::array<int, 3>{0, 1, 2}) throw std::invalid_argument("invalid full 3D prepared axes");
        for (double v : {s.inlet_temperature, s.inlet_pressure, s.permeability_scale, s.forchheimer_scale,
                         s.sco2_nusselt_multiplier, x.reference_cell_length, x.reference_hydraulic_diameter})
            if (!std::isfinite(v) || v <= 0.) throw std::invalid_argument("invalid full 3D scalar input");
        if (s.hx_area.size) {
            extent(s.hx_area,n,true);
            extent(s.hx_diameter,n,true);
        }
        if (s.forchheimer_scale_field.size) {
            extent(s.forchheimer_scale_field, n, true);
            if (s.forchheimer_scale != 1.)
                throw std::invalid_argument("full 3D forchheimer_scale_field requires scalar forchheimer_scale == 1.0");
        }
        if (!std::isfinite(s.inlet_velocity) || !std::isfinite(s.dispersion))
            throw std::invalid_argument("nonfinite full 3D flow or dispersion input");
        const auto counts = shape(g);
        const auto np = counts[s.solver_axes[0]] * counts[s.solver_axes[2]];
        for (auto a : {s.inlet_opening, s.outlet_opening}) {
            extent(a, np, false, true);
            if (std::any_of(a.data, a.data + a.size, [](double v) { return v > 1.; }))
                throw std::invalid_argument("full 3D geometric opening exceeds one");
        }
        const std::array<ArrayView<const double>, 3> widths{g.dx, g.dy, g.dz};
        const auto dx = widths[s.solver_axes[0]], dz = widths[s.solver_axes[2]];
        validate_opening(s.inlet_opening, s.inlet_rectangle, dx, dz);
        validate_opening(s.outlet_opening, s.outlet_rectangle, dx, dz);
    }
    if (!c.conservative)
        throw std::invalid_argument("non-conservative LTNE mode has been retired; use conservative energy");
    model_h_common::validate_iteration_overrides(c.model_h_iterations);
    if (c.model_h_iterations.active()) {
        const auto mode = thermal_mode(in, c);
        const bool integral = mode != Full3DThermalMode::true_h
            && !uses_co2_eos(in.a.fluid) && (!in.solve_b || !uses_co2_eos(in.b.fluid));
        if (!integral) throw std::invalid_argument("model-h iteration controls require an integral h(T) route");
    }
    if (!c.enthalpy.cpu_threads) throw std::invalid_argument("CPU thread count must be positive");
    const bool uses_mh = uses_coupled_model_h_route(in, c);
    if (!c.max_outer || !c.initial_simple_iterations || !c.warm_simple_iterations
        || (!uses_mh && !c.thermal_iterations)
        || !std::isfinite(c.outer_temperature_tolerance) || c.outer_temperature_tolerance <= 0.
        || (!uses_mh && (!std::isfinite(c.thermal_relaxation) || c.thermal_relaxation <= 0. || c.thermal_relaxation > 1.)))
        throw std::invalid_argument("invalid full 3D iteration controls");
    if (c.envelope_mode < 0 || c.envelope_mode > 2)
        throw std::invalid_argument("invalid full 3D resolved mode");
    for (const auto tolerance : {c.enthalpy.coupled_energy_tolerance, c.enthalpy.equation_energy_tolerance})
        if (!tolerance || !std::isfinite(*tolerance) || *tolerance <= 0.)
            throw std::invalid_argument("full 3D requires finite positive true-h coupled and equation gates");
    if (c.enthalpy.algorithm != EnthalpyAlgorithm::temperature_sou)
        throw std::invalid_argument("retired or unknown full 3D energy algorithm; use T-SOU");
    if (in.solve_b && (uses_co2_eos(in.a.fluid) || uses_co2_eos(in.b.fluid))) {
        for (auto source : in.sources)
            if (source.size && std::any_of(source.data, source.data + source.size, [](double x) { return x != 0.; }))
                throw std::invalid_argument("full 3D true-h energy does not support physical sources");
        if (!c.enthalpy.max_iterations || !std::isfinite(c.enthalpy.omega)
            || c.enthalpy.omega <= 0. || c.enthalpy.omega > 1.
            || !std::isfinite(c.enthalpy.temperature_update_tolerance) || c.enthalpy.temperature_update_tolerance <= 0.)
            throw std::invalid_argument("invalid full 3D energy controls");
        if (c.enthalpy.require_enthalpy_update_on_temperature
            && (!std::isfinite(c.enthalpy.update_tolerance) || c.enthalpy.update_tolerance <= 0.))
            throw std::invalid_argument("full 3D T energy h-update tolerance must be finite and positive");
    }
    if (g.nz == 1) {
        if ((!uses_mh && c.thermal_relaxation != .7) || in.a.direction > 3 || (in.solve_b && in.b.direction > 3))
            throw std::invalid_argument("Nz=1 uses the original 2D thermal direction and relaxation contract");
        if (std::any_of(in.sources.begin(), in.sources.end(), [](auto x) { return x.size > 0; }))
            throw std::invalid_argument("Nz=1 thermal delegate has no MMS source hooks");
    }
    if (c.coarse_bootstrap && !c.coarse_iterations)
        throw std::invalid_argument("coarse bootstrap requires a positive iteration cap");
}

void RangeRecorder::property(std::size_t s, const char* source, const char* stage, const char* layout,
                             const std::vector<std::size_t>& dims, ArrayView<const double> values, unsigned mask) {
    const auto fluid = side(s).fluid;
    if (uses_co2_eos(fluid)) return;
    const char* names[]{"density", "viscosity", "conductivity", "cp"};
    for (unsigned bit = 0; bit < 4; ++bit)
        if ((mask & (1u << bit)) && (fluid == Fluid::water || bit != 0))
            observe_range(observations, closure_ranges::property(fluid, names[bit], s, source, stage, layout, dims), values);
}

void RangeRecorder::temperature(const std::array<Values, 3>& values, const char* stage, const char* layout) {
    const auto& g = input.geometry.grid;
    for (std::size_t s = 0; s < 2; ++s) property(s, "property_state", stage, layout, {g.nx, g.ny, g.nz}, view(values[s]), 15);
}

RangeObservation RangeRecorder::nu(std::size_t s, const char* source, const char* stage, const char* layout,
                                   std::vector<std::size_t> dims) const {
    return closure_ranges::nu(side(s).fluid, input.topology, s, source, stage, layout, std::move(dims));
}

void RangeRecorder::bulk(const std::array<FluidProperties, 2>& inlet) {
    const auto& g = input.geometry.grid;
    const auto& geo = input.geometry;
    for (std::size_t s = 0; s < 2; ++s)
        if ((s == 0 || input.solve_b) && side(s).fluid != Fluid::air) {
            const auto& a = side(s);
            property(s, "property", "inlet", "scalar-hv-property", {}, {&a.inlet_temperature, 1}, 15);
            auto raw = nu(s, "nu_raw", "inlet", geo.spatial ? "real-cell(x,y,z)-bulk-Re" : "scalar-hv-bulk",
                          geo.spatial ? std::vector<std::size_t>{g.nx, g.ny, g.nz} : std::vector<std::size_t>{});
            auto source = nu(s, "nu", "inlet", geo.spatial ? "scalar-zoned-call" : "scalar-hv-bulk", {});
            for (std::size_t p = 0; p < (geo.spatial ? g.nx * g.ny * g.nz : 1); ++p) {
                const double re = inlet[s].rho * std::max(std::abs(a.inlet_velocity), 0.) * std::max(geo.hydraulic_diameter[p], 1e-12)
                    / std::max(inlet[s].mu, 1e-30);
                observe_range_value(raw, re, p);
                auto one = source;
                observe_range_value(one, std::max(re, 1.), 0);
                merge_range_observation(observations, std::move(one));
            }
            merge_range_observation(observations, std::move(raw));
        }
}

void TransportProperties::check_water(const std::array<Values, 3>& t, const Values& pa, const Values& pb) {
    for (std::size_t s = 0; s < 2; ++s) {
        if (side(s).fluid != Fluid::water) continue;
        const auto& pressure = s == 0 ? pa : pb;
        const std::size_t n = t[s].size();
        const bool local_p = (s == 0 || input.solve_b);
        const double p_in = side(s).inlet_pressure;
        if (n >= 256) {
            // On subcritical liquid water (P < 22 MPa), Ice Ih melting T decreases
            // monotonically with P and saturation T increases monotonically with P.
            // Checking the bounding-box corners certifies every interior cell.
            struct Box {
                double t_min = std::numeric_limits<double>::infinity();
                double t_max = -std::numeric_limits<double>::infinity();
                double p_min = std::numeric_limits<double>::infinity();
                double p_max = -std::numeric_limits<double>::infinity();
                int ok = 1;
            };
            auto scan = [&](std::size_t lo, std::size_t hi) {
                Box b;
                const double* tp = t[s].data();
                const double* pp = local_p ? pressure.data() : nullptr;
                for (std::size_t p = lo; p < hi; ++p) {
                    const double tv = tp[p];
                    const double pv = pp ? pp[p] : p_in;
                    if (!std::isfinite(tv) || !std::isfinite(pv) || tv <= 0. || pv <= 0.) {
                        b.ok = 0;
                        return b;
                    }
                    if (tv < b.t_min) b.t_min = tv;
                    if (tv > b.t_max) b.t_max = tv;
                    if (pv < b.p_min) b.p_min = pv;
                    if (pv > b.p_max) b.p_max = pv;
                }
                return b;
            };
            const Box box = (pool.thread_count() > 1 && n >= 8192)
                ? pool.parallel_reduce(0, n, 8192, Box{}, scan,
                    [](const Box& a, const Box& b) {
                        return Box{std::min(a.t_min, b.t_min), std::max(a.t_max, b.t_max),
                                   std::min(a.p_min, b.p_min), std::max(a.p_max, b.p_max),
                                   (a.ok && b.ok) ? 1 : 0};
                    })
                : scan(0, n);
            if (box.ok && box.p_min > 1.0e3 && box.p_max < 22.0e6) {
                bool box_valid = false;
                try {
                    evaluator.check_water(box.t_min, box.p_min);
                    evaluator.check_water(box.t_max, box.p_min);
                    evaluator.check_water(box.t_max, box.p_max);
                    box_valid = true;
                } catch (const WaterStateError&) {
                    box_valid = false;
                }
                if (box_valid) continue;
            }
        }
        std::vector<std::exception_ptr> errors(pool.thread_count());
        pool.parallel_for_chunks(0, n, 8192, [&](std::size_t lo, std::size_t hi, std::size_t lane) {
            try {
                PropertyEvaluator local;
                for (std::size_t p = lo; p < hi; ++p)
                    local.check_water(t[s][p], local_p ? pressure[p] : p_in);
            } catch (...) {
                errors[lane] = std::current_exception();
            }
        });
        for (const auto& error : errors) if (error) std::rethrow_exception(error);
    }
}

void TransportProperties::prefetch_parallel(std::size_t s, const Values& temperature, std::size_t cpu_threads) {
    const std::size_t n = temperature.size();
    if (n < 8192 || cpu_threads <= 1) return;
    auto& sampled = sampled_temperature[s];
    auto& values = sampled_values[s];
    if (values.empty()) {
        sampled.assign(n, std::numeric_limits<double>::quiet_NaN());
        values.resize(n);
    }
    if (std::equal(sampled.begin(), sampled.end(), temperature.begin())) return;
    const Fluid fl = side(s).fluid;
    const double p_in = side(s).inlet_pressure;
    const std::size_t lanes = std::max<std::size_t>(1, pool.thread_count());
    EosPtTable table;
    if (uses_co2_eos(fl) && !(capture && capture->locked)) {
        double t_min = std::numeric_limits<double>::infinity(), t_max = -std::numeric_limits<double>::infinity();
        bool any_stale = false;
        for (std::size_t p = 0; p < n; ++p) {
            if (sampled[p] != temperature[p]) {
                any_stale = true;
                if (std::isfinite(temperature[p])) {
                    t_min = std::min(t_min, temperature[p]);
                    t_max = std::max(t_max, temperature[p]);
                }
            }
        }
        if (!any_stale) return;
        if (std::isfinite(t_min) && std::isfinite(t_max))
            table.build_transport(fl, t_min, t_max, p_in, p_in, pool, 513, 1);
        if (capture) table.observe(capture->transport[s]);
    }
    std::vector<std::exception_ptr> errors(lanes);
    pool.parallel_for_chunks(0, n, 1024, [&](std::size_t lo, std::size_t hi, std::size_t lane) {
        try {
            PropertyEvaluator local;
            EnthalpyEOS exact;
            for (std::size_t p = lo; p < hi; ++p) {
                if (sampled[p] != temperature[p]) {
                    FluidProperties prop{};
                    if (!table.lookup_transport(temperature[p], p_in, prop))
                        prop = capture && uses_co2_eos(fl) ? exact.adjoint_transport(fl, temperature[p], p_in)
                                                          : local.transport(fl, temperature[p], p_in);
                    values[p] = prop;
                    sampled[p] = temperature[p];
                }
            }
        } catch (...) {
            if (!errors[lane]) errors[lane] = std::current_exception();
        }
    });
    for (auto& err : errors) if (err) std::rethrow_exception(err);
}

const FluidProperties& TransportProperties::sample(std::size_t s, std::size_t p, const Values& temperature) {
    auto& sampled = sampled_temperature[s];
    auto& values = sampled_values[s];
    if (values.empty()) {
        sampled.assign(temperature.size(), std::numeric_limits<double>::quiet_NaN());
        values.resize(temperature.size());
    }
    if (sampled[p] != temperature[p]) {
        values[p] = capture && uses_co2_eos(side(s).fluid)
            ? capture->serial.adjoint_transport(side(s).fluid, temperature[p], side(s).inlet_pressure)
            : evaluator.transport(side(s).fluid, temperature[p], side(s).inlet_pressure);
        sampled[p] = temperature[p];
    }
    return values[p];
}

}  // namespace tpmshx::full3d_detail
