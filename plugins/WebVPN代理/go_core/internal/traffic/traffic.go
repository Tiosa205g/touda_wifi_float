package traffic

import (
	"fmt"
	"io"
	"sync/atomic"
)

// Snapshot 记录某一时刻的代理转发与直连透传累计字节快照。
type Snapshot struct {
	ProxyUpBytes   int64  `json:"proxy_up_bytes"`
	ProxyDownBytes int64  `json:"proxy_down_bytes"`
	ProxyUpText    string `json:"proxy_up_text"`
	ProxyDownText  string `json:"proxy_down_text"`

	DirectUpBytes   int64  `json:"direct_up_bytes"`
	DirectDownBytes int64  `json:"direct_down_bytes"`
	DirectUpText    string `json:"direct_up_text"`
	DirectDownText  string `json:"direct_down_text"`

	UpBytes   int64  `json:"up_bytes"`
	DownBytes int64  `json:"down_bytes"`
	UpText    string `json:"up_text"`
	DownText  string `json:"down_text"`
}

// Tracker 统计本机代理引擎累计上下行流量，区分 WebVPN 代理转发与直连透传。
type Tracker struct {
	proxyUp    atomic.Int64
	proxyDown  atomic.Int64
	directUp   atomic.Int64
	directDown atomic.Int64
}

func NewTracker() *Tracker {
	return &Tracker{}
}

func (t *Tracker) AddProxyUp(n int64) {
	if n > 0 {
		t.proxyUp.Add(n)
	}
}

func (t *Tracker) AddProxyDown(n int64) {
	if n > 0 {
		t.proxyDown.Add(n)
	}
}

func (t *Tracker) AddDirectUp(n int64) {
	if n > 0 {
		t.directUp.Add(n)
	}
}

func (t *Tracker) AddDirectDown(n int64) {
	if n > 0 {
		t.directDown.Add(n)
	}
}

// AddUp / AddDown 保留向后兼容，默认计入代理转发流量。
func (t *Tracker) AddUp(n int64)   { t.AddProxyUp(n) }
func (t *Tracker) AddDown(n int64) { t.AddProxyDown(n) }

func (t *Tracker) ProxyBytesUp() int64    { return t.proxyUp.Load() }
func (t *Tracker) ProxyBytesDown() int64  { return t.proxyDown.Load() }
func (t *Tracker) DirectBytesUp() int64   { return t.directUp.Load() }
func (t *Tracker) DirectBytesDown() int64 { return t.directDown.Load() }

// BytesUp / BytesDown 返回代理引擎总计上下行（WebVPN 转发 + 直连透传），兼容旧版调用方。
func (t *Tracker) BytesUp() int64   { return t.proxyUp.Load() + t.directUp.Load() }
func (t *Tracker) BytesDown() int64 { return t.proxyDown.Load() + t.directDown.Load() }

func (t *Tracker) Snapshot() Snapshot {
	pUp := t.proxyUp.Load()
	pDown := t.proxyDown.Load()
	dUp := t.directUp.Load()
	dDown := t.directDown.Load()
	totUp := pUp + dUp
	totDown := pDown + dDown
	return Snapshot{
		ProxyUpBytes:    pUp,
		ProxyDownBytes:  pDown,
		ProxyUpText:     FormatBytes(pUp),
		ProxyDownText:   FormatBytes(pDown),
		DirectUpBytes:   dUp,
		DirectDownBytes: dDown,
		DirectUpText:    FormatBytes(dUp),
		DirectDownText:  FormatBytes(dDown),
		UpBytes:         totUp,
		DownBytes:       totDown,
		UpText:          FormatBytes(totUp),
		DownText:        FormatBytes(totDown),
	}
}

// CopyWithCount 按块流式拷贝并在每次读取到数据后立即回调 onChunk，确保长连接也能实时统计速率。
func CopyWithCount(dst io.Writer, src io.Reader, buf []byte, onChunk func(int64)) (int64, error) {
	if len(buf) == 0 {
		buf = make([]byte, 16*1024)
	}
	var written int64
	for {
		nr, er := src.Read(buf)
		if nr > 0 {
			if onChunk != nil {
				onChunk(int64(nr))
			}
			nw, ew := dst.Write(buf[:nr])
			if nw > 0 {
				written += int64(nw)
			}
			if ew != nil {
				return written, ew
			}
			if nr != nw {
				return written, io.ErrShortWrite
			}
		}
		if er != nil {
			if er == io.EOF {
				return written, nil
			}
			return written, er
		}
	}
}

func FormatBytes(b int64) string {
	const (
		kb = 1024.0
		mb = 1024.0 * 1024.0
		gb = 1024.0 * 1024.0 * 1024.0
	)
	f := float64(b)
	switch {
	case f >= gb:
		return fmt.Sprintf("%.2f GB", f/gb)
	case f >= mb:
		return fmt.Sprintf("%.1f MB", f/mb)
	case f >= kb:
		return fmt.Sprintf("%.1f KB", f/kb)
	default:
		return fmt.Sprintf("%d B", b)
	}
}
