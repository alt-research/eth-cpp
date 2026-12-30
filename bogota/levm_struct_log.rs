// Included in the private LEVM opcode_tracer.rs. Execution-apis StructLog
// scopes storage by the executing account and excludes faulting accesses.
type RpcSlots = BTreeMap<ethrex_common::Address, Arc<BTreeMap<H256, H256>>>;

impl LevmOpcodeTracer {
    pub(crate) fn rpc_begin_storage(&mut self, address: ethrex_common::Address) {
        // Ethrex snapshots the proposed slot before executing the opcode.
        // Its Arc::make_mut leaves the last successful snapshot untouched.
        self.cumulative_storage = self.rpc_slots.as_ref().and_then(|m| m.get(&address)).cloned();
    }

    pub(crate) fn rpc_finish_step(
        &mut self,
        address: ethrex_common::Address,
        gas_cost: u64,
        error: Option<&crate::errors::VMError>,
    ) {
        let Some(step) = self.last_step_index.and_then(|i| self.logs.get_mut(i)) else {
            return;
        };
        // A successful REVERT rolls back the frame, but the instruction
        // completed and still owes its memory expansion charge.
        let fault = error.filter(|e| !(step.op == 0xfd && e.is_revert_opcode()));
        if fault.is_some() {
            step.storage = None;
        } else if let Some(slots) = &step.storage {
            // SLOAD/SSTORE never switch frames. Use the storage context (to),
            // including the caller's address under DELEGATECALL/CALLCODE.
            let accounts = self.rpc_slots.get_or_insert_with(Arc::default);
            Arc::make_mut(accounts).insert(address, Arc::clone(slots));
        }
        let refund_before = step.refund;
        let message = fault.map(ToString::to_string);
        self.finalize_step(if fault.is_some() { 0 } else { gas_cost }, refund_before, message.as_deref());
    }
}
