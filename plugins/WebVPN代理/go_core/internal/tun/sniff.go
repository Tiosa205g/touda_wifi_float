package tun

import (
	"bytes"
	"net"
	"strings"
)

// SniffTCPProtocol 从 TCP 连接首包字节嗅探是否为 TLS 或明文 HTTP，并尽可能提取域名 (SNI / Host)。
func SniffTCPProtocol(data []byte) (isTLS bool, sni string, isHTTP bool, httpHost string) {
	if len(data) == 0 {
		return false, "", false, ""
	}
	if data[0] == 0x16 {
		isTLS, sni = ParseTLSClientHelloSNI(data)
		if isTLS {
			return true, sni, false, ""
		}
	}
	if ok, host := ParseHTTPRequestHost(data); ok {
		return false, "", true, host
	}
	return false, "", false, ""
}

// ParseTLSClientHelloSNI 解析 TLS ClientHello 中的 Server Name Indication (SNI)。
// 即使 ClientHello 被分段仅收到部分字节，也能先识别出 isTLS=true。
func ParseTLSClientHelloSNI(data []byte) (bool, string) {
	if len(data) < 5 || data[0] != 0x16 {
		return false, ""
	}
	// TLS record version: major 0x03, minor 0x00..0x04
	if data[1] != 0x03 || data[2] > 0x04 {
		return false, ""
	}
	recLen := int(data[3])<<8 | int(data[4])
	if recLen < 4 {
		return false, ""
	}
	payload := data[5:]
	if len(payload) < 4 {
		return true, ""
	}
	// HandshakeType == 0x01 (ClientHello)
	if payload[0] != 0x01 {
		return false, ""
	}
	if len(payload) > recLen {
		payload = payload[:recLen]
	}
	// 跳过 HandshakeHeader (4B) + ClientVersion (2B) + Random (32B)
	pos := 4 + 2 + 32
	if len(payload) <= pos {
		return true, ""
	}
	// SessionID
	sessLen := int(payload[pos])
	pos += 1 + sessLen
	if len(payload) < pos+2 {
		return true, ""
	}
	// CipherSuites
	csLen := int(payload[pos])<<8 | int(payload[pos+1])
	pos += 2 + csLen
	if len(payload) < pos+1 {
		return true, ""
	}
	// CompressionMethods
	compLen := int(payload[pos])
	pos += 1 + compLen
	if len(payload) < pos+2 {
		return true, ""
	}
	// Extensions
	extLen := int(payload[pos])<<8 | int(payload[pos+1])
	pos += 2
	end := pos + extLen
	if end > len(payload) {
		end = len(payload)
	}
	for pos+4 <= end {
		extType := uint16(payload[pos])<<8 | uint16(payload[pos+1])
		eLen := int(payload[pos+2])<<8 | int(payload[pos+3])
		pos += 4
		if pos+eLen > end {
			break
		}
		if extType == 0x0000 && eLen >= 5 { // server_name
			listLen := int(payload[pos])<<8 | int(payload[pos+1])
			p := pos + 2
			listEnd := p + listLen
			if listEnd > pos+eLen {
				listEnd = pos + eLen
			}
			for p+3 <= listEnd {
				nameType := payload[p]
				nameLen := int(payload[p+1])<<8 | int(payload[p+2])
				p += 3
				if p+nameLen > listEnd {
					break
				}
				if nameType == 0x00 && nameLen > 0 {
					return true, strings.ToLower(strings.TrimSpace(string(payload[p : p+nameLen])))
				}
				p += nameLen
			}
		}
		pos += eLen
	}
	return true, ""
}

var httpMethodPrefixes = [][]byte{
	[]byte("GET "),
	[]byte("POST "),
	[]byte("HEAD "),
	[]byte("PUT "),
	[]byte("DELETE "),
	[]byte("OPTIONS "),
	[]byte("PATCH "),
	[]byte("TRACE "),
	[]byte("CONNECT "),
}

// ParseHTTPRequestHost 判断首包是否为明文 HTTP 请求，并尝试提取 Host 请求头（去除端口）。
func ParseHTTPRequestHost(data []byte) (bool, string) {
	matched := false
	for _, p := range httpMethodPrefixes {
		if len(data) >= len(p) && bytes.Equal(data[:len(p)], p) {
			matched = true
			break
		}
		// 即使只收到前几个字节（例如 "GET " 的前缀）
		if len(data) < len(p) && len(data) >= 3 && bytes.HasPrefix(p, data) {
			return true, ""
		}
	}
	if !matched {
		return false, ""
	}
	lines := strings.Split(string(data), "\n")
	for _, line := range lines[1:] {
		line = strings.TrimRight(line, "\r")
		if line == "" {
			break
		}
		if len(line) > 5 && strings.EqualFold(line[:5], "host:") {
			rawHost := strings.TrimSpace(line[5:])
			if h, _, err := net.SplitHostPort(rawHost); err == nil {
				return true, strings.Trim(strings.ToLower(h), "[]")
			}
			return true, strings.Trim(strings.ToLower(rawHost), "[]")
		}
	}
	return true, ""
}
