#include "tpmshx/result_stage.hpp"
#include <cmath>
#include <cstddef>
#include <iostream>
#include <limits>
#include <stdexcept>

using namespace tpmshx::result;
using namespace tpmshx::result::stage;
namespace {
void require(bool condition, const char* message) {if (!condition) throw std::runtime_error(message);}
arithmetic::Tensor tensor(std::vector<std::size_t> shape, std::initializer_list<double> values) {
    arithmetic::Tensor out(std::move(shape));
    require(out.size() == values.size(), "fixture shape");
    std::size_t i = 0;
    for (auto value : values) out.values[i++] = value;
    return out;
}
arithmetic::Tensor zero(std::vector<std::size_t> shape) {
    return arithmetic::Tensor(std::move(shape));
}
ModelCertificate model(double q) {
    ModelCertificate out; out.passed = true; out.physical_boundary_complete = true;
    for (std::size_t side = 0; side < 2; ++side) {
        out.sides[side].physical_boundary_complete = true;
        const auto first = side ? q / 2 : q, last = side ? q : q / 2;
        out.sides[side].staggered_power = {tensor({3, 2}, {first, first, 0, 0, last, last}), zero({2, 3})};
    }
    return out;
}
EnergyEvidence ledger() {
    EnergyEvidence out; out.definition = "physical_heat_ledger_v1"; out.power_units = "W/m";
    out.physical_dimension = 2; out.physical_boundary_complete = true; out.prescribed_b_power = zero({});
    for (const auto& name : {"A", "B", "solid"}) {
        EnergyPhaseEvidence phase; phase.solved = true; phase.residual = zero({2, 2}); phase.source_integral = zero({});
        for (const auto& face : {"x-", "x+", "y-", "y+", "z-", "z+"}) {
            const auto shape = face[0] == 'z' ? std::vector<std::size_t>{2, 2} : std::vector<std::size_t>{2, 1};
            phase.advective_out.emplace(face, zero(shape)); phase.diffusive_out.emplace(face, zero(shape));
        }
        out.phases.emplace(name, std::move(phase));
    }
    return out;
}
ResultEvidence fixture() {
    ResultEvidence out; out.result_id = "native-stage"; out.dimension = 2; out.metadata_dimension = 2;
    out.thermal_mode = "model_h"; out.grid.widths[0] = tensor({2}, {.1, .1}); out.grid.widths[1] = tensor({2}, {.1, .1});
    out.fields.emplace("Ta", tensor({2, 2}, {350, 360, 300, 320}));
    out.fields.emplace("Tb", tensor({2, 2}, {300, 300, 300, 300}));
    out.fields.emplace("Ts", tensor({2, 2}, {325, 325, 325, 325}));
    out.fields.emplace("Ta_display", tensor({2, 2}, {1000, 1000, 1000, 1000}));
    for (std::size_t side = 0; side < 2; ++side) {
        out.fields.emplace(side ? "P_report_B" : "P_report_A", tensor({2, 2}, {100, 100, 20, 20}));
        out.thermal.mass[side] = {tensor({3, 2}, {1, 3, 1, 3, 1, 3}), zero({2, 3})};
        out.direction[side] = 0;
        out.inlet_geom_fraction[side] = tensor({2}, {.25, .75}); out.outlet_geom_fraction[side] = tensor({2}, {.3, .9});
        PressureEvidence p; p.outlet_geom_fraction = tensor({2}, {.3, .9}); out.pressure[side] = std::move(p);
    }
    out.thermal.model_h = model(10); out.thermal.energy = ledger();
    FineEvidence fine; fine.grid = out.grid; fine.fields = out.fields; fine.thermal.model_h = model(13); fine.thermal.energy = ledger();
    out.fine = std::move(fine);
    out.model_certificates.emplace("main", model(10)); out.model_certificates.emplace("fine", model(13));
    out.richardson_extrapolated = true; out.execution = "completed"; out.converged = true;
    out.convergence_gates.emplace("richardson_ok", true);
    out.execution_version = "full_execution_v1";
    out.executed_sides.emplace("A", ExecutionSide{std::string("air"), true}); out.executed_sides.emplace("B", ExecutionSide{std::string("air"), true});
    ApplicabilityEvidence applicability; applicability.inlet_recorded = true;
    RangeSample sample; sample.captured = true; sample.side = "A"; sample.quantity = "Re"; sample.source = {"nu", "air"};
    sample.bounds = {100, 200}; sample.size = 1; sample.minimum = 150; sample.maximum = 150;
    applicability.groups.emplace("inlet", std::vector<RangeSample>{sample}); applicability.groups.emplace("final", std::vector<RangeSample>{});
    out.applicability = std::move(applicability);
    return out;
}
void cpp_contract() {
    auto input = fixture();
    auto output = evaluate(input);
    require(output.metrics.size() == 34, "full 2D definitions");
    require(output.metrics.at("Q").value == 10, "main A duty");
    require(output.metrics.at("Q_B").value == -10, "signed B duty");
    require(output.metrics.at("Q_richardson_A").value == 14, "fine duty remains separate");
    require(output.metrics.at("dP_A").value == 160, "physical pressure faces");
    require(output.metrics.at("T_out_A").value == 315, "native outward weighting");
    require(output.metrics.at("mass_flow_A").value == 4, "native inflow");
    require(output.metrics.at("mass").status == "insufficient_data", "missing mass evidence");
    require(output.metrics.at("LMTD").status == "insufficient_data", "missing engineering evidence");
    require(output.metrics.at("f_D_A").status == "insufficient_data", "missing engineering evidence for friction");
    require(output.qualification.design_eligible == true, "recorded qualification gates");
    require(output.metrics.at("Q_A").spec.description.rfind("Signed A-side", 0) == 0, "metric definition text");
    // Analytical H30 verification: counter-flow and parallel-flow, Darcy = 4 * Fanning.
    {
        auto h30_in = fixture();
        tpmshx::EngineeringEvidence ev{};
        ev.dimension = 2;
        auto make_side = [](int dir, double tin, double tout, double rho, double mu, double k, double cp, double hv, double dh_max) {
            tpmshx::EngineeringSideEvidence s{};
            s.available = true; s.ref_properties_valid = true; s.max_enthalpy_valid = true;
            s.direction = dir; s.core_volume = 0.04; s.wetted_area = 20.0; s.flow_length = 0.2;
            s.hydraulic_diameter = 0.002; s.porosity = 0.4; s.hv_volume_mean = hv;
            s.inlet_temperature = tin; s.outlet_temperature = tout;
            s.inlet_pressure = 101325.0; s.outlet_pressure = 101165.0;
            s.ref_temperature = 0.5 * (tin + tout); s.ref_pressure = 101245.0;
            s.ref_rho = rho; s.ref_mu = mu; s.ref_k = k; s.ref_cp = cp; s.ref_pr = cp * mu / k;
            s.max_enthalpy_span = dh_max;
            return s;
        };
        // Fixture has T_out_A = 315, T_out_B = 300, Q = 10, dP_A = 160, m_dot_A = 4.
        // Set T_in_A = 350, T_in_B = 280 -> counter-flow dT1 = 350 - 300 = 50, dT2 = 315 - 280 = 35.
        ev.sides[0] = make_side(0, 350.0, 315.0, 1.0, 2e-5, 0.03, 1000.0, 50000.0, 70000.0);
        ev.sides[1] = make_side(1, 280.0, 300.0, 2.0, 4e-5, 0.06, 2000.0, 100000.0, 140000.0);
        h30_in.engineering = ev;
        const auto res = evaluate(h30_in);
        const auto near = [](double actual, double expected, double tol = 1e-12) {
            return std::abs(actual - expected) <= tol * std::max(1.0, std::abs(expected));
        };
        const double expected_lmtd = (50.0 - 35.0) / std::log(50.0 / 35.0);
        require(res.metrics.at("LMTD").status == "available" && near(*res.metrics.at("LMTD").value, expected_lmtd), "H30 counter-flow LMTD");
        require(res.metrics.at("LMTD").spec.definition_version == "engineering_h30_v1", "H30 version");
        require(res.metrics.at("UA").spec.unit == "W/(m K)" && near(*res.metrics.at("UA").value, 10.0 / expected_lmtd), "H30 UA 2D");
        require(near(*res.metrics.at("U").value, (10.0 / expected_lmtd) / 20.0), "H30 U");
        require(near(*res.metrics.at("effectiveness").value, 10.0 / (4.0 * 70000.0)), "H30 effectiveness");
        require(near(*res.metrics.at("NTU").value, (10.0 / expected_lmtd) / (4.0 * 70000.0 / 70.0)), "H30 NTU");
        require(near(*res.metrics.at("h_v_A").value, 50000.0), "H30 h_v_A");
        require(near(*res.metrics.at("h_A_A").value, 50000.0 * 0.04 / 20.0), "H30 h_A_A");
        require(near(*res.metrics.at("Nu_A").value, (100.0 * 0.002) / 0.03), "H30 Nu_A");
        const double u_ref_a = (4.0 * 0.2) / (1.0 * 0.4 * 0.04); // 50 m/s
        require(near(*res.metrics.at("Re_A").value, (1.0 * u_ref_a * 0.002) / 2e-5), "H30 Re_A");
        const double expected_fd = (160.0 * 0.002) / (0.5 * 1.0 * u_ref_a * u_ref_a * 0.2);
        require(near(*res.metrics.at("f_D_A").value, expected_fd), "H30 f_D_A");
        require(*res.metrics.at("f_F_A").value == 0.25 * (*res.metrics.at("f_D_A").value), "H30 f_D == 4*f_F exact");
        // Parallel-flow check (dir_A == dir_B = 0): dT1 = 350-280 = 70, dT2 = 315-300 = 15.
        h30_in.engineering->sides[1].direction = 0;
        const auto res_par = evaluate(h30_in);
        const double expected_par = (70.0 - 15.0) / std::log(70.0 / 15.0);
        require(near(*res_par.metrics.at("LMTD").value, expected_par), "H30 parallel-flow LMTD");
        // Temperature cross -> invalid LMTD, UA, U, NTU, but per-side h_v / f_D still available.
        h30_in.engineering->sides[1].direction = 1;
        h30_in.engineering->sides[1].inlet_temperature = 320.0; // dT2 = 315 - 320 = -5 < 0
        const auto res_cross = evaluate(h30_in);
        require(res_cross.metrics.at("LMTD").status == "invalid", "temperature cross rejects LMTD");
        require(res_cross.metrics.at("f_D_A").status == "available", "per-side f_D stays available on cross");
        // Missing ref properties -> insufficient_data for Nu/Re/f_D/f_F, h_v/h_A stay available.
        h30_in.engineering->sides[0].ref_properties_valid = false;
        const auto res_noref = evaluate(h30_in);
        require(res_noref.metrics.at("Nu_A").status == "insufficient_data", "missing ref props for Nu");
        require(res_noref.metrics.at("f_D_A").status == "insufficient_data", "missing ref props for f_D");
        require(res_noref.metrics.at("h_A_A").status == "available", "h_A independent of ref props");
        // P1-H01: missing exact max enthalpy span -> effectiveness and NTU unavailable, other metrics stay available.
        h30_in = fixture();
        h30_in.engineering = ev;
        h30_in.engineering->sides[0].max_enthalpy_valid = false;
        const auto res_nomaxh = evaluate(h30_in);
        require(res_nomaxh.metrics.at("effectiveness").status == "insufficient_data", "missing max enthalpy rejects effectiveness");
        require(res_nomaxh.metrics.at("NTU").status == "insufficient_data", "missing max enthalpy rejects NTU");
        require(res_nomaxh.metrics.at("LMTD").status == "available" && res_nomaxh.metrics.at("UA").status == "available", "LMTD/UA stay available without max enthalpy");
        // P1-H02: Q > Q_max (effectiveness > 1) -> invalid effectiveness and NTU, never clamped to 1.
        h30_in = fixture();
        h30_in.engineering = ev;
        h30_in.engineering->sides[0].max_enthalpy_span = 1.0; // Q_max_A = 4 * 1 = 4 < Q = 10 -> eps = 2.5
        const auto res_eps_over = evaluate(h30_in);
        require(res_eps_over.metrics.at("effectiveness").status == "invalid", "effectiveness > 1 marked invalid");
        require(res_eps_over.metrics.at("NTU").status == "invalid", "NTU marked invalid when Q > Q_max");
        // P2-D01: bad version, invalid direction, and non-bool flag markers rejected as invalid.
        h30_in = fixture();
        h30_in.engineering = ev;
        h30_in.engineering->version = "unknown_v99";
        require(evaluate(h30_in).metrics.at("LMTD").status == "invalid", "unknown H30 version rejected");
        h30_in = fixture();
        h30_in.engineering = ev;
        h30_in.engineering->sides[0].direction = -1;
        const auto res_baddir = evaluate(h30_in);
        require(res_baddir.metrics.at("LMTD").status == "invalid", "invalid direction rejects LMTD");
        require(res_baddir.metrics.at("UA").status == "invalid", "invalid direction rejects UA");
        require(res_baddir.metrics.at("f_D_A").status == "available", "invalid direction keeps f_D independent");
        h30_in = fixture();
        h30_in.engineering = ev;
        h30_in.engineering->sides[0].ref_properties_valid = false;
        h30_in.engineering->sides[0].ref_properties_flag_invalid = true;
        require(evaluate(h30_in).metrics.at("Nu_A").status == "invalid", "non-bool ref_properties_valid rejected");
        // P2-N02: cross-flow (dir_A=0, dir_B=3) uses counter-flow LMTD basis.
        h30_in = fixture();
        h30_in.engineering = ev;
        h30_in.engineering->sides[1].direction = 3;
        require(near(*evaluate(h30_in).metrics.at("LMTD").value, expected_lmtd), "cross-flow uses counter-flow LMTD basis");
    }
    input.executed_sides.at("A").fluid = "sco2";
    output = evaluate(input);
    require(!output.qualification.design_eligible, "sCO2 model scope stays unverified");
    require(output.qualification.optimization.passed == true, "recorded sCO2 numerical study scope");
    input.applicability.reset();
    require(!evaluate(input).qualification.optimization.passed, "missing range evidence stays unverified");
    require(evaluate_applicability(input).status == "unavailable", "historical missing range status");
    input.thermal.mass[0].clear();
    output = evaluate(input);
    require(output.metrics.at("mass_flow_A").status == "insufficient_data", "missing native faces");
    require(output.metrics.at("Q").value == 10, "duty does not borrow mass report");
    input = fixture();
    input.fields.at("Ta").values[0] = std::numeric_limits<double>::quiet_NaN();
    require(evaluate(input).qualification.convergence.passed == false, "raw nonfinite field rejects convergence");
    const auto unsupported = evaluate(input, MetricSpec{"Q", "W/m", "three_module_v1", ""});
    require(unsupported.metrics.at("Q").status == "unsupported", "metric version selection");
    const auto unknown = evaluate(input, MetricSpec{"unknown", "1", "v1", ""});
    require(unknown.metrics.at("unknown").reason == "unknown metric", "unknown metric status");
    input = fixture(); input.applicability->groups.at("inlet")[0].maximum = 221;
    require(evaluate_applicability(input).within_limits == false, "range policy retains existing margin");
}
}  // namespace

int main() {
    try {cpp_contract(); std::cout << "result stage contracts passed\n";}
    catch (const std::exception& error) {std::cerr << error.what() << '\n'; return 1;}
    return 0;
}
