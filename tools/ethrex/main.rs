// Shim for Ethrex's own stateless validator. The test corpus has a raw RLP
// block but JSON headers in Geth's order. Only convert the wire format here.
use ethrex_common::types::{
    Block, BlockHeader, ChainConfig, block_execution_witness::RpcExecutionWitness,
};
use ethrex_crypto::NativeCrypto;
use ethrex_guest_program::l1::validate_blocks_statelessly;
use ethrex_rlp::{decode::RLPDecode, encode::RLPEncode};
use serde::Deserialize;
use std::{env, fs, sync::Arc};

#[derive(Deserialize)]
struct Network {
    config: ChainConfig,
}

#[derive(Deserialize)]
struct Input<'a> {
    #[serde(borrow)]
    block: &'a str,
    witness: Witness,
}

#[derive(Deserialize)]
struct Witness {
    headers: Vec<BlockHeader>,
    #[serde(with = "ethrex_common::serde_utils::bytes::vec")]
    state: Vec<bytes::Bytes>,
    #[serde(with = "ethrex_common::serde_utils::bytes::vec")]
    codes: Vec<bytes::Bytes>,
}

fn main() -> Result<(), Box<dyn std::error::Error>> {
    let network: Network = serde_json::from_str(include_str!("genesis.json"))?;
    let crypto = Arc::new(NativeCrypto);
    for path in env::args().skip(1) {
        let data = fs::read(&path)?;
        let Input {
            block,
            witness:
                Witness {
                    headers,
                    state,
                    codes,
                },
        } = serde_json::from_slice(&data)?;
        let block = Block::decode(&hex::decode(
            block.strip_prefix("0x").ok_or("expected hex")?,
        )?)?;
        let mut parent = block.header.parent_hash;
        for h in headers.iter().rev() {
            if h.hash() != parent {
                return Err(format!("disconnected witness in {path}").into());
            }
            parent = h.parent_hash;
        }
        let rpc = RpcExecutionWitness {
            state,
            codes,
            keys: vec![],
            headers: headers
                .iter()
                .map(RLPEncode::encode_to_vec)
                .map(Into::into)
                .collect(),
        };
        let witness = rpc
            .into_execution_witness(
                network.config,
                block.header.number,
                &headers,
                crypto.as_ref(),
            )
            .map_err(|e| format!("witness: {e:?}"))?;
        validate_blocks_statelessly(std::slice::from_ref(&block), witness, crypto.clone())
            .map_err(|e| format!("execution: {e:?}"))?;
        println!(
            "{} {:#x} is valid, with {} gas",
            block.header.number,
            block.hash(),
            block.header.gas_used
        );
    }
    Ok(())
}
