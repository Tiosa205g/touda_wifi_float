//go:build windows

package main

import (
	"log"
	"os/exec"
	"syscall"

	"golang.org/x/sys/windows"
)

func watchParentProcess(pid int, onExit func()) {
	if pid <= 0 {
		return
	}
	h, err := windows.OpenProcess(windows.SYNCHRONIZE, false, uint32(pid))
	if err != nil {
		log.Printf("[守护] 无法监听父进程 PID=%d (%v)，退回定时检查", pid, err)
		return
	}
	defer windows.CloseHandle(h)

	for {
		event, err := windows.WaitForSingleObject(h, 2000)
		if err == nil && event == windows.WAIT_OBJECT_0 {
			log.Printf("[守护] 检测到主程序进程 (PID=%d) 已退出，自动清理并退出", pid)
			onExit()
			return
		}
	}
}

const (
	ctrlCloseEvent    = 2
	ctrlLogoffEvent   = 5
	ctrlShutdownEvent = 6
)

var (
	kernel32DLL             = windows.NewLazySystemDLL("kernel32.dll")
	procSetConsoleCtrlHandl = kernel32DLL.NewProc("SetConsoleCtrlHandler")
	consoleCtrlCallback     uintptr
)

// registerCloseHandler 在 Windows 控制台窗口关闭/注销/关机时触发优雅清理，还原 TUN 与系统代理。
func registerCloseHandler(onExit func()) {
	if onExit == nil {
		return
	}
	consoleCtrlCallback = syscall.NewCallback(func(ctrlType uint32) uintptr {
		switch ctrlType {
		case ctrlCloseEvent, ctrlLogoffEvent, ctrlShutdownEvent:
			onExit()
			return 1
		default:
			return 0
		}
	})
	_, _, _ = procSetConsoleCtrlHandl.Call(consoleCtrlCallback, 1)
}

func openBrowser(rawURL string) error {
	return exec.Command("rundll32", "url.dll,FileProtocolHandler", rawURL).Start()
}
