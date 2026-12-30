if(NOT DEFINED AVX2_EXE OR NOT DEFINED SCALAR_EXE)
    message(FATAL_ERROR "AVX2_EXE and SCALAR_EXE must be defined")
endif()

get_filename_component(work_dir "${AVX2_EXE}" DIRECTORY)
set(avx2_dump "${work_dir}/parity_avx2_solver_values.bin")
set(scalar_dump "${work_dir}/parity_scalar_solver_values.bin")

execute_process(
    COMMAND "${AVX2_EXE}" --dump-solver-values "${avx2_dump}"
    RESULT_VARIABLE avx2_rc
    OUTPUT_VARIABLE avx2_out
    ERROR_VARIABLE avx2_err
)
if(NOT avx2_rc EQUAL 0)
    file(REMOVE "${avx2_dump}" "${scalar_dump}")
    message(FATAL_ERROR "AVX2 parity binary failed (${avx2_rc}):\n${avx2_out}\n${avx2_err}")
endif()

execute_process(
    COMMAND "${SCALAR_EXE}" --dump-solver-values "${scalar_dump}"
    RESULT_VARIABLE scalar_rc
    OUTPUT_VARIABLE scalar_out
    ERROR_VARIABLE scalar_err
)
if(NOT scalar_rc EQUAL 0)
    file(REMOVE "${avx2_dump}" "${scalar_dump}")
    message(FATAL_ERROR "Scalar parity binary failed (${scalar_rc}):\n${scalar_out}\n${scalar_err}")
endif()

execute_process(
    COMMAND "${AVX2_EXE}" --compare-solver-values "${avx2_dump}" "${scalar_dump}"
    RESULT_VARIABLE cmp_rc
    OUTPUT_VARIABLE cmp_out
    ERROR_VARIABLE cmp_err
)
file(REMOVE "${avx2_dump}" "${scalar_dump}")
if(NOT cmp_rc EQUAL 0)
    message(FATAL_ERROR "Cross-executable solver step tolerance check failed (${cmp_rc}):\n${cmp_out}\n${cmp_err}")
endif()

string(REGEX MATCH "PARITY_DIGEST=([0-9a-f]+)" _ "${avx2_out}")
set(avx2_digest "${CMAKE_MATCH_1}")
string(REGEX MATCH "AVX2=([01])" _ "${avx2_out}")
set(avx2_flag "${CMAKE_MATCH_1}")

string(REGEX MATCH "PARITY_DIGEST=([0-9a-f]+)" _ "${scalar_out}")
set(scalar_digest "${CMAKE_MATCH_1}")
string(REGEX MATCH "AVX2=([01])" _ "${scalar_out}")
set(scalar_flag "${CMAKE_MATCH_1}")

if(NOT avx2_digest OR NOT scalar_digest)
    message(FATAL_ERROR "Missing PARITY_DIGEST output:\nAVX2: ${avx2_out}\nSCALAR: ${scalar_out}")
endif()
if(NOT scalar_flag STREQUAL "0")
    message(FATAL_ERROR "Expected scalar target to report AVX2=0, got ${scalar_flag}")
endif()
if(NOT avx2_digest STREQUAL scalar_digest)
    message(FATAL_ERROR
        "AVX2 vs TPMSHX_FORCE_SCALAR momentum parity digest mismatch: "
        "avx2=${avx2_digest} (AVX2=${avx2_flag}) vs scalar=${scalar_digest}")
endif()

string(STRIP "${cmp_out}" cmp_line)
if(avx2_flag STREQUAL "1")
    message(STATUS "PASS [MODE=AVX2_VS_SCALAR]: bit-exact momentum digest=${avx2_digest}; ${cmp_line}")
else()
    message(STATUS "PASS [MODE=DUAL_SCALAR_FALLBACK]: host lacks AVX2+FMA; momentum digest=${avx2_digest}; ${cmp_line}")
endif()
