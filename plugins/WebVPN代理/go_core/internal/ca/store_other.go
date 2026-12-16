//go:build !windows

package ca

import "fmt"

// IsInstalledInWindows 在非 Windows 平台返回 false（需用户在系统或浏览器手动信任 ca.crt）。
func (m *Manager) IsInstalledInWindows() bool {
	return false
}

// InstallToWindows 在非 Windows 平台不支持自动安装。
func (m *Manager) InstallToWindows() error {
	return fmt.Errorf("当前平台不支持自动安装根证书，请下载 ca.crt 后手动信任")
}

// UninstallFromWindows 在非 Windows 平台不支持自动卸载。
func (m *Manager) UninstallFromWindows() error {
	return fmt.Errorf("当前平台不支持自动卸载根证书，请在系统证书管理中手动移除")
}
