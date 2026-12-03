package traffic

import (
	"fmt"
	"sync/atomic"
)

// Tracker 统计本机代理累计上下行流量（校园网流量查询已由主程序 Touda WiFi 接管）。
type Tracker struct {
	bytesUp   atomic.Int64
	bytesDown atomic.Int64
}

func NewTracker() *Tracker {
	return &Tracker{}
}

func (t *Tracker) AddUp(n int64)    { t.bytesUp.Add(n) }
func (t *Tracker) AddDown(n int64)  { t.bytesDown.Add(n) }
func (t *Tracker) BytesUp() int64   { return t.bytesUp.Load() }
func (t *Tracker) BytesDown() int64 { return t.bytesDown.Load() }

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
