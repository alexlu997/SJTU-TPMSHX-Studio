if(NOT DEFINED AVX2_EXE OR NOT DEFINED SCALAR_EXE)
    message(FATAL_ERROR "AVX2_EXE and SCALAR_EXE must be defined")
endif()

execute_process(
    COMMAND "${AVX2_EXE}"
    RESULT_VARIABLE avx2_rc
    OUTPUT_VARIABLE avx2_out
    ERROR_VARIABLE avx2_err
)
if(NOT avx2_rc EQUAL 0)
    message(FATAL_ERROR "AVX2 parity binary failed (${avx2_rc}):\n${avx2_out}\n${avx2_err}")
endif()

execute_process(
    COMMAND "${SCALAR_EXE}"
    RESULT_VARIABLE scalar_rc
    OUTPUT_VARIABLE scalar_out
    ERROR_VARIABLE scalar_err
)
if(NOT scalar_rc EQUAL 0)
    message(FATAL_ERROR "Scalar parity binary failed (${scalar_rc}):\n${scalar_out}\n${scalar_err}")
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
        "AVX2 vs TPMSHX_FORCE_SCALAR parity digest mismatch: "
        "avx2=${avx2_digest} (AVX2=${avx2_flag}) vs scalar=${scalar_digest}")
endif()

if(avx2_flag STREQUAL "1")
    message(STATUS "PASS: AVX2 and TPMSHX_FORCE_SCALAR bit-exact parity digest=${avx2_digest}")
else()
    message(STATUS "PASS: host lacks AVX2+FMA (scalar fallback active); parity digest=${avx2_digest}")
endif()
