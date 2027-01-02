//go:build windows

package tun

import (
	"context"
	"encoding/binary"
	"errors"
	"fmt"
	"io"
	"log"
	"net"
	"net/netip"
	"runtime/debug"
	"slices"
	"strconv"
	"strings"
	"sync"
	"sync/atomic"
	"syscall"
	"time"

	"github.com/metacubex/gvisor/pkg/buffer"
	"github.com/metacubex/gvisor/pkg/tcpip"
	"github.com/metacubex/gvisor/pkg/tcpip/adapters/gonet"
	"github.com/metacubex/gvisor/pkg/tcpip/header"
	"github.com/metacubex/gvisor/pkg/tcpip/link/channel"
	"github.com/metacubex/gvisor/pkg/tcpip/network/ipv4"
	"github.com/metacubex/gvisor/pkg/tcpip/network/ipv6"
	"github.com/metacubex/gvisor/pkg/tcpip/stack"
	"github.com/metacubex/gvisor/pkg/tcpip/transport/icmp"
	"github.com/metacubex/gvisor/pkg/tcpip/transport/tcp"
	"github.com/metacubex/gvisor/pkg/tcpip/transport/udp"
	"github.com/metacubex/gvisor/pkg/waiter"
	"golang.org/x/sys/windows"
	"golang.zx2c4.com/wintun"

	"stu-webvpn4all/internal/config"
	"stu-webvpn4all/internal/logbuf"
	"stu-webvpn4all/internal/proxy"
	"stu-webvpn4all/internal/router"
	"stu-webvpn4all/internal/traffic"
)

const (
	tunStackNICID = tcpip.NICID(1)
	tunMetric     = uint32(5) // 低于物理网卡及常见 10GbE 跃点(10+)，高于 Clash TUN(0/1) 实现自动让路兼容
)

// TunStatus 暴露给控制面板和托盘展示当前 TUN 运行状态与多网卡兼容拓扑。
type TunStatus struct {
	Running          bool     `json:"running"`
	DesiredEnabled   bool     `json:"desired_enabled"`
	StandbyForClash  bool     `json:"standby_for_clash"`
	AdapterName      string   `json:"adapter_name"`
	IPv4             string   `json:"ipv4"`
	DNSv4            string   `json:"dns_v4"`
	DNSv6            string   `json:"dns_v6,omitempty"`
	MTU              int      `json:"mtu"`
	Error            string   `json:"error,omitempty"`
	PrimaryPhysName  string   `json:"primary_phys_name,omitempty"`
	PrimaryPhysIP    string   `json:"primary_phys_ip,omitempty"`
	ClashTUNActive   bool     `json:"clash_tun_active"`
	ClashTUNNames    []string `json:"clash_tun_names,omitempty"`
	VirtualNICCount  int      `json:"virtual_nic_count"`
	VirtualNICNames  []string `json:"virtual_nic_names,omitempty"`
	TCPWebVPNCount   int64    `json:"tcp_webvpn_count"`
	TCPDirectCount   int64    `json:"tcp_direct_count"`
	UDPDirectCount   int64    `json:"udp_direct_count"`
}

type Manager struct {
	store         *config.Store
	proxySrv      *proxy.Server
	tracker       *traffic.Tracker
	logHub        *logbuf.Hub
	onStateChange func()

	opMu            sync.Mutex
	mu              sync.Mutex
	desiredRunning  bool
	standbyForClash bool
	running         bool
	lastErr         string
	adapter         *wintun.Adapter
	adapterName     string
	session         wintun.Session
	readWait        windows.Handle
	luid            uint64
	ep              *channel.Endpoint
	ipStack         *stack.Stack
	stopCh          chan struct{}
	wg              sync.WaitGroup

	watchOnce sync.Once
	watchStop chan struct{}

	fakePool   *FakeIPPool
	dnsHandler *DNSHandler

	netMu   sync.RWMutex
	netSnap NetworkSnapshot

	lastBlockLogMu sync.Mutex
	lastBlockLogAt map[string]time.Time

	tcpWebVPNCount atomic.Int64
	tcpDirectCount atomic.Int64
	udpDirectCount atomic.Int64
}

func NewManager(store *config.Store, proxySrv *proxy.Server, tracker *traffic.Tracker, logHub *logbuf.Hub, onStateChange func()) *Manager {
	m := &Manager{
		store:          store,
		proxySrv:       proxySrv,
		tracker:        tracker,
		logHub:         logHub,
		onStateChange:  onStateChange,
		fakePool:       NewFakeIPPool(),
		lastBlockLogAt: make(map[string]time.Time),
	}
	m.dnsHandler = NewDNSHandler(
		store,
		m.fakePool,
		m.upstreamDNSServers,
		m.DirectDialContext,
		m.emitLog,
		func() {
			if m.proxySrv != nil {
				m.proxySrv.AddBlocked()
			}
		},
	)
	m.dnsHandler.SetAutoBypassChecker(func(host string) bool {
		if m.proxySrv == nil {
			return false
		}
		_, bypassed := m.proxySrv.IsAutoBypassed(host)
		return bypassed
	})
	m.dnsHandler.SetBlockLogFunc(m.emitBlockRateLimited)
	m.RefreshNetworkState()
	return m
}

func (m *Manager) StartWatcher() {
	m.watchOnce.Do(func() {
		ch := make(chan struct{})
		m.watchStop = ch
		go m.watchLoop(ch)
	})
}

func (m *Manager) Close() {
	m.Stop()
	if m.watchStop != nil {
		select {
		case <-m.watchStop:
		default:
			close(m.watchStop)
		}
	}
}

func (m *Manager) notifyChange() {
	if m.onStateChange != nil {
		m.onStateChange()
	}
}

func (m *Manager) emitLog(tag, level, format string, args ...any) {
	if m.logHub != nil {
		m.logHub.Add(tag, level, fmt.Sprintf(format, args...))
	}
}

func (m *Manager) IsRunning() bool {
	m.mu.Lock()
	defer m.mu.Unlock()
	return m.running
}

func (m *Manager) IsStandby() bool {
	m.mu.Lock()
	defer m.mu.Unlock()
	return m.standbyForClash
}

func (m *Manager) IsEnabledOrStandby() bool {
	m.mu.Lock()
	defer m.mu.Unlock()
	return m.desiredRunning
}

// OnRuleChanged 在分流规则或直连透传开关变更时清空真实 DNS 缓存与系统 DNS 缓存，保留 FakeIP 反查映射以避免在途/缓存连接黑洞与串域名。
func (m *Manager) OnRuleChanged() {
	if m.dnsHandler != nil {
		m.dnsHandler.ClearCache()
	}
	if m.IsRunning() {
		TriggerFlushDNSResolverCache()
	}
}

func primaryPhysChanged(a, b *NICInfo) bool {
	if a == nil && b == nil {
		return false
	}
	if a == nil || b == nil {
		return true
	}
	if a.LUID != b.LUID {
		return true
	}
	return !slices.Equal(a.IPv4Addrs, b.IPv4Addrs) ||
		!slices.Equal(a.DNSv4, b.DNSv4) ||
		!slices.Equal(a.DNSv6, b.DNSv6)
}

func (m *Manager) RefreshNetworkState() NetworkSnapshot {
	cfg := m.store.Get()
	snap := DiscoverNetworkState(cfg.TunName)
	m.netMu.Lock()
	changed := primaryPhysChanged(m.netSnap.PrimaryPhys, snap.PrimaryPhys)
	m.netSnap = snap
	m.netMu.Unlock()
	if changed && m.dnsHandler != nil {
		m.dnsHandler.ClearCache()
	}
	return snap
}

func (m *Manager) NetworkSnapshot() NetworkSnapshot {
	m.netMu.RLock()
	defer m.netMu.RUnlock()
	return m.netSnap
}

func (m *Manager) upstreamDNSServers() []string {
	snap := m.NetworkSnapshot()
	seen := make(map[string]struct{}, 6)
	var servers []string
	add := func(s string) {
		s = strings.TrimSpace(s)
		if s == "" {
			return
		}
		key := strings.ToLower(s)
		if _, dup := seen[key]; dup {
			return
		}
		seen[key] = struct{}{}
		servers = append(servers, s)
	}
	if snap.PrimaryPhys != nil {
		for _, s := range snap.PrimaryPhys.DNSv4 {
			add(s)
		}
		if snap.PrimaryPhys.IPv6Index != 0 && snap.PrimaryPhys.HasDefaultV6 {
			for _, s := range snap.PrimaryPhys.DNSv6 {
				add(s)
			}
		}
	}
	add("223.5.5.5")
	add("114.114.114.114")
	return servers
}

// DirectDialContext 在本程序 TUN 运行时或检测到 Clash TUN 且未启用上游中转时：
// 1. 先通过物理网卡 DNS 解析域名真实 IP（彻底避开 Clash FakeIP 198.18.x.y 污染）；
// 2. 通过 IP_UNICAST_IF / IPV6_UNICAST_IF 强制从物理出口网卡发出，杜绝回环或误走虚拟网卡。
func (m *Manager) DirectDialContext(ctx context.Context, network, addr string) (net.Conn, error) {
	host, port, err := net.SplitHostPort(addr)
	cleanHost := ""
	isIP := false
	if err == nil {
		cleanHost = strings.Trim(strings.ToLower(strings.TrimSpace(host)), "[]")
		if cleanHost == "localhost" || cleanHost == "127.0.0.1" || cleanHost == "::1" {
			return (&net.Dialer{Timeout: 12 * time.Second, KeepAlive: 30 * time.Second}).DialContext(ctx, network, addr)
		}
		if ip, perr := netip.ParseAddr(cleanHost); perr == nil {
			ip = ip.Unmap()
			if IsFakeIP(ip) || IsReservedFakeOrBenchmarkIP(ip) {
				return nil, fmt.Errorf("拒绝向保留/FakeIP 地址 %s 直接拨号", ip)
			}
			isIP = true
			if ip.IsLoopback() || ip.IsLinkLocalUnicast() {
				return (&net.Dialer{Timeout: 12 * time.Second, KeepAlive: 30 * time.Second}).DialContext(ctx, network, addr)
			}
		}
	}

	cfg := m.store.Get()
	tunRunning := m.IsRunning()
	snap := m.NetworkSnapshot()
	if tunRunning && (snap.PrimaryPhys == nil || snap.PrimaryPhys.Index == 0) {
		snap = m.RefreshNetworkState()
		if snap.PrimaryPhys == nil || snap.PrimaryPhys.Index == 0 {
			return nil, fmt.Errorf("TUN 运行中但未检测到可用物理出口网卡，已拒绝未绑定拨号以防止自环")
		}
	}
	needPhysBind := (tunRunning || (snap.ClashTUNActive && !cfg.UseUpstreamProxy)) &&
		snap.PrimaryPhys != nil && snap.PrimaryPhys.Index != 0

	dialer := &net.Dialer{
		Timeout:   15 * time.Second,
		KeepAlive: 30 * time.Second,
	}
	dialAddr := addr
	if needPhysBind {
		idx4 := snap.PrimaryPhys.Index
		idx6 := snap.PrimaryPhys.IPv6Index
		dialer.Control = func(netw, _ string, c syscall.RawConn) error {
			return BindSocketToInterface(netw, c, idx4, idx6)
		}
		// 若目标为域名（如 webvpn.stu.edu.cn），经物理网卡真实 DNS 解析，绕过 Fake-IP；失败时严禁回退系统 DNS
		if !isIP && cleanHost != "" && port != "" && m.dnsHandler != nil {
			realIP, rerr := m.dnsHandler.ResolveRealIP(ctx, network, cleanHost)
			if rerr != nil || !realIP.IsValid() {
				if rerr == nil {
					rerr = fmt.Errorf("empty resolved IP")
				}
				return nil, fmt.Errorf("物理网卡解析 %s 失败: %w", cleanHost, rerr)
			}
			dialAddr = net.JoinHostPort(realIP.String(), port)
		}
	}
	return dialer.DialContext(ctx, network, dialAddr)
}

func (m *Manager) Start() error {
	m.opMu.Lock()
	defer m.opMu.Unlock()

	m.mu.Lock()
	m.desiredRunning = true
	if m.running {
		m.mu.Unlock()
		return nil
	}
	m.lastErr = ""
	m.mu.Unlock()

	if !windows.GetCurrentProcessToken().IsElevated() {
		m.mu.Lock()
		m.desiredRunning = false
		m.mu.Unlock()
		err := fmt.Errorf("开启 TUN 模式需要 Windows 管理员权限")
		m.setLastErr(err.Error())
		return err
	}

	snap := m.RefreshNetworkState()
	if snap.ClashTUNActive {
		m.mu.Lock()
		m.standbyForClash = true
		m.mu.Unlock()
		m.emitLog("TUN", "warn", "检测到 Clash TUN (%v) 正在运行：本程序 TUN 已自动进入兼容避让状态（不争抢路由与 DNS，请保持「代理模式」开启配合 Clash 分流；关闭 Clash TUN 后自动接管）", snap.ClashTUNNames)
		m.notifyChange()
		return nil
	}

	if err := m.startAdapterLocked(); err != nil {
		m.mu.Lock()
		m.desiredRunning = false
		m.standbyForClash = false
		m.mu.Unlock()
		return err
	}
	return nil
}

func (m *Manager) startAdapterLocked() error {
	m.mu.Lock()
	if m.running {
		m.standbyForClash = false
		m.mu.Unlock()
		return nil
	}
	m.lastErr = ""
	m.mu.Unlock()

	if err := EnsureWintunDLL(); err != nil {
		m.setLastErr(err.Error())
		return err
	}

	cfg := m.store.Get()
	tunName := strings.TrimSpace(cfg.TunName)
	if tunName == "" {
		tunName = config.DefaultTunName
	}
	mtu := cfg.TunMTU
	if mtu <= 0 {
		mtu = config.DefaultTunMTU
	}

	snap := m.RefreshNetworkState()
	if snap.ClashTUNActive {
		m.mu.Lock()
		m.standbyForClash = true
		m.mu.Unlock()
		return nil
	}
	if snap.PrimaryPhys != nil {
		m.emitLog("TUN", "info", "检测到物理出口网卡: %s (%v)", snap.PrimaryPhys.Name, snap.PrimaryPhys.IPv4Addrs)
	} else {
		m.emitLog("TUN", "warn", "未检测到常规物理出口网卡，将使用系统默认路由")
	}
	if len(snap.OtherVirtualNICs) > 0 {
		var names []string
		for _, v := range snap.OtherVirtualNICs {
			names = append(names, v.Name)
		}
		m.emitLog("TUN", "info", "已识别虚拟网卡并保留其独立网段路由: %s", strings.Join(names, ", "))
	}

	wt, err := wintun.CreateAdapter(tunName, "STU-WebVPN", &stuWebVPNAdapterGUID)
	if err != nil {
		err = fmt.Errorf("创建 Wintun 虚拟网卡失败: %w", err)
		m.setLastErr(err.Error())
		return err
	}
	sess, err := wt.StartSession(0x400000) // 4 MiB ring（兼顾千兆突发与低内存占用）
	if err != nil {
		_ = wt.Close()
		err = fmt.Errorf("启动 Wintun 会话失败: %w", err)
		m.setLastErr(err.Error())
		return err
	}
	luid := wt.LUID()

	v4Prefix := netip.MustParsePrefix(tunAdapterIPv4 + "/30")
	v6Prefix := netip.MustParsePrefix(tunAdapterIPv6 + "/64")
	dns4 := netip.MustParseAddr(tunAdapterDNS4)
	dns6 := netip.MustParseAddr(tunAdapterDNS6)
	if err := configureTunInterface(luid, tunName, v4Prefix, v6Prefix, dns4, dns6, uint32(mtu), tunMetric); err != nil {
		sess.End()
		cleanupTunInterface(luid, tunName)
		_ = wt.Close()
		m.setLastErr(err.Error())
		return err
	}

	ep := channel.New(256, uint32(mtu), "")
	s := stack.New(stack.Options{
		NetworkProtocols: []stack.NetworkProtocolFactory{
			ipv4.NewProtocol,
			ipv6.NewProtocol,
		},
		TransportProtocols: []stack.TransportProtocolFactory{
			tcp.NewProtocol,
			udp.NewProtocol,
			icmp.NewProtocol4,
			icmp.NewProtocol6,
		},
	})

	// 收紧 gVisor 默认 TCP 收发缓冲区（默认 1MB / 最高 4MB 会导致多连接时内存飙升至数百 MB）
	rcvOpt := tcpip.TCPReceiveBufferSizeRangeOption{Min: 4 << 10, Default: 64 << 10, Max: 512 << 10}
	_ = s.SetTransportProtocolOption(tcp.ProtocolNumber, &rcvOpt)
	sndOpt := tcpip.TCPSendBufferSizeRangeOption{Min: 4 << 10, Default: 64 << 10, Max: 512 << 10}
	_ = s.SetTransportProtocolOption(tcp.ProtocolNumber, &sndOpt)
	sackOpt := tcpip.TCPSACKEnabled(true)
	_ = s.SetTransportProtocolOption(tcp.ProtocolNumber, &sackOpt)
	modOpt := tcpip.TCPModerateReceiveBufferOption(true)
	_ = s.SetTransportProtocolOption(tcp.ProtocolNumber, &modOpt)

	if tcperr := s.CreateNIC(tunStackNICID, ep); tcperr != nil {
		s.Close()
		sess.End()
		cleanupTunInterface(luid, tunName)
		_ = wt.Close()
		err = fmt.Errorf("初始化 gVisor 协议栈 NIC 失败: %v", tcperr)
		m.setLastErr(err.Error())
		return err
	}
	_ = s.SetSpoofing(tunStackNICID, true)
	_ = s.SetPromiscuousMode(tunStackNICID, true)
	s.SetRouteTable([]tcpip.Route{
		{Destination: header.IPv4EmptySubnet, NIC: tunStackNICID},
		{Destination: header.IPv6EmptySubnet, NIC: tunStackNICID},
	})

	tcpFwd := tcp.NewForwarder(s, 0, 512, m.handleTCP)
	s.SetTransportProtocolHandler(tcp.ProtocolNumber, tcpFwd.HandlePacket)

	udpFwd := udp.NewForwarder(s, m.handleUDP)
	s.SetTransportProtocolHandler(udp.ProtocolNumber, udpFwd.HandlePacket)

	stopCh := make(chan struct{})
	m.mu.Lock()
	m.adapter = wt
	m.adapterName = tunName
	m.session = sess
	m.readWait = sess.ReadWaitEvent()
	m.luid = luid
	m.ep = ep
	m.ipStack = s
	m.stopCh = stopCh
	m.running = true
	m.standbyForClash = false
	m.lastErr = ""
	m.mu.Unlock()

	m.wg.Add(2)
	go m.readFromWintunLoop(stopCh, sess, sess.ReadWaitEvent(), ep)
	go m.writeToWintunLoop(stopCh, sess, ep)

	// 在 Wintun 收发循环就绪后再异步清空系统 DNS 缓存，避免 Dnscache RPC 阻塞控制接口
	TriggerFlushDNSResolverCache()

	m.emitLog("TUN", "ok", "TUN 虚拟网卡 [%s] 已启动 (%s/30, DNS %s / %s, MTU %d)", tunName, tunAdapterIPv4, tunAdapterDNS4, tunAdapterDNS6, mtu)
	log.Printf("[TUN] 已启动虚拟网卡 %s (%s/30, DNS %s / %s)", tunName, tunAdapterIPv4, tunAdapterDNS4, tunAdapterDNS6)
	m.notifyChange()
	return nil
}

func (m *Manager) Stop() {
	m.opMu.Lock()
	defer m.opMu.Unlock()

	m.mu.Lock()
	m.desiredRunning = false
	wasStandby := m.standbyForClash
	m.standbyForClash = false
	m.mu.Unlock()
	m.stopAdapterLocked(wasStandby)
}

func (m *Manager) stopAdapterLocked(logStandby bool) {
	m.mu.Lock()
	if !m.running {
		m.mu.Unlock()
		if logStandby {
			m.notifyChange()
		}
		return
	}
	m.running = false
	stopCh := m.stopCh
	sess := m.session
	readWait := m.readWait
	wt := m.adapter
	tunName := m.adapterName
	luid := m.luid
	ep := m.ep
	s := m.ipStack

	m.stopCh = nil
	m.adapter = nil
	m.adapterName = ""
	m.luid = 0
	m.ep = nil
	m.ipStack = nil
	m.mu.Unlock()

	if stopCh != nil {
		close(stopCh)
	}
	if readWait != 0 {
		_ = windows.SetEvent(readWait)
	}
	if ep != nil {
		ep.Close()
	}
	m.wg.Wait()

	if s != nil {
		s.Close()
	}
	if sess != (wintun.Session{}) {
		sess.End()
	}
	cleanupTunInterface(luid, tunName)
	if wt != nil {
		_ = wt.Close()
	}
	// 适配器销毁后再异步清空系统 DNS 缓存和内存映射，避免关闭瞬间残留 FakeIP 或阻塞 RPC
	TriggerFlushDNSResolverCache()
	m.fakePool.Clear()
	if m.dnsHandler != nil {
		m.dnsHandler.ClearCache()
	}
	debug.FreeOSMemory()
	m.emitLog("TUN", "info", "TUN 虚拟网卡已关闭并清理路由与 DNS 缓存")
	log.Printf("[TUN] 已关闭并清理")
	m.notifyChange()
}

func (m *Manager) setLastErr(msg string) {
	m.mu.Lock()
	m.lastErr = msg
	m.mu.Unlock()
}

func (m *Manager) Status() TunStatus {
	cfg := m.store.Get()
	snap := m.NetworkSnapshot()
	m.mu.Lock()
	running := m.running
	desired := m.desiredRunning
	standby := m.standbyForClash
	lastErr := m.lastErr
	m.mu.Unlock()

	st := TunStatus{
		Running:         running,
		DesiredEnabled:  desired,
		StandbyForClash: standby,
		AdapterName:     cfg.TunName,
		IPv4:            tunAdapterIPv4 + "/30",
		DNSv4:           tunAdapterDNS4,
		DNSv6:           tunAdapterDNS6,
		MTU:             cfg.TunMTU,
		Error:           lastErr,
		ClashTUNActive:  snap.ClashTUNActive,
		ClashTUNNames:   append([]string(nil), snap.ClashTUNNames...),
		VirtualNICCount: len(snap.OtherVirtualNICs),
		TCPWebVPNCount:  m.tcpWebVPNCount.Load(),
		TCPDirectCount:  m.tcpDirectCount.Load(),
		UDPDirectCount:  m.udpDirectCount.Load(),
	}
	if snap.PrimaryPhys != nil {
		st.PrimaryPhysName = snap.PrimaryPhys.Name
		if len(snap.PrimaryPhys.IPv4Addrs) > 0 {
			st.PrimaryPhysIP = snap.PrimaryPhys.IPv4Addrs[0]
		}
	}
	for _, v := range snap.OtherVirtualNICs {
		st.VirtualNICNames = append(st.VirtualNICNames, v.Name)
	}
	return st
}

func (m *Manager) readFromWintunLoop(stopCh <-chan struct{}, sess wintun.Session, readWait windows.Handle, ep *channel.Endpoint) {
	defer m.wg.Done()
	for {
		select {
		case <-stopCh:
			return
		default:
		}
		pkt, err := sess.ReceivePacket()
		switch err {
		case nil:
			if len(pkt) >= 20 {
				var proto tcpip.NetworkProtocolNumber
				switch pkt[0] >> 4 {
				case 4:
					proto = ipv4.ProtocolNumber
				case 6:
					proto = ipv6.ProtocolNumber
				}
				if proto != 0 {
					pb := stack.NewPacketBuffer(stack.PacketBufferOptions{
						Payload: buffer.MakeWithData(pkt),
					})
					ep.InjectInbound(proto, pb)
					pb.DecRef()
				}
			}
			sess.ReleaseReceivePacket(pkt)
		case windows.ERROR_NO_MORE_ITEMS:
			_, _ = windows.WaitForSingleObject(readWait, 200)
		case windows.ERROR_HANDLE_EOF:
			return
		default:
			select {
			case <-stopCh:
				return
			case <-time.After(10 * time.Millisecond):
			}
		}
	}
}

func (m *Manager) writeToWintunLoop(stopCh <-chan struct{}, sess wintun.Session, ep *channel.Endpoint) {
	defer m.wg.Done()
	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	go func() {
		<-stopCh
		cancel()
	}()
	for {
		pkt := ep.ReadContext(ctx)
		if pkt == nil {
			return
		}
		totalLen := pkt.Size()
		if totalLen > 0 {
			if out, err := sess.AllocateSendPacket(totalLen); err == nil {
				vl, offset := pkt.AsViewList()
				dst := out
				for v := vl.Front(); v != nil && len(dst) > 0; v = v.Next() {
					chunk := v.AsSlice()
					if offset > 0 {
						if offset >= len(chunk) {
							offset -= len(chunk)
							continue
						}
						chunk = chunk[offset:]
						offset = 0
					}
					n := copy(dst, chunk)
					dst = dst[n:]
				}
				sess.SendPacket(out)
			}
		}
		pkt.DecRef()
	}
}

func (m *Manager) watchLoop(stopCh <-chan struct{}) {
	tk := time.NewTicker(2500 * time.Millisecond)
	defer tk.Stop()
	for {
		select {
		case <-stopCh:
			return
		case <-tk.C:
			snap := m.RefreshNetworkState()
			m.mu.Lock()
			desired := m.desiredRunning
			running := m.running
			standby := m.standbyForClash
			m.mu.Unlock()

			if !desired {
				continue
			}
			if snap.ClashTUNActive && running {
				// 检测到用户开启了 Clash TUN：立刻让出 0.0.0.0/1 路由与 DNS，避免 FakeIP 冲突
				m.opMu.Lock()
				m.mu.Lock()
				stillNeedStop := m.desiredRunning && m.running
				if stillNeedStop {
					m.standbyForClash = true
				}
				m.mu.Unlock()
				if stillNeedStop {
					m.emitLog("TUN", "warn", "检测到 Clash TUN (%v) 已开启：本程序 TUN 已自动让路避让（由 Clash 分流转发至本地代理）", snap.ClashTUNNames)
					m.stopAdapterLocked(true)
				}
				m.opMu.Unlock()
			} else if !snap.ClashTUNActive && standby && !running {
				// Clash TUN 已关闭：自动恢复本程序 TUN 虚拟网卡
				m.opMu.Lock()
				m.mu.Lock()
				stillNeedStart := m.desiredRunning && m.standbyForClash && !m.running
				m.mu.Unlock()
				if stillNeedStart {
					m.emitLog("TUN", "info", "检测到 Clash TUN 已关闭，正在自动恢复本程序 TUN 虚拟网卡...")
					if err := m.startAdapterLocked(); err != nil {
						m.emitLog("TUN", "err", "自动恢复 TUN 失败: %v", err)
					}
				}
				m.opMu.Unlock()
			}
		}
	}
}

func (m *Manager) isVirtualSubnet(ip netip.Addr) bool {
	if !ip.IsValid() {
		return false
	}
	snap := m.NetworkSnapshot()
	for _, pfx := range snap.VirtualSubnets {
		if pfx.Contains(ip) {
			return true
		}
	}
	return false
}

func (m *Manager) emitBlockRateLimited(key, format string, args ...any) {
	now := time.Now()
	m.lastBlockLogMu.Lock()
	prev := m.lastBlockLogAt[key]
	if now.Sub(prev) < 5*time.Second {
		m.lastBlockLogMu.Unlock()
		return
	}
	if len(m.lastBlockLogAt) > 512 {
		m.lastBlockLogAt = make(map[string]time.Time)
	}
	m.lastBlockLogAt[key] = now
	m.lastBlockLogMu.Unlock()
	m.emitLog("BLOCK", "warn", format, args...)
}

func (m *Manager) handleTCP(r *tcp.ForwarderRequest) {
	id := r.ID()
	dstIP, ok := netip.AddrFromSlice(id.LocalAddress.AsSlice())
	if !ok {
		r.Complete(true)
		return
	}
	dstIP = dstIP.Unmap()
	dstPort := int(id.LocalPort)

	var wq waiter.Queue
	ep, tcperr := r.CreateEndpoint(&wq)
	if tcperr != nil {
		r.Complete(true)
		return
	}
	r.Complete(false)
	// 开启短周期 Keepalive，避免异常退出的应用/僵死连接在 gVisor 栈内长期占留缓冲区
	ep.SocketOptions().SetKeepAlive(true)
	kaIdle := tcpip.KeepaliveIdleOption(45 * time.Second)
	_ = ep.SetSockOpt(&kaIdle)
	kaIntvl := tcpip.KeepaliveIntervalOption(15 * time.Second)
	_ = ep.SetSockOpt(&kaIntvl)
	_ = ep.SetSockOptInt(tcpip.KeepaliveCountOption, 3)
	clientConn := gonet.NewTCPConn(&wq, ep)

	go m.processTCPConn(clientConn, dstIP, dstPort)
}

func (m *Manager) processTCPConn(clientConn net.Conn, dstIP netip.Addr, dstPort int) {
	fakeDomain, isFake := m.fakePool.Lookup(dstIP)
	baseHost := dstIP.String()
	if isFake && fakeDomain != "" {
		baseHost = fakeDomain
	}

	isOurDNS := dstIP.String() == tunAdapterDNS4 || strings.EqualFold(dstIP.String(), tunAdapterDNS6)

	// 1. 其他虚拟网卡（Tailscale / ZeroTier / WSL / VMware 等）所属网段优先透传，不劫持其内部 DNS
	if !isFake && !isOurDNS && m.isVirtualSubnet(dstIP) {
		m.passthroughTUNDirect(clientConn, baseHost, dstIP, dstPort, "虚拟网卡网段直连")
		return
	}

	// 2. 截获 TCP 53 DNS 查询
	if dstPort == 53 && (!isFake || isOurDNS) {
		m.handleTCPDNS(clientConn)
		return
	}

	// 3. 拦截 DoT (TCP 853)，引导客户端回落至 TUN 53 端口
	if !isFake && dstPort == 853 {
		m.emitBlockRateLimited("dot:"+baseHost, "TUN TCP %s:853 (DoT) -> 已拦截以引导回落至 TUN DNS", baseHost)
		_ = clientConn.Close()
		return
	}

	// 4. 首包嗅探，判断是否为支持走 WebVPN 的协议（TLS 或 明文 HTTP）
	peekBuf := make([]byte, 2048)
	_ = clientConn.SetReadDeadline(time.Now().Add(600 * time.Millisecond))
	n, readErr := clientConn.Read(peekBuf)
	_ = clientConn.SetReadDeadline(time.Time{})

	cfg := m.store.Get()
	rt := router.New(cfg)

	if n <= 0 {
		if readErr != nil && !isTimeoutErr(readErr) {
			_ = clientConn.Close()
			return
		}
		// 无客户端首包（例如服务端先说话的 SSH/SMTP/MySQL 等非 WebVPN 协议）：按直连规则处理
		if rt.DecideDirectRule(baseHost) == router.RouteBlock {
			m.proxySrv.AddBlocked()
			m.emitBlockRateLimited("tcp:"+baseHost, "TUN TCP %s:%d (无HTTP/TLS首包，非WebVPN协议) -> 已阻断（直连透传已关闭）", baseHost, dstPort)
			_ = clientConn.Close()
			return
		}
		m.passthroughTUNDirect(clientConn, baseHost, dstIP, dstPort, "非HTTP/TLS协议直连")
		return
	}

	prefixed := newPrefixConn(clientConn, peekBuf[:n])
	isTLS, sni, isHTTP, httpHost := SniffTCPProtocol(peekBuf[:n])

	targetHost := baseHost
	if sni != "" {
		targetHost = sni
	} else if httpHost != "" {
		targetHost = httpHost
	}

	// 4. 非 TLS / 非 HTTP 协议无法走学校 WebVPN -> 按直连规则处理（开启透传则直连，关闭则阻断防消耗校园网流量）
	if !isTLS && !isHTTP {
		if rt.DecideDirectRule(targetHost) == router.RouteBlock {
			m.proxySrv.AddBlocked()
			m.emitBlockRateLimited("proto:"+targetHost, "TUN TCP %s:%d (非WebVPN协议) -> 已阻断（直连透传已关闭）", targetHost, dstPort)
			_ = prefixed.Close()
			return
		}
		m.passthroughTUNDirect(prefixed, targetHost, dstIP, dstPort, "非WebVPN协议直连")
		return
	}

	// 5. 支持 WebVPN 的协议 (TLS / HTTP)：根据分流规则决策
	switch rt.Decide(targetHost) {
	case router.RouteBlock:
		m.proxySrv.AddBlocked()
		m.emitBlockRateLimited("rule:"+targetHost, "TUN TCP %s:%d -> 已阻断（直连透传已关闭）", targetHost, dstPort)
		_ = prefixed.Close()
		return
	case router.RouteBypass:
		if (isTLS || isHTTP) && !rt.IsEssentialDirect(targetHost) && m.proxySrv != nil && m.proxySrv.ShouldInterceptDirectTap(targetHost, dstPort, true) {
			m.proxySrv.HandleTUNConn(prefixed, targetHost, dstPort, isTLS, isHTTP)
			return
		}
		m.passthroughTUNDirect(prefixed, targetHost, dstIP, dstPort, "规则直连")
		return
	case router.RouteDirect:
		if (isTLS || isHTTP) && m.proxySrv != nil && m.proxySrv.ShouldInterceptDirect(targetHost, dstPort, true) {
			m.proxySrv.HandleTUNConn(prefixed, targetHost, dstPort, isTLS, isHTTP)
			return
		}
		m.passthroughTUNDirect(prefixed, targetHost, dstIP, dstPort, "规则直连")
		return
	case router.RouteWebVPN:
		if reason, bypassed := m.proxySrv.IsAutoBypassed(targetHost); bypassed {
			if cfg.DirectPassthrough {
				m.passthroughTUNDirect(prefixed, targetHost, dstIP, dstPort, "自动直连:"+reason)
			} else {
				m.proxySrv.AddBlocked()
				m.emitBlockRateLimited("ab:"+targetHost, "TUN TCP %s:%d (%s) -> 直连透传已关闭已阻断", targetHost, dstPort, reason)
				_ = prefixed.Close()
			}
			return
		}
		m.tcpWebVPNCount.Add(1)
		m.proxySrv.HandleTUNConn(prefixed, targetHost, dstPort, isTLS, isHTTP)
	}
}

func (m *Manager) passthroughTUNDirect(clientConn net.Conn, targetHost string, dstIP netip.Addr, dstPort int, reason string) {
	m.tcpDirectCount.Add(1)
	realIP := dstIP
	if IsFakeIP(dstIP) {
		if parsed, perr := netip.ParseAddr(targetHost); perr == nil && (IsFakeIP(parsed) || IsReservedFakeOrBenchmarkIP(parsed)) {
			m.emitLog("DIRECT", "warn", "TUN TCP %s:%d -> FakeIP 映射已失效，拒绝外拨", targetHost, dstPort)
			_ = clientConn.Close()
			return
		}
		ctx, cancel := context.WithTimeout(context.Background(), 3*time.Second)
		resolved, err := m.dnsHandler.ResolveRealIP(ctx, "tcp", targetHost)
		cancel()
		if err != nil {
			m.emitLog("DIRECT", "warn", "TUN TCP %s:%d -> 解析真实地址失败: %v", targetHost, dstPort, err)
			_ = clientConn.Close()
			return
		}
		realIP = resolved
	}
	targetAddr := net.JoinHostPort(realIP.String(), strconv.Itoa(dstPort))
	ctx, cancel := context.WithTimeout(context.Background(), 15*time.Second)
	upConn, err := m.DirectDialContext(ctx, "tcp", targetAddr)
	cancel()
	if err != nil {
		m.emitLog("DIRECT", "err", "TUN TCP %s:%d -> 直连失败: %v", targetHost, dstPort, err)
		_ = clientConn.Close()
		return
	}
	m.emitLog("DIRECT", "info", "TUN TCP %s:%d (%s)", targetHost, dstPort, reason)
	var onUp, onDown func(int64)
	if m.tracker != nil {
		onUp = m.tracker.AddDirectUp
		onDown = m.tracker.AddDirectDown
	}
	pipeBidirectional(clientConn, upConn, onUp, onDown)
}

func (m *Manager) handleTCPDNS(clientConn net.Conn) {
	defer clientConn.Close()
	const maxQueriesPerConn = 32
	var lenBuf [2]byte
	for i := 0; i < maxQueriesPerConn; i++ {
		_ = clientConn.SetDeadline(time.Now().Add(8 * time.Second))
		if _, err := io.ReadFull(clientConn, lenBuf[:]); err != nil {
			return
		}
		qLen := int(binary.BigEndian.Uint16(lenBuf[:]))
		if qLen <= 0 || qLen > 65535 {
			return
		}
		query := make([]byte, qLen)
		if _, err := io.ReadFull(clientConn, query); err != nil {
			return
		}
		resp, err := m.dnsHandler.HandlePacketProto(query, true)
		if err != nil || len(resp) == 0 || len(resp) > 65535 {
			return
		}
		binary.BigEndian.PutUint16(lenBuf[:], uint16(len(resp)))
		frame := make([]byte, 2+len(resp))
		copy(frame[:2], lenBuf[:])
		copy(frame[2:], resp)
		if _, err := clientConn.Write(frame); err != nil {
			return
		}
	}
}

func (m *Manager) handleUDP(r *udp.ForwarderRequest) bool {
	id := r.ID()
	dstIP, ok := netip.AddrFromSlice(id.LocalAddress.AsSlice())
	if !ok {
		r.Packet().DecRef()
		return false
	}
	dstIP = dstIP.Unmap()
	dstPort := id.LocalPort

	// 1. 忽略本地广播/组播发现协议，避免噪声
	if dstIP.IsMulticast() || dstIP == netip.MustParseAddr("255.255.255.255") ||
		dstPort == 5353 || dstPort == 1900 || dstPort == 137 || dstPort == 138 {
		r.Packet().DecRef()
		return true
	}

	fakeDomain, isFake := m.fakePool.Lookup(dstIP)
	targetHost := dstIP.String()
	if isFake && fakeDomain != "" {
		targetHost = fakeDomain
	} else if !isFake && m.dnsHandler != nil {
		if resolvedDomain, found := m.dnsHandler.LookupResolvedDomain(dstIP); found {
			targetHost = resolvedDomain
		}
	}

	isOurDNS := dstIP.String() == tunAdapterDNS4 || strings.EqualFold(dstIP.String(), tunAdapterDNS6)
	isVirtSubnet := !isFake && !isOurDNS && m.isVirtualSubnet(dstIP)

	// 2. 其他虚拟网卡子网（如 Tailscale/ZeroTier）优先透传，不劫持其内部 DNS
	if isVirtSubnet {
		var wq waiter.Queue
		ep, err := r.CreateEndpoint(&wq)
		r.Packet().DecRef()
		if err != nil {
			return false
		}
		m.udpDirectCount.Add(1)
		uConn := gonet.NewUDPConn(&wq, ep)
		go m.handleDirectUDPSession(uConn, targetHost, dstIP, dstPort)
		return true
	}

	// 3. 拦截 DNS 查询 (UDP 53)
	if dstPort == 53 && (!isFake || isOurDNS) {
		var wq waiter.Queue
		ep, err := r.CreateEndpoint(&wq)
		r.Packet().DecRef()
		if err != nil {
			return false
		}
		uConn := gonet.NewUDPConn(&wq, ep)
		go m.handleUDPDNS(uConn)
		return true
	}

	// 4. 拦截 DoQ (UDP 853)，引导客户端回落至 TUN 53 端口
	if !isFake && dstPort == 853 {
		r.Packet().DecRef()
		m.emitBlockRateLimited("doq:"+targetHost, "TUN UDP %s:853 (DoQ) -> 已拦截以引导回落至 TUN DNS", targetHost)
		return true
	}

	cfg := m.store.Get()
	rt := router.New(cfg)

	// 5. QUIC (UDP 443) 命中 WebVPN 目标、直连定向 SSO 或被动 HTTP Tap 时主动丢弃，迫使浏览器回退到 TCP 443
	if dstPort == 443 && (rt.ShouldProxy(targetHost) || (m.proxySrv != nil && m.proxySrv.ShouldInterceptDirect(targetHost, int(dstPort), true))) {
		bypassed := false
		if m.proxySrv != nil {
			_, bypassed = m.proxySrv.IsAutoBypassed(targetHost)
		}
		if !(bypassed && cfg.DirectPassthrough) {
			r.Packet().DecRef()
			return true
		}
	}

	// 6. 直连规则判定
	if rt.DecideDirectRule(targetHost) == router.RouteBlock {
		r.Packet().DecRef()
		m.proxySrv.AddBlocked()
		m.emitBlockRateLimited(fmt.Sprintf("udp:%s:%d", targetHost, dstPort), "TUN UDP %s:%d -> 已阻断（非WebVPN协议且直连透传已关闭）", targetHost, dstPort)
		return true
	}

	var wq waiter.Queue
	ep, err := r.CreateEndpoint(&wq)
	r.Packet().DecRef()
	if err != nil {
		return false
	}
	m.udpDirectCount.Add(1)
	uConn := gonet.NewUDPConn(&wq, ep)
	go m.handleDirectUDPSession(uConn, targetHost, dstIP, dstPort)
	return true
}

var tunDNSBufPool = sync.Pool{
	New: func() any {
		buf := make([]byte, 4096)
		return &buf
	},
}

func (m *Manager) handleUDPDNS(uConn net.Conn) {
	defer uConn.Close()
	bp := tunDNSBufPool.Get().(*[]byte)
	defer tunDNSBufPool.Put(bp)
	buf := *bp

	const maxConcurrentQueries = 16
	const idleTimeout = 5 * time.Second
	const maxSessionDuration = 30 * time.Second
	sem := make(chan struct{}, maxConcurrentQueries)
	var wg sync.WaitGroup
	var writeMu sync.Mutex
	var inFlight atomic.Int32
	sessionStart := time.Now()

	for {
		_ = uConn.SetReadDeadline(time.Now().Add(idleTimeout))
		n, err := uConn.Read(buf)
		if n > 0 {
			pktCopy := make([]byte, n)
			copy(pktCopy, buf[:n])
			select {
			case sem <- struct{}{}:
				inFlight.Add(1)
				wg.Add(1)
				go func(q []byte) {
					defer wg.Done()
					defer inFlight.Add(-1)
					defer func() { <-sem }()
					resp, derr := m.dnsHandler.HandlePacketProto(q, false)
					if derr == nil && len(resp) > 0 {
						writeMu.Lock()
						_, _ = uConn.Write(resp)
						writeMu.Unlock()
					}
				}(pktCopy)
			default:
				// 并发已满时丢弃突发重复查询，避免协程暴涨
			}
		}
		if err != nil {
			if isTimeoutErr(err) && inFlight.Load() > 0 && time.Since(sessionStart) < maxSessionDuration {
				continue
			}
			wg.Wait()
			return
		}
	}
}

func isTimeoutErr(err error) bool {
	var ne net.Error
	return errors.As(err, &ne) && ne.Timeout()
}

var tunCopyBufPool = sync.Pool{
	New: func() any {
		buf := make([]byte, 16*1024)
		return &buf
	},
}

func pipeBidirectional(client, upstream net.Conn, onUp, onDown func(int64)) {
	const halfCloseGrace = 15 * time.Second
	var wg sync.WaitGroup
	wg.Add(2)
	go func() {
		defer wg.Done()
		bp := tunCopyBufPool.Get().(*[]byte)
		_, _ = traffic.CopyWithCount(upstream, client, *bp, onUp)
		tunCopyBufPool.Put(bp)
		if tc, ok := upstream.(interface{ CloseWrite() error }); ok {
			_ = tc.CloseWrite()
		}
		_ = upstream.SetReadDeadline(time.Now().Add(halfCloseGrace))
	}()
	go func() {
		defer wg.Done()
		bp := tunCopyBufPool.Get().(*[]byte)
		_, _ = traffic.CopyWithCount(client, upstream, *bp, onDown)
		tunCopyBufPool.Put(bp)
		if tc, ok := client.(interface{ CloseWrite() error }); ok {
			_ = tc.CloseWrite()
		}
		_ = client.SetReadDeadline(time.Now().Add(halfCloseGrace))
	}()
	wg.Wait()
	_ = client.Close()
	_ = upstream.Close()
}

type prefixConn struct {
	net.Conn
	mu  sync.Mutex
	buf []byte
}

func newPrefixConn(c net.Conn, prefix []byte) net.Conn {
	cp := make([]byte, len(prefix))
	copy(cp, prefix)
	return &prefixConn{Conn: c, buf: cp}
}

func (p *prefixConn) Read(b []byte) (int, error) {
	p.mu.Lock()
	if len(p.buf) > 0 {
		n := copy(b, p.buf)
		p.buf = p.buf[n:]
		p.mu.Unlock()
		return n, nil
	}
	p.mu.Unlock()
	return p.Conn.Read(b)
}
