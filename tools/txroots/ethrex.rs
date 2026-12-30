// Ethrex's serial transaction-root path, starting after canonical serialization.
// See crates/common/types/block.rs in the pinned source for the 16-leaf batches.
use ethrex_crypto::{Crypto, NativeCrypto};
use ethrex_trie::{EMPTY_TRIE_HASH, NodeHash, OrderedTrie};
use serde_json::Value;
use std::{env, io, time::Instant};

struct Block {
    root: [u8; 32],
    transactions: Vec<Vec<u8>>,
}

fn root(transactions: &[Vec<u8>], crypto: &dyn Crypto) -> [u8; 32] {
    if transactions.is_empty() {
        return EMPTY_TRIE_HASH.0;
    }
    const BATCH: usize = 16;
    let trie = OrderedTrie::new(transactions.len());
    let mut leaves = vec![NodeHash::default(); transactions.len()];
    let mut scratch = Vec::with_capacity(4096);
    let mut ranges = [(0, 0); BATCH];
    for (chunk, (txs, out)) in transactions
        .chunks(BATCH)
        .zip(leaves.chunks_mut(BATCH))
        .enumerate()
    {
        scratch.clear();
        for (i, tx) in txs.iter().enumerate() {
            let start = scratch.len();
            trie.append_leaf_into(chunk * BATCH + i, tx, &mut scratch);
            ranges[i] = (start, scratch.len());
        }
        OrderedTrie::hash_encoded_leaves(&scratch, &ranges[..txs.len()], out, crypto);
    }
    trie.root(&leaves, crypto).0
}

fn decode(value: &Value) -> Vec<u8> {
    let bytes = hex::decode(value.as_str().unwrap().strip_prefix("0x").unwrap()).unwrap();
    assert!(!bytes.is_empty(), "empty transaction");
    bytes
}

fn main() {
    let args: Vec<_> = env::args().collect();
    if args.len() == 2 && args[1] == "--batch" {
        println!("{}", NativeCrypto.supports_keccak256_batch());
        return;
    }
    assert_eq!(args.len(), 3);
    let warmup: usize = args[1].parse().unwrap();
    let passes: usize = args[2].parse().unwrap();
    assert!(warmup > 0 && passes > 0);
    let input: Vec<Value> = serde_json::from_reader(io::stdin().lock()).unwrap();
    let blocks: Vec<_> = input
        .iter()
        .map(|row| Block {
            root: decode(&row["root"]).try_into().unwrap(),
            transactions: row["txs"].as_array().unwrap().iter().map(decode).collect(),
        })
        .collect();
    assert!(!blocks.is_empty());
    let run = |count| {
        for _ in 0..count {
            for b in &blocks {
                assert_eq!(
                    root(&b.transactions, &NativeCrypto),
                    b.root,
                    "transaction root mismatch"
                );
            }
        }
    };
    run(warmup);
    let start = Instant::now();
    run(passes);
    println!("{}", start.elapsed().as_nanos());
}
