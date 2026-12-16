//go:build windows

package winui

import (
	"fmt"
	"os"
	"os/exec"
	"strings"
	"syscall"
	"unsafe"

	"golang.org/x/sys/windows"
)

const (
	winHTTPBypassList = "localhost;127.*;a.stu.edu.cn;1.1.1.2;*.webvpn.stu.edu.cn;*.geetest.com;*.geevisit.com;fe3cr.delivery.mp.microsoft.com;fe3.delivery.mp.microsoft.com;fe2.update.microsoft.com;*.sls.update.microsoft.com"

	seeMaskNoCloseProcess = 0x00000040
)

var (
	shell32DLL          = windows.NewLazySystemDLL("shell32.dll")
	procShellExecuteExW = shell32DLL.NewProc("ShellExecuteExW")
)

type shellExecuteInfoW struct {
	CbSize       uint32
	FMask        uint32
	Hwnd         uintptr
	LpVerb       *uint16
	LpFile       *uint16
	LpParameters *uint16
	LpDirectory  *uint16
	NShow        int32
	HInstApp     uintptr
	LpIDList     uintptr
	LpClass      *uint16
	HkeyClass    uintptr
	DwHotKey     uint32
	HIcon        uintptr
	HProcess     windows.Handle
}

// IsWinHTTPProxyActive 读取当前系统 WinHTTP 代理状态（无需管理员权限），判断是否正指向目标地址。
func IsWinHTTPProxyActive(proxyAddr string) bool {
	cmd := exec.Command("netsh", "winhttp", "show", "proxy")
	cmd.SysProcAttr = &syscall.SysProcAttr{HideWindow: true}
	out, err := cmd.CombinedOutput()
	if err != nil {
		return false
	}
	return strings.Contains(strings.ToLower(string(out)), strings.ToLower(strings.TrimSpace(proxyAddr)))
}

// EnableWinHTTPProxy 申请一次 UAC 管理员权限：
// 1. 将本机根证书安装到 LocalMachine\Root（供 SYSTEM 账户下的 Windows Update 信任）；
// 2. 通过 netsh winhttp set proxy 将系统服务代理指向 proxyAddr，并自动绕过微软证书固定的极小元数据接口。
func EnableWinHTTPProxy(proxyAddr, caCertPath string) error {
	params := fmt.Sprintf(`/c certutil -addstore Root "%s" && netsh winhttp set proxy proxy-server="%s" bypass-list="%s"`,
		caCertPath, proxyAddr, winHTTPBypassList)
	if err := runElevatedAndWait("cmd.exe", params); err != nil {
		return fmt.Errorf("开启 WinHTTP 代理失败（可能取消了管理员授权）: %w", err)
	}
	if !IsWinHTTPProxyActive(proxyAddr) {
		return fmt.Errorf("WinHTTP 代理设置未生效，请重试")
	}
	return nil
}

// ResetWinHTTPProxy 申请管理员权限执行 netsh winhttp reset proxy，恢复系统服务默认直连。
func ResetWinHTTPProxy() error {
	if err := runElevatedAndWait("netsh.exe", "winhttp reset proxy"); err != nil {
		return fmt.Errorf("还原 WinHTTP 代理失败（可能取消了管理员授权）: %w", err)
	}
	return nil
}

// IsElevated 检测当前进程是否拥有 Windows 管理员权限（TUN 模式创建虚拟网卡所需）。
func IsElevated() bool {
	return windows.GetCurrentProcessToken().IsElevated()
}

// RelaunchElevated 请求 UAC 提权以管理员身份重启当前程序（用于开启 TUN 模式）。
func RelaunchElevated(hideWindow bool, args ...string) error {
	exePath, err := os.Executable()
	if err != nil {
		return fmt.Errorf("获取当前程序路径失败: %w", err)
	}
	verbPtr, err := windows.UTF16PtrFromString("runas")
	if err != nil {
		return err
	}
	filePtr, err := windows.UTF16PtrFromString(exePath)
	if err != nil {
		return err
	}
	var quoted []string
	for _, a := range args {
		quoted = append(quoted, windows.EscapeArg(a))
	}
	paramsPtr, err := windows.UTF16PtrFromString(strings.Join(quoted, " "))
	if err != nil {
		return err
	}

	nShow := int32(1) // SW_SHOWNORMAL
	if hideWindow {
		nShow = 0 // SW_HIDE
	}
	sei := shellExecuteInfoW{
		CbSize:       uint32(unsafe.Sizeof(shellExecuteInfoW{})),
		FMask:        seeMaskNoCloseProcess,
		LpVerb:       verbPtr,
		LpFile:       filePtr,
		LpParameters: paramsPtr,
		NShow:        nShow,
	}
	ret, _, callErr := procShellExecuteExW.Call(uintptr(unsafe.Pointer(&sei)))
	if ret == 0 {
		return callErr
	}
	if sei.HProcess != 0 {
		_ = windows.CloseHandle(sei.HProcess)
	}
	return nil
}

func runElevatedAndWait(file, params string) error {
	verbPtr, err := windows.UTF16PtrFromString("runas")
	if err != nil {
		return err
	}
	filePtr, err := windows.UTF16PtrFromString(file)
	if err != nil {
		return err
	}
	paramsPtr, err := windows.UTF16PtrFromString(params)
	if err != nil {
		return err
	}

	sei := shellExecuteInfoW{
		CbSize:       uint32(unsafe.Sizeof(shellExecuteInfoW{})),
		FMask:        seeMaskNoCloseProcess,
		LpVerb:       verbPtr,
		LpFile:       filePtr,
		LpParameters: paramsPtr,
		NShow:        0, // SW_HIDE
	}
	ret, _, callErr := procShellExecuteExW.Call(uintptr(unsafe.Pointer(&sei)))
	if ret == 0 {
		return callErr
	}
	if sei.HProcess != 0 {
		defer windows.CloseHandle(sei.HProcess)
		_, _ = windows.WaitForSingleObject(sei.HProcess, 30000)
		var exitCode uint32
		if err := windows.GetExitCodeProcess(sei.HProcess, &exitCode); err == nil && exitCode != 0 {
			return fmt.Errorf("命令返回非零退出码: %d", exitCode)
		}
	}
	return nil
}
