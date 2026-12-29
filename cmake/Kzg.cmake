# c-kzg uses the same blst as the evmone precompiles. Embed the upstream
# Ethereum settings so moving the executable cannot change the trusted setup.
source_tree(ckzg ethereum/c-kzg-4844 refs/tags/v2.1.8 28c9b2163c6154a0e25c7e6c30844cd75f06c971d612cdda6051b1cc19ec38a4)
set(settings_dir "${ckzg_SOURCE_DIR}/bindings/rust/src/ethereum_kzg_settings")
set(settings_file "${CMAKE_CURRENT_BINARY_DIR}/kzg_settings.hpp")
add_custom_command(OUTPUT "${settings_file}"
    COMMAND Python3::Interpreter "${PROJECT_SOURCE_DIR}/cmake/settings.py" "${settings_dir}" "${settings_file}"
    DEPENDS cmake/settings.py "${settings_dir}/g1_monomial_bytes.bin"
        "${settings_dir}/g1_lagrange_bytes.bin" "${settings_dir}/g2_monomial_bytes.bin"
    VERBATIM)
add_library(ckzg STATIC "${ckzg_SOURCE_DIR}/src/ckzg.c")
target_include_directories(ckzg SYSTEM PUBLIC "${ckzg_SOURCE_DIR}/src")
target_link_libraries(ckzg PUBLIC blst)
target_sources(execution PRIVATE src/blobs.cpp "${settings_file}")
target_include_directories(execution PRIVATE "${CMAKE_CURRENT_BINARY_DIR}")
target_link_libraries(execution PRIVATE ckzg)
