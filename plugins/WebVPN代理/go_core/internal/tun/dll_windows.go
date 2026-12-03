//go:build windows

package tun

import (
	"fmt"
	"os"
	"path/filepath"

	webvpnassets "stu-webvpn4all"
)

// EnsureWintunDLL 确保可执行文件同目录存在官方 wintun.dll，以配合 golang.zx2c4.com/wintun 的安全加载机制，保持单文件绿色发布体验。
func EnsureWintunDLL() error {
	if len(webvpnassets.WintunDLL) == 0 {
		return fmt.Errorf("未嵌入 wintun.dll 资源")
	}
	exePath, err := os.Executable()
	if err != nil {
		return fmt.Errorf("定位可执行文件路径失败: %w", err)
	}
	dllPath := filepath.Join(filepath.Dir(exePath), "wintun.dll")
	if st, err := os.Stat(dllPath); err == nil && !st.IsDir() && st.Size() == int64(len(webvpnassets.WintunDLL)) {
		return nil
	}
	if err := os.WriteFile(dllPath, webvpnassets.WintunDLL, 0o644); err != nil {
		// 若文件正被占用来不及覆盖但已存在有效副本，允许继续尝试加载
		if st, serr := os.Stat(dllPath); serr == nil && !st.IsDir() && st.Size() > 0 {
			return nil
		}
		return fmt.Errorf("释放 wintun.dll 到 %s 失败: %w", dllPath, err)
	}
	return nil
}
