#pragma once

#include <array>
#include <limits>
#include <string>

namespace tpmshx {

struct EngineeringSideEvidence {
    bool available = false;
    bool ref_properties_valid = false;
    bool ref_properties_flag_invalid = false;
    bool max_enthalpy_valid = false;
    bool max_enthalpy_flag_invalid = false;
    int direction = -1;
    double core_volume = 0.;
    double wetted_area = 0.;
    double flow_length = 0.;
    double hydraulic_diameter = 0.;
    double porosity = 0.;
    double hv_volume_mean = 0.;
    double inlet_temperature = 0.;
    double outlet_temperature = 0.;
    double inlet_pressure = 0.;
    double outlet_pressure = 0.;
    double ref_temperature = 0.;
    double ref_pressure = 0.;
    double ref_rho = std::numeric_limits<double>::quiet_NaN();
    double ref_mu = std::numeric_limits<double>::quiet_NaN();
    double ref_k = std::numeric_limits<double>::quiet_NaN();
    double ref_cp = std::numeric_limits<double>::quiet_NaN();
    double ref_pr = std::numeric_limits<double>::quiet_NaN();
    double max_enthalpy_span = std::numeric_limits<double>::quiet_NaN();
};

struct EngineeringEvidence {
    std::string version = "engineering_h30_v1";
    int dimension = 0;
    std::array<EngineeringSideEvidence, 2> sides{};
};

}  // namespace tpmshx
