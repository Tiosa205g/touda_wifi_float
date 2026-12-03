package logbuf

import "testing"

func TestHubRingAndSubscribe(t *testing.T) {
	h := NewHub(3)
	ch, unsub := h.Subscribe()
	defer unsub()

	h.Add("WEBVPN", "ok", "GET https://www.stu.edu.cn/ << 200")
	h.Add("DIRECT", "info", "CONNECT geetest.com:443")
	h.Add("WS", "ok", "wss://echo.websocket.org/ << 101")
	h.Add("AUTH", "warn", "TWFID expired")

	recent := h.Recent(10)
	if len(recent) != 3 {
		t.Fatalf("expected 3 buffered entries, got %d", len(recent))
	}
	if recent[0].Tag != "DIRECT" || recent[2].Tag != "AUTH" {
		t.Fatalf("unexpected ring contents: %+v", recent)
	}

	first := <-ch
	if first.Tag != "WEBVPN" {
		t.Fatalf("unexpected first subscribed event: %+v", first)
	}

	w := h.StdLogWriter()
	_, _ = w.Write([]byte("2026/12/01 17:35:00 [自动登录] 登录成功，已自动更新\n"))
	last := h.Recent(1)[0]
	if last.Tag != "AUTH" || last.Level != "ok" || last.Message != "[自动登录] 登录成功，已自动更新" {
		t.Fatalf("unexpected stdLogWriter parse: %+v", last)
	}
}
