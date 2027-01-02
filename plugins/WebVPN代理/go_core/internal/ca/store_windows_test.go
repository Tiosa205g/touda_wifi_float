//go:build windows

package ca

import (
	"testing"
	"time"
)

func TestIsInstalledInWindowsFastAndCached(t *testing.T) {
	mgr, err := NewManager(t.TempDir())
	if err != nil {
		t.Fatalf("NewManager: %v", err)
	}
	t0 := time.Now()
	first := mgr.IsInstalledInWindows()
	dt1 := time.Since(t0)
	if first {
		t.Fatalf("fresh random CA must not be installed in CurrentUser Root")
	}
	if dt1 > 200*time.Millisecond {
		t.Fatalf("expected native CryptoAPI lookup <200ms, got %v", dt1)
	}
	t1 := time.Now()
	second := mgr.IsInstalledInWindows()
	dt2 := time.Since(t1)
	if second {
		t.Fatalf("cached result should stay false")
	}
	if dt2 > 20*time.Millisecond {
		t.Fatalf("expected cached lookup <20ms, got %v", dt2)
	}
	mgr.invalidateWinInstallCache()
	if mgr.winInstallCached {
		t.Fatalf("cache should be invalidated")
	}
}
