package main

import (
	"bytes"
	"fmt"
	"math/big"
	"os"
	"path/filepath"
	"testing"

	"github.com/ethereum/go-ethereum/common"
	"github.com/ethereum/go-ethereum/core/types"
	"github.com/ethereum/go-ethereum/internal/era/execdb"
	"github.com/ethereum/go-ethereum/params"
	"github.com/ethereum/go-ethereum/rlp"
)

// Synthetic archive-format test only. The first file has an accumulator
// over one PoW header and stores TD for both headers. The next has no TD.
func TestTransitionERE(t *testing.T) {
	var want, got bytes.Buffer
	var parent common.Hash
	s := stream{out: &got}
	for i, count := range []int{2, 1} {
		path := filepath.Join(t.TempDir(), "roundtrip.ere")
		f, err := os.Create(path)
		if err != nil {
			t.Fatal(err)
		}
		w := execdb.NewBuilder(f)
		for j := 0; j < count; j++ {
			n := uint64(firstPoSBlock - 1 + 2*i + j)
			h := &types.Header{Number: new(big.Int).SetUint64(n), ParentHash: parent, Difficulty: new(big.Int),
				UncleHash: types.EmptyUncleHash, TxHash: types.EmptyTxsHash, ReceiptHash: types.EmptyReceiptsHash,
				BaseFee: big.NewInt(1)}
			var td *big.Int
			if n < firstPoSBlock {
				h.Difficulty.SetUint64(1)
				td = new(big.Int).Set(params.MainnetTerminalTotalDifficulty)
			}
			block := types.NewBlockWithHeader(h)
			if err := w.Add(block, nil, td); err != nil {
				t.Fatal(err)
			}
			if err := rlp.Encode(&want, block); err != nil {
				t.Fatal(err)
			}
			parent = block.Hash()
		}
		if _, err := w.Finalize(); err != nil {
			t.Fatal(err)
		}
		if err := f.Close(); err != nil {
			t.Fatal(err)
		}
		if err := s.appendFile(path); err != nil {
			t.Fatal(err)
		}
		if err := s.checkHead(fmt.Sprintf("%d:%s", firstPoSBlock+i, parent)); err != nil {
			t.Fatal(err)
		}
		if s.checkHead(fmt.Sprintf("%d:%s", firstPoSBlock+i, common.Hash{})) == nil ||
			s.checkHead(fmt.Sprintf("%d:%s", firstPoSBlock+i+1, parent)) == nil {
			t.Fatal("accepted incorrect ERE checkpoint")
		}
	}
	if s.exported != 3 || !bytes.Equal(got.Bytes(), want.Bytes()) {
		t.Fatal("wrong ERE roundtrip")
	}
}
