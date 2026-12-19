package config

import (
	"encoding/json"
	"os"
	"path/filepath"
	"strings"
	"sync"
	"sync/atomic"
)

const (
	ModeDirect = "direct"
	ModeCampus = "campus"
	ModeAll    = "all"
	// ModeClash 兼容旧版配置迁移，运行时统一归并到分流规则 (all) + 上游代理/Clash 联动。
	ModeClash = "clash"

	DefaultBaseDomain  = "webvpn.stu.edu.cn"
	DefaultWebVPNPort  = 8118
	DefaultProxyPort   = 18118
	DefaultControlPort = 18119
	DefaultTunName     = "STU-WebVPN"
	DefaultTunMTU      = 1500
)

var DefaultCampusDomains = []string{
	"stu.edu.cn",
}

var DefaultAcademicDomains = []string{
	"cnki.net",
	"wanfangdata.com.cn",
	"cqvip.com",
	"ieee.org",
	"sciencedirect.com",
	"springer.com",
	"springernature.com",
	"wiley.com",
	"acm.org",
	"nature.com",
	"science.org",
	"webofscience.com",
	"scopus.com",
	"elsevier.com",
	"tandfonline.com",
	"sagepub.com",
	"aps.org",
	"acs.org",
	"rsc.org",
}

var DefaultPrivateCIDRs = []string{
	"10.0.0.0/8",
	"172.16.0.0/12",
	"192.168.0.0/16",
}

var DefaultBypassDomains = []string{
	"1.1.1.2",
	"a.stu.edu.cn",
	"geetest.com",
	"geevisit.com",
	// Windows Update 极小元数据签发接口（每次仅 2~3KB，微软启用证书固定防 MITM；真正的补丁下载域名 download.windowsupdate.com 仍走 WebVPN）
	"fe3cr.delivery.mp.microsoft.com",
	"fe3.delivery.mp.microsoft.com",
	"fe2.update.microsoft.com",
}

type Config struct {
	Mode               string   `json:"mode"`               // 分流规则: direct | campus | all
	ProxyEnabled       bool     `json:"proxy_enabled"`      // 代理模式开关（HTTP/HTTPS 本地代理）
	TunEnabled         bool     `json:"tun_enabled"`        // TUN 模式开关（虚拟网卡全局接管）
	DirectPassthrough  bool     `json:"direct_passthrough"` // 直连规则开关：true=允许直连、非WebVPN协议、网关超时及TLS不兼容自动回退直连透传；false=统一阻断以防消耗校园网流量
	BaseDomain         string   `json:"base_domain"`
	WebVPNPort         int      `json:"webvpn_port"`
	ProxyPort          int      `json:"proxy_port"`
	ControlPort        int      `json:"control_port"`
	SystemProxy        bool     `json:"system_proxy"`
	AllowLAN           bool     `json:"allow_lan"`
	UseUpstreamProxy   bool     `json:"use_upstream_proxy"`    // 是否通过 upstream_proxy（如 Clash）中转访问 WebVPN 网关
	UpstreamProxy      string   `json:"upstream_proxy"`        // 上游代理地址，如 http://127.0.0.1:7890
	TunName            string   `json:"tun_name"`
	TunMTU             int      `json:"tun_mtu"`
	KeepaliveInterval  int      `json:"keepalive_interval"`
	AutoLoginPopup     bool     `json:"auto_login_popup"`
	AutoLoginCooldown  int      `json:"auto_login_cooldown"`
	IncludeAcademic    bool     `json:"include_academic"`
	BypassLocalLAN     bool     `json:"bypass_local_lan"` // 自动直连放行本机当前物理网卡所在局域网网段（防家庭路由器/热点网关/NAS 误走 WebVPN）
	ProxyDomains       []string `json:"proxy_domains"`
	AcademicDomains    []string `json:"academic_domains"`
	ProxyCIDRs         []string `json:"proxy_cidrs"`
	BypassDomains      []string `json:"bypass_domains"`
	RewriteHTML        bool     `json:"rewrite_html"`
	RewriteCSSJS       bool     `json:"rewrite_css_js"`
	PanelPasswordHash  string   `json:"panel_password_hash,omitempty"`
}

func Default() Config {
	return Config{
		Mode:               ModeCampus,
		ProxyEnabled:       true,
		TunEnabled:         false,
		DirectPassthrough:  true,
		BaseDomain:         DefaultBaseDomain,
		WebVPNPort:         DefaultWebVPNPort,
		ProxyPort:          DefaultProxyPort,
		ControlPort:        DefaultControlPort,
		SystemProxy:        false,
		AllowLAN:           false,
		UseUpstreamProxy:   false,
		UpstreamProxy:      "",
		TunName:            DefaultTunName,
		TunMTU:             DefaultTunMTU,
		KeepaliveInterval:  180,
		AutoLoginPopup:     true,
		AutoLoginCooldown:  300,
		IncludeAcademic:    true,
		BypassLocalLAN:     true,
		ProxyDomains:       append([]string(nil), DefaultCampusDomains...),
		AcademicDomains:    append([]string(nil), DefaultAcademicDomains...),
		ProxyCIDRs:         append([]string(nil), DefaultPrivateCIDRs...),
		BypassDomains:      append([]string(nil), DefaultBypassDomains...),
		RewriteHTML:        true,
		RewriteCSSJS:       true,
	}
}

// NormalizeRule 将用户输入/旧版模式名规整为新的分流规则 (direct|campus|all)。
func NormalizeRule(mode string) (string, bool) {
	switch strings.ToLower(strings.TrimSpace(mode)) {
	case ModeDirect:
		return ModeDirect, true
	case ModeCampus:
		return ModeCampus, true
	case ModeAll, ModeClash:
		return ModeAll, true
	default:
		return "", false
	}
}

func IsValidMode(mode string) bool {
	_, ok := NormalizeRule(mode)
	return ok
}

// ResolveDataDir 选择配置与证书目录：
// 若当前工作目录已存在 config.json 或 cookie.txt（开发/便携模式），直接复用当前目录；
// 否则使用 %APPDATA%\STU_webvpn4all，避免用户把 exe 放桌面时产生杂文件。
func ResolveDataDir() string {
	if cwd, err := os.Getwd(); err == nil {
		if fileExists(filepath.Join(cwd, "config.json")) || fileExists(filepath.Join(cwd, "cookie.txt")) {
			return cwd
		}
	}
	if appData := os.Getenv("APPDATA"); appData != "" {
		dir := filepath.Join(appData, "STU_webvpn4all")
		_ = os.MkdirAll(dir, 0o755)
		return dir
	}
	if home, err := os.UserHomeDir(); err == nil {
		dir := filepath.Join(home, ".stu_webvpn4all")
		_ = os.MkdirAll(dir, 0o755)
		return dir
	}
	return "."
}

func fileExists(p string) bool {
	st, err := os.Stat(p)
	return err == nil && !st.IsDir()
}

// Store 线程安全地管理 Config 与 TWFID 持久化及热加载。
type Store struct {
	mu          sync.RWMutex
	cfg         Config
	version     atomic.Uint64
	dataDir     string
	configPath  string
	cookiePath  string
	twfid       string
	cookieMtime int64
}

func NewStore(dataDir string) *Store {
	_ = os.MkdirAll(dataDir, 0o755)
	s := &Store{
		cfg:        Default(),
		dataDir:    dataDir,
		configPath: filepath.Join(dataDir, "config.json"),
		cookiePath: filepath.Join(dataDir, "cookie.txt"),
	}
	s.loadConfigFile()
	s.ReloadTWFID(true)
	return s
}

func (s *Store) DataDir() string    { return s.dataDir }
func (s *Store) ConfigPath() string { return s.configPath }
func (s *Store) CookiePath() string { return s.cookiePath }
func (s *Store) Version() uint64    { return s.version.Load() }

func (s *Store) loadConfigFile() {
	raw, err := os.ReadFile(s.configPath)
	if err != nil {
		return
	}
	cfg := Default()
	if err := json.Unmarshal(raw, &cfg); err != nil {
		return
	}
	// 兼容旧 Python config.json 里的 listen_port 与旧版 mode=clash 配置
	var rawFields map[string]json.RawMessage
	_ = json.Unmarshal(raw, &rawFields)
	var legacy struct {
		ListenPort int `json:"listen_port"`
	}
	if json.Unmarshal(raw, &legacy) == nil && legacy.ListenPort > 0 && cfg.ProxyPort == DefaultProxyPort {
		cfg.ProxyPort = legacy.ListenPort
	}
	rawMode := strings.ToLower(strings.TrimSpace(cfg.Mode))
	if norm, ok := NormalizeRule(rawMode); ok {
		cfg.Mode = norm
		if rawMode == ModeClash {
			cfg.ProxyEnabled = true
			cfg.SystemProxy = false
			if _, hasUseUp := rawFields["use_upstream_proxy"]; !hasUseUp && strings.TrimSpace(cfg.UpstreamProxy) != "" {
				cfg.UseUpstreamProxy = true
			}
		}
	} else {
		cfg.Mode = ModeCampus
	}
	if strings.TrimSpace(cfg.TunName) == "" {
		cfg.TunName = DefaultTunName
	}
	if cfg.TunMTU <= 0 {
		cfg.TunMTU = DefaultTunMTU
	}
	if cfg.BaseDomain == "" {
		cfg.BaseDomain = DefaultBaseDomain
	}
	if cfg.WebVPNPort <= 0 {
		cfg.WebVPNPort = DefaultWebVPNPort
	}
	if cfg.ProxyPort <= 0 {
		cfg.ProxyPort = DefaultProxyPort
	}
	if cfg.ControlPort <= 0 {
		cfg.ControlPort = DefaultControlPort
	}
	if cfg.AutoLoginCooldown <= 0 {
		cfg.AutoLoginCooldown = 300
	}
	// 若旧版 config.json 尚未包含 bypass_local_lan 字段，默认开启本机局域网直连避让
	if _, hasBypassLAN := rawFields["bypass_local_lan"]; !hasBypassLAN {
		cfg.BypassLocalLAN = true
	}
	// 若旧版 config.json 仍停留在最早的 4 项默认绕过名单，自动平滑补齐微软证书固定的极小更新元数据域名
	if isLegacyDefaultBypass(cfg.BypassDomains) {
		cfg.BypassDomains = append([]string(nil), DefaultBypassDomains...)
	}
	s.cfg = cfg
}

func isLegacyDefaultBypass(list []string) bool {
	if len(list) != 4 {
		return false
	}
	legacy := map[string]bool{
		"1.1.1.2":      true,
		"a.stu.edu.cn": true,
		"geetest.com":  true,
		"geevisit.com": true,
	}
	for _, item := range list {
		if !legacy[strings.ToLower(strings.TrimSpace(item))] {
			return false
		}
	}
	return true
}

func (s *Store) Get() Config {
	s.mu.RLock()
	defer s.mu.RUnlock()
	c := s.cfg
	c.ProxyDomains = append([]string(nil), s.cfg.ProxyDomains...)
	c.AcademicDomains = append([]string(nil), s.cfg.AcademicDomains...)
	c.ProxyCIDRs = append([]string(nil), s.cfg.ProxyCIDRs...)
	c.BypassDomains = append([]string(nil), s.cfg.BypassDomains...)
	return c
}

func (s *Store) Update(fn func(c *Config)) error {
	s.mu.Lock()
	fn(&s.cfg)
	s.version.Add(1)
	cfgCopy := s.cfg
	s.mu.Unlock()
	return s.saveConfig(cfgCopy)
}

// ApplyRuntimeOverride 仅在内存中覆盖本次运行的配置（用于命令行参数），不改写磁盘 config.json。
func (s *Store) ApplyRuntimeOverride(fn func(c *Config)) {
	s.mu.Lock()
	fn(&s.cfg)
	s.version.Add(1)
	s.mu.Unlock()
}

func (s *Store) saveConfig(cfg Config) error {
	data, err := json.MarshalIndent(cfg, "", "  ")
	if err != nil {
		return err
	}
	return os.WriteFile(s.configPath, append(data, '\n'), 0o600)
}

func ExtractTWFIDValue(raw string) string {
	text := strings.TrimSpace(raw)
	if text == "" {
		return ""
	}
	if strings.Contains(text, ";") || strings.Contains(text, "=") {
		for _, part := range strings.Split(text, ";") {
			p := strings.TrimSpace(part)
			if k, v, ok := strings.Cut(p, "="); ok {
				if strings.EqualFold(strings.TrimSpace(k), "TWFID") {
					return strings.TrimSpace(v)
				}
			}
		}
		if strings.Contains(text, "=") {
			return ""
		}
	}
	return text
}

func (s *Store) ReloadTWFID(force bool) string {
	s.mu.Lock()
	defer s.mu.Unlock()

	if st, err := os.Stat(s.cookiePath); err == nil {
		mtime := st.ModTime().UnixNano()
		if force || mtime != s.cookieMtime {
			if raw, err := os.ReadFile(s.cookiePath); err == nil {
				if val := ExtractTWFIDValue(string(raw)); val != "" {
					s.twfid = val
				}
				s.cookieMtime = mtime
			}
		}
		return s.twfid
	}
	if envVal := os.Getenv("WEBVPN_TWFID"); envVal != "" && (force || s.twfid == "") {
		if val := ExtractTWFIDValue(envVal); val != "" {
			s.twfid = val
		}
	}
	return s.twfid
}

func (s *Store) SetTWFID(raw string) (string, error) {
	val := ExtractTWFIDValue(raw)
	if val == "" {
		return "", os.ErrInvalid
	}
	s.mu.Lock()
	s.twfid = val
	err := os.WriteFile(s.cookiePath, []byte("TWFID="+val+"\n"), 0o600)
	if st, serr := os.Stat(s.cookiePath); serr == nil {
		s.cookieMtime = st.ModTime().UnixNano()
	}
	s.mu.Unlock()
	return val, err
}
