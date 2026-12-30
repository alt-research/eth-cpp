package main

import (
	"bufio"
	"bytes"
	"encoding/binary"
	"errors"
	"io"
	"testing"
)

func TestForwardPacketBoundaries(t *testing.T) {
	// Include exact and oversized frames between short ones. Bytes buffered
	// past the end of a packet must remain available to its successor.
	var wire bytes.Buffer
	sizes := []int{1, 32, relayBuffer, relayBuffer + 1, 3, relayBuffer - 1, 8}
	for i, n := range sizes {
		wire.Write(bytes.Repeat([]byte{byte(i)}, n))
	}
	input := bufio.NewReaderSize(&wire, relayBuffer)
	for i, n := range sizes {
		calls := 0
		err := forwardPacket(input, uint64(i), uint32(n), func(code uint64, data []byte) error {
			calls++
			if code != uint64(i) || !bytes.Equal(data, bytes.Repeat([]byte{byte(i)}, n)) {
				t.Fatalf("wrong packet %d", i)
			}
			return nil
		})
		if err != nil || calls != 1 || input.Size() != relayBuffer {
			t.Fatalf("forward packet %d called %d times, err %v", i, calls, err)
		}
	}
	if _, err := input.ReadByte(); !errors.Is(err, io.EOF) {
		t.Fatalf("unexpected trailing bytes: %v", err)
	}
}

func TestForwardPacketFailures(t *testing.T) {
	for _, size := range []uint32{0, 1, relayBuffer, relayBuffer + 1, limit + 1} {
		input := bufio.NewReaderSize(bytes.NewReader(nil), relayBuffer)
		if err := forwardPacket(input, 4, size, func(uint64, []byte) error {
			t.Fatal("sent incomplete or oversized packet")
			return nil
		}); err == nil {
			t.Fatalf("accepted invalid length %d", size)
		}
	}
	failed := errors.New("send failure")
	for _, size := range []uint32{1, relayBuffer + 1} {
		input := bufio.NewReaderSize(bytes.NewReader(make([]byte, size)), relayBuffer)
		err := forwardPacket(input, 4, size, func(uint64, []byte) error { return failed })
		if !errors.Is(err, failed) {
			t.Fatalf("lost send error for size %d: %v", size, err)
		}
	}
}

type countedOutput struct {
	bytes.Buffer
	writes int
}

func (out *countedOutput) Write(data []byte) (int, error) {
	out.writes++
	return out.Buffer.Write(data)
}
func TestLocalFrameBoundaries(t *testing.T) {
	var frame localFrame
	for _, n := range []int{1, 128*33 + 16, len(frame) - 5, len(frame) - 4, 3} {
		var out countedOutput
		data := bytes.Repeat([]byte{0x45}, n)
		if err := frame.write(&out, 5, data); err != nil {
			t.Fatal(err)
		}
		hdr := []byte{5, 0, 0, 0, 0}
		binary.BigEndian.PutUint32(hdr[1:], uint32(n))
		expected := 1
		if n > len(frame)-5 {
			expected++
		}
		if out.writes != expected || !bytes.Equal(out.Bytes(), append(hdr, data...)) {
			t.Fatalf("bad local frame size %d, writes %d", n, out.writes)
		}
	}
}
