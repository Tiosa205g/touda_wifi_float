//go:build windows

package ca

import (
	"fmt"
	"os/exec"
	"strings"
	"syscall"
)

func hiddenCmd(name string, args ...string) *exec.Cmd {
	cmd := exec.Command(name, args...)
	cmd.SysProcAttr = &syscall.SysProcAttr{HideWindow: true}
	return cmd
}

// IsInstalledInWindows 检查本机 Root CA 是否已安装到当前用户“受信任的根证书颁发机构”。
func (m *Manager) IsInstalledInWindows() bool {
	out, err := hiddenCmd("certutil", "-user", "-verifystore", "Root", m.thumbprint).CombinedOutput()
	if err != nil {
		return false
	}
	return strings.Contains(strings.ToUpper(string(out)), m.thumbprint)
}

// InstallToWindows 调用 Windows 原生 certutil 安装到当前用户根证书库（无需管理员权限，仅弹出一次系统确认框）。
func (m *Manager) InstallToWindows() error {
	if m.IsInstalledInWindows() {
		return nil
	}
	out, err := hiddenCmd("certutil", "-user", "-addstore", "Root", m.certPath).CombinedOutput()
	if err != nil {
		return fmt.Errorf("安装根证书失败: %v (%s)", err, strings.TrimSpace(string(out)))
	}
	return nil
}

// UninstallFromWindows 从当前用户根证书库卸载本程序生成的 Root CA。
func (m *Manager) UninstallFromWindows() error {
	out, err := hiddenCmd("certutil", "-user", "-delstore", "Root", m.thumbprint).CombinedOutput()
	if err != nil {
		return fmt.Errorf("卸载根证书失败: %v (%s)", err, strings.TrimSpace(string(out)))
	}
	return nil
}
