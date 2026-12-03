package auth

import (
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"testing"
	"time"

	"stu-webvpn4all/internal/config"
)

func TestTriggerAutoReloginAndWait(t *testing.T) {
	tmpDir := t.TempDir()
	store := config.NewStore(tmpDir)
	mgr := NewManager(store, nil)

	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Header.Get("X-Control-Token") != "secret-token" {
			http.Error(w, "forbidden", http.StatusForbidden)
			return
		}
		_ = json.NewEncoder(w).Encode(map[string]any{
			"ok":    true,
			"twfid": "new_twfid_12345678",
		})
	}))
	defer srv.Close()

	mgr.SetReloginCallback(srv.URL, "secret-token")
	twfid, ok := mgr.TriggerAutoReloginAndWait(3 * time.Second)
	if !ok || twfid != "new_twfid_12345678" {
		t.Fatalf("expected relogin callback to return new TWFID, got ok=%v twfid=%q", ok, twfid)
	}
	if got := store.ReloadTWFID(false); got != "new_twfid_12345678" {
		t.Fatalf("expected store TWFID updated, got %q", got)
	}
}
