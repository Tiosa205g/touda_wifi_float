package proxy

import (
	"context"
	"encoding/binary"
	"fmt"
	"io"
	"net"
	"net/netip"
	"strconv"
	"strings"
	"sync"
	"time"

	"stu-webvpn4all/internal/router"
)

const (
	socks5Version        = 0x05
	socks5AuthNone       = 0x00
	socks5AuthNoAccept   = 0xFF
	socks5CmdConnect     = 0x01
	socks5CmdUDPAssoc    = 0x03
	socks5AtypIPv4       = 0x01
	socks5AtypDomain     = 0x03
	socks5AtypIPv6       = 0x04
	socks5RepSuccess     = 0x00
	socks5RepGeneralFail = 0x01
	socks5RepRuleBlocked = 0x02
	socks5RepCmdUnsup    = 0x07
	socks5RepAddrUnsup   = 0x08

	socks5UDPIdleTimeout = 45 * time.Second
	socks5UDPMaxPeers    = 512
)

var socks5UDPBufPool = sync.Pool{
	New: func() any {
		b := make([]byte, 65535)
		return &b
	},
}

// bytePrefixConn 保留协议嗅探时已读取的首字节，透明交由后续 HTTP 或 SOCKS5 解析器读取。
type bytePrefixConn struct {
	net.Conn
	mu      sync.Mutex
	first   byte
	hasByte bool
}

func newBytePrefixConn(c net.Conn, first byte) *bytePrefixConn {
	return &bytePrefixConn{Conn: c, first: first, hasByte: true}
}

func (b *bytePrefixConn) Read(p []byte) (int, error) {
	if len(p) == 0 {
		return 0, nil
	}
	b.mu.Lock()
	if b.hasByte {
		b.hasByte = false
		p[0] = b.first
		b.mu.Unlock()
		return 1, nil
	}
	b.mu.Unlock()
	return b.Conn.Read(p)
}

// mixedListener 在同一 TCP 端口同时承接 HTTP/CONNECT 与 SOCKS5 (0x05) 连接。
type mixedListener struct {
	rawLn    net.Listener
	httpCh   chan net.Conn
	closeCh  chan struct{}
	once     sync.Once
	onSOCKS5 func(net.Conn)
}

func newMixedListener(rawLn net.Listener, onSOCKS5 func(net.Conn)) *mixedListener {
	ml := &mixedListener{
		rawLn:    rawLn,
		httpCh:   make(chan net.Conn, 128),
		closeCh:  make(chan struct{}),
		onSOCKS5: onSOCKS5,
	}
	go ml.acceptLoop()
	return ml
}

func (ml *mixedListener) acceptLoop() {
	for {
		c, err := ml.rawLn.Accept()
		if err != nil {
			select {
			case <-ml.closeCh:
				return
			default:
			}
			if ne, ok := err.(net.Error); ok && ne.Temporary() {
				time.Sleep(15 * time.Millisecond)
				continue
			}
			_ = ml.Close()
			return
		}
		go ml.dispatch(c)
	}
}

func (ml *mixedListener) dispatch(c net.Conn) {
	_ = c.SetReadDeadline(time.Now().Add(5 * time.Second))
	var first [1]byte
	n, err := c.Read(first[:])
	_ = c.SetReadDeadline(time.Time{})
	if err != nil || n == 0 {
		_ = c.Close()
		return
	}
	prefixed := newBytePrefixConn(c, first[0])
	if first[0] == socks5Version && ml.onSOCKS5 != nil {
		ml.onSOCKS5(prefixed)
		return
	}
	select {
	case ml.httpCh <- prefixed:
	case <-ml.closeCh:
		_ = prefixed.Close()
	}
}

func (ml *mixedListener) Accept() (net.Conn, error) {
	select {
	case c := <-ml.httpCh:
		return c, nil
	case <-ml.closeCh:
		return nil, net.ErrClosed
	}
}

func (ml *mixedListener) Close() error {
	var err error
	ml.once.Do(func() {
		close(ml.closeCh)
		err = ml.rawLn.Close()
		for {
			select {
			case c := <-ml.httpCh:
				_ = c.Close()
			default:
				return
			}
		}
	})
	return err
}

func (ml *mixedListener) Addr() net.Addr {
	return ml.rawLn.Addr()
}

func (s *Server) handleSOCKS5Conn(conn net.Conn, stopCh <-chan struct{}) {
	_ = conn.SetReadDeadline(time.Now().Add(15 * time.Second))
	var hdr [2]byte
	if _, err := io.ReadFull(conn, hdr[:]); err != nil || hdr[0] != socks5Version {
		_ = conn.Close()
		return
	}
	nMethods := int(hdr[1])
	methods := make([]byte, nMethods)
	if nMethods > 0 {
		if _, err := io.ReadFull(conn, methods); err != nil {
			_ = conn.Close()
			return
		}
	}
	hasNoAuth := false
	for _, m := range methods {
		if m == socks5AuthNone {
			hasNoAuth = true
			break
		}
	}
	if !hasNoAuth {
		_, _ = conn.Write([]byte{socks5Version, socks5AuthNoAccept})
		_ = conn.Close()
		return
	}
	if _, err := conn.Write([]byte{socks5Version, socks5AuthNone}); err != nil {
		_ = conn.Close()
		return
	}

	var reqHdr [4]byte
	if _, err := io.ReadFull(conn, reqHdr[:]); err != nil || reqHdr[0] != socks5Version {
		_ = conn.Close()
		return
	}
	cmd := reqHdr[1]
	atyp := reqHdr[3]
	origHost, origPort, err := readSOCKS5StreamAddr(conn, atyp)
	_ = conn.SetReadDeadline(time.Time{})
	if err != nil {
		writeSOCKS5Reply(conn, socks5RepAddrUnsup, net.IPv4zero, 0)
		_ = conn.Close()
		return
	}

	switch cmd {
	case socks5CmdConnect:
		if origHost == "" || origPort <= 0 {
			writeSOCKS5Reply(conn, socks5RepAddrUnsup, net.IPv4zero, 0)
			_ = conn.Close()
			return
		}
		cfg := s.store.Get()
		rt := router.New(cfg)
		decision := rt.Decide(origHost)
		if decision == router.RouteBlock {
			s.blockedCount.Add(1)
			s.emitLog("BLOCK", "warn", "SOCKS5 %s:%d -> 已阻断直连流量（直连透传已关闭）", origHost, origPort)
			writeSOCKS5Reply(conn, socks5RepRuleBlocked, net.IPv4zero, 0)
			_ = conn.Close()
			return
		}
		if err := writeSOCKS5Reply(conn, socks5RepSuccess, net.IPv4zero, 0); err != nil {
			_ = conn.Close()
			return
		}
		isLocal := conn.RemoteAddr() != nil && isLoopbackRemoteAddr(conn.RemoteAddr().String())
		s.routeTunnelConn(conn, origHost, origPort, cfg, decision, "SOCKS5", isLocal)

	case socks5CmdUDPAssoc:
		s.handleSOCKS5UDPAssociate(conn, stopCh)

	default:
		writeSOCKS5Reply(conn, socks5RepCmdUnsup, net.IPv4zero, 0)
		_ = conn.Close()
	}
}

func readSOCKS5StreamAddr(r io.Reader, atyp byte) (string, int, error) {
	var host string
	switch atyp {
	case socks5AtypIPv4:
		var ip [4]byte
		if _, err := io.ReadFull(r, ip[:]); err != nil {
			return "", 0, err
		}
		host = net.IP(ip[:]).String()
	case socks5AtypDomain:
		var l [1]byte
		if _, err := io.ReadFull(r, l[:]); err != nil {
			return "", 0, err
		}
		dom := make([]byte, int(l[0]))
		if _, err := io.ReadFull(r, dom); err != nil {
			return "", 0, err
		}
		host = strings.TrimSpace(string(dom))
	case socks5AtypIPv6:
		var ip [16]byte
		if _, err := io.ReadFull(r, ip[:]); err != nil {
			return "", 0, err
		}
		host = net.IP(ip[:]).String()
	default:
		return "", 0, fmt.Errorf("unsupported atyp %d", atyp)
	}

	var portBuf [2]byte
	if _, err := io.ReadFull(r, portBuf[:]); err != nil {
		return "", 0, err
	}
	port := int(binary.BigEndian.Uint16(portBuf[:]))
	if host == "" {
		return "", 0, fmt.Errorf("empty target host")
	}
	return host, port, nil
}

func writeSOCKS5Reply(w io.Writer, rep byte, bindIP net.IP, bindPort int) error {
	ip4 := bindIP.To4()
	if ip4 != nil {
		var buf [10]byte
		buf[0] = socks5Version
		buf[1] = rep
		buf[2] = 0x00
		buf[3] = socks5AtypIPv4
		copy(buf[4:8], ip4)
		binary.BigEndian.PutUint16(buf[8:10], uint16(bindPort))
		_, err := w.Write(buf[:])
		return err
	}
	ip16 := bindIP.To16()
	if ip16 == nil {
		ip16 = net.IPv6zero
	}
	var buf [22]byte
	buf[0] = socks5Version
	buf[1] = rep
	buf[2] = 0x00
	buf[3] = socks5AtypIPv6
	copy(buf[4:20], ip16)
	binary.BigEndian.PutUint16(buf[20:22], uint16(bindPort))
	_, err := w.Write(buf[:])
	return err
}

func parseSOCKS5UDPPacket(pkt []byte) (dstHost string, dstPort int, headerLen int, ok bool) {
	// RFC 1928 UDP request: RSV(2) + FRAG(1) + ATYP(1) + DST.ADDR + DST.PORT(2) + DATA
	if len(pkt) < 10 {
		return "", 0, 0, false
	}
	if pkt[0] != 0x00 || pkt[1] != 0x00 || pkt[2] != 0x00 {
		return "", 0, 0, false
	}
	atyp := pkt[3]
	pos := 4
	switch atyp {
	case socks5AtypIPv4:
		if len(pkt) < pos+4+2 {
			return "", 0, 0, false
		}
		dstHost = net.IP(pkt[pos : pos+4]).String()
		pos += 4
	case socks5AtypDomain:
		if len(pkt) < pos+1 {
			return "", 0, 0, false
		}
		domLen := int(pkt[pos])
		pos++
		if domLen == 0 || len(pkt) < pos+domLen+2 {
			return "", 0, 0, false
		}
		dstHost = strings.TrimSpace(string(pkt[pos : pos+domLen]))
		pos += domLen
	case socks5AtypIPv6:
		if len(pkt) < pos+16+2 {
			return "", 0, 0, false
		}
		dstHost = net.IP(pkt[pos : pos+16]).String()
		pos += 16
	default:
		return "", 0, 0, false
	}
	dstPort = int(binary.BigEndian.Uint16(pkt[pos : pos+2]))
	pos += 2
	if dstHost == "" || dstPort <= 0 {
		return "", 0, 0, false
	}
	return dstHost, dstPort, pos, true
}

type socks5UDPSession struct {
	key         string
	remoteConn  net.Conn
	replyHeader []byte
	lastActive  time.Time
}

func (s *Server) handleSOCKS5UDPAssociate(ctrlConn net.Conn, stopCh <-chan struct{}) {
	defer ctrlConn.Close()

	bindIP := net.IPv4(127, 0, 0, 1)
	if ta, ok := ctrlConn.LocalAddr().(*net.TCPAddr); ok && ta.IP != nil && !ta.IP.IsUnspecified() {
		bindIP = ta.IP
	}
	udpNet := "udp4"
	if bindIP.To4() == nil {
		udpNet = "udp6"
	}

	udpConn, err := net.ListenUDP(udpNet, &net.UDPAddr{IP: bindIP, Port: 0})
	if err != nil {
		_ = writeSOCKS5Reply(ctrlConn, socks5RepGeneralFail, net.IPv4zero, 0)
		return
	}
	defer udpConn.Close()

	laddr, _ := udpConn.LocalAddr().(*net.UDPAddr)
	if err := writeSOCKS5Reply(ctrlConn, socks5RepSuccess, laddr.IP, laddr.Port); err != nil {
		return
	}

	var clientTCPIP net.IP
	if ta, ok := ctrlConn.RemoteAddr().(*net.TCPAddr); ok {
		clientTCPIP = ta.IP
	}

	assocDone := make(chan struct{})
	defer close(assocDone)
	go func() {
		defer func() { _ = udpConn.Close() }()
		tcpClosed := make(chan struct{})
		go func() {
			var scratch [64]byte
			for {
				if _, err := ctrlConn.Read(scratch[:]); err != nil {
					close(tcpClosed)
					return
				}
			}
		}()
		select {
		case <-tcpClosed:
		case <-stopCh:
			_ = ctrlConn.Close()
		case <-assocDone:
		}
	}()

	var clientAddrMu sync.RWMutex
	var clientUDPAddr *net.UDPAddr

	var peersMu sync.Mutex
	peers := make(map[string]*socks5UDPSession)
	defer func() {
		peersMu.Lock()
		for k, sess := range peers {
			_ = sess.remoteConn.Close()
			delete(peers, k)
		}
		peersMu.Unlock()
	}()

	bp := socks5UDPBufPool.Get().(*[]byte)
	defer socks5UDPBufPool.Put(bp)
	buf := *bp
	for {
		n, srcAddr, err := udpConn.ReadFromUDP(buf)
		if err != nil {
			return
		}
		if !udpPeerAllowed(clientTCPIP, srcAddr.IP) {
			continue
		}
		clientAddrMu.Lock()
		clientUDPAddr = srcAddr
		clientAddrMu.Unlock()

		dstHost, dstPort, hdrLen, ok := parseSOCKS5UDPPacket(buf[:n])
		if !ok {
			continue
		}
		// 忽略本地广播/组播发现协议，避免噪声
		if ip, perr := netip.ParseAddr(strings.Trim(dstHost, "[]")); perr == nil {
			if ip.IsMulticast() || ip == netip.AddrFrom4([4]byte{255, 255, 255, 255}) {
				continue
			}
		}
		if dstPort == 5353 || dstPort == 1900 || dstPort == 137 || dstPort == 138 {
			continue
		}
		payload := buf[hdrLen:n]

		cfg := s.store.Get()
		rt := router.New(cfg)

		// QUIC (UDP 443) 命中 WebVPN 目标时主动丢弃，引导浏览器回退 TCP 443 走 WebVPN（不泄校园网流量）
		if dstPort == 443 && rt.ShouldProxy(dstHost) {
			continue
		}
		if rt.DecideDirectRule(dstHost) == router.RouteBlock {
			s.blockedCount.Add(1)
			s.emitBlockRateLimited(fmt.Sprintf("s5udp:%s:%d", dstHost, dstPort), "SOCKS5 UDP %s:%d -> 已阻断（直连透传已关闭）", dstHost, dstPort)
			continue
		}

		dstKey := net.JoinHostPort(strings.ToLower(dstHost), strconv.Itoa(dstPort))
		peersMu.Lock()
		sess := peers[dstKey]
		peersMu.Unlock()

		if sess == nil {
			network := "udp4"
			if ip, perr := netip.ParseAddr(strings.Trim(dstHost, "[]")); perr == nil && ip.Is6() {
				network = "udp6"
			}
			dialTarget := net.JoinHostPort(strings.Trim(dstHost, "[]"), strconv.Itoa(dstPort))
			ctx, cancel := context.WithTimeout(context.Background(), 4*time.Second)
			upConn, derr := s.dialDirect(ctx, network, dialTarget)
			cancel()
			if derr != nil {
				s.emitLog("DIRECT", "warn", "SOCKS5 UDP %s:%d -> 直连失败: %v", dstHost, dstPort, derr)
				continue
			}

			replyHdr := make([]byte, hdrLen)
			copy(replyHdr, buf[:hdrLen])
			replyHdr[0], replyHdr[1], replyHdr[2] = 0x00, 0x00, 0x00

			newSess := &socks5UDPSession{
				key:         dstKey,
				remoteConn:  upConn,
				replyHeader: replyHdr,
				lastActive:  time.Now(),
			}
			peersMu.Lock()
			if existing := peers[dstKey]; existing != nil {
				_ = upConn.Close()
				sess = existing
			} else {
				if len(peers) >= socks5UDPMaxPeers {
					evictOldestUDPSessionLocked(peers)
				}
				peers[dstKey] = newSess
				sess = newSess
				s.directCount.Add(1)
				if dstPort != 53 {
					s.emitLog("DIRECT", "info", "SOCKS5 UDP %s:%d (直连透传)", dstHost, dstPort)
				}
				go s.pumpSOCKS5UDPReply(udpConn, newSess, &clientAddrMu, &clientUDPAddr, &peersMu, peers, assocDone)
			}
			peersMu.Unlock()
		}

		peersMu.Lock()
		sess.lastActive = time.Now()
		peersMu.Unlock()

		if _, werr := sess.remoteConn.Write(payload); werr != nil {
			peersMu.Lock()
			if peers[dstKey] == sess {
				delete(peers, dstKey)
			}
			peersMu.Unlock()
			_ = sess.remoteConn.Close()
			continue
		}
		if s.tracker != nil {
			s.tracker.AddDirectUp(int64(len(payload)))
		}
	}
}

func (s *Server) pumpSOCKS5UDPReply(
	udpConn *net.UDPConn,
	sess *socks5UDPSession,
	clientAddrMu *sync.RWMutex,
	clientUDPAddr **net.UDPAddr,
	peersMu *sync.Mutex,
	peers map[string]*socks5UDPSession,
	assocDone <-chan struct{},
) {
	defer func() {
		_ = sess.remoteConn.Close()
		peersMu.Lock()
		if peers[sess.key] == sess {
			delete(peers, sess.key)
		}
		peersMu.Unlock()
	}()

	hdrLen := len(sess.replyHeader)
	bp := socks5UDPBufPool.Get().(*[]byte)
	defer socks5UDPBufPool.Put(bp)
	buf := *bp
	copy(buf[:hdrLen], sess.replyHeader)

	for {
		select {
		case <-assocDone:
			return
		default:
		}
		_ = sess.remoteConn.SetReadDeadline(time.Now().Add(socks5UDPIdleTimeout))
		n, err := sess.remoteConn.Read(buf[hdrLen:])
		if n > 0 {
			if s.tracker != nil {
				s.tracker.AddDirectDown(int64(n))
			}
			peersMu.Lock()
			sess.lastActive = time.Now()
			peersMu.Unlock()

			clientAddrMu.RLock()
			dst := *clientUDPAddr
			clientAddrMu.RUnlock()
			if dst != nil {
				if _, werr := udpConn.WriteToUDP(buf[:hdrLen+n], dst); werr != nil {
					return
				}
			}
		}
		if err != nil {
			return
		}
	}
}

func evictOldestUDPSessionLocked(peers map[string]*socks5UDPSession) {
	var oldestKey string
	var oldestTime time.Time
	for k, v := range peers {
		if oldestKey == "" || v.lastActive.Before(oldestTime) {
			oldestKey = k
			oldestTime = v.lastActive
		}
	}
	if oldestKey != "" {
		_ = peers[oldestKey].remoteConn.Close()
		delete(peers, oldestKey)
	}
}

func udpPeerAllowed(tcpIP, udpIP net.IP) bool {
	if tcpIP == nil || udpIP == nil {
		return true
	}
	if tcpIP.IsLoopback() && udpIP.IsLoopback() {
		return true
	}
	return tcpIP.Equal(udpIP)
}
