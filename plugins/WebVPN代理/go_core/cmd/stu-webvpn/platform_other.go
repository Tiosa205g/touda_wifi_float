//go:build !windows

package main

import (
	"errors"
	"log"
	"os/exec"
	"runtime"
	"syscall"
	"time"
)

func watchParentProcess(pid int, onExit func()) {
	if pid <= 0 {
		return
	}
	tk := time.NewTicker(2 * time.Second)
	defer tk.Stop()
	for range tk.C {
		err := syscall.Kill(pid, 0)
		if errors.Is(err, syscall.ESRCH) {
			log.Printf("[守护] 检测到主程序进程 (PID=%d) 已退出，自动清理并退出", pid)
			onExit()
			return
		}
	}
}

func registerCloseHandler(onExit func()) {}

func openBrowser(rawURL string) error {
	if runtime.GOOS == "darwin" {
		return exec.Command("open", rawURL).Start()
	}
	return exec.Command("xdg-open", rawURL).Start()
}
