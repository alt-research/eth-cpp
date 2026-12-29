# LEVM derives BLOBBASEFEE from excess blob gas. A Geth block override is
# an arbitrary uint256 (including zero) and need not be representable by
# any header. Build a private copy of the two VM crates with a request-local
# override beside the existing precompile moves. Keep all other dependencies
# in the original workspace and never write to the pinned source tree.
function(levm_patch before after)
    string(FIND "${source}" "${before}" pos)
    if(pos EQUAL -1)
        message(FATAL_ERROR "LEVM adapter no longer matches ${name} at ${before}")
    endif()
    string(REPLACE "${before}" "${after}" patched "${source}")
    set(source "${patched}" PARENT_SCOPE)
endfunction()

function(prepare_levm root output)
    set(vm "${root}/crates/vm")
    set(dest "${output}/crates/vm")
    # Inherit package versions and workspace dependencies from the pin.
    file(READ "${root}/Cargo.toml" workspace)
    string(FIND "${workspace}" "[workspace.package]" begin)
    string(FIND "${workspace}" "[workspace.lints.clippy]" end)
    math(EXPR length "${end} - ${begin}")
    string(SUBSTRING "${workspace}" ${begin} ${length} workspace)
    string(REPLACE "path = \"./" "path = \"${root}/" workspace "${workspace}")
    file(GENERATE OUTPUT "${output}/Cargo.toml" CONTENT
        "[workspace]\nmembers = [\"crates/vm\", \"crates/vm/levm\"]\nresolver = \"2\"\n${workspace}")
    set(inputs "${output}/Cargo.toml")
    set_property(DIRECTORY APPEND PROPERTY CMAKE_CONFIGURE_DEPENDS "${root}/Cargo.toml")
    file(GLOB top RELATIVE "${vm}" "${vm}/*.rs")
    file(GLOB_RECURSE modules RELATIVE "${vm}" "${vm}/backends/*.rs" "${vm}/levm/src/*.rs")
    foreach(name Cargo.toml levm/Cargo.toml ${top} ${modules})
        list(APPEND inputs "${dest}/${name}")
        if(name STREQUAL "levm/src/db/gen_db.rs" OR name STREQUAL "backends/levm/mod.rs")
            set_property(DIRECTORY APPEND PROPERTY CMAKE_CONFIGURE_DEPENDS "${vm}/${name}")
            file(READ "${vm}/${name}" source)
            if(name STREQUAL "levm/src/db/gen_db.rs")
                levm_patch("pub precompile_moves: Option<Arc<PrecompileMoves>>,"
                    "pub precompile_moves: Option<Arc<PrecompileMoves>>,\n    pub rpc_blob_base_fee: Option<U256>,")
                levm_patch("            precompile_moves,"
                    "            precompile_moves,\n            rpc_blob_base_fee: _,")
                levm_patch("precompile_moves: None,"
                    "precompile_moves: None,\n            rpc_blob_base_fee: None,")
            else()
                # Price frame budgets and simulated blocks before validation.
                levm_patch("get_base_fee_per_blob_gas(block_header.excess_blob_gas, &config)?;"
                    [=[match db.rpc_blob_base_fee {
                Some(price) => Some(price),
                None => get_base_fee_per_blob_gas(block_header.excess_blob_gas, &config)?,
            };]=])
                # Generic calls retain the explicit zero-blob-cap exception.
                levm_patch("get_base_fee_per_blob_gas(block_excess_blob_gas, &config)?"
                    [=[match db.rpc_blob_base_fee {
            Some(price) => Some(price),
            None => get_base_fee_per_blob_gas(block_excess_blob_gas, &config)?,
        }]=])
                # In relaxed block simulation a non-blob transaction has no
                # blob cap. It can still observe the block's BLOBBASEFEE.
                levm_patch("&& tx.max_fee_per_blob_gas().unwrap_or_default().is_zero()"
                    "&& tx.max_fee_per_blob_gas().is_some_and(|cap| cap.is_zero())")
            endif()
            file(GENERATE OUTPUT "${dest}/${name}" CONTENT "${source}")
        else()
            configure_file("${vm}/${name}" "${dest}/${name}" COPYONLY)
        endif()
    endforeach()
    set(levm_sources "${inputs}" PARENT_SCOPE)
endfunction()
