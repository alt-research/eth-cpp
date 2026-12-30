# LEVM derives BLOBBASEFEE from excess blob gas. A Geth block override is
# an arbitrary uint256 (including zero) and need not be representable by
# any header. Build a private copy of the two VM crates with a request-local
# override and eth_simulateV1 authorities beside the precompile moves.
# Keep other dependencies in the original workspace and never write to
# the pinned source tree.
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
        if(name STREQUAL "levm/src/db/gen_db.rs" OR name STREQUAL "backends/levm/mod.rs"
           OR name STREQUAL "levm/src/utils.rs" OR name STREQUAL "levm/src/call_frame.rs"
           OR name STREQUAL "levm/src/opcode_tracer.rs" OR name STREQUAL "levm/src/vm.rs"
           OR name STREQUAL "backends/levm/tracing.rs"
           OR name STREQUAL "levm/src/execution_handlers.rs"
           OR name STREQUAL "levm/src/opcode_handlers/stack_memory_storage_flow.rs"
           OR name STREQUAL "levm/src/opcode_handlers/system.rs")
            set_property(DIRECTORY APPEND PROPERTY CMAKE_CONFIGURE_DEPENDS "${vm}/${name}")
            file(READ "${vm}/${name}" source)
            if(name STREQUAL "levm/src/db/gen_db.rs")
                levm_patch("pub precompile_moves: Option<Arc<PrecompileMoves>>,"
                    [=[pub precompile_moves: Option<Arc<PrecompileMoves>>,
    pub rpc_blob_base_fee: Option<U256>,
    pub rpc_gas_caps: Option<(U256, U256)>,
    pub rpc_frame_tip: Option<U256>,
    pub rpc_pre_floor_gas: Option<u64>,
    pub rpc_authorities: Vec<Option<Address>>,
    pub rpc_frame_receipts: Option<Vec<Vec<(u8, u64, u64)>>>,]=])
                levm_patch("            precompile_moves,"
                    [=[            precompile_moves,
            rpc_blob_base_fee: _,
            rpc_gas_caps: _,
            rpc_frame_tip: _,
            rpc_pre_floor_gas: _,
            rpc_authorities: _,
            rpc_frame_receipts: _,]=])
                levm_patch("precompile_moves: None,"
                    [=[precompile_moves: None,
            rpc_blob_base_fee: None,
            rpc_gas_caps: None,
            rpc_frame_tip: None,
            rpc_pre_floor_gas: None,
            rpc_authorities: Vec::new(),
            rpc_frame_receipts: None,]=])
            elseif(name STREQUAL "backends/levm/tracing.rs")
                # Frame transactions skip the regular top-level finalizer.
                # Keep the actual report instead of rerunning the prefix.
                levm_patch([=[vm.execute()?;
        Ok(vm.opcode_tracer.take_result())]=]
                    [=[let report = vm.execute()?;
        let mut result = vm.opcode_tracer.take_result();
        if report.frame_results.is_some() {
            result.gas_used = report.gas_spent;
            result.pass = report.is_success();
        }
        Ok(result)]=])
                # A receipt includes protocol logs that did not execute LOG.
                # The next transaction starts after all committed logs.
                levm_patch("Ok((vec![callframe], vm.tracer.next_log_index))"
                    [=[drop(vm);
        if report.frame_results.is_some() {
            callframe.gas_used = report.gas_spent;
        }
        if let Some(checks) = &mut db.rpc_frame_receipts {
            checks.push(report.frame_results.unwrap_or_default().into_iter()
                .map(|(status, gas, state, _)| (status, gas, state)).collect());
        }
        Ok((vec![callframe], log_index_base + report.logs.len() as u64))]=])
            elseif(name STREQUAL "levm/src/opcode_tracer.rs")
                # Internal observer only. A public struct logger request
                # cannot switch away from Geth's forwarded-gas accounting.
                levm_patch("pub limit: usize," [=[pub limit: usize,
    #[serde(skip)]
    pub opcode_prices: Option<Arc<[u16]>>,]=])
                # Scope Ethrex's copy-on-write storage snapshots by contract.
                # Checkpoints save both the active map and committed snapshots.
                configure_file(bogota/levm_struct_log.rs "${dest}/levm/src/levm_struct_log.rs" COPYONLY)
                list(APPEND inputs "${dest}/levm/src/levm_struct_log.rs")
                string(APPEND source [=[

include!("levm_struct_log.rs");
]=])
                levm_patch("cumulative_storage: Option<Arc<BTreeMap<H256, H256>>>,"
                    [=[cumulative_storage: Option<Arc<BTreeMap<H256, H256>>>,
    rpc_slots: Option<Arc<RpcSlots>>,]=])
                levm_patch("cumulative_storage: None," "cumulative_storage: None, rpc_slots: None,")
                levm_patch("cumulative_storage: Some(Arc::default()),"
                    "cumulative_storage: Some(Arc::default()), rpc_slots: None,")
                levm_patch("cumulative_storage: self.cumulative_storage.as_ref().map(Arc::clone),"
                    [=[cumulative_storage: self.cumulative_storage.as_ref().map(Arc::clone),
            rpc_slots: self.rpc_slots.clone(),]=])
                levm_patch("self.cumulative_storage = checkpoint.cumulative_storage;"
                    [=[self.cumulative_storage = checkpoint.cumulative_storage;
        self.rpc_slots = checkpoint.rpc_slots;]=])
            elseif(name STREQUAL "levm/src/vm.rs")
                levm_patch("let storage_kv = self.read_storage_for_trace(opcode);"
                    [=[let storage_kv = self.read_storage_for_trace(opcode);
        if storage_kv.is_some() {
            self.opcode_tracer.rpc_begin_storage(self.current_call_frame.to);
        }]=])
                levm_patch("let err_str = error.get().map(|e| e.to_string());"
                    [=[if self.opcode_tracer.cfg.opcode_prices.is_none() {
            self.opcode_tracer.rpc_finish_step(self.current_call_frame.to, gas_cost, error.get());
            return;
        }
        let err_str = error.get().map(|e| e.to_string());]=])
                # Keep RPC operands on the one pass, across child rollbacks
                # and frame batches. Ordinary runs still use fast dispatch.
                configure_file(bogota/levm_access_list.rs "${dest}/levm/src/levm_access_list.rs" COPYONLY)
                list(APPEND inputs "${dest}/levm/src/levm_access_list.rs")
                string(APPEND source [=[

include!("levm_access_list.rs");
]=])
                levm_patch("pub opcode_tracer: LevmOpcodeTracer,"
                    [=[pub opcode_tracer: LevmOpcodeTracer,
    pub rpc_accesses: Option<Box<BTreeMap<Address, BTreeSet<H256>>>>,]=])
                levm_patch("opcode_tracer: LevmOpcodeTracer::disabled(),"
                    [=[opcode_tracer: LevmOpcodeTracer::disabled(),
            rpc_accesses: None,]=])
                levm_patch([=[if self.pure_context {
            return match (self.opcode_tracer.active, self.validation_observer.active) {]=]
                    [=[if self.pure_context || self.rpc_accesses.is_some() {
            return match (self.opcode_tracer.active, self.validation_observer.active) {]=])
                levm_patch("// Struct-log pre-step capture (compiled out entirely when !TRACED)."
                    [=[if self.rpc_accesses.is_some() {
                self.rpc_observe_access(opcode);
            }
            // Struct-log pre-step capture (compiled out entirely when !TRACED).]=])
                # Only the tracing dispatch loop sees these hooks. The observer
                # needs both the executing step and the resumed parent's gas.
                configure_file(bogota/levm_opcode_gas.rs "${dest}/levm/src/levm_opcode_gas.rs" COPYONLY)
                list(APPEND inputs "${dest}/levm/src/levm_opcode_gas.rs")
                string(APPEND source [=[

include!("levm_opcode_gas.rs");
]=])
                levm_patch([=[fn run_dispatch<const TRACED: bool, const VALIDATING: bool>(
        &mut self,
    ) -> Result<ContextResult, VMError> {]=]
                    [=[fn run_dispatch<const TRACED: bool, const VALIDATING: bool>(
        &mut self,
    ) -> Result<ContextResult, VMError> {
        let mut opcode_gas = (TRACED && self.opcode_tracer.cfg.opcode_prices.is_some())
            .then(OpcodeGasObserver::default);]=])
                levm_patch("self.trace_pre_step(opcode, pc_of_current_op)"
                    [=[if let Some(observer) = &mut opcode_gas {
                    observer.spill = self.state_gas_spill;
                }
                self.trace_pre_step(opcode, pc_of_current_op)]=])
                levm_patch("self.trace_post_step(gas_before_op, &error);"
                    [=[if let Some(observer) = &mut opcode_gas {
                    observer.step(self, error.get());
                }
                self.trace_post_step(gas_before_op, &error);]=])
                levm_patch([=[// Handle interaction between child and parent callframe.
            let mut result = result;
            self.handle_return(&mut result)?;]=]
                    [=[// Handle interaction between child and parent callframe.
            let mut result = result;
            self.handle_return(&mut result)?;
            if let Some(observer) = &mut opcode_gas {
                observer.returned(self, result.gas_used);
            }]=])
            elseif(name STREQUAL "levm/src/opcode_handlers/stack_memory_storage_flow.rs")
                # EIP-7928 compares a written slot with its value at the
                # start of the transaction. Initcode and SSTORE pricing see
                # the cleared table. Use the general path after a reset.
                levm_patch([=[if !vm.validation_observer.active
            && let Some(account) = vm.db.current_accounts_state.get_mut(&to)]=]
                    [=[if !vm.validation_observer.active && vm.state_journal.displaced_storage.is_empty()
            && let Some(account) = vm.db.current_accounts_state.get_mut(&to)]=])
                levm_patch([=[if value != current_value {
            vm.update_account_storage(to, key, storage_slot_key, value, current_value)?;]=]
                    [=[if let Some(recorder) = vm.db.bal_recorder.as_mut()
            && vm.state_journal.displaced_storage.iter()
                .any(|(address, _, cursor)| *address == to && cursor.is_some())
        {
            let before = vm.db.store.get_storage_value(to, key).map_err(InternalError::from)?;
            recorder.capture_pre_storage(to, storage_slot_key, before);
            if value == current_value && value != before {
                recorder.record_storage_write(to, storage_slot_key, value);
            }
        }
        if value != current_value {
            vm.update_account_storage(to, key, storage_slot_key, value, current_value)?;]=])
            elseif(name STREQUAL "levm/src/call_frame.rs")
                # Reverting deployment restores the old table. Never apply
                # zero baselines from the constructor on top of that table.
                # A slot cursor distinguishes these writes from earlier ones.
                # SELFDESTRUCT keeps its original rollback behavior.
                levm_patch("pub displaced_storage: Vec<(Address, crate::account::AccountStorage)>,"
                    "pub displaced_storage: Vec<(Address, crate::account::AccountStorage, Option<usize>)>,")
                levm_patch("self.displaced_storage.push((address, storage));"
                    "self.displaced_storage.push((address, storage, None));")
                levm_patch("    pub fn record_displaced_storage("
                    [=[    fn creation_cursors(&self, start: usize) -> std::collections::BTreeMap<Address, usize> {
        self.displaced_storage.iter().skip(start)
            .filter_map(|(address, _, cursor)| cursor.map(|i| (*address, i)))
            .collect()
    }

    pub fn record_displaced_storage(]=])
                levm_patch("for (address, mut storage) in self.displaced_storage.drain(displaced_len..).rev() {"
                    [=[let cursors = self.creation_cursors(displaced_len);
        for (address, mut storage, _) in self.displaced_storage.drain(displaced_len..).rev() {]=])
                levm_patch("for (address, key, value) in self.slots.drain(checkpoint.slots_len..).rev() {"
                    [=[for (offset, (address, key, value)) in self.slots.drain(checkpoint.slots_len..).enumerate().rev() {
            if cursors.get(&address).is_some_and(|i| checkpoint.slots_len + offset >= *i) {
                continue;
            }]=])
                levm_patch("for &(address, key, value) in &self.slots {"
                    [=[let cursors = self.creation_cursors(0);
        for (index, &(address, key, value)) in self.slots.iter().enumerate() {
            if cursors.get(&address).is_some_and(|i| index >= *i) {
                continue;
            }]=])
                levm_patch("for (address, storage) in &self.displaced_storage {"
                    "for (address, storage, _) in &self.displaced_storage {")
            elseif(name STREQUAL "levm/src/execution_handlers.rs" OR
                   name STREQUAL "levm/src/opcode_handlers/system.rs")
                # EELS account_deployable uses nonce and code. As in our
                # evmone adapter, a pre-existing storage trie is replaced
                # only inside the new contract's rollback checkpoint.
                levm_patch("if new_account.create_would_collide() {"
                    [=[let reset_storage = new_account.has_storage;
        if new_account.has_code() || new_account.has_nonce() {]=])
                if(name STREQUAL "levm/src/execution_handlers.rs")
                    levm_patch("self.increase_account_balance(new_contract_address, value)?;"
                        [=[if reset_storage {
            self.reset_create_storage(new_contract_address)?;
        }
        self.increase_account_balance(new_contract_address, value)?;]=])
                    string(APPEND source [=[

impl VM<'_> {
    #[cold]
    pub(crate) fn reset_create_storage(&mut self, address: ethrex_common::Address) -> Result<(), VMError> {
        let account = self.get_account_mut(address)?;
        account.has_storage = false;
        account.mark_destroyed();
        account.mark_modified();
        let old = core::mem::take(&mut account.storage);
        for (&key, entry) in &old.entries {
            if entry.is_warm(self.tx_epoch) {
                self.substate.has_access_list_slots = true;
                self.substate.accessed_storage_slots.entry((address, key)).or_default().warm = true;
            }
        }
        self.db.pending_dirty_slots = self.db.pending_dirty_slots.saturating_sub(old.dirty_slots.len());
        let cursor = self.state_journal.slots.len();
        self.state_journal.displaced_storage.push((address, old, Some(cursor)));
        Ok(())
    }
}
]=])
                else()
                    # All four CALL forms have already computed their own
                    # memory, access and value costs here. Exclude the grant
                    # and stipend before they are lost at the EIP-150 cap.
                    levm_patch("let geth_cost = gas_cost.saturating_add(eip7702_gas_consumed);"
                        [=[let cost = if vm.opcode_tracer.cfg.opcode_prices.is_some() { static_cost } else { gas_cost };
            let geth_cost = cost.saturating_add(eip7702_gas_consumed);]=])
                    levm_patch("self.increment_account_nonce(new_address)?; // 0 -> 1"
                        [=[if reset_storage {
            self.reset_create_storage(new_address)?;
        }
        self.increment_account_nonce(new_address)?; // 0 -> 1]=])
                endif()
            elseif(name STREQUAL "levm/src/utils.rs")
                # Only the current eth_simulateV1 transaction can supply
                # an authority. Leave all other tuple checks in LEVM.
                levm_patch("let authority = match &recovered {"
                    [=[let authority = match self.db.rpc_authorities.get(index) {
                Some(Some(address)) => Some(*address),
                _ => match &recovered {]=])
                levm_patch("None => eip7702_recover_address(auth_tuple, self.crypto)?,"
                    [=[None => eip7702_recover_address(auth_tuple, self.crypto)?,
                },]=])
            else()
                # Let the RPC adapter run one access-list trial with the exact
                # same environment and VM constructors as LEVM::create_access_list.
                # Only the private staged crate exposes these two functions.
                levm_patch("pub(crate) fn call_from_generic(" "pub fn call_from_generic(")
                levm_patch("\nfn vm_from_generic<'a>(" "\npub fn vm_from_generic<'a>(")
                # GenericTransaction narrows the tip to u64. Restore a wide
                # frame tip before the VM prices or hashes the transaction.
                levm_patch("let converted_tx = Transaction::FrameTransaction(frame_tx.clone());"
                    [=[let mut frame_tx = frame_tx;
    if let Some(tip) = db.rpc_frame_tip.take() {
        frame_tx.max_priority_fee_per_gas = tip;
    }
    let converted_tx = Transaction::FrameTransaction(frame_tx.clone());]=])
                # This pin stores typed transaction caps as u64, but LEVM
                # prices and validates transactions with U256. Install the
                # full caps for just this simulated transaction, before
                # constructing the VM. An overflowing base + tip exceeds cap.
                string(APPEND source [=[

fn apply_rpc_caps(env: &mut Environment, db: &mut GeneralizedDatabase) {
    if let Some((cap, tip)) = db.rpc_gas_caps.take() {
        env.tx_max_fee_per_gas = Some(cap);
        env.tx_max_priority_fee_per_gas = Some(tip);
        env.gas_price = env.base_fee_per_gas.checked_add(tip).map_or(cap, |price| price.min(cap));
    }
}
]=])
                levm_patch("env.trace_eth_transfers = trace_eth_transfers;"
                    [=[env.trace_eth_transfers = trace_eth_transfers;
        apply_rpc_caps(&mut env, db);]=])
                # Set the price before the generic call's zero-fee adjustment.
                levm_patch("let mut env = env_from_generic(tx, header, db, vm_type)?;"
                    [=[let mut env = env_from_generic(tx, header, db, vm_type)?;
    apply_rpc_caps(&mut env, db);]=])
                # Even if both submitted fields fit u64, base + tip can exceed it.
                levm_patch([=[min(
            tx.max_priority_fee_per_gas.unwrap_or(0) + basefee,
            tx.max_fee_per_gas.unwrap_or(0),
        )
        .into()]=] [=[min(
            U256::from(tx.max_priority_fee_per_gas.unwrap_or(0)) + basefee,
            U256::from(tx.max_fee_per_gas.unwrap_or(0)),
        )]=])
                # Preserve the ordinary transaction's pre-refund gas before
                # LEVM floors the regular dimension for block accounting.
                levm_patch("vm.execute().map_err(SimulationTxError::from)"
                    [=[let report = vm.execute().map_err(SimulationTxError::from)?;
        vm.db.rpc_pre_floor_gas = vm.pre_floor_gas_used;
        Ok(report)]=])
                # eth_simulateV1 preserves BASEFEE even in free calls. In
                # relaxed mode only zero-priced calls skip the base fee check.
                # Keep eth_call and frame budget pricing separate.
                levm_patch([=[if !validate {
            match tx {
                Transaction::FrameTransaction(tx) => adjust_disabled_frame_fees(&mut env, tx),
                _ => adjust_disabled_base_fee(&mut env),
            }
        }]=] [=[if !validate && let Transaction::FrameTransaction(tx) = tx {
            adjust_disabled_frame_fees(&mut env, tx);
        }]=])
                levm_patch("vm.validate_base_fee = validate;"
                    [=[vm.validate_base_fee = validate
            || (!matches!(tx, Transaction::FrameTransaction(_)) && !vm.env.gas_price.is_zero());]=])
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
