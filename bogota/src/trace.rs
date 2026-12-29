//! Fork-specific trace execution against the LEVM parent view.
use super::Call;
use ethrex_common::{U256, types::Block};
use ethrex_crypto::NativeCrypto;
use ethrex_vm::Evm;
use std::{io, slice};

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
    ) -> Result<std::collections::BTreeMap<usize, (u64, bool)>, Box<dyn std::error::Error>> {
        use ethrex_common::types::Transaction;
        let mut result = std::collections::BTreeMap::new();
        if let Some(tx) = call {
            if tx.is_frame() {
                let mut vm = vm.clone();
                let nonce = vm.get_account_nonce(tx.from)?;
                let frame = tx.to_frame_transaction(self.chain, nonce, U256::zero())?;
                let report = vm
                    .execute_tx_simulate(
                        &Transaction::FrameTransaction(frame),
                        &block.header,
                        &mut 0,
                        tx.from,
                        &Default::default(),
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
                vm.rerun_block(block, Some(0))?;
                for (i, tx) in txs.iter().enumerate().take(end + 1) {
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
        use ethrex_vm::tracing::OpcodeTracerConfig;

        let args: serde_json::Value =
            serde_json::from_slice(unsafe { slice::from_raw_parts(self.rpc, self.rpc_len) })?;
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
        let usage = if tracer == "callTracer" || tracer.is_empty() {
            self.frame_usage(vm, block, call.as_ref(), index)?
        } else {
            Default::default()
        };
        let mut buffer = TraceBuffer {
            bytes: Vec::new(),
            remaining: 32usize << 20,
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
                .trace_block_calls(block, only_top, with_log)?
                .into_iter()
                .enumerate()
            {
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
        if call.is_none() {
            // Replay the pre-block system calls and any preceding transactions
            // against the parent trie. Never consume the target's post-state.
            vm.rerun_block(block, Some(0))?;
            let mut cumulative = 0;
            for tx in block.body.transactions.iter().take(start) {
                let (receipt, _) = vm.execute_tx(
                    tx,
                    &block.header,
                    &mut cumulative,
                    tx.sender(&NativeCrypto)?,
                )?;
                log_base += receipt.logs.len() as u64;
            }
        }
        for i in start..end {
            match tracer {
                "callTracer" => {
                    let frames = if let Some(tx) = &call {
                        vm.trace_call_calls(&block.header, tx, only_top, with_log, 0)?
                    } else {
                        vm.trace_tx_calls(block, i, only_top, with_log, log_base)?
                    };
                    serde_json::to_writer(&mut buffer, &call_result(i, frames)?)?;
                }
                "prestateTracer" => {
                    let result = if let Some(tx) = &call {
                        vm.trace_call_prestate(&block.header, tx, diff, empty)?
                    } else {
                        vm.trace_tx_prestate(block, i, diff, empty)?
                    };
                    match result {
                        PrestateResult::Prestate(state) => {
                            serde_json::to_writer(&mut buffer, &state)?
                        }
                        PrestateResult::Diff(state) => serde_json::to_writer(&mut buffer, &state)?,
                    }
                }
                "" => {
                    let mut cfg: OpcodeTracerConfig = serde_json::from_value(opts.clone())?;
                    let cap = if cfg.enable_memory || cfg.enable_return_data {
                        64
                    } else {
                        4096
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
                        vm.trace_call_opcodes(&block.header, tx, cfg)?
                    } else {
                        vm.trace_tx_opcodes(block, i, cfg)?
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
