// Check the ranges and Snap/2 access lists captured by tests/snap.py against
// Geth's independent wire decoder, range prover and EIP-7928 codec.
package main

import (
	"encoding/json"
	"fmt"
	"io"
	"log"
	"os"

	"github.com/ethereum/go-ethereum/common"
	"github.com/ethereum/go-ethereum/core/types"
	"github.com/ethereum/go-ethereum/core/types/bal"
	"github.com/ethereum/go-ethereum/crypto"
	"github.com/ethereum/go-ethereum/eth/protocols/snap"
	"github.com/ethereum/go-ethereum/ethdb"
	"github.com/ethereum/go-ethereum/ethdb/memorydb"
	"github.com/ethereum/go-ethereum/rlp"
	"github.com/ethereum/go-ethereum/trie"
)

type exchange struct {
	Code              byte
	Request, Response []byte
	Invalid           bool
}

func verify(root common.Hash, start []byte, hashes []common.Hash, values [][]byte, nodes [][]byte) error {
	var proof ethdb.KeyValueReader
	if len(nodes) != 0 {
		db := memorydb.New()
		for _, raw := range nodes {
			if err := db.Put(crypto.Keccak256(raw), raw); err != nil {
				return err
			}
		}
		proof = db
	}
	keys := make([][]byte, len(hashes))
	for i := range hashes {
		keys[i] = hashes[i][:]
	}
	_, err := trie.VerifyRangeProof(root, start, keys, values, proof)
	return err
}

func decode(raw []byte, target any) {
	if err := rlp.DecodeBytes(raw, target); err != nil {
		log.Fatal(err)
	}
}

func main() {
	if len(os.Args) < 2 || len(os.Args) > 3 {
		log.Fatal("expected authenticated base root and optional block-to-BAL commitments")
	}
	root := common.HexToHash(os.Args[1])
	roots := make(map[common.Hash]common.Hash)
	expected := make(map[common.Hash]common.Hash)
	if len(os.Args) == 3 {
		if err := json.Unmarshal([]byte(os.Args[2]), &expected); err != nil {
			log.Fatal(err)
		}
	}
	verified := make(map[common.Hash]bool)
	in := json.NewDecoder(os.Stdin)
	var accounts, storage, invalid int
	for {
		var e exchange
		if err := in.Decode(&e); err == io.EOF {
			break
		} else if err != nil {
			log.Fatal(err)
		}
		var err error
		switch e.Code {
		case snap.GetAccessListsMsg:
			var req snap.GetAccessListsPacket
			var res snap.AccessListsPacket
			decode(e.Request, &req)
			decode(e.Response, &res)
			if req.ID != res.ID || req.Bytes != 2<<20 || len(req.Hashes) == 0 {
				log.Fatal("unexpected access list request")
			}
			items, decodeErr := res.AccessLists.Items()
			if decodeErr != nil {
				log.Fatal(decodeErr)
			}
			if len(items) > len(req.Hashes) {
				err = fmt.Errorf("unexpected extra access list")
				break
			}
			for i, item := range items {
				var list bal.BlockAccessList
				want, ok := expected[req.Hashes[i]]
				if !ok || crypto.Keccak256Hash(item) != want {
					err = fmt.Errorf("wrong access list for %v", req.Hashes[i])
					break
				}
				decode(item, &list)
				if list.Hash() != want {
					log.Fatal("access list failed Geth round trip")
				}
				if !e.Invalid {
					verified[req.Hashes[i]] = true
				}
			}
		case snap.GetAccountRangeMsg:
			var req snap.GetAccountRangePacket
			var res snap.AccountRangePacket
			decode(e.Request, &req)
			decode(e.Response, &res)
			if req.ID != res.ID || req.Root != root {
				log.Fatal("unexpected account request")
			}
			keys, values, unpackErr := res.Unpack()
			if unpackErr != nil {
				log.Fatal(unpackErr)
			}
			err = verify(root, req.Origin[:], keys, values, res.Proof)
			if err == nil {
				for _, acc := range res.Accounts {
					full, err := types.FullAccount(acc.Body)
					if err != nil {
						log.Fatal(err)
					}
					roots[acc.Hash] = full.Root
				}
				if len(res.Proof) != 0 {
					accounts++
				}
			}
		case snap.GetStorageRangesMsg:
			var req snap.GetStorageRangesPacket
			var res snap.StorageRangesPacket
			decode(e.Request, &req)
			decode(e.Response, &res)
			keys, values := res.Unpack()
			if req.ID != res.ID || req.Root != root || len(keys) == 0 || len(keys) > len(req.Accounts) {
				log.Fatal("unexpected storage request")
			}
			for i := range keys {
				target, ok := roots[req.Accounts[i]]
				if !ok {
					log.Fatal("unverified account")
				}
				var nodes [][]byte
				if i == len(keys)-1 {
					nodes = res.Proof
				}
				var origin common.Hash
				if i == 0 {
					origin = common.BytesToHash(req.Origin)
				}
				if err = verify(target, origin[:], keys[i], values[i], nodes); err != nil {
					break
				}
				if len(nodes) != 0 {
					storage++
				}
			}
		default:
			log.Fatal("unexpected captured packet")
		}
		if e.Invalid != (err != nil) {
			log.Fatalf("wrong packet verdict (invalid=%v, error=%v)", e.Invalid, err)
		}
		if err != nil {
			invalid++
		}
	}
	if accounts < 2 || storage < 2 || invalid < 3 {
		log.Fatalf("missing range tests: %d accounts, %d storage, %d invalid", accounts, storage, invalid)
	}
	if len(verified) != len(expected) {
		log.Fatalf("only verified %d of %d access lists", len(verified), len(expected))
	}
	fmt.Printf("Geth verified %d account pages, %d storage pages, %d access lists and rejected %d replies\n", accounts, storage, len(verified), invalid)
}
