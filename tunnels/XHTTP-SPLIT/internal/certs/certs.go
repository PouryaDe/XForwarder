// Package certs generates internal mTLS certificates and optional fallback self-signed certs.
package certs

import (
	"crypto/ecdsa"
	"crypto/elliptic"
	"crypto/rand"
	"crypto/x509"
	"crypto/x509/pkix"
	"encoding/pem"
	"fmt"
	"math/big"
	"net"
	"os"
	"path/filepath"
	"strings"
	"time"
)

func randomSerial() (*big.Int, error) {
	limit := new(big.Int).Lsh(big.NewInt(1), 128)
	return rand.Int(rand.Reader, limit)
}

func writePEM(path string, blockType string, der []byte, mode os.FileMode) error {
	data := pem.EncodeToMemory(&pem.Block{Type: blockType, Bytes: der})
	return os.WriteFile(path, data, mode)
}

func writeECKeyPEM(path string, key *ecdsa.PrivateKey) error {
	der, err := x509.MarshalECPrivateKey(key)
	if err != nil {
		return err
	}
	return writePEM(path, "EC PRIVATE KEY", der, 0o600)
}

// GenerateLinkBundle creates an ECDSA P-256 CA plus signed exit and upload mTLS certs.
func GenerateLinkBundle(outDir, serverName, exitIP string) error {
	if strings.TrimSpace(serverName) == "" {
		serverName = "xhttp-exit.internal"
	}
	if err := os.MkdirAll(outDir, 0o700); err != nil {
		return err
	}

	now := time.Now().Add(-5 * time.Minute)
	expiry := now.Add(5 * 365 * 24 * time.Hour)

	caKey, err := ecdsa.GenerateKey(elliptic.P256(), rand.Reader)
	if err != nil {
		return err
	}
	caSerial, err := randomSerial()
	if err != nil {
		return err
	}
	caTmpl := &x509.Certificate{
		SerialNumber:          caSerial,
		Subject:               pkix.Name{CommonName: "XForwarder XHTTP Internal CA"},
		NotBefore:             now,
		NotAfter:              expiry,
		KeyUsage:              x509.KeyUsageCertSign | x509.KeyUsageCRLSign,
		BasicConstraintsValid: true,
		IsCA:                  true,
		MaxPathLenZero:        true,
	}
	caDER, err := x509.CreateCertificate(rand.Reader, caTmpl, caTmpl, &caKey.PublicKey, caKey)
	if err != nil {
		return err
	}
	if err := writePEM(filepath.Join(outDir, "link-ca.pem"), "CERTIFICATE", caDER, 0o644); err != nil {
		return err
	}

	// Exit server certificate (ServerAuth)
	exitKey, err := ecdsa.GenerateKey(elliptic.P256(), rand.Reader)
	if err != nil {
		return err
	}
	exitSerial, err := randomSerial()
	if err != nil {
		return err
	}
	exitNames := []string{serverName}
	if serverName != "xhttp-exit.internal" {
		exitNames = append(exitNames, "xhttp-exit.internal")
	}
	if serverName != "xhttp-upload.internal" {
		exitNames = append(exitNames, "xhttp-upload.internal")
	}
	exitTmpl := &x509.Certificate{
		SerialNumber: exitSerial,
		Subject:      pkix.Name{CommonName: serverName},
		NotBefore:    now,
		NotAfter:     expiry,
		KeyUsage:     x509.KeyUsageDigitalSignature | x509.KeyUsageKeyEncipherment,
		ExtKeyUsage:  []x509.ExtKeyUsage{x509.ExtKeyUsageServerAuth, x509.ExtKeyUsageClientAuth},
		DNSNames:     exitNames,
	}
	if ip := net.ParseIP(strings.TrimSpace(exitIP)); ip != nil {
		exitTmpl.IPAddresses = []net.IP{ip}
	}
	exitDER, err := x509.CreateCertificate(rand.Reader, exitTmpl, caTmpl, &exitKey.PublicKey, caKey)
	if err != nil {
		return err
	}
	if err := writePEM(filepath.Join(outDir, "exit-cert.pem"), "CERTIFICATE", exitDER, 0o644); err != nil {
		return err
	}
	if err := writeECKeyPEM(filepath.Join(outDir, "exit-key.pem"), exitKey); err != nil {
		return err
	}

	// Upload client certificate (ClientAuth)
	upKey, err := ecdsa.GenerateKey(elliptic.P256(), rand.Reader)
	if err != nil {
		return err
	}
	upSerial, err := randomSerial()
	if err != nil {
		return err
	}
	upTmpl := &x509.Certificate{
		SerialNumber: upSerial,
		Subject:      pkix.Name{CommonName: "xhttp-upload.internal"},
		NotBefore:    now,
		NotAfter:     expiry,
		KeyUsage:     x509.KeyUsageDigitalSignature | x509.KeyUsageKeyEncipherment,
		ExtKeyUsage:  []x509.ExtKeyUsage{x509.ExtKeyUsageClientAuth, x509.ExtKeyUsageServerAuth},
		DNSNames:     exitNames,
	}
	upDER, err := x509.CreateCertificate(rand.Reader, upTmpl, caTmpl, &upKey.PublicKey, caKey)
	if err != nil {
		return err
	}
	if err := writePEM(filepath.Join(outDir, "upload-cert.pem"), "CERTIFICATE", upDER, 0o644); err != nil {
		return err
	}
	if err := writeECKeyPEM(filepath.Join(outDir, "upload-key.pem"), upKey); err != nil {
		return err
	}
	return nil
}

// GenerateSelfSignedPublic generates a fallback ECDSA P-256 certificate for testing or initial bring-up.
func GenerateSelfSignedPublic(certPath, keyPath, domain string) error {
	if err := os.MkdirAll(filepath.Dir(certPath), 0o700); err != nil {
		return err
	}
	if err := os.MkdirAll(filepath.Dir(keyPath), 0o700); err != nil {
		return err
	}
	priv, err := ecdsa.GenerateKey(elliptic.P256(), rand.Reader)
	if err != nil {
		return err
	}
	serial, err := randomSerial()
	if err != nil {
		return err
	}
	host := strings.TrimSpace(domain)
	if host == "" {
		host = "localhost"
	}
	now := time.Now().Add(-5 * time.Minute)
	tmpl := &x509.Certificate{
		SerialNumber: serial,
		Subject:      pkix.Name{CommonName: host},
		NotBefore:    now,
		NotAfter:     now.Add(365 * 24 * time.Hour),
		KeyUsage:     x509.KeyUsageDigitalSignature | x509.KeyUsageKeyEncipherment,
		ExtKeyUsage:  []x509.ExtKeyUsage{x509.ExtKeyUsageServerAuth},
	}
	if ip := net.ParseIP(host); ip != nil {
		tmpl.IPAddresses = []net.IP{ip}
	} else {
		tmpl.DNSNames = []string{host}
	}
	der, err := x509.CreateCertificate(rand.Reader, tmpl, tmpl, &priv.PublicKey, priv)
	if err != nil {
		return err
	}
	if err := writePEM(certPath, "CERTIFICATE", der, 0o644); err != nil {
		return fmt.Errorf("write cert: %w", err)
	}
	if err := writeECKeyPEM(keyPath, priv); err != nil {
		return fmt.Errorf("write key: %w", err)
	}
	return nil
}
