//go:build !windows

package winui

import (
	"fmt"
	"os"
)

func IsWinHTTPProxyActive(proxyAddr string) bool {
	return false
}

func EnableWinHTTPProxy(proxyAddr, caCertPath string) error {
	return fmt.Errorf("当前平台不支持 WinHTTP 系统服务代理")
}

func ResetWinHTTPProxy() error {
	return nil
}

func IsElevated() bool {
	return os.Geteuid() == 0
}

func RelaunchElevated(hideWindow bool, args ...string) error {
	return fmt.Errorf("当前平台不支持自动提权重启")
}
