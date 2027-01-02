//go:build windows

package winui

import (
	"errors"
	"fmt"
	"strings"
	"sync"

	"golang.org/x/sys/windows"
	"golang.org/x/sys/windows/registry"
)

const (
	internetSettingsKey = `Software\Microsoft\Windows\CurrentVersion\Internet Settings`

	// 注意：绝不要把 10.* / 192.168.* 放进绕过列表，否则校内私网系统（如 192.168.48.182）无法经代理走 WebVPN！
	// 仅绕过校园网认证页、极验验证码，以及微软证书固定的极小 Windows Update 元数据接口（真正的补丁下载域名仍走 WebVPN）。
	defaultProxyOverride = "localhost;127.*;a.stu.edu.cn;1.1.1.2;*.webvpn.stu.edu.cn;*.geetest.com;*.geevisit.com;fe3cr.delivery.mp.microsoft.com;fe3.delivery.mp.microsoft.com;fe2.update.microsoft.com;<local>"

	internetOptionRefresh         = 37
	internetOptionSettingsChanged = 39
)

var (
	wininetDLL             = windows.NewLazySystemDLL("wininet.dll")
	procInternetSetOptionW = wininetDLL.NewProc("InternetSetOptionW")
)

type regBackup struct {
	hasEnable   bool
	proxyEnable uint32

	hasServer   bool
	proxyServer string

	hasOverride   bool
	proxyOverride string

	hasAutoConfig bool
	autoConfigURL string
}

// SysProxyManager 线程安全地管理 Windows 系统代理开关，并在关闭/退出时精确恢复原设置。
type SysProxyManager struct {
	mu       sync.Mutex
	active   bool
	curAddr  string
	hasSaved bool
	backup   regBackup
}

func NewSysProxyManager() *SysProxyManager {
	return &SysProxyManager{}
}

func (m *SysProxyManager) CachedActive() bool {
	m.mu.Lock()
	active := m.active
	m.mu.Unlock()
	return active
}

func (m *SysProxyManager) IsActive() bool {
	m.mu.Lock()
	cur := m.curAddr
	m.mu.Unlock()
	if cur != "" {
		st := m.Sync(cur)
		return st.Active
	}
	m.mu.Lock()
	defer m.mu.Unlock()
	return m.active
}

// SysProxyStatus 描述当前 Windows 系统代理归属与外部占用状态。
type SysProxyStatus struct {
	Active          bool
	OccupiedByOther bool
	ExternalDesc    string
	LostOwnership   bool
}

// Sync 校验 Windows 注册表中的系统代理状态；若发现已被其他软件修改或占用，自动放弃接管并显示为关闭。
func (m *SysProxyManager) Sync(expectedAddr string) SysProxyStatus {
	m.mu.Lock()
	defer m.mu.Unlock()

	k, err := registry.OpenKey(registry.CURRENT_USER, internetSettingsKey, registry.QUERY_VALUE)
	if err != nil {
		return SysProxyStatus{Active: m.active}
	}
	defer k.Close()

	cur := readRegBackup(k)
	expected := strings.TrimSpace(expectedAddr)
	if expected == "" {
		expected = strings.TrimSpace(m.curAddr)
	}

	isOurs := cur.hasEnable && cur.proxyEnable == 1 &&
		strings.TrimSpace(cur.autoConfigURL) == "" &&
		expected != "" &&
		strings.EqualFold(strings.TrimSpace(cur.proxyServer), expected)

	externalDesc := ""
	occupiedByOther := false
	if strings.TrimSpace(cur.autoConfigURL) != "" {
		occupiedByOther = true
		externalDesc = "PAC: " + strings.TrimSpace(cur.autoConfigURL)
	} else if cur.hasEnable && cur.proxyEnable == 1 && !isOurs {
		occupiedByOther = true
		if strings.TrimSpace(cur.proxyServer) != "" {
			externalDesc = strings.TrimSpace(cur.proxyServer)
		} else {
			externalDesc = "其他代理"
		}
	}

	if m.active && !isOurs {
		// 被其他软件或用户在系统设置中覆盖/关闭：自动放弃控制权，绝不在退出时覆盖他人设置
		m.active = false
		m.curAddr = ""
		m.hasSaved = false
		return SysProxyStatus{
			Active:          false,
			OccupiedByOther: occupiedByOther,
			ExternalDesc:    externalDesc,
			LostOwnership:   true,
		}
	}

	return SysProxyStatus{
		Active:          m.active && isOurs,
		OccupiedByOther: occupiedByOther,
		ExternalDesc:    externalDesc,
	}
}

// Enable 开启 Windows 系统代理并指向 proxyAddr（如 "127.0.0.1:18118"）。
func (m *SysProxyManager) Enable(proxyAddr string) error {
	m.mu.Lock()
	k, err := registry.OpenKey(registry.CURRENT_USER, internetSettingsKey, registry.QUERY_VALUE|registry.SET_VALUE)
	if err != nil {
		m.mu.Unlock()
		return fmt.Errorf("打开 Windows 代理注册表失败: %w", err)
	}

	if !m.hasSaved {
		m.backup = readRegBackup(k)
		m.hasSaved = true
	}

	if err := k.SetDWordValue("ProxyEnable", 1); err != nil {
		_ = k.Close()
		m.mu.Unlock()
		return fmt.Errorf("写入 ProxyEnable 失败: %w", err)
	}
	if err := k.SetStringValue("ProxyServer", proxyAddr); err != nil {
		_ = k.Close()
		m.mu.Unlock()
		return fmt.Errorf("写入 ProxyServer 失败: %w", err)
	}
	if err := k.SetStringValue("ProxyOverride", defaultProxyOverride); err != nil {
		_ = k.Close()
		m.mu.Unlock()
		return fmt.Errorf("写入 ProxyOverride 失败: %w", err)
	}
	// 避免残留旧 PAC 覆盖手动代理
	_ = k.DeleteValue("AutoConfigURL")
	_ = k.Close()

	m.active = true
	m.curAddr = proxyAddr
	m.mu.Unlock()

	notifyWinInetChangeAsync()
	return nil
}

// Disable 关闭本程序接管的 Windows 系统代理，并还原进入前备份的原注册表值。
func (m *SysProxyManager) Disable() error {
	m.mu.Lock()
	if !m.active && !m.hasSaved {
		m.mu.Unlock()
		return nil
	}

	k, err := registry.OpenKey(registry.CURRENT_USER, internetSettingsKey, registry.QUERY_VALUE|registry.SET_VALUE)
	if err != nil {
		m.mu.Unlock()
		return fmt.Errorf("打开 Windows 代理注册表失败: %w", err)
	}

	if m.hasSaved {
		restoreRegBackup(k, m.backup)
		m.hasSaved = false
	} else {
		_ = k.SetDWordValue("ProxyEnable", 0)
	}
	_ = k.Close()

	m.active = false
	m.curAddr = ""
	m.mu.Unlock()

	notifyWinInetChangeAsync()
	return nil
}

// Restore 在程序退出时调用，确保不会把用户电脑留在失效代理状态。
func (m *SysProxyManager) Restore() {
	_ = m.Disable()
}

func readRegBackup(k registry.Key) regBackup {
	var b regBackup
	if v, _, err := k.GetIntegerValue("ProxyEnable"); err == nil {
		b.hasEnable = true
		b.proxyEnable = uint32(v)
	}
	if v, _, err := k.GetStringValue("ProxyServer"); err == nil {
		b.hasServer = true
		b.proxyServer = v
	}
	if v, _, err := k.GetStringValue("ProxyOverride"); err == nil {
		b.hasOverride = true
		b.proxyOverride = v
	}
	if v, _, err := k.GetStringValue("AutoConfigURL"); err == nil {
		b.hasAutoConfig = true
		b.autoConfigURL = v
	}
	return b
}

func restoreRegBackup(k registry.Key, b regBackup) {
	if b.hasEnable {
		_ = k.SetDWordValue("ProxyEnable", b.proxyEnable)
	} else {
		_ = k.SetDWordValue("ProxyEnable", 0)
	}

	if b.hasServer {
		_ = k.SetStringValue("ProxyServer", b.proxyServer)
	} else {
		delIfExists(k, "ProxyServer")
	}

	if b.hasOverride {
		_ = k.SetStringValue("ProxyOverride", b.proxyOverride)
	} else {
		delIfExists(k, "ProxyOverride")
	}

	if b.hasAutoConfig {
		_ = k.SetStringValue("AutoConfigURL", b.autoConfigURL)
	} else {
		delIfExists(k, "AutoConfigURL")
	}
}

func delIfExists(k registry.Key, name string) {
	err := k.DeleteValue(name)
	if err != nil && !errors.Is(err, registry.ErrNotExist) {
		_ = err
	}
}

var (
	winInetNotifyOnce sync.Once
	winInetNotifyCh   = make(chan struct{}, 1)
)

func notifyWinInetChangeAsync() {
	winInetNotifyOnce.Do(func() {
		go func() {
			for range winInetNotifyCh {
				notifyWinInetChange()
			}
		}()
	})
	select {
	case winInetNotifyCh <- struct{}{}:
	default:
	}
}

func notifyWinInetChange() {
	_, _, _ = procInternetSetOptionW.Call(0, internetOptionSettingsChanged, 0, 0)
	_, _, _ = procInternetSetOptionW.Call(0, internetOptionRefresh, 0, 0)
}
