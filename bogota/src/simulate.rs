//! Per-block simulation on a disposable EVM backed by the C++ parent trie.
//! The caller applies overrides before entering and commits only to its overlay.
use super::Call;
use ethrex_common::{
    U256,
    constants::{GAS_PER_BLOB, TX_MAX_GAS_LIMIT_AMSTERDAM},
    types::{
        Block, EIP2930Transaction, FrameReceipt, GenericTransaction, LegacyTransaction, Receipt,
        Transaction, TxKind, TxType, bloom_from_logs,
    },
};
use ethrex_crypto::NativeCrypto;
use ethrex_rlp::encode::RLPEncode;
use ethrex_vm::{Evm, SimTxConfig, SimulationTxError, TxResult, TxValidationError as Invalid};
use serde_json::{Value, json};
use std::{error::Error, slice};

type Failure = Box<dyn Error>;

// The Bogota pin narrows typed gas caps to u64 in both its JSON and
// transaction structs. Keep wider caps outside those structs. The VM and
// the unsigned wire envelope must both see the original quantities.
type GasCaps = (U256, U256);

struct ParsedCall {
    tx: GenericTransaction,
    caps: Option<GasCaps>,
    frame_tip: Option<U256>,
}

fn simulation_call(mut input: Value) -> Result<ParsedCall, Failure> {
    let mut caps = None;
    let mut frame_tip = None;
    // EIP-8141 carries a uint128 tip independently of its total maxFee.
    // Preserve the signed value even when the budget limits the actual tip.
    if input.get("frames").is_some_and(Value::is_array)
        && input
            .get("maxPriorityFeePerGas")
            .and_then(Value::as_str)
            .is_some_and(|hex| hex.len() > 2 + 16)
    {
        let tip: U256 = serde_json::from_value(input["maxPriorityFeePerGas"].take())?;
        if tip > U256::from(u128::MAX) {
            return Err("maxPriorityFeePerGas must be below 2**128".into());
        }
        frame_tip = Some(tip);
    }
    // Canonical gas caps above 16 hex digits cannot pass this pin's
    // u64 deserializer. Preserve the full pair for the VM instead.
    if input
        .get("maxFeePerGas")
        .and_then(Value::as_str)
        .is_some_and(|hex| hex.len() > 2 + 16)
    {
        let fields = input.as_object_mut().ok_or("expected call")?;
        let cap = serde_json::from_value(fields.remove("maxFeePerGas").ok_or("missing cap")?)?;
        let tip = fields
            .remove("maxPriorityFeePerGas")
            .map(serde_json::from_value)
            .transpose()?
            .unwrap_or_default();
        caps = Some((cap, tip));
    }
    let mut call: GenericTransaction = serde_json::from_value(input)?;
    if call.is_frame() && caps.is_some() {
        return Err("a frame transaction has no maxFeePerGas".into());
    }
    if !call.is_frame()
        && (!call.blob_versioned_hashes.is_empty() || call.authorization_list.is_some())
        && call.gas_price > U256::from(u64::MAX)
    {
        caps = Some((call.gas_price, call.gas_price));
        call.gas_price = U256::zero();
    }
    Ok(ParsedCall {
        tx: call,
        caps,
        frame_tip,
    })
}

fn simulation_wire(tx: &Transaction, caps: Option<GasCaps>) -> Result<Vec<u8>, Failure> {
    use ethrex_rlp::{
        decode::{decode_rlp_item, get_item_with_prefix},
        structs::Encoder,
    };
    let raw = tx.encode_canonical_to_vec();
    let Some((cap, tip)) = caps else {
        return Ok(raw);
    };
    // Types 2, 3 and 4 share the chain ID, nonce, tip and cap prefix.
    // Retain the original encoded suffix, including access and authorization lists.
    let [kind @ 2..=4, body @ ..] = raw.as_slice() else {
        return Err("unexpected transaction type for gas caps".into());
    };
    let (true, fields, []) = decode_rlp_item(body)? else {
        return Err("invalid typed transaction envelope".into());
    };
    let (chain, fields) = get_item_with_prefix(fields)?;
    let (nonce, fields) = get_item_with_prefix(fields)?;
    let (_, fields) = get_item_with_prefix(fields)?;
    let (_, suffix) = get_item_with_prefix(fields)?;
    let mut encoded = vec![*kind];
    Encoder::new(&mut encoded)
        .encode_raw(chain)
        .encode_raw(nonce)
        .encode_field(&tip)
        .encode_field(&cap)
        .encode_raw(suffix)
        .finish();
    Ok(encoded)
}

impl Call {
    // Every direct call, estimate, access-list trial and trace pass gets
    // its own VM. Install the same full-width caps as in block simulation.
    pub(super) fn direct_call(vm: &mut Evm, input: Value) -> Result<GenericTransaction, Failure> {
        let call = simulation_call(input)?;
        vm.db.rpc_gas_caps = call.caps;
        vm.db.rpc_frame_tip = call.frame_tip;
        Ok(call.tx)
    }

    fn rpc_error(&self, code: i32, message: impl ToString) -> Failure {
        self.send(18, &code.to_be_bytes());
        message.to_string().into()
    }

    // Relocation is confined to this request's VM. Every explicitly overridden
    // address suppresses its normal precompile, including pure moves. A move
    // to another precompile is valid unless its destination is also overridden.
    fn configure_precompiles(&self, vm: &mut Evm, entries: &Value) -> Result<(), Failure> {
        use ethrex_common::{Address, types::Fork};
        use ethrex_vm::{PrecompileMoves, is_precompile};
        use std::collections::BTreeMap;
        let overridden: BTreeMap<Address, Option<Address>> =
            serde_json::from_value(entries.clone())?;
        let mut moves = Vec::new();
        for (&source, &target) in &overridden {
            if let Some(destination) = target {
                if !is_precompile(&source, Fork::Hegota, vm.vm_type)
                    || overridden.contains_key(&destination)
                {
                    return Err(self.rpc_error(-32000, "invalid precompile override"));
                }
                moves.push((source, destination));
            }
        }
        vm.set_precompile_moves(PrecompileMoves::from_parts(moves, overridden.into_keys()));
        Ok(())
    }

    // Infer the unsigned transaction envelope from call fields. The sender is
    // supplied separately to execute_tx_simulate and is never recovered.
    fn unsigned_tx(
        &self,
        mut call: GenericTransaction,
        nonce: u64,
        gas: u64,
        priced: bool,
        access: bool,
    ) -> Result<Transaction, Failure> {
        if call.is_frame() {
            let tx = call
                .to_frame_transaction(self.chain, nonce, U256::zero())
                .map_err(|e| self.rpc_error(-32602, e))?;
            return Ok(Transaction::FrameTransaction(tx));
        }
        call.nonce = Some(nonce);
        call.chain_id = Some(self.chain);
        call.gas = Some(gas);
        // Blob and set-code calls keep their typed envelope. A supplied
        // gasPrice sets both caps, as in eth-rattle and geth's ToMessage.
        // LEVM's generic conversion only defaults the fee cap to gasPrice.
        let blob = !call.blob_versioned_hashes.is_empty();
        if priced && (blob || call.authorization_list.is_some()) {
            let price = u64::try_from(call.gas_price)
                .map_err(|_| self.rpc_error(-32602, "typed gasPrice exceeds uint64"))?;
            call.max_fee_per_gas = Some(price);
            call.max_priority_fee_per_gas = Some(price);
        }
        if call.authorization_list.is_some() {
            if blob {
                return Err(self.rpc_error(-32602, "authorization list with blobs"));
            }
            call.r#type = TxType::EIP7702;
            Ok(Transaction::EIP7702Transaction(call.try_into()?))
        } else if blob {
            if matches!(call.to, TxKind::Create) {
                return Err(self.rpc_error(-32602, "blob transaction without recipient"));
            }
            call.r#type = TxType::EIP4844;
            Ok(Transaction::EIP4844Transaction(call.try_into()?))
        } else if priced && access {
            Ok(Transaction::EIP2930Transaction(EIP2930Transaction {
                chain_id: self.chain,
                nonce,
                gas_price: call.gas_price,
                gas_limit: gas,
                to: call.to,
                value: call.value,
                data: call.input,
                access_list: call
                    .access_list
                    .into_iter()
                    .map(|a| (a.address, a.storage_keys))
                    .collect(),
                ..Default::default()
            }))
        } else if priced {
            // A legacy RLP envelope needs a valid recovery byte even when
            // the simulated signature has r = s = 0 and no recovery occurs.
            Ok(Transaction::LegacyTransaction(LegacyTransaction {
                v: U256::from(27),
                nonce,
                gas_price: call.gas_price,
                gas,
                to: call.to,
                value: call.value,
                data: call.input,
                ..Default::default()
            }))
        } else {
            call.r#type = TxType::EIP1559;
            Ok(Transaction::EIP1559Transaction(call.try_into()?))
        }
    }

    // The C++ side sends the validated mapping outside the transaction
    // envelope. Tracing, access-list generation and every estimate trial
    // create a fresh VM, so each needs to install it before execution.
    pub(super) fn rpc_args(&self, vm: &mut Evm) -> Result<Value, Failure> {
        let args: Value =
            serde_json::from_slice(unsafe { slice::from_raw_parts(self.rpc, self.rpc_len) })?;
        if let Some(fee) = args.get("blobBaseFee") {
            vm.db.rpc_blob_base_fee = Some(serde_json::from_value(fee.clone())?);
        }
        if let Some(entries) = args.get("dispatch") {
            self.configure_precompiles(vm, entries)?;
        }
        Ok(args)
    }

    pub(super) fn simulate_block(&self, vm: &mut Evm, mut block: Block) -> Result<(), Failure> {
        let args = self.rpc_args(vm)?;
        let calls = args["calls"].as_array().ok_or("expected calls")?;
        let mut budget = args["budget"].as_u64().ok_or("missing gas budget")?;
        let validate = args["strict"]
            .as_bool()
            .ok_or("missing validation setting")?;
        // EIP-7708 already emits native transfer events. Additional synthetic
        // events would duplicate them and contaminate the receipts root.
        let config = SimTxConfig {
            validate,
            trace_transfers: false,
        };
        let h = &mut block.header;
        let base_fee = U256::from(h.base_fee_per_gas.unwrap_or_default());
        vm.enable_bal_recording();
        vm.set_bal_index(0);
        vm.apply_system_calls(h)?;
        let mut receipts = Vec::with_capacity(calls.len());
        let (mut regular, mut state, mut cumulative, mut blob_gas) = (0u64, 0u64, 0u64, 0u64);
        for (i, input) in calls.iter().enumerate() {
            vm.set_bal_index(u32::try_from(i + 1)?);
            let ParsedCall {
                tx: call,
                caps,
                frame_tip,
            } = simulation_call(input.clone()).map_err(|e| self.rpc_error(-32602, e))?;
            if call.chain_id.is_some_and(|id| id != self.chain) {
                return Err(self.rpc_error(-32000, "wrong chain id"));
            }
            // GenericTransaction defaults a missing blob list to []. Keep
            // an explicit empty list from silently becoming a non-blob call.
            if !call.is_frame()
                && call.blob_versioned_hashes.is_empty()
                && (input.get("blobVersionedHashes").is_some()
                    || call.max_fee_per_blob_gas.is_some())
            {
                return Err(self.rpc_error(-32000, "invalid blob fields"));
            }
            let sender = call.from;
            let nonce = match call.nonce {
                Some(n) => n,
                None => vm.get_account_nonce(sender)?,
            };
            // Strict EIP-8037 reservations cap only regular gas. Relaxed calls
            // may spend their entire allowance on execution.
            let left = h.gas_limit.saturating_sub(regular);
            let available = h.gas_limit.saturating_sub(state);
            let limit = if validate && left >= TX_MAX_GAS_LIMIT_AMSTERDAM {
                available
            } else {
                left.min(available)
            };
            let gas = call.gas.unwrap_or(limit);
            if !call.is_frame() && gas > limit {
                return Err(self.rpc_error(-38015, "block gas limit reached"));
            }
            let mut tx = self.unsigned_tx(
                call,
                nonce,
                gas.min(budget),
                input.get("gasPrice").is_some(),
                input.get("accessList").is_some(),
            )?;
            if let Some(tip) = frame_tip {
                let Transaction::FrameTransaction(frame) = &mut tx else {
                    return Err("unexpected frame tip on ordinary transaction".into());
                };
                frame.max_priority_fee_per_gas = tip;
            }
            let exceeds_block = match &tx {
                Transaction::FrameTransaction(frame) => {
                    frame.execution_reservation() > left || frame.total_frame_state_gas() > available
                }
                _ => tx.gas_limit() > limit,
            };
            if exceeds_block || tx.gas_limit() > budget {
                return Err(self.rpc_error(-38015, "frame gas exceeds block or request allowance"));
            }
            blob_gas += tx.blob_versioned_hashes().len() as u64 * u64::from(GAS_PER_BLOB);
            if blob_gas > u64::from(self.maximum) * u64::from(GAS_PER_BLOB) {
                return Err(self.rpc_error(-38015, "block blob gas limit reached"));
            }
            // Match Geth and native RPC ordering. Once the transaction fits
            // the block, check its fee cap before intrinsic gas and funds.
            // Relaxed free calls and EIP-8141 total budgets have separate rules.
            if !matches!(tx, Transaction::FrameTransaction(_)) {
                let cap = caps
                    .map(|(cap, _)| cap)
                    .or_else(|| tx.max_fee_per_gas())
                    .unwrap_or_else(|| tx.gas_price());
                if (validate || !cap.is_zero()) && cap < base_fee {
                    return Err(self.rpc_error(-38012, Invalid::InsufficientMaxFeePerGas));
                }
            }
            // The validated per-tuple identities are supplied only by the
            // block simulator and live for one transaction. Never derive
            // them from signature bytes or carry them across calls.
            if let Some(entries) = args["authorities"].get(i).filter(|v| !v.is_null()) {
                let list = tx
                    .authorization_list()
                    .ok_or("missing authorization list")?;
                let identities: Vec<Option<ethrex_common::Address>> =
                    serde_json::from_value(entries.clone())?;
                if identities.len() > list.len()
                    || identities.iter().zip(list).any(|(authority, tuple)| {
                        authority.is_some()
                            && !(tuple.y_parity.is_zero()
                                && tuple.r_signature.is_zero()
                                && tuple.s_signature.is_zero())
                    })
                {
                    return Err("invalid simulation authority mapping".into());
                }
                vm.db.rpc_authorities = identities;
            }
            vm.db.rpc_gas_caps = caps;
            let executed = vm.execute_tx_simulate(&tx, h, &mut cumulative, sender, &config);
            let authorities = std::mem::take(&mut vm.db.rpc_authorities);
            let mut report = match executed {
                Ok(r) => r,
                Err(SimulationTxError::Validation(mut err)) => {
                    // This diagnostic includes the unsigned transaction hash.
                    if let Invalid::TxMaxGasLimitExceeded { tx_hash, .. } = &mut err
                        && caps.is_some()
                    {
                        *tx_hash = ethrex_common::utils::keccak(&simulation_wire(&tx, caps)?);
                    }
                    let code = match err {
                        Invalid::InsufficientAccountFunds => -38014,
                        // No sender balance can cover gas * price above 2^256 - 1.
                        Invalid::GasLimitPriceProductOverflow
                            if !matches!(tx, Transaction::FrameTransaction(_)) =>
                        {
                            -38014
                        }
                        Invalid::InsufficientMaxFeePerGas
                        | Invalid::InsufficientMaxFeePerBlobGas { .. } => -38012,
                        Invalid::IntrinsicGasTooLow | Invalid::IntrinsicGasBelowFloorGasCost => {
                            -38013
                        }
                        Invalid::NonceMismatch { expected, actual } if actual < expected => -38010,
                        Invalid::NonceMismatch { .. } => -38011,
                        Invalid::NonceIsMax => -32603,
                        Invalid::InitcodeSizeExceeded { .. } => -38025,
                        Invalid::GasAllowanceExceeded { .. } => -38015,
                        _ => -32000,
                    };
                    return Err(self.rpc_error(code, err));
                }
                Err(SimulationTxError::Evm(err)) => return Err(err.into()),
            };
            // Refunds restore RPC allowance, never either block gas pool.
            budget = budget.saturating_sub(report.gas_spent);
            regular += report.gas_used.saturating_sub(report.state_gas_used);
            state += report.state_gas_used;
            let mut receipt = Receipt::new(
                tx.tx_type(),
                report.is_success(),
                cumulative,
                std::mem::take(&mut report.logs),
            );
            receipt.payer = report.payer_address;
            receipt.frame_receipts = report.frame_results.take().map(|frames| {
                frames
                    .into_iter()
                    .map(|(status, gas_used, state_gas_used, logs)| FrameReceipt {
                        status,
                        gas_used,
                        state_gas_used,
                        logs,
                    })
                    .collect()
            });
            let bloom = bloom_from_logs(&receipt.logs, &NativeCrypto);
            self.send(5, sender.as_bytes());
            self.send(6, &receipt.encode_inner_with_precomputed_bloom(bloom));
            self.send(7, bloom.as_bytes());
            // Match Besu's placeholder only in the simulated wire hash.
            if let Transaction::EIP7702Transaction(set_code) = &mut tx {
                for (tuple, authority) in set_code.authorization_list.iter_mut().zip(authorities) {
                    if authority.is_some() {
                        tuple.r_signature = U256::one();
                        tuple.s_signature = U256::one();
                    }
                }
            }
            self.send(15, &simulation_wire(&tx, caps)?);
            self.send(12, &report.output);
            // Apply the calldata floor to total pre-refund consumption.
            // gas_spent already includes the floor after refunds. The block
            // uses a different floor on regular gas alone.
            let peak = match (vm.db.rpc_pre_floor_gas.take(), &tx) {
                (_, Transaction::FrameTransaction(_)) | (None, _) => report.gas_used,
                (Some(gas), _) => gas.max(report.gas_spent),
            };
            let mut result = json!({"maxUsedGas":format!("0x{peak:x}")});
            if let TxResult::Revert(error) = report.result {
                result["error"] = if error.is_revert_opcode() {
                    json!({"code":3})
                } else {
                    json!({"code":-32015,"message":error.to_string()})
                };
            }
            self.send(17, &serde_json::to_vec(&result)?);
            receipts.push(receipt);
        }
        h.gas_used = regular.max(state);
        h.blob_gas_used = Some(blob_gas);
        vm.set_bal_index(u32::try_from(calls.len() + 1)?);
        if let Some(withdrawals) = &block.body.withdrawals {
            vm.process_withdrawals(withdrawals)?;
        }
        for request in vm.extract_requests(&receipts, h)? {
            self.send(4, &request.encode().0);
        }
        self.send(
            2,
            &vm.take_bal()
                .ok_or("missing simulation BAL")?
                .encode_to_vec(),
        );
        let mut totals = [0u8; 24];
        totals[..8].copy_from_slice(&h.gas_used.to_be_bytes());
        totals[8..16].copy_from_slice(&blob_gas.to_be_bytes());
        totals[16..].copy_from_slice(&budget.to_be_bytes());
        self.send(16, &totals);
        Ok(())
    }
}
