// Included by the private LEVM vm.rs. This observer only changes opcode
// records on Reth gas requests. It leaves both gas meters and dispatch alone.
#[derive(Default)]
struct OpcodeGasObserver {
    // Index of each parent's pending CALL/CREATE step and free stipend.
    parents: Vec<(usize, u64)>,
    spill: u64,
}

impl OpcodeGasObserver {
    fn step(&mut self, vm: &mut VM<'_>, error: Option<&VMError>) {
        let tracer = &mut vm.opcode_tracer;
        let Some(index) = tracer.last_step_index else {
            return;
        };
        let Some(step) = tracer.logs.get(index) else {
            return;
        };
        if let Some(VMError::ExceptionalHalt(reason)) = error {
            // evm2-inspectors charges the full remainder on an ordinary
            // OOG. The EIP-2200 reentrancy sentry fails before charging.
            // Stack and static-mode checks happen after the fixed debit.
            tracer.last_opcode_gas_cost = match reason {
                ExceptionalHalt::OutOfGas if step.op == 0x55 && step.gas <= 2300 => Some(0),
                ExceptionalHalt::OutOfGas => Some(step.gas),
                ExceptionalHalt::StackOverflow
                | ExceptionalHalt::StackUnderflow
                | ExceptionalHalt::OpcodeNotAllowedInStaticContext
                | ExceptionalHalt::InvalidJump => tracer
                    .cfg
                    .opcode_prices
                    .as_deref()
                    .and_then(|prices| prices.get(usize::from(step.op)))
                    .map(|price| step.gas.min(u64::from(*price))),
                _ => tracer.last_opcode_gas_cost,
            };
        } else if step.depth as usize == vm.call_frames.len() {
            // The handler switched to the child. Wait for the resumed parent
            // so state gas borrowed and returned on a rollback nets to zero.
            let stipend =
                if matches!(step.op, 0xf1 | 0xf2) && !vm.current_call_frame.msg_value.is_zero() {
                    crate::gas_cost::CALL_POSITIVE_VALUE_STIPEND
                } else {
                    0
                };
            self.parents.push((index, stipend));
        } else if step.op == 0xf1
            && let Some(cost) = tracer.last_opcode_gas_cost.as_mut()
        {
            // Precompiles and light failures finish inline. The handler
            // supplies the cost without the grant. Add only the net spill.
            *cost = cost
                .saturating_add(vm.state_gas_spill)
                .saturating_sub(self.spill);
        }
    }

    fn returned(&mut self, vm: &mut VM<'_>, spent: u64) {
        if let Some(&(index, stipend)) = self.parents.last()
            && let Some(step) = vm.opcode_tracer.logs.get_mut(index)
            && step.depth as usize == vm.call_frames.len() + 1
        {
            let remaining = u64::try_from(vm.current_call_frame.gas_remaining).unwrap_or(0);
            step.gas_cost = step
                .gas
                .saturating_sub(remaining)
                .saturating_add(stipend)
                .saturating_sub(spent);
            self.parents.pop();
        }
    }
}
