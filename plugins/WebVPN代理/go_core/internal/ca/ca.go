package ca

import (
	"crypto/ecdsa"
	"crypto/elliptic"
	"crypto/rand"
	"crypto/sha1"
	"crypto/tls"
	"crypto/x509"
	"crypto/x509/pkix"
	"encoding/hex"
	"encoding/pem"
	"fmt"
	"math/big"
	"net"
	"os"
	"path/filepath"
	"sort"
	"strings"
	"sync"
	"time"
)

const (
	RootCommonName = "STU WebVPN4All Local Root CA"
)

// Manager 管理每机独立的 Root CA 以及动态签发的目标域名叶子证书（带内存缓存）。
type Manager struct {
	certPath   string
	keyPath    string
	rootCert   *x509.Certificate
	rootKey    *ecdsa.PrivateKey
	rootPEM    []byte
	thumbprint string

	mu    sync.RWMutex
	cache map[string]*tls.Certificate

	winInstallMu     sync.Mutex
	winInstallCached bool
	winInstallVal    bool
	winInstallAt     time.Time
}

func (m *Manager) invalidateWinInstallCache() {
	m.winInstallMu.Lock()
	m.winInstallCached = false
	m.winInstallVal = false
	m.winInstallAt = time.Time{}
	m.winInstallMu.Unlock()
}

// NewManager 加载或首次生成本机独有的 Root CA（存放在 <dataDir>/ca/）。
func NewManager(dataDir string) (*Manager, error) {
	caDir := filepath.Join(dataDir, "ca")
	if err := os.MkdirAll(caDir, 0o700); err != nil {
		return nil, err
	}
	m := &Manager{
		certPath: filepath.Join(caDir, "stu-webvpn-ca.crt"),
		keyPath:  filepath.Join(caDir, "stu-webvpn-ca.key"),
		cache:    make(map[string]*tls.Certificate),
	}
	if err := m.loadOrCreateRoot(); err != nil {
		return nil, err
	}
	return m, nil
}

func (m *Manager) CertPath() string   { return m.certPath }
func (m *Manager) RootPEM() []byte    { return append([]byte(nil), m.rootPEM...) }
func (m *Manager) Thumbprint() string { return m.thumbprint }

func (m *Manager) loadOrCreateRoot() error {
	certPEM, err1 := os.ReadFile(m.certPath)
	keyPEM, err2 := os.ReadFile(m.keyPath)
	if err1 == nil && err2 == nil {
		if cert, key, err := parseRoot(certPEM, keyPEM); err == nil && time.Now().Before(cert.NotAfter.Add(-24*time.Hour)) {
			m.rootCert = cert
			m.rootKey = key
			m.rootPEM = certPEM
			sum := sha1.Sum(cert.Raw)
			m.thumbprint = strings.ToUpper(hex.EncodeToString(sum[:]))
			return nil
		}
	}

	// 生成本机独有的 ECDSA P-256 根证书（10 年有效）
	priv, err := ecdsa.GenerateKey(elliptic.P256(), rand.Reader)
	if err != nil {
		return err
	}
	serial, err := randomSerial()
	if err != nil {
		return err
	}
	now := time.Now()
	tmpl := &x509.Certificate{
		SerialNumber: serial,
		Subject: pkix.Name{
			CommonName:   RootCommonName,
			Organization: []string{"STU WebVPN4All"},
		},
		NotBefore:             now.Add(-24 * time.Hour),
		NotAfter:              now.AddDate(10, 0, 0),
		KeyUsage:              x509.KeyUsageCertSign | x509.KeyUsageCRLSign | x509.KeyUsageDigitalSignature,
		BasicConstraintsValid: true,
		IsCA:                  true,
		MaxPathLenZero:        true,
	}
	der, err := x509.CreateCertificate(rand.Reader, tmpl, tmpl, &priv.PublicKey, priv)
	if err != nil {
		return err
	}
	cert, err := x509.ParseCertificate(der)
	if err != nil {
		return err
	}
	keyDER, err := x509.MarshalECPrivateKey(priv)
	if err != nil {
		return err
	}
	certBytes := pem.EncodeToMemory(&pem.Block{Type: "CERTIFICATE", Bytes: der})
	keyBytes := pem.EncodeToMemory(&pem.Block{Type: "EC PRIVATE KEY", Bytes: keyDER})

	if err := os.WriteFile(m.certPath, certBytes, 0o644); err != nil {
		return err
	}
	if err := os.WriteFile(m.keyPath, keyBytes, 0o600); err != nil {
		return err
	}

	m.rootCert = cert
	m.rootKey = priv
	m.rootPEM = certBytes
	sum := sha1.Sum(cert.Raw)
	m.thumbprint = strings.ToUpper(hex.EncodeToString(sum[:]))
	return nil
}

func parseRoot(certPEM, keyPEM []byte) (*x509.Certificate, *ecdsa.PrivateKey, error) {
	cb, _ := pem.Decode(certPEM)
	kb, _ := pem.Decode(keyPEM)
	if cb == nil || kb == nil {
		return nil, nil, fmt.Errorf("invalid PEM")
	}
	cert, err := x509.ParseCertificate(cb.Bytes)
	if err != nil {
		return nil, nil, err
	}
	key, err := x509.ParseECPrivateKey(kb.Bytes)
	if err != nil {
		return nil, nil, err
	}
	return cert, key, nil
}

func randomSerial() (*big.Int, error) {
	limit := new(big.Int).Lsh(big.NewInt(1), 128)
	return rand.Int(rand.Reader, limit)
}

// GetCertificate 动态签发（并缓存）目标 host（支持域名或 IP）的 TLS 证书。
func (m *Manager) GetCertificate(host string) (*tls.Certificate, error) {
	return m.GetCertificateForHosts(host)
}

// GetCertificateForHosts 动态签发包含多个 SAN（同时兼容 IP 直连与 SNI 域名）的叶子证书。
func (m *Manager) GetCertificateForHosts(hosts ...string) (*tls.Certificate, error) {
	seen := make(map[string]bool)
	var cleanHosts []string
	for _, raw := range hosts {
		h := strings.Trim(strings.ToLower(strings.TrimSpace(raw)), "[]")
		if h == "" || seen[h] {
			continue
		}
		seen[h] = true
		cleanHosts = append(cleanHosts, h)
	}
	if len(cleanHosts) == 0 {
		cleanHosts = []string{"localhost"}
	}
	// 优先选域名作为 CommonName
	cn := cleanHosts[0]
	for _, h := range cleanHosts {
		if net.ParseIP(h) == nil {
			cn = h
			break
		}
	}
	cacheKeyParts := append([]string(nil), cleanHosts...)
	sort.Strings(cacheKeyParts)
	cacheKey := strings.Join(cacheKeyParts, "|")

	m.mu.RLock()
	if cached, ok := m.cache[cacheKey]; ok {
		m.mu.RUnlock()
		return cached, nil
	}
	m.mu.RUnlock()

	priv, err := ecdsa.GenerateKey(elliptic.P256(), rand.Reader)
	if err != nil {
		return nil, err
	}
	serial, err := randomSerial()
	if err != nil {
		return nil, err
	}
	now := time.Now()
	tmpl := &x509.Certificate{
		SerialNumber: serial,
		Subject: pkix.Name{
			CommonName:   cn,
			Organization: []string{"STU WebVPN4All"},
		},
		NotBefore:             now.Add(-24 * time.Hour),
		NotAfter:              now.AddDate(1, 0, 0),
		KeyUsage:              x509.KeyUsageDigitalSignature,
		ExtKeyUsage:           []x509.ExtKeyUsage{x509.ExtKeyUsageServerAuth},
		BasicConstraintsValid: true,
	}
	for _, h := range cleanHosts {
		if ip := net.ParseIP(h); ip != nil {
			tmpl.IPAddresses = append(tmpl.IPAddresses, ip)
		} else {
			tmpl.DNSNames = append(tmpl.DNSNames, h)
		}
	}

	der, err := x509.CreateCertificate(rand.Reader, tmpl, m.rootCert, &priv.PublicKey, m.rootKey)
	if err != nil {
		return nil, err
	}
	leaf := &tls.Certificate{
		Certificate: [][]byte{der, m.rootCert.Raw},
		PrivateKey:  priv,
	}

	m.mu.Lock()
	// 上限保护，避免长期运行叶子证书与私钥缓存无限增长
	if len(m.cache) >= 256 {
		m.cache = make(map[string]*tls.Certificate, 64)
	}
	m.cache[cacheKey] = leaf
	m.mu.Unlock()
	return leaf, nil
}
