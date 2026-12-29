# The fork-specific VM is optional. Existing builds keep the C++ evmone path.
find_program(CARGO cargo REQUIRED)
source_tree(ethrex lambdaClass/ethrex 4ee3793b10c305a519d10958c0822286b0fba4cd ddcc8b4674c7acd065b2264d571a4ce274a0f176897bac1601553a1766ddc1ce)
set(adapter "${CMAKE_CURRENT_BINARY_DIR}/bogota")
include("${CMAKE_CURRENT_LIST_DIR}/LevmOverrides.cmake")
prepare_levm("${ethrex_SOURCE_DIR}" "${adapter}/ethrex")
configure_file(bogota/Cargo.toml.in "${adapter}/Cargo.toml" @ONLY)
configure_file(bogota/Cargo.lock "${adapter}/Cargo.lock" COPYONLY)
foreach(name lib simulate trace)
    configure_file(bogota/src/${name}.rs "${adapter}/src/${name}.rs" COPYONLY)
endforeach()
set(library "${adapter}/target/release/libbogota_vm.a")
set(bogota_cargo "${CARGO}")
if(ETHCPP_SCCACHE)
    set(bogota_cargo "${CMAKE_COMMAND}" -E env "RUSTC_WRAPPER=${ETHCPP_SCCACHE_EXECUTABLE}" "${CARGO}")
endif()
add_custom_command(OUTPUT "${library}"
    COMMAND ${bogota_cargo} build --locked --release --manifest-path "${adapter}/Cargo.toml"
        --target-dir "${adapter}/target" --jobs 6
    DEPENDS "${adapter}/Cargo.toml" "${adapter}/Cargo.lock" "${adapter}/src/lib.rs"
            "${adapter}/src/trace.rs" "${adapter}/src/simulate.rs" ${levm_sources}
    VERBATIM)
add_custom_target(bogota_vm DEPENDS "${library}")
add_dependencies(execution bogota_vm)
target_sources(execution PRIVATE src/bogota.cpp)
target_compile_definitions(execution PUBLIC ETHCPP_BOGOTA=1)
target_link_libraries(execution PRIVATE "${library}" ${CMAKE_DL_LIBS})
if(APPLE)
    target_link_libraries(execution PRIVATE "-framework Security" "-framework CoreFoundation")
endif()
