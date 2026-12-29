// Verify the C++ peer's raw Receipts packets using pinned Geth decoders, bloom
// reconstruction and trie hashing, as in ethtest.TestGetLargeReceipts.
package main

import (
	"encoding/json"
	"fmt"
	"io"
	"os"
	"strconv"

	"github.com/ethereum/go-ethereum/common"
	"github.com/ethereum/go-ethereum/core/types"
	"github.com/ethereum/go-ethereum/eth/protocols/eth"
	"github.com/ethereum/go-ethereum/rlp"
	"github.com/ethereum/go-ethereum/trie"
)

func check() error {
	if len(os.Args) != 4 {
		return fmt.Errorf("usage: packetcheck ETH_VERSION newpayload.json txinfo.json < receipts.rlp")
	}
	version, err := strconv.Atoi(os.Args[1])
	if err != nil || version < 69 || version > 72 {
		return fmt.Errorf("invalid ETH version")
	}
	raw, err := os.ReadFile(os.Args[2])
	if err != nil {
		return err
	}
	var requests []struct{ Params []json.RawMessage }
	if err := json.Unmarshal(raw, &requests); err != nil {
		return err
	}
	raw, err = os.ReadFile(os.Args[3])
	if err != nil {
		return err
	}
	var info struct {
		Large *int `json:"tx-largereceipt"`
	}
	if err := json.Unmarshal(raw, &info); err != nil {
		return err
	}
	if info.Large == nil || *info.Large < 0 || *info.Large >= len(requests) {
		return fmt.Errorf("missing or invalid large receipt fixture")
	}
	stream := rlp.NewStream(os.Stdin, 0)
	number, verified, partial := 0, 0, 0
	current := new(eth.ReceiptList)
	hasher := trie.NewStackTrie(nil)
	for id := uint64(1); ; id++ {
		var packet eth.ReceiptsPacket70
		if version == 69 {
			var old eth.ReceiptsPacket69
			err = stream.Decode(&old)
			packet.RequestId, packet.List = old.RequestId, old.List
		} else {
			err = stream.Decode(&packet)
		}
		if err == io.EOF {
			break
		}
		if err != nil {
			return err
		}
		if packet.RequestId != id {
			return fmt.Errorf("unexpected request ID %d instead of %d", packet.RequestId, id)
		}
		lists, err := packet.List.Items()
		if err != nil {
			return err
		}
		if len(lists) == 0 {
			return fmt.Errorf("empty response at #%d", number)
		}
		for i, part := range lists {
			// ETH/69 cannot split the large block and is asked only for the
			// surrounding ranges. ETH/70 and newer must return every receipt.
			if version == 69 && number == *info.Large {
				number++
			}
			if number >= len(requests) || len(requests[number].Params) == 0 {
				return fmt.Errorf("unexpected block #%d", number)
			}
			current.Append(part)
			if packet.LastBlockIncomplete && i == len(lists)-1 {
				partial++
				continue
			}
			var header struct{ ReceiptsRoot common.Hash }
			if err := json.Unmarshal(requests[number].Params[0], &header); err != nil {
				return err
			}
			actual := types.DeriveSha(current.Derivable(), hasher)
			if actual != header.ReceiptsRoot {
				return fmt.Errorf("receipt root #%d got %s expected %s", number, actual, header.ReceiptsRoot)
			}
			verified++
			number++
			current = new(eth.ReceiptList)
		}
	}
	if number != len(requests) || verified == 0 || (version >= 70 && partial == 0) {
		return fmt.Errorf("incomplete fixture coverage at #%d with %d partials", number, partial)
	}
	fmt.Printf("ETH/%d verified %d receipt roots, %d partial packets\n", version, verified, partial)
	return nil
}

func main() {
	if err := check(); err != nil {
		fmt.Fprintln(os.Stderr, err)
		os.Exit(1)
	}
}
