# chfast/ethash v1.1.0. Build the core library without upstream tests, global
# context, benchmarks or tooling. evmone already embeds its own Keccak-256.
source_tree(ethash chfast/ethash 83bd5ad51acf7d7fdba215347cc805d51a194d2b 9c2b342411d6c68983a6b1cae752cf4b65d105b582b9e3f277f5112c9b76c90f)
add_library(ethash_verifier STATIC
    src/ethash_verify.cpp
    ${ethash_SOURCE_DIR}/lib/ethash/ethash.cpp
    ${ethash_SOURCE_DIR}/lib/ethash/primes.c
    ${ethash_SOURCE_DIR}/lib/keccak/keccak.c)
target_include_directories(ethash_verifier PRIVATE ${ethash_SOURCE_DIR}/include)
target_compile_definitions(ethash_verifier PRIVATE
    ethash_keccak256=ethcpp_ethash_keccak256 ethash=ethcpp_ethash)
target_sources(execution PRIVATE src/pow.cpp)
target_link_libraries(execution PRIVATE ethash_verifier)

add_executable(pow-tests tests/pow.cpp)
target_include_directories(pow-tests PRIVATE src)
target_link_libraries(pow-tests PRIVATE execution)
add_dependencies(core-tests pow-tests)
add_test(NAME pow-seals COMMAND pow-tests)
set_tests_properties(pow-seals PROPERTIES LABELS integration)
