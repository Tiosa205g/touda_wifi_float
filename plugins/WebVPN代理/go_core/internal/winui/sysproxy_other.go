//go:build !windows

package winui

import "fmt"

// SysProxyStatus 描述系统代理归属与外部占用状态（非 Windows 占位）。
type SysProxyStatus struct {
	Active          bool
	OccupiedByOther bool
	ExternalDesc    string
	LostOwnership   bool
}

// SysProxyManager 在非 Windows 平台提供空实现。
type SysProxyManager struct{}

func NewSysProxyManager() *SysProxyManager {
	return &SysProxyManager{}
}

func (m *SysProxyManager) IsActive() bool {
	return false
}

func (m *SysProxyManager) CachedActive() bool {
	return false
}

func (m *SysProxyManager) Sync(expectedAddr string) SysProxyStatus {
	return SysProxyStatus{}
}

func (m *SysProxyManager) Enable(proxyAddr string) error {
	return fmt.Errorf("当前平台暂不支持自动设置系统代理，请在系统或应用中手动配置 HTTP/SOCKS5 代理")
}

func (m *SysProxyManager) Disable() error {
	return nil
}

func (m *SysProxyManager) Restore() {}
