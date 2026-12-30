// Offline mainnet Era1 and ERE export. Build through tools/era1.py in the pinned
// Geth module to use the same Snappy, RLP and accumulator reader as cmd/era.
package main

import (
	"bufio"
	"encoding/binary"
	"encoding/json"
	"errors"
	"flag"
	"fmt"
	"io"
	"math"
	"math/big"
	"os"
	"path/filepath"

	"github.com/ethereum/go-ethereum/common"
	"github.com/ethereum/go-ethereum/core"
	"github.com/ethereum/go-ethereum/core/types"
	"github.com/ethereum/go-ethereum/internal/era"
	"github.com/ethereum/go-ethereum/internal/era/execdb"
	"github.com/ethereum/go-ethereum/internal/era/onedb"
	"github.com/ethereum/go-ethereum/params"
	"github.com/ethereum/go-ethereum/rlp"
	"github.com/ethereum/go-ethereum/trie"
)

const firstPoSBlock = 15_537_394

type stream struct {
	out                        io.Writer
	start, end, next, exported uint64
	parent                     common.Hash
	td                         *big.Int
	seen, allowNoReceipts      bool
}

func openArchive(file string) (era.Era, error) {
	switch filepath.Ext(file) {
	case ".era1":
		return onedb.Open(file)
	case ".ere":
		// Geth allocates the dynamic layout from the component count.
		// Check it against the five known component types before opening.
		f, err := os.Open(file)
		if err != nil {
			return nil, err
		}
		info, err := f.Stat()
		var tail [16]byte
		if err == nil {
			_, err = f.ReadAt(tail[:], info.Size()-16)
		}
		if err != nil {
			f.Close()
			return nil, err
		}
		components := binary.LittleEndian.Uint64(tail[:8])
		if components < 2 || components > 5 || binary.LittleEndian.Uint64(tail[8:]) > uint64(era.MaxSize) {
			f.Close()
			return nil, errors.New("bad ERE index")
		}
		return execdb.From(f)
	default:
		return nil, errors.New("expected .era1 or .ere")
	}
}

func (s *stream) validateBlock(block *types.Block, iter era.Iterator, receipts bool) error {
	h := block.Header()
	if iter.Number() != s.next || !h.Number.IsUint64() || h.Number.Uint64() != s.next {
		return errors.New("noncontiguous block number")
	}
	if s.next == 0 && block.Hash() != params.MainnetGenesisHash || s.seen && h.ParentHash != s.parent {
		return errors.New("wrong chain")
	}
	if (s.next < firstPoSBlock) != (h.Difficulty.Sign() > 0) ||
		s.next >= firstPoSBlock && (h.UncleHash != types.EmptyUncleHash || h.Nonce != (types.BlockNonce{})) {
		return errors.New("invalid Merge fields")
	}
	if types.CalcUncleHash(block.Uncles()) != h.UncleHash ||
		types.DeriveSha(block.Transactions(), trie.NewStackTrie(nil)) != h.TxHash {
		return errors.New("body mismatch")
	}
	if (block.Withdrawals() == nil) != (h.WithdrawalsHash == nil) ||
		h.WithdrawalsHash != nil && types.DeriveSha(block.Withdrawals(), trie.NewStackTrie(nil)) != *h.WithdrawalsHash {
		return errors.New("withdrawals mismatch")
	}
	if receipts {
		rows, err := iter.Receipts()
		if err != nil {
			return err
		}
		if len(rows) != len(block.Transactions()) || types.DeriveSha(rows, trie.NewStackTrie(nil)) != h.ReceiptHash {
			return errors.New("receipts mismatch")
		}
	}
	return nil
}

func (s *stream) appendFile(file string) error {
	f, err := openArchive(file)
	if err != nil {
		return err
	}
	defer f.Close()
	if f.Count() == 0 || f.Count() > uint64(era.MaxSize) || f.Start() > math.MaxInt64-f.Count() {
		return errors.New("invalid archive bounds")
	}
	receipts := true
	if ere, ok := f.(*execdb.Era); ok {
		receipts = ere.HasReceipts()
		if !receipts && !s.allowNoReceipts {
			return errors.New("ERE omits receipts, pass --allow-no-receipts to check them only at C++ execution")
		}
	} else if f.Start()+f.Count() > firstPoSBlock {
		return errors.New("Era1 is pre-Merge only")
	}
	if !s.seen {
		s.next = f.Start()
		if s.start == 0 {
			s.start = max(1, s.next)
		}
		if s.start < s.next {
			return fmt.Errorf("first archive starts after requested block %d", s.start)
		}
	} else if f.Start() != s.next {
		return fmt.Errorf("era discontinuity at block %d", s.next)
	}
	// The transition ERE carries a TD entry for every block. Only its PoW
	// prefix contributes to the SSZ accumulator. Later EREs have neither.
	hasTD := f.Start() < firstPoSBlock
	if hasTD {
		initial, err := f.InitialTD()
		if err != nil {
			return err
		}
		if initial.Sign() < 0 || s.next == 0 && initial.Sign() != 0 ||
			s.td != nil && s.td.Cmp(initial) != 0 || initial.Cmp(params.MainnetTerminalTotalDifficulty) >= 0 {
			return fmt.Errorf("initial total difficulty mismatch at block %d", s.next)
		}
		s.td = initial
	}
	iter, err := f.Iterator()
	if err != nil {
		return err
	}
	tdReader, ok := iter.(interface{ TotalDifficulty() (*big.Int, error) })
	if hasTD && !ok {
		return errors.New("missing total difficulty reader")
	}
	var hashes []common.Hash
	var tds []*big.Int
	for iter.Next() {
		block, err := iter.Block()
		if err != nil {
			return fmt.Errorf("block %d: %w", s.next, err)
		}
		if err := s.validateBlock(block, iter, receipts); err != nil {
			return fmt.Errorf("block %d: %w", s.next, err)
		}
		if hasTD {
			s.td.Add(s.td, block.Difficulty())
			stored, err := tdReader.TotalDifficulty()
			if err != nil {
				return err
			}
			if s.td.Cmp(stored) != 0 || (s.next >= firstPoSBlock-1) != (s.td.Cmp(params.MainnetTerminalTotalDifficulty) >= 0) {
				return fmt.Errorf("total difficulty mismatch at block %d", s.next)
			}
			if s.next < firstPoSBlock {
				hashes = append(hashes, block.Hash())
				tds = append(tds, stored)
			}
		}
		if s.next >= s.start && (s.end == 0 || s.next <= s.end) {
			if err := rlp.Encode(s.out, block); err != nil {
				return err
			}
			s.exported++
		}
		s.parent = block.Hash()
		s.seen = true
		s.next++
	}
	if err := iter.Error(); err != nil {
		return err
	}
	if s.next != f.Start()+f.Count() {
		return errors.New("incomplete archive")
	}
	if hasTD {
		stored, err := f.Accumulator()
		if err != nil {
			return err
		}
		root, err := era.ComputeAccumulator(hashes, tds)
		if err != nil {
			return err
		}
		if root != stored {
			return errors.New("archive accumulator mismatch")
		}
		fmt.Fprintf(os.Stderr, "accumulator %s, ", root)
	}
	fmt.Fprintf(os.Stderr, "checked %d-%d, head %s, receipts=%t\n", f.Start(), s.next-1, s.parent, receipts)
	return nil
}

// An export can stop in the middle of an archive. Check the head of the
// entire validated input, including any suffix omitted from the RLP output.
func (s *stream) checkHead(expected string) error {
	if expected != "" && (!s.seen || expected != fmt.Sprintf("%d:%s", s.next-1, s.parent)) {
		return errors.New("archive head differs from trusted checkpoint")
	}
	return nil
}

func run() error {
	var s stream
	flag.Uint64Var(&s.start, "start", 0, "first exported child")
	flag.Uint64Var(&s.end, "end", 0, "last exported child")
	flag.BoolVar(&s.allowNoReceipts, "allow-no-receipts", false, "accept ERE files without receipts")
	head := flag.String("archive-head", "", "expected last input block number:hash")
	genesis := flag.Bool("genesis", false, "emit pinned genesis on stdout")
	flag.Parse()
	if *genesis {
		return json.NewEncoder(os.Stdout).Encode(core.DefaultGenesisBlock())
	}
	out := bufio.NewWriterSize(os.Stdout, 256*1024)
	s.out = out
	for _, file := range flag.Args() {
		if err := s.appendFile(file); err != nil {
			return fmt.Errorf("%s: %w", file, err)
		}
	}
	if s.exported == 0 || (s.end != 0 && s.next <= s.end) {
		return errors.New("requested range absent or incomplete")
	}
	if err := s.checkHead(*head); err != nil {
		return err
	}
	if err := out.Flush(); err != nil {
		return err
	}
	fmt.Fprintf(os.Stderr, "exported %d blocks, %d-%d\n", s.exported, s.start, s.start+s.exported-1)
	return nil
}

func main() {
	if err := run(); err != nil {
		fmt.Fprintln(os.Stderr, err)
		os.Exit(1)
	}
}
