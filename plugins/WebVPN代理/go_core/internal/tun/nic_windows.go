//go:build windows

package tun

import (
	"context"
	"encoding/binary"
	"fmt"
	"net/netip"
	"os/exec"
	"strconv"
	"strings"
	"sync"
	"syscall"
	"time"
	"unsafe"

	"golang.org/x/sys/windows"
)

var (
	modIPhlpapi = windows.NewLazySystemDLL("iphlpapi.dll")
	modDNSapi   = windows.NewLazySystemDLL("dnsapi.dll")

	procInitializeIPInterfaceEntry      = modIPhlpapi.NewProc("InitializeIpInterfaceEntry")
	procGetIPInterfaceEntry             = modIPhlpapi.NewProc("GetIpInterfaceEntry")
	procSetIPInterfaceEntry             = modIPhlpapi.NewProc("SetIpInterfaceEntry")
	procInitializeUnicastIPAddressEntry = modIPhlpapi.NewProc("InitializeUnicastIpAddressEntry")
	procCreateUnicastIPAddressEntry     = modIPhlpapi.NewProc("CreateUnicastIpAddressEntry")
	procDeleteUnicastIPAddressEntry     = modIPhlpapi.NewProc("DeleteUnicastIpAddressEntry")
	procGetUnicastIPAddressTable        = modIPhlpapi.NewProc("GetUnicastIpAddressTable")
	procInitializeIPForwardEntry        = modIPhlpapi.NewProc("InitializeIpForwardEntry")
	procCreateIPForwardEntry2           = modIPhlpapi.NewProc("CreateIpForwardEntry2")
	procGetIPForwardTable2              = modIPhlpapi.NewProc("GetIpForwardTable2")
	procDeleteIPForwardEntry2           = modIPhlpapi.NewProc("DeleteIpForwardEntry2")
	procFreeMibTable                    = modIPhlpapi.NewProc("FreeMibTable")
	procConvertInterfaceLUIDToGUID      = modIPhlpapi.NewProc("ConvertInterfaceLuidToGuid")
	procSetInterfaceDnsSettings         = modIPhlpapi.NewProc("SetInterfaceDnsSettings")
	procDnsFlushResolverCache           = modDNSapi.NewProc("DnsFlushResolverCache")
)

const (
	ipUnicastIF   = 31
	ipv6UnicastIF = 31

	ifTypeEthernetCSMACD   = 6
	ifTypePPP              = 23
	ifTypeSoftwareLoopback = 24
	ifTypePropVirtual      = 53
	ifTypeIEEE80211        = 71
	ifTypeTunnel           = 131
	ifTypeWwanpp           = 243
	ifTypeWwanpp2          = 244

	dnsInterfaceSettingsVersion1                = 1
	dnsInterfaceSettingsFlagIPv6                = 0x0001
	dnsInterfaceSettingsFlagNameserver          = 0x0002
	dnsInterfaceSettingsFlagSearchList          = 0x0004
	dnsInterfaceSettingsFlagRegistrationEnabled = 0x0008
	dnsInterfaceSettingsFlagEnableLLMNR         = 0x0080
)

// 固定 Wintun 适配器 GUID，避免每次启停或 Clash 避让切换时在注册表累积“网络 2/3/4...”。
var stuWebVPNAdapterGUID = windows.GUID{
	Data1: 0x57544f55,
	Data2: 0x4441,
	Data3: 0x4544,
	Data4: [8]byte{0x91, 0x18, 0x57, 0x45, 0x42, 0x56, 0x50, 0x4e},
}

var winLegacySiteLocalDNSPrefix = netip.MustParsePrefix("fec0:0:0:ffff::/64")

type rawSockaddrInet struct {
	Family uint16
	Data   [26]byte
}

func (a *rawSockaddrInet) SetAddr(addr netip.Addr) error {
	*a = rawSockaddrInet{}
	if addr.Is4() {
		a4 := (*windows.RawSockaddrInet4)(unsafe.Pointer(a))
		a4.Family = windows.AF_INET
		a4.Addr = addr.As4()
		return nil
	}
	if addr.Is6() {
		a6 := (*windows.RawSockaddrInet6)(unsafe.Pointer(a))
		a6.Family = windows.AF_INET6
		a6.Addr = addr.As16()
		return nil
	}
	return windows.ERROR_INVALID_PARAMETER
}

func (a *rawSockaddrInet) Addr() netip.Addr {
	switch a.Family {
	case windows.AF_INET:
		return netip.AddrFrom4((*windows.RawSockaddrInet4)(unsafe.Pointer(a)).Addr)
	case windows.AF_INET6:
		raw := (*windows.RawSockaddrInet6)(unsafe.Pointer(a))
		ip := netip.AddrFrom16(raw.Addr)
		if raw.Scope_id != 0 {
			ip = ip.WithZone(strconv.FormatUint(uint64(raw.Scope_id), 10))
		}
		return ip
	default:
		return netip.Addr{}
	}
}

type ipAddressPrefix struct {
	RawPrefix    rawSockaddrInet
	PrefixLength uint8
	_            [2]byte
}

func (p *ipAddressPrefix) SetPrefix(prefix netip.Prefix) error {
	if err := p.RawPrefix.SetAddr(prefix.Addr()); err != nil {
		return err
	}
	p.PrefixLength = uint8(prefix.Bits())
	return nil
}

func (p *ipAddressPrefix) Prefix() netip.Prefix {
	addr := p.RawPrefix.Addr()
	if !addr.IsValid() {
		return netip.Prefix{}
	}
	return netip.PrefixFrom(addr, int(p.PrefixLength))
}

type mibIPInterfaceRow struct {
	Family                               uint16
	InterfaceLUID                        uint64
	InterfaceIndex                       uint32
	MaxReassemblySize                    uint32
	InterfaceIdentifier                  uint64
	MinRouterAdvertisementInterval       uint32
	MaxRouterAdvertisementInterval       uint32
	AdvertisingEnabled                   bool
	ForwardingEnabled                    bool
	WeakHostSend                         bool
	WeakHostReceive                      bool
	UseAutomaticMetric                   bool
	UseNeighborUnreachabilityDetection   bool
	ManagedAddressConfigurationSupported bool
	OtherStatefulConfigurationSupported  bool
	AdvertiseDefaultRoute                bool
	RouterDiscoveryBehavior              int32
	DadTransmits                         uint32
	BaseReachableTime                    uint32
	RetransmitTime                       uint32
	PathMTUDiscoveryTimeout              uint32
	LinkLocalAddressBehavior             int32
	LinkLocalAddressTimeout              uint32
	ZoneIndices                          [16]uint32
	SitePrefixLength                     uint32
	Metric                               uint32
	NLMTU                                uint32
	Connected                            bool
	SupportsWakeUpPatterns               bool
	SupportsNeighborDiscovery            bool
	SupportsRouterDiscovery              bool
	ReachableTime                        uint32
	TransmitOffload                      uint32
	ReceiveOffload                       uint32
	DisableDefaultRoutes                 bool
}

type mibUnicastIPAddressRow struct {
	Address            rawSockaddrInet
	InterfaceLUID      uint64
	InterfaceIndex     uint32
	PrefixOrigin       uint32
	SuffixOrigin       uint32
	ValidLifetime      uint32
	PreferredLifetime  uint32
	OnLinkPrefixLength uint8
	SkipAsSource       bool
	DadState           int32
	ScopeID            uint32
	CreationTimeStamp  int64
}

type mibUnicastIPAddressTable struct {
	numEntries uint32
	table      [1]mibUnicastIPAddressRow
}

type mibIPforwardRow2 struct {
	InterfaceLUID        uint64
	InterfaceIndex       uint32
	DestinationPrefix    ipAddressPrefix
	NextHop              rawSockaddrInet
	SitePrefixLength     uint8
	ValidLifetime        uint32
	PreferredLifetime    uint32
	Metric               uint32
	Protocol             int32
	Loopback             bool
	AutoconfigureAddress bool
	Publish              bool
	Immortal             bool
	Age                  uint32
	Origin               int32
}

type mibIPforwardTable2 struct {
	numEntries uint32
	table      [1]mibIPforwardRow2
}

type dnsInterfaceSettings struct {
	Version             uint32
	_                   [4]byte
	Flags               uint64
	Domain              *uint16
	NameServer          *uint16
	SearchList          *uint16
	RegistrationEnabled uint32
	RegisterAdapterName uint32
	EnableLLMNR         uint32
	QueryAdapterName    uint32
	ProfileNameServer   *uint16
}

// NICInfo 描述当前 Windows 系统中探测到的网卡分类与地址信息。
type NICInfo struct {
	Name          string         `json:"name"`
	Description   string         `json:"description"`
	Index         uint32         `json:"index"`
	IPv6Index     uint32         `json:"ipv6_index"`
	LUID          uint64         `json:"luid"`
	IfType        uint32         `json:"if_type"`
	Metric        uint32         `json:"metric"`
	Category      string         `json:"category"` // physical | our_tun | clash_tun | virtual
	IPv4Addrs     []string       `json:"ipv4_addrs"`
	Subnets       []netip.Prefix `json:"-"`
	DNSv4         []string       `json:"dns_v4,omitempty"`
	DNSv6         []string       `json:"dns_v6,omitempty"`
	HasDefaultV4  bool           `json:"has_default_v4"`
	HasDefaultV6  bool           `json:"has_default_v6"`
	DefaultMetric uint32         `json:"default_metric"`
}

// NetworkSnapshot 保存当前系统的物理出口网卡、Clash TUN 及其他虚拟网卡拓扑快照。
type NetworkSnapshot struct {
	PrimaryPhys      *NICInfo       `json:"primary_phys"`
	ClashTUNActive   bool           `json:"clash_tun_active"`
	ClashTUNNames    []string       `json:"clash_tun_names,omitempty"`
	OtherVirtualNICs []NICInfo      `json:"other_virtual_nics,omitempty"`
	VirtualSubnets   []netip.Prefix `json:"-"`
}

// DiscoverNetworkState 枚举 Windows 网卡和路由表，自动识别物理出口网卡、Clash TUN 及其他虚拟网卡（Tailscale/ZeroTier/WSL/VMware 等）。
func DiscoverNetworkState(ourTunName string) NetworkSnapshot {
	snap := NetworkSnapshot{}

	var buf []byte
	size := uint32(16384)
	const flags = windows.GAA_FLAG_INCLUDE_PREFIX | windows.GAA_FLAG_INCLUDE_GATEWAYS
	for {
		buf = make([]byte, size)
		err := windows.GetAdaptersAddresses(windows.AF_UNSPEC, flags, 0, (*windows.IpAdapterAddresses)(unsafe.Pointer(&buf[0])), &size)
		if err == nil {
			break
		}
		if err != windows.ERROR_BUFFER_OVERFLOW || size <= uint32(len(buf)) {
			return snap
		}
	}

	// 读取 IPv4/IPv6 路由表，识别默认路由和 /1 分裂路由（Clash/其他 VPN TUN）
	v4Routes, _ := getIPForwardRows(windows.AF_INET)
	v6Routes, _ := getIPForwardRows(windows.AF_INET6)

	defaultMetricV4 := make(map[uint64]uint32)
	hasDefaultV4 := make(map[uint64]bool)
	hasBroadTUNV4 := make(map[uint64]bool)
	for _, r := range v4Routes {
		pfx := r.DestinationPrefix.Prefix()
		if !pfx.IsValid() {
			continue
		}
		if pfx.Bits() == 0 {
			if cur, ok := defaultMetricV4[r.InterfaceLUID]; !ok || r.Metric < cur {
				defaultMetricV4[r.InterfaceLUID] = r.Metric
			}
			hasDefaultV4[r.InterfaceLUID] = true
			if r.Metric <= 5 {
				hasBroadTUNV4[r.InterfaceLUID] = true
			}
		} else if pfx.Bits() <= 2 {
			hasBroadTUNV4[r.InterfaceLUID] = true
		}
	}

	hasDefaultV6 := make(map[uint64]bool)
	for _, r := range v6Routes {
		pfx := r.DestinationPrefix.Prefix()
		if pfx.IsValid() && pfx.Bits() == 0 {
			hasDefaultV6[r.InterfaceLUID] = true
		}
	}

	var bestPhys *NICInfo
	var fallbackPhys *NICInfo

	for aa := (*windows.IpAdapterAddresses)(unsafe.Pointer(&buf[0])); aa != nil; aa = aa.Next {
		if aa.OperStatus != windows.IfOperStatusUp || aa.IfType == ifTypeSoftwareLoopback {
			continue
		}
		friendly := windows.UTF16PtrToString(aa.FriendlyName)
		desc := windows.UTF16PtrToString(aa.Description)
		cat := classifyAdapter(friendly, desc, aa.IfType, ourTunName, hasBroadTUNV4[aa.Luid])

		info := NICInfo{
			Name:         friendly,
			Description:  desc,
			Index:        aa.IfIndex,
			IPv6Index:    aa.Ipv6IfIndex,
			LUID:         aa.Luid,
			IfType:       aa.IfType,
			Metric:       aa.Ipv4Metric,
			Category:     cat,
			HasDefaultV4: hasDefaultV4[aa.Luid],
			HasDefaultV6: hasDefaultV6[aa.Luid],
		}
		if m, ok := defaultMetricV4[aa.Luid]; ok {
			info.DefaultMetric = m + aa.Ipv4Metric
		} else {
			info.DefaultMetric = aa.Ipv4Metric
		}

		for ua := aa.FirstUnicastAddress; ua != nil; ua = ua.Next {
			ipBytes := ua.Address.IP()
			if ipBytes == nil {
				continue
			}
			addr, ok := netip.AddrFromSlice(ipBytes)
			if !ok {
				continue
			}
			addr = addr.Unmap()
			if addr.IsLoopback() || addr.IsLinkLocalUnicast() {
				continue
			}
			bits := int(ua.OnLinkPrefixLength)
			if addr.Is4() {
				info.IPv4Addrs = append(info.IPv4Addrs, addr.String())
				if bits > 0 && bits <= 32 {
					info.Subnets = append(info.Subnets, netip.PrefixFrom(addr, bits).Masked())
				}
			} else if addr.Is6() && bits > 0 && bits <= 128 {
				info.Subnets = append(info.Subnets, netip.PrefixFrom(addr, bits).Masked())
			}
		}

		seenDNS4 := make(map[string]struct{})
		seenDNS6 := make(map[string]struct{})
		for da := aa.FirstDnsServerAddress; da != nil; da = da.Next {
			ipBytes := da.Address.IP()
			if ipBytes == nil {
				continue
			}
			addr, ok := netip.AddrFromSlice(ipBytes)
			if !ok {
				continue
			}
			addr = addr.Unmap()
			if addr.Is4() {
				if addr.IsLoopback() || addr.IsLinkLocalUnicast() || addr.IsUnspecified() || IsReservedFakeOrBenchmarkIP(addr) {
					continue
				}
				s := addr.String()
				if _, dup := seenDNS4[s]; !dup {
					seenDNS4[s] = struct{}{}
					info.DNSv4 = append(info.DNSv4, s)
				}
				continue
			}
			if addr.Is6() {
				if addr.IsLoopback() || addr.IsLinkLocalUnicast() || addr.IsUnspecified() || winLegacySiteLocalDNSPrefix.Contains(addr) {
					continue
				}
				s := addr.String()
				if strings.EqualFold(s, tunAdapterDNS6) {
					continue
				}
				if _, dup := seenDNS6[s]; !dup {
					seenDNS6[s] = struct{}{}
					info.DNSv6 = append(info.DNSv6, s)
				}
			}
		}

		switch cat {
		case "our_tun":
			continue
		case "clash_tun":
			snap.ClashTUNActive = true
			snap.ClashTUNNames = append(snap.ClashTUNNames, friendly)
			snap.OtherVirtualNICs = append(snap.OtherVirtualNICs, info)
			snap.VirtualSubnets = append(snap.VirtualSubnets, info.Subnets...)
		case "virtual":
			if hasBroadTUNV4[aa.Luid] && strings.Contains(strings.ToLower(friendly+desc), "wintun") {
				// 也可能是改过名的 Clash/Mihomo/sing-box TUN
				snap.ClashTUNActive = true
				snap.ClashTUNNames = append(snap.ClashTUNNames, friendly)
			}
			snap.OtherVirtualNICs = append(snap.OtherVirtualNICs, info)
			snap.VirtualSubnets = append(snap.VirtualSubnets, info.Subnets...)
		case "physical":
			if len(info.IPv4Addrs) == 0 {
				continue
			}
			copyInfo := info
			if info.HasDefaultV4 {
				if isBetterPrimaryPhys(&copyInfo, bestPhys) {
					bestPhys = &copyInfo
				}
			} else if isBetterPrimaryPhys(&copyInfo, fallbackPhys) {
				fallbackPhys = &copyInfo
			}
		}
	}

	if bestPhys != nil {
		snap.PrimaryPhys = bestPhys
	} else if fallbackPhys != nil {
		snap.PrimaryPhys = fallbackPhys
	}
	return snap
}

func isBetterPrimaryPhys(cand, cur *NICInfo) bool {
	if cur == nil {
		return true
	}
	if cand.HasDefaultV4 != cur.HasDefaultV4 {
		return cand.HasDefaultV4
	}
	if cand.HasDefaultV4 {
		if cand.DefaultMetric != cur.DefaultMetric {
			return cand.DefaultMetric < cur.DefaultMetric
		}
		return cand.IfType == ifTypePPP && cur.IfType != ifTypePPP
	}
	return cand.Metric < cur.Metric
}

func classifyAdapter(friendly, desc string, ifType uint32, ourTunName string, hasSplitRoute bool) string {
	if strings.EqualFold(strings.TrimSpace(friendly), strings.TrimSpace(ourTunName)) {
		return "our_tun"
	}
	combined := strings.ToLower(friendly + " " + desc)
	for _, kw := range []string{"clash", "mihomo", "flclash", "sing-tun", "sing-box", "nekoray", "v2rayn"} {
		if strings.Contains(combined, kw) {
			return "clash_tun"
		}
	}
	if strings.EqualFold(strings.TrimSpace(friendly), "meta") && (ifType == ifTypePropVirtual || ifType == ifTypeTunnel || hasSplitRoute || strings.Contains(combined, "wintun")) {
		return "clash_tun"
	}
	if ifType == ifTypePropVirtual || ifType == ifTypeTunnel {
		return "virtual"
	}
	for _, kw := range []string{
		"wintun", "wireguard", "tailscale", "zerotier", "openvpn", "tap-windows",
		"tap-", "tun ", "hyper-v", "vethernet", "vmware", "vmnet", "virtualbox",
		"vbox", "wsl", "docker", "sangfor", "easyconnect", "anyconnect", "fortinet",
		"palo alto", "globalprotect", "teredo", "isatap", "bluetooth", "wi-fi direct",
		"virtual", "vpn", "tunnel",
	} {
		if strings.Contains(combined, kw) {
			return "virtual"
		}
	}
	if ifType == ifTypeEthernetCSMACD || ifType == ifTypeIEEE80211 || ifType == ifTypeWwanpp || ifType == ifTypeWwanpp2 || ifType == ifTypePPP {
		return "physical"
	}
	return "virtual"
}

// BindSocketToInterface 使用 IP_UNICAST_IF / IPV6_UNICAST_IF 将出站 socket 强制绑定到指定物理网卡，彻底防止 TUN 回环。
func BindSocketToInterface(network string, c syscall.RawConn, ifIndexV4, ifIndexV6 uint32) error {
	var bindErr error
	err := c.Control(func(fd uintptr) {
		handle := windows.Handle(fd)
		if strings.HasSuffix(network, "6") {
			if ifIndexV6 == 0 {
				bindErr = fmt.Errorf("物理出口网卡无可用 IPv6 接口索引，拒绝未绑定拨号")
				return
			}
			bindErr = windows.SetsockoptInt(handle, windows.IPPROTO_IPV6, ipv6UnicastIF, int(ifIndexV6))
			return
		}
		if ifIndexV4 == 0 {
			bindErr = fmt.Errorf("物理出口网卡无可用 IPv4 接口索引，拒绝未绑定拨号")
			return
		}
		var b [4]byte
		binary.BigEndian.PutUint32(b[:], ifIndexV4)
		val := *(*int32)(unsafe.Pointer(&b[0]))
		if err := windows.SetsockoptInt(handle, windows.IPPROTO_IP, ipUnicastIF, int(val)); err != nil {
			bindErr = err
		}
		// 双栈 socket 同时尝试绑定 IPv6 索引
		if network == "tcp" || network == "udp" {
			if ifIndexV6 != 0 {
				_ = windows.SetsockoptInt(handle, windows.IPPROTO_IPV6, ipv6UnicastIF, int(ifIndexV6))
			}
		}
	})
	if err != nil {
		return err
	}
	return bindErr
}

func configureTunInterface(luid uint64, tunName string, ipv4Prefix, ipv6Prefix netip.Prefix, dnsV4, dnsV6 netip.Addr, mtu uint32, metric uint32) error {
	// 1. 先配置 IPv4 路由再配置单播地址（避免 setRoutes 内的 flushRoutes 误删 CreateUnicastIpAddressEntry 自动生成的本地 /32 路由，导致 Windows 丢弃所有回包）
	if err := setRoutes(luid, windows.AF_INET, []netip.Prefix{
		netip.MustParsePrefix("0.0.0.0/1"),
		netip.MustParsePrefix("128.0.0.0/1"),
	}, metric); err != nil {
		return fmt.Errorf("设置 TUN IPv4 路由失败: %w", err)
	}
	if err := setUnicastAddresses(luid, windows.AF_INET, []netip.Prefix{ipv4Prefix}); err != nil {
		_ = flushRoutes(luid, windows.AF_INET)
		return fmt.Errorf("设置 TUN IPv4 地址失败: %w", err)
	}
	if err := configureIPInterface(luid, windows.AF_INET, mtu, metric); err != nil {
		return fmt.Errorf("设置 TUN IPv4 接口参数失败: %w", err)
	}
	if err := setInterfaceDNS(luid, tunName, windows.AF_INET, []netip.Addr{dnsV4}); err != nil {
		return fmt.Errorf("设置 TUN DNS 失败: %w", err)
	}

	// 2. 设置 IPv6 路由、地址与 DNS（防止 IPv6 旁路泄漏校园网流量及 DNS 查询；先路由后地址，地址失败时回滚路由）
	if ipv6Prefix.IsValid() {
		if err := setRoutes(luid, windows.AF_INET6, []netip.Prefix{
			netip.MustParsePrefix("::/1"),
			netip.MustParsePrefix("8000::/1"),
		}, metric); err == nil {
			if err := setUnicastAddresses(luid, windows.AF_INET6, []netip.Prefix{ipv6Prefix}); err != nil {
				_ = flushRoutes(luid, windows.AF_INET6)
			} else {
				_ = configureIPInterface(luid, windows.AF_INET6, mtu, metric)
				if dnsV6.IsValid() && dnsV6.Is6() {
					_ = setInterfaceDNS(luid, tunName, windows.AF_INET6, []netip.Addr{dnsV6})
				}
			}
		}
	}
	return nil
}

func cleanupTunInterface(luid uint64, tunName string) {
	if luid == 0 {
		return
	}
	// 先清空接口 DNS，再清理路由和单播地址（DNS 缓存刷新由调用方在销毁适配器后统一执行）
	_ = setInterfaceDNS(luid, tunName, windows.AF_INET, nil)
	_ = setInterfaceDNS(luid, tunName, windows.AF_INET6, nil)
	_ = flushRoutes(luid, windows.AF_INET)
	_ = flushRoutes(luid, windows.AF_INET6)
	_ = flushUnicastAddresses(luid, windows.AF_INET)
	_ = flushUnicastAddresses(luid, windows.AF_INET6)
}

var (
	dnsFlushOnce sync.Once
	dnsFlushCh   = make(chan struct{}, 1)
)

// FlushDNSResolverCache 清空 Windows 本地 DNS 缓存，避免 FakeIP 在启停 TUN 后残留。
func FlushDNSResolverCache() {
	if procDnsFlushResolverCache.Find() == nil {
		_, _, _ = procDnsFlushResolverCache.Call()
	}
}

// TriggerFlushDNSResolverCache 合并并异步触发系统 DNS 缓存刷新，避免 Dnscache RPC 阻塞控制接口。
func TriggerFlushDNSResolverCache() {
	dnsFlushOnce.Do(func() {
		go func() {
			for range dnsFlushCh {
				FlushDNSResolverCache()
			}
		}()
	})
	select {
	case dnsFlushCh <- struct{}{}:
	default:
	}
}

func configureIPInterface(luid uint64, family uint16, mtu uint32, metric uint32) error {
	var row mibIPInterfaceRow
	_, _, _ = procInitializeIPInterfaceEntry.Call(uintptr(unsafe.Pointer(&row)))
	row.InterfaceLUID = luid
	row.Family = family
	r1, _, err := procGetIPInterfaceEntry.Call(uintptr(unsafe.Pointer(&row)))
	if r1 != 0 {
		if err != nil && err != windows.ERROR_SUCCESS {
			return err
		}
		return windows.Errno(r1)
	}
	switch family {
	case windows.AF_INET:
		if row.SitePrefixLength > 32 {
			row.SitePrefixLength = 0
		}
	case windows.AF_INET6:
		if row.SitePrefixLength > 128 {
			row.SitePrefixLength = 128
		}
	}
	row.UseAutomaticMetric = false
	row.Metric = metric
	if mtu > 0 {
		row.NLMTU = mtu
	}
	r2, _, err := procSetIPInterfaceEntry.Call(uintptr(unsafe.Pointer(&row)))
	if r2 != 0 {
		if err != nil && err != windows.ERROR_SUCCESS {
			return err
		}
		return windows.Errno(r2)
	}
	return nil
}

func setUnicastAddresses(luid uint64, family uint16, prefixes []netip.Prefix) error {
	_ = flushUnicastAddresses(luid, family)
	for _, pfx := range prefixes {
		var row mibUnicastIPAddressRow
		_, _, _ = procInitializeUnicastIPAddressEntry.Call(uintptr(unsafe.Pointer(&row)))
		row.InterfaceLUID = luid
		row.DadState = 4 // DadStatePreferred
		row.ValidLifetime = 0xffffffff
		row.PreferredLifetime = 0xffffffff
		if err := row.Address.SetAddr(pfx.Addr()); err != nil {
			return err
		}
		row.OnLinkPrefixLength = uint8(pfx.Bits())
		r1, _, err := procCreateUnicastIPAddressEntry.Call(uintptr(unsafe.Pointer(&row)))
		if r1 != 0 {
			if err != nil && err != windows.ERROR_SUCCESS {
				return err
			}
			return windows.Errno(r1)
		}
	}
	return nil
}

func flushUnicastAddresses(luid uint64, family uint16) error {
	var tab *mibUnicastIPAddressTable
	r1, _, err := procGetUnicastIPAddressTable.Call(uintptr(family), uintptr(unsafe.Pointer(&tab)))
	if r1 != 0 || tab == nil {
		return err
	}
	defer procFreeMibTable.Call(uintptr(unsafe.Pointer(tab)))
	rows := unsafe.Slice(&tab.table[0], tab.numEntries)
	for i := range rows {
		if rows[i].InterfaceLUID == luid {
			_, _, _ = procDeleteUnicastIPAddressEntry.Call(uintptr(unsafe.Pointer(&rows[i])))
		}
	}
	return nil
}

func setRoutes(luid uint64, family uint16, prefixes []netip.Prefix, metric uint32) error {
	_ = flushRoutes(luid, family)
	for _, pfx := range prefixes {
		var row mibIPforwardRow2
		_, _, _ = procInitializeIPForwardEntry.Call(uintptr(unsafe.Pointer(&row)))
		row.InterfaceLUID = luid
		if err := row.DestinationPrefix.SetPrefix(pfx); err != nil {
			return err
		}
		if family == windows.AF_INET {
			_ = row.NextHop.SetAddr(netip.IPv4Unspecified())
		} else {
			_ = row.NextHop.SetAddr(netip.IPv6Unspecified())
		}
		row.Metric = metric
		r1, _, err := procCreateIPForwardEntry2.Call(uintptr(unsafe.Pointer(&row)))
		if r1 != 0 && r1 != uintptr(windows.ERROR_OBJECT_ALREADY_EXISTS) {
			if err != nil && err != windows.ERROR_SUCCESS {
				return err
			}
			return windows.Errno(r1)
		}
	}
	return nil
}

func shouldFlushRouteRow(row mibIPforwardRow2, luid uint64) bool {
	return row.InterfaceLUID == luid && !row.Loopback
}

func flushRoutes(luid uint64, family uint16) error {
	var tab *mibIPforwardTable2
	r1, _, err := procGetIPForwardTable2.Call(uintptr(family), uintptr(unsafe.Pointer(&tab)))
	if r1 != 0 || tab == nil {
		return err
	}
	defer procFreeMibTable.Call(uintptr(unsafe.Pointer(tab)))
	rows := unsafe.Slice(&tab.table[0], tab.numEntries)
	for i := range rows {
		if shouldFlushRouteRow(rows[i], luid) {
			_, _, _ = procDeleteIPForwardEntry2.Call(uintptr(unsafe.Pointer(&rows[i])))
		}
	}
	return nil
}

func getIPForwardRows(family uint16) ([]mibIPforwardRow2, error) {
	var tab *mibIPforwardTable2
	r1, _, err := procGetIPForwardTable2.Call(uintptr(family), uintptr(unsafe.Pointer(&tab)))
	if r1 != 0 || tab == nil {
		return nil, err
	}
	defer procFreeMibTable.Call(uintptr(unsafe.Pointer(tab)))
	src := unsafe.Slice(&tab.table[0], tab.numEntries)
	out := make([]mibIPforwardRow2, len(src))
	copy(out, src)
	return out, nil
}

func setInterfaceDNS(luid uint64, tunName string, family uint16, servers []netip.Addr) error {
	// 旧版 Windows 10 (< Build 19041) 缺少 SetInterfaceDnsSettings，降级使用 netsh
	if err := procSetInterfaceDnsSettings.Find(); err != nil {
		return setInterfaceDNSViaNetsh(tunName, family, servers)
	}
	var guid windows.GUID
	r1, _, err := procConvertInterfaceLUIDToGUID.Call(uintptr(unsafe.Pointer(&luid)), uintptr(unsafe.Pointer(&guid)))
	if r1 != 0 {
		if err != nil && err != windows.ERROR_SUCCESS {
			return err
		}
		return windows.Errno(r1)
	}
	var list []string
	for _, s := range servers {
		if s.IsValid() {
			list = append(list, s.String())
		}
	}
	nsPtr, err := windows.UTF16PtrFromString(strings.Join(list, ","))
	if err != nil {
		return err
	}
	emptyPtr, _ := windows.UTF16PtrFromString("")

	callSet := func(flags uint64) uintptr {
		settings := dnsInterfaceSettings{
			Version:             dnsInterfaceSettingsVersion1,
			Flags:               flags,
			NameServer:          nsPtr,
			SearchList:          emptyPtr,
			RegistrationEnabled: 0,
			EnableLLMNR:         0,
		}
		r2, _, _ := procSetInterfaceDnsSettings.Call(uintptr(unsafe.Pointer(&guid)), uintptr(unsafe.Pointer(&settings)))
		return r2
	}

	baseFlags := uint64(dnsInterfaceSettingsFlagNameserver | dnsInterfaceSettingsFlagSearchList)
	fallbackFlags := baseFlags
	if family == windows.AF_INET6 {
		fallbackFlags |= dnsInterfaceSettingsFlagIPv6
	}
	flags := fallbackFlags
	if family == windows.AF_INET && len(list) > 0 {
		flags |= dnsInterfaceSettingsFlagRegistrationEnabled | dnsInterfaceSettingsFlagEnableLLMNR
	}

	r2 := callSet(flags)
	if r2 == uintptr(windows.ERROR_INVALID_PARAMETER) && flags != fallbackFlags {
		r2 = callSet(fallbackFlags)
	}
	if r2 != 0 {
		return windows.Errno(r2)
	}
	return nil
}

func setInterfaceDNSViaNetsh(tunName string, family uint16, servers []netip.Addr) error {
	name := strings.TrimSpace(tunName)
	if name == "" {
		return fmt.Errorf("empty TUN adapter name for netsh")
	}
	proto := "ipv4"
	if family == windows.AF_INET6 {
		proto = "ipv6"
	}
	var args []string
	if len(servers) == 0 {
		args = []string{"interface", proto, "set", "dnsservers", "name=" + name, "source=dhcp"}
	} else {
		args = []string{"interface", proto, "set", "dnsservers", "name=" + name, "source=static", "address=" + servers[0].String(), "validate=no"}
	}
	ctx, cancel := context.WithTimeout(context.Background(), 5*time.Second)
	defer cancel()
	cmd := exec.CommandContext(ctx, "netsh", args...)
	cmd.SysProcAttr = &syscall.SysProcAttr{HideWindow: true}
	if out, err := cmd.CombinedOutput(); err != nil {
		return fmt.Errorf("netsh dns failed (%s): %w", strings.TrimSpace(string(out)), err)
	}
	return nil
}
