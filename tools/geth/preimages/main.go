// Run one hexadecimal program per line under the pinned Geth Bogota rules.
package main

import (
	"bufio"
	"encoding/json"
	"errors"
	"log"
	"math/big"
	"os"

	"github.com/ethereum/go-ethereum/common/hexutil"
	"github.com/ethereum/go-ethereum/core/vm"
	"github.com/ethereum/go-ethereum/core/vm/runtime"
	"github.com/ethereum/go-ethereum/eth/tracers"
	_ "github.com/ethereum/go-ethereum/eth/tracers/native"
	"github.com/ethereum/go-ethereum/params"
)

func main() {
	fork := params.AllDevChainProtocolChanges
	if !fork.IsBogota(big.NewInt(0), 0) {
		log.Fatal("Geth dev chain must enable Bogota at genesis")
	}
	input := bufio.NewScanner(os.Stdin)
	output := json.NewEncoder(os.Stdout)
	for i := 0; input.Scan(); i++ {
		code, err := hexutil.Decode(input.Text())
		if err != nil {
			log.Fatalf("program %d: %v", i, err)
		}
		tracer, err := tracers.DefaultDirectory.New("keccak256PreimageTracer", &tracers.Context{}, nil, fork)
		if err != nil {
			log.Fatal(err)
		}
		cfg := runtime.Config{ChainConfig: fork, GasLimit: 30_000_000, EVMConfig: vm.Config{Tracer: tracer.Hooks}}
		_, _, execErr := runtime.Execute(code, nil, &cfg)
		if execErr != nil && !errors.Is(execErr, vm.ErrExecutionReverted) {
			log.Fatalf("program %d: %v", i, execErr)
		}
		inputs, err := tracer.GetResult()
		if err != nil {
			log.Fatal(err)
		}
		if err := output.Encode([]any{i, execErr != nil, inputs}); err != nil {
			log.Fatal(err)
		}
	}
	if err := input.Err(); err != nil {
		log.Fatal(err)
	}
}
