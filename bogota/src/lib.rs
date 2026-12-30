//! Synchronous adapter for the pinned Hegotá LEVM. No Rust type crosses the ABI.
//! All reads use the C++ parent trie. No post-state or BAL is supplied to LEVM.
mod simulate;
mod trace;

use ethrex_common::{
    Address, H256, U256,
    types::{
        AccountState, Block, ChainConfig, Code, CodeMetadata, ForkBlobSchedule, bloom_from_logs,
    },
};
use ethrex_crypto::NativeCrypto;
use ethrex_rlp::{decode::RLPDecode, encode::RLPEncode};
use ethrex_vm::{Evm, EvmError, VmDatabase};
use std::{
    ffi::c_void,
    panic::{AssertUnwindSafe, catch_unwind},
    slice,
    sync::{Arc, Mutex},
};

type Read = extern "C" fn(*mut c_void, u32, *const u8, usize, *mut u8, usize) -> isize;
type Emit = extern "C" fn(*mut c_void, u32, *const u8, usize);

#[derive(Clone)]
struct Parent {
    context: usize,
    read: Read,
    config: ChainConfig,
    guard: Arc<Mutex<()>>,
}
impl Parent {
    fn get(&self, what: u32, key: &[u8]) -> Result<Vec<u8>, EvmError> {
        let _lock = self.guard.lock().map_err(|_| EvmError::DB("lock".into()))?;
        let mut data = vec![0; 128];
        loop {
            let n = (self.read)(
                self.context as *mut c_void,
                what,
                key.as_ptr(),
                key.len(),
                data.as_mut_ptr(),
                data.len(),
            );
            let len = usize::try_from(n).map_err(|_| EvmError::DB("parent read".into()))?;
            if len <= data.len() {
                data.truncate(len);
                return Ok(data);
            }
            data.resize(len, 0)
        }
    }
}
impl VmDatabase for Parent {
    fn get_chain_config(&self) -> Result<ChainConfig, EvmError> {
        Ok(self.config)
    }
    fn get_account_state(&self, address: Address) -> Result<Option<AccountState>, EvmError> {
        let raw = self.get(0, address.as_bytes())?;
        if raw.is_empty() {
            return Ok(None);
        }
        AccountState::decode(&raw)
            .map(Some)
            .map_err(|e| EvmError::DB(e.to_string()))
    }
    fn get_storage_slot(&self, address: Address, key: H256) -> Result<Option<U256>, EvmError> {
        let mut k = [0; 52];
        k[..20].copy_from_slice(address.as_bytes());
        k[20..].copy_from_slice(key.as_bytes());
        let raw = self.get(1, &k)?;
        Ok(Some(U256::from_big_endian(&raw)))
    }
    fn get_account_code(&self, hash: H256) -> Result<Code, EvmError> {
        Ok(Code::from_bytecode_unchecked(
            self.get(2, hash.as_bytes())?.into(),
            hash,
        ))
    }
    fn get_code_metadata(&self, hash: H256) -> Result<CodeMetadata, EvmError> {
        Ok(CodeMetadata {
            length: self.get_account_code(hash)?.len() as u64,
        })
    }
    fn get_block_hash(&self, n: u64) -> Result<H256, EvmError> {
        Ok(H256::from_slice(&self.get(3, &n.to_be_bytes())?))
    }
}

#[repr(C)]
pub struct Call {
    context: *mut c_void,
    read: Read,
    emit: Emit,
    chain: u64,
    target: u32,
    maximum: u32,
    fraction: u64,
    deposit: [u8; 20],
    // Matches Mode in src/bogota.cpp. From zero: block, state case, pool
    // prefix, call, estimate, trace, replay prefix, simulation, access list,
    // a Parity trace against positioned state, then pool proposal recovery.
    mode: u8,
    rpc: *const u8,
    rpc_len: usize,
}
impl Call {
    const PARITY: u8 = 9;
    const RESELECT: u8 = 10;

    fn send(&self, kind: u32, data: &[u8]) {
        (self.emit)(self.context, kind, data.as_ptr(), data.len())
    }

    fn run(&self, raw: &[u8]) -> Result<(), Box<dyn std::error::Error>> {
        let mut config = ChainConfig {
            chain_id: self.chain,
            shanghai_time: Some(0),
            cancun_time: Some(0),
            prague_time: Some(0),
            osaka_time: Some(0),
            amsterdam_time: Some(0),
            hegota_time: Some(0),
            deposit_contract_address: Address::from(self.deposit),
            ..Default::default()
        };
        config.blob_schedule.amsterdam = Some(ForkBlobSchedule {
            target: self.target,
            max: self.maximum,
            base_fee_update_fraction: self.fraction,
        });
        let parent = Parent {
            context: self.context as usize,
            read: self.read,
            config,
            guard: Arc::default(),
        };
        let mut vm = Evm::new_for_l1(parent, Arc::new(NativeCrypto));
        let block = Block::decode(raw)?;
        if self.mode == 5 {
            return self.trace(&mut vm, &block);
        }
        if self.mode == Self::PARITY {
            self.trace(&mut vm, &block)?;
            return self.emit_updates(&mut vm);
        }
        if self.mode == 8 {
            use ethrex_vm::{
                TxResult,
                backends::levm::{call_from_generic, vm_from_generic},
            };
            use serde_json::json;
            let input = self.rpc_args(&mut vm)?["call"].take();
            let tx = Self::direct_call(&mut vm, input)?;
            // Run exactly one pass. Only ordinary transactions can warm a
            // subsequent pass with the C++ recorder's expanded access list.
            let (env, converted) = call_from_generic(&tx, &block.header, &mut vm.db, vm.vm_type)?;
            let mut pass = vm_from_generic(
                &converted,
                env,
                &mut vm.db,
                vm.vm_type,
                vm.crypto.as_ref(),
                None,
            )?;
            let frame = tx.is_frame();
            pass.rpc_accesses = Some(Box::default());
            let report = pass.stateless_execute()?;
            let error = match report.result {
                TxResult::Success => None,
                TxResult::Revert(err) if err.is_revert_opcode() => Some(
                    if frame {
                        "Transaction Reverted"
                    } else {
                        "execution reverted"
                    }
                    .into(),
                ),
                TxResult::Revert(err) => Some(err.to_string()),
            };
            // Combine attempted operands with the surviving warm set,
            // including non-bytecode accesses in default account frames.
            let mut entries = pass.rpc_accesses.take().unwrap_or_default();
            for entry in pass.make_access_list() {
                entries
                    .entry(entry.address)
                    .or_default()
                    .extend(entry.storage_keys);
            }
            // EIP-7778 gas_used is block accounting. RPC users pay gas_spent.
            let gas = report.gas_spent;
            // Emit one binary row per address. The C++ recorder merges
            // these with parent reads and encodes the final list once.
            let mut row = Vec::new();
            for (address, slots) in *entries {
                if frame && slots.is_empty() {
                    continue;
                }
                row.clear();
                row.extend_from_slice(address.as_bytes());
                for slot in slots {
                    row.extend_from_slice(slot.as_bytes());
                }
                self.send(20, &row);
            }
            let mut result = json!({"gasUsed":format!("0x{gas:x}")});
            if let Some(msg) = error {
                result["error"] = msg.into();
            }
            self.send(14, &serde_json::to_vec(&result)?);
            return Ok(());
        }
        if self.mode == 3 || self.mode == 4 {
            use ethrex_vm::{ExecutionResult, backends::ExecutionGasCap};
            let cap = if self.mode == 3 {
                ExecutionGasCap::Lifted
            } else {
                ExecutionGasCap::Enforced
            };
            let input = self.rpc_args(&mut vm)?["call"].take();
            let tx = Self::direct_call(&mut vm, input)?;
            // Resolve an omitted frame nonce against the pre-execution state.
            let frame_nonce = if self.mode == 4 && tx.is_frame() {
                Some(match tx.nonce {
                    Some(n) => n,
                    None => vm.get_account_nonce(tx.from)?,
                })
            } else {
                None
            };
            match vm.simulate_tx_from_generic(&tx, &block.header, cap)? {
                // Estimation needs the measured gas, never the success data.
                // Keep revert data intact for the caller's first trial.
                ExecutionResult::Success { gas_used, .. } if self.mode == 4 => {
                    // A successful frame call needs the signed reservation,
                    // regardless of the amount the frames ended up spending.
                    let estimate = match frame_nonce {
                        Some(nonce) => tx
                            .to_frame_transaction(self.chain, nonce, U256::zero())?
                            .max_gas(),
                        None => gas_used,
                    };
                    self.send(19, &estimate.to_be_bytes())
                }
                ExecutionResult::Success { output, .. } => self.send(12, &output),
                ExecutionResult::Revert { output, .. } => self.send(13, &output),
                ExecutionResult::Halt { reason, .. } => return Err(reason.into()),
            }
            return Ok(());
        }
        if self.mode == 2 {
            let [tx @ ethrex_common::types::Transaction::FrameTransaction(frame)] =
                block.body.transactions.as_slice()
            else {
                return Err("need one frame transaction".into());
            };
            let prefix = frame.validation_prefix().map_err(|e| format!("{e:?}"))?;
            // Ethrex's mempool prefix simulator deliberately skips protocol
            // proofs. Authenticate the complete prefix before reading state,
            // as the L1 blockchain admission path does.
            if !ethrex_vm::validate_protocol_verifier_claims(frame, &NativeCrypto)? {
                return Err("invalid frame proof".into());
            }
            let result = vm.simulate_frame_validation_prefix(tx, &block.header, &prefix)?;
            if !result.passed {
                return Err(result
                    .violation
                    .unwrap_or_else(|| "invalid validation prefix".into())
                    .into());
            }
            return Ok(());
        }
        let started = std::time::Instant::now();
        let mut senders = Vec::new();
        let mut blobs = Vec::new();
        for tx in &block.body.transactions {
            use ethrex_common::types::Transaction;
            if !matches!(
                tx,
                Transaction::LegacyTransaction(_)
                    | Transaction::EIP2930Transaction(_)
                    | Transaction::EIP1559Transaction(_)
                    | Transaction::EIP4844Transaction(_)
                    | Transaction::EIP7702Transaction(_)
                    | Transaction::FrameTransaction(_)
            ) {
                return Err("unsupported L1 transaction type".into());
            }
            if tx.chain_id().is_some_and(|chain| chain != self.chain) {
                return Err("wrong chain id".into());
            }
            senders.push(tx.sender(&NativeCrypto)?);
            for blob in tx.blob_versioned_hashes() {
                blobs.extend_from_slice(blob.as_bytes())
            }
        }
        if self.mode == Self::RESELECT {
            return self.reselect(&mut vm, &block, &senders);
        }
        if self.mode == 7 {
            self.simulate_block(&mut vm, block)?;
        } else if self.mode == 6 {
            // Prefix replay is synchronous. LEVM checks this callback between
            // signed transactions, before starting the next one.
            let nanos: u64 =
                serde_json::from_slice(unsafe { slice::from_raw_parts(self.rpc, self.rpc_len) })?;
            let cancel = || nanos != 0 && started.elapsed().as_nanos() >= u128::from(nanos);
            vm.rerun_block_with_cancel(&block, Some(block.body.transactions.len()), Some(&cancel))?;
        } else if self.mode == 1 {
            if block.body.transactions.len() != 1 {
                return Err("state test needs one transaction".into());
            }
            let (receipt, _) = vm.execute_tx(
                &block.body.transactions[0],
                &block.header,
                &mut 0,
                senders[0],
            )?;
            self.send(10, &receipt.logs.encode_to_vec());
        } else {
            let (result, bal) = vm.execute_block(&block)?;
            let bal = bal.ok_or("LEVM did not produce a BAL")?;
            ethrex_common::validate_block_access_list_size(&block.header, &config, &bal)?;
            // EIP-7805 needs both gas dimensions, before transaction refunds.
            let (regular, state) = result
                .tx_gas_breakdowns
                .iter()
                .fold((0u64, 0u64), |(r, s), tx| {
                    (r + tx.regular_gas_used, s + tx.state_gas_used)
                });
            let mut gas = [0u8; 24];
            gas[..8].copy_from_slice(&result.block_gas_used.to_be_bytes());
            gas[8..16].copy_from_slice(&regular.to_be_bytes());
            gas[16..].copy_from_slice(&state.to_be_bytes());
            self.send(1, &gas);
            self.send(2, &bal.encode_to_vec());
            self.send(3, &blobs);
            for request in result.requests {
                self.send(4, &request.encode().0);
            }
            let mut cumulative = 0;
            let mut value = U256::zero();
            for ((tx, receipt), sender) in block
                .body
                .transactions
                .iter()
                .zip(&result.receipts)
                .zip(senders)
            {
                self.send(5, sender.as_bytes());
                let bloom = bloom_from_logs(&receipt.logs, &NativeCrypto);
                self.send(6, &receipt.encode_inner_with_precomputed_bloom(bloom));
                self.send(7, bloom.as_bytes());
                let spent = receipt
                    .cumulative_gas_used
                    .checked_sub(cumulative)
                    .ok_or("receipt gas")?;
                cumulative = receipt.cumulative_gas_used;
                let tip = match tx {
                    ethrex_common::types::Transaction::FrameTransaction(tx) => {
                        let base =
                            U256::from(block.header.base_fee_per_gas.ok_or("missing base fee")?);
                        let blob = ethrex_common::types::calculate_base_fee_per_blob_gas(
                            block
                                .header
                                .excess_blob_gas
                                .ok_or("missing excess blob gas")?,
                            self.fraction,
                        );
                        tx.fee_budget(base, blob).ok_or("fee budget")?.gas_price - base
                    }
                    _ => tx
                        .effective_gas_tip(block.header.base_fee_per_gas)
                        .ok_or("gas tip")?,
                };
                value += U256::from(spent) * tip;
            }
            self.send(8, &value.to_big_endian());
        }
        self.emit_updates(&mut vm)
    }

    // Recover on disposable state. C++ projects the exact block size before
    // execution, then executes the selected block from scratch.
    fn reselect(
        &self,
        vm: &mut Evm,
        block: &Block,
        senders: &[Address],
    ) -> Result<(), Box<dyn std::error::Error>> {
        use ethrex_vm::check_2d_gas_allowance;

        let h = &block.header;
        vm.apply_system_calls(h)?;
        let (mut regular, mut state, mut cumulative) = (0u64, 0u64, 0u64);
        let mut keep = vec![0u8; senders.len()];
        let mut available = usize::try_from(self.maximum)?;
        for (i, (tx, &sender)) in block.body.transactions.iter().zip(senders).enumerate() {
            // Read the evolving nonce. A skipped predecessor leaves a gap,
            // but a previous EIP-7702 authorization can also consume a nonce.
            if tx.nonce() != vm.get_account_nonce(sender)? {
                continue;
            }
            let count = tx.blob_versioned_hashes().len();
            if count > available {
                continue;
            }
            let mut key = [0u8; 16];
            key[..8].copy_from_slice(&u64::try_from(i)?.to_be_bytes());
            key[8..].copy_from_slice(&u64::try_from(count)?.to_be_bytes());
            let mut fits = 0;
            if (self.read)(self.context, 4, key.as_ptr(), key.len(), &mut fits, 1) != 1 {
                return Err(EvmError::Internal("proposal size callback failed".into()).into());
            }
            if fits == 0 {
                continue;
            }
            let attempt = check_2d_gas_allowance(tx, regular, state, h.gas_limit)
                .and_then(|()| vm.execute_tx(tx, h, &mut cumulative, sender));
            let report = match attempt {
                Ok((_, report)) => report,
                // LEVM rolls back failed transaction validation. A local
                // failure must abort the pass, never count as a skipped bid.
                Err(EvmError::Transaction(_)) => continue,
                Err(e) => return Err(e.into()),
            };
            // Reverted executions still consume gas and nonce. Block budgets
            // use pre-refund gas, independent of the receipt's cumulative gas.
            regular = regular.saturating_add(report.gas_used.saturating_sub(report.state_gas_used));
            state = state.saturating_add(report.state_gas_used);
            if regular.max(state) > h.gas_limit {
                return Err("pool selection gas overflow".into());
            }
            available -= count;
            self.send(22, &[]); // Commit the projected RLP bytes only on inclusion.
            keep[i] = 1;
        }
        self.send(12, &keep);
        Ok(())
    }

    fn emit_updates(&self, vm: &mut Evm) -> Result<(), Box<dyn std::error::Error>> {
        for a in vm.get_state_transitions()? {
            // Fixed-width big-endian fields, followed by zero or more slot/value pairs.
            let mut buf = Vec::with_capacity(94 + 64 * a.added_storage.len());
            buf.extend_from_slice(a.address.as_bytes());
            buf.push(
                u8::from(a.removed)
                    | (u8::from(a.removed_storage) << 1)
                    | (u8::from(a.info.is_some()) << 2),
            );
            if let Some(info) = a.info {
                buf.extend_from_slice(&info.nonce.to_be_bytes());
                buf.extend_from_slice(&info.balance.to_big_endian());
                buf.extend_from_slice(info.code_hash.as_bytes());
            }
            for (key, v) in a.added_storage {
                buf.extend_from_slice(key.as_bytes());
                buf.extend_from_slice(&v.to_big_endian());
            }
            self.send(9, &buf);
            if let Some(code) = a.code {
                self.send(11, code.code())
            }
        }
        Ok(())
    }
}

/// # Safety
/// The caller holds the input, RPC bytes and callback context alive for this call. Callbacks
/// must copy borrowed data before returning and must never unwind across the ABI.
#[unsafe(no_mangle)]
pub unsafe extern "C" fn bogota_execute(call: &Call, input: *const u8, len: usize) -> i32 {
    let raw = unsafe { slice::from_raw_parts(input, len) };
    match catch_unwind(AssertUnwindSafe(|| call.run(raw))) {
        Ok(Ok(())) => 0,
        Ok(Err(e)) => {
            call.send(0, e.to_string().as_bytes());
            if e.downcast_ref::<EvmError>()
                .is_some_and(EvmError::is_local_failure)
            {
                2
            } else {
                1
            }
        }
        Err(_) => 2,
    }
}

/// Parsed fields for lookup/indexing. Never use the payload hash to index a
/// type-6 transaction. Its identifier commits to the claim and proof length.
#[repr(C)]
pub struct FrameInfo {
    hash: [u8; 32],
    sender: [u8; 20],
    price: [u8; 32],
    chain: u64,
    nonce: u64,
    gas: u64,
    intrinsic: u64,
    deadline: u64,
}

/// # Safety
/// The raw transaction and blob price buffers are valid for this call. The
/// output points to a distinct, writable FrameInfo supplied by the caller.
#[unsafe(no_mangle)]
pub unsafe extern "C" fn bogota_frame(
    input: *const u8,
    len: usize,
    base: u64,
    blob: &[u8; 32],
    admission: u8,
    out: *mut FrameInfo,
) -> i32 {
    let raw = unsafe { slice::from_raw_parts(input, len) };
    match catch_unwind(|| {
        use ethrex_common::types::Transaction;
        let Transaction::FrameTransaction(tx) =
            Transaction::decode_canonical_seeded(raw, &NativeCrypto).ok()?
        else {
            return None;
        };
        tx.validate_static_constraints().ok()?;
        if admission != 0 {
            tx.validation_prefix().ok()?;
        }
        let price = tx
            .fee_budget(U256::from(base), U256::from_big_endian(blob))?
            .gas_price;
        Some(FrameInfo {
            hash: tx.compute_tx_hash().ok()?.0,
            sender: tx.sender.0,
            price: price.to_big_endian(),
            chain: tx.chain_id,
            nonce: tx.nonce,
            gas: tx.max_gas(),
            intrinsic: tx.intrinsic_gas(),
            deadline: tx.expiry_deadline().unwrap_or(u64::MAX),
        })
    }) {
        Ok(Some(value)) => {
            unsafe { out.write(value) };
            0
        }
        Ok(None) => 1,
        Err(_) => 2,
    }
}
