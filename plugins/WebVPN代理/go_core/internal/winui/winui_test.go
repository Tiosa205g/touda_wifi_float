//go:build windows

package winui

import (
	"testing"
)

func TestSysProxySyncLostOwnership(t *testing.T) {
	// 验证 SysProxyManager.Sync 在模拟被外部修改时自动放弃接管权
	mgr := NewSysProxyManager()
	mgr.mu.Lock()
	mgr.active = true
	mgr.curAddr = "127.0.0.1:59999"
	mgr.hasSaved = true
	mgr.mu.Unlock()
	st := mgr.Sync("127.0.0.1:59999")
	if st.Active || !st.LostOwnership {
		t.Fatalf("expected Sync to detect external mismatch and drop ownership, got %+v", st)
	}
	if mgr.IsActive() {
		t.Fatalf("expected IsActive to be false after LostOwnership")
	}
}
