package traffic

import (
	"bytes"
	"io"
	"testing"
)

func TestTrackerSplitAndTotals(t *testing.T) {
	tr := NewTracker()
	tr.AddProxyUp(100)
	tr.AddProxyDown(2048)
	tr.AddDirectUp(50)
	tr.AddDirectDown(512)
	// 忽略非正数
	tr.AddProxyUp(-10)
	tr.AddDirectDown(0)

	if tr.ProxyBytesUp() != 100 || tr.ProxyBytesDown() != 2048 {
		t.Fatalf("unexpected proxy bytes: up=%d down=%d", tr.ProxyBytesUp(), tr.ProxyBytesDown())
	}
	if tr.DirectBytesUp() != 50 || tr.DirectBytesDown() != 512 {
		t.Fatalf("unexpected direct bytes: up=%d down=%d", tr.DirectBytesUp(), tr.DirectBytesDown())
	}
	if tr.BytesUp() != 150 || tr.BytesDown() != 2560 {
		t.Fatalf("unexpected total bytes: up=%d down=%d", tr.BytesUp(), tr.BytesDown())
	}

	// 向后兼容 AddUp / AddDown 默认计入代理流量
	tr.AddUp(25)
	tr.AddDown(75)
	if tr.ProxyBytesUp() != 125 || tr.ProxyBytesDown() != 2123 {
		t.Fatalf("AddUp/AddDown compat mismatch: up=%d down=%d", tr.ProxyBytesUp(), tr.ProxyBytesDown())
	}

	snap := tr.Snapshot()
	if snap.ProxyUpBytes != 125 || snap.DirectUpBytes != 50 || snap.UpBytes != 175 {
		t.Fatalf("unexpected snapshot: %+v", snap)
	}
	if snap.ProxyDownText != FormatBytes(2123) || snap.DirectDownText != "512 B" {
		t.Fatalf("unexpected formatted text: %+v", snap)
	}
}

type chunkedReader struct {
	chunks [][]byte
	idx    int
}

func (c *chunkedReader) Read(p []byte) (int, error) {
	if c.idx >= len(c.chunks) {
		return 0, io.EOF
	}
	n := copy(p, c.chunks[c.idx])
	c.idx++
	return n, nil
}

func TestCopyWithCountReportsPerChunk(t *testing.T) {
	src := &chunkedReader{chunks: [][]byte{[]byte("hello"), []byte(" "), []byte("world!")}}
	var dst bytes.Buffer
	var seen []int64
	n, err := CopyWithCount(&dst, src, make([]byte, 16), func(k int64) {
		seen = append(seen, k)
	})
	if err != nil {
		t.Fatalf("CopyWithCount error: %v", err)
	}
	if n != 12 || dst.String() != "hello world!" {
		t.Fatalf("unexpected copy result: n=%d dst=%q", n, dst.String())
	}
	if len(seen) != 3 || seen[0] != 5 || seen[1] != 1 || seen[2] != 6 {
		t.Fatalf("expected per-chunk callbacks [5 1 6], got %v", seen)
	}
}
