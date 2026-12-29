package main

import (
	"bufio"
	"bytes"
	"context"
	"fmt"
	"io"
	"net"
	"net/http"
	"net/http/httptrace"
	"strings"
	"sync/atomic"
	"testing"
	"time"
)

type pipeListener struct {
	conn net.Conn
	addr net.Addr
}

func (l *pipeListener) Accept() (net.Conn, error) {
	if l.conn == nil {
		return nil, io.EOF
	}
	c := l.conn
	l.conn = nil
	return c, nil
}
func (l *pipeListener) Close() error   { return nil }
func (l *pipeListener) Addr() net.Addr { return l.addr }

type delayedWrite struct {
	net.Conn
	body    []byte
	flushed <-chan struct{}
}

func (c delayedWrite) Write(p []byte) (int, error) {
	n, err := c.Conn.Write(p)
	// Deliver the complete POST but schedule Transport's final read for EOF
	// after the first response bytes have reached the downstream client.
	if err == nil && bytes.HasSuffix(p, c.body) {
		select {
		case <-c.flushed:
		case <-time.After(5 * time.Second):
			return n, fmt.Errorf("timed out waiting for first relay flush")
		}
	}
	return n, err
}

func TestRelayFastResponse(t *testing.T) {
	const dst = "127.0.0.1:18551"
	body := []byte(`{"id":1,"jsonrpc":"2.0","method":"engine_getPayloadV2","params":["0x0000000000000001"]}`)
	reply := `{"id":1,"jsonrpc":"2.0","result":"0x` + strings.Repeat("a", 16384) + `"}`
	client, front := net.Pipe()
	upstream, backend := net.Pipe()
	for _, c := range []net.Conn{client, front, upstream, backend} {
		defer c.Close()
		c.SetDeadline(time.Now().Add(5 * time.Second))
	}
	flushed := make(chan struct{})
	wrote := make(chan error, 1)
	var dials atomic.Int32
	tr := &http.Transport{DialContext: func(context.Context, string, string) (net.Conn, error) {
		if dials.Add(1) > 1 {
			return nil, fmt.Errorf("unexpected second upstream dial")
		}
		return delayedWrite{upstream, body, flushed}, nil
	}}
	defer tr.CloseIdleConnections()
	relay := relayHandler(dst, tr)
	s := &http.Server{Handler: http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		ctx := httptrace.WithClientTrace(r.Context(), &httptrace.ClientTrace{
			WroteRequest: func(info httptrace.WroteRequestInfo) { wrote <- info.Err },
		})
		relay.ServeHTTP(w, r.WithContext(ctx))
	})}
	go s.Serve(&pipeListener{front, front.LocalAddr()})

	done := make(chan error, 1)
	go func() {
		defer backend.Close()
		req, err := http.ReadRequest(bufio.NewReader(backend))
		if err != nil {
			done <- err
			return
		}
		got, err := io.ReadAll(req.Body)
		req.Body.Close()
		if err != nil || !bytes.Equal(got, body) || req.Host != dst || req.Header.Get("Authorization") != "Bearer fixture" {
			done <- fmt.Errorf("incorrect POST forwarded to %q, read error %v", req.Host, err)
			return
		}
		// Hold back the tail of the reply until the transport finishes writing.
		_, err = fmt.Fprintf(backend, "HTTP/1.1 200 OK\r\nContent-Length: %d\r\n\r\n%s", len(reply), reply[:8192])
		if err == nil {
			select {
			case err = <-wrote:
			case <-time.After(5 * time.Second):
				err = fmt.Errorf("timed out waiting for POST to finish")
			}
		}
		if err == nil {
			_, err = io.WriteString(backend, reply[8192:])
		}
		done <- err
	}()

	post, err := http.NewRequest("POST", "http://hive/", bytes.NewReader(body))
	if err != nil {
		t.Fatal(err)
	}
	post.Header.Set("Authorization", "Bearer fixture")
	if err := post.Write(client); err != nil {
		t.Fatal(err)
	}
	resp, err := http.ReadResponse(bufio.NewReader(client), post)
	close(flushed)
	if err != nil {
		t.Fatal(err)
	}
	defer resp.Body.Close()
	got, err := io.ReadAll(resp.Body)
	if err != nil || string(got) != reply || resp.StatusCode != 200 {
		t.Errorf("relay status %d, received %d/%d bytes, error %v", resp.StatusCode, len(got), len(reply), err)
	}
	if err := <-done; err != nil {
		t.Errorf("upstream request failed: %v", err)
	}
	if dials.Load() != 1 {
		t.Errorf("expected one upstream connection, got %d", dials.Load())
	}
}
