//go:build !windows

package tun

import (
	"context"
	"fmt"
	"net"
	"time"

	"stu-webvpn4all/internal/config"
	"stu-webvpn4all/internal/logbuf"
	"stu-webvpn4all/internal/proxy"
	"stu-webvpn4all/internal/traffic"
)

// TunStatus 暴露给控制面板展示当前 TUN 运行状态（非 Windows 占位）。
type TunStatus struct {
	Running         bool     `json:"running"`
	DesiredEnabled  bool     `json:"desired_enabled"`
	StandbyForClash bool     `json:"standby_for_clash"`
	AdapterName     string   `json:"adapter_name"`
	IPv4            string   `json:"ipv4"`
	DNSv4           string   `json:"dns_v4"`
	DNSv6           string   `json:"dns_v6,omitempty"`
	MTU             int      `json:"mtu"`
	Error           string   `json:"error,omitempty"`
	PrimaryPhysName string   `json:"primary_phys_name,omitempty"`
	PrimaryPhysIP   string   `json:"primary_phys_ip,omitempty"`
	ClashTUNActive  bool     `json:"clash_tun_active"`
	ClashTUNNames   []string `json:"clash_tun_names,omitempty"`
	VirtualNICCount int      `json:"virtual_nic_count"`
	VirtualNICNames []string `json:"virtual_nic_names,omitempty"`
	TCPWebVPNCount  int64    `json:"tcp_webvpn_count"`
	TCPDirectCount  int64    `json:"tcp_direct_count"`
	UDPDirectCount  int64    `json:"udp_direct_count"`
}

// Manager 在非 Windows 平台提供空实现，直连拨号走标准 net.Dialer。
type Manager struct{}

func NewManager(store *config.Store, proxySrv *proxy.Server, tracker *traffic.Tracker, logHub *logbuf.Hub, onStateChange func()) *Manager {
	return &Manager{}
}

func (m *Manager) StartWatcher()            {}
func (m *Manager) Close()                   {}
func (m *Manager) IsRunning() bool          { return false }
func (m *Manager) IsStandby() bool          { return false }
func (m *Manager) IsEnabledOrStandby() bool { return false }
func (m *Manager) OnRuleChanged()           {}
func (m *Manager) Stop()                    {}

func (m *Manager) DirectDialContext(ctx context.Context, network, addr string) (net.Conn, error) {
	return (&net.Dialer{Timeout: 8 * time.Second}).DialContext(ctx, network, addr)
}

func (m *Manager) Start() error {
	return fmt.Errorf("当前平台暂不支持 TUN 模式，请使用 HTTP/HTTPS 或 SOCKS5 代理模式")
}

func (m *Manager) Status() TunStatus {
	return TunStatus{}
}
