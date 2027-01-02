package main

import (
	"flag"
	"fmt"
	"io"
	"log"
	"os"
	"os/signal"
	"path/filepath"
	"runtime"
	"runtime/debug"
	"strconv"
	"strings"
	"sync"
	"sync/atomic"
	"syscall"
	"time"

	"stu-webvpn4all/internal/auth"
	"stu-webvpn4all/internal/ca"
	"stu-webvpn4all/internal/config"
	"stu-webvpn4all/internal/control"
	"stu-webvpn4all/internal/logbuf"
	"stu-webvpn4all/internal/proxy"
	"stu-webvpn4all/internal/sso"
	"stu-webvpn4all/internal/tap"
	"stu-webvpn4all/internal/traffic"
	"stu-webvpn4all/internal/tun"
	"stu-webvpn4all/internal/winui"
)

var version = "dev"

func platformCapabilities() control.Capabilities {
	if runtime.GOOS == "windows" {
		return control.Capabilities{
			Tun:         runtime.GOARCH == "amd64",
			SystemProxy: true,
			WinHTTP:     true,
			CAInstall:   true,
		}
	}
	return control.Capabilities{}
}

type app struct {
	store      *config.Store
	caMgr      *ca.Manager
	tracker    *traffic.Tracker
	sysProxy   *winui.SysProxyManager
	authMgr    *auth.Manager
	ssoMgr     *sso.Manager
	tapMgr     *tap.Manager
	proxySrv   *proxy.Server
	tunMgr     *tun.Manager
	controlSrv *control.Server
	logHub     *logbuf.Hub

	dataDir         string
	parentPID       int
	controlToken    string
	authCallbackURL string
	standalone      bool
	caps            control.Capabilities
	allowLanFlag    bool
	panelPwdFlag    string

	winhttpManaged atomic.Bool
	elevating      atomic.Bool
	elevatingRun   atomic.Bool
	shutdownOnce   sync.Once
	doneCh         chan struct{}
}

func (a *app) applyMode(mode string) error {
	norm, ok := config.NormalizeRule(mode)
	if !ok {
		return fmt.Errorf("不支持的分流规则: %s", mode)
	}
	err := a.store.Update(func(c *config.Config) {
		c.Mode = norm
	})
	if a.tunMgr != nil {
		a.tunMgr.OnRuleChanged()
	}
	return err
}

func (a *app) syncClashBridge() {
	if a.proxySrv == nil || a.tunMgr == nil {
		return
	}
	cfg := a.store.Get()
	if cfg.ProxyEnabled {
		return
	}
	standby := a.tunMgr.Status().StandbyForClash
	if standby {
		if !a.proxySrv.IsRunning() {
			if err := a.proxySrv.StartLoopbackBridge(); err != nil {
				log.Printf("[Clash接力] 自动启动本地回环接力失败: %v", err)
				if a.logHub != nil {
					a.logHub.Add("TUN", "err", fmt.Sprintf("Clash TUN 避让时启动本地回环接力 (127.0.0.1:%d) 失败: %v", cfg.ProxyPort, err))
				}
			} else {
				log.Printf("[Clash接力] 已临时开启回环接力 (%s) 供 Clash TUN 分流", a.proxySrv.ListenAddr())
				if a.logHub != nil {
					a.logHub.Add("TUN", "ok", fmt.Sprintf("已自动开启 Clash 本地回环接力 (%s)，关闭代理模式下 Clash TUN 分流至 STU-WebVPN 仍可通行", a.proxySrv.ListenAddr()))
				}
			}
		}
		return
	}
	if a.proxySrv.IsBridgeActive() {
		a.proxySrv.StopLoopbackBridge()
		log.Printf("[Clash接力] 已关闭临时本地回环接力")
	}
}

func (a *app) setProxyEnabled(enable bool) error {
	if enable {
		if err := a.proxySrv.Start(); err != nil {
			return fmt.Errorf("代理端口启动失败: %w", err)
		}
		if err := a.store.Update(func(c *config.Config) {
			c.ProxyEnabled = true
		}); err != nil {
			return err
		}
		if a.logHub != nil {
			a.logHub.Add("SYS", "ok", fmt.Sprintf("代理模式已开启 (%s)", a.proxySrv.ListenAddr()))
		}
		return nil
	}

	if a.sysProxy.IsActive() {
		if err := a.sysProxy.Disable(); err != nil {
			log.Printf("[系统代理] 关闭代理模式时关闭系统代理失败: %v", err)
		}
	}
	cfg := a.store.Get()
	addr := fmt.Sprintf("127.0.0.1:%d", cfg.ProxyPort)
	if a.winhttpManaged.Load() || winui.IsWinHTTPProxyActive(addr) {
		if err := winui.ResetWinHTTPProxy(); err != nil {
			log.Printf("[WinHTTP] 关闭代理模式时还原 WinHTTP 失败: %v", err)
		} else {
			a.winhttpManaged.Store(false)
		}
	}
	a.proxySrv.Stop()
	err := a.store.Update(func(c *config.Config) {
		c.ProxyEnabled = false
		c.SystemProxy = false
	})
	if a.logHub != nil {
		a.logHub.Add("SYS", "info", "代理模式已关闭")
	}
	a.syncClashBridge()
	return err
}

func (a *app) buildRelaunchArgs(enableTun bool) []string {
	cfg := a.store.Get()
	args := []string{
		"--data-dir", a.dataDir,
		"--port", strconv.Itoa(cfg.ProxyPort),
		"--control-port", strconv.Itoa(cfg.ControlPort),
	}
	if a.parentPID > 0 {
		args = append(args, "--parent-pid", strconv.Itoa(a.parentPID))
	}
	if a.controlToken != "" {
		args = append(args, "--control-token", a.controlToken)
	}
	if a.authCallbackURL != "" {
		args = append(args, "--auth-callback-url", a.authCallbackURL)
	}
	if a.allowLanFlag || cfg.AllowLAN {
		args = append(args, "--allow-lan")
	}
	if a.panelPwdFlag != "" {
		args = append(args, "--panel-password", a.panelPwdFlag)
	}
	if enableTun {
		args = append(args, "--tun")
	}
	return args
}

func (a *app) setTunEnabled(enable bool) (bool, error) {
	if !enable {
		if a.tunMgr != nil {
			a.tunMgr.Stop()
		}
		err := a.store.Update(func(c *config.Config) {
			c.TunEnabled = false
		})
		a.syncClashBridge()
		return false, err
	}

	if !a.caps.Tun {
		return false, fmt.Errorf("当前平台暂不支持 TUN 模式，请使用 HTTP/HTTPS 或 SOCKS5 代理模式")
	}

	if winui.IsElevated() {
		if err := a.tunMgr.Start(); err != nil {
			_ = a.store.Update(func(c *config.Config) { c.TunEnabled = false })
			a.syncClashBridge()
			return false, err
		}
		err := a.store.Update(func(c *config.Config) {
			c.TunEnabled = true
		})
		a.syncClashBridge()
		return false, err
	}

	// 标准用户点击开启 TUN：标记提权中并先让 HTTP 响应返回，再由 performTunElevation 异步释放端口并拉起 UAC
	a.elevating.Store(true)
	return true, nil
}

func (a *app) performTunElevation() {
	if !a.elevatingRun.CompareAndSwap(false, true) {
		return
	}
	if err := a.store.Update(func(c *config.Config) {
		c.TunEnabled = true
	}); err != nil {
		log.Printf("[TUN] 保存提权配置失败: %v", err)
		a.elevatingRun.Store(false)
		a.elevating.Store(false)
		return
	}

	if a.controlSrv != nil {
		a.controlSrv.Stop()
	}
	if a.proxySrv != nil {
		a.proxySrv.Stop()
	}

	if err := winui.RelaunchElevated(!a.standalone, a.buildRelaunchArgs(true)...); err != nil {
		log.Printf("[TUN] 提权启动失败或已取消 UAC: %v", err)
		_ = a.store.Update(func(c *config.Config) {
			c.TunEnabled = false
		})
		// 恢复控制面板与代理监听
		if a.store.Get().ProxyEnabled && a.proxySrv != nil {
			_ = a.proxySrv.Start()
		}
		if a.controlSrv != nil {
			_ = a.controlSrv.Start()
		}
		a.elevatingRun.Store(false)
		a.elevating.Store(false)
		return
	}

	a.requestExit()
}

func (a *app) syncSystemProxyState() control.SysProxyState {
	cfg := a.store.Get()
	expected := fmt.Sprintf("127.0.0.1:%d", cfg.ProxyPort)
	st := a.sysProxy.Sync(expected)
	if st.LostOwnership {
		_ = a.store.Update(func(c *config.Config) {
			c.SystemProxy = false
		})
		desc := st.ExternalDesc
		if desc == "" {
			desc = "外部关闭"
		}
		log.Printf("[系统代理] 检测到系统代理已被其他软件或系统设置修改 (%s)，已自动显示为关闭状态", desc)
		if a.logHub != nil {
			a.logHub.Add("SYS", "warn", fmt.Sprintf("检测到 Windows 系统代理已被其他程序占用/修改 (%s)，系统代理开关已自动设为关闭", desc))
		}
	}
	return control.SysProxyState{
		Active:          st.Active,
		OccupiedByOther: st.OccupiedByOther,
		ExternalDesc:    st.ExternalDesc,
	}
}

func (a *app) setSystemProxy(enable bool) error {
	if !a.caps.SystemProxy {
		return fmt.Errorf("当前平台暂不支持自动设置系统代理，请在系统或应用中手动配置 HTTP/SOCKS5 代理")
	}
	cfg := a.store.Get()
	if enable {
		if !cfg.ProxyEnabled || !a.proxySrv.IsRunning() {
			return fmt.Errorf("请先开启「代理模式」，再设置代理为系统代理")
		}
		addr := fmt.Sprintf("127.0.0.1:%d", cfg.ProxyPort)
		if err := a.sysProxy.Enable(addr); err != nil {
			return err
		}
		if a.logHub != nil {
			a.logHub.Add("SYS", "ok", fmt.Sprintf("已设置 Windows 系统代理为 %s", addr))
		}
	} else {
		if err := a.sysProxy.Disable(); err != nil {
			return err
		}
		if a.logHub != nil {
			a.logHub.Add("SYS", "info", "已关闭并恢复 Windows 系统代理")
		}
	}
	return a.store.Update(func(c *config.Config) {
		c.SystemProxy = enable
	})
}

func (a *app) winhttpProxyActive() bool {
	cfg := a.store.Get()
	return winui.IsWinHTTPProxyActive(fmt.Sprintf("127.0.0.1:%d", cfg.ProxyPort))
}

func (a *app) setWinHTTPProxy(enable bool) error {
	if !a.caps.WinHTTP {
		return fmt.Errorf("当前平台不支持 WinHTTP 系统服务代理")
	}
	cfg := a.store.Get()
	addr := fmt.Sprintf("127.0.0.1:%d", cfg.ProxyPort)
	if enable {
		if !cfg.ProxyEnabled || !a.proxySrv.IsRunning() {
			return fmt.Errorf("开启 WinHTTP 代理需先开启「代理模式」")
		}
		if err := winui.EnableWinHTTPProxy(addr, a.caMgr.CertPath()); err != nil {
			return err
		}
		a.winhttpManaged.Store(true)
		log.Printf("[WinHTTP] 已安装本地计算机根证书并开启 WinHTTP 代理 (%s)", addr)
	} else {
		if err := winui.ResetWinHTTPProxy(); err != nil {
			return err
		}
		a.winhttpManaged.Store(false)
		log.Printf("[WinHTTP] 已关闭并还原 WinHTTP 代理")
	}
	return nil
}

func (a *app) setAllowLAN(enable bool) error {
	if err := a.store.Update(func(c *config.Config) {
		c.AllowLAN = enable
	}); err != nil {
		return err
	}
	var firstErr error
	if a.store.Get().ProxyEnabled {
		if err := a.proxySrv.ReloadBind(); err != nil {
			firstErr = err
			log.Printf("[局域网] 切换代理监听失败: %v", err)
		}
	}
	if err := a.controlSrv.ReloadBind(); err != nil {
		if firstErr == nil {
			firstErr = err
		}
		log.Printf("[局域网] 切换控制面板监听失败: %v", err)
	}
	if enable && a.standalone && a.controlSrv != nil && a.controlSrv.IsUsingDefaultPanelPassword() {
		log.Printf("[安全警告] 当前已开启局域网访问且控制面板仍使用默认密码 %s，建议通过 --panel-password、WEBVPN_PANEL_PASSWORD 或控制面板「高级设置」尽快修改！", control.DefaultPanelPassword)
	}
	return firstErr
}

func (a *app) requestExit() {
	a.shutdown()
	select {
	case <-a.doneCh:
	default:
		close(a.doneCh)
	}
}

func (a *app) shutdown() {
	a.shutdownOnce.Do(func() {
		log.Printf("[程序] 正在优雅退出并清理 TUN 与系统代理...")
		if a.tunMgr != nil {
			a.tunMgr.Close()
		}
		a.sysProxy.Restore()
		cfg := a.store.Get()
		addr := fmt.Sprintf("127.0.0.1:%d", cfg.ProxyPort)
		if a.winhttpManaged.Load() || winui.IsWinHTTPProxyActive(addr) {
			if err := winui.ResetWinHTTPProxy(); err != nil {
				log.Printf("[WinHTTP] 退出时还原 WinHTTP 代理失败: %v", err)
			} else {
				a.winhttpManaged.Store(false)
				log.Printf("[WinHTTP] 已在优雅退出时自动关闭并还原 WinHTTP 代理")
			}
		}
		if a.authMgr != nil {
			a.authMgr.Stop()
		}
		if a.tapMgr != nil {
			a.tapMgr.Close()
		}
		if a.controlSrv != nil {
			a.controlSrv.Stop()
		}
		if a.proxySrv != nil {
			a.proxySrv.Stop()
		}
		log.Printf("[程序] 已安全退出")
	})
}

func setupLogger(dataDir string, hub *logbuf.Hub, toStdout bool) *os.File {
	logPath := filepath.Join(dataDir, "proxy.log")
	if st, err := os.Stat(logPath); err == nil && st.Size() > 2*1024*1024 {
		_ = os.Truncate(logPath, 0)
	}
	f, err := os.OpenFile(logPath, os.O_CREATE|os.O_WRONLY|os.O_APPEND, 0o644)
	log.SetFlags(log.LstdFlags)
	var writers []io.Writer
	if toStdout {
		writers = append(writers, os.Stdout)
	}
	if err == nil {
		writers = append(writers, f)
	}
	if hub != nil {
		writers = append(writers, hub.StdLogWriter())
	}
	if len(writers) > 0 {
		log.SetOutput(io.MultiWriter(writers...))
	}
	return f
}

func main() {
	// 收紧运行时 GC 与软内存上限，避免 TUN/大文件改写峰值后长期占用 200-300MB 堆内存
	debug.SetGCPercent(40)
	debug.SetMemoryLimit(64 << 20)

	modeFlag := flag.String("mode", "", "覆盖分流规则: direct|campus|all")
	tunFlag := flag.Bool("tun", false, "本次运行开启 TUN 虚拟网卡模式（仅 Windows amd64）")
	noProxyFlag := flag.Bool("no-proxy", false, "本次运行关闭本地 HTTP 代理模式")
	noDirectFlag := flag.Bool("no-direct", false, "本次运行关闭直连透传（阻断非 WebVPN 流量）")
	portFlag := flag.Int("port", 0, "覆盖代理监听端口")
	ctrlPortFlag := flag.Int("control-port", 0, "覆盖控制面板端口")
	dataDirFlag := flag.String("data-dir", "", "覆盖配置与证书目录")
	keepaliveFlag := flag.Int("keepalive", -1, "覆盖保活心跳间隔秒数（0 为关闭）")
	parentPIDFlag := flag.Int("parent-pid", 0, "主程序 Touda WiFi 进程 PID（主程序退出时自动清理并退出）")
	controlTokenFlag := flag.String("control-token", "", "本地控制接口鉴权密钥（用于 /shutdown 与重登回调）")
	authCallbackFlag := flag.String("auth-callback-url", "", "主程序 WebVPN 自动重登回调 URL")
	twfidFlag := flag.String("twfid", "", "初始 TWFID（支持纯值或 TWFID=xxxx；也可通过 WEBVPN_TWFID 环境变量或在控制面板填写）")
	allowLanFlag := flag.Bool("allow-lan", false, "本次运行允许局域网连接（监听 0.0.0.0；独立模式下远程访问控制面板需密码）")
	panelPwdFlag := flag.String("panel-password", "", "独立模式控制面板远程访问密码（覆盖 WEBVPN_PANEL_PASSWORD 与已保存密码，默认 123456）")
	openFlag := flag.Bool("open", false, "独立启动后自动使用默认浏览器打开控制面板")
	versionFlag := flag.Bool("version", false, "打印版本号并退出")
	flag.Parse()

	if *versionFlag {
		fmt.Printf("webvpn_proxy %s (%s/%s)\n", version, runtime.GOOS, runtime.GOARCH)
		return
	}

	standalone := *parentPIDFlag <= 0 && strings.TrimSpace(*authCallbackFlag) == ""
	caps := platformCapabilities()

	if *twfidFlag != "" && config.ExtractTWFIDValue(*twfidFlag) == "" {
		fmt.Fprintf(os.Stderr, "错误: --twfid 格式无效，请提供纯值或 TWFID=xxxx\n")
		os.Exit(2)
	}

	dataDir := *dataDirFlag
	if dataDir == "" {
		dataDir = config.ResolveDataDir()
	}
	_ = os.MkdirAll(dataDir, 0o755)
	logHub := logbuf.NewHub(500)
	logFile := setupLogger(dataDir, logHub, standalone)
	if logFile != nil {
		defer logFile.Close()
	}

	store := config.NewStore(dataDir)
	if *twfidFlag != "" {
		if _, err := store.SetTWFID(*twfidFlag); err != nil {
			log.Printf("[配置] 写入初始 TWFID 到 cookie.txt 失败（已在内存中生效）: %v", err)
		}
	}
	if *modeFlag != "" || *tunFlag || *noProxyFlag || *noDirectFlag || *portFlag > 0 || *ctrlPortFlag > 0 || *keepaliveFlag >= 0 || *allowLanFlag {
		store.ApplyRuntimeOverride(func(c *config.Config) {
			if *modeFlag != "" {
				if norm, ok := config.NormalizeRule(*modeFlag); ok {
					c.Mode = norm
				}
			}
			if *tunFlag {
				c.TunEnabled = true
			}
			if *noProxyFlag {
				c.ProxyEnabled = false
				c.SystemProxy = false
			}
			if *noDirectFlag {
				c.DirectPassthrough = false
			}
			if *portFlag > 0 {
				c.ProxyPort = *portFlag
			}
			if *ctrlPortFlag > 0 {
				c.ControlPort = *ctrlPortFlag
			}
			if *keepaliveFlag >= 0 {
				c.KeepaliveInterval = *keepaliveFlag
			}
			if *allowLanFlag {
				c.AllowLAN = true
			}
		})
	}

	panelPwdOverride := strings.TrimSpace(*panelPwdFlag)
	if panelPwdOverride == "" {
		panelPwdOverride = strings.TrimSpace(os.Getenv("WEBVPN_PANEL_PASSWORD"))
	}

	caMgr, err := ca.NewManager(dataDir)
	if err != nil {
		log.Fatalf("初始化本地根证书失败: %v", err)
	}

	a := &app{
		store:           store,
		caMgr:           caMgr,
		tracker:         traffic.NewTracker(),
		sysProxy:        winui.NewSysProxyManager(),
		logHub:          logHub,
		dataDir:         dataDir,
		parentPID:       *parentPIDFlag,
		controlToken:    *controlTokenFlag,
		authCallbackURL: *authCallbackFlag,
		standalone:      standalone,
		caps:            caps,
		allowLanFlag:    *allowLanFlag,
		panelPwdFlag:    strings.TrimSpace(*panelPwdFlag),
		doneCh:          make(chan struct{}),
	}
	a.authMgr = auth.NewManager(store, nil)
	if a.authCallbackURL != "" {
		a.authMgr.SetReloginCallback(a.authCallbackURL, a.controlToken)
	}
	a.ssoMgr = sso.NewManager(a.controlToken)
	a.tapMgr = tap.NewManager()
	a.proxySrv = proxy.NewServer(store, caMgr, a.authMgr, a.tracker)
	a.proxySrv.SetSSOManager(a.ssoMgr)
	a.proxySrv.SetTapManager(a.tapMgr)
	a.proxySrv.SetLogHub(logHub)
	a.tunMgr = tun.NewManager(store, a.proxySrv, a.tracker, logHub, func() {
		a.syncClashBridge()
	})
	a.tunMgr.StartWatcher()

	a.proxySrv.SetDirectDialContext(a.tunMgr.DirectDialContext)
	a.authMgr.SetDirectDialContext(a.tunMgr.DirectDialContext)

	a.controlSrv = control.NewServer(store, caMgr, a.authMgr, a.proxySrv, a.tracker, control.Hooks{
		ApplyMode:             a.applyMode,
		SetProxyEnabled:       a.setProxyEnabled,
		SetTunEnabled:           a.setTunEnabled,
		TriggerTunElevation:     a.performTunElevation,
		SetSystemProxy:          a.setSystemProxy,
		SetWinHTTPProxy:         a.setWinHTTPProxy,
		SetAllowLAN:             a.setAllowLAN,
		ProxyRunning:            func() bool { return a.proxySrv.IsRunning() && !a.proxySrv.IsBridgeActive() },
		TunRunning:              func() bool { return a.tunMgr.IsRunning() },
		TunStandby:              func() bool { return a.tunMgr.IsStandby() },
		TunStatus:               func() any { return a.tunMgr.Status() },
		IsAdmin:                 winui.IsElevated,
		SystemProxyActive:       a.sysProxy.IsActive,
		SystemProxyCachedActive: a.sysProxy.CachedActive,
		SystemProxyState:        a.syncSystemProxyState,
		WinHTTPProxyActive:    a.winhttpProxyActive,
		OnRuleChanged:         a.tunMgr.OnRuleChanged,
		Shutdown:              a.requestExit,
		ControlToken:          a.controlToken,
		Standalone:            standalone,
		Capabilities:          caps,
		PanelPasswordOverride: panelPwdOverride,
		Version:               version,
	})
	a.controlSrv.SetSSOManager(a.ssoMgr)
	a.controlSrv.SetTapManager(a.tapMgr)
	a.controlSrv.SetLogHub(logHub)

	cfg := store.Get()
	if cfg.ProxyEnabled {
		if err := a.proxySrv.Start(); err != nil {
			log.Fatalf("代理端口启动失败 (%v)", err)
		}
	}
	if err := a.controlSrv.Start(); err != nil {
		a.proxySrv.Stop()
		log.Fatalf("控制面板端口启动失败 (%v)", err)
	}
	defer a.shutdown()

	if cfg.TunEnabled {
		if !caps.Tun {
			log.Printf("[TUN] 当前平台暂不支持 TUN 模式，已跳过")
			logHub.Add("TUN", "warn", "当前平台暂不支持 TUN 模式，已跳过")
			_ = store.Update(func(c *config.Config) { c.TunEnabled = false })
		} else if winui.IsElevated() {
			if err := a.tunMgr.Start(); err != nil {
				log.Printf("[TUN] 启动自动开启 TUN 失败: %v", err)
				logHub.Add("TUN", "err", fmt.Sprintf("启动时开启 TUN 失败: %v", err))
				_ = store.Update(func(c *config.Config) { c.TunEnabled = false })
			} else {
				_ = store.Update(func(c *config.Config) { c.TunEnabled = true })
			}
		} else {
			log.Printf("[TUN] 当前非管理员权限启动，已跳过自动开启 TUN 模式")
			logHub.Add("TUN", "warn", "当前非管理员权限，TUN 模式未自动启动；请点击开启 TUN 以触发提权")
			_ = store.Update(func(c *config.Config) { c.TunEnabled = false })
		}
	}

	log.Printf("[启动] 代理模式: %v (%s) | TUN: %v | 控制面板: %s | 规则: %s | 直连透传: %v | 数据目录: %s",
		cfg.ProxyEnabled, a.proxySrv.ListenAddr(), a.tunMgr.IsRunning(), a.controlSrv.ListenAddr(), cfg.Mode, cfg.DirectPassthrough, dataDir)

	if standalone {
		ctrlURL := fmt.Sprintf("http://127.0.0.1:%d/", cfg.ControlPort)
		log.Printf("[启动] 独立运行模式 | 版本: %s (%s/%s)", version, runtime.GOOS, runtime.GOARCH)
		log.Printf("[启动] 控制面板: %s | 本地代理 (HTTP/HTTPS & SOCKS5): http://127.0.0.1:%d", ctrlURL, cfg.ProxyPort)
		if cfg.AllowLAN {
			if ips := proxy.ListLANIPs(); len(ips) > 0 {
				var lanURLs []string
				for _, ip := range ips {
					lanURLs = append(lanURLs, fmt.Sprintf("http://%s:%d/", ip, cfg.ControlPort))
				}
				log.Printf("[启动] 局域网控制面板: %s", strings.Join(lanURLs, " , "))
			}
			if a.controlSrv.IsUsingDefaultPanelPassword() {
				log.Printf("[安全警告] 当前已开启局域网访问且控制面板仍使用默认密码 %s，建议通过 --panel-password、WEBVPN_PANEL_PASSWORD 或控制面板「高级设置」尽快修改！", control.DefaultPanelPassword)
			}
		}
		if store.ReloadTWFID(false) == "" {
			log.Printf("[提示] 当前未配置 TWFID，请打开控制面板 %s 填写 TWFID（或重启时传入 --twfid / WEBVPN_TWFID）。", ctrlURL)
		}
		if *openFlag {
			if err := openBrowser(ctrlURL); err != nil {
				log.Printf("[提示] 自动打开浏览器失败: %v", err)
			}
		}
		registerCloseHandler(a.requestExit)
	}

	if caps.SystemProxy && cfg.SystemProxy && cfg.ProxyEnabled && a.proxySrv.IsRunning() {
		if err := a.sysProxy.Enable(fmt.Sprintf("127.0.0.1:%d", cfg.ProxyPort)); err != nil {
			log.Printf("[系统代理] 自动恢复开启失败: %v", err)
		}
	}

	stopSysWatch := make(chan struct{})
	defer close(stopSysWatch)
	if caps.SystemProxy {
		go func() {
			tk := time.NewTicker(2 * time.Second)
			defer tk.Stop()
			for {
				select {
				case <-stopSysWatch:
					return
				case <-tk.C:
					a.syncSystemProxyState()
				}
			}
		}()
	}

	if a.parentPID > 0 {
		go watchParentProcess(a.parentPID, a.requestExit)
	}

	a.authMgr.Start()

	sigCh := make(chan os.Signal, 2)
	signal.Notify(sigCh, os.Interrupt, syscall.SIGTERM)

	select {
	case <-sigCh:
		a.shutdown()
	case <-a.doneCh:
	}
}
