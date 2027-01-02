//go:build windows

package winui

import (
	"testing"
	"time"
)

func TestSysProxySyncLostOwnership(t *testing.T) {
	// 验证 SysProxyManager.Sync 在模拟被外部修改时自动放弃接管权
	mgr := NewSysProxyManager()
	mgr.mu.Lock()
	mgr.active = true
	mgr.curAddr = "127.0.0.1:59999"
	mgr.hasSaved = true
	mgr.mu.Unlock()
	if !mgr.CachedActive() {
		t.Fatalf("expected CachedActive to be true before Sync")
	}
	st := mgr.Sync("127.0.0.1:59999")
	if st.Active || !st.LostOwnership {
		t.Fatalf("expected Sync to detect external mismatch and drop ownership, got %+v", st)
	}
	if mgr.IsActive() || mgr.CachedActive() {
		t.Fatalf("expected IsActive and CachedActive to be false after LostOwnership")
	}
}

func TestIsWinHTTPProxyActiveNativeFast(t *testing.T) {
	t0 := time.Now()
	_ = IsWinHTTPProxyActive("127.0.0.1:59998")
	if dt := time.Since(t0); dt > 200*time.Millisecond {
		t.Fatalf("expected native WinHTTP proxy lookup <200ms, got %v", dt)
	}
}
