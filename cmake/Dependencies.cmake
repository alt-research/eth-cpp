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
source_tree(httplib yhirose/cpp-httplib v0.73.0 edb729bc92a6df6ccc803fca25177a051cc3263397a8e234d12ca1520651da69)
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
# The pinned host has no stateful precompile extension point. Generate one
# call-site adapter in the build tree. Never edit the dependency checkout.
function(patch_evmone before after output original)
    string(FIND "${original}" "${before}" offset)
    if(offset EQUAL -1)
        message(FATAL_ERROR "evmone adapter no longer matches ${output} at ${before}")
    endif()
    string(REPLACE "${before}" "${after}" result "${original}")
    set(${output} "${result}" PARENT_SCOPE)
endfunction()
# Carry the creation flag alongside the final slot writes in a state diff.
# Relative includes in evmone's state sources must see the same Entry layout
# as the execution library. Stage only that small module in the build tree.
set(host_tree "${CMAKE_CURRENT_BINARY_DIR}/host")
set(state_dir "${host_tree}/test/state")
file(GLOB state_files "${evm}/test/state/*.hpp" "${evm}/test/state/*.cpp")
foreach(path IN LISTS state_files)
    get_filename_component(name "${path}" NAME)
    if(name STREQUAL "state_diff.hpp" OR name STREQUAL "account.hpp" OR
       name STREQUAL "state.hpp" OR name STREQUAL "state_view.hpp")
        file(READ "${path}" header)
        if(name STREQUAL "state_diff.hpp")
            patch_evmone(">> modified_storage;" ">> modified_storage;
        bool reset_storage = false;"
                header "${header}")
        elseif(name STREQUAL "account.hpp")
            patch_evmone("bool loaded = false;
};"
                "bool loaded = false;
    bool written = false;
};" header "${header}")
        elseif(name STREQUAL "state_view.hpp")
            # Stateless providers can omit code generated earlier in execution.
            # The default view needs no such record (e.g. RPC simulations).
            patch_evmone("virtual ~StateView() = default;"
                "virtual ~StateView() = default;
    virtual void remember_code(const Hash&, evmc::bytes_view) const noexcept {}"
                header "${header}")
        else()
            patch_evmone("explicit State(const StateView& state_view)"
                "void remember_code(const Hash& hash, evmc::bytes_view code) const noexcept
    {
        m_initial.remember_code(hash, code);
    }

    explicit State(const StateView& state_view)" header "${header}")
            patch_evmone("bool prev_loaded;" "bool prev_written;
        bool prev_loaded;"
                header "${header}")
        endif()
        file(GENERATE OUTPUT "${state_dir}/${name}" CONTENT "${header}")
    else()
        configure_file("${path}" "${state_dir}/${name}" COPYONLY)
    endif()
endforeach()
configure_file("${evm}/test/utils/rlp.hpp" "${host_tree}/test/utils/rlp.hpp" COPYONLY)
file(GLOB vm_sources "${evm}/lib/evmone/*.cpp" "${evm}/lib/evmone_precompiles/*.cpp"
     "${evm}/lib/evmone_precompiles/pairing/bn254/*.cpp" "${state_dir}/*.cpp")
list(FILTER vm_sources EXCLUDE REGEX "/(cpu_check|precompiles_gmp).cpp$")
set(host_path "${state_dir}/host.cpp")
file(READ "${host_path}" host_source)
# EELS account_deployable checks nonce and code. A successful CREATE
# replaces old storage, but a reverted creation leaves the old trie intact.
patch_evmone("if (acc.has_initial_storage)
        return true;" "" host_source "${host_source}")
patch_evmone("storage_slot.current = value;" "storage_slot.written = true;
    storage_slot.current = value;"
    host_source "${host_source}")
set(dispatch "return call_precompile(m_rev, msg, m_vm_ctx.precompile_output);")
string(FIND "${host_source}" "${dispatch}" host_offset)
if(host_offset EQUAL -1)
    message(FATAL_ERROR "evmone precompile dispatch changed, review the Orbit adapter")
endif()
patch_evmone("if ((msg.flags & EVMC_DELEGATED) == 0 && is_precompile(m_rev, code_address))"
    "const auto target = eth::precompile_target(m_block_hashes,code_address);\n    if ((msg.flags & EVMC_DELEGATED) == 0 && is_precompile(m_rev, target))"
    host_source "${host_source}")
# EIP-8141 protocol verifiers are claim-only. A direct call halts even
# if the address has code. Delegating to one executes an empty call.
patch_evmone("const auto target = eth::precompile_target(m_block_hashes,code_address);"
    [=[if ((code_address == 0x81a1_address || code_address == 0x81a3_address) &&
        dynamic_cast<const eth::OrbitHashes*>(&m_block_hashes)) {
        if (msg.flags & EVMC_DELEGATED) {
            m_state.get(code_address);
            return evmc::Result{EVMC_SUCCESS, msg.gas, 0, {.left = msg.state_gas}};
        }
        return evmc::Result{EVMC_FAILURE, {.left = msg.state_gas}};
    }
    const auto target = eth::precompile_target(m_block_hashes,code_address);]=]
    host_source "${host_source}")
patch_evmone("m_state.journal_transient_storage_change(slot);"
    [=[if (auto frames = eth::Vouches::context())
        frames->transient.push_back(slot.bytes);
    m_state.journal_transient_storage_change(slot);]=] host_source "${host_source}")
# In simulation the fork's original precompile addresses still start warm.
# A free call observes the overridden BASEFEE without charging the sender.
patch_evmone(".block_base_fee = uint256be{m_block.base_fee}"
    ".block_base_fee = uint256be{eth::simulation_map && eth::simulation_map->fee_context == &m_block_hashes ? eth::simulation_map->base_fee : m_block.base_fee}"
    host_source "${host_source}")
patch_evmone("${dispatch}" [=[{
            if (target == 0x0000000000000000000000000000000000000001_address &&
                dynamic_cast<const eth::OrbitHashes*>(&m_block_hashes)) {
                auto recovery = msg;
                recovery.code_address = to_evmc_address(target);
                return eth::orbit_recover(m_state, m_rev, recovery, m_vm_ctx.precompile_output);
            }
            if (target != code_address) {
                auto relocated=msg;
                relocated.code_address=to_evmc_address(target);
                return call_precompile(m_rev, relocated, m_vm_ctx.precompile_output);
            }
            return call_precompile(m_rev, msg, m_vm_ctx.precompile_output);
        }]=] host_source "${host_source}")
# EIP-4758 extends the EIP-6780 transfer-only branch to freshly created
# accounts as well. Keep Amsterdam destruction semantics outside Bogota.
set(destruct "if (m_rev >= Revision::CANCUN && !acc.just_created)")
string(FIND "${host_source}" "${destruct}" destruct_offset)
if(destruct_offset EQUAL -1)
    message(FATAL_ERROR "evmone SELFDESTRUCT changed, review the SENDALL adapter")
endif()
patch_evmone("${destruct}" [=[if (m_rev >= Revision::CANCUN &&
        (!acc.just_created || dynamic_cast<const eth::OrbitHashes*>(&m_block_hashes)))]=]
    host_source "${host_source}")
# A delegated precompile is empty even if bytecode is present at that address.
# Read the account before returning, to retain the EIP-7928 access.
patch_evmone("if (code.empty())  // Skip trivial execution."
    "if (code.empty() || ((msg.flags & EVMC_DELEGATED) && is_precompile(m_rev, target)))"
    host_source "${host_source}")
patch_evmone("const auto state_checkpoint = m_state.checkpoint();"
    "const auto vouch_checkpoint = eth::Vouches::checkpoint();\n    const auto state_checkpoint = m_state.checkpoint();"
    host_source "${host_source}")
patch_evmone("m_state.rollback(state_checkpoint);"
    "m_state.rollback(state_checkpoint);\n        eth::Vouches::rollback(vouch_checkpoint);"
    host_source "${host_source}")
# SELFDESTRUCT and final code deposit are terminal operations. A state-gas
# shortage in a frame cannot consume execution gas. Fail the call before
# committing any writes, including when it is nested.
patch_evmone("auto result = execute_message(msg);"
    [=[auto result = execute_message(msg);
    if (result.state_gas.spilled != 0 && eth::Vouches::context())
        result = evmc::Result{EVMC_OUT_OF_GAS, {.left = msg.state_gas}};]=]
    host_source "${host_source}")
# EIP-7851 deposits a delegation indicator instead of the initcode output.
patch_evmone("const bytes_view code{result.output_data, result.output_size};"
    [=[const auto indicator = eth::Vouches::deposit(msg.recipient);
    if (!indicator.empty() && result.output_size != 0)
        return evmc::Result{EVMC_CONTRACT_VALIDATION_FAILURE, {.left = msg.state_gas}};
    const bytes_view code = indicator.empty() ?
        bytes_view{result.output_data, result.output_size} : bytes_view{indicator};]=]
    host_source "${host_source}")
patch_evmone("m_rev >= Revision::LONDON && code.starts_with(0xEF)"
    "m_rev >= Revision::LONDON && indicator.empty() && code.starts_with(0xEF)"
    host_source "${host_source}")
# CREATE and CREATE2 share this deposit path. Only after initcode, validation
# and deposit charges succeed can the bytes satisfy another account's hash.
patch_evmone("new_acc.code_changed = true;"
    "new_acc.code_changed = true;
        m_state.remember_code(new_acc.code_hash, new_acc.code);"
    host_source "${host_source}")
set(delegation_path "${evm}/lib/evmone/delegation.cpp")
file(READ "${delegation_path}" delegation_source)
patch_evmone("if (!is_code_delegated(code_prefix))"
    [=[if (eth::Vouches::active && (addr == evmc::address{0x81a1} || addr == evmc::address{0x81a3}))
        return {};
    if (!is_code_delegated(code_prefix))]=] delegation_source "${delegation_source}")
patch_evmone("if (!is_code_delegated(code_prefix))" [=[if (!is_code_delegated(code_prefix) &&
        !(eth::Vouches::active && size == 23 && code_prefix[0] == 0xef &&
          code_prefix[1] == 1 && code_prefix[2] == 1))]=] delegation_source "${delegation_source}")
list(REMOVE_ITEM vm_sources "${delegation_path}")
set(delegation_path "${CMAKE_CURRENT_BINARY_DIR}/orbit_delegation.cpp")
list(APPEND vm_sources "${delegation_path}")
file(GENERATE OUTPUT "${delegation_path}" CONTENT "#include \"${PROJECT_SOURCE_DIR}/include/orbit_vouch.hpp\"\n${delegation_source}")
set_source_files_properties("${delegation_path}" PROPERTIES INCLUDE_DIRECTORIES "${evm}/lib/evmone")
# A frame has an explicit state budget. SSTORE refills are returned to the
# frame owning the original charge, even if it has already finished.
foreach(unit instructions_storage instructions_calls)
    set(unit_path "${evm}/lib/evmone/${unit}.cpp")
    file(READ "${unit_path}" unit_source)
    if(unit STREQUAL "instructions_storage")
        patch_evmone("if (status == EVMC_STORAGE_ADDED_DELETED)"
            [=[if (auto frames = eth::Vouches::context()) {
            if ((status == EVMC_STORAGE_ADDED || status == EVMC_STORAGE_ADDED_DELETED) &&
                !frames->storage(state.msg->recipient, key, status == EVMC_STORAGE_ADDED,
                                 state.state_gas.left))
                return {EVMC_OUT_OF_GAS, gas_left};
        }
        else if (status == EVMC_STORAGE_ADDED_DELETED)]=] unit_source "${unit_source}")
    else()
        patch_evmone("if (!state.state_gas.charge(gas_left, NEW_ACCOUNT_STATE_GAS))"
            [=[if ((eth::Vouches::context() && state.state_gas.left < NEW_ACCOUNT_STATE_GAS) ||
                    !state.state_gas.charge(gas_left, NEW_ACCOUNT_STATE_GAS))]=]
            unit_source "${unit_source}")
    endif()
    list(REMOVE_ITEM vm_sources "${unit_path}")
    set(unit_path "${CMAKE_CURRENT_BINARY_DIR}/orbit_${unit}.cpp")
    list(APPEND vm_sources "${unit_path}")
    file(GENERATE OUTPUT "${unit_path}"
        CONTENT "#include \"${PROJECT_SOURCE_DIR}/include/orbit_vouch.hpp\"\n${unit_source}")
    set_source_files_properties("${unit_path}" PROPERTIES INCLUDE_DIRECTORIES "${evm}/lib/evmone")
endforeach()
# Hook only the undefined opcode slow paths of both baseline dispatchers.
set(dispatch_path "${evm}/lib/evmone/baseline_execution.cpp")
file(READ "${dispatch_path}" dispatch_source)
patch_evmone("default:\n            state.status = EVMC_UNDEFINED_INSTRUCTION;"
    "default:\n            if (eth::Vouches::step(position, stack_bottom, gas, state)) break;"
    dispatch_source "${dispatch_source}")
patch_evmone("TARGET_OP_UNDEFINED:\n    state.status = EVMC_UNDEFINED_INSTRUCTION;"
    "TARGET_OP_UNDEFINED:\n    if (eth::Vouches::step(position, stack_bottom, gas, state)) goto* cgoto_table[*position.code_it];"
    dispatch_source "${dispatch_source}")
# Proof contracts and pool validation use the restricted switch loop. Ordinary
# executions retain the original branch-free per-opcode dispatcher.
patch_evmone("template <bool TracingEnabled>\nint64_t dispatch("
    "template <bool TracingEnabled, bool Restricted = false>\nint64_t dispatch("
    dispatch_source "${dispatch_source}")
patch_evmone("const auto op = *position.code_it;"
    [=[const auto op = *position.code_it;
        if constexpr (Restricted) {
            if (!eth::Vouches::context()->admitted(position.code_it, position.stack_end, stack_bottom)) {
                state.status = EVMC_UNDEFINED_INSTRUCTION;
                return gas;
            }
        }]=] dispatch_source "${dispatch_source}")
patch_evmone("if (INTX_UNLIKELY(tracer != nullptr))\n    {"
    [=[// The fixed EIP-7997 runtime needs CREATE2. Restrict its child initcode.
    if (const auto frames = eth::Vouches::context(); frames &&
        (frames->pure || (frames->validating && (!frames->deploying || state.msg->depth != 0))))
    {
        if (INTX_UNLIKELY(tracer != nullptr))
        {
            tracer->notify_execution_start(state.rev, *state.msg, code);
            gas = dispatch<true, true>(cost_table, state, gas, code_begin, tracer);
        }
        else
            gas = dispatch<false, true>(cost_table, state, gas, code_begin);
    }
    else if (INTX_UNLIKELY(tracer != nullptr))
    {]=] dispatch_source "${dispatch_source}")
# Our RPC tracer also reports the implicit STOP reached after running
# off the end of bytecode. Do not send it to evmone's own built-in tracers.
patch_evmone("if (offset < state.code.size())  // Skip STOP from code padding."
    "if (offset < state.code.size() || eth::trace_implicit_stop)"
    dispatch_source "${dispatch_source}")
# EVMC tracer callbacks are noexcept. Stop only the traced interpreter
# instance, then rethrow the saved RPC error after leaving the VM.
patch_evmone("offset, position.stack_end - 1, stack_height, gas, state);"
    [=[offset, position.stack_end - 1, stack_height, gas, state);
                if (INTX_UNLIKELY(eth::trace_interrupted))
                {
                    state.status = EVMC_FAILURE;
                    return gas;
                }]=] dispatch_source "${dispatch_source}")
list(REMOVE_ITEM vm_sources "${dispatch_path}")
set(dispatch_path "${CMAKE_CURRENT_BINARY_DIR}/orbit_dispatch.cpp")
list(APPEND vm_sources "${dispatch_path}")
file(GENERATE OUTPUT "${dispatch_path}"
    CONTENT "namespace eth { extern thread_local bool trace_implicit_stop, trace_interrupted; }\n#include \"${PROJECT_SOURCE_DIR}/include/orbit_vouch.hpp\"\n${dispatch_source}")
set_source_files_properties("${dispatch_path}" PROPERTIES INCLUDE_DIRECTORIES "${evm}/lib/evmone")
list(REMOVE_ITEM vm_sources "${host_path}")
list(APPEND vm_sources "${CMAKE_CURRENT_BINARY_DIR}/orbit_host.cpp")
file(GENERATE OUTPUT "${CMAKE_CURRENT_BINARY_DIR}/orbit_host.cpp"
    CONTENT "#include \"${PROJECT_SOURCE_DIR}/include/orbit_evm.hpp\"\n${host_source}")
set_source_files_properties("${CMAKE_CURRENT_BINARY_DIR}/orbit_host.cpp" PROPERTIES
    INCLUDE_DIRECTORIES "${state_dir}")
# Post-Prague account delegation and system-call behavior from the frozen
# Hegota vectors. Keep these patches isolated from the fetched sources.
function(adapt_state unit before after)
    set(path "${state_dir}/${unit}.cpp")
    file(READ "${path}" original)
    string(FIND "${original}" "${before}" offset)
    if(offset EQUAL -1)
        message(FATAL_ERROR "evmone ${unit} adapter no longer matches")
    endif()
    string(REPLACE "${before}" "${after}" adapted "${original}")
    if(unit STREQUAL "state")
        # Record only designations actually installed after EIP-7702 checks.
        # Another account may need the same bytes before this tx is finalized.
        patch_evmone("authority.code_hash = keccak256(designation);"
            "authority.code_hash = keccak256(designation);
                state.remember_code(authority.code_hash, designation);" adapted "${adapted}")
        # EIP-7702 credits the transaction before the first opcode, including
        # when the designation stays unchanged. Observe the accepted amount
        # before host.call without changing authorization or settlement.
        patch_evmone("Host& host, Revision rev, const Transaction& tx, evmc_message msg)"
            "Host& host, Revision rev, const Transaction& tx, evmc_message msg, Tracer* tracer)"
            adapted "${adapted}")
        patch_evmone("process_top_level(state, host, rev, tx, message)"
            "process_top_level(state, host, rev, tx, message, vm.get_tracer())"
            adapted "${adapted}")
        patch_evmone("msg.state_gas = state_gas.left;"
            [=[if (tracer && rev >= Revision::PRAGUE && rev < Revision::AMSTERDAM)
    {
        if (auto* observer = dynamic_cast<eth::RefundTracer*>(tracer))
            observer->authorization_refund = *delegation_refund;
    }
    msg.state_gas = state_gas.left;]=]
            adapted "${adapted}")
        # Charge SSTORE against a fresh slot even when the address was
        # pre-funded and had storage. The create journal rolls back the flag.
        patch_evmone("slot.original = m_initial.get_storage(addr, key);"
            "slot.original = acc.just_created ? Bytes32{} : m_initial.get_storage(addr, key);"
            adapted "${adapted}")
        patch_evmone("auto& a = diff.modified_accounts.emplace_back(addr, m.nonce, m.balance);"
            "auto& a = diff.modified_accounts.emplace_back(addr, m.nonce, m.balance);
        a.reset_storage = m.just_created && m.has_initial_storage;"
            adapted "${adapted}")
        patch_evmone("diff.modified_accounts.emplace_back(StateDiff::Entry{addr, 0, m.balance});"
            "diff.modified_accounts.emplace_back(StateDiff::Entry{addr, 0, m.balance}).reset_storage = m.has_initial_storage;"
            adapted "${adapted}")
        # Only committed writes count. A fresh slot written back to zero
        # can still differ from its value at the beginning of this index.
        patch_evmone("slot.access_status, slot.loaded}" "slot.access_status, slot.written, slot.loaded}"
            adapted "${adapted}")
        patch_evmone("e.slot->access_status = e.prev_access_status;"
            "e.slot->written = e.prev_written;
                    e.slot->access_status = e.prev_access_status;"
            adapted "${adapted}")
        patch_evmone("if (v.current != v.original)"
            "if (v.current != v.original || (a.reset_storage && v.written))"
            adapted "${adapted}")
        # Only eth_simulateV1 can opt in to Besu's explicit authority field.
        patch_evmone("const auto authority_addr = recover_authority(auth);"
            "const auto authority_addr = eth::simulation_authority(auth);"
            adapted "${adapted}")
        # Only relaxed eth_simulateV1 calls can use the whole RPC allowance
        # for execution. Generate a sibling without editing the block validator.
        # Pin the exact function after the Prague delegation adjustment.
        string(FIND "${adapted}" "std::variant<TransactionProperties, std::error_code> validate_transaction(" begin)
        string(FIND "${adapted}" "StateDiff finalize(" end)
        if(begin LESS 0 OR end LESS_EQUAL begin)
            message(FATAL_ERROR "evmone transaction validation boundaries changed")
        endif()
        math(EXPR length "${end}-${begin}")
        string(SUBSTRING "${adapted}" ${begin} ${length} relaxed)
        string(SHA256 validation_hash "${relaxed}")
        if(NOT validation_hash STREQUAL "5fdeb1f7570bf3d7197a5ebe874ee117b19dae0b32dcd503ea3ebb44044686fa")
            message(FATAL_ERROR "evmone validator changed, review relaxed simulation gas checks")
        endif()
        patch_evmone("validate_transaction(" "validate_relaxed_call(" relaxed "${relaxed}")
        patch_evmone([=[    if (rev == Revision::OSAKA && tx.gas_limit > MAX_TX_GAS_LIMIT)
        return make_error_code(GAS_LIMIT_EXCEEDS_MAXIMUM);

]=] "" relaxed "${relaxed}")
        patch_evmone("std::min(tx.gas_limit, int64_t{MAX_TX_GAS_LIMIT}) > block_gas_left"
            "tx.gas_limit > block_gas_left" relaxed "${relaxed}")
        patch_evmone([=[    // The transaction state-gas limit is all above the cap constant (EIP-8037).
    const auto state_gas_limit =
        rev >= Revision::AMSTERDAM ? std::max(tx.gas_limit - MAX_TX_GAS_LIMIT, int64_t{0}) : 0;]=]
            "    constexpr int64_t state_gas_limit = 0;" relaxed "${relaxed}")
        patch_evmone("StateDiff finalize(" "${relaxed}StateDiff finalize(" adapted "${adapted}")
        # Peak consumption differs from both billed gas and block gas when
        # the floor and the storage gas dimension interact.
        patch_evmone("const auto refund_limit ="
            "if (eth::simulation_map && (eth::simulation_map == &block_hashes || eth::simulation_map->fee_context == &block_hashes)) eth::simulation_map->peak = std::max(gas_used_b4_refund, tx_props.min_gas_cost);\n    const auto refund_limit ="
            adapted "${adapted}")
        string(PREPEND adapted "#include \"${PROJECT_SOURCE_DIR}/include/orbit_evm.hpp\"\n")
        # A pre-Prague EF0100 prefix is ordinary (invalid) code, including at
        # the top level of a simulated or historical transaction.
        patch_evmone("const auto delegate = get_delegate_address(host, msg.recipient);"
            "if (rev < Revision::PRAGUE) return true;
        const auto delegate = get_delegate_address(host, msg.recipient);"
            adapted "${adapted}")
    elseif(unit STREQUAL "system_contracts")
        # Choose the actual recipient before loading code or touching storage.
        # Keep evmone's call order, failure handling, delegation and combined diff.
        patch_evmone("system_call_block_end(const StateView&"
            "system_call_block_end(const RequestContracts& contracts, const StateView&"
            adapted "${adapted}")
        patch_evmone("for (const auto& [since, addr, request_type] : REQUESTS_SYSTEM_CONTRACTS)"
            [=[auto queues = REQUESTS_SYSTEM_CONTRACTS;
    static_assert(REQUESTS_SYSTEM_CONTRACTS[0].request_type == Requests::Type::withdrawal);
    static_assert(REQUESTS_SYSTEM_CONTRACTS[1].request_type == Requests::Type::consolidation);
    queues[0].addr = contracts.withdrawal;
    queues[1].addr = contracts.consolidation;
    for (const auto& [since, addr, request_type] : queues)]=]
            adapted "${adapted}")
    elseif(unit STREQUAL "requests")
        patch_evmone("collect_deposit_requests(std::span"
            "collect_deposit_requests(const RequestContracts& contracts, std::span"
            adapted "${adapted}")
    endif()
    if(unit STREQUAL "requests" OR unit STREQUAL "system_contracts")
        string(PREPEND adapted "#include \"${PROJECT_SOURCE_DIR}/include/request_contracts.hpp\"\n")
    endif()
    set(output "${CMAKE_CURRENT_BINARY_DIR}/adapted_${unit}.cpp")
    file(GENERATE OUTPUT "${output}" CONTENT "#include <evmone/delegation.hpp>\n${adapted}")
    set_source_files_properties("${output}" PROPERTIES INCLUDE_DIRECTORIES "${state_dir}")
    list(REMOVE_ITEM vm_sources "${path}")
    list(APPEND vm_sources "${output}")
    set(vm_sources "${vm_sources}" PARENT_SCOPE)
endfunction()
# Multiple system calls can write the same slot at the same BAL index.
# Keep the last value and omit writes which ended where the phase started.
adapt_state(bal [=[            assert(writes.empty() || writes.back().index < index);
            writes.push_back({index, intx::be::load<uint256>(value)});]=]
    [=[            if (entry.reset_storage || (!writes.empty() && writes.back().index == index))
            {
                const auto initial = pre_block_state.get_storage(entry.addr, slot);
                record(writes, index, intx::be::load<uint256>(value), intx::be::load<uint256>(initial));
                if (writes.empty())
                {
                    ad.storage_writes.erase(slot);
                    ad.storage_reads.push_back(slot);
                }
            }
            else
            {
                assert(writes.empty() || writes.back().index < index);
                writes.push_back({index, intx::be::load<uint256>(value)});
            }]=])
adapt_state(state "!is_code_delegated(state_view.get_account_code(tx.sender))"
    "(rev < Revision::PRAGUE || !is_code_delegated(state_view.get_account_code(tx.sender)))")
adapt_state(requests "log.addr != DEPOSIT_CONTRACT_ADDRESS" "log.addr != contracts.deposit")
adapt_state(system_contracts [=[    return evmone::execute(vm, vm_ctx, host, rev, msg, code);]=]
    [=[    if (rev >= Revision::PRAGUE && is_code_delegated(code))
        {
            Address target{};
            std::copy_n(code.data() + 3, 20, target.bytes);
            code = state.get_code(target);
        }
        return evmone::execute(vm, vm_ctx, host, rev, msg, code);]=])
add_library(vm STATIC ${vm_sources} ${evm}/test/utils/rlp_encode.cpp)
target_include_directories(vm SYSTEM PUBLIC ${host_tree} ${evm} ${evm}/include ${evm}/lib
    ${evm}/evmc/include ${intx_SOURCE_DIR}/include)
target_compile_definitions(vm PRIVATE PROJECT_VERSION="0.26.0" PUBLIC EVMONE_PRECOMPILES_LIBSECP256K1=1)
target_compile_options(vm PRIVATE -Wno-attributes -Wno-unknown-attributes -Wno-ignored-attributes)
target_link_libraries(vm PRIVATE blst secp256k1)
add_library(simd STATIC ${simdjson_SOURCE_DIR}/singleheader/simdjson.cpp)
target_include_directories(simd SYSTEM PUBLIC ${simdjson_SOURCE_DIR}/singleheader)

# Use evmone's recommended inlining limits for the baseline dispatch loop.
if(CMAKE_CXX_COMPILER_ID STREQUAL "GNU")
    set_source_files_properties("${dispatch_path}" PROPERTIES
        COMPILE_OPTIONS "--param=inline-unit-growth=100;--param=large-function-growth=200")
endif()
