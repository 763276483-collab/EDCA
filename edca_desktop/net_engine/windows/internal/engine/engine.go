package engine

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net"
	"net/http"
	"net/url"
	"os"
	"path/filepath"
	"strconv"
	"strings"
	"sync"
	"time"

	"tailscale.com/tsnet"
)

// Config controls the EDCA embedded network engine (Phase 1 prototype).
// Security invariants:
//   - Never embeds an AuthKey in code.
//   - Never exposes or proxies EDCA's real daemon (127.0.0.1:47821).
//   - Reserves ControlURL for future self-hosted coordination servers (e.g. Headscale).
type Config struct {
	StateDir   string `json:"state_dir"`
	Hostname   string `json:"hostname"`
	ControlURL string `json:"control_url"`
	ProtoPort  int    `json:"proto_port"`
	MockMode   bool   `json:"mock_mode"`
}

// PeerInfo summarizes a discovered node on the private overlay network.
type PeerInfo struct {
	ID          string   `json:"id"`
	Hostname    string   `json:"hostname"`
	DNSName     string   `json:"dns_name"`
	TailscaleIP []string `json:"tailscale_ips"`
	Online      bool     `json:"online"`
	OS          string   `json:"os"`
}

// Status reports the current lifecycle and identity state of the network engine.
type Status struct {
	State        string     `json:"state"` // stopped, starting, needs_login, running, error
	Mode         string     `json:"mode"`  // tsnet, mock
	BackendState string     `json:"backend_state"`
	AuthURL      string     `json:"auth_url,omitempty"`
	Hostname     string     `json:"hostname"`
	SelfDNSName  string     `json:"self_dns_name,omitempty"`
	TailscaleIPs []string   `json:"tailscale_ips"`
	ControlURL   string     `json:"control_url"`
	ProtoPort    int        `json:"proto_port"`
	StateDir     string     `json:"state_dir"`
	Peers        []PeerInfo `json:"peers"`
	LastError    string     `json:"last_error,omitempty"`
	UpdatedAt    string     `json:"updated_at"`
}

// PingResult captures the outcome of a private-network test request.
type PingResult struct {
	OK          bool           `json:"ok"`
	TargetURL   string         `json:"target_url"`
	StatusCode  int            `json:"status_code,omitempty"`
	LatencyMS   int64          `json:"latency_ms"`
	Response    map[string]any `json:"response,omitempty"`
	Error       string         `json:"error,omitempty"`
	Mode        string         `json:"mode"`
	Simulated   bool           `json:"simulated"`
	RequestedAt string         `json:"requested_at"`
}

// NetworkEngine defines the transport-agnostic interface so EDCA can swap
// between official Tailscale SaaS, self-hosted Headscale, or offline mock mode.
type NetworkEngine interface {
	Start(ctx context.Context) error
	Stop(ctx context.Context) error
	Status() Status
	Peers() []PeerInfo
	PingPeer(ctx context.Context, targetURL string, message string) PingResult
	CallPeer(ctx context.Context, targetHost string, targetPort int, req BusinessRequest) BusinessResponse
}

// BuildProtoHandler returns an isolated, read-only/echo prototype HTTP handler.
// It strictly serves synthetic demo data and never accesses the real memory DB or port 47821.
func BuildProtoHandler(hostname, mode string) http.Handler {
	mux := http.NewServeMux()
	mux.HandleFunc("/edca-proto/health", func(w http.ResponseWriter, r *http.Request) {
		if r.Method != http.MethodGet {
			writeJSON(w, http.StatusMethodNotAllowed, map[string]any{"ok": false, "error": "method not allowed"})
			return
		}
		writeJSON(w, http.StatusOK, map[string]any{
			"ok":               true,
			"service":          "edca-tsnet-proto",
			"phase":            1,
			"protocol_version": "0.1",
			"hostname":         hostname,
			"mode":             mode,
			"mock_data":        true,
			"timestamp":        time.Now().UTC().Format(time.RFC3339),
		})
	})

	mux.HandleFunc("/edca-proto/echo", func(w http.ResponseWriter, r *http.Request) {
		if r.Method != http.MethodPost {
			writeJSON(w, http.StatusMethodNotAllowed, map[string]any{"ok": false, "error": "method not allowed"})
			return
		}
		var payload map[string]any
		_ = json.NewDecoder(io.LimitReader(r.Body, 64*1024)).Decode(&payload)
		if payload == nil {
			payload = map[string]any{}
		}
		writeJSON(w, http.StatusOK, map[string]any{
			"ok":          true,
			"echo":        payload,
			"server_host": hostname,
			"remote_addr": r.RemoteAddr,
			"mode":        mode,
			"mock_data":   true,
			"timestamp":   time.Now().UTC().Format(time.RFC3339),
		})
	})

	mux.HandleFunc("/edca-proto/demo-memories", func(w http.ResponseWriter, r *http.Request) {
		if r.Method != http.MethodGet {
			writeJSON(w, http.StatusMethodNotAllowed, map[string]any{"ok": false, "error": "method not allowed"})
			return
		}
		writeJSON(w, http.StatusOK, map[string]any{
			"ok":   true,
			"demo": true,
			"note": "Phase 1 synthetic demo records only; real EDCA SQLite DB is not accessed.",
			"memories": []map[string]any{
				{
					"memory_id": "demo-001",
					"space_id":  "demo",
					"summary":   "模拟记忆：EDCA 内嵌 Tailscale 原型通信测试正常",
					"category":  "测试数据",
				},
				{
					"memory_id": "demo-002",
					"space_id":  "demo",
					"summary":   "模拟记忆：预留 ControlURL 以便未来迁移至自托管 Headscale",
					"category":  "架构约定",
				},
			},
		})
	})
	return mux
}

const allowedPingPath = "/edca-proto/echo"

func normalizeHost(h string) string {
	return strings.TrimSuffix(strings.ToLower(strings.TrimSpace(h)), ".")
}

func buildAllowedHosts(st Status) map[string]struct{} {
	hosts := make(map[string]struct{})
	add := func(h string) {
		n := normalizeHost(h)
		if n != "" {
			hosts[n] = struct{}{}
		}
	}
	for _, ip := range st.TailscaleIPs {
		add(ip)
	}
	add(st.SelfDNSName)
	for _, p := range st.Peers {
		add(p.DNSName)
		for _, ip := range p.TailscaleIP {
			add(ip)
		}
	}
	return hosts
}

func validateTargetURL(raw string, expectedPort int, allowedHosts map[string]struct{}) (*url.URL, error) {
	u, err := url.Parse(strings.TrimSpace(raw))
	if err != nil || (u.Scheme != "http" && u.Scheme != "https") || u.Host == "" {
		return nil, errors.New("target_url must be a valid http:// or https:// URL")
	}
	if u.User != nil {
		return nil, errors.New("forbidden: userinfo is not allowed in target_url")
	}
	if u.RawQuery != "" || u.Fragment != "" {
		return nil, errors.New("forbidden: query parameters and fragments are not allowed in target_url")
	}
	portStr := u.Port()
	if portStr == "" {
		return nil, errors.New("forbidden: target_url must explicitly specify the prototype port")
	}
	// Hard safety guardrail: never allow Phase 1 prototype to probe the real desktop daemon.
	if portStr == "47821" {
		return nil, errors.New("forbidden: Phase 1 prototype refuses to connect to EDCA daemon port 47821")
	}
	port, err := strconv.Atoi(portStr)
	if err != nil || port <= 0 || port > 65535 {
		return nil, errors.New("invalid port in target_url")
	}
	if expectedPort > 0 && port != expectedPort {
		return nil, fmt.Errorf("forbidden: target_url port %d does not match prototype port %d", port, expectedPort)
	}
	if u.Path != allowedPingPath {
		return nil, fmt.Errorf("forbidden: target_url path must be %s", allowedPingPath)
	}
	host := normalizeHost(u.Hostname())
	if _, ok := allowedHosts[host]; !ok {
		return nil, fmt.Errorf("forbidden: target host %q is not a discovered peer", host)
	}
	return u, nil
}

func disableRedirects(client *http.Client) {
	client.CheckRedirect = func(_ *http.Request, _ []*http.Request) error {
		return http.ErrUseLastResponse
	}
}

func writeJSON(w http.ResponseWriter, status int, v any) {
	w.Header().Set("Content-Type", "application/json; charset=utf-8")
	w.WriteHeader(status)
	_ = json.NewEncoder(w).Encode(v)
}

func ensureStateDir(dir string) (string, error) {
	if strings.TrimSpace(dir) == "" {
		base, err := os.UserConfigDir()
		if err != nil {
			base = os.TempDir()
		}
		dir = filepath.Join(base, "EDCA", "tsnet-proto-state")
	}
	abs, err := filepath.Abs(dir)
	if err != nil {
		return "", err
	}
	if err := os.MkdirAll(abs, 0o700); err != nil {
		return "", err
	}
	return abs, nil
}

// TsnetEngine embeds official tailscale.com/tsnet without requiring system Tailscale.
type TsnetEngine struct {
	cfg Config

	mu         sync.RWMutex
	server     *tsnet.Server
	httpServer *http.Server
	listener   net.Listener
	watchCancel context.CancelFunc
	status     Status
}

// NewTsnetEngine constructs an unstarted TsnetEngine.
func NewTsnetEngine(cfg Config) (*TsnetEngine, error) {
	stateDir, err := ensureStateDir(cfg.StateDir)
	if err != nil {
		return nil, err
	}
	cfg.StateDir = stateDir
	if strings.TrimSpace(cfg.Hostname) == "" {
		cfg.Hostname = "edca-desktop-proto"
	}
	if cfg.ProtoPort <= 0 {
		cfg.ProtoPort = 47841
	}
	return &TsnetEngine{
		cfg: cfg,
		status: Status{
			State:        "stopped",
			Mode:         "tsnet",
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

func (e *TsnetEngine) Start(ctx context.Context) error {
	e.mu.Lock()
	if e.server != nil {
		e.mu.Unlock()
		return nil
	}
	s := &tsnet.Server{
		Dir:        e.cfg.StateDir,
		Hostname:   e.cfg.Hostname,
		ControlURL: strings.TrimSpace(e.cfg.ControlURL),
		Ephemeral:  false,
		Logf:       func(format string, args ...any) {},
	}
	e.server = s
	e.status.State = "starting"
	e.status.BackendState = "Starting"
	e.status.LastError = ""
	e.status.UpdatedAt = time.Now().UTC().Format(time.RFC3339)

	watchCtx, cancel := context.WithCancel(context.Background())
	e.watchCancel = cancel
	e.mu.Unlock()

	if err := s.Start(); err != nil {
		e.mu.Lock()
		e.status.State = "error"
		e.status.LastError = err.Error()
		e.status.UpdatedAt = time.Now().UTC().Format(time.RFC3339)
		e.server = nil
		cancel()
		e.watchCancel = nil
		e.mu.Unlock()
		_ = s.Close()
		return err
	}

	ln, err := s.Listen("tcp", fmt.Sprintf(":%d", e.cfg.ProtoPort))
	if err != nil {
		e.mu.Lock()
		e.status.State = "error"
		e.status.LastError = fmt.Sprintf("tsnet listen failed: %v", err)
		e.status.UpdatedAt = time.Now().UTC().Format(time.RFC3339)
		e.server = nil
		cancel()
		e.watchCancel = nil
		e.mu.Unlock()
		_ = s.Close()
		return err
	}

	httpSrv := &http.Server{
		Handler:           withBusiness(s, BuildProtoHandler(e.cfg.Hostname, "tsnet")),
		ReadHeaderTimeout: 5 * time.Second,
	}
	e.mu.Lock()
	e.listener = ln
	e.httpServer = httpSrv
	e.mu.Unlock()

	go func() {
		_ = httpSrv.Serve(ln)
	}()
	go e.watchIPN(watchCtx, s)
	return nil
}

func (e *TsnetEngine) watchIPN(ctx context.Context, s *tsnet.Server) {
	ticker := time.NewTicker(2 * time.Second)
	defer ticker.Stop()

	e.refreshIPNStatus(ctx, s)
	for {
		select {
		case <-ctx.Done():
			return
		case <-ticker.C:
			e.refreshIPNStatus(ctx, s)
		}
	}
}

func (e *TsnetEngine) refreshIPNStatus(ctx context.Context, s *tsnet.Server) {
	lc, err := s.LocalClient()
	if err != nil {
		return
	}
	qCtx, cancel := context.WithTimeout(ctx, 2*time.Second)
	defer cancel()
	st, err := lc.Status(qCtx)
	if err != nil {
		return
	}
	ips := make([]string, 0, len(st.TailscaleIPs))
	for _, ip := range st.TailscaleIPs {
		ips = append(ips, ip.String())
	}
	peers := make([]PeerInfo, 0, len(st.Peer))
	for _, p := range st.Peer {
		pips := make([]string, 0, len(p.TailscaleIPs))
		for _, ip := range p.TailscaleIPs {
			pips = append(pips, ip.String())
		}
		peers = append(peers, PeerInfo{
			ID:          string(p.ID),
			Hostname:    p.HostName,
			DNSName:     p.DNSName,
			TailscaleIP: pips,
			Online:      p.Online,
			OS:          p.OS,
		})
	}
	selfDNS := ""
	if st.Self != nil {
		selfDNS = st.Self.DNSName
	}

	e.mu.Lock()
	defer e.mu.Unlock()
	e.status.BackendState = st.BackendState
	e.status.AuthURL = st.AuthURL
	e.status.SelfDNSName = selfDNS
	e.status.TailscaleIPs = ips
	e.status.Peers = peers
	e.status.UpdatedAt = time.Now().UTC().Format(time.RFC3339)

	switch st.BackendState {
	case "NeedsLogin":
		e.status.State = "needs_login"
	case "Running":
		e.status.State = "running"
		e.status.AuthURL = ""
	case "Stopped":
		e.status.State = "stopped"
	default:
		e.status.State = "starting"
	}
}

func (e *TsnetEngine) setError(msg string) {
	e.mu.Lock()
	defer e.mu.Unlock()
	e.status.State = "error"
	e.status.LastError = msg
	e.status.UpdatedAt = time.Now().UTC().Format(time.RFC3339)
}

func (e *TsnetEngine) Stop(ctx context.Context) error {
	e.mu.Lock()
	cancel := e.watchCancel
	httpSrv := e.httpServer
	ln := e.listener
	s := e.server
	e.watchCancel = nil
	e.httpServer = nil
	e.listener = nil
	e.server = nil
	e.status.State = "stopped"
	e.status.BackendState = "Stopped"
	e.status.AuthURL = ""
	e.status.TailscaleIPs = []string{}
	e.status.Peers = []PeerInfo{}
	e.status.UpdatedAt = time.Now().UTC().Format(time.RFC3339)
	e.mu.Unlock()

	if cancel != nil {
		cancel()
	}
	if httpSrv != nil {
		_ = httpSrv.Shutdown(ctx)
	}
	if ln != nil {
		_ = ln.Close()
	}
	if s != nil {
		return s.Close()
	}
	return nil
}

func cloneStatus(st Status) Status {
	cp := st
	cp.TailscaleIPs = append([]string{}, st.TailscaleIPs...)
	cp.Peers = make([]PeerInfo, len(st.Peers))
	for i, p := range st.Peers {
		cp.Peers[i] = p
		cp.Peers[i].TailscaleIP = append([]string{}, p.TailscaleIP...)
	}
	return cp
}

func (e *TsnetEngine) Status() Status {
	e.mu.RLock()
	defer e.mu.RUnlock()
	return cloneStatus(e.status)
}

func (e *TsnetEngine) Peers() []PeerInfo {
	return e.Status().Peers
}

func (e *TsnetEngine) PingPeer(ctx context.Context, targetURL string, message string) PingResult {
	res := PingResult{
		TargetURL:   targetURL,
		Mode:        "tsnet",
		Simulated:   false,
		RequestedAt: time.Now().UTC().Format(time.RFC3339),
	}
	e.mu.RLock()
	s := e.server
	st := cloneStatus(e.status)
	e.mu.RUnlock()
	if s == nil {
		res.Error = "tsnet engine is not running"
		return res
	}
	u, err := validateTargetURL(targetURL, st.ProtoPort, buildAllowedHosts(st))
	if err != nil {
		res.Error = err.Error()
		return res
	}
	client := s.HTTPClient()
	client.Timeout = 10 * time.Second
	disableRedirects(client)
	return doEchoRequest(ctx, client, u.String(), message, res)
}

func doEchoRequest(ctx context.Context, client *http.Client, targetURL, message string, res PingResult) PingResult {
	bodyBytes, _ := json.Marshal(map[string]any{
		"message": message,
		"sent_at": time.Now().UTC().Format(time.RFC3339),
	})
	req, err := http.NewRequestWithContext(ctx, http.MethodPost, targetURL, bytes.NewReader(bodyBytes))
	if err != nil {
		res.Error = err.Error()
		return res
	}
	req.Header.Set("Content-Type", "application/json")
	start := time.Now()
	resp, err := client.Do(req)
	res.LatencyMS = time.Since(start).Milliseconds()
	if err != nil {
		res.Error = err.Error()
		return res
	}
	defer resp.Body.Close()
	res.StatusCode = resp.StatusCode
	var decoded map[string]any
	if err := json.NewDecoder(io.LimitReader(resp.Body, 128*1024)).Decode(&decoded); err == nil {
		res.Response = decoded
	}
	res.OK = resp.StatusCode >= 200 && resp.StatusCode < 300
	if !res.OK {
		res.Error = fmt.Sprintf("peer returned HTTP %d", resp.StatusCode)
	}
	return res
}
