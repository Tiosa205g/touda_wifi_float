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
		ctx, cancel := context.WithTimeout(context.Background(), 3*time.Second)
		resolved, err := m.dnsHandler.ResolveRealIPv4(ctx, targetHost)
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

	const udpIdleTimeout = 60 * time.Second
	done := make(chan struct{}, 2)

	go func() {
		buf := make([]byte, 64*1024)
		for {
			_ = clientConn.SetReadDeadline(time.Now().Add(udpIdleTimeout))
			n, err := clientConn.Read(buf)
			if n > 0 {
				m.tracker.AddUp(int64(n))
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
		buf := make([]byte, 64*1024)
		for {
			_ = upConn.SetReadDeadline(time.Now().Add(udpIdleTimeout))
			n, err := upConn.Read(buf)
			if n > 0 {
				m.tracker.AddDown(int64(n))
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
