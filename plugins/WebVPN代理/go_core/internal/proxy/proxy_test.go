package proxy

import (
	"bufio"
	"context"
	"crypto/tls"
	"crypto/x509"
	"encoding/binary"
	"fmt"
	"io"
	"net"
	"net/http"
	"net/http/httptest"
	"net/url"
	"strings"
	"sync/atomic"
	"testing"
	"time"

	"stu-webvpn4all/internal/auth"
	"stu-webvpn4all/internal/ca"
	"stu-webvpn4all/internal/config"
	"stu-webvpn4all/internal/traffic"
)

func TestProxyHTTPSMITMAndDirectBypass(t *testing.T) {
	// 1. 模拟学校深信服 WebVPN :8118 网关
	mockWebVPN := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if !strings.Contains(r.Header.Get("Cookie"), "TWFID=test_twfid_123456") {
			w.Header().Set("Server", "Sangine")
			w.Header().Set("Location", "https://webvpn.stu.edu.cn:443?redirect_uri=x")
			w.WriteHeader(http.StatusFound)
			return
		}
		// 校验客户端多条 Cookie 用 "; " 拼接且未丢失
		if !strings.Contains(r.Header.Get("Cookie"), "buvid3=111") || !strings.Contains(r.Header.Get("Cookie"), "DedeUserID=222") {
			http.Error(w, "missing client cookies: "+r.Header.Get("Cookie"), http.StatusBadRequest)
			return
		}
		if !strings.HasPrefix(r.Host, "www-stu-edu-cn-s.") {
			http.Error(w, "unexpected Host: "+r.Host, http.StatusBadRequest)
			return
		}
		w.Header().Set("Content-Type", "text/html; charset=utf-8")
		w.Header().Add("Set-Cookie", "SESSDATA_-_stu.edu.cn=ok; domain=127.0.0.1; Path=/")
		w.Header().Set("Location", "http://oa-stu-edu-cn-s.127.0.0.1/home")
		_, _ = io.WriteString(w, `<html><script src=/sf-webproxy/api/vpn-config></script><script>proxyTargetWindow(if(a)(b)).postMessage(1)</script><a href="http://oa-stu-edu-cn-s.127.0.0.1/x">OA</a></html>`)
	}))
	defer mockWebVPN.Close()

	mockURL, _ := url.Parse(mockWebVPN.URL)
	var mockPort int
	_, _ = fmt.Sscanf(mockURL.Port(), "%d", &mockPort)

	tmpDir := t.TempDir()
	store := config.NewStore(tmpDir)
	_, _ = store.SetTWFID("test_twfid_123456")
	_ = store.Update(func(c *config.Config) {
		c.Mode = config.ModeAll
		c.BaseDomain = "127.0.0.1"
		c.WebVPNPort = mockPort
		c.ProxyPort = 0
		c.KeepaliveInterval = 0
		c.AutoLoginPopup = false
	})

	caMgr, err := ca.NewManager(tmpDir)
	if err != nil {
		t.Fatalf("ca.NewManager failed: %v", err)
	}
	tracker := traffic.NewTracker()
	authMgr := auth.NewManager(store, nil)
	srv := NewServer(store, caMgr, authMgr, tracker)
	if err := srv.Start(); err != nil {
		t.Fatalf("srv.Start failed: %v", err)
	}
	defer srv.Stop()

	pool := x509.NewCertPool()
	pool.AppendCertsFromPEM(caMgr.RootPEM())
	proxyURL, _ := url.Parse("http://" + srv.ListenAddr())
	client := &http.Client{
		Transport: &http.Transport{
			Proxy:           http.ProxyURL(proxyURL),
			TLSClientConfig: &tls.Config{RootCAs: pool},
		},
		CheckRedirect: func(*http.Request, []*http.Request) error { return http.ErrUseLastResponse },
	}

	req, _ := http.NewRequest(http.MethodGet, "https://www.stu.edu.cn/", nil)
	req.Header.Add("Cookie", "buvid3=111")
	req.Header.Add("Cookie", "DedeUserID=222")
	resp, err := client.Do(req)
	if err != nil {
		t.Fatalf("HTTPS via MITM proxy failed: %v", err)
	}
	defer resp.Body.Close()
	bodyBytes, _ := io.ReadAll(resp.Body)
	body := string(bodyBytes)

	if resp.StatusCode != http.StatusOK {
		t.Fatalf("status=%d body=%s", resp.StatusCode, body)
	}
	if strings.Contains(body, "/sf-webproxy/") || strings.Contains(body, "proxyTargetWindow(if(") {
		t.Fatalf("HTML/JS not cleaned properly: %s", body)
	}
	if !strings.Contains(body, "__stuWebvpnShim") || !strings.Contains(body, `href="https://oa.stu.edu.cn/x"`) {
		t.Fatalf("missing shim or restored link: %s", body)
	}
	if got := resp.Header.Get("Set-Cookie"); !strings.HasPrefix(got, "SESSDATA=ok;") || !strings.Contains(got, "domain=stu.edu.cn") {
		t.Fatalf("Set-Cookie not restored: %q", got)
	}
	if loc := resp.Header.Get("Location"); loc != "https://oa.stu.edu.cn/home" {
		t.Fatalf("Location not restored: %q", loc)
	}

	// 2. 切换为 direct 模式，验证直连 HTTP 保留 Cookie 且不走 WebVPN
	directTarget := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		_, _ = io.WriteString(w, "DIRECT_OK:"+r.Header.Get("Cookie"))
	}))
	defer directTarget.Close()

	_ = store.Update(func(c *config.Config) { c.Mode = config.ModeDirect })
	req2, _ := http.NewRequest(http.MethodGet, directTarget.URL+"/ping", nil)
	req2.Header.Set("Cookie", "sid=abc")
	resp2, err := client.Do(req2)
	if err != nil {
		t.Fatalf("direct HTTP failed: %v", err)
	}
	defer resp2.Body.Close()
	b2, _ := io.ReadAll(resp2.Body)
	if string(b2) != "DIRECT_OK:sid=abc" {
		t.Fatalf("direct response mismatch: %q", string(b2))
	}
}

func TestProxyClashUpstreamAndWebSocket(t *testing.T) {
	// 1. 模拟 WebVPN 网关（支持普通 HTTP 与 WebSocket 101 回显）
	mockWebVPN := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if strings.EqualFold(r.Header.Get("Upgrade"), "websocket") {
			if !strings.HasPrefix(r.Host, "echo-websocket-org-s.") {
				http.Error(w, "bad ws host: "+r.Host, http.StatusBadRequest)
				return
			}
			hj, ok := w.(http.Hijacker)
			if !ok {
				http.Error(w, "no hijack", http.StatusInternalServerError)
				return
			}
			conn, rw, err := hj.Hijack()
			if err != nil {
				return
			}
			defer conn.Close()
			_, _ = conn.Write([]byte("HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\nConnection: Upgrade\r\nSec-WebSocket-Accept: fake\r\n\r\n"))
			line, _ := rw.ReadString('\n')
			_, _ = conn.Write([]byte("ECHO:" + line))
			return
		}
		_, _ = io.WriteString(w, "VIA_CLASH_OK:"+r.Host)
	}))
	defer mockWebVPN.Close()
	mockURL, _ := url.Parse(mockWebVPN.URL)
	var mockPort int
	_, _ = fmt.Sscanf(mockURL.Port(), "%d", &mockPort)

	// 2. 模拟上游 Clash HTTP CONNECT 代理
	var connectHits atomic.Int32
	mockClash := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Method != http.MethodConnect {
			http.Error(w, "expected CONNECT", http.StatusMethodNotAllowed)
			return
		}
		connectHits.Add(1)
		up, err := net.Dial("tcp", r.Host)
		if err != nil {
			http.Error(w, err.Error(), http.StatusBadGateway)
			return
		}
		hj, _ := w.(http.Hijacker)
		c, rw, err := hj.Hijack()
		if err != nil {
			up.Close()
			return
		}
		_, _ = c.Write([]byte("HTTP/1.1 200 Connection Established\r\n\r\n"))
		go func() {
			_, _ = io.Copy(up, wrapBufferedConn(c, rw.Reader))
			closeWrite(up)
		}()
		go func() {
			_, _ = io.Copy(c, up)
			closeWrite(c)
		}()
	}))
	defer mockClash.Close()

	tmpDir := t.TempDir()
	store := config.NewStore(tmpDir)
	_, _ = store.SetTWFID("test_twfid_clash")
	_ = store.Update(func(c *config.Config) {
		c.Mode = config.ModeAll
		c.UseUpstreamProxy = true
		c.UpstreamProxy = mockClash.URL
		c.BaseDomain = "127.0.0.1"
		c.WebVPNPort = mockPort
		c.ProxyPort = 0
		c.KeepaliveInterval = 0
		c.AutoLoginPopup = false
	})

	caMgr, err := ca.NewManager(tmpDir)
	if err != nil {
		t.Fatalf("ca.NewManager failed: %v", err)
	}
	srv := NewServer(store, caMgr, auth.NewManager(store, nil), traffic.NewTracker())
	if err := srv.Start(); err != nil {
		t.Fatalf("srv.Start failed: %v", err)
	}
	defer srv.Stop()

	pool := x509.NewCertPool()
	pool.AppendCertsFromPEM(caMgr.RootPEM())
	proxyURL, _ := url.Parse("http://" + srv.ListenAddr())
	client := &http.Client{
		Transport: &http.Transport{
			Proxy:           http.ProxyURL(proxyURL),
			TLSClientConfig: &tls.Config{RootCAs: pool},
		},
	}

	resp, err := client.Get("https://www.bilibili.com/")
	if err != nil {
		t.Fatalf("clash mode HTTPS failed: %v", err)
	}
	b, _ := io.ReadAll(resp.Body)
	resp.Body.Close()
	if !strings.HasPrefix(string(b), "VIA_CLASH_OK:www-bilibili-com-s.") {
		t.Fatalf("unexpected clash response: %q", string(b))
	}
	if connectHits.Load() < 1 {
		t.Fatalf("expected upstream Clash CONNECT to be used, hits=%d", connectHits.Load())
	}

	// 3. 验证 wss:// WebSocket 101 隧道（走 MITM + 上游 Clash CONNECT）
	rawConn, err := net.Dial("tcp", srv.ListenAddr())
	if err != nil {
		t.Fatalf("dial proxy failed: %v", err)
	}
	defer rawConn.Close()
	_, _ = rawConn.Write([]byte("CONNECT echo.websocket.org:443 HTTP/1.1\r\nHost: echo.websocket.org:443\r\n\r\n"))
	br := bufio.NewReader(rawConn)
	line, err := br.ReadString('\n')
	if err != nil || !strings.Contains(line, "200") {
		t.Fatalf("CONNECT ws failed: %q %v", line, err)
	}
	for {
		l, _ := br.ReadString('\n')
		if l == "\r\n" || l == "\n" {
			break
		}
	}
	tlsConn := tls.Client(wrapBufferedConn(rawConn, br), &tls.Config{
		ServerName: "echo.websocket.org",
		RootCAs:    pool,
		NextProtos: []string{"http/1.1"},
	})
	if err := tlsConn.Handshake(); err != nil {
		t.Fatalf("wss TLS handshake failed: %v", err)
	}
	_, _ = tlsConn.Write([]byte("GET / HTTP/1.1\r\nHost: echo.websocket.org\r\nUpgrade: websocket\r\nConnection: Upgrade\r\nSec-WebSocket-Key: dGhlIHNhbXBsZSBub25jZQ==\r\nSec-WebSocket-Version: 13\r\n\r\n"))
	wsReader := bufio.NewReader(tlsConn)
	wsStatus, err := wsReader.ReadString('\n')
	if err != nil || !strings.Contains(wsStatus, "101") {
		t.Fatalf("expected 101 Switching Protocols, got %q (%v)", wsStatus, err)
	}
	for {
		l, _ := wsReader.ReadString('\n')
		if l == "\r\n" || l == "\n" {
			break
		}
	}
	_, _ = tlsConn.Write([]byte("hello-ws\n"))
	echoed, err := wsReader.ReadString('\n')
	if err != nil || echoed != "ECHO:hello-ws\n" {
		t.Fatalf("unexpected ws echo: %q (%v)", echoed, err)
	}
}

func TestProxyNonTLSSniffAndTLSAutoBypass(t *testing.T) {
	// 1. 模拟一个非 TLS 的自定义远程桌面 TCP 服务端（回显收到的二进制/文本数据）
	echoLn, err := net.Listen("tcp", "127.0.0.1:0")
	if err != nil {
		t.Fatalf("listen echo: %v", err)
	}
	defer echoLn.Close()
	go func() {
		for {
			c, err := echoLn.Accept()
			if err != nil {
				return
			}
			go func(conn net.Conn) {
				defer conn.Close()
				buf := make([]byte, 64)
				n, _ := conn.Read(buf)
				if n > 0 {
					_, _ = conn.Write(append([]byte("RAW:"), buf[:n]...))
				}
			}(c)
		}
	}()
	echoPort := echoLn.Addr().(*net.TCPAddr).Port

	tmpDir := t.TempDir()
	store := config.NewStore(tmpDir)
	_, _ = store.SetTWFID("test_twfid_sniff")
	_ = store.Update(func(c *config.Config) {
		c.Mode = config.ModeAll
		c.ProxyPort = 0
		c.KeepaliveInterval = 0
		c.AutoLoginPopup = false
	})
	caMgr, _ := ca.NewManager(tmpDir)
	srv := NewServer(store, caMgr, auth.NewManager(store, nil), traffic.NewTracker())
	if err := srv.Start(); err != nil {
		t.Fatalf("srv.Start: %v", err)
	}
	defer srv.Stop()

	// 1) 首次 TLS1.3 报 bad record MAC 时，优先自动降级为 TLS1.2 继续走 WebVPN（不绕过）
	obs13 := &tlsHandshakeObserver{
		srv:             srv,
		origHost:        "relay.example.com",
		origPort:        443,
		getHelloSummary: func() (string, string, bool) { return "api.example.com", "Srv:TLS1.3", false },
	}
	_, _ = obs13.Write([]byte("http: TLS handshake error from 127.0.0.1:52590: local error: tls: bad record MAC\n"))
	if !srv.isForceTLS12("relay.example.com") || !srv.isForceTLS12("api.example.com") {
		t.Fatalf("expected forceTLS12Hosts to include relay.example.com and api.example.com")
	}
	if _, ok := srv.isAutoBypassed("relay.example.com"); ok {
		t.Fatalf("expected NO bypass on initial TLS1.3 downgrade")
	}

	// 2) 降级 TLS1.2 后默认 AutoBypassTLSError=false 时，仍不静默切直连；开启后才切直连
	obs12 := &tlsHandshakeObserver{
		srv:             srv,
		origHost:        "relay.example.com",
		origPort:        443,
		getHelloSummary: func() (string, string, bool) { return "api.example.com", "Srv:TLS1.2", true },
	}
	_, _ = obs12.Write([]byte("http: TLS handshake error from 127.0.0.1:52591: local error: tls: bad record MAC\n"))
	if _, ok := srv.isAutoBypassed("relay.example.com"); ok {
		t.Fatalf("expected NO silent auto-bypass when AutoBypassTLSError=false")
	}

	_ = store.Update(func(c *config.Config) { c.AutoBypassTLSError = true })
	_, _ = obs12.Write([]byte("http: TLS handshake error from 127.0.0.1:52592: local error: tls: bad record MAC\n"))
	if reason, ok := srv.isAutoBypassed("relay.example.com"); !ok || !strings.Contains(reason, "bad record MAC") {
		t.Fatalf("expected relay.example.com to be auto-bypassed when opted-in, got ok=%v reason=%q", ok, reason)
	}
	if list := srv.ListAutoBypassHosts(); len(list) != 2 {
		t.Fatalf("unexpected ListAutoBypassHosts: %+v", list)
	}

	// 校验非 TLS 首包嗅探（使用 127.0.0.1 非回环场景不可行因为 127.0.0.1 本身在 IsAlwaysBypass；
	// 直接验证 passthroughRawTCP + wrapBufferedConn 不丢首包）
	c1, err := net.Dial("tcp", srv.ListenAddr())
	if err != nil {
		t.Fatalf("dial proxy: %v", err)
	}
	defer c1.Close()
	_, _ = fmt.Fprintf(c1, "CONNECT 127.0.0.1:%d HTTP/1.1\r\nHost: 127.0.0.1:%d\r\n\r\n", echoPort, echoPort)
	br := bufio.NewReader(c1)
	st, _ := br.ReadString('\n')
	if !strings.Contains(st, "200") {
		t.Fatalf("CONNECT failed: %q", st)
	}
	for {
		l, _ := br.ReadString('\n')
		if l == "\r\n" || l == "\n" {
			break
		}
	}
	_, _ = c1.Write([]byte("UU_PROTO_PING"))
	respBuf := make([]byte, 64)
	n, _ := br.Read(respBuf)
	if got := string(respBuf[:n]); got != "RAW:UU_PROTO_PING" {
		t.Fatalf("raw tcp passthrough mismatch: %q", got)
	}
}

func TestProxyDirectPassthroughBlockAndHandleTUNConn(t *testing.T) {
	mockWebVPN := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		_, _ = io.WriteString(w, "TUN_WEBVPN_OK:"+r.Host)
	}))
	defer mockWebVPN.Close()
	mockURL, _ := url.Parse(mockWebVPN.URL)
	var mockPort int
	_, _ = fmt.Sscanf(mockURL.Port(), "%d", &mockPort)

	tmpDir := t.TempDir()
	store := config.NewStore(tmpDir)
	_, _ = store.SetTWFID("0123456789abcdef")
	_ = store.Update(func(c *config.Config) {
		c.Mode = config.ModeCampus
		c.DirectPassthrough = false
		c.BaseDomain = "127.0.0.1"
		c.WebVPNPort = mockPort
		c.ProxyPort = 0
		c.KeepaliveInterval = 0
		c.AutoLoginPopup = false
	})
	caMgr, _ := ca.NewManager(tmpDir)
	srv := NewServer(store, caMgr, auth.NewManager(store, nil), traffic.NewTracker())
	if err := srv.Start(); err != nil {
		t.Fatalf("srv.Start: %v", err)
	}
	defer srv.Stop()

	// 1. campus 模式 + DirectPassthrough=false：外部站点 CONNECT 应返回 403 阻断
	conn, err := net.Dial("tcp", srv.ListenAddr())
	if err != nil {
		t.Fatalf("dial proxy: %v", err)
	}
	_, _ = conn.Write([]byte("CONNECT www.baidu.com:443 HTTP/1.1\r\nHost: www.baidu.com:443\r\n\r\n"))
	br := bufio.NewReader(conn)
	statusLine, _ := br.ReadString('\n')
	conn.Close()
	if !strings.Contains(statusLine, "403") {
		t.Fatalf("expected 403 Forbidden when DirectPassthrough=false, got %q", statusLine)
	}
	if srv.Stats().Blocked < 1 {
		t.Fatalf("expected Blocked count >= 1")
	}

	// 2. 验证 HandleTUNConn 能通过 net.Pipe() 接管明文 HTTP 并走 WebVPN 转发
	clientPipe, serverPipe := net.Pipe()
	go srv.HandleTUNConn(serverPipe, "oa.stu.edu.cn", 80, false, true)
	_, _ = clientPipe.Write([]byte("GET /hello HTTP/1.1\r\nHost: oa.stu.edu.cn\r\nConnection: close\r\n\r\n"))
	tunBytes, _ := io.ReadAll(clientPipe)
	clientPipe.Close()
	if got := string(tunBytes); !strings.Contains(got, "TUN_WEBVPN_OK:oa-stu-edu-cn.") {
		t.Fatalf("HandleTUNConn HTTP mismatch: %q", got)
	}
}

func TestTLSEOFTrackingAndAutoBypassFromTUN(t *testing.T) {
	tmpDir := t.TempDir()
	store := config.NewStore(tmpDir)
	_ = store.Update(func(c *config.Config) {
		c.Mode = config.ModeAll
		c.AutoBypassTLSError = false
		c.KeepaliveInterval = 0
		c.AutoLoginPopup = false
	})
	caMgr, _ := ca.NewManager(tmpDir)
	srv := NewServer(store, caMgr, auth.NewManager(store, nil), traffic.NewTracker())

	obs := &tlsHandshakeObserver{
		srv:             srv,
		origHost:        "www.workbuddy.cn",
		origPort:        443,
		getHelloSummary: func() (string, string, bool) { return "www.workbuddy.cn", "Srv:TLS1.3 ALPN:[]", false },
	}
	_, _ = obs.Write([]byte("http: TLS handshake error from 198.19.254.1:5119: EOF\n"))
	failed := srv.ListTLSFailedHosts()
	if len(failed) != 1 || failed[0].Host != "www.workbuddy.cn" || failed[0].Count != 1 {
		t.Fatalf("expected www.workbuddy.cn in ListTLSFailedHosts, got %+v", failed)
	}
	if _, ok := srv.isAutoBypassed("www.workbuddy.cn"); ok {
		t.Fatalf("expected NO auto-bypass when AutoBypassTLSError=false")
	}

	// 开启 AutoBypassTLSError 后，再次 EOF 触发自动直连（测试环境 CA 未安装到系统时仅验证列表追踪，若已安装则直接切直连）
	_ = store.Update(func(c *config.Config) { c.AutoBypassTLSError = true })
	_, _ = obs.Write([]byte("http: TLS handshake error from 198.19.254.1:5121: EOF\n"))
	failed = srv.ListTLSFailedHosts()
	if len(failed) != 1 || failed[0].Count != 2 {
		t.Fatalf("expected failure count=2, got %+v", failed)
	}
	srv.RemoveTLSFailedHost("www.workbuddy.cn")
	if len(srv.ListTLSFailedHosts()) != 0 {
		t.Fatalf("expected ListTLSFailedHosts to be empty after RemoveTLSFailedHost")
	}
}

func TestLoopbackBridgeLifecycle(t *testing.T) {
	tmpDir := t.TempDir()
	store := config.NewStore(tmpDir)
	_ = store.Update(func(c *config.Config) {
		c.ProxyPort = 0
		c.AllowLAN = false
		c.ProxyEnabled = false
	})
	caMgr, _ := ca.NewManager(tmpDir)
	srv := NewServer(store, caMgr, auth.NewManager(store, nil), traffic.NewTracker())

	if err := srv.StartLoopbackBridge(); err != nil {
		t.Fatalf("StartLoopbackBridge failed: %v", err)
	}
	if !srv.IsRunning() || !srv.IsBridgeActive() {
		t.Fatalf("expected running=true and bridgeActive=true")
	}

	// 手动开启完整代理模式后，bridgeActive 应清除，StopLoopbackBridge 不应误关完整代理
	if err := srv.Start(); err != nil {
		t.Fatalf("Start failed: %v", err)
	}
	if !srv.IsRunning() || srv.IsBridgeActive() {
		t.Fatalf("expected full proxy mode with bridgeActive=false")
	}
	srv.StopLoopbackBridge()
	if !srv.IsRunning() {
		t.Fatalf("StopLoopbackBridge should not stop full proxy mode")
	}
	srv.Stop()

	// 仅接力模式时，StopLoopbackBridge 应关闭监听
	if err := srv.StartLoopbackBridge(); err != nil {
		t.Fatalf("StartLoopbackBridge 2 failed: %v", err)
	}
	srv.StopLoopbackBridge()
	if srv.IsRunning() || srv.IsBridgeActive() {
		t.Fatalf("expected bridge stopped after StopLoopbackBridge")
	}
}

func TestProxyClashPlainHTTPInConnect(t *testing.T) {
	// 模拟学校 WebVPN :8118 接收 Clash 通过 CONNECT cp.cloudflare.com:80 隧道发来的明文 HTTP 测速请求
	mockWebVPN := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Method != http.MethodHead || !strings.HasPrefix(r.Host, "cp-cloudflare-com.") {
			http.Error(w, fmt.Sprintf("unexpected %s host=%s", r.Method, r.Host), http.StatusBadRequest)
			return
		}
		w.WriteHeader(http.StatusNoContent)
	}))
	defer mockWebVPN.Close()
	mockURL, _ := url.Parse(mockWebVPN.URL)
	var mockPort int
	_, _ = fmt.Sscanf(mockURL.Port(), "%d", &mockPort)

	tmpDir := t.TempDir()
	store := config.NewStore(tmpDir)
	_, _ = store.SetTWFID("0123456789abcdef")
	_ = store.Update(func(c *config.Config) {
		c.Mode = config.ModeClash
		c.BaseDomain = "127.0.0.1"
		c.WebVPNPort = mockPort
		c.ProxyPort = 0
		c.KeepaliveInterval = 0
		c.AutoLoginPopup = false
	})
	caMgr, _ := ca.NewManager(tmpDir)
	srv := NewServer(store, caMgr, auth.NewManager(store, nil), traffic.NewTracker())
	if err := srv.Start(); err != nil {
		t.Fatalf("srv.Start: %v", err)
	}
	defer srv.Stop()

	conn, err := net.Dial("tcp", srv.ListenAddr())
	if err != nil {
		t.Fatalf("dial proxy: %v", err)
	}
	defer conn.Close()
	_, _ = conn.Write([]byte("CONNECT cp.cloudflare.com:80 HTTP/1.1\r\nHost: cp.cloudflare.com:80\r\n\r\n"))
	br := bufio.NewReader(conn)
	st, _ := br.ReadString('\n')
	if !strings.Contains(st, "200") {
		t.Fatalf("CONNECT failed: %q", st)
	}
	for {
		l, _ := br.ReadString('\n')
		if l == "\r\n" || l == "\n" {
			break
		}
	}
	// 在 CONNECT 隧道里发送纯明文 HTTP HEAD 测速（首字节 0x48 = 'H'）
	_, _ = conn.Write([]byte("HEAD /generate_204 HTTP/1.1\r\nHost: cp.cloudflare.com\r\nConnection: close\r\n\r\n"))
	respLine, err := br.ReadString('\n')
	if err != nil || !strings.Contains(respLine, "204") {
		t.Fatalf("expected 204 No Content for Clash ping, got %q (err=%v)", respLine, err)
	}
}

func TestProxyConnectPeekTimeoutPassthrough(t *testing.T) {
	// 模拟服务端先发欢迎帧的 TCP 游戏/自定义协议服务（客户端连接后不先发首包）
	ln, err := net.Listen("tcp", "127.0.0.1:0")
	if err != nil {
		t.Fatalf("listen: %v", err)
	}
	defer ln.Close()

	srvGot := make(chan string, 1)
	go func() {
		c, err := ln.Accept()
		if err != nil {
			return
		}
		defer c.Close()
		_, _ = c.Write([]byte("SERVER_BANNER\n"))
		br := bufio.NewReader(c)
		line, _ := br.ReadString('\n')
		srvGot <- strings.TrimSpace(line)
	}()

	tmpDir := t.TempDir()
	store := config.NewStore(tmpDir)
	_ = store.Update(func(c *config.Config) {
		c.Mode = config.ModeAll
		c.DirectPassthrough = true
		c.ProxyPort = 0
		c.KeepaliveInterval = 0
		c.AutoLoginPopup = false
	})
	caMgr, _ := ca.NewManager(tmpDir)
	srv := NewServer(store, caMgr, auth.NewManager(store, nil), traffic.NewTracker())
	if err := srv.Start(); err != nil {
		t.Fatalf("srv.Start: %v", err)
	}
	defer srv.Stop()

	conn, err := net.Dial("tcp", srv.ListenAddr())
	if err != nil {
		t.Fatalf("dial proxy: %v", err)
	}
	defer conn.Close()
	_ = conn.SetDeadline(time.Now().Add(4 * time.Second))

	targetAddr := ln.Addr().String()
	_, _ = fmt.Fprintf(conn, "CONNECT %s HTTP/1.1\r\nHost: %s\r\n\r\n", targetAddr, targetAddr)
	br := bufio.NewReader(conn)
	st, _ := br.ReadString('\n')
	if !strings.Contains(st, "200") {
		t.Fatalf("CONNECT failed: %q", st)
	}
	for {
		l, _ := br.ReadString('\n')
		if l == "\r\n" || l == "\n" {
			break
		}
	}

	// 不发送任何客户端数据，等待代理在短嗅探超时后回落直连并透传服务端欢迎帧
	banner, err := br.ReadString('\n')
	if err != nil || strings.TrimSpace(banner) != "SERVER_BANNER" {
		t.Fatalf("expected SERVER_BANNER via passthrough, got %q (err=%v)", banner, err)
	}
	_, _ = conn.Write([]byte("CLIENT_ACK\n"))
	if got := <-srvGot; got != "CLIENT_ACK" {
		t.Fatalf("expected CLIENT_ACK at upstream, got %q", got)
	}
}

func TestProxyTLSStateClosedRecordsFailure(t *testing.T) {
	tmpDir := t.TempDir()
	store := config.NewStore(tmpDir)
	_ = store.Update(func(c *config.Config) {
		c.Mode = config.ModeAll
		c.AutoBypassTLSError = false
		c.ProxyPort = 0
		c.KeepaliveInterval = 0
		c.AutoLoginPopup = false
	})
	caMgr, _ := ca.NewManager(tmpDir)
	srv := NewServer(store, caMgr, auth.NewManager(store, nil), traffic.NewTracker())
	if err := srv.Start(); err != nil {
		t.Fatalf("srv.Start: %v", err)
	}
	defer srv.Stop()

	pool := x509.NewCertPool()
	pool.AppendCertsFromPEM(caMgr.RootPEM())

	for i := 0; i < 2; i++ {
		c, err := net.Dial("tcp", srv.ListenAddr())
		if err != nil {
			t.Fatalf("dial proxy: %v", err)
		}
		_, _ = c.Write([]byte("CONNECT game-sdk.example.com:443 HTTP/1.1\r\nHost: game-sdk.example.com:443\r\n\r\n"))
		br := bufio.NewReader(c)
		for {
			l, err := br.ReadString('\n')
			if err != nil || l == "\r\n" || l == "\n" {
				break
			}
		}
		tc := tls.Client(c, &tls.Config{
			ServerName: "game-sdk.example.com",
			RootCAs:    pool,
		})
		if err := tc.Handshake(); err != nil {
			t.Fatalf("handshake failed: %v", err)
		}
		// TLS 握手成功后立即关闭，模拟客户端仅 TLS 不发 HTTP 或应用层拒连
		_ = tc.Close()
	}

	deadline := time.Now().Add(2 * time.Second)
	for time.Now().Before(deadline) {
		failed := srv.ListTLSFailedHosts()
		if len(failed) == 1 && failed[0].Host == "game-sdk.example.com" && failed[0].Count >= 2 {
			return
		}
		time.Sleep(25 * time.Millisecond)
	}
	t.Fatalf("expected game-sdk.example.com recorded >= 2 times in ListTLSFailedHosts, got %+v", srv.ListTLSFailedHosts())
}

func TestProxySOCKS5TCPAndUDPAssociate(t *testing.T) {
	// 1. 模拟学校 WebVPN :8118 处理 SOCKS5 TCP CONNECT 内发来的明文 HTTP (Clash 测速)
	mockWebVPN := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Method == http.MethodHead && strings.HasPrefix(r.Host, "cp-cloudflare-com.") {
			w.WriteHeader(http.StatusNoContent)
			return
		}
		http.Error(w, "unexpected request: "+r.Host, http.StatusBadRequest)
	}))
	defer mockWebVPN.Close()
	mockURL, _ := url.Parse(mockWebVPN.URL)
	var mockPort int
	_, _ = fmt.Sscanf(mockURL.Port(), "%d", &mockPort)

	tmpDir := t.TempDir()
	store := config.NewStore(tmpDir)
	_, _ = store.SetTWFID("test_twfid_socks5")
	_ = store.Update(func(c *config.Config) {
		c.Mode = config.ModeAll
		c.BaseDomain = "127.0.0.1"
		c.WebVPNPort = mockPort
		c.ProxyPort = 0
		c.DirectPassthrough = true
		c.KeepaliveInterval = 0
		c.AutoLoginPopup = false
	})
	caMgr, _ := ca.NewManager(tmpDir)
	srv := NewServer(store, caMgr, auth.NewManager(store, nil), traffic.NewTracker())
	if err := srv.Start(); err != nil {
		t.Fatalf("srv.Start: %v", err)
	}
	defer srv.Stop()

	// 2. 测试同一端口上的 SOCKS5 CONNECT (TCP 80 -> WebVPN)
	tcpConn, err := net.Dial("tcp", srv.ListenAddr())
	if err != nil {
		t.Fatalf("dial proxy: %v", err)
	}
	defer tcpConn.Close()
	_ = tcpConn.SetDeadline(time.Now().Add(4 * time.Second))

	// SOCKS5 greeting + NoAuth reply
	_, _ = tcpConn.Write([]byte{0x05, 0x01, 0x00})
	var greetResp [2]byte
	if _, err := io.ReadFull(tcpConn, greetResp[:]); err != nil || greetResp != [2]byte{0x05, 0x00} {
		t.Fatalf("bad socks5 greeting resp: %v %x", err, greetResp)
	}
	dom := "cp.cloudflare.com"
	req := append([]byte{0x05, 0x01, 0x00, 0x03, byte(len(dom))}, []byte(dom)...)
	req = append(req, 0x00, 80)
	_, _ = tcpConn.Write(req)
	var connRep [10]byte
	if _, err := io.ReadFull(tcpConn, connRep[:]); err != nil || connRep[1] != 0x00 {
		t.Fatalf("socks5 connect failed: %v %x", err, connRep)
	}
	_, _ = tcpConn.Write([]byte("HEAD /generate_204 HTTP/1.1\r\nHost: cp.cloudflare.com\r\nConnection: close\r\n\r\n"))
	line, err := bufio.NewReader(tcpConn).ReadString('\n')
	if err != nil || !strings.Contains(line, "204") {
		t.Fatalf("expected 204 over SOCKS5 TCP, got %q (err=%v)", line, err)
	}

	// 3. 测试同一端口上的 SOCKS5 UDP ASSOCIATE (游戏 UDP 直连透传)
	echoConn, err := net.ListenUDP("udp4", &net.UDPAddr{IP: net.IPv4(127, 0, 0, 1), Port: 0})
	if err != nil {
		t.Fatalf("listen echo udp: %v", err)
	}
	defer echoConn.Close()
	echoAddr := echoConn.LocalAddr().(*net.UDPAddr)
	go func() {
		b := make([]byte, 2048)
		for {
			n, from, rerr := echoConn.ReadFromUDP(b)
			if rerr != nil {
				return
			}
			_, _ = echoConn.WriteToUDP([]byte("ECHO:"+string(b[:n])), from)
		}
	}()

	ctrlConn, err := net.Dial("tcp", srv.ListenAddr())
	if err != nil {
		t.Fatalf("dial proxy for udp assoc: %v", err)
	}
	defer ctrlConn.Close()
	_ = ctrlConn.SetDeadline(time.Now().Add(4 * time.Second))
	_, _ = ctrlConn.Write([]byte{0x05, 0x01, 0x00})
	if _, err := io.ReadFull(ctrlConn, greetResp[:]); err != nil || greetResp != [2]byte{0x05, 0x00} {
		t.Fatalf("udp assoc greeting failed: %v", err)
	}
	_, _ = ctrlConn.Write([]byte{0x05, 0x03, 0x00, 0x01, 0, 0, 0, 0, 0, 0})
	var assocRep [10]byte
	if _, err := io.ReadFull(ctrlConn, assocRep[:]); err != nil || assocRep[1] != 0x00 {
		t.Fatalf("udp associate failed: %v %x", err, assocRep)
	}
	bndIP := net.IPv4(assocRep[4], assocRep[5], assocRep[6], assocRep[7])
	bndPort := int(binary.BigEndian.Uint16(assocRep[8:10]))

	clientUDP, err := net.DialUDP("udp4", nil, &net.UDPAddr{IP: bndIP, Port: bndPort})
	if err != nil {
		t.Fatalf("dial relay udp: %v", err)
	}
	defer clientUDP.Close()
	_ = clientUDP.SetDeadline(time.Now().Add(4 * time.Second))

	var pkt []byte
	pkt = append(pkt, 0x00, 0x00, 0x00, 0x01)
	pkt = append(pkt, echoAddr.IP.To4()...)
	var pbuf [2]byte
	binary.BigEndian.PutUint16(pbuf[:], uint16(echoAddr.Port))
	pkt = append(pkt, pbuf[:]...)
	pkt = append(pkt, []byte("GAME_UDP_PING")...)
	if _, err := clientUDP.Write(pkt); err != nil {
		t.Fatalf("write udp via socks5: %v", err)
	}

	rbuf := make([]byte, 2048)
	rn, err := clientUDP.Read(rbuf)
	if err != nil {
		t.Fatalf("read udp reply: %v", err)
	}
	host, port, hdrLen, ok := parseSOCKS5UDPPacket(rbuf[:rn])
	if !ok || host != "127.0.0.1" || port != echoAddr.Port {
		t.Fatalf("unexpected socks5 udp reply header: ok=%v host=%s port=%d", ok, host, port)
	}
	if got := string(rbuf[hdrLen:rn]); got != "ECHO:GAME_UDP_PING" {
		t.Fatalf("unexpected udp reply payload: %q", got)
	}
}

func TestProxyWebVPNGatewayFallbackReplay(t *testing.T) {
	// 1. 模拟学校 WebVPN 网关：超时挂起或返回 Sangine 502
	var webvpnHits atomic.Int32
	mockWebVPN := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		webvpnHits.Add(1)
		if strings.Contains(r.Host, "hang-game-example-com") {
			select {
			case <-time.After(2 * time.Second):
			case <-r.Context().Done():
			}
			return
		}
		w.Header().Set("Server", "Sangine")
		w.WriteHeader(http.StatusBadGateway)
		_, _ = io.WriteString(w, "502 Sangine")
	}))
	defer mockWebVPN.Close()
	mockURL, _ := url.Parse(mockWebVPN.URL)
	var mockPort int
	_, _ = fmt.Sscanf(mockURL.Port(), "%d", &mockPort)

	// 2. 模拟真实直连目标站（如游戏配置接口 POST JSON）
	directOrigin := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		body, _ := io.ReadAll(r.Body)
		w.WriteHeader(http.StatusOK)
		_, _ = fmt.Fprintf(w, "DIRECT_OK:%s:%s", r.Method, string(body))
	}))
	defer directOrigin.Close()
	directAddr := strings.TrimPrefix(directOrigin.URL, "http://")

	tmpDir := t.TempDir()
	store := config.NewStore(tmpDir)
	_, _ = store.SetTWFID("test_twfid_fallback")
	_ = store.Update(func(c *config.Config) {
		c.Mode = config.ModeAll
		c.BaseDomain = "127.0.0.1"
		c.WebVPNPort = mockPort
		c.DirectPassthrough = true
		c.AutoBypassTLSError = false // 验证非TLS的网关失败回退不依赖此开关
		c.ProxyPort = 0
		c.KeepaliveInterval = 0
		c.AutoLoginPopup = false
	})
	caMgr, _ := ca.NewManager(tmpDir)
	srv := NewServer(store, caMgr, auth.NewManager(store, nil), traffic.NewTracker())
	srv.webvpnFallbackTr.ResponseHeaderTimeout = 150 * time.Millisecond
	srv.SetDirectDialContext(func(ctx context.Context, network, addr string) (net.Conn, error) {
		if strings.HasPrefix(addr, "hang.game.example.com:") || strings.HasPrefix(addr, "bad502.game.example.com:") {
			return net.Dial(network, directAddr)
		}
		return net.Dial(network, addr)
	})
	if err := srv.Start(); err != nil {
		t.Fatalf("srv.Start: %v", err)
	}
	defer srv.Stop()

	proxyURL, _ := url.Parse("http://" + srv.ListenAddr())
	client := &http.Client{Transport: &http.Transport{Proxy: http.ProxyURL(proxyURL)}}

	// 用例 A：WebVPN 网关返回头超时 -> 首包即自动直连重放且带完整 POST JSON Body
	resp1, err := client.Post("http://hang.game.example.com/cbt/query", "application/json", strings.NewReader(`{"game":"yrzx2"}`))
	if err != nil {
		t.Fatalf("POST hang fallback failed: %v", err)
	}
	b1, _ := io.ReadAll(resp1.Body)
	resp1.Body.Close()
	if resp1.StatusCode != 200 || string(b1) != `DIRECT_OK:POST:{"game":"yrzx2"}` {
		t.Fatalf("unexpected fallback response 1: status=%d body=%q", resp1.StatusCode, string(b1))
	}

	// 同域名第二次请求应直接命中网关直连缓存，不再触发 WebVPN 超时等待
	hitsBefore := webvpnHits.Load()
	resp2, err := client.Post("http://hang.game.example.com/cbt/query", "application/json", strings.NewReader(`{"game":"yrzx2_2"}`))
	if err != nil {
		t.Fatalf("POST cached bypass failed: %v", err)
	}
	b2, _ := io.ReadAll(resp2.Body)
	resp2.Body.Close()
	if string(b2) != `DIRECT_OK:POST:{"game":"yrzx2_2"}` || webvpnHits.Load() != hitsBefore {
		t.Fatalf("expected cached bypass without hitting webvpn: body=%q hits=%d->%d", string(b2), hitsBefore, webvpnHits.Load())
	}

	// 用例 B：WebVPN 网关返回 Sangine 502 -> 同样自动切入直连并重放
	resp3, err := client.Post("http://bad502.game.example.com/kv", "application/json", strings.NewReader(`{"k":1}`))
	if err != nil {
		t.Fatalf("POST 502 fallback failed: %v", err)
	}
	b3, _ := io.ReadAll(resp3.Body)
	resp3.Body.Close()
	if resp3.StatusCode != 200 || string(b3) != `DIRECT_OK:POST:{"k":1}` {
		t.Fatalf("unexpected 502 fallback response: status=%d body=%q", resp3.StatusCode, string(b3))
	}
}
