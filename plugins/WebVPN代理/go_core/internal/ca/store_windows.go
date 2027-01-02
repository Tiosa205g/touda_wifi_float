//go:build windows

package ca

import (
	"context"
	"encoding/hex"
	"fmt"
	"os/exec"
	"runtime"
	"strings"
	"syscall"
	"time"
	"unsafe"

	"golang.org/x/sys/windows"
)

const (
	// Win32 wincrypt.h: CERT_COMPARE_SHA1_HASH (1) << CERT_COMPARE_SHIFT (16)
	certFindSHA1Hash = 0x00010000
	winInstallTTL    = 10 * time.Second
)

func hiddenCmdContext(ctx context.Context, name string, args ...string) *exec.Cmd {
	cmd := exec.CommandContext(ctx, name, args...)
	cmd.SysProcAttr = &syscall.SysProcAttr{HideWindow: true}
	return cmd
}

func isThumbprintInstalledInCurrentUserRoot(thumbprint string) (bool, error) {
	hashBytes, err := hex.DecodeString(strings.TrimSpace(thumbprint))
	if err != nil || len(hashBytes) != 20 {
		return false, fmt.Errorf("invalid SHA1 thumbprint")
	}
	storeNamePtr, err := windows.UTF16PtrFromString("ROOT")
	if err != nil {
		return false, err
	}
	store, err := windows.CertOpenStore(
		windows.CERT_STORE_PROV_SYSTEM,
		0,
		0,
		windows.CERT_SYSTEM_STORE_CURRENT_USER|windows.CERT_STORE_READONLY_FLAG,
		uintptr(unsafe.Pointer(storeNamePtr)),
	)
	if err != nil {
		return false, err
	}
	defer func() { _ = windows.CertCloseStore(store, 0) }()

	blob := struct {
		size uint32
		data *byte
	}{
		size: uint32(len(hashBytes)),
		data: &hashBytes[0],
	}
	cert, err := windows.CertFindCertificateInStore(
		store,
		windows.X509_ASN_ENCODING|windows.PKCS_7_ASN_ENCODING,
		0,
		certFindSHA1Hash,
		unsafe.Pointer(&blob),
		nil,
	)
	runtime.KeepAlive(hashBytes)
	if err != nil {
		return false, nil
	}
	if cert != nil {
		_ = windows.CertFreeCertificateContext(cert)
		return true, nil
	}
	return false, nil
}

// IsInstalledInWindows 通过 Windows CryptoAPI 检查本机 Root CA 是否已安装到当前用户根证书库（带短时缓存，避免轮询频繁拉起 certutil）。
func (m *Manager) IsInstalledInWindows() bool {
	m.winInstallMu.Lock()
	if m.winInstallCached && time.Since(m.winInstallAt) < winInstallTTL {
		val := m.winInstallVal
		m.winInstallMu.Unlock()
		return val
	}
	m.winInstallMu.Unlock()

	installed, err := isThumbprintInstalledInCurrentUserRoot(m.thumbprint)
	if err != nil {
		ctx, cancel := context.WithTimeout(context.Background(), 3*time.Second)
		defer cancel()
		out, cerr := hiddenCmdContext(ctx, "certutil", "-user", "-verifystore", "Root", m.thumbprint).CombinedOutput()
		installed = cerr == nil && strings.Contains(strings.ToUpper(string(out)), m.thumbprint)
	}

	m.winInstallMu.Lock()
	m.winInstallCached = true
	m.winInstallVal = installed
	m.winInstallAt = time.Now()
	m.winInstallMu.Unlock()
	return installed
}

// InstallToWindows 调用 Windows 原生 certutil 安装到当前用户根证书库（无需管理员权限，仅弹出一次系统确认框）。
func (m *Manager) InstallToWindows() error {
	if m.IsInstalledInWindows() {
		return nil
	}
	defer m.invalidateWinInstallCache()
	ctx, cancel := context.WithTimeout(context.Background(), 60*time.Second)
	defer cancel()
	out, err := hiddenCmdContext(ctx, "certutil", "-user", "-addstore", "Root", m.certPath).CombinedOutput()
	if err != nil {
		return fmt.Errorf("安装根证书失败: %v (%s)", err, strings.TrimSpace(string(out)))
	}
	return nil
}

// UninstallFromWindows 从当前用户根证书库卸载本程序生成的 Root CA。
func (m *Manager) UninstallFromWindows() error {
	defer m.invalidateWinInstallCache()
	ctx, cancel := context.WithTimeout(context.Background(), 15*time.Second)
	defer cancel()
	out, err := hiddenCmdContext(ctx, "certutil", "-user", "-delstore", "Root", m.thumbprint).CombinedOutput()
	if err != nil {
		return fmt.Errorf("卸载根证书失败: %v (%s)", err, strings.TrimSpace(string(out)))
	}
	return nil
}
