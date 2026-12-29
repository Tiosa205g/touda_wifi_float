package tap

import (
	"bytes"
	"encoding/base64"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net"
	"net/http"
	"net/url"
	"sort"
	"strings"
	"sync"
	"sync/atomic"
	"time"
)

const (
	DefaultMaxBodyBytes = 8 * 1024 * 1024
	HardMaxBodyBytes    = 32 * 1024 * 1024
	maxQueueSize        = 8
	workerCount         = 2
	callbackTimeout     = 5 * time.Second
)

// Rule defines match criteria for passive HTTP response tapping.
type Rule struct {
	ID           string   `json:"id"`
	Hosts        []string `json:"hosts"`
	Ports        []int    `json:"ports,omitempty"`
	Methods      []string `json:"methods,omitempty"`
	PathPrefixes []string `json:"path_prefixes,omitempty"`
	PathContains []string `json:"path_contains,omitempty"`
	StatusCodes  []int    `json:"status_codes,omitempty"`
	ContentTypes []string `json:"content_types,omitempty"`
	BodyPrefixes []string `json:"body_prefixes,omitempty"`
	BodyContains []string `json:"body_contains,omitempty"`
	MaxBodyBytes int64    `json:"max_body_bytes,omitempty"`
}

// Registration registers or updates a passive HTTP tap subscriber.
type Registration struct {
	ID              string `json:"id"`
	Enabled         bool   `json:"enabled"`
	DirectIntercept bool   `json:"direct_intercept"`
	AllowLAN        bool   `json:"allow_lan"`
	CallbackURL     string `json:"callback_url"`
	CallbackToken   string `json:"callback_token"`
	Rules           []Rule `json:"rules"`
}

// EventMeta carries request/response metadata captured by proxy forwarding.
type EventMeta struct {
	Method      string
	Scheme      string
	Host        string
	Port        int
	Path        string
	Query       string
	URL         string
	StatusCode  int
	ContentType string
}

// Event is the JSON payload POSTed asynchronously to a subscriber CallbackURL.
type Event struct {
	TapID       string `json:"tap_id"`
	RuleID      string `json:"rule_id"`
	Method      string `json:"method"`
	Scheme      string `json:"scheme"`
	Host        string `json:"host"`
	Port        int    `json:"port"`
	Path        string `json:"path"`
	Query       string `json:"query"`
	URL         string `json:"url"`
	StatusCode  int    `json:"status_code"`
	ContentType string `json:"content_type"`
	BodyBase64  string `json:"body_b64"`
	BodyBytes   int    `json:"body_bytes"`
	CapturedAt  string `json:"captured_at"`
}

// SubscriberSnapshot is the redacted subscriber status exposed over /status.
// It never includes CallbackToken.
type SubscriberSnapshot struct {
	ID              string   `json:"id"`
	Enabled         bool     `json:"enabled"`
	DirectIntercept bool     `json:"direct_intercept"`
	AllowLAN        bool     `json:"allow_lan"`
	RuleCount       int      `json:"rule_count"`
	Hosts           []string `json:"hosts"`
	EventCount      int64    `json:"event_count"`
	DropCount       int64    `json:"drop_count"`
	LastEventTime   string   `json:"last_event_time"`
	LastError       string   `json:"last_error"`
}

// StatusSnapshot is the redacted top-level tap status exposed over /status.
type StatusSnapshot struct {
	Enabled     bool                 `json:"enabled"`
	Count       int                  `json:"count"`
	Subscribers []SubscriberSnapshot `json:"subscribers"`
}

// MatchedRule links a matched rule back to its owning subscriber.
type MatchedRule struct {
	subID string
	rule  Rule
}

type subscriber struct {
	reg           Registration
	directHosts   []string
	eventCount    atomic.Int64
	dropCount     atomic.Int64
	lastMu        sync.RWMutex
	lastEventTime string
	lastError     string
}

func (s *subscriber) recordSuccess() {
	s.eventCount.Add(1)
	s.lastMu.Lock()
	s.lastEventTime = time.Now().Format("15:04:05")
	s.lastError = ""
	s.lastMu.Unlock()
}

func (s *subscriber) recordError(msg string) {
	s.lastMu.Lock()
	s.lastError = msg
	s.lastMu.Unlock()
}

func (s *subscriber) recordDrop() {
	s.dropCount.Add(1)
}

func (s *subscriber) getLast() (string, string) {
	s.lastMu.RLock()
	defer s.lastMu.RUnlock()
	return s.lastEventTime, s.lastError
}

type dispatchJob struct {
	meta            EventMeta
	rawBody         []byte
	contentEncoding string
	rules           []MatchedRule
	decompressFn    func([]byte, string) ([]byte, bool)
}

// Manager coordinates passive HTTP tap subscribers and delivers matched
// responses asynchronously via a bounded worker pool.
type Manager struct {
	mu          sync.RWMutex
	subs        map[string]*subscriber
	activeCount atomic.Int32
	closed      bool

	queue     chan dispatchJob
	wg        sync.WaitGroup
	closeOnce sync.Once
	client    *http.Client
}

// NewManager creates a tap Manager and starts its bounded async worker pool.
func NewManager() *Manager {
	tr := &http.Transport{
		Proxy:               nil, // never route loopback callbacks through system proxy
		DisableCompression:  false,
		MaxIdleConns:        8,
		MaxIdleConnsPerHost: 4,
		IdleConnTimeout:     30 * time.Second,
	}
	m := &Manager{
		subs:  make(map[string]*subscriber),
		queue: make(chan dispatchJob, maxQueueSize),
		client: &http.Client{
			Timeout:   callbackTimeout,
			Transport: tr,
		},
	}
	for i := 0; i < workerCount; i++ {
		m.wg.Add(1)
		go m.worker()
	}
	return m
}

// Close stops background workers cleanly. Safe to call multiple times.
func (m *Manager) Close() {
	m.closeOnce.Do(func() {
		m.mu.Lock()
		m.closed = true
		close(m.queue)
		m.mu.Unlock()
		m.wg.Wait()
		if tr, ok := m.client.Transport.(*http.Transport); ok {
			tr.CloseIdleConnections()
		}
	})
}

func (m *Manager) worker() {
	defer m.wg.Done()
	for job := range m.queue {
		m.processJob(job)
	}
}

func (m *Manager) processJob(job dispatchJob) {
	body := job.rawBody
	enc := strings.ToLower(strings.TrimSpace(job.contentEncoding))
	if enc != "" && enc != "identity" && job.decompressFn != nil {
		if dec, ok := job.decompressFn(body, enc); ok {
			body = dec
		} else {
			// Skip delivering unreadable compressed payloads when body filters exist or
			// report decode failure cleanly.
			seen := make(map[string]bool)
			for _, mr := range job.rules {
				if seen[mr.subID] {
					continue
				}
				seen[mr.subID] = true
				m.mu.RLock()
				sub := m.subs[mr.subID]
				m.mu.RUnlock()
				if sub != nil {
					sub.recordError("解压响应失败: " + enc)
				}
			}
			return
		}
	}

	trimmed := trimBOMAndSpace(body)
	for _, mr := range job.rules {
		if int64(len(body)) > mr.rule.MaxBodyBytes {
			continue
		}
		if !matchBody(body, trimmed, mr.rule) {
			continue
		}
		m.mu.RLock()
		sub, ok := m.subs[mr.subID]
		var reg Registration
		if ok {
			reg = sub.reg
		}
		m.mu.RUnlock()
		if !ok || !reg.Enabled || reg.CallbackURL == "" {
			continue
		}

		evt := Event{
			TapID:       reg.ID,
			RuleID:      mr.rule.ID,
			Method:      job.meta.Method,
			Scheme:      job.meta.Scheme,
			Host:        job.meta.Host,
			Port:        job.meta.Port,
			Path:        job.meta.Path,
			Query:       job.meta.Query,
			URL:         job.meta.URL,
			StatusCode:  job.meta.StatusCode,
			ContentType: job.meta.ContentType,
			BodyBase64:  base64.StdEncoding.EncodeToString(body),
			BodyBytes:   len(body),
			CapturedAt:  time.Now().Format(time.RFC3339),
		}
		payload, err := json.Marshal(evt)
		if err != nil {
			sub.recordError("序列化事件失败: " + err.Error())
			continue
		}
		req, err := http.NewRequest(http.MethodPost, reg.CallbackURL, bytes.NewReader(payload))
		if err != nil {
			sub.recordError("构建回调请求失败: " + err.Error())
			continue
		}
		req.Header.Set("Content-Type", "application/json; charset=utf-8")
		if reg.CallbackToken != "" {
			req.Header.Set("X-Control-Token", reg.CallbackToken)
		}
		resp, err := m.client.Do(req)
		if err != nil {
			sub.recordError("回调失败: " + err.Error())
			continue
		}
		_, _ = io.Copy(io.Discard, io.LimitReader(resp.Body, 4096))
		_ = resp.Body.Close()
		if resp.StatusCode >= 200 && resp.StatusCode < 300 {
			sub.recordSuccess()
		} else {
			sub.recordError(fmt.Sprintf("回调返回 HTTP %d", resp.StatusCode))
		}
	}
}

// Register validates and stores a subscriber registration.
// Returns routeChanged=true when the direct-intercept host set changed.
func (m *Manager) Register(reg Registration) (bool, error) {
	id := strings.TrimSpace(reg.ID)
	if id == "" {
		return false, errors.New("tap id 不能为空")
	}
	cbURL := strings.TrimSpace(reg.CallbackURL)
	if err := validateLoopbackHTTPURL(cbURL); err != nil {
		return false, err
	}
	rules := normalizeRules(reg.Rules)
	if len(rules) == 0 {
		return false, errors.New("至少需要一条有效的 tap rule（包含 host）")
	}

	norm := Registration{
		ID:              id,
		Enabled:         reg.Enabled,
		DirectIntercept: reg.DirectIntercept,
		AllowLAN:        reg.AllowLAN,
		CallbackURL:     cbURL,
		CallbackToken:   strings.TrimSpace(reg.CallbackToken),
		Rules:           rules,
	}

	sub := &subscriber{
		reg:         norm,
		directHosts: collectDirectHosts(norm),
	}

	m.mu.Lock()
	defer m.mu.Unlock()
	if m.closed {
		return false, errors.New("tap manager 已关闭")
	}
	before := m.directHostSignatureLocked()
	if prev, ok := m.subs[id]; ok {
		sub.eventCount.Store(prev.eventCount.Load())
		sub.dropCount.Store(prev.dropCount.Load())
		t, e := prev.getLast()
		sub.lastEventTime = t
		sub.lastError = e
	}
	m.subs[id] = sub
	m.recountActiveLocked()
	after := m.directHostSignatureLocked()
	return before != after, nil
}

// Unregister removes a subscriber by ID.
// Returns routeChanged=true when the direct-intercept host set changed.
func (m *Manager) Unregister(id string) bool {
	key := strings.TrimSpace(id)
	if key == "" {
		return false
	}
	m.mu.Lock()
	defer m.mu.Unlock()
	if _, ok := m.subs[key]; !ok {
		return false
	}
	before := m.directHostSignatureLocked()
	delete(m.subs, key)
	m.recountActiveLocked()
	after := m.directHostSignatureLocked()
	return before != after
}

func (m *Manager) recountActiveLocked() {
	var n int32
	for _, sub := range m.subs {
		if sub.reg.Enabled && len(sub.reg.Rules) > 0 {
			n++
		}
	}
	m.activeCount.Store(n)
}

func (m *Manager) directHostSignatureLocked() string {
	set := make(map[string]struct{})
	for _, sub := range m.subs {
		if !sub.reg.Enabled || !sub.reg.DirectIntercept {
			continue
		}
		lanTag := "L"
		if sub.reg.AllowLAN {
			lanTag = "A"
		}
		for _, r := range sub.reg.Rules {
			ports := ""
			if len(r.Ports) > 0 {
				cp := append([]int(nil), r.Ports...)
				sort.Ints(cp)
				parts := make([]string, len(cp))
				for i, p := range cp {
					parts[i] = fmt.Sprintf("%d", p)
				}
				ports = strings.Join(parts, ",")
			}
			for _, h := range r.Hosts {
				set[lanTag+":"+h+":"+ports] = struct{}{}
			}
		}
	}
	if len(set) == 0 {
		return ""
	}
	items := make([]string, 0, len(set))
	for k := range set {
		items = append(items, k)
	}
	sort.Strings(items)
	return strings.Join(items, "|")
}

// Snapshot returns a redacted status view safe for /status.
func (m *Manager) Snapshot() StatusSnapshot {
	m.mu.RLock()
	defer m.mu.RUnlock()

	ids := make([]string, 0, len(m.subs))
	for id := range m.subs {
		ids = append(ids, id)
	}
	sort.Strings(ids)

	list := make([]SubscriberSnapshot, 0, len(ids))
	anyEnabled := false
	for _, id := range ids {
		sub := m.subs[id]
		if sub.reg.Enabled {
			anyEnabled = true
		}
		hostSet := make(map[string]struct{})
		for _, r := range sub.reg.Rules {
			for _, h := range r.Hosts {
				hostSet[h] = struct{}{}
			}
		}
		hosts := make([]string, 0, len(hostSet))
		for h := range hostSet {
			hosts = append(hosts, h)
		}
		sort.Strings(hosts)
		lastTime, lastErr := sub.getLast()
		list = append(list, SubscriberSnapshot{
			ID:              sub.reg.ID,
			Enabled:         sub.reg.Enabled,
			DirectIntercept: sub.reg.DirectIntercept,
			AllowLAN:        sub.reg.AllowLAN,
			RuleCount:       len(sub.reg.Rules),
			Hosts:           hosts,
			EventCount:      sub.eventCount.Load(),
			DropCount:       sub.dropCount.Load(),
			LastEventTime:   lastTime,
			LastError:       lastErr,
		})
	}
	return StatusSnapshot{
		Enabled:     anyEnabled,
		Count:       len(list),
		Subscribers: list,
	}
}

// ShouldInterceptDirect reports whether a host:port should be intercepted even
// in direct mode (or non-essential local bypass) for passive tapping.
func (m *Manager) ShouldInterceptDirect(host string, port int, isLocal bool) bool {
	if m.activeCount.Load() == 0 {
		return false
	}
	h := normalizeHost(host)
	if h == "" {
		return false
	}
	m.mu.RLock()
	defer m.mu.RUnlock()
	for _, sub := range m.subs {
		if !sub.reg.Enabled || !sub.reg.DirectIntercept {
			continue
		}
		if !isLocal && !sub.reg.AllowLAN {
			continue
		}
		for _, r := range sub.reg.Rules {
			if matchHostPort(h, port, r) {
				return true
			}
		}
	}
	return false
}

// DirectInterceptHosts returns the sorted unique list of hosts that require
// proxy routing in direct-mode PAC generation.
func (m *Manager) DirectInterceptHosts(isLocal bool) []string {
	if m.activeCount.Load() == 0 {
		return nil
	}
	m.mu.RLock()
	defer m.mu.RUnlock()
	set := make(map[string]struct{})
	for _, sub := range m.subs {
		if !sub.reg.Enabled || !sub.reg.DirectIntercept {
			continue
		}
		if !isLocal && !sub.reg.AllowLAN {
			continue
		}
		for _, h := range sub.directHosts {
			set[h] = struct{}{}
		}
	}
	if len(set) == 0 {
		return nil
	}
	out := make([]string, 0, len(set))
	for h := range set {
		out = append(out, h)
	}
	sort.Strings(out)
	return out
}

// MatchRequest returns rules matching the request envelope. Zero-alloc fast path
// when no enabled subscribers exist.
func (m *Manager) MatchRequest(host string, port int, method, path string, isLocal bool) []MatchedRule {
	if m.activeCount.Load() == 0 {
		return nil
	}
	h := normalizeHost(host)
	if h == "" {
		return nil
	}
	meth := strings.ToUpper(strings.TrimSpace(method))
	pLower := strings.ToLower(path)

	m.mu.RLock()
	defer m.mu.RUnlock()
	var matches []MatchedRule
	for _, sub := range m.subs {
		if !sub.reg.Enabled {
			continue
		}
		if !isLocal && !sub.reg.AllowLAN {
			continue
		}
		for _, r := range sub.reg.Rules {
			if matchHostPort(h, port, r) && matchMethod(meth, r) && matchPath(pLower, r) {
				matches = append(matches, MatchedRule{subID: sub.reg.ID, rule: r})
			}
		}
	}
	return matches
}

// FilterResponseRules filters previously matched request rules by HTTP status
// code and Content-Type header, and returns the maximum body size needed across
// all surviving rules.
func (m *Manager) FilterResponseRules(matches []MatchedRule, statusCode int, contentType string) ([]MatchedRule, int64) {
	if len(matches) == 0 {
		return nil, 0
	}
	ctLower := strings.ToLower(contentType)
	var out []MatchedRule
	var maxBytes int64
	for _, mr := range matches {
		if !matchStatus(statusCode, mr.rule) {
			continue
		}
		if !matchContentType(ctLower, mr.rule) {
			continue
		}
		out = append(out, mr)
		if mr.rule.MaxBodyBytes > maxBytes {
			maxBytes = mr.rule.MaxBodyBytes
		}
	}
	return out, maxBytes
}

// DispatchAsync copies rawBody and enqueues a background delivery job. Never
// blocks proxy forwarding if the worker queue is full.
func (m *Manager) DispatchAsync(meta EventMeta, rawBody []byte, contentEncoding string, rules []MatchedRule, decompressFn func([]byte, string) ([]byte, bool)) {
	if len(rules) == 0 || len(rawBody) == 0 {
		return
	}
	bodyCopy := make([]byte, len(rawBody))
	copy(bodyCopy, rawBody)
	rulesCopy := make([]MatchedRule, len(rules))
	copy(rulesCopy, rules)

	job := dispatchJob{
		meta:            meta,
		rawBody:         bodyCopy,
		contentEncoding: contentEncoding,
		rules:           rulesCopy,
		decompressFn:    decompressFn,
	}

	m.mu.RLock()
	closed := m.closed
	if closed {
		m.mu.RUnlock()
		return
	}
	select {
	case m.queue <- job:
	default:
		seen := make(map[string]bool)
		for _, mr := range rulesCopy {
			if seen[mr.subID] {
				continue
			}
			seen[mr.subID] = true
			if sub, ok := m.subs[mr.subID]; ok {
				sub.recordDrop()
				sub.recordError("回调队列已满，已丢弃")
			}
		}
	}
	m.mu.RUnlock()
}

// ---- Validation & matching helpers ----

func validateLoopbackHTTPURL(raw string) error {
	if raw == "" {
		return errors.New("callback_url 不能为空")
	}
	u, err := url.Parse(raw)
	if err != nil {
		return fmt.Errorf("无效的 callback_url: %w", err)
	}
	if !strings.EqualFold(u.Scheme, "http") {
		return errors.New("callback_url 仅允许 http:// 回环地址")
	}
	host := strings.Trim(strings.ToLower(strings.TrimSpace(u.Hostname())), "[]")
	ip := net.ParseIP(host)
	if ip == nil || !ip.IsLoopback() {
		return errors.New("callback_url 仅允许本机回环 IP (127.0.0.1 / ::1)")
	}
	if u.Port() == "" {
		return errors.New("callback_url 必须包含显式端口")
	}
	return nil
}

func normalizeHost(h string) string {
	return strings.TrimRight(strings.Trim(strings.ToLower(strings.TrimSpace(h)), "[]"), ".")
}

func normalizeRules(in []Rule) []Rule {
	out := make([]Rule, 0, len(in))
	for i, raw := range in {
		var hosts []string
		seenHost := make(map[string]bool)
		for _, h := range raw.Hosts {
			nh := normalizeHost(strings.TrimLeft(strings.TrimSpace(h), "*."))
			if nh != "" && !seenHost[nh] {
				seenHost[nh] = true
				hosts = append(hosts, nh)
			}
		}
		if len(hosts) == 0 {
			continue
		}
		id := strings.TrimSpace(raw.ID)
		if id == "" {
			id = fmt.Sprintf("rule_%d", i+1)
		}
		var ports []int
		for _, p := range raw.Ports {
			if p > 0 && p <= 65535 {
				ports = append(ports, p)
			}
		}
		var methods []string
		for _, m := range raw.Methods {
			nm := strings.ToUpper(strings.TrimSpace(m))
			if nm != "" {
				methods = append(methods, nm)
			}
		}
		var pathPrefixes []string
		for _, p := range raw.PathPrefixes {
			np := strings.ToLower(strings.TrimSpace(p))
			if np != "" {
				pathPrefixes = append(pathPrefixes, np)
			}
		}
		var pathContains []string
		for _, p := range raw.PathContains {
			np := strings.ToLower(strings.TrimSpace(p))
			if np != "" {
				pathContains = append(pathContains, np)
			}
		}
		var contentTypes []string
		for _, ct := range raw.ContentTypes {
			nct := strings.ToLower(strings.TrimSpace(ct))
			if nct != "" {
				contentTypes = append(contentTypes, nct)
			}
		}
		var bodyPrefixes []string
		for _, bp := range raw.BodyPrefixes {
			nbp := strings.TrimSpace(bp)
			if nbp != "" {
				bodyPrefixes = append(bodyPrefixes, nbp)
			}
		}
		var bodyContains []string
		for _, bc := range raw.BodyContains {
			if bc != "" {
				bodyContains = append(bodyContains, bc)
			}
		}
		maxBytes := raw.MaxBodyBytes
		if maxBytes <= 0 {
			maxBytes = DefaultMaxBodyBytes
		} else if maxBytes > HardMaxBodyBytes {
			maxBytes = HardMaxBodyBytes
		}
		out = append(out, Rule{
			ID:           id,
			Hosts:        hosts,
			Ports:        ports,
			Methods:      methods,
			PathPrefixes: pathPrefixes,
			PathContains: pathContains,
			StatusCodes:  append([]int(nil), raw.StatusCodes...),
			ContentTypes: contentTypes,
			BodyPrefixes: bodyPrefixes,
			BodyContains: bodyContains,
			MaxBodyBytes: maxBytes,
		})
	}
	return out
}

func collectDirectHosts(reg Registration) []string {
	if !reg.Enabled || !reg.DirectIntercept {
		return nil
	}
	set := make(map[string]struct{})
	for _, r := range reg.Rules {
		for _, h := range r.Hosts {
			set[h] = struct{}{}
		}
	}
	if len(set) == 0 {
		return nil
	}
	out := make([]string, 0, len(set))
	for h := range set {
		out = append(out, h)
	}
	sort.Strings(out)
	return out
}

func hostMatches(host, rule string) bool {
	if host == rule {
		return true
	}
	// IP literals only match exactly.
	if net.ParseIP(rule) != nil {
		return false
	}
	return strings.HasSuffix(host, "."+rule)
}

func matchHostPort(host string, port int, r Rule) bool {
	hostOK := false
	for _, rh := range r.Hosts {
		if hostMatches(host, rh) {
			hostOK = true
			break
		}
	}
	if !hostOK {
		return false
	}
	if len(r.Ports) == 0 {
		return true
	}
	for _, rp := range r.Ports {
		if rp == port {
			return true
		}
	}
	return false
}

func matchMethod(method string, r Rule) bool {
	if len(r.Methods) == 0 {
		return true
	}
	for _, m := range r.Methods {
		if m == method {
			return true
		}
	}
	return false
}

func matchPath(pathLower string, r Rule) bool {
	if len(r.PathPrefixes) == 0 && len(r.PathContains) == 0 {
		return true
	}
	for _, p := range r.PathPrefixes {
		if strings.HasPrefix(pathLower, p) {
			return true
		}
	}
	for _, p := range r.PathContains {
		if strings.Contains(pathLower, p) {
			return true
		}
	}
	return false
}

func matchStatus(code int, r Rule) bool {
	if len(r.StatusCodes) == 0 {
		return code >= 200 && code < 300
	}
	for _, s := range r.StatusCodes {
		if s == code {
			return true
		}
	}
	return false
}

func matchContentType(ctLower string, r Rule) bool {
	if len(r.ContentTypes) == 0 {
		return true
	}
	for _, ct := range r.ContentTypes {
		if strings.Contains(ctLower, ct) {
			return true
		}
	}
	return false
}

func trimBOMAndSpace(b []byte) []byte {
	s := b
	if bytes.HasPrefix(s, []byte{0xEF, 0xBB, 0xBF}) {
		s = s[3:]
	}
	return bytes.TrimLeft(s, " \t\r\n")
}

func matchBody(raw, trimmed []byte, r Rule) bool {
	if len(r.BodyPrefixes) == 0 && len(r.BodyContains) == 0 {
		return true
	}
	for _, p := range r.BodyPrefixes {
		if bytes.HasPrefix(trimmed, []byte(p)) {
			return true
		}
	}
	for _, c := range r.BodyContains {
		if bytes.Contains(raw, []byte(c)) {
			return true
		}
	}
	return false
}
