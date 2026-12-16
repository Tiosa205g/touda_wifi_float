//go:build windows && amd64

package webvpnassets

import _ "embed"

// WintunDLL 嵌入官方签名版 Wintun (0.14.1 amd64) 驱动 DLL，开启 TUN 模式时按需释放，保持单文件运行体验。
//
//go:embed assets/wintun_amd64.dll
var WintunDLL []byte
