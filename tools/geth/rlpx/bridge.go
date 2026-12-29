// The Hive launcher forwards TCP 30303 to a loopback RLPx listener. Geth
// first contacts bootnodes via UDP. Use the same node identity for both,
// and only answer discovery packets from the isolated Docker subnet.
package main

import (
	"errors"
	"github.com/ethereum/go-ethereum/p2p/discover"
	"github.com/ethereum/go-ethereum/p2p/enode"
	"github.com/ethereum/go-ethereum/p2p/enr"
	"github.com/ethereum/go-ethereum/p2p/netutil"
	"github.com/ethereum/go-ethereum/rlp"
	"io"
	"net"
	"net/netip"
	"os"
)

type bridgeUDP struct {
	discover.UDPConn
	network netip.Prefix
}

func (c bridgeUDP) ReadFromUDPAddrPort(buf []byte) (int, netip.AddrPort, error) {
	for {
		n, remote, err := c.UDPConn.ReadFromUDPAddrPort(buf)
		if err != nil || c.network.Contains(remote.Addr().Unmap()) {
			return n, remote, err
		}
	}
}

func (c bridgeUDP) WriteToUDPAddrPort(buf []byte, remote netip.AddrPort) (int, error) {
	if !c.network.Contains(remote.Addr().Unmap()) {
		return 0, errors.New("not a Hive bridge address")
	}
	return c.UDPConn.WriteToUDPAddrPort(buf, remote)
}

func bridgeAddress() (netip.Prefix, error) {
	iface, err := net.InterfaceByName("eth0")
	if err != nil {
		return netip.Prefix{}, err
	}
	addrs, err := iface.Addrs()
	if err != nil {
		return netip.Prefix{}, err
	}
	for _, a := range addrs {
		p, err := netip.ParsePrefix(a.String())
		if err == nil && p.Addr().Is4() && p.Addr().IsPrivate() && p.Bits() >= 16 {
			return p, nil
		}
	}
	return netip.Prefix{}, errors.New("no private IPv4 Hive bridge interface")
}

func hiveDiscovery() error {
	key, err := readKey()
	if err != nil {
		return err
	}
	code, fork, err := readCommand()
	if err != nil || code != 1 || len(fork) == 0 || len(fork) > 32 {
		return errors.New("expected Hive fork id")
	}
	prefix, err := bridgeAddress()
	if err != nil {
		return err
	}
	network := prefix.Masked()
	allowed, err := netutil.ParseNetlist(network.String())
	if err != nil {
		return err
	}
	ip := net.IP(prefix.Addr().AsSlice())
	const port = 30303
	db, err := enode.OpenDB("")
	if err != nil {
		return err
	}
	defer db.Close()
	ln := enode.NewLocalNode(db, key)
	ln.SetStaticIP(ip)
	ln.SetFallbackUDP(port)
	ln.Set(enr.TCP(port))
	ln.Set(enr.WithEntry("eth", []rlp.RawValue{fork}))
	udp, err := net.ListenUDP("udp4", &net.UDPAddr{IP: ip, Port: port})
	if err != nil {
		return err
	}
	defer udp.Close()
	socket := bridgeUDP{udp, network}
	unhandled := make(chan discover.ReadPacket, 100)
	v4, err := discover.ListenV4(socket, ln, discover.Config{PrivateKey: key, NetRestrict: allowed, Unhandled: unhandled})
	if err != nil {
		return err
	}
	relay := bridgeUDP{&discover.SharedUDPConn{UDPConn: udp, Unhandled: unhandled}, network}
	v5, err := discover.ListenV5(relay, ln, discover.Config{PrivateKey: key, NetRestrict: allowed})
	if err != nil {
		v4.Close()
		return err
	}
	defer v5.Close()
	defer v4.Close()
	if err := reply(1, ln.Node().String()); err != nil {
		return err
	}
	_, err = io.Copy(io.Discard, os.Stdin)
	return err
}
