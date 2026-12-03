package logbuf

import (
	"bytes"
	"strings"
	"sync"
	"time"
)

// Entry 表示一条面向控制台实时日志窗口的日志记录。
type Entry struct {
	ID      uint64 `json:"id"`
	Time    string `json:"time"`
	Tag     string `json:"tag"`     // WEBVPN | DIRECT | WS | AUTH | CAMPUS | SYS
	Level   string `json:"level"`   // info | ok | warn | err
	Message string `json:"message"`
}

// Hub 线程安全地保存最近 N 条日志，并支持多个前端通过 SSE 实时订阅。
type Hub struct {
	mu      sync.RWMutex
	maxSize int
	nextID  uint64
	entries []Entry
	subs    map[chan Entry]struct{}
}

func NewHub(maxSize int) *Hub {
	if maxSize <= 0 {
		maxSize = 500
	}
	return &Hub{
		maxSize: maxSize,
		entries: make([]Entry, 0, maxSize),
		subs:    make(map[chan Entry]struct{}),
	}
}

func (h *Hub) Add(tag, level, message string) Entry {
	msg := strings.TrimRight(message, "\r\n")
	if msg == "" {
		return Entry{}
	}
	if tag == "" {
		tag = "SYS"
	}
	if level == "" {
		level = "info"
	}

	h.mu.Lock()
	h.nextID++
	e := Entry{
		ID:      h.nextID,
		Time:    time.Now().Format("15:04:05.000"),
		Tag:     tag,
		Level:   level,
		Message: msg,
	}
	if len(h.entries) >= h.maxSize {
		// 丢弃最旧一条（环形滑动）
		copy(h.entries, h.entries[1:])
		h.entries[len(h.entries)-1] = e
	} else {
		h.entries = append(h.entries, e)
	}
	for ch := range h.subs {
		select {
		case ch <- e:
		default:
			// 慢客户端直接跳过，绝不阻塞代理转发
		}
	}
	h.mu.Unlock()
	return e
}

func (h *Hub) Recent(limit int) []Entry {
	h.mu.RLock()
	defer h.mu.RUnlock()
	n := len(h.entries)
	if limit <= 0 || limit > n {
		limit = n
	}
	out := make([]Entry, limit)
	copy(out, h.entries[n-limit:])
	return out
}

func (h *Hub) Clear() {
	h.mu.Lock()
	h.entries = h.entries[:0]
	h.mu.Unlock()
}

// Subscribe 返回实时日志通道和取消订阅函数。
func (h *Hub) Subscribe() (<-chan Entry, func()) {
	ch := make(chan Entry, 128)
	h.mu.Lock()
	h.subs[ch] = struct{}{}
	h.mu.Unlock()

	cancel := func() {
		h.mu.Lock()
		if _, ok := h.subs[ch]; ok {
			delete(h.subs, ch)
			close(ch)
		}
		h.mu.Unlock()
	}
	return ch, cancel
}

// StdLogWriter 返回一个 io.Writer，可直接接入 Go 标准 log.SetOutput，
// 自动把后台 [启动]/[自动登录]/[保活告警]/[校园网登录] 等日志同步到实时窗口。
func (h *Hub) StdLogWriter() *stdLogWriter {
	return &stdLogWriter{hub: h}
}

type stdLogWriter struct {
	hub *Hub
}

func (w *stdLogWriter) Write(p []byte) (int, error) {
	lines := bytes.Split(p, []byte("\n"))
	for _, raw := range lines {
		line := strings.TrimSpace(string(raw))
		if line == "" {
			continue
		}
		// 去掉 Go std log 默认前缀 "2026/12/01 17:30:00 "
		if len(line) > 20 && line[4] == '/' && line[7] == '/' && line[10] == ' ' && line[19] == ' ' {
			line = strings.TrimSpace(line[20:])
		}
		tag := "SYS"
		level := "info"
		switch {
		case strings.Contains(line, "[自动登录]") || strings.Contains(line, "[保活"):
			tag = "AUTH"
		case strings.Contains(line, "[校园网"):
			tag = "CAMPUS"
		}
		switch {
		case strings.Contains(line, "失败") || strings.Contains(line, "错误") || strings.Contains(line, "异常"):
			level = "err"
		case strings.Contains(line, "告警") || strings.Contains(line, "过期") || strings.Contains(line, "未捕获"):
			level = "warn"
		case strings.Contains(line, "成功") || strings.Contains(line, "已启动") || strings.Contains(line, "[启动]"):
			level = "ok"
		}
		w.hub.Add(tag, level, line)
	}
	return len(p), nil
}
