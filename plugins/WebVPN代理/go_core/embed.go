package webvpnassets

import _ "embed"

// ClashVergeOverrideJS 嵌入仓库根目录的 Clash Verge 全局扩展脚本，实现单文件 exe 直接分发。
//
//go:embed clash_verge_override.js
var ClashVergeOverrideJS []byte

// WintunDLL 嵌入官方签名版 Wintun (0.14.1 amd64) 驱动 DLL，开启 TUN 模式时按需释放，保持单文件运行体验。
//
//go:embed assets/wintun_amd64.dll
var WintunDLL []byte
