// Independent EIP-1186 test oracle. Build from the pinned Go Ethereum checkout.
package main

import (
	"encoding/json"
	"fmt"
	"math/big"
	"os"

	"github.com/ethereum/go-ethereum/common"
	"github.com/ethereum/go-ethereum/common/hexutil"
	"github.com/ethereum/go-ethereum/core/types"
	"github.com/ethereum/go-ethereum/crypto"
	"github.com/ethereum/go-ethereum/ethdb/memorydb"
	"github.com/ethereum/go-ethereum/rlp"
	"github.com/ethereum/go-ethereum/trie"
)

type proof struct {
	Address      common.Address
	Nonce        hexutil.Uint64
	Balance      hexutil.Big
	StorageHash  common.Hash
	CodeHash     common.Hash
	AccountProof []hexutil.Bytes
	StorageProof []struct {
		Key   string
		Value hexutil.Big
		Proof []hexutil.Bytes
	}
}

func lookup(root common.Hash, key []byte, nodes []hexutil.Bytes) ([]byte, error) {
	if root == types.EmptyRootHash && len(nodes) == 0 {
		return nil, nil
	}
	db := memorydb.New()
	defer db.Close()
	for _, raw := range nodes {
		if err := db.Put(crypto.Keccak256(raw), raw); err != nil {
			return nil, err
		}
	}
	return trie.VerifyProof(root, crypto.Keccak256(key), db)
}

func check(root common.Hash, p proof) error {
	raw, err := lookup(root, p.Address[:], p.AccountProof)
	if err != nil {
		return err
	}
	account := types.NewEmptyStateAccount()
	if raw != nil {
		if err := rlp.DecodeBytes(raw, account); err != nil {
			return err
		}
	}
	if raw == nil {
		if p.CodeHash != (common.Hash{}) || p.StorageHash != (common.Hash{}) {
			return fmt.Errorf("nonzero roots in absent account")
		}
		p.CodeHash, p.StorageHash = types.EmptyCodeHash, types.EmptyRootHash
	}
	if account.Nonce != uint64(p.Nonce) || account.Balance.ToBig().Cmp(p.Balance.ToInt()) != 0 ||
		account.Root != p.StorageHash || common.BytesToHash(account.CodeHash) != p.CodeHash {
		return fmt.Errorf("account differs from proof")
	}
	for _, slot := range p.StorageProof {
		if len(slot.Key) < 3 || len(slot.Key) > 66 || slot.Key[:2] != "0x" {
			return fmt.Errorf("invalid slot key")
		}
		n, ok := new(big.Int).SetString(slot.Key[2:], 16)
		if !ok || n.Sign() < 0 {
			return fmt.Errorf("invalid slot key")
		}
		key := common.BigToHash(n)
		raw, err = lookup(account.Root, key[:], slot.Proof)
		if err != nil {
			return err
		}
		var value big.Int
		if raw != nil {
			if err := rlp.DecodeBytes(raw, &value); err != nil {
				return err
			}
		}
		if value.Cmp(slot.Value.ToInt()) != 0 {
			return fmt.Errorf("slot %s differs from proof", slot.Key)
		}
	}
	return nil
}

func main() {
	var data struct {
		StateRoot common.Hash
		Proofs    []proof
	}
	if err := json.NewDecoder(os.Stdin).Decode(&data); err != nil || len(data.Proofs) == 0 {
		fmt.Fprintln(os.Stderr, "expected a state root and proofs")
		os.Exit(2)
	}
	for _, p := range data.Proofs {
		if err := check(data.StateRoot, p); err != nil {
			fmt.Fprintln(os.Stderr, err)
			os.Exit(1)
		}
	}
}
