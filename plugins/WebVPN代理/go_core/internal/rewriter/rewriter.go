package rewriter

import (
	"fmt"
	"net/url"
	"regexp"
	"strconv"
	"strings"
)

const (
	DefaultBaseDomain = "webvpn.stu.edu.cn"
	DefaultWebVPNPort = 8118
)

var (
	// 匹配深信服向 HTML 注入的 /sf-webproxy/... 脚本标签
	sfScriptRe = regexp.MustCompile(`(?is)<script\b[^>]*\bsrc\s*=\s*(?:"[^"]*/sf-webproxy/[^"]*"|'[^']*/sf-webproxy/[^']*'|/sf-webproxy/[^\s>]+)[^>]*>\s*</script>`)

	// 匹配 Web Worker 中可能被注入的 importScripts('/sf-webproxy/...')
	sfImportScriptsRe = regexp.MustCompile(`(?i)importScripts\s*\([^)]*/sf-webproxy/[^)]*\)\s*;?`)

	// 检测深信服改写 JS 后引入的全局包装函数调用
	sfJSWrapperRe = regexp.MustCompile(`\b(?:proxyLoc|proxyLocation|proxyTargetWindow|proxyDomain|proxyEval|proxyIframe|proxyUrl|proxyContent|proxyHTMLContent)\s*\(`)

	// 匹配 Set-Cookie 中的 Domain 属性
	setCookieDomainRe = regexp.MustCompile(`(?i)(;\s*domain\s*=\s*)([^;\s]+)`)

	// 匹配端口后缀 -<port>-p
	portSuffixRe = regexp.MustCompile(`-(\d+)-p$`)

	// 默认 WebVPN URL 还原正则
	defaultWebVPNURLRe = buildWebVPNURLRe(DefaultBaseDomain, DefaultWebVPNPort)

	// 深信服正则误吞语句关键字列表（例如把 if(cond)(expr).postMessage 错写成 proxyTargetWindow(if(cond)(expr)).postMessage）
	brokenStmtFuncs = []string{"proxyTargetWindow(", "proxyLoc(", "proxyDomain(", "proxyIframe("}
	jsStmtKeywords  = []string{
		"if", "else", "return", "throw", "while", "for", "do",
		"switch", "try", "catch", "finally", "var", "let", "const", "case",
	}
)

// SFNoopShimJS 在原始域名下安全替代深信服 web_proxy.js 的极简无副作用兼容垫片（与官方签名一致）。
const SFNoopShimJS = `(function(g){if(g.__stuWebvpnShim)return;g.__stuWebvpnShim=1;` +
	`g.proxyLoc=function(x){return x;};` +
	`g.proxyLocation=function(t){if(t&&typeof t==="object"){` +
	`try{if(t.location&&typeof t.location==="object"&&"href"in t.location)return t.location;}catch(e){}` +
	`return{get href(){return t.location;},set href(v){t.location=v;}};}return t;};` +
	`g.proxyTargetWindow=function(w){return w;};` +
	`g.proxyDomain=function(d){return d;};` +
	`g.proxyIframe=function(f){return f;};` +
	`g.proxyEval=function(c){return (0,eval)(c);};` +
	`g.proxyUrl=function(u){return u;};` +
	`g.proxyContent=function(c){return c;};` +
	`g.proxyHTMLContent=function(c){return c;};` +
	`g.revertUrl=function(u){return u;};` +
	`g.revertContent=function(c){return c;};` +
	`})(typeof globalThis!=="undefined"?globalThis:self);`

type DecodedTarget struct {
	Scheme string
	Host   string
	Port   int // 0 表示默认端口
}

func (d DecodedTarget) Netloc() string {
	if d.Port > 0 {
		return fmt.Sprintf("%s:%d", d.Host, d.Port)
	}
	return d.Host
}

func (d DecodedTarget) Origin() string {
	return d.Scheme + "://" + d.Netloc()
}

func IsDefaultPort(scheme string, port int) bool {
	if port <= 0 {
		return true
	}
	switch strings.ToLower(scheme) {
	case "http", "ws":
		return port == 80
	case "https", "wss":
		return port == 443
	default:
		return false
	}
}

// EncodeHost 按深信服官方规则将 (host, scheme, port) 编码为泛域名（不含 :8118）。
func EncodeHost(host, scheme string, port int, baseDomain string) string {
	if baseDomain == "" {
		baseDomain = DefaultBaseDomain
	}
	h := strings.Trim(strings.ToLower(strings.TrimSpace(host)), "[]")
	baseLower := strings.ToLower(baseDomain)
	if h == baseLower || strings.HasSuffix(h, "."+baseLower) {
		return h
	}

	// 官方顺序：先 '-' -> '--'，再 '.' -> '-'
	encoded := strings.ReplaceAll(strings.ReplaceAll(h, "-", "--"), ".", "-")
	if port > 0 && !IsDefaultPort(scheme, port) {
		encoded += fmt.Sprintf("-%d-p", port)
	}
	s := strings.ToLower(scheme)
	if s == "https" || s == "wss" {
		encoded += "-s"
	}
	return encoded + "." + baseLower
}

// DecodeHost 将深信服泛域名无损还原为原始 (scheme, host, port)。
func DecodeHost(webvpnHost, baseDomain string, websocket bool) (DecodedTarget, bool) {
	if baseDomain == "" {
		baseDomain = DefaultBaseDomain
	}
	h := strings.ToLower(strings.TrimSpace(webvpnHost))
	suffix := "." + strings.ToLower(baseDomain)
	if !strings.HasSuffix(h, suffix) {
		return DecodedTarget{}, false
	}
	sub := strings.TrimSuffix(h, suffix)
	if sub == "" || strings.Contains(sub, ".") {
		return DecodedTarget{}, false
	}

	isSecure := strings.HasSuffix(sub, "-s")
	if isSecure {
		sub = strings.TrimSuffix(sub, "-s")
	}

	port := 0
	if m := portSuffixRe.FindStringSubmatchIndex(sub); m != nil {
		if p, err := strconv.Atoi(sub[m[2]:m[3]]); err == nil {
			port = p
		}
		sub = sub[:m[0]]
	}

	// 逆向还原：'--' -> \x00 -> '-' 变 '.' -> \x00 变 '-'
	origHost := strings.ReplaceAll(strings.ReplaceAll(strings.ReplaceAll(sub, "--", "\x00"), "-", "."), "\x00", "-")
	if origHost == "" {
		return DecodedTarget{}, false
	}

	scheme := "http"
	if websocket {
		if isSecure {
			scheme = "wss"
		} else {
			scheme = "ws"
		}
	} else if isSecure {
		scheme = "https"
	}
	if IsDefaultPort(scheme, port) {
		port = 0
	}
	return DecodedTarget{Scheme: scheme, Host: origHost, Port: port}, true
}

// EncodeURL 将完整 http(s)/ws(s) URL 编码为 WebVPN URL（用于 Referer / Origin）。
func EncodeURL(rawURL, baseDomain string, webvpnPort int) string {
	if baseDomain == "" {
		baseDomain = DefaultBaseDomain
	}
	if webvpnPort <= 0 {
		webvpnPort = DefaultWebVPNPort
	}
	u, err := url.Parse(rawURL)
	if err != nil || u.Hostname() == "" {
		return rawURL
	}
	scheme := strings.ToLower(u.Scheme)
	if scheme != "http" && scheme != "https" && scheme != "ws" && scheme != "wss" {
		return rawURL
	}
	hostLower := strings.ToLower(u.Hostname())
	baseLower := strings.ToLower(baseDomain)
	if hostLower == baseLower || strings.HasSuffix(hostLower, "."+baseLower) {
		return rawURL
	}
	port := 0
	if pStr := u.Port(); pStr != "" {
		if p, err := strconv.Atoi(pStr); err == nil {
			port = p
		}
	}
	encodedHost := EncodeHost(hostLower, scheme, port, baseLower)
	outScheme := "http"
	if scheme == "ws" || scheme == "wss" {
		outScheme = "ws"
	}
	u.Scheme = outScheme
	u.Host = fmt.Sprintf("%s:%d", encodedHost, webvpnPort)
	return u.String()
}

func buildWebVPNURLRe(baseDomain string, webvpnPort int) *regexp.Regexp {
	escaped := regexp.QuoteMeta(baseDomain)
	pattern := fmt.Sprintf(`(?i)((?:https?|wss?)://|//)([a-z0-9-]+)\.%s(?::%d)?`, escaped, webvpnPort)
	return regexp.MustCompile(pattern)
}

// DecodeURLsInText 将 Location / HTML / CSS / JS 中的 WebVPN 链接还原回原始链接。
func DecodeURLsInText(text, baseDomain string, webvpnPort int) string {
	if baseDomain == "" {
		baseDomain = DefaultBaseDomain
	}
	if webvpnPort <= 0 {
		webvpnPort = DefaultWebVPNPort
	}
	if !strings.Contains(strings.ToLower(text), strings.ToLower(baseDomain)) {
		return text
	}
	re := defaultWebVPNURLRe
	if baseDomain != DefaultBaseDomain || webvpnPort != DefaultWebVPNPort {
		re = buildWebVPNURLRe(baseDomain, webvpnPort)
	}
	return re.ReplaceAllStringFunc(text, func(m string) string {
		sub := re.FindStringSubmatch(m)
		if len(sub) < 3 {
			return m
		}
		proto := sub[1]
		label := sub[2]
		isWS := strings.HasPrefix(strings.ToLower(proto), "ws")
		dec, ok := DecodeHost(label+"."+baseDomain, baseDomain, isWS)
		if !ok {
			return m
		}
		if proto == "//" {
			return "//" + dec.Netloc()
		}
		return dec.Origin()
	})
}

func isIdentChar(b byte) bool {
	return (b >= 'a' && b <= 'z') || (b >= 'A' && b <= 'Z') || (b >= '0' && b <= '9') || b == '_' || b == '$' || b == '.'
}

func startsWithStmtKeyword(s string) bool {
	trimmed := strings.TrimLeft(s, " \t\r\n")
	for _, kw := range jsStmtKeywords {
		if strings.HasPrefix(trimmed, kw) {
			if len(trimmed) == len(kw) {
				return true
			}
			next := trimmed[len(kw)]
			if !((next >= 'a' && next <= 'z') || (next >= 'A' && next <= 'Z') || (next >= '0' && next <= '9') || next == '_' || next == '$') {
				return true
			}
		}
	}
	return false
}

func findMatchingParen(text string, openIdx int) int {
	depth := 0
	var inStr byte
	for i := openIdx; i < len(text); i++ {
		ch := text[i]
		if inStr != 0 {
			if ch == '\\' {
				i++
				continue
			}
			if ch == inStr {
				inStr = 0
			}
			continue
		}
		switch ch {
		case '\'', '"', '`':
			inStr = ch
		case '(':
			depth++
		case ')':
			depth--
			if depth == 0 {
				return i
			}
		}
	}
	return -1
}

// RepairSangforJSSyntax 修复深信服正则把 if/return 等 JS 语句误吞进 proxyTargetWindow(...) 括号导致的 SyntaxError。
func RepairSangforJSSyntax(text string) string {
	if !strings.Contains(text, "proxy") {
		return text
	}
	out := text
	for pass := 0; pass < 5; pass++ {
		var sb strings.Builder
		changed := false
		i := 0
		n := len(out)
		for i < n {
			matchedLen := 0
			if out[i] == 'p' && (i == 0 || !isIdentChar(out[i-1])) {
				for _, fn := range brokenStmtFuncs {
					if strings.HasPrefix(out[i:], fn) {
						matchedLen = len(fn)
						break
					}
				}
			}
			if matchedLen > 0 {
				openIdx := i + matchedLen - 1
				if startsWithStmtKeyword(out[openIdx+1:]) {
					closeIdx := findMatchingParen(out, openIdx)
					if closeIdx != -1 {
						sb.WriteString(out[openIdx+1 : closeIdx])
						i = closeIdx + 1
						changed = true
						continue
					}
				}
			}
			sb.WriteByte(out[i])
			i++
		}
		if !changed {
			break
		}
		out = sb.String()
	}
	return out
}

// StripSFInjectedScripts 移除 /sf-webproxy/ 脚本并在首个位置注入极简无副作用垫片。
func StripSFInjectedScripts(htmlText string, injectShim bool) string {
	if !strings.Contains(htmlText, "/sf-webproxy/") {
		return htmlText
	}
	if !injectShim {
		return sfScriptRe.ReplaceAllString(htmlText, "")
	}
	inserted := false
	return sfScriptRe.ReplaceAllStringFunc(htmlText, func(_ string) string {
		if !inserted {
			inserted = true
			return "<script>" + SFNoopShimJS + "</script>"
		}
		return ""
	})
}

// CleanHTMLResponse 完整清理 HTML：替换深信服注入脚本为垫片 + 修复内联脚本语法 + 还原链接。
func CleanHTMLResponse(htmlText, baseDomain string, webvpnPort int) string {
	cleaned := StripSFInjectedScripts(htmlText, true)
	cleaned = RepairSangforJSSyntax(cleaned)
	cleaned = DecodeURLsInText(cleaned, baseDomain, webvpnPort)
	return cleaned
}

// CleanJSResponse 完整清理 JS（含 Web Worker）：修复语法 + 还原链接 + 按需注入兼容垫片。
func CleanJSResponse(jsText, baseDomain string, webvpnPort int) string {
	cleaned := jsText
	if strings.Contains(cleaned, "/sf-webproxy/") {
		cleaned = sfImportScriptsRe.ReplaceAllString(cleaned, "")
	}
	cleaned = RepairSangforJSSyntax(cleaned)
	cleaned = DecodeURLsInText(cleaned, baseDomain, webvpnPort)
	if sfJSWrapperRe.MatchString(cleaned) && !strings.Contains(cleaned, "__stuWebvpnShim") {
		cleaned = SFNoopShimJS + "\n" + cleaned
	}
	return cleaned
}

// InjectTWFIDCookie 合并多条 Cookie 请求头（以 "; " 分隔，兼容 HTTP/2 拆分）并注入 TWFID。
func InjectTWFIDCookie(cookieHeaders []string, twfid string) string {
	val := strings.TrimSpace(twfid)
	if strings.HasPrefix(strings.ToUpper(val), "TWFID=") {
		val = strings.TrimSpace(val[6:])
	}
	var parts []string
	for _, hdr := range cookieHeaders {
		for _, item := range strings.Split(hdr, ";") {
			p := strings.TrimSpace(item)
			if p == "" {
				continue
			}
			k, _, _ := strings.Cut(p, "=")
			if strings.EqualFold(strings.TrimSpace(k), "TWFID") {
				continue
			}
			parts = append(parts, p)
		}
	}
	if val != "" {
		parts = append(parts, "TWFID="+val)
	}
	return strings.Join(parts, "; ")
}

// RewriteSetCookieHeader 还原深信服改写的 Set-Cookie 头（拆分 _-_<domain> 并恢复 Domain）。
func RewriteSetCookieHeader(setCookie, baseDomain string) string {
	if baseDomain == "" {
		baseDomain = DefaultBaseDomain
	}
	if !strings.Contains(setCookie, "=") {
		return setCookie
	}
	kvPart := setCookie
	attrsPart := ""
	if semi := strings.IndexByte(setCookie, ';'); semi >= 0 {
		kvPart = setCookie[:semi]
		attrsPart = setCookie[semi:]
	}
	name, val, _ := strings.Cut(kvPart, "=")
	nameTrimmed := strings.TrimSpace(name)

	if origName, origDomain, ok := strings.Cut(nameTrimmed, "_-_"); ok {
		kvPart = origName + "=" + val
		if origDomain != "" {
			if setCookieDomainRe.MatchString(attrsPart) {
				attrsPart = setCookieDomainRe.ReplaceAllString(attrsPart, "${1}"+origDomain)
			} else {
				attrsPart += "; Domain=" + origDomain
			}
		}
		return kvPart + attrsPart
	}

	baseLower := strings.ToLower(baseDomain)
	attrsPart = setCookieDomainRe.ReplaceAllStringFunc(attrsPart, func(m string) string {
		sub := setCookieDomainRe.FindStringSubmatch(m)
		if len(sub) < 3 {
			return m
		}
		dom := strings.ToLower(strings.TrimLeft(strings.TrimSpace(sub[2]), "."))
		if dom == baseLower || strings.HasSuffix(dom, "."+baseLower) {
			return ""
		}
		return m
	})
	return kvPart + attrsPart
}

// IsWebVPNLoginRedirect 判断响应是否为深信服会话过期 302 登录跳转。
func IsWebVPNLoginRedirect(statusCode int, location, serverHeader, baseDomain string) bool {
	if baseDomain == "" {
		baseDomain = DefaultBaseDomain
	}
	if statusCode != 301 && statusCode != 302 && statusCode != 303 && statusCode != 307 {
		return false
	}
	if location == "" {
		return false
	}
	locLower := strings.ToLower(location)
	baseLower := strings.ToLower(baseDomain)
	if strings.Contains(locLower, "://"+baseLower) && strings.Contains(locLower, "redirect_uri=") {
		return true
	}
	if strings.Contains(strings.ToLower(serverHeader), "sangine") && strings.Contains(locLower, baseLower) {
		return true
	}
	return false
}
