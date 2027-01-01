# Run from the repository root: make -f engineering/native_build/Makefile
CXX = c++
CXXFLAGS = -std=c++17 -O2 -Wall -Wextra -Wpedantic -Werror -pthread
INCLUDES = -I native/include -I native/solver
THERMAL = native/solver/thermal
ENERGY_HEADERS = $(THERMAL)/energy_fv_rows.hpp native/include/tpmshx/conservative_energy.hpp native/include/tpmshx/enthalpy_sweeps.hpp native/include/tpmshx/finite_volume.hpp
BUILD_DIR = .cache/native
TPMSHX_EIGEN_INCLUDE ?= .cache/native-deps/src/Eigen-5.0.1
EIGEN_CPPFLAGS = -DEIGEN_MPL2_ONLY -isystem "$(TPMSHX_EIGEN_INCLUDE)"

all: $(BUILD_DIR)/libtpmshx_thermal.a

check-eigen:
	@test -f "$(TPMSHX_EIGEN_INCLUDE)/Eigen/SparseLU" || { printf '%s\n' "Missing Eigen/SparseLU in $(TPMSHX_EIGEN_INCLUDE); set TPMSHX_EIGEN_INCLUDE to the existing locked Eigen headers." >&2; exit 1; }

$(BUILD_DIR)/enthalpy_sweeps.o: $(THERMAL)/enthalpy_sweeps.cpp $(ENERGY_HEADERS) native/include/tpmshx/thread_pool.hpp
	mkdir -p $(BUILD_DIR)
	$(CXX) $(CXXFLAGS) $(INCLUDES) -c $< -o $@

$(BUILD_DIR)/temperature_driver.o: $(THERMAL)/temperature_driver.cpp $(THERMAL)/temperature_run_state.hpp $(THERMAL)/temperature_active_line.hpp native/solver/quick_design/quick_coupled_temperature.hpp $(THERMAL)/temperature_faces.hpp $(ENERGY_HEADERS) native/include/tpmshx/temperature_driver.hpp native/include/tpmshx/thermal_types.hpp | check-eigen
	mkdir -p $(BUILD_DIR)
	$(CXX) $(CXXFLAGS) $(EIGEN_CPPFLAGS) $(INCLUDES) -c $< -o $@

$(BUILD_DIR)/conservative_energy.o: $(THERMAL)/conservative_energy.cpp $(ENERGY_HEADERS) native/include/tpmshx/thread_pool.hpp
	mkdir -p $(BUILD_DIR)
	$(CXX) $(CXXFLAGS) $(INCLUDES) -c $< -o $@

$(BUILD_DIR)/libtpmshx_thermal.a: $(BUILD_DIR)/enthalpy_sweeps.o $(BUILD_DIR)/temperature_driver.o $(BUILD_DIR)/conservative_energy.o
	$(RM) $@
	$(AR) rcs $@ $^

$(BUILD_DIR)/conservative_energy_smoke: tests/cpp/conservative_energy_smoke.cpp $(BUILD_DIR)/libtpmshx_thermal.a $(THERMAL)/temperature_faces.hpp $(ENERGY_HEADERS) native/include/tpmshx/thread_pool.hpp
	$(CXX) $(CXXFLAGS) $(INCLUDES) $< $(BUILD_DIR)/libtpmshx_thermal.a -o $@

check: $(BUILD_DIR)/conservative_energy_smoke
	$(BUILD_DIR)/conservative_energy_smoke

.PHONY: all check check-eigen
