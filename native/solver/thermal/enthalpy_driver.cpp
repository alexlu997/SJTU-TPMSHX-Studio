#include "tpmshx/enthalpy_driver.hpp"
#include "tpmshx/conservative_energy.hpp"
#include "tpmshx/kernel_timer.hpp"
#include "tpmshx/thread_pool.hpp"

#include "linalg/anderson.hpp"
#include "thermal/coupled_newton_loop.hpp"
#include "thermal/coupled_thermal_linear.hpp"
#include "thermal/enthalpy_jacobian.hpp"
#include "thermal/eos_pt_table.hpp"

#include <CoolProp/Exceptions.h>

#include <algorithm>
#include <array>
#include <atomic>
#include <chrono>
#include <cmath>
#include <future>
#include <limits>
#include <string>
#include <string_view>
#include <vector>

namespace tpmshx {
namespace {
std::size_t product(std::size_t a, std::size_t b) {
    if (!a || !b || a > std::numeric_limits<std::size_t>::max()/b)
        throw std::invalid_argument("invalid true-h grid extent");
    return a*b;
}

template <typename T> void check(ArrayView<T> field, std::size_t n, bool finite = true) {
    if (!field.data || field.size != n)
        throw std::invalid_argument("true-h array length does not match grid");
    if (finite) for (std::size_t p = 0; p < n; ++p)
        if (!std::isfinite(field[p])) throw std::invalid_argument("nonfinite true-h field");
}
void coefficient(ArrayView<const double> field, std::size_t n, bool positive) {
    check(field,n);
    for (std::size_t p = 0; p < n; ++p)
        if (positive ? field[p] <= 0. : field[p] < 0.)
            throw std::invalid_argument("invalid true-h physical coefficient");
}
ArrayView<const double> view(const std::vector<double>& a) { return {a.data(),a.size()}; }
ArrayView<const double> view(ArrayView<double> a) { return {a.data,a.size}; }
ArrayView<double> output(std::vector<double>& a) { return {a.data(),a.size()}; }

std::string location(const GridView& grid, std::size_t p, std::string_view stage) {
    return std::string(stage) + ": index=(" + std::to_string(p/(grid.ny*grid.nz)) + ", "
        + std::to_string((p/grid.nz)%grid.ny) + ", " + std::to_string(p%grid.nz) + ")";
}

struct Side {
    const EnthalpySideView& input;
    ArrayView<double> h, t;
    double hin = 0.;
    std::vector<double> cp, dh, k, star, temperature_star;
    Side(const EnthalpySideView& f, ArrayView<double> enthalpy, ArrayView<double> temperature,
         std::size_t n)
        : input(f), h(enthalpy), t(temperature), cp(n), dh(n), k(n), star(n),
          temperature_star(n) {}

    double conductivity(EnthalpyEOS& eos, std::size_t p, double evaluated) const {
        if(input.conductivity_source!=ConductivitySource::local_eos)
            return input.effective_conductivity[p];
        const double value=input.energy==EnergyRelation::eos_h_TP ? evaluated
            : eos.conductivity(input.fluid,t[p],input.pressure[p]);
        return input.epsilon[p]*value;
    }
    void transport(EnthalpyEOS& eos, std::size_t p, const EnthalpyProperties& properties) {
        cp[p]=properties.cp;k[p]=conductivity(eos,p,properties.conductivity);
        dh[p]=k[p]/properties.cp;
    }

    FluidView frozen() const {
        return {view(dh),view(cp),view(temperature_star),view(star),input.hv,
                input.mass_x,input.mass_y,input.mass_z,hin};
    }
    FluidEnergyView energy() const {
        return {view(h),view(t),input.hv,view(k),
                input.mass_x,input.mass_y,input.mass_z,hin};
    }
    model_h_coupled::CoupledSideView coupled_view() const {
        model_h_coupled::CoupledSideView sv;
        sv.fluid = input.fluid;
        sv.cp = nullptr;
        sv.conductivity = view(k);
        sv.hv = input.hv;
        sv.source = {};
        sv.mass = {input.mass_x, input.mass_y, input.mass_z};
        sv.boundary = {-1, 0.};
        sv.second_order = true;
        sv.strict_boundary = false;
        sv.solved = true;
        return sv;
    }
};

void retain_physical_audit(PhysicalHeatLedger* output, const GridView& grid,
        const Side& a, const Side& b, std::vector<double>& ra,
        std::vector<double>& rb, std::vector<double>& rs) {
    if (!output) return;
    PhysicalHeatLedger ledger;
    ledger.residual={std::move(ra),std::move(rb),std::move(rs)};
    const std::size_t planes[]{grid.ny*grid.nz,grid.ny*grid.nz,
        grid.nx*grid.nz,grid.nx*grid.nz,grid.nx*grid.ny,grid.nx*grid.ny};
    for (std::size_t phase=0;phase<3;++phase) for (std::size_t face=0;face<6;++face) {
        ledger.advective_out[phase][face].assign(planes[face],0.);
        ledger.diffusive_out[phase][face].assign(planes[face],0.);
    }
    const Side* sides[]{&a,&b};
    for (std::size_t side=0;side<2;++side) {
        const auto& f=*sides[side];
        ledger.advective_out[side]=enthalpy_boundary_power(grid,view(f.h),
            {f.input.mass_x,f.input.mass_y,f.input.mass_z},f.hin,true);
    }
    *output=std::move(ledger);
}

void check_inflow(const GridView& g, const EnthalpySideView& side) {
    if (side.inlet_direction < -1 || side.inlet_direction > 5)
        throw std::invalid_argument("invalid T energy inlet direction");
    if (side.inlet_direction == -1) return;
    const std::size_t extent[]{g.nx,g.ny,g.nz}, stride[]{g.ny*g.nz,g.nz,1};
    const ArrayView<const double> mass[]{side.mass_x,side.mass_y,side.mass_z};
    for (std::size_t i = 0; i < g.nx; ++i)
        for (std::size_t j = 0; j < g.ny; ++j)
            for (std::size_t k = 0; k < g.nz; ++k) {
                const std::size_t coord[]{i,j,k};
                const std::size_t face[]{(i*g.ny+j)*g.nz+k,
                    (i*(g.ny+1)+j)*g.nz+k,(i*g.ny+j)*(g.nz+1)+k};
                for (std::size_t axis = 0; axis < 3; ++axis) {
                    const int low = static_cast<int>(2*axis), high = low+1;
                    if ((coord[axis] == 0 && mass[axis][face[axis]] > 0.
                         && side.inlet_direction != low)
                        || (coord[axis]+1 == extent[axis] && mass[axis][face[axis]+stride[axis]] < 0.
                            && side.inlet_direction != high))
                        throw std::invalid_argument("T energy has exterior inflow without a defined inlet state");
                }
            }
}

}  // namespace

struct EnthalpyRun::Impl {
    GridView grid;
    EnthalpySideView a,b;
    ArrayView<const double> k_ss;
    EnthalpyStateView state;
    EnthalpyControl control;
    PhysicalHeatLedger* physical_audit;
    bool boundary=true,taken=false;
    std::size_t n=0;
    EnthalpyPhase phase=EnthalpyPhase::active;
    EnthalpyResult result{};
    EnthalpyEOS eos,aa_eos;
    std::optional<Side> side_a,side_b;
    std::vector<double> ra,rb,rs,old_solid;
    detail::Anderson aa;

    // Unified Coupled Newton-GMRES + 3D Block-GMG linear engine shared with ModelHRun3D.
    using SparseMatrix = model_h_coupled::SparseMatrix;
    SparseMatrix jacobian_;
    bool pattern_ready_ = false;
    model_h_coupled::CoupledThermalLinearSolver linear_;
    std::optional<EnthalpyFactorState> factor_, coarse_factor_;
    ThreadPool pool_{1};
    // Per-run adaptive (T, P) Cubic-Hermite cache for fast sCO2/CO2 iterations,
    // always verified/polished against exact HEOS before convergence or exit.
    std::array<EosPtTable, 2> pt_table_;
    std::array<double, 2> water_safe_t_max_{0., 0.};
    bool using_pt_table_ = false;
    // Persistent line-search trial scratch buffers to avoid O(n) OS page faults per Newton step.
    std::vector<double> tr_ta_, tr_tb_, tr_ts_, tr_ha_, tr_hb_, tr_cra_, tr_crb_, tr_crs_;
    std::array<std::vector<double>, 2> tr_cp_, tr_k_, tr_dh_;

    struct PropertyLane { EnthalpyEOS ordinary,trial; };
    std::vector<std::unique_ptr<PropertyLane>> property_lanes;
    template<class F> bool property_ranges(bool trial, F&& range_fn) {
        const auto lanes=std::min(control.cpu_threads,n);
        std::vector<std::exception_ptr> errors(lanes);
        std::atomic<bool> cancelled{false};
        auto poll=[&] {
            if(control.cancel && control.cancel(control.context)) cancelled.store(true);
        };
        property_lanes.resize(lanes-1);
        for(std::size_t lane=1;lane<lanes;++lane)
            if(!property_lanes[lane-1]) property_lanes[lane-1]=std::make_unique<PropertyLane>();
        auto run=[&](std::size_t lane) {
            try {
                auto& local=lane ? (trial ? property_lanes[lane-1]->trial : property_lanes[lane-1]->ordinary)
                                 : (trial ? aa_eos : eos);
                const std::size_t p_lo = n * lane / lanes;
                const std::size_t p_hi = n * (lane + 1) / lanes;
                range_fn(lane, p_lo, p_hi, local, cancelled, poll);
            } catch(...) { errors[lane]=std::current_exception(); }
        };
        if (pool_.thread_count() >= lanes && lanes > 1) {
            pool_.parallel_for(0, lanes, 1, [&](std::size_t l_lo, std::size_t l_hi) {
                for (std::size_t lane = l_lo; lane < l_hi; ++lane) run(lane);
            });
        } else {
            std::vector<std::future<void>> futures;
            futures.reserve(lanes-1);
            for(std::size_t lane=1;lane<lanes;++lane)
                futures.push_back(std::async(std::launch::async,run,lane));
            run(0);
            for(auto& future:futures) {
                while(future.wait_for(std::chrono::milliseconds(10))!=std::future_status::ready) {
                    try { if(trial) poll(); }
                    catch(...) { if(!errors[0]) errors[0]=std::current_exception();cancelled.store(true); }
                }
                future.get();
            }
        }
        for(const auto& error:errors) if(error) std::rethrow_exception(error);
        return cancelled.load();
    }
    template<class F> bool property_cells(bool trial,F&& cell) {
        return property_ranges(trial, [&](std::size_t lane, std::size_t p_lo, std::size_t p_hi,
                                          EnthalpyEOS& local, std::atomic<bool>& cancelled, auto& poll) {
            for(std::size_t p = p_lo; p < p_hi; ++p) {
                if(trial && lane==0 && (p & 255U)==0) poll();
                if(cancelled.load(std::memory_order_relaxed) || !cell(lane,p,local)) break;
            }
        });
    }

    Impl(const GridView& input_grid,const EnthalpySideView& input_a,const EnthalpySideView& input_b,
        ArrayView<const double> solid_k,EnthalpyStateView fields,const EnthalpyControl& options,
        PhysicalHeatLedger* output)
        :grid(input_grid),a(input_a),b(input_b),k_ss(solid_k),state(fields),control(options),physical_audit(output) {
        validate(true);prepare_sides();
        initialize_temperature();
        if(phase==EnthalpyPhase::active) initialize_update_scale();
    }
    Impl(const GridView& input_grid,const EnthalpySideView& input_a,const EnthalpySideView& input_b,
        ArrayView<const double> solid_k,EnthalpyStateView fields,const EnthalpyControl& options,
        PhysicalHeatLedger* ledger,const EnthalpyRunState& saved)
        :grid(input_grid),a(input_a),b(input_b),k_ss(solid_k),state(fields),control(options),physical_audit(ledger) {
        validate(false);validate_saved(saved);prepare_sides();prepare_scratch();
        if (saved.exact_heos_locked) {
            if (!using_pt_table_ || control.skip_final_heos_refresh || !saved.result.iterations)
                throw std::invalid_argument("invalid saved HEOS lock");
            using_pt_table_ = false;
        }
        if (saved.table_enabled != table_enabled())
            throw std::invalid_argument("saved HEOS table mask differs");
        result=saved.result;aa.restore(saved.acceleration);
        const std::array<Side*,2> sides{&*side_a,&*side_b};
        for(std::size_t s=0;s<2;++s) {
            const auto& f = sides[s]->input;
            const double expected_hin = eos.evaluate_state(
                f.fluid, f.inlet_temperature, f.inlet_pressure,
                s == 0 ? "T energy inlet A" : "T energy inlet B", f.energy).enthalpy;
            if (result.inlet_enthalpy[s] != expected_hin)
                throw std::invalid_argument("saved energy inlet enthalpy differs");
            sides[s]->hin = expected_hin;
        }
        auto check_factor_k = [&](const EnthalpyFactorState& anchor) {
            for (std::size_t s = 0; s < 2; ++s) {
                const auto& inp = sides[s]->input;
                if (inp.conductivity_source != ConductivitySource::local_eos) {
                    const auto& fk = anchor.inputs[3 * s + 2];
                    if (fk.size() != n)
                        throw std::invalid_argument("true-h array length does not match grid");
                    for (std::size_t p = 0; p < n; ++p) {
                        if (fk[p] != inp.effective_conductivity[p])
                            throw std::invalid_argument("saved HEOS factor conductivity differs");
                    }
                }
            }
        };
        if (saved.coarse_factor) {
            check_factor_k(*saved.coarse_factor);
            restore_factor(*saved.coarse_factor);
        }
        if (saved.factor) {
            check_factor_k(*saved.factor);
            restore_factor(*saved.factor);
            if (saved.coarse_factor.has_value() != coarse_factor_.has_value())
                throw std::invalid_argument("saved HEOS coarse factor differs");
            if (!saved.factor_valid) linear_.invalidate(true);
        }
        for(std::size_t s=0;s<2;++s) {
            auto& side=*sides[s];const auto& from=saved.sides[s];
            side.cp=from.transport[0];side.dh=from.transport[1];side.k=from.transport[2];
        }
        const ArrayView<double> fields_to_restore[]{state.h_a,state.h_b,state.a,state.b,state.solid};
        for(std::size_t i=0;i<5;++i)
            std::copy(saved.fields[i].begin(),saved.fields[i].end(),fields_to_restore[i].data);
        auto verify_side_properties = [&](std::size_t s, const double* t_ptr, const double* h_ptr,
                                          const double* cp_ptr, const double* k_ptr,
                                          const double* dh_ptr, bool use_table, const char* err_msg) {
            const auto& inp = sides[s]->input;
            const bool local_eos_k = (inp.conductivity_source == ConductivitySource::local_eos);
            const bool eos_h_tp = (inp.energy == EnergyRelation::eos_h_TP);
            const bool fast_sc = !use_table && uses_co2_eos(inp.fluid) && eos_h_tp
                && eos.is_verified_supercritical_box(inp.fluid, t_ptr, inp.pressure.data, n);
            std::atomic<int> mismatch{0};
            property_ranges(false, [&](std::size_t, std::size_t p_lo, std::size_t p_hi,
                                       EnthalpyEOS& local, std::atomic<bool>&, auto&) {
                if (mismatch.load(std::memory_order_relaxed)) return;
                if (fast_sc) {
                    const std::size_t cnt = p_hi - p_lo;
                    std::vector<double> hc(cnt), cpc(cnt), kc(local_eos_k ? cnt : 0U);
                    static const std::string empty;
                    local.evaluate_supercritical_range(
                        inp.fluid, t_ptr + p_lo, inp.pressure.data + p_lo, cnt,
                        hc.data(), cpc.data(), local_eos_k ? kc.data() : nullptr,
                        local_eos_k, empty);
                    for (std::size_t i = 0; i < cnt; ++i) {
                        const std::size_t p = p_lo + i;
                        const double kv = local_eos_k ? inp.epsilon[p] * kc[i] : inp.effective_conductivity[p];
                        const double dhv = kv / cpc[i];
                        if (h_ptr[p] != hc[i] || cp_ptr[p] != cpc[i] || k_ptr[p] != kv
                            || (dh_ptr && dh_ptr[p] != dhv)) {
                            mismatch.store(1, std::memory_order_relaxed);
                            return;
                        }
                    }
                    return;
                }
                for (std::size_t p = p_lo; p < p_hi; ++p) {
                    if (mismatch.load(std::memory_order_relaxed)) return;
                    const double tp = t_ptr[p], pp = inp.pressure[p];
                    EnthalpyPTState actual{};
                    bool from_table = false;
                    if (use_table && pt_table_[s].valid()) {
                        from_table = pt_table_[s].lookup_energy(tp, pp, actual);
                    }
                    if (!from_table) {
                        actual = eval_side_state_fast(s, tp, pp, p, "saved energy state", local, false);
                    }
                    double kv = 0.;
                    if (!local_eos_k) {
                        kv = inp.effective_conductivity[p];
                    } else {
                        const double raw_k = eos_h_tp ? actual.conductivity
                            : local.conductivity(inp.fluid, tp, pp);
                        kv = inp.epsilon[p] * raw_k;
                    }
                    const double dhv = kv / actual.cp;
                    if (h_ptr[p] != actual.enthalpy || cp_ptr[p] != actual.cp || k_ptr[p] != kv
                        || (dh_ptr && dh_ptr[p] != dhv)) {
                        mismatch.store(1, std::memory_order_relaxed);
                        return;
                    }
                }
            });
            if (mismatch.load(std::memory_order_relaxed)) throw std::invalid_argument(err_msg);
        };
        for (std::size_t s = 0; s < 2; ++s) {
            verify_side_properties(s, sides[s]->t.data, sides[s]->h.data,
                sides[s]->cp.data(), sides[s]->k.data(), sides[s]->dh.data(),
                using_pt_table_, "saved energy properties differ");
        }
        if (result.iterations == 1) {
            const auto& prev = aa.x.front();
            double expected_dt = 0., max_t_mag = 1.;
            for (std::size_t p = 0; p < n; ++p) {
                const double pa = prev[static_cast<Eigen::Index>(p)];
                const double pb = prev[static_cast<Eigen::Index>(n + p)];
                const double ps = prev[static_cast<Eigen::Index>(2 * n + p)];
                expected_dt = std::max({expected_dt,
                    std::abs(state.a[p] - pa),
                    std::abs(state.b[p] - pb),
                    std::abs(state.solid[p] - ps)});
                max_t_mag = std::max({max_t_mag, std::abs(state.a[p]), std::abs(state.b[p]),
                                      std::abs(state.solid[p]), std::abs(pa), std::abs(pb), std::abs(ps)});
            }
            const double dt_tol = 4.0 * std::numeric_limits<double>::epsilon() * max_t_mag;
            if (!result.temperature_update || std::abs(*result.temperature_update - expected_dt) > dt_tol)
                throw std::invalid_argument("saved energy temperature update differs");
            auto verify_factor_anchor = [&](const EnthalpyFactorState& anchor, const char* err_msg) {
                for (std::size_t s = 0; s < 2; ++s) {
                    verify_side_properties(s, prev.data() + s * n,
                        anchor.inputs[3 * s].data(),
                        anchor.inputs[3 * s + 1].data(),
                        anchor.inputs[3 * s + 2].data(),
                        nullptr, pt_table_[s].valid(), err_msg);
                }
            };
            if (saved.coarse_factor) {
                verify_factor_anchor(*saved.coarse_factor, "saved HEOS coarse factor anchor differs");
            }
            if (saved.factor) {
                verify_factor_anchor(*saved.factor, "saved HEOS factor anchor differs");
            }
        }
        // A saved audit contains the totals. Reconstruct the Newton right-hand side too.
        if (result.final_audit) {
            const auto audit = thermal_energy_audit_sou(grid, side_a->energy(), side_b->energy(),
                view(state.solid), k_ss, output(ra), output(rb), output(rs), &pool_);
            const auto& saved_audit = *result.final_audit;
            const double expected_imbalance = std::abs(audit.net)
                / std::max({std::abs(audit.q_a), std::abs(audit.q_b), 1e-30});
            if (audit.q_a != saved_audit.q_a || audit.q_b != saved_audit.q_b
                || audit.net != saved_audit.net || audit.denominator != saved_audit.denominator
                || audit.solid_abs_sum != saved_audit.solid_abs_sum
                || audit.fluid_abs_sum[0] != saved_audit.fluid_abs_sum[0]
                || audit.fluid_abs_sum[1] != saved_audit.fluid_abs_sum[1]
                || audit.fluid_cell_max[0] != saved_audit.fluid_cell_max[0]
                || audit.fluid_cell_max[1] != saved_audit.fluid_cell_max[1]
                || audit.equation_ratio != saved_audit.equation_ratio
                || audit.coupled_ratio != saved_audit.coupled_ratio
                || result.q_a != audit.q_a || result.q_b != audit.q_b
                || result.energy_imbalance != expected_imbalance)
                throw std::invalid_argument("saved energy residual differs");
        }
    }
    void validate(bool initial) {
        if(!control.cpu_threads)throw std::invalid_argument("CPU thread count must be positive");
        if(control.algorithm!=EnthalpyAlgorithm::temperature_sou)
            throw std::invalid_argument("retired or unknown conservative energy algorithm; use T-SOU");
        validate_temperature(initial);
    }
    void validate_temperature(bool initial) {
        if (!control.max_iterations || !std::isfinite(control.omega)
            || control.omega <= 0. || control.omega > 1.
            || !std::isfinite(control.temperature_update_tolerance) || control.temperature_update_tolerance <= 0.)
            throw std::invalid_argument("invalid T energy numerical controls");
        if (control.require_enthalpy_update_on_temperature
            && (!std::isfinite(control.update_tolerance) || control.update_tolerance <= 0.))
            throw std::invalid_argument("T energy h-update tolerance must be finite and positive");
        for (const auto limit : {control.coupled_energy_tolerance,control.equation_energy_tolerance})
            if (limit && (!std::isfinite(*limit) || *limit <= 0.))
                throw std::invalid_argument("T energy tolerances must be finite and positive");
        const auto maximum = std::numeric_limits<std::size_t>::max();
        if (grid.nx == maximum || grid.ny == maximum || grid.nz == maximum)
            throw std::invalid_argument("invalid T energy grid extent");
        n = product(product(grid.nx,grid.ny),grid.nz);
        coefficient(grid.dx,grid.nx,true); coefficient(grid.dy,grid.ny,true); coefficient(grid.dz,grid.nz,true);
        coefficient(k_ss,n,false);
        for (const auto* f : {&a,&b}) {
            check(f->pressure,n,false);
            coefficient(f->epsilon,n,false); coefficient(f->hv,n,false);
            check(f->mass_x,product(product(grid.nx+1,grid.ny),grid.nz));
            check(f->mass_y,product(product(grid.nx,grid.ny+1),grid.nz));
            check(f->mass_z,product(product(grid.nx,grid.ny),grid.nz+1));
            check_inflow(grid,*f);
        }
        check(state.h_a,n,false); check(state.h_b,n,false);
        check(state.a,n,false); check(state.b,n,false); check(state.solid,n,initial && state.warm_solid);
    }
    void prepare_sides() {
        for(const auto* side:{&a,&b}) {
            if(side->energy!=EnergyRelation::eos_h_TP && side->energy!=EnergyRelation::integral_cp_T)
                throw std::invalid_argument("invalid conservative energy relation");
            if(side->energy==EnergyRelation::integral_cp_T)model_h_coefficients(side->fluid);
            if(side->conductivity_source==ConductivitySource::prepared
                || side->conductivity_source==ConductivitySource::outer_transport)
                coefficient(side->effective_conductivity,n,false);
            else if(side->conductivity_source!=ConductivitySource::local_eos
                || side->effective_conductivity.size)
                throw std::invalid_argument("invalid conservative conductivity source");
        }
        side_a.emplace(a,state.h_a,state.a,n);
        side_b.emplace(b,state.h_b,state.b,n);
    }
    std::array<double,2> update_scale(const std::array<double,2>& inlet_enthalpy) {
        std::array<double,2> scale;
        if(!control.reference_independent_update) {
            scale.fill(std::max(std::abs(inlet_enthalpy[0]-inlet_enthalpy[1]),1.));
            return scale;
        }
        const double difference=std::abs(a.inlet_temperature-b.inlet_temperature);
        const EnthalpySideView* sides[]{&a,&b};
        for(std::size_t side=0;side<2;++side) {
            const auto& input=*sides[side];
            const auto properties=eos.evaluate(input.fluid,input.inlet_temperature,input.inlet_pressure,input.energy);
            scale[side]=std::max(properties.cp*difference,1.);
            if(!std::isfinite(scale[side]))
                throw std::domain_error("nonfinite enthalpy update scale");
        }
        return scale;
    }
    void initialize_update_scale() {
        result.reference_independent_update=control.reference_independent_update;
        result.enthalpy_update_scale=update_scale(result.inlet_enthalpy);
    }
    std::array<bool, 2> table_enabled() const {
        return {using_pt_table_ && pt_table_[0].valid(), using_pt_table_ && pt_table_[1].valid()};
    }
    void prepare_pt_tables() {
        using_pt_table_ = false;
        water_safe_t_max_ = {0., 0.};
        for (auto& tbl : pt_table_) tbl.clear();
        const std::array<const EnthalpySideView*, 2> inp{&a, &b};
        // Precompute exact conservative single-phase liquid water ceiling at P_min
        // so interior liquid water cells skip per-cell CoolProp phase validation.
        for (std::size_t s = 0; s < 2; ++s) {
            if (inp[s]->fluid == Fluid::water && inp[s]->energy == EnergyRelation::integral_cp_T && n >= 256) {
                double p_min = inp[s]->inlet_pressure;
                for (std::size_t p = 0; p < n; ++p) p_min = std::min(p_min, inp[s]->pressure[p]);
                if (std::isfinite(p_min) && p_min >= 5e4) {
                    // Bisect exact CoolProp water validation once (< 0.1 ms) to get a strictly
                    // verified liquid ceiling at P_min.
                    double lo = 274.0, hi = 640.0;
                    try {
                        eos.validate(Fluid::water, lo, p_min, "water box lo");
                        for (int it = 0; it < 18; ++it) {
                            const double mid = 0.5 * (lo + hi);
                            try {
                                eos.validate(Fluid::water, mid, p_min, "water box probe");
                                lo = mid;
                            } catch (...) {
                                hi = mid;
                            }
                        }
                        water_safe_t_max_[s] = std::max(0., lo - 0.5);
                    } catch (...) {
                        water_safe_t_max_[s] = 0.;
                    }
                }
            }
        }
        auto* capture = AdjointEosCapture::get(control);
        if (n < 4096 || (capture && capture->locked)) return;
        const double t_lo = std::min(a.inlet_temperature, b.inlet_temperature);
        const double t_hi = std::max(a.inlet_temperature, b.inlet_temperature);
        for (std::size_t s = 0; s < 2; ++s) {
            if (!uses_co2_eos(inp[s]->fluid) || inp[s]->energy != EnergyRelation::eos_h_TP) continue;
            double p_min = inp[s]->inlet_pressure, p_max = inp[s]->inlet_pressure;
            for (std::size_t p = 0; p < n; ++p) {
                p_min = std::min(p_min, inp[s]->pressure[p]);
                p_max = std::max(p_max, inp[s]->pressure[p]);
            }
            const std::size_t nt = control.skip_final_heos_refresh ? 513U : 1025U;
            const std::size_t np = ((p_max - p_min) <= 0.02 * std::max(p_min, 1.0)) ? 3U : 9U;
            if (pt_table_[s].build_energy(inp[s]->fluid, inp[s]->energy, t_lo, t_hi, p_min, p_max, pool_, nt, np)) {
                if (capture) pt_table_[s].observe(capture->energy[s]);
                using_pt_table_ = true;
            }
        }
    }

    EnthalpyPTState exact_state(EnthalpyEOS& local, const EnthalpySideView& inp, double t, double p,
                                std::size_t index, const char* tag) const {
        try {
            static const std::string empty;
            return local.evaluate_state(inp.fluid, t, p, empty, inp.energy, AdjointEosCapture::get(control) != nullptr);
        } catch (const WaterStateError& error) {
            throw WaterStateError(location(grid, index, tag) + error.what());
        } catch (const std::invalid_argument& error) {
            if (error.what()[0] != ':') throw;
            throw std::invalid_argument(location(grid, index, tag) + error.what());
        } catch (const std::domain_error& error) {
            if (error.what()[0] != ':') throw;
            throw std::domain_error(location(grid, index, tag) + error.what());
        }
    }

    EnthalpyPTState eval_side_state_fast(std::size_t s, double T, double P, std::size_t cell_idx,
                                         const char* tag, EnthalpyEOS& local, bool allow_table) const {
        const auto& inp = (s == 0) ? a : b;
        if (allow_table && using_pt_table_ && pt_table_[s].valid()) {
            EnthalpyPTState cached{};
            if (pt_table_[s].lookup_energy(T, P, cached)) return cached;
        }
        // Fast inline path for integral_cp_T (Air / verified single-phase liquid Water):
        // avoids per-cell string allocations and CoolProp water validation inside the hot loop.
        if (inp.energy == EnergyRelation::integral_cp_T
            && inp.conductivity_source != ConductivitySource::local_eos
            && std::isfinite(T) && std::isfinite(P) && T > 0. && P > 0.
            && (inp.fluid == Fluid::air
                || (inp.fluid == Fluid::water && T >= 273.5 && T <= water_safe_t_max_[s]))) {
            const auto& coeffs = model_h_coefficients(inp.fluid);
            const double h = model_enthalpy(T, coeffs);
            const double cp = model_heat_capacity(T, coeffs);
            if (std::isfinite(h) && std::isfinite(cp) && cp > 0.) {
                return {h, cp, 0.};
            }
        }
        return exact_state(local, inp, T, P, cell_idx, tag);
    }

    void refresh_exact_heos() {
        TPMSHX_TIMER(heos_refresh);
        auto& sa = *side_a;
        auto& sb = *side_b;
        const std::array<Side*, 2> sides{&sa, &sb};
        for (std::size_t s = 0; s < 2; ++s) {
            auto& sd = *sides[s];
            const auto& inp = sd.input;
            if (!uses_co2_eos(inp.fluid) || inp.energy != EnergyRelation::eos_h_TP) continue;
            if (auto* capture = AdjointEosCapture::get(control); capture && pt_table_[s].valid())
                ++capture->energy[s].switches;
            const char* tag = (s == 0) ? "HEOS verify A" : "HEOS verify B";
            const bool warm_sc = !AdjointEosCapture::get(control)
                && eos.is_verified_supercritical_box(inp.fluid, sd.t.data, inp.pressure.data, n);
            const bool local_eos_k = (inp.conductivity_source == ConductivitySource::local_eos);
            property_ranges(false, [&](std::size_t, std::size_t p_lo, std::size_t p_hi,
                                       EnthalpyEOS& local, std::atomic<bool>&, auto&) {
                if (warm_sc) {
                    static const std::string empty;
                    local.evaluate_supercritical_range(
                        inp.fluid, sd.t.data + p_lo, inp.pressure.data + p_lo, p_hi - p_lo,
                        sd.h.data + p_lo, sd.cp.data() + p_lo, sd.k.data() + p_lo,
                        local_eos_k, empty);
                    for (std::size_t p = p_lo; p < p_hi; ++p) {
                        const double kv = local_eos_k
                            ? inp.epsilon[p] * sd.k[p]
                            : inp.effective_conductivity[p];
                        sd.k[p] = kv;
                        sd.dh[p] = kv / sd.cp[p];
                    }
                } else {
                    for (std::size_t p = p_lo; p < p_hi; ++p) {
                        const auto actual = exact_state(local, inp, sd.t[p], inp.pressure[p], p, tag);
                        sd.h[p] = actual.enthalpy;
                        sd.transport(local, p, {actual.cp, actual.conductivity});
                    }
                }
            });
        }
        result.final_audit = thermal_energy_audit_sou(
            grid, sa.energy(), sb.energy(), view(state.solid), k_ss, output(ra), output(rb), output(rs), &pool_);
        const auto& audit = *result.final_audit;
        result.q_a = audit.q_a;
        result.q_b = audit.q_b;
        result.energy_imbalance = std::abs(audit.net)
            / std::max({std::abs(audit.q_a), std::abs(audit.q_b), 1e-30});
    }

    void prepare_scratch() {
        ra.resize(n);rb.resize(n);rs.resize(n);
        old_solid.resize(n);
        if (grid.nz > 1 && n >= 2048 && control.cpu_threads > 1) {
            pool_.resize(control.cpu_threads);
        }
        prepare_pt_tables();
    }
    void initialize_temperature() {
        auto& sa=*side_a;auto& sb=*side_b;
        const std::array<Side*,2> sides{&sa,&sb};
        const std::array<bool,2> warm{state.warm_a,state.warm_b};
        result.algorithm = control.algorithm;
        result.picard_relaxation = .6;
        result.stop = EnthalpyStop::cancelled;
        if (control.cancel && control.cancel(control.context)) { phase=EnthalpyPhase::cancelled;return; }
        prepare_scratch();
        for (std::size_t s = 0; s < sides.size(); ++s) {
            auto& side = *sides[s];
            const auto& f = side.input;
            const std::string name = s == 0 ? "A" : "B";
            side.hin = eos.evaluate_state(f.fluid,f.inlet_temperature,f.inlet_pressure,"T energy inlet "+name,
                                          f.energy, AdjointEosCapture::get(control) != nullptr).enthalpy;
            const char* init_tag = s == 0 ? "T energy initial state A" : "T energy initial state B";
            property_cells(false,[&](std::size_t,std::size_t p,EnthalpyEOS& local) {
                const double initial_temperature = warm[s] ? side.t[p] : f.inlet_temperature;
                const auto actual = eval_side_state_fast(s,initial_temperature,f.pressure[p],p,init_tag,local,true);
                side.t[p] = initial_temperature; side.h[p] = actual.enthalpy;
                side.transport(local,p,{actual.cp,actual.conductivity});
                return true;
            });
        }
        result.inlet_enthalpy = {sa.hin,sb.hin};
        if (!state.warm_solid)
            std::fill_n(state.solid.data,n,.5*(a.inlet_temperature+b.inlet_temperature));
    }

    // Reserve exact CSR sparsity pattern for 3*n coupled Jacobian (cell p -> DOFs 3*p + {0,1,2}).
    std::array<enthalpy_detail::EnthalpyJacobianSide, 2> jacobian_sides() const {
        return {{
            {a.hv, {a.mass_x, a.mass_y, a.mass_z}, view(side_a->h), view(side_a->cp), view(side_a->k), side_a->hin},
            {b.hv, {b.mass_x, b.mass_y, b.mass_z}, view(side_b->h), view(side_b->cp), view(side_b->k), side_b->hin}
        }};
    }

    void ensure_newton_pattern() {
        if (pattern_ready_) return;
        enthalpy_detail::build_enthalpy_jacobian_pattern(grid, jacobian_sides(), jacobian_, pool_);
        linear_.prepare_pattern(jacobian_, pool_);
        pattern_ready_ = true;
    }

    // Lock-free parallel assembly of J = -dr/dT at current (T, h, cp, k).
    // second_order=true assembles exact J_SOU; second_order=false assembles M-matrix
    // J_FOU for defect-correction Newton globalization across non-smooth minmod kinks.
    void assemble_newton_jacobian(bool second_order = true) {
        TPMSHX_TIMER(jac_asm);
        ensure_newton_pattern();
        enthalpy_detail::assemble_enthalpy_jacobian(grid, jacobian_sides(), k_ss, second_order, jacobian_, pool_);
    }

    void restore_factor(const EnthalpyFactorState& anchor) {
        const std::array<Side*, 2> sides{&*side_a, &*side_b};
        for (std::size_t s = 0; s < 2; ++s) {
            const auto& h = anchor.inputs[3*s];
            check(view(h), n);
            coefficient(view(anchor.inputs[3*s+1]), n, true);
            coefficient(view(anchor.inputs[3*s+2]), n, false);
            std::copy_n(h.data(), n, sides[s]->h.data);
            sides[s]->cp = anchor.inputs[3*s+1];
            sides[s]->k = anchor.inputs[3*s+2];
        }
        assemble_newton_jacobian(anchor.second_order);
        if (!build_newton_preconditioner(anchor.second_order))
            throw std::invalid_argument("cannot restore saved HEOS factors");
    }

    bool build_newton_preconditioner(bool second_order) {
        TPMSHX_TIMER(gmg_build);
        const detail::EnergyMesh mesh(grid);
        const auto sv_a = side_a->coupled_view();
        const auto sv_b = side_b->coupled_view();
        const std::array<ArrayView<const double>, 3> cur_views{
            view(side_a->t), view(side_b->t), view(state.solid)
        };
        if (!linear_.build_preconditioner(
                grid, mesh, sv_a, sv_b, k_ss, true, cur_views, jacobian_,
                view(side_a->cp), view(side_b->cp), pool_)) return false;
        if (!linear_.reused_coarse()) coarse_factor_.reset();
        else if (!coarse_factor_) coarse_factor_ = std::move(factor_);
        auto& anchor = factor_.emplace();
        anchor.second_order = second_order;
        const std::array<Side*, 2> sides{&*side_a, &*side_b};
        for (std::size_t s = 0; s < 2; ++s) {
            const auto& side = *sides[s];
            anchor.inputs[3*s].assign(side.h.data, side.h.data + n);
            anchor.inputs[3*s+1] = side.cp;
            anchor.inputs[3*s+2] = side.k;
        }
        return true;
    }

    bool check_convergence(double temperature_update, const EnergyAudit& audit) {
        return temperature_update <= control.temperature_update_tolerance
            && (!control.require_legacy_direct_gates
                || (result.residual < control.update_tolerance && result.energy_imbalance < .05))
            && (!control.require_enthalpy_update_on_temperature || result.residual <= control.update_tolerance)
            && (!control.coupled_energy_tolerance || audit.coupled_ratio <= *control.coupled_energy_tolerance)
            && (!control.equation_energy_tolerance || audit.equation_ratio <= *control.equation_energy_tolerance);
    }

    void record_aa_anchor(const Side& sa, const Side& sb) {
        // Keep snapshot/restore invariant `(iterations == 0) == aa.x.empty()` valid
        // without allocating multi-step Anderson buffers on ultra-fine grids.
        if (aa.x.empty() || n < 32768) {
            Eigen::VectorXd prev(3 * n), cur(3 * n);
            for (std::size_t p = 0; p < n; ++p) {
                prev[static_cast<Eigen::Index>(p)] = sa.temperature_star[p];
                prev[static_cast<Eigen::Index>(n + p)] = sb.temperature_star[p];
                prev[static_cast<Eigen::Index>(2 * n + p)] = old_solid[p];
                cur[static_cast<Eigen::Index>(p)] = sa.t[p];
                cur[static_cast<Eigen::Index>(n + p)] = sb.t[p];
                cur[static_cast<Eigen::Index>(2 * n + p)] = state.solid[p];
            }
            if (prev.allFinite() && cur.allFinite()) {
                aa.push(std::move(prev), cur);
            }
        }
    }

    // Execute one pure-Newton globalization attempt on the unified CoupledThermalLinearSolver.
    // mode: 0 = exact J_SOU adaptive GMRES, 1 = exact J_SOU tight 1e-7 GMRES,
    //       2 = M-matrix J_FOU defect-correction Newton (crosses non-smooth minmod kinks
    //           without ever falling back to Gauss-Seidel Picard sweeps),
    //       3 = far-from-equilibrium J_FOU predictor (accepted only on strong exact-SOU drop).
    bool try_newton_step(int mode, const Eigen::VectorXd& rhs, const EnergyAudit& cur_audit,
                         double cur_res_norm, bool& cancelled_out, bool& linear_failed) {
        linear_failed = false;
        auto& sa = *side_a;
        auto& sb = *side_b;
        const std::array<Side*, 2> sides{&sa, &sb};

        const bool use_sou_jac = (mode != 2 && mode != 3);
        assemble_newton_jacobian(use_sou_jac);
        bool factor_reused = true;
        const bool wrong_order = !factor_ || factor_->second_order != use_sou_jac;
        // Large temperature steps shift active minmod branches; refresh only the fine
        // RAS-ILU(0) subdomains while keeping the coarse hierarchy intact.
        const bool stale_sou = use_sou_jac && factor_ && result.temperature_update
            && *result.temperature_update > 2.5e-3;
        if (!linear_.valid() || mode == 1 || wrong_order || stale_sou) {
            if (mode == 1 || wrong_order || stale_sou) linear_.invalidate(true);
            if (!build_newton_preconditioner(use_sou_jac)) return false;
            factor_reused = false;
        }

        model_h_coupled::GmresPolicy policy = (grid.nz > 1)
            ? model_h_coupled::GmresPolicy{}
            : model_h_coupled::gmres_policy_2d();
        if (grid.nz > 1 && n >= 100000) {
            policy.mid_rebuild_krylov = 45;
            policy.slow_invalidate_krylov = 55;
        }
        const double eq_ratio = cur_audit.equation_ratio;
        if (n < 8192) {
            policy.true_residual_limit = (mode == 2) ? 1e-6 : 1e-8;
        } else if (mode == 1) {
            policy.true_residual_limit = 1e-7;
        } else if (mode == 2 || mode == 3) {
            policy.true_residual_limit = (mode == 3) ? 1e-3 : 1e-4;
        } else if (control.skip_final_heos_refresh) {
            policy.true_residual_limit = (eq_ratio > 1e-5) ? 3e-2 : 2e-2;
        } else if (!result.temperature_update) {
            policy.true_residual_limit = (eq_ratio > 1e-7) ? 2e-2 : 5e-3;
        } else if (eq_ratio > 1e-8 && *result.temperature_update > 1e-5) {
            policy.true_residual_limit = 2.5e-2;
        } else if (eq_ratio > 1e-10) {
            policy.true_residual_limit = 3e-3;
        } else {
            policy.true_residual_limit = 1e-2;
        }

        auto rebuild_precond = [&]() {
            if (!build_newton_preconditioner(use_sou_jac)) throw std::domain_error("true-h preconditioner rebuild failed");
        };
        auto is_cancelled = [&]() {
            return control.cancel && control.cancel(control.context);
        };

        model_h_coupled::GmresStepOutcome gmres_out;
        try {
            gmres_out = linear_.solve(
                jacobian_, rhs, policy, factor_reused, rebuild_precond, is_cancelled,
                model_h_coupled::GmresDiagnosticContext{"true_h", result.iterations}, pool_);
        } catch (const model_h_coupled::CancelledSignal&) {
            cancelled_out = true;
            return true;
        } catch (...) {
            linear_.clear();
            factor_.reset(); coarse_factor_.reset();
            linear_failed = true;
            return false;
        }

        const double max_delta = gmres_out.delta.cwiseAbs().maxCoeff();
        if (!std::isfinite(max_delta) || max_delta == 0.) return false;

        // Compute per-side physical-envelope safe initial step alpha so trial 0 stays
        // inside single-phase liquid water / sCO2 bounds without wasting 1M EOS trials.
        std::array<double, 2> t_lo_side{100., 100.}, t_hi_side{2900., 2900.};
        for (std::size_t s = 0; s < 2; ++s) {
            const auto fl = sides[s]->input.fluid;
            if (fl == Fluid::sco2) {
                t_lo_side[s] = model_coefficients::sco2_temperature_range[0] + 0.5;
                t_hi_side[s] = model_coefficients::sco2_temperature_range[1] - 0.5;
            } else if (fl == Fluid::co2) {
                t_lo_side[s] = 217.5;
                t_hi_side[s] = 1990.0;
            } else if (fl == Fluid::water) {
                t_lo_side[s] = 274.0;
                double p_min = sides[s]->input.inlet_pressure;
                for (std::size_t p = 0; p < n; ++p) p_min = std::min(p_min, sides[s]->input.pressure[p]);
                double cur_max_t = 274.0;
                for (std::size_t p = 0; p < n; ++p) cur_max_t = std::max(cur_max_t, sides[s]->temperature_star[p]);
                double t_sat_est = 372.0;
                if (p_min > 101325.) {
                    t_sat_est = 1. / (1. / 373.15 - (8.31446 / 40650.) * std::log(std::min(p_min, 21.5e6) / 101325.)) - 2.0;
                }
                t_hi_side[s] = std::max(cur_max_t + 0.5, std::min(t_sat_est, 640.0));
            }
        }
        auto safe_alpha_chunk = [&](std::size_t lo, std::size_t hi) {
            double a_lim = 1.0;
            const double* dp = gmres_out.delta.data();
            for (std::size_t p = lo; p < hi; ++p) {
                const double da = dp[3 * p + 0];
                const double db = dp[3 * p + 1];
                if (da > 0. && sa.temperature_star[p] + a_lim * da > t_hi_side[0] && sa.temperature_star[p] < t_hi_side[0])
                    a_lim = std::min(a_lim, 0.9 * (t_hi_side[0] - sa.temperature_star[p]) / da);
                if (da < 0. && sa.temperature_star[p] + a_lim * da < t_lo_side[0] && sa.temperature_star[p] > t_lo_side[0])
                    a_lim = std::min(a_lim, 0.9 * (t_lo_side[0] - sa.temperature_star[p]) / da);
                if (db > 0. && sb.temperature_star[p] + a_lim * db > t_hi_side[1] && sb.temperature_star[p] < t_hi_side[1])
                    a_lim = std::min(a_lim, 0.9 * (t_hi_side[1] - sb.temperature_star[p]) / db);
                if (db < 0. && sb.temperature_star[p] + a_lim * db < t_lo_side[1] && sb.temperature_star[p] > t_lo_side[1])
                    a_lim = std::min(a_lim, 0.9 * (t_lo_side[1] - sb.temperature_star[p]) / db);
            }
            return a_lim;
        };
        const double alpha_env = (pool_.thread_count() > 1 && n >= 16384)
            ? pool_.parallel_reduce(0, n, 8192, 1.0, safe_alpha_chunk, [](double u, double v) { return std::min(u, v); })
            : safe_alpha_chunk(0, n);
        const double alpha0 = std::min((max_delta > 150.) ? (150. / max_delta) : 1.0, std::max(alpha_env, 1. / 65536.));
        const std::array<std::size_t, 2> side_order = (uses_co2_eos(a.fluid) && !uses_co2_eos(b.fluid))
            ? std::array<std::size_t, 2>{1, 0} : std::array<std::size_t, 2>{0, 1};

        if (tr_ta_.size() != n) {
            tr_ta_.resize(n); tr_tb_.resize(n); tr_ts_.resize(n);
            tr_ha_.resize(n); tr_hb_.resize(n);
            tr_cra_.resize(n); tr_crb_.resize(n); tr_crs_.resize(n);
            for (std::size_t s = 0; s < 2; ++s) {
                tr_cp_[s].resize(n); tr_k_[s].resize(n); tr_dh_[s].resize(n);
            }
        }
        auto& ta = tr_ta_; auto& tb = tr_tb_; auto& ts = tr_ts_;
        auto& ha = tr_ha_; auto& hb = tr_hb_;
        auto& cra = tr_cra_; auto& crb = tr_crb_; auto& crs = tr_crs_;
        auto eval_alpha = [&](double alpha, double& trial_dT, double& trial_dh,
                              EnergyAudit& cand_audit, double& cand_res_norm) -> coupled_newton::TrialStatus {
            TPMSHX_TIMER(trial_eval);
            if (is_cancelled()) { cancelled_out = true; return coupled_newton::TrialStatus::cancelled; }
            struct StepCheck { double dT = 0.; int ok = 1; };
            auto upd_chunk = [&](std::size_t lo, std::size_t hi) {
                StepCheck loc;
                const double* dp = gmres_out.delta.data();
                for (std::size_t p = lo; p < hi; ++p) {
                    const double da = alpha * dp[3 * p + 0];
                    const double db = alpha * dp[3 * p + 1];
                    const double ds = alpha * dp[3 * p + 2];
                    const double nta = sa.temperature_star[p] + da;
                    const double ntb = sb.temperature_star[p] + db;
                    const double nts = old_solid[p] + ds;
                    ta[p] = nta; tb[p] = ntb; ts[p] = nts;
                    if (!std::isfinite(nta) || !std::isfinite(ntb) || !std::isfinite(nts)
                        || nta <= 0. || ntb <= 0.) {
                        loc.ok = 0; break;
                    }
                    loc.dT = std::max({loc.dT, std::abs(da), std::abs(db), std::abs(ds)});
                }
                return loc;
            };
            const StepCheck sc = (pool_.thread_count() > 1 && n >= 16384)
                ? pool_.parallel_reduce(0, n, 8192, StepCheck{}, upd_chunk,
                    [](const StepCheck& u, const StepCheck& v) {
                        return StepCheck{std::max(u.dT, v.dT), (u.ok && v.ok) ? 1 : 0};
                    })
                : upd_chunk(0, n);
            if (!sc.ok) return coupled_newton::TrialStatus::rejected;
            trial_dT = sc.dT;

            bool ok = true;
            const ArrayView<double> trial_t[2]{output(ta), output(tb)};
            const ArrayView<double> trial_h[2]{output(ha), output(hb)};
            trial_dh = 0.;
            bool trial_cancelled = false;
            for (std::size_t ord = 0; ord < 2 && ok; ++ord) {
                const std::size_t s = side_order[ord];
                const auto& prev_sd = *sides[s];
                const auto& inp = prev_sd.input;
                const auto lanes = std::min(control.cpu_threads, n);
                std::vector<double> dh_lane(lanes, 0.);
                std::vector<unsigned char> lane_ok(lanes, 1);
                const double inv_h_scale = 1. / result.enthalpy_update_scale[s];
                const char* trial_tag = s == 0 ? "Newton trial A" : "Newton trial B";
                const bool local_eos_k = (inp.conductivity_source == ConductivitySource::local_eos);
                const bool eos_h_tp = (inp.energy == EnergyRelation::eos_h_TP);
                const double* t_ptr = trial_t[s].data;
                const double* t_star_ptr = prev_sd.temperature_star.data();
                const double* h_star_ptr = prev_sd.star.data();
                const double* p_ptr = inp.pressure.data;
                const double* eff_k_ptr = local_eos_k ? nullptr : inp.effective_conductivity.data;
                const double* eps_ptr = local_eos_k ? inp.epsilon.data : nullptr;
                double* h_out = trial_h[s].data;
                double* cp_out = tr_cp_[s].data();
                double* k_out = tr_k_[s].data();
                double* dh_out = tr_dh_[s].data();
                trial_cancelled = property_ranges(true, [&](std::size_t lane, std::size_t p_lo, std::size_t p_hi,
                                                            EnthalpyEOS& local, std::atomic<bool>& cancelled, auto& poll) {
                    // Keep lane accumulators in registers to eliminate cross-core false sharing.
                    double loc_dh = 0.;
                    bool loc_ok = true;
                    for (std::size_t p = p_lo; p < p_hi; ++p) {
                        if (lane == 0 && (p & 255U) == 0) poll();
                        if (cancelled.load(std::memory_order_relaxed)) break;
                        const double tp = t_ptr[p];
                        if (tp == t_star_ptr[p]) {
                            h_out[p] = h_star_ptr[p];
                            cp_out[p] = prev_sd.cp[p];
                            k_out[p] = prev_sd.k[p];
                            dh_out[p] = prev_sd.dh[p];
                            continue;
                        }
                        EnthalpyPTState actual{};
                        try { actual = eval_side_state_fast(s, tp, p_ptr[p], p, trial_tag, local, true); }
                        catch (const std::invalid_argument&) { loc_ok = false; break; }
                        catch (const std::domain_error&) { loc_ok = false; break; }
                        catch (const CoolProp::CoolPropBaseError&) { loc_ok = false; break; }
                        h_out[p] = actual.enthalpy;
                        cp_out[p] = actual.cp;
                        double kv = 0.;
                        if (!local_eos_k) {
                            kv = eff_k_ptr[p];
                        } else {
                            const double raw_k = eos_h_tp ? actual.conductivity
                                : local.conductivity(inp.fluid, tp, p_ptr[p]);
                            kv = eps_ptr[p] * raw_k;
                        }
                        const double dhv = kv / actual.cp;
                        if (!std::isfinite(kv) || !std::isfinite(dhv)) { loc_ok = false; break; }
                        k_out[p] = kv;
                        dh_out[p] = dhv;
                        const double step_dh = std::abs(actual.enthalpy - h_star_ptr[p]) * inv_h_scale;
                        if (step_dh > loc_dh) loc_dh = step_dh;
                    }
                    dh_lane[lane] = loc_dh;
                    lane_ok[lane] = loc_ok ? 1 : 0;
                });
                for (std::size_t lane = 0; lane < lanes; ++lane) {
                    trial_dh = std::max(trial_dh, dh_lane[lane]);
                    ok = ok && (lane_ok[lane] != 0);
                }
                if (trial_cancelled) { cancelled_out = true; return coupled_newton::TrialStatus::cancelled; }
            }
            if (!ok || !std::isfinite(trial_dh)) return coupled_newton::TrialStatus::rejected;

            const FluidEnergyView fev_a{view(ha), view(ta), a.hv, view(tr_k_[0]), a.mass_x, a.mass_y, a.mass_z, sa.hin};
            const FluidEnergyView fev_b{view(hb), view(tb), b.hv, view(tr_k_[1]), b.mass_x, b.mass_y, b.mass_z, sb.hin};
            try {
                TPMSHX_TIMER(audit_sou);
                cand_audit = thermal_energy_audit_sou(
                    grid, fev_a, fev_b, view(ts), k_ss, output(cra), output(crb), output(crs), &pool_);
            } catch (const std::domain_error&) {
                return coupled_newton::TrialStatus::rejected;
            }
            if (is_cancelled()) { cancelled_out = true; return coupled_newton::TrialStatus::cancelled; }

            auto sq_chunk = [&](std::size_t lo, std::size_t hi) {
                double s = 0.;
                for (std::size_t p = lo; p < hi; ++p)
                    s += cra[p] * cra[p] + crb[p] * crb[p] + crs[p] * crs[p];
                return s;
            };
            const double cand_res_sq = (pool_.thread_count() > 1 && n >= 16384)
                ? pool_.parallel_reduce(0, n, 8192, 0., sq_chunk, [](double u, double v) { return u + v; })
                : sq_chunk(0, n);
            cand_res_norm = std::sqrt(cand_res_sq);
            return std::isfinite(cand_res_norm)
                ? coupled_newton::TrialStatus::accepted
                : coupled_newton::TrialStatus::rejected;
        };

        auto commit_trial = [&]() {
            auto copy_accepted = [&](std::size_t lo, std::size_t hi) {
                std::copy_n(ta.data() + lo, hi - lo, sa.t.data + lo);
                std::copy_n(ha.data() + lo, hi - lo, sa.h.data + lo);
                std::copy_n(tb.data() + lo, hi - lo, sb.t.data + lo);
                std::copy_n(hb.data() + lo, hi - lo, sb.h.data + lo);
                std::copy_n(ts.data() + lo, hi - lo, state.solid.data + lo);
            };
            if (pool_.thread_count() > 1 && n >= 16384) pool_.parallel_for(0, n, 8192, copy_accepted);
            else copy_accepted(0, n);
            for (std::size_t s = 0; s < 2; ++s) {
                auto& to = *sides[s];
                to.cp.swap(tr_cp_[s]);
                to.k.swap(tr_k_[s]);
                to.dh.swap(tr_dh_[s]);
            }
            ra.swap(cra); rb.swap(crb); rs.swap(crs);
        };

        const int max_ls = (mode == 2) ? 14 : (mode == 3 ? 2 : 10);
        const auto ls_status = coupled_newton::backtrack_alpha(
            alpha0, 1. / 65536., max_ls, [&](int ls, double alpha) {
                double trial_dT = 0., trial_dh = 0., cand_res_norm = 0.;
                EnergyAudit cand_audit{};
                const auto eval_st = eval_alpha(alpha, trial_dT, trial_dh, cand_audit, cand_res_norm);
                if (eval_st != coupled_newton::TrialStatus::accepted) return eval_st;

                const bool gates_now = check_convergence(trial_dT, cand_audit);
                const bool improved = (mode == 3)
                    ? (cand_res_norm < 0.78 * cur_res_norm || gates_now)
                    : (cand_res_norm < cur_res_norm || gates_now);
                const bool watchdog_ok = (mode == 2 && ls == 2 && cand_res_norm <= 1.05 * cur_res_norm);
                if (improved || watchdog_ok) {
                    commit_trial();
                    result.temperature_update = trial_dT;
                    result.residual = trial_dh;
                    result.final_audit = cand_audit;
                    result.q_a = cand_audit.q_a;
                    result.q_b = cand_audit.q_b;
                    result.energy_imbalance = std::abs(cand_audit.net)
                        / std::max({std::abs(cand_audit.q_a), std::abs(cand_audit.q_b), 1e-30});
                    record_aa_anchor(sa, sb);
                    return coupled_newton::TrialStatus::accepted;
                }
                return coupled_newton::TrialStatus::rejected;
            });
        return ls_status == coupled_newton::TrialStatus::accepted
            || ls_status == coupled_newton::TrialStatus::cancelled;
    }

    void advance_temperature() {
        auto& sa=*side_a;auto& sb=*side_b;
        const std::array<Side*,2> sides{&sa,&sb};
        const auto iteration=result.iterations;
        if (control.cancel && control.cancel(control.context)) { result.final_audit.reset(); phase=EnthalpyPhase::cancelled;return; }
        for (auto* side : sides) {
            std::copy_n(side->h.data,n,side->star.begin());
            std::copy_n(side->t.data,n,side->temperature_star.begin());
        }
        std::copy_n(state.solid.data,n,old_solid.begin());
        result.iterations = iteration+1;

        if (!result.final_audit) {
            result.final_audit = thermal_energy_audit_sou(
                grid, sa.energy(), sb.energy(), view(state.solid), k_ss, output(ra), output(rb), output(rs), &pool_);
        }
        const auto cur_audit = *result.final_audit;
        const int dof = static_cast<int>(3 * n);
        Eigen::VectorXd rhs(dof);
        auto pack_rhs = [&](std::size_t lo, std::size_t hi) {
            for (std::size_t p = lo; p < hi; ++p) {
                rhs[static_cast<Eigen::Index>(3 * p + 0)] = ra[p];
                rhs[static_cast<Eigen::Index>(3 * p + 1)] = rb[p];
                rhs[static_cast<Eigen::Index>(3 * p + 2)] = rs[p];
            }
        };
        if (pool_.thread_count() > 1 && n >= 16384) pool_.parallel_for(0, n, 4096, pack_rhs);
        else pack_rhs(0, n);
        const double cur_res_norm = model_h_coupled::fast_norm(rhs, &pool_);
        if (!std::isfinite(cur_res_norm)) throw std::domain_error("nonfinite true-h residual norm");

        if (cur_res_norm == 0.) {
            result.temperature_update = 0.;
            result.residual = 0.;
            result.q_a = cur_audit.q_a;
            result.q_b = cur_audit.q_b;
            result.energy_imbalance = std::abs(cur_audit.net)
                / std::max({std::abs(cur_audit.q_a), std::abs(cur_audit.q_b), 1e-30});
            record_aa_anchor(sa, sb);
        } else {
            // Pure 3-stage Coupled Newton-GMRES globalization (no legacy Gauss-Seidel sweeps):
            // Stage 0: exact J_SOU adaptive GMRES
            // Stage 1: exact J_SOU tightened 1e-7 GMRES + refreshed preconditioner
            // Stage 2: M-matrix J_FOU defect-correction Newton on the same Block-GMG engine
            bool accepted = false;
            bool cancelled_in_newton = false;
            bool linear_failed = false;
            const bool want_fou_predictor = n >= 8192
                && (!factor_ || !factor_->second_order)
                && cur_audit.equation_ratio > (control.skip_final_heos_refresh ? 5e-4 : 2e-3);
            if (want_fou_predictor) {
                accepted = try_newton_step(3, rhs, cur_audit, cur_res_norm, cancelled_in_newton, linear_failed);
                if (cancelled_in_newton) {
                    result.final_audit.reset();
                    phase = EnthalpyPhase::cancelled;
                    return;
                }
                linear_failed = false;
            }
            for (int mode = 0; mode < 3 && !accepted; ++mode) {
                if (mode == 1 && linear_failed) continue;
                accepted = try_newton_step(mode, rhs, cur_audit, cur_res_norm, cancelled_in_newton, linear_failed);
                if (cancelled_in_newton) {
                    result.final_audit.reset();
                    phase = EnthalpyPhase::cancelled;
                    return;
                }
            }
            if (!accepted) {
                throw std::domain_error("unified coupled true-h Newton solver failed to find an admissible step");
            }
        }

        const auto& audit = *result.final_audit;
        if (check_convergence(*result.temperature_update, audit)) {
            if (using_pt_table_ && !control.skip_final_heos_refresh) {
                // Final exact-HEOS verification: refresh h, k, cp from exact CoolProp HEOS
                // and run one exact-HEOS Newton polish step if table error leaves noticeable
                // equation/energy residual (> 1e-7 / 1e-9).
                refresh_exact_heos();
                using_pt_table_ = false;
                const auto& ex = *result.final_audit;
                if (!check_convergence(*result.temperature_update, ex)) return;
                const bool need_polish = ex.equation_ratio > 1e-7 || result.energy_imbalance > 1e-9;
                if (need_polish && result.iterations < control.max_iterations) {
                    return;
                }
            }
            result.stop = EnthalpyStop::converged;
            retain_physical_audit(physical_audit, grid, sa, sb, ra, rb, rs);
            phase = EnthalpyPhase::completed;
            return;
        }
    }
    void finish_temperature() {
        if (using_pt_table_ && !control.skip_final_heos_refresh) {
            using_pt_table_ = false;
            refresh_exact_heos();
        }
        const auto& sa=*side_a;const auto& sb=*side_b;
        result.stop = EnthalpyStop::iteration_limit;
        retain_physical_audit(physical_audit,grid,sa,sb,ra,rb,rs);
        phase=EnthalpyPhase::completed;
    }
    void advance() {
        if(phase==EnthalpyPhase::failed)throw std::logic_error("failed energy run cannot advance");
        if(phase!=EnthalpyPhase::active)return;
        if(!boundary)throw std::logic_error("energy run is already advancing");
        boundary=false;
        try {
            advance_temperature();
            if(phase==EnthalpyPhase::active && result.iterations==control.max_iterations) {
                finish_temperature();
            }
            boundary=true;
        } catch(...) { phase=EnthalpyPhase::failed;throw; }
    }
    void validate_saved(const EnthalpyRunState& saved) {
        const auto& r=saved.result;
        if ((!saved.factor && (saved.coarse_factor || saved.factor_valid)) || (saved.factor && !r.iterations))
            throw std::invalid_argument("invalid saved HEOS factors");
        auto validate_factor = [&](const EnthalpyFactorState& anchor) {
            for (std::size_t s = 0; s < 2; ++s) {
                check(view(anchor.inputs[3 * s]), n);
                coefficient(view(anchor.inputs[3 * s + 1]), n, true);
                coefficient(view(anchor.inputs[3 * s + 2]), n, false);
            }
        };
        if (saved.factor) validate_factor(*saved.factor);
        if (saved.coarse_factor) validate_factor(*saved.coarse_factor);
        for(const auto& field:saved.fields)check(view(field),n);
        if(r.algorithm!=control.algorithm || r.reference_independent_update!=control.reference_independent_update
            || r.stop!=EnthalpyStop::cancelled
            || r.iterations>=control.max_iterations || r.last_clips.a || r.last_clips.b || r.total_clips.a || r.total_clips.b
            || !std::isfinite(r.residual) || r.residual<0.
            || r.picard_relaxation!=.6 || r.heos_polish
            || r.temperature_update.has_value()!=(r.iterations!=0)
            || r.final_audit.has_value()!=(r.iterations!=0))
            throw std::invalid_argument("invalid saved energy iteration");
        if(r.temperature_update && (!std::isfinite(*r.temperature_update) || *r.temperature_update<0.))
            throw std::invalid_argument("invalid saved energy temperature update");
        if(!std::isfinite(r.q_a) || !std::isfinite(r.q_b)
            || !std::isfinite(r.energy_imbalance) || r.energy_imbalance<0.)
            throw std::invalid_argument("invalid saved energy power");
        if(r.final_audit) {
            const auto& audit=*r.final_audit;
            if(!audit.fluid_equations_computed || !std::isfinite(audit.q_a)
                || !std::isfinite(audit.q_b) || !std::isfinite(audit.net)
                || !std::isfinite(audit.denominator) || audit.denominator<=0.)
                throw std::invalid_argument("invalid saved energy audit");
            for(double value:{audit.solid_abs_sum,audit.coupled_ratio})
                if(!std::isfinite(value) || value<0.)throw std::invalid_argument("invalid saved energy audit");
            for(double value:{audit.fluid_abs_sum[0],audit.fluid_abs_sum[1],
                    audit.fluid_cell_max[0],audit.fluid_cell_max[1],audit.equation_ratio})
                if(!std::isfinite(value) || value<0.)
                    throw std::invalid_argument("invalid saved energy equation audit");
        }
        for(std::size_t s=0;s<2;++s) {
            const auto& side=saved.sides[s];
            if(!std::isfinite(r.enthalpy_update_scale[s]) || r.enthalpy_update_scale[s]<1.
                || !std::isfinite(r.inlet_enthalpy[s]) || r.used_bicubic[s])
                throw std::invalid_argument("invalid saved energy side state");
            coefficient(view(side.transport[0]),n,true);
            coefficient(view(side.transport[1]),n,false);coefficient(view(side.transport[2]),n,false);
        }
        if(r.enthalpy_update_scale!=update_scale(r.inlet_enthalpy))
            throw std::invalid_argument("saved energy update scale differs from its inlet state");
        const auto& history=saved.acceleration;
        if(history.history_limit!=6 || history.condition_limit!=1e10
            || (r.iterations==0)!=history.x.empty())
            throw std::invalid_argument("invalid saved energy acceleration");
        detail::Anderson checked;checked.restore(history);
        if(!checked.x.empty() && static_cast<std::size_t>(checked.x.front().size())!=3*n)
            throw std::invalid_argument("saved energy acceleration extent differs");
    }
    EnthalpyRunState snapshot() const {
        if(phase!=EnthalpyPhase::active || !boundary)
            throw std::logic_error("energy run has no active save boundary");
        EnthalpyRunState saved;
        const ArrayView<double> fields[]{state.h_a,state.h_b,state.a,state.b,state.solid};
        for(std::size_t i=0;i<5;++i)saved.fields[i].assign(fields[i].data,fields[i].data+fields[i].size);
        const Side* sides[]{&*side_a,&*side_b};
        for(std::size_t s=0;s<2;++s) {
            auto& to=saved.sides[s];const auto& from=*sides[s];
            to.transport={from.cp,from.dh,from.k};
        }
        saved.result=result;saved.acceleration=aa.snapshot();
        saved.factor = factor_;
        saved.coarse_factor = coarse_factor_;
        saved.factor_valid = linear_.valid();
        saved.table_enabled = table_enabled();
        saved.exact_heos_locked = !using_pt_table_ && (pt_table_[0].valid() || pt_table_[1].valid());
        return saved;
    }
    EnthalpyResult take_result(std::array<std::vector<double>,2>* conductivity) {
        if(taken || (phase!=EnthalpyPhase::completed && phase!=EnthalpyPhase::cancelled))
            throw std::logic_error("energy result is not available");
        if(conductivity && phase==EnthalpyPhase::completed) {
            if (auto* capture = AdjointEosCapture::get(control)) {
                capture->cp = {std::move(side_a->cp), std::move(side_b->cp)};
                capture->exact_energy = !using_pt_table_;
            }
            *conductivity={std::move(side_a->k),std::move(side_b->k)};
        }
        taken=true;return std::move(result);
    }
};

EnthalpyRun::EnthalpyRun(const GridView& grid,const EnthalpySideView& a,const EnthalpySideView& b,
        ArrayView<const double> k_ss,EnthalpyStateView state,const EnthalpyControl& control,
        PhysicalHeatLedger* physical_audit)
    :impl_(std::make_unique<Impl>(grid,a,b,k_ss,state,control,physical_audit)) {}
EnthalpyRun::EnthalpyRun(const GridView& grid,const EnthalpySideView& a,const EnthalpySideView& b,
        ArrayView<const double> k_ss,EnthalpyStateView state,const EnthalpyControl& control,
        const EnthalpyRunState& saved,PhysicalHeatLedger* physical_audit)
    :impl_(std::make_unique<Impl>(grid,a,b,k_ss,state,control,physical_audit,saved)) {}
EnthalpyRun::~EnthalpyRun()=default;
EnthalpyPhase EnthalpyRun::advance() { impl_->advance();return impl_->phase; }
EnthalpyPhase EnthalpyRun::phase() const { return impl_->phase; }
EnthalpyRunState EnthalpyRun::snapshot() const { return impl_->snapshot(); }
EnthalpyResult EnthalpyRun::take_result(std::array<std::vector<double>,2>* conductivity) {
    return impl_->take_result(conductivity);
}

EnthalpyResult solve_enthalpy(const GridView& grid,const EnthalpySideView& a,
                             const EnthalpySideView& b,ArrayView<const double> k_ss,
                             EnthalpyStateView state,const EnthalpyControl& control,
                             PhysicalHeatLedger* physical_audit) {
    EnthalpyRun run(grid,a,b,k_ss,state,control,physical_audit);
    while(run.phase()==EnthalpyPhase::active)run.advance();
    return run.take_result();
}
}  // namespace tpmshx
