//go:build !windows || !amd64

package webvpnassets

// WintunDLL 在非 Windows amd64 平台为空占位，不嵌入驱动 DLL。
var WintunDLL []byte
