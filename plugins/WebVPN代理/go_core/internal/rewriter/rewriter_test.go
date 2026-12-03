package rewriter

import (
	"strings"
	"testing"
)

func TestEncodeHost(t *testing.T) {
	cases := []struct {
		host   string
		scheme string
		port   int
		want   string
	}{
		{"www.stu.edu.cn", "https", 443, "www-stu-edu-cn-s.webvpn.stu.edu.cn"},
		{"192.168.48.182", "http", 80, "192-168-48-182.webvpn.stu.edu.cn"},
		{"10.54.26.14", "http", 9000, "10-54-26-14-9000-p.webvpn.stu.edu.cn"},
		{"10.54.26.14", "https", 8443, "10-54-26-14-8443-p-s.webvpn.stu.edu.cn"},
		{"postman-echo.com", "https", 443, "postman--echo-com-s.webvpn.stu.edu.cn"},
		{"a--b.c-d.example.com", "https", 443, "a----b-c--d-example-com-s.webvpn.stu.edu.cn"},
		{"my-app.stu.edu.cn", "http", 8080, "my--app-stu-edu-cn-8080-p.webvpn.stu.edu.cn"},
	}
	for _, tc := range cases {
		got := EncodeHost(tc.host, tc.scheme, tc.port, DefaultBaseDomain)
		if got != tc.want {
			t.Errorf("EncodeHost(%q,%q,%d) = %q, want %q", tc.host, tc.scheme, tc.port, got, tc.want)
		}
	}
}

func TestDecodeHostRoundtrip(t *testing.T) {
	cases := []struct {
		in     string
		ws     bool
		scheme string
		host   string
		port   int
	}{
		{"www-stu-edu-cn-s.webvpn.stu.edu.cn", false, "https", "www.stu.edu.cn", 0},
		{"192-168-48-182.webvpn.stu.edu.cn", false, "http", "192.168.48.182", 0},
		{"10-54-26-14-9000-p.webvpn.stu.edu.cn", false, "http", "10.54.26.14", 9000},
		{"10-54-26-14-8443-p-s.webvpn.stu.edu.cn", false, "https", "10.54.26.14", 8443},
		{"postman--echo-com-s.webvpn.stu.edu.cn", false, "https", "postman-echo.com", 0},
		{"a----b-c--d-example-com-s.webvpn.stu.edu.cn", false, "https", "a--b.c-d.example.com", 0},
		{"echo-websocket-org-s.webvpn.stu.edu.cn", true, "wss", "echo.websocket.org", 0},
	}
	for _, tc := range cases {
		dec, ok := DecodeHost(tc.in, DefaultBaseDomain, tc.ws)
		if !ok {
			t.Fatalf("DecodeHost(%q) returned ok=false", tc.in)
		}
		if dec.Scheme != tc.scheme || dec.Host != tc.host || dec.Port != tc.port {
			t.Errorf("DecodeHost(%q) = %+v, want (%s,%s,%d)", tc.in, dec, tc.scheme, tc.host, tc.port)
		}
	}
}

func TestEncodeAndDecodeURLs(t *testing.T) {
	if got := EncodeURL("https://postman-echo.com/headers?a=1", DefaultBaseDomain, DefaultWebVPNPort); got != "http://postman--echo-com-s.webvpn.stu.edu.cn:8118/headers?a=1" {
		t.Errorf("EncodeURL got %q", got)
	}
	if got := DecodeURLsInText("http://www-bilibili-com-s.webvpn.stu.edu.cn:8118/video/1", DefaultBaseDomain, DefaultWebVPNPort); got != "https://www.bilibili.com/video/1" {
		t.Errorf("DecodeURLsInText got %q", got)
	}
	if got := DecodeURLsInText(`<link href="//s1-hdslb-com-s.webvpn.stu.edu.cn:8118/a.css">`, DefaultBaseDomain, DefaultWebVPNPort); got != `<link href="//s1.hdslb.com/a.css">` {
		t.Errorf("DecodeURLsInText protocol-relative got %q", got)
	}
	if got := DecodeURLsInText("http://10-54-26-14-9000-p.webvpn.stu.edu.cn:8118/app", DefaultBaseDomain, DefaultWebVPNPort); got != "http://10.54.26.14:9000/app" {
		t.Errorf("DecodeURLsInText port got %q", got)
	}
}

func TestCleanHTMLAndJS(t *testing.T) {
	sample := `<html><head>` +
		`<script src=/sf-webproxy/api/vpn-config></script>` +
		`<script src=/sf-webproxy/resource/web_proxy.js?v=1.4.6></script>` +
		`<script src="/sf-webproxy/resource/postMessage.js"></script>` +
		`<link href="//s1-hdslb-com-s.webvpn.stu.edu.cn:8118/app.css">` +
		`</head><body><a href="http://xyh-stu-edu-cn-s.webvpn.stu.edu.cn:8118/index">Alumni</a></body></html>`

	cleaned := CleanHTMLResponse(sample, DefaultBaseDomain, DefaultWebVPNPort)
	if strings.Contains(cleaned, "/sf-webproxy/") || strings.Contains(cleaned, "webvpn.stu.edu.cn") {
		t.Fatalf("CleanHTMLResponse left artifacts: %s", cleaned)
	}
	if !strings.Contains(cleaned, "__stuWebvpnShim") || !strings.Contains(cleaned, `href="//s1.hdslb.com/app.css"`) || !strings.Contains(cleaned, `href="https://xyh.stu.edu.cn/index"`) {
		t.Fatalf("CleanHTMLResponse missing expected content: %s", cleaned)
	}

	// 实测抖音 player JS 语法破坏修复
	broken := `function(U,F){proxyTargetWindow(if(!!R.instance)(R.instance instanceof SharedWorker?proxyLoc(R.instance).port:R.instance)).postMessage({a:"(x)"})}`
	fixed := CleanJSResponse(broken, DefaultBaseDomain, DefaultWebVPNPort)
	if strings.Contains(fixed, "proxyTargetWindow(if(") {
		t.Fatalf("failed to repair proxyTargetWindow(if(...)): %s", fixed)
	}
	wantSub := `function(U,F){if(!!R.instance)(R.instance instanceof SharedWorker?proxyLoc(R.instance).port:R.instance).postMessage({a:"(x)"})}`
	if !strings.Contains(fixed, wantSub) || !strings.Contains(fixed, "__stuWebvpnShim") {
		t.Fatalf("unexpected fixed JS: %s", fixed)
	}

	plain := `console.log("hello");`
	if CleanJSResponse(plain, DefaultBaseDomain, DefaultWebVPNPort) != plain {
		t.Fatalf("plain JS should stay untouched")
	}

	// Bilibili 直播 Brotli 字典字符串被深信服注入 <!DOCTYPE html><html> 与 proxyLoc(...) 破坏的修复
	biliBroken := `var d="prefix\n<!DOCTYPE html><html>conform assumes<!DOCTYPE html><html>\nlanguage=\"proxyLoc(javascriptwindow.location).href";`
	biliWant := `var d="prefix\n<html>conform assumes<html>\nlanguage=\"javascriptwindow.location.href";`
	if gotBili := CleanJSResponse(biliBroken, DefaultBaseDomain, DefaultWebVPNPort); gotBili != biliWant {
		t.Fatalf("failed to repair Brotli dictionary string corruption:\ngot:  %s\nwant: %s", gotBili, biliWant)
	}

	// 字符串开头正当的 HTML 模板与正则内引号、模板插值调用不得误伤
	tmplSafe := "var r=/[\"']/; var h='<!DOCTYPE html><html><body></body></html>'; var u=`prefix_${proxyLoc(location).href}`;"
	fixedTmpl := CleanJSResponse(tmplSafe, DefaultBaseDomain, DefaultWebVPNPort)
	if !strings.Contains(fixedTmpl, "var h='<!DOCTYPE html><html><body></body></html>'") || !strings.Contains(fixedTmpl, "proxyLoc(location).href") {
		t.Fatalf("CleanJSResponse unexpectedly altered safe template/regex: %s", fixedTmpl)
	}
}

func TestCookiesAndLoginRedirect(t *testing.T) {
	got := InjectTWFIDCookie([]string{"buvid3=aaa", "SESSDATA=bbb", "DedeUserID=123"}, "0123456789abcdef")
	want := "buvid3=aaa; SESSDATA=bbb; DedeUserID=123; TWFID=0123456789abcdef"
	if got != want {
		t.Errorf("InjectTWFIDCookie = %q, want %q", got, want)
	}

	got2 := InjectTWFIDCookie([]string{"TWFID=old; foo=bar"}, "TWFID=newval")
	if got2 != "foo=bar; TWFID=newval" {
		t.Errorf("InjectTWFIDCookie replace = %q", got2)
	}

	sc1 := RewriteSetCookieHeader("buvid3_-_bilibili.com=abc123; path=/; domain=webvpn.stu.edu.cn", DefaultBaseDomain)
	if sc1 != "buvid3=abc123; path=/; domain=bilibili.com" {
		t.Errorf("RewriteSetCookieHeader domain = %q", sc1)
	}
	sc2 := RewriteSetCookieHeader("c_host=123; domain=webvpn.stu.edu.cn; Path=/", DefaultBaseDomain)
	if sc2 != "c_host=123; Path=/" {
		t.Errorf("RewriteSetCookieHeader host-only = %q", sc2)
	}

	if !IsWebVPNLoginRedirect(302, "https://webvpn.stu.edu.cn:443?redirect_uri=http%3A%2F%2Fwww-stu-edu-cn-s.webvpn.stu.edu.cn%3A8118%2F", "Sangine", DefaultBaseDomain) {
		t.Errorf("expected login redirect to be detected")
	}
	if IsWebVPNLoginRedirect(302, "https://www.stu.edu.cn/login", "nginx", DefaultBaseDomain) {
		t.Errorf("normal redirect should not trigger login redirect")
	}
}
