//! Fork-specific trace execution against the LEVM parent view.
use super::Call;
use ethrex_common::{U256, types::Block};
use ethrex_crypto::NativeCrypto;
use ethrex_vm::{Evm, tracing::OpcodeTracerConfig};
use std::io;

// Charge UTF-8 bytes while serializing, including cumulative storage and
// memory snapshots. Reuse one transaction buffer across a block trace.
struct TraceBuffer {
    bytes: Vec<u8>,
    remaining: usize,
}
impl io::Write for TraceBuffer {
    fn write(&mut self, bytes: &[u8]) -> io::Result<usize> {
        self.remaining = self
            .remaining
            .checked_sub(bytes.len())
            .ok_or_else(|| io::Error::other("trace output limit"))?;
        self.bytes.extend_from_slice(bytes);
        Ok(bytes.len())
    }
    fn flush(&mut self) -> io::Result<()> {
        Ok(())
    }
}
impl TraceBuffer {
    fn emit(&mut self, call: &Call) {
        call.send(14, &self.bytes);
        self.bytes.clear();
    }
}

const STEP_LIMIT: usize = 4096;
const PREIMAGES: &str = "keccak256PreimageTracer";

// LEVM has no separate no-op hook. Execute in the usual trace mode,
// retain one step without snapshots, then discard the result.
fn minimal_trace() -> OpcodeTracerConfig {
    OpcodeTracerConfig {
        disable_stack: true,
        disable_storage: true,
        limit: 1,
        ..Default::default()
    }
}

// LEVM snapshots either every instruction or none. Scan stack operands
// first, then copy memory only for transactions with a live range to read.
// Keep one independent cursor through the block, including system calls
// and any transaction prefix already applied by the request owner.
struct Preimages {
    replay: Evm,
    next: usize,
}

impl Preimages {
    fn collect(
        &mut self,
        vm: &mut Evm,
        block: &Block,
        call: Option<&ethrex_common::types::GenericTransaction>,
        index: usize,
        cancel: &(dyn Fn() -> bool + Sync),
        buffer: &mut TraceBuffer,
    ) -> Result<(), Box<dyn std::error::Error>> {
        use ethrex_common::{serde_utils::encode_hex_prefixed, utils::keccak};
        use std::collections::{BTreeMap, btree_map::Entry};

        const MEMORY_LIMIT: u64 = 32 << 20;
        let trace = |vm: &mut Evm, cfg| match call {
            Some(tx) => vm.trace_call_opcodes_with_cancel(&block.header, tx, cfg, Some(cancel)),
            None => vm.trace_tx_opcodes_with_cancel(block, index, cfg, Some(cancel)),
        };
        let scan = trace(
            vm,
            OpcodeTracerConfig {
                disable_storage: true,
                limit: STEP_LIMIT + 1,
                ..Default::default()
            },
        )?;
        if cancel() {
            return Err("execution timeout".into());
        }
        if scan.steps.len() > STEP_LIMIT {
            return Err("trace exceeds step budget".into());
        }
        let mut reads = Vec::new();
        let mut memory_work = 0u64;
        let mut last_live = None;
        for (i, step) in scan.steps.iter().enumerate() {
            // The collector visits memory even after its output limit.
            memory_work = memory_work.saturating_add(step.mem_size);
            if step.op != 0x20 {
                continue;
            }
            let Some([.., length, offset]) = step.stack.as_deref() else {
                continue;
            };
            // Geth skips ranges requiring more than 1 MiB of zero padding.
            let ceiling = U256::from(step.mem_size) + U256::from(1 << 20);
            if *offset > ceiling || *length > ceiling - *offset {
                continue;
            }
            let offset = usize::try_from(*offset)?;
            let length = usize::try_from(*length)?;
            let live = length.min(usize::try_from(step.mem_size)?.saturating_sub(offset));
            if live > 0 {
                last_live = Some(i);
            }
            reads.push((i, offset, length, live));
        }
        drop(scan);
        let memory = if let Some(last) = last_live {
            if memory_work > MEMORY_LIMIT {
                return Err("trace exceeds memory snapshot budget".into());
            }
            // Transactions with no reads need no memory pass. Advance
            // through them only if a later transaction needs a snapshot.
            while self.next < index {
                if cancel() {
                    return Err("execution timeout".into());
                }
                self.replay.trace_tx_opcodes_with_cancel(
                    block,
                    self.next,
                    minimal_trace(),
                    Some(cancel),
                )?;
                self.next += 1;
            }
            if cancel() {
                return Err("execution timeout".into());
            }
            let result = trace(
                &mut self.replay,
                OpcodeTracerConfig {
                    disable_stack: true,
                    disable_storage: true,
                    enable_memory: true,
                    limit: last + 1,
                    ..Default::default()
                },
            )?;
            self.next = index + 1;
            Some(result)
        } else {
            None
        };

        let mut input = Vec::new();
        let mut result = BTreeMap::new();
        // Compact nonempty maps use 74 bytes per digest plus hex data
        // and one final byte. Bound allocations before serialization.
        let mut room = buffer.remaining.saturating_sub(1);
        for (i, offset, length, live) in reads {
            if cancel() {
                return Err("execution timeout".into());
            }
            if length > buffer.remaining / 2 {
                return Err("trace exceeds response budget".into());
            }
            input.clear();
            input.reserve(length);
            if live > 0 {
                let chunks = memory
                    .as_ref()
                    .and_then(|trace| trace.steps.get(i))
                    .filter(|step| step.op == 0x20)
                    .and_then(|step| step.memory.as_deref())
                    .ok_or("missing KECCAK256 memory snapshot")?;
                input.extend(
                    chunks
                        .iter()
                        .skip(offset / 32)
                        .flat_map(|chunk| chunk.0.iter().copied())
                        .skip(offset % 32)
                        .take(live),
                );
                if input.len() != live {
                    return Err("short KECCAK256 memory snapshot".into());
                }
            }
            input.resize(length, 0);
            if let Entry::Vacant(entry) = result.entry(keccak(&input)) {
                room = room
                    .checked_sub(74 + 2 * length)
                    .ok_or("trace exceeds response budget")?;
                entry.insert(encode_hex_prefixed(&input));
            }
        }
        serde_json::to_writer(buffer, &result)?;
        Ok(())
    }
}

impl Call {
    // LEVM's frame runner bypasses the legacy VM finalizer that populates
    // the top-level trace gas and status. Obtain those values from the
    // execution report in an isolated copy of the same pre-state.
    fn frame_usage(
        &self,
        vm: &Evm,
        block: &Block,
        call: Option<&ethrex_common::types::GenericTransaction>,
        index: Option<usize>,
        cancel: &(dyn Fn() -> bool + Sync),
    ) -> Result<std::collections::BTreeMap<usize, (u64, bool)>, Box<dyn std::error::Error>> {
        use ethrex_common::types::Transaction;
        let mut result = std::collections::BTreeMap::new();
        if let Some(tx) = call {
            if tx.is_frame() {
                let mut vm = vm.clone();
                let nonce = vm.get_account_nonce(tx.from)?;
                let frame = tx.to_frame_transaction(self.chain, nonce, U256::zero())?;
                let report = vm
                    .execute_tx_simulate_with_cancel(
                        &Transaction::FrameTransaction(frame),
                        &block.header,
                        &mut 0,
                        tx.from,
                        &Default::default(),
                        Some(cancel),
                    )
                    .map_err(|e| format!("frame simulation: {e:?}"))?;
                result.insert(0, (report.gas_spent, report.is_success()));
            }
        } else {
            let txs = &block.body.transactions;
            let last = txs.iter().enumerate().rfind(|(i, tx)| {
                index.is_none_or(|target| target == *i)
                    && matches!(tx, Transaction::FrameTransaction(_))
            });
            if let Some((end, _)) = last {
                let mut vm = vm.clone();
                if self.mode != Self::PARITY {
                    vm.rerun_block_with_cancel(block, Some(0), Some(cancel))?;
                }
                for (i, tx) in txs.iter().enumerate().take(end + 1) {
                    if cancel() {
                        return Err("execution timeout".into());
                    }
                    let (_, report) =
                        vm.execute_tx(tx, &block.header, &mut 0, tx.sender(&NativeCrypto)?)?;
                    if matches!(tx, Transaction::FrameTransaction(_)) {
                        result.insert(i, (report.gas_spent, report.is_success()));
                    }
                }
            }
        }
        Ok(result)
    }

    pub(super) fn trace(
        &self,
        vm: &mut Evm,
        block: &Block,
    ) -> Result<(), Box<dyn std::error::Error>> {
        use ethrex_common::{
            tracing::{PrestateResult, StructLoggerEmit, StructLoggerResult},
            types::GenericTransaction,
        };

        let started = std::time::Instant::now();
        let args = self.rpc_args(vm)?;
        // The C++ request owner supplies the remaining time on each entry,
        // including separate prestate and call tree passes for a mux trace.
        let nanos = args["timeoutNanos"]
            .as_u64()
            .ok_or("missing trace timeout")?;
        let cancel = || nanos != 0 && started.elapsed().as_nanos() >= u128::from(nanos);
        let opts = &args["options"];
        let tracer = opts["tracer"].as_str().unwrap_or("");
        let flag = |key: &str| opts["tracerConfig"][key].as_bool().unwrap_or(false);
        let only_top = flag("onlyTopCall");
        let with_log = flag("withLog");
        let diff = flag("diffMode");
        let empty = !diff && flag("includeEmpty");
        let call: Option<GenericTransaction> = args
            .get("call")
            .map(|v| serde_json::from_value(v.clone()))
            .transpose()?;
        let index = args["index"].as_u64().map(|i| i as usize);
        let opcode_prices = args
            .get("opcodeGas")
            .map(|value| serde_json::from_value::<Vec<u16>>(value.clone()))
            .transpose()?
            .map(std::sync::Arc::<[u16]>::from);
        let opcode_gas = opcode_prices.is_some();
        let usage = if !opcode_gas && (tracer == "callTracer" || tracer.is_empty()) {
            self.frame_usage(vm, block, call.as_ref(), index, &cancel)?
        } else {
            Default::default()
        };
        let mut buffer = TraceBuffer {
            bytes: Vec::new(),
            remaining: if self.mode == Self::PARITY || tracer == PREIMAGES || opcode_gas {
                args["maxBytes"]
                    .as_u64()
                    .ok_or("missing trace budget")?
                    .min(32 << 20) as usize
            } else {
                32usize << 20
            },
        };
        let call_result = |i: usize,
                           frames: ethrex_common::tracing::CallTrace|
         -> Result<_, Box<dyn std::error::Error>> {
            let mut root = frames.into_iter().next().ok_or("empty call trace")?;
            if let Some(&(spent, _)) = usage.get(&i) {
                root.gas_used = spent;
            }
            Ok(root)
        };
        // The block tracer tracks the absolute log index even when onlyTopCall
        // suppresses descendant frames in the returned tree.
        if tracer == "callTracer" && index.is_none() && call.is_none() {
            for (i, (_, frames)) in vm
                .trace_block_calls_with_cancel(block, only_top, with_log, Some(&cancel))?
                .into_iter()
                .enumerate()
            {
                if cancel() {
                    return Err("execution timeout".into());
                }
                serde_json::to_writer(&mut buffer, &call_result(i, frames)?)?;
                buffer.emit(self);
            }
            return Ok(());
        }
        let start = index.unwrap_or(0);
        let end = if call.is_some() || index.is_some() {
            start + 1
        } else {
            block.body.transactions.len()
        };
        let mut log_base = 0;
        // Parity starts at the actual transaction pre-state, including the
        // block-start system calls for historical replays. A raw transaction
        // or call sequence instead starts at the selected post-state.
        if call.is_none() && self.mode != Self::PARITY {
            // Replay the pre-block system calls and any preceding transactions
            // against the parent trie. Never consume the target's post-state.
            vm.rerun_block_with_cancel(block, Some(0), Some(&cancel))?;
            let mut cumulative = 0;
            for tx in block.body.transactions.iter().take(start) {
                if cancel() {
                    return Err("execution timeout".into());
                }
                let (receipt, _) = vm.execute_tx(
                    tx,
                    &block.header,
                    &mut cumulative,
                    tx.sender(&NativeCrypto)?,
                )?;
                log_base += receipt.logs.len() as u64;
            }
        }
        let mut preimages = (tracer == PREIMAGES).then(|| Preimages {
            replay: vm.clone(),
            next: start,
        });
        for i in start..end {
            if cancel() {
                return Err("execution timeout".into());
            }
            match tracer {
                "" if opcode_gas => {
                    // No stack, storage or memory snapshots for a gas report.
                    // Retain one extra step to detect truncated transactions.
                    let result = vm.trace_tx_opcodes_with_cancel(
                        block,
                        i,
                        OpcodeTracerConfig {
                            opcode_prices: opcode_prices.clone(),
                            limit: STEP_LIMIT + 1,
                            ..minimal_trace()
                        },
                        Some(&cancel),
                    )?;
                    if result.steps.len() > STEP_LIMIT {
                        return Err("trace exceeds step budget".into());
                    }
                    let mut totals = [(0u64, 0u64); 256];
                    for step in result.steps {
                        let entry = &mut totals[usize::from(step.op)];
                        entry.0 += 1;
                        entry.1 = entry
                            .1
                            .checked_add(step.gas_cost)
                            .ok_or("opcode gas overflow")?;
                    }
                    // Use numeric opcodes on the private interface so both
                    // VMs share the exact same public opcode table.
                    let rows: Vec<_> = totals
                        .into_iter()
                        .enumerate()
                        .filter(|(_, (n, _))| *n != 0)
                        .map(|(op, (n, gas))| (op, n, gas))
                        .collect();
                    serde_json::to_writer(&mut buffer, &rows)?;
                }
                PREIMAGES => {
                    preimages
                        .as_mut()
                        .ok_or("missing preimage tracer")?
                        .collect(vm, block, call.as_ref(), i, &cancel, &mut buffer)?;
                }
                "callTracer" => {
                    let frames = if let Some(tx) = &call {
                        vm.trace_call_calls_with_cancel(
                            &block.header,
                            tx,
                            only_top,
                            with_log,
                            0,
                            Some(&cancel),
                        )?
                    } else {
                        vm.trace_tx_calls_with_cancel(
                            block,
                            i,
                            only_top,
                            with_log,
                            log_base,
                            Some(&cancel),
                        )?
                    };
                    serde_json::to_writer(&mut buffer, &call_result(i, frames)?)?;
                }
                "prestateTracer" => {
                    let result = if let Some(tx) = &call {
                        vm.trace_call_prestate_with_cancel(
                            &block.header,
                            tx,
                            diff,
                            empty,
                            Some(&cancel),
                        )?
                    } else {
                        vm.trace_tx_prestate_with_cancel(block, i, diff, empty, Some(&cancel))?
                    };
                    match result {
                        PrestateResult::Prestate(state) => {
                            serde_json::to_writer(&mut buffer, &state)?
                        }
                        PrestateResult::Diff(state) => serde_json::to_writer(&mut buffer, &state)?,
                    }
                }
                "noopTracer" => {
                    let cfg = minimal_trace();
                    if let Some(tx) = &call {
                        vm.trace_call_opcodes_with_cancel(&block.header, tx, cfg, Some(&cancel))?;
                    } else {
                        vm.trace_tx_opcodes_with_cancel(block, i, cfg, Some(&cancel))?;
                    }
                    io::Write::write_all(&mut buffer, b"{}")?;
                }
                "" => {
                    let mut cfg: OpcodeTracerConfig = serde_json::from_value(opts.clone())?;
                    let cap = if cfg.enable_memory || cfg.enable_return_data {
                        64
                    } else {
                        STEP_LIMIT
                    };
                    if cfg.limit == 0 || cfg.limit > cap {
                        cfg.limit = cap + 1;
                    }
                    let fields = StructLoggerEmit {
                        mem_size: cfg.enable_memory,
                        return_data: cfg.enable_return_data,
                        refund: false,
                    };
                    let mut result = if let Some(tx) = &call {
                        vm.trace_call_opcodes_with_cancel(&block.header, tx, cfg, Some(&cancel))?
                    } else {
                        vm.trace_tx_opcodes_with_cancel(block, i, cfg, Some(&cancel))?
                    };
                    if let Some(&(spent, success)) = usage.get(&i) {
                        result.gas_used = spent;
                        result.pass = success;
                    }
                    if result.steps.len() > cap {
                        return Err("trace exceeds step budget".into());
                    }
                    serde_json::to_writer(
                        &mut buffer,
                        &StructLoggerResult {
                            result: &result,
                            emit: fields,
                        },
                    )?;
                }
                _ => return Err("unsupported LEVM tracer".into()),
            }
            buffer.emit(self);
        }
        Ok(())
    }
}
