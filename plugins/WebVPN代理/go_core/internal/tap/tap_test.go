package tap

import (
	"bytes"
	"compress/gzip"
	"encoding/base64"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"sync"
	"testing"
	"time"
)

func TestRegisterValidationAndRedactedSnapshot(t *testing.T) {
	mgr := NewManager()
	defer mgr.Close()

	// Reject non-loopback CallbackURL (SSRF protection)
	for _, bad := range []string{
		"",
		"https://127.0.0.1:9999/cb",
		"http://example.com:80/cb",
		"http://192.168.1.10:8080/cb",
		"http://localhost:8080/cb", // require numeric loopback IP
		"http://127.0.0.1/cb",      // require explicit port
	} {
		if _, err := mgr.Register(Registration{
			ID:          "bad",
			Enabled:     true,
			CallbackURL: bad,
			Rules:       []Rule{{ID: "r1", Hosts: []string{"192.168.70.28"}}},
		}); err == nil {
			t.Fatalf("expected error for invalid callback_url %q", bad)
		}
	}

	// Reject empty rules / empty ID
	if _, err := mgr.Register(Registration{
		ID:          "",
		Enabled:     true,
		CallbackURL: "http://127.0.0.1:12345/cb",
		Rules:       []Rule{{ID: "r1", Hosts: []string{"192.168.70.28"}}},
	}); err == nil {
		t.Fatal("expected error for empty ID")
	}
	if _, err := mgr.Register(Registration{
		ID:          "no_rules",
		Enabled:     true,
		CallbackURL: "http://127.0.0.1:12345/cb",
	}); err == nil {
		t.Fatal("expected error for empty rules")
	}

	// Valid registration
	changed, err := mgr.Register(Registration{
		ID:              "physics_lab",
		Enabled:         true,
		DirectIntercept: true,
		AllowLAN:        false,
		CallbackURL:     "http://127.0.0.1:12345/tap/event",
		CallbackToken:   "super-secret-token",
		Rules: []Rule{{
			ID:           "paper_xml",
			Hosts:        []string{"192.168.70.28"},
			MaxBodyBytes: 999 * 1024 * 1024, // clamped to HardMaxBodyBytes
		}},
	})
	if err != nil {
		t.Fatalf("Register failed: %v", err)
	}
	if !changed {
		t.Fatal("expected routeChanged=true on first direct-intercept register")
	}

	// Re-register with identical direct-intercept host set
	changed2, err := mgr.Register(Registration{
		ID:              "physics_lab",
		Enabled:         true,
		DirectIntercept: true,
		AllowLAN:        false,
		CallbackURL:     "http://127.0.0.1:12345/tap/event",
		CallbackToken:   "super-secret-token",
		Rules: []Rule{{
			ID:    "paper_xml",
			Hosts: []string{"192.168.70.28"},
		}},
	})
	if err != nil || changed2 {
		t.Fatalf("expected changed=false, err=nil, got changed=%v err=%v", changed2, err)
	}

	snap := mgr.Snapshot()
	if !snap.Enabled || snap.Count != 1 {
		t.Fatalf("unexpected snapshot: %+v", snap)
	}
	rawSnap, _ := json.Marshal(snap)
	if bytes.Contains(rawSnap, []byte("super-secret-token")) {
		t.Fatalf("callback_token leaked in snapshot: %s", string(rawSnap))
	}

	if !mgr.ShouldInterceptDirect("192.168.70.28", 7102, true) {
		t.Fatal("expected loopback direct intercept match")
	}
	if mgr.ShouldInterceptDirect("192.168.70.28", 7102, false) {
		t.Fatal("expected LAN direct intercept rejected when AllowLAN=false")
	}
	if got := mgr.DirectInterceptHosts(true); len(got) != 1 || got[0] != "192.168.70.28" {
		t.Fatalf("unexpected DirectInterceptHosts(true): %v", got)
	}
	if got := mgr.DirectInterceptHosts(false); len(got) != 0 {
		t.Fatalf("expected empty DirectInterceptHosts(false), got %v", got)
	}

	if !mgr.Unregister("physics_lab") {
		t.Fatal("expected routeChanged=true on unregister")
	}
	if mgr.ShouldInterceptDirect("192.168.70.28", 7102, true) {
		t.Fatal("expected no intercept after unregister")
	}
}

func TestMatchingAndAsyncCallbackDelivery(t *testing.T) {
	var mu sync.Mutex
	var events []Event
	var tokens []string
	done := make(chan struct{}, 4)

	cb := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		var evt Event
		if err := json.NewDecoder(r.Body).Decode(&evt); err != nil {
			http.Error(w, err.Error(), http.StatusBadRequest)
			return
		}
		mu.Lock()
		events = append(events, evt)
		tokens = append(tokens, r.Header.Get("X-Control-Token"))
		mu.Unlock()
		done <- struct{}{}
		w.WriteHeader(http.StatusOK)
	}))
	defer cb.Close()

	mgr := NewManager()
	defer mgr.Close()

	// Zero-alloc fast path before registering
	if m := mgr.MatchRequest("192.168.70.28", 7102, "POST", "/ExamYuXIAPI/FindPaperContentByPaperID", true); m != nil {
		t.Fatalf("expected nil match when empty, got %v", m)
	}

	if _, err := mgr.Register(Registration{
		ID:              "physics_lab",
		Enabled:         true,
		DirectIntercept: true,
		AllowLAN:        false,
		CallbackURL:     cb.URL,
		CallbackToken:   "cb-tok-123",
		Rules: []Rule{
			{
				ID:           "paper_xml",
				Hosts:        []string{"192.168.70.28"},
				PathContains: []string{"FindPaperContentByPaperID"},
			},
			{
				ID:           "report_score",
				Hosts:        []string{"192.168.70.28"},
				BodyPrefixes: []string{`{"Score":`},
			},
		},
	}); err != nil {
		t.Fatalf("Register: %v", err)
	}

	// 1. Gzipped XML response matched by path_contains (case-insensitive)
	xmlPayload := []byte("<Paper><Title><PaperName>示波器实验</PaperName></Title></Paper>")
	var gz bytes.Buffer
	zw := gzip.NewWriter(&gz)
	_, _ = zw.Write(xmlPayload)
	_ = zw.Close()

	reqMatches := mgr.MatchRequest("192.168.70.28", 7102, "POST", "/examyuxiapi/findpapercontentbypaperid", true)
	respRules, maxBytes := mgr.FilterResponseRules(reqMatches, 200, "text/xml; charset=utf-8")
	if len(respRules) == 0 || maxBytes != DefaultMaxBodyBytes {
		t.Fatalf("unexpected filter result: len=%d maxBytes=%d", len(respRules), maxBytes)
	}
	decomp := func(raw []byte, enc string) ([]byte, bool) {
		gr, err := gzip.NewReader(bytes.NewReader(raw))
		if err != nil {
			return raw, false
		}
		defer gr.Close()
		var out bytes.Buffer
		_, err = out.ReadFrom(gr)
		return out.Bytes(), err == nil
	}
	mgr.DispatchAsync(EventMeta{
		Method:      "POST",
		Scheme:      "http",
		Host:        "192.168.70.28",
		Port:        7102,
		Path:        "/ExamYuXIAPI/FindPaperContentByPaperID",
		URL:         "http://192.168.70.28:7102/ExamYuXIAPI/FindPaperContentByPaperID",
		StatusCode:  200,
		ContentType: "text/xml; charset=utf-8",
	}, gz.Bytes(), "gzip", respRules, decomp)

	// 2. JSON Score response with UTF-8 BOM and leading whitespace
	bomScore := append([]byte{0xEF, 0xBB, 0xBF}, []byte("  \r\n{\"Score\":95,\"Msg\":\"ok\"}")...)
	reqMatches2 := mgr.MatchRequest("192.168.70.28", 7102, "POST", "/ReportAPI/Submit", true)
	respRules2, _ := mgr.FilterResponseRules(reqMatches2, 200, "application/json")
	mgr.DispatchAsync(EventMeta{
		Method:      "POST",
		Scheme:      "http",
		Host:        "192.168.70.28",
		Port:        7102,
		Path:        "/ReportAPI/Submit",
		URL:         "http://192.168.70.28:7102/ReportAPI/Submit",
		StatusCode:  200,
		ContentType: "application/json",
	}, bomScore, "", respRules2, nil)

	// 3. Non-matching JSON must NOT emit an event
	mgr.DispatchAsync(EventMeta{
		Method:     "POST",
		Host:       "192.168.70.28",
		Path:       "/ReportAPI/Other",
		StatusCode: 200,
	}, []byte(`{"Other":123}`), "", respRules2, nil)

	for i := 0; i < 2; i++ {
		select {
		case <-done:
		case <-time.After(3 * time.Second):
			t.Fatalf("timed out waiting for callback event %d", i+1)
		}
	}
	time.Sleep(100 * time.Millisecond)

	mu.Lock()
	defer mu.Unlock()
	if len(events) != 2 {
		t.Fatalf("expected exactly 2 events, got %d: %+v", len(events), events)
	}
	byRule := map[string]Event{}
	for i, e := range events {
		byRule[e.RuleID] = e
		if tokens[i] != "cb-tok-123" {
			t.Fatalf("unexpected token: %q", tokens[i])
		}
	}
	paperEvt, ok := byRule["paper_xml"]
	if !ok {
		t.Fatalf("missing paper_xml event: %+v", byRule)
	}
	gotXML, err := base64.StdEncoding.DecodeString(paperEvt.BodyBase64)
	if err != nil || !bytes.Equal(gotXML, xmlPayload) {
		t.Fatalf("unexpected paper body: %q err=%v", string(gotXML), err)
	}
	scoreEvt, ok := byRule["report_score"]
	if !ok {
		t.Fatalf("missing report_score event: %+v", byRule)
	}
	gotScore, err := base64.StdEncoding.DecodeString(scoreEvt.BodyBase64)
	if err != nil || !bytes.Equal(gotScore, bomScore) {
		t.Fatalf("unexpected score body: %q err=%v", string(gotScore), err)
	}

	// Non-200 filtered out by default
	if nr, _ := mgr.FilterResponseRules(reqMatches, 404, "text/xml"); len(nr) != 0 {
		t.Fatalf("expected 404 filtered out by default, got %v", nr)
	}
	// LAN rejected when AllowLAN=false
	if lm := mgr.MatchRequest("192.168.70.28", 7102, "POST", "/ExamYuXIAPI/FindPaperContentByPaperID", false); len(lm) != 0 {
		t.Fatalf("expected LAN request rejected, got %v", lm)
	}
}
