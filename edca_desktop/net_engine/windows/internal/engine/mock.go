package engine

import (
	"context"
	"fmt"
	"net"
	"net/http"
	"sync"
	"time"
)

// MockEngine provides a loopback-only simulated transport for offline CI/unit testing.
// It is always clearly flagged with Mode="mock" and Simulated=true.
type MockEngine struct {
	cfg Config

	mu         sync.RWMutex
	httpServer *http.Server
	listener   net.Listener
	status     Status
}

// NewMockEngine constructs a simulated engine for local verification without Tailscale login.
func NewMockEngine(cfg Config) (*MockEngine, error) {
	stateDir, err := ensureStateDir(cfg.StateDir)
	if err != nil {
		return nil, err
	}
	cfg.StateDir = stateDir
	if cfg.Hostname == "" {
		cfg.Hostname = "edca-desktop-mock"
	}
	return &MockEngine{
		cfg: cfg,
		status: Status{
			State:        "stopped",
			Mode:         "mock",
			BackendState: "Stopped",
			Hostname:     cfg.Hostname,
			TailscaleIPs: []string{},
			ControlURL:   cfg.ControlURL,
			ProtoPort:    cfg.ProtoPort,
			StateDir:     cfg.StateDir,
			Peers:        []PeerInfo{},
			UpdatedAt:    time.Now().UTC().Format(time.RFC3339),
		},
	}, nil
}

func (m *MockEngine) Start(_ context.Context) error {
	m.mu.Lock()
	defer m.mu.Unlock()
	if m.httpServer != nil {
		return nil
	}
	bindPort := m.cfg.ProtoPort
	if bindPort <= 0 {
		bindPort = 0
	}
	ln, err := net.Listen("tcp", fmt.Sprintf("127.0.0.1:%d", bindPort))
	if err != nil {
		return err
	}
	actualPort := ln.Addr().(*net.TCPAddr).Port
	srv := &http.Server{
		Handler:           BuildProtoHandler(m.cfg.Hostname, "mock"),
		ReadHeaderTimeout: 5 * time.Second,
	}
	m.listener = ln
	m.httpServer = srv
	m.status.State = "running"
	m.status.BackendState = "Running"
	m.status.ProtoPort = actualPort
	m.status.SelfDNSName = fmt.Sprintf("%s.mock.local.", m.cfg.Hostname)
	m.status.TailscaleIPs = []string{"127.0.0.1"}
	m.status.Peers = []PeerInfo{
		{
			ID:          "mock-self",
			Hostname:    m.cfg.Hostname,
			DNSName:     m.status.SelfDNSName,
			TailscaleIP: []string{"127.0.0.1"},
			Online:      true,
			OS:          "windows-mock",
		},
		{
			ID:          "mock-android-peer",
			Hostname:    "edca-mobile-mock",
			DNSName:     "edca-mobile-mock.mock.local.",
			TailscaleIP: []string{"100.64.0.99"},
			Online:      true,
			OS:          "android-mock",
		},
	}
	m.status.UpdatedAt = time.Now().UTC().Format(time.RFC3339)
	go func() { _ = srv.Serve(ln) }()
	return nil
}

func (m *MockEngine) Stop(ctx context.Context) error {
	m.mu.Lock()
	srv := m.httpServer
	ln := m.listener
	m.httpServer = nil
	m.listener = nil
	m.status.State = "stopped"
	m.status.BackendState = "Stopped"
	m.status.TailscaleIPs = []string{}
	m.status.Peers = []PeerInfo{}
	m.status.UpdatedAt = time.Now().UTC().Format(time.RFC3339)
	m.mu.Unlock()

	if srv != nil {
		_ = srv.Shutdown(ctx)
	}
	if ln != nil {
		_ = ln.Close()
	}
	return nil
}

func (m *MockEngine) Status() Status {
	m.mu.RLock()
	defer m.mu.RUnlock()
	return cloneStatus(m.status)
}

func (m *MockEngine) Peers() []PeerInfo {
	return m.Status().Peers
}

func (m *MockEngine) PingPeer(ctx context.Context, targetURL string, message string) PingResult {
	res := PingResult{
		TargetURL:   targetURL,
		Mode:        "mock",
		Simulated:   true,
		RequestedAt: time.Now().UTC().Format(time.RFC3339),
	}
	st := m.Status()
	if st.State != "running" {
		res.Error = "mock engine is not running"
		return res
	}
	u, err := validateTargetURL(targetURL, st.ProtoPort, buildAllowedHosts(st))
	if err != nil {
		res.Error = err.Error()
		return res
	}
	client := &http.Client{Timeout: 5 * time.Second}
	disableRedirects(client)
	return doEchoRequest(ctx, client, u.String(), message, res)
}
