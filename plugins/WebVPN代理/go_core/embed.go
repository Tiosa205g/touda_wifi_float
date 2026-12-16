package webvpnassets

import _ "embed"

// ClashVergeOverrideJS 嵌入仓库根目录的 Clash Verge 全局扩展脚本，实现单文件直接分发。
//
//go:embed clash_verge_override.js
var ClashVergeOverrideJS []byte
