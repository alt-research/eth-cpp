// Included by the private LEVM vm.rs. These operands belong to the RPC,
// outside the revertible warm set, BAL and transaction journal.
impl VM<'_> {
    #[cold]
    fn rpc_observe_access(&mut self, opcode: u8) {
        use crate::{opcodes::Opcode, utils::word_to_address};
        use ethrex_common::utils::u256_to_h256;

        let Some(accesses) = self.rpc_accesses.as_deref_mut() else {
            return;
        };
        let frame = &self.current_call_frame;
        // Like Geth's OnOpcode, observe a named account or slot even when
        // the instruction runs out of gas before it can read the database.
        let address = match (Opcode::from(opcode), frame.stack.as_slice()) {
            (Opcode::SLOAD | Opcode::SSTORE, &[key, ..]) => {
                accesses
                    .entry(frame.to)
                    .or_default()
                    .insert(u256_to_h256(key));
                return;
            }
            (
                Opcode::BALANCE
                | Opcode::EXTCODESIZE
                | Opcode::EXTCODECOPY
                | Opcode::EXTCODEHASH
                | Opcode::SELFDESTRUCT,
                &[address, ..],
            ) => address,
            (
                Opcode::CALL | Opcode::CALLCODE | Opcode::DELEGATECALL | Opcode::STATICCALL,
                &[_, address, _, _, _, ..],
            ) => address,
            _ => return,
        };
        accesses.entry(word_to_address(address)).or_default();
    }
}
