// Feed pinned execution-apis fixtures into the actual RPC dispatcher.
// Use the upstream checker and script runner, following Hive rpc-compat.
package main

import (
	"bufio"
	"encoding/json"
	"fmt"
	"github.com/ethereum/execution-apis/tools/iofile"
	"github.com/ethereum/execution-apis/tools/spec"
	"os"
	"os/exec"
	"reflect"
	"regexp"
	"sort"
	"strings"
)

type logger struct{}

func (logger) Logf(f string, args ...any) { fmt.Fprintf(os.Stderr, f+"\n", args...) }
func check(err error) {
	if err != nil {
		panic(err)
	}
}
func shorten(s string) string {
	if len(s) > 300 {
		return s[:300] + "..."
	}
	return s
}
func difference(got, want any, path string) string {
	switch x := got.(type) {
	case map[string]any:
		if y, ok := want.(map[string]any); ok {
			var keys []string
			for k := range x {
				keys = append(keys, k)
			}
			for k := range y {
				if _, present := x[k]; !present {
					keys = append(keys, k)
				}
			}
			sort.Strings(keys)
			for _, k := range keys {
				if k == "message" && strings.HasSuffix(path, ".error") {
					continue
				}
				a, ok1 := x[k]
				b, ok2 := y[k]
				if !ok1 {
					return path + "." + k + " missing"
				}
				if !ok2 {
					return path + "." + k + " extra"
				}
				if d := difference(a, b, path+"."+k); d != "" {
					return d
				}
			}
			return ""
		}
	case []any:
		if y, ok := want.([]any); ok {
			if len(x) != len(y) {
				return fmt.Sprintf("%s length %d expected %d", path, len(x), len(y))
			}
			for i, v := range x {
				if d := difference(v, y[i], fmt.Sprintf("%s[%d]", path, i)); d != "" {
					return d
				}
			}
			return ""
		}
	}
	if reflect.DeepEqual(got, want) {
		return ""
	}
	return fmt.Sprintf("%s got %s expected %s", path, shorten(fmt.Sprint(got)), shorten(fmt.Sprint(want)))
}

type checker struct {
	cfg   iofile.ScriptConfig
	query func(json.RawMessage) json.RawMessage
}

func (c checker) run(t *iofile.Test) error {
	validate := spec.NewChecker(c.cfg.OpenRPC)
	var responses []json.RawMessage
	var received json.RawMessage
	for _, msg := range t.Messages {
		if msg.Send {
			if received != nil {
				return fmt.Errorf("unpaired request")
			}
			// Some inputs intentionally violate the request schema.
			_ = validate.Request(msg.Data)
			received = c.query(msg.Data)
			continue
		}
		if received == nil {
			return fmt.Errorf("unpaired response")
		}
		responses = append(responses, received)
		var got, want map[string]any
		check(json.Unmarshal(received, &got))
		check(json.Unmarshal(msg.Data, &want))
		err := validate.Response(received)
		if err != nil {
			return fmt.Errorf("schema %s", shorten(err.Error()))
		}
		if !t.SpecOnly || got["error"] != nil {
			if d := difference(got, want, ""); d != "" {
				return fmt.Errorf("response %s", d)
			}
		}
		received = nil
	}
	if received != nil {
		return fmt.Errorf("unpaired request")
	}
	return t.RunScript(c.cfg, responses)
}
func main() {
	api, err := spec.Load(os.Args[2])
	check(err)
	root := os.Args[3]
	tests, err := iofile.LoadDirectory(logger{}, root, regexp.MustCompile(".*"))
	check(err)
	args := []string{"rpc-fixtures", root + "/genesis.json", root + "/chain.rlp"}
	if transport := os.Getenv("ETHCPP_RLPX"); transport != "" {
		args = append(args, transport)
	}
	proc := exec.Command(os.Args[1], args...)
	proc.Stderr = os.Stderr
	stdin, err := proc.StdinPipe()
	check(err)
	stdout, err := proc.StdoutPipe()
	check(err)
	check(proc.Start())
	reader := bufio.NewReader(stdout)
	query := func(input json.RawMessage) json.RawMessage {
		check(json.NewEncoder(stdin).Encode(input))
		line, err := reader.ReadBytes('\n')
		check(err)
		return line
	}
	fcu, err := os.ReadFile(root + "/headfcu.json")
	check(err)
	var reply struct {
		Result struct{ PayloadStatus struct{ Status string } }
	}
	check(json.Unmarshal(query(fcu), &reply))
	if reply.Result.PayloadStatus.Status != "VALID" {
		panic("fixture fork choice failed")
	}
	c := checker{iofile.ScriptConfig{Log: logger{}, OpenRPC: api}, query}
	failed := 0
	for _, t := range tests {
		row := map[string]any{"test": t.Name}
		if err := c.run(&t); err != nil {
			failed++
			row["error"] = shorten(err.Error())
		}
		check(json.NewEncoder(os.Stdout).Encode(row))
	}
	check(stdin.Close())
	check(proc.Wait())
	fmt.Fprintf(os.Stderr, "%d passed, %d failed of %d files\n", len(tests)-failed, failed, len(tests))
	if failed != 0 || len(tests) == 0 {
		os.Exit(1)
	}
}
