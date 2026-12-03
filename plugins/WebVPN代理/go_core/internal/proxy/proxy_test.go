package proxy

import (
	"bufio"
	"crypto/tls"
	"crypto/x509"
	"fmt"
	"io"
	"net"
	"net/http"
	"net/http/httptest"
	"net/url"
	"strings"
	"sync/atomic"
	"testing"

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
