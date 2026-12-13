package router

import (
	"net"
	"strings"
	"sync"
	"time"
)

const localLANCacheTTL = 10 * time.Second

var virtualIfaceKeywords = []string{
	"stu-webvpn",
	"wintun",
	"clash",
	"mihomo",
	"flclash",
	"sing-tun",
	"sing-box",
	"meta",
	"tailscale",
	"zerotier",
	"wireguard",
	"openvpn",
	"tap-",
	"tun ",
	"vmware",
	"vmnet",
	"virtualbox",
	"vbox",
	"wsl",
	"docker",
	"hyper-v",
	"vethernet",
	"teredo",
	"isatap",
	"sangfor",
	"easyconnect",
	"loopback",
}

var (
	localLANMu      sync.Mutex
	localLANCached  []*net.IPNet
	localLANUpdated time.Time
)

func isVirtualInterfaceName(name string) bool {
	low := strings.ToLower(strings.TrimSpace(name))
	if low == "" {
		return true
	}
	for _, kw := range virtualIfaceKeywords {
		if strings.Contains(low, kw) {
			return true
		}
	}
	return false
}

// filterLocalLANPrefix 仅保留合理的物理局域网私网 IPv4 网段（前缀长度 17..30）：
// 覆盖家庭路由器 (/24)、手机热点 (/24, /28)、寝室/校园局域网 (/20../24)，
// 同时避免异常 /8 或 /16 掩码吞掉整个校内 10.0.0.0/8 或 192.168.0.0/16 网段。
func filterLocalLANPrefix(ipNet *net.IPNet) *net.IPNet {
	if ipNet == nil {
		return nil
	}
	ip4 := ipNet.IP.To4()
	if ip4 == nil || !ip4.IsPrivate() || ip4.IsLoopback() || ip4.IsLinkLocalUnicast() {
		return nil
	}
	ones, bits := ipNet.Mask.Size()
	if bits != 32 || ones < 17 || ones > 30 {
		return nil
	}
	masked := ip4.Mask(ipNet.Mask)
	return &net.IPNet{IP: masked, Mask: ipNet.Mask}
}

// DiscoverLocalLANSubnets 探测本机当前活动物理网卡所在的私网 IPv4 局域网网段（带 10s 缓存）。
func DiscoverLocalLANSubnets() []*net.IPNet {
	localLANMu.Lock()
	defer localLANMu.Unlock()
	if time.Since(localLANUpdated) < localLANCacheTTL && localLANCached != nil {
		out := make([]*net.IPNet, len(localLANCached))
		copy(out, localLANCached)
		return out
	}

	ifaces, err := net.Interfaces()
	if err != nil {
		return nil
	}

	seen := make(map[string]bool)
	var nets []*net.IPNet
	for _, iface := range ifaces {
		if iface.Flags&net.FlagUp == 0 {
			continue
		}
		if iface.Flags&net.FlagLoopback != 0 || iface.Flags&net.FlagPointToPoint != 0 {
			continue
		}
		if isVirtualInterfaceName(iface.Name) {
			continue
		}
		addrs, err := iface.Addrs()
		if err != nil {
			continue
		}
		for _, addr := range addrs {
			ipNet, ok := addr.(*net.IPNet)
			if !ok {
				continue
			}
			if filtered := filterLocalLANPrefix(ipNet); filtered != nil {
				key := filtered.String()
				if !seen[key] {
					seen[key] = true
					nets = append(nets, filtered)
				}
			}
		}
	}

	localLANCached = nets
	localLANUpdated = time.Now()
	out := make([]*net.IPNet, len(nets))
	copy(out, nets)
	return out
}

// LocalLANSubnetStrings 返回当前识别到的本机局域网网段 CIDR 字符串列表（供控制面板与主程序展示/判断）。
func LocalLANSubnetStrings() []string {
	nets := DiscoverLocalLANSubnets()
	if len(nets) == 0 {
		return []string{}
	}
	out := make([]string, 0, len(nets))
	for _, n := range nets {
		out = append(out, n.String())
	}
	return out
}
