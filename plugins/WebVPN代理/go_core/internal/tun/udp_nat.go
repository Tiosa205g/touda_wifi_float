//go:build windows

package tun

import (
	"context"
	"net"
	"net/netip"
	"strconv"
	"time"
)

// handleDirectUDPSession 将一条来自 TUN 的 UDP 会话直接经物理出口网卡透传到目标地址，并回写响应给 TUN 客户端。
func (m *Manager) handleDirectUDPSession(clientConn net.Conn, targetHost string, dstIP netip.Addr, dstPort uint16) {
	defer clientConn.Close()

	realIP := dstIP
	if IsFakeIP(dstIP) {
		if parsed, perr := netip.ParseAddr(targetHost); perr == nil && (IsFakeIP(parsed) || IsReservedFakeOrBenchmarkIP(parsed)) {
			m.emitLog("DIRECT", "warn", "TUN UDP %s:%d -> FakeIP 映射已失效，拒绝外拨", targetHost, dstPort)
			return
		}
		ctx, cancel := context.WithTimeout(context.Background(), 3*time.Second)
		resolved, err := m.dnsHandler.ResolveRealIP(ctx, "udp", targetHost)
		cancel()
		if err != nil {
			m.emitLog("DIRECT", "warn", "TUN UDP %s:%d -> 无法解析真实地址: %v", targetHost, dstPort, err)
			return
		}
		realIP = resolved
	}

	network := "udp4"
	if realIP.Is6() {
		network = "udp6"
	}
	targetAddr := net.JoinHostPort(realIP.String(), strconv.Itoa(int(dstPort)))
	ctx, cancel := context.WithTimeout(context.Background(), 5*time.Second)
	upConn, err := m.DirectDialContext(ctx, network, targetAddr)
	cancel()
	if err != nil {
		m.emitLog("DIRECT", "warn", "TUN UDP %s:%d -> 直连失败: %v", targetHost, dstPort, err)
		return
	}
	defer upConn.Close()

	const udpIdleTimeout = 45 * time.Second
	const udpBufSize = 16 * 1024 // Wintun MTU=1500，16KB 足够容纳常见 UDP/DNS/分片包并大幅降低空载常驻内存
	done := make(chan struct{}, 2)

	go func() {
		buf := make([]byte, udpBufSize)
		for {
			_ = clientConn.SetReadDeadline(time.Now().Add(udpIdleTimeout))
			n, err := clientConn.Read(buf)
			if n > 0 {
				m.tracker.AddDirectUp(int64(n))
				if _, werr := upConn.Write(buf[:n]); werr != nil {
					break
				}
			}
			if err != nil {
				break
			}
		}
		done <- struct{}{}
	}()

	go func() {
		buf := make([]byte, udpBufSize)
		for {
			_ = upConn.SetReadDeadline(time.Now().Add(udpIdleTimeout))
			n, err := upConn.Read(buf)
			if n > 0 {
				m.tracker.AddDirectDown(int64(n))
				if _, werr := clientConn.Write(buf[:n]); werr != nil {
					break
				}
			}
			if err != nil {
				break
			}
		}
		done <- struct{}{}
	}()

	<-done
}
