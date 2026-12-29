include(FetchContent)
# Fetch only source trees. The upstream evmone build also pulls in Hunter and a toolchain.
function(source_tree id repo ref sha)
    FetchContent_Declare(${id}
        URL "https://codeload.github.com/${repo}/tar.gz/${ref}"
        URL_HASH "SHA256=${sha}" SOURCE_SUBDIR no-cmake)
    FetchContent_MakeAvailable(${id})
    set(${id}_SOURCE_DIR "${${id}_SOURCE_DIR}" PARENT_SCOPE)
endfunction()
source_tree(evmone ipsilon/evmone be2bba83c76e1caabbdbfa239e2c5580e06be60a 10e005588f01a7f09d35c1d1045b81286f615bd31be2b6a8d80eee4de37c8c39)
source_tree(intx chfast/intx v0.16.1 951b8195c1b54e5d2cb23005c18011ef6de7ff40d397b69d5e0210999bfb2b6e)
source_tree(blst supranational/blst v0.3.17 c3fef37b566b67419703b2bbb648e15176276af9a880c22aa8f5f2e8cecc2e4d)
source_tree(json nlohmann/json v3.12.0 4b92eb0c06d10683f7447ce9406cb97cd4b453be18d7279320f7b2f025c10187)
source_tree(secp bitcoin-core/secp256k1 v0.8.0 eb52b0e9239dff7dc26be5f9623567141b8720ec47da29eb3c1e0a660d17c8bb)
source_tree(httplib yhirose/cpp-httplib v0.28.0 ccb32f9832c906d571f61794f453223dbb724ba738265551e3cd28ca325b529d)
source_tree(simdjson simdjson/simdjson v4.2.4 6f942d018561a6c30838651a386a17e6e4abbfc396afd0f62740dea1810dedea)

set(BUILD_SHARED_LIBS OFF)
set(SECP256K1_ENABLE_MODULE_RECOVERY ON)
foreach(feature BENCHMARK TESTS EXHAUSTIVE_TESTS EXAMPLES)
    set(SECP256K1_BUILD_${feature} OFF CACHE BOOL "" FORCE)
endforeach()
set(SECP256K1_ENABLE_MODULE_RECOVERY ON CACHE BOOL "" FORCE)
add_subdirectory("${secp_SOURCE_DIR}" secp EXCLUDE_FROM_ALL)

add_library(blst STATIC ${blst_SOURCE_DIR}/src/server.c ${blst_SOURCE_DIR}/build/assembly.S)
target_include_directories(blst PUBLIC ${blst_SOURCE_DIR}/bindings)
target_compile_options(blst PRIVATE -fno-builtin)
target_compile_definitions(blst PRIVATE __BLST_PORTABLE__)
set(evm "${evmone_SOURCE_DIR}")
file(GLOB vm_sources "${evm}/lib/evmone/*.cpp" "${evm}/lib/evmone_precompiles/*.cpp"
     "${evm}/lib/evmone_precompiles/pairing/bn254/*.cpp" "${evm}/test/state/*.cpp")
list(FILTER vm_sources EXCLUDE REGEX "/(cpu_check|precompiles_gmp).cpp$")
# The pinned host has no stateful precompile extension point. Generate one
# call-site adapter in the build tree. Never edit the dependency checkout.
set(host_path "${evm}/test/state/host.cpp")
file(READ "${host_path}" host_source)
set(dispatch "return call_precompile(m_rev, msg, m_vm_ctx.precompile_output);")
string(FIND "${host_source}" "${dispatch}" host_offset)
if(host_offset EQUAL -1)
    message(FATAL_ERROR "evmone precompile dispatch changed, review the Orbit adapter")
endif()
string(REPLACE "${dispatch}" [=[{
            if (code_address == 0x0000000000000000000000000000000000000001_address &&
                dynamic_cast<const eth::OrbitHashes*>(&m_block_hashes))
                return eth::orbit_recover(m_state, m_rev, msg, m_vm_ctx.precompile_output);
            return call_precompile(m_rev, msg, m_vm_ctx.precompile_output);
        }]=] host_source "${host_source}")
list(REMOVE_ITEM vm_sources "${host_path}")
list(APPEND vm_sources "${CMAKE_CURRENT_BINARY_DIR}/orbit_host.cpp")
file(GENERATE OUTPUT "${CMAKE_CURRENT_BINARY_DIR}/orbit_host.cpp"
    CONTENT "#include \"${PROJECT_SOURCE_DIR}/include/orbit_evm.hpp\"\n${host_source}")
set_source_files_properties("${CMAKE_CURRENT_BINARY_DIR}/orbit_host.cpp" PROPERTIES
    INCLUDE_DIRECTORIES "${evm}/test/state")
add_library(vm STATIC ${vm_sources} ${evm}/test/utils/rlp_encode.cpp)
target_include_directories(vm SYSTEM PUBLIC ${evm} ${evm}/include ${evm}/lib
    ${evm}/evmc/include ${intx_SOURCE_DIR}/include)
target_compile_definitions(vm PRIVATE PROJECT_VERSION="0.26.0" PUBLIC EVMONE_PRECOMPILES_LIBSECP256K1=1)
target_compile_options(vm PRIVATE -Wno-attributes -Wno-unknown-attributes -Wno-ignored-attributes)
target_link_libraries(vm PRIVATE blst secp256k1)
add_library(simd STATIC ${simdjson_SOURCE_DIR}/singleheader/simdjson.cpp)
target_include_directories(simd SYSTEM PUBLIC ${simdjson_SOURCE_DIR}/singleheader)

# Use evmone's recommended inlining limits for the baseline dispatch loop.
if(CMAKE_CXX_COMPILER_ID STREQUAL "GNU")
    set_source_files_properties("${evm}/lib/evmone/baseline_execution.cpp" PROPERTIES
        COMPILE_OPTIONS "--param=inline-unit-growth=100;--param=large-function-growth=200")
endif()
