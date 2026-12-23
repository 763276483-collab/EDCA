package remote

import (
	"context"
	"crypto/rand"
	"crypto/subtle"
	_ "embed"
	"encoding/base64"
	"encoding/json"
	"errors"
	"flag"
	"fmt"
	"io"
	"log"
	"net"
	"net/http"
	"net/url"
	"os"
	"os/exec"
	"os/signal"
	"path/filepath"
	"regexp"
	"runtime"
	"strings"
	"sync"
	"syscall"
	"time"

	"edca.local/tsnet-helper/internal/engine"
)

//go:embed relay_ui.html
var relayUIHTML string

const defaultRelayPort = 47825

type RelayConfig struct {
	Mode           string   `json:"mode"` // "tsnet" | "direct"
	TargetHost     string   `json:"target_host"`
	TargetHostname string   `json:"target_hostname"`
	TargetPort     int      `json:"target_port"`
	LocalHostname  string   `json:"local_hostname"`
	HostIPs        []string `json:"host_ips,omitempty"`
}

type ProbeResult struct {
	OK                bool     `json:"ok"`
	StatusCode        int      `json:"status_code,omitempty"`
	MCPReady          bool     `json:"mcp_ready"`
	ConnectedNeedsMCP bool     `json:"connected_needs_mcp"`
	Scopes            []string `json:"scopes,omitempty"`
	AllowedSpaces     []string `json:"allowed_spaces,omitempty"`
	RetrievalMode     string   `json:"retrieval_mode,omitempty"`
	LatencyMS         int64    `json:"latency_ms"`
	Error             string   `json:"error,omitempty"`
	CheckedAt         string   `json:"checked_at"`
}

type runtimeRelayInfo struct {
	Host      string `json:"host"`
	Port      int    `json:"port"`
	PID       int    `json:"pid"`
	StartedAt string `json:"started_at"`
}

func resolveDefaultDataDir(override string) string {
	if strings.TrimSpace(override) != "" {
		abs, err := filepath.Abs(override)
		if err == nil {
			return abs
		}
		return override
	}
	if exe, err := os.Executable(); err == nil {
		exeDir := filepath.Dir(exe)
		if fileExists(filepath.Join(exeDir, "remote_preset.json")) {
			return filepath.Join(exeDir, "data")
		}
	}
	if localApp := os.Getenv("LOCALAPPDATA"); localApp != "" {
		return filepath.Join(localApp, "EDCA-Remote")
	}
	home, _ := os.UserHomeDir()
	return filepath.Join(home, ".edca-remote")
}

func defaultLocalHostname() string {
	h, err := os.Hostname()
	if err != nil || strings.TrimSpace(h) == "" {
		return "edca-pc-client"
	}
	re := regexp.MustCompile(`[^a-zA-Z0-9-]+`)
	clean := strings.Trim(strings.ToLower(re.ReplaceAllString(h, "-")), "-")
	if clean == "" {
		return "edca-pc-client"
	}
	if len(clean) > 28 {
		clean = clean[:28]
	}
	return "edca-pc-" + clean
}

func trustedTailscaleLoginURL(raw string) bool {
	u, err := url.Parse(strings.TrimSpace(raw))
	if err != nil {
		return false
	}
	if u.Scheme != "https" {
		return false
	}
	if u.Host != "login.tailscale.com" && u.Host != "controlplane.tailscale.com" {
		return false
	}
	return strings.HasPrefix(u.Path, "/a/") && !strings.ContainsAny(raw, "\\\r\n\t")
}

func openBrowserURL(target string) error {
	if runtime.GOOS == "windows" {
		return exec.Command("rundll32", "url.dll,FileProtocolHandler", target).Start()
	}
	if runtime.GOOS == "darwin" {
		return exec.Command("open", target).Start()
	}
	return exec.Command("xdg-open", target).Start()
}

type RelayServer struct {
	dataDir string
	exePath string
	token   string

	mu        sync.RWMutex
	cfg       RelayConfig
	eng       engine.NetworkEngine
	lastProbe *ProbeResult
}

func NewRelayServer(dataDir, exePath string) (*RelayServer, error) {
	if err := os.MkdirAll(dataDir, 0o700); err != nil {
		return nil, err
	}
	token, err := loadOrCreateSecret(filepath.Join(dataDir, "relay_secret.bin"))
	if err != nil {
		return nil, err
	}
	cfg := loadOrInitConfig(dataDir, exePath)
	return &RelayServer{
		dataDir: dataDir,
		exePath: exePath,
		token:   token,
		cfg:     cfg,
	}, nil
}

func loadOrCreateSecret(path string) (string, error) {
	if raw, err := os.ReadFile(path); err == nil {
		s := strings.TrimSpace(string(raw))
		if len(s) >= 24 {
			return s, nil
		}
	}
	buf := make([]byte, 32)
	if _, err := rand.Read(buf); err != nil {
		return "", err
	}
	tok := base64.RawURLEncoding.EncodeToString(buf)
	if err := os.WriteFile(path, []byte(tok), 0o600); err != nil {
		return "", err
	}
	return tok, nil
}

func loadOrInitConfig(dataDir, exePath string) RelayConfig {
	cfg := RelayConfig{
		Mode:           "tsnet",
		TargetHostname: "edca-desktop",
		TargetPort:     47841,
		LocalHostname:  defaultLocalHostname(),
	}
	cfgPath := filepath.Join(dataDir, "relay_config.json")
	if raw, err := os.ReadFile(cfgPath); err == nil {
		_ = json.Unmarshal(raw, &cfg)
	} else if exePath != "" {
		presetPath := filepath.Join(filepath.Dir(exePath), "remote_preset.json")
		if rawPreset, pErr := os.ReadFile(presetPath); pErr == nil {
			_ = json.Unmarshal(rawPreset, &cfg)
		}
	}
	if cfg.Mode != "tsnet" && cfg.Mode != "direct" {
		cfg.Mode = "tsnet"
	}
	if cfg.TargetPort <= 0 || cfg.TargetPort == 47821 || cfg.TargetPort > 65535 {
		cfg.TargetPort = 47841
	}
	if strings.TrimSpace(cfg.LocalHostname) == "" {
		cfg.LocalHostname = defaultLocalHostname()
	}
	saveRelayConfig(cfgPath, cfg)
	return cfg
}

func saveRelayConfig(path string, cfg RelayConfig) {
	raw, err := json.MarshalIndent(cfg, "", "  ")
	if err != nil {
		return
	}
	_ = os.WriteFile(path, append(raw, '\n'), 0o600)
}

func (rs *RelayServer) ensureEngineLocked() (engine.NetworkEngine, error) {
	if rs.eng != nil {
		return rs.eng, nil
	}
	eng, err := engine.NewTsnetEngine(engine.Config{
		StateDir:  filepath.Join(rs.dataDir, "tsnet-state"),
		Hostname:  rs.cfg.LocalHostname,
		ProtoPort: 47842,
	})
	if err != nil {
		return nil, err
	}
	rs.eng = eng
	return eng, nil
}

func (rs *RelayServer) StartEngine(ctx context.Context) error {
	rs.mu.Lock()
	eng, err := rs.ensureEngineLocked()
	rs.mu.Unlock()
	if err != nil {
		return err
	}
	return eng.Start(ctx)
}

func (rs *RelayServer) StopEngine(ctx context.Context) error {
	rs.mu.Lock()
	eng := rs.eng
	rs.mu.Unlock()
	if eng == nil {
		return nil
	}
	return eng.Stop(ctx)
}

func (rs *RelayServer) ProxyRequest(ctx context.Context, req engine.BusinessRequest) engine.BusinessResponse {
	rs.mu.RLock()
	cfg := rs.cfg
	eng := rs.eng
	rs.mu.RUnlock()

	if strings.TrimSpace(cfg.TargetHost) == "" {
		return engine.BusinessResponse{OK: false, Error: "尚未设置目标主电脑 IP 或域名，请在副机控制台 http://127.0.0.1:47825/ 中选择主电脑。"}
	}
	if cfg.Mode == "direct" {
		return engine.CallPeerHTTP(ctx, &http.Client{Timeout: 35 * time.Second}, cfg.TargetHost, cfg.TargetPort, req)
	}
	if eng == nil {
		return engine.BusinessResponse{OK: false, Error: "内嵌 Tailscale 引擎未启动，请先在副机控制台启动并登录 Tailscale（或切换到系统 Tailscale 直连模式）。"}
	}
	return eng.CallPeer(ctx, cfg.TargetHost, cfg.TargetPort, req)
}

func (rs *RelayServer) Probe(ctx context.Context) ProbeResult {
	res := ProbeResult{CheckedAt: time.Now().Format(time.RFC3339)}
	hResp := rs.ProxyRequest(ctx, engine.BusinessRequest{Method: "GET", Path: "/api/health"})
	res.StatusCode = hResp.StatusCode
	res.LatencyMS = hResp.LatencyMS
	if !hResp.OK {
		res.Error = hResp.Error
		if hResp.StatusCode == 403 {
			res.ConnectedNeedsMCP = true
		}
		rs.mu.Lock()
		rs.lastProbe = &res
		rs.mu.Unlock()
		return res
	}
	res.OK = true
	if sc, ok := stringSlice(hResp.Body["scopes"]); ok {
		res.Scopes = sc
		for _, s := range sc {
			if s == "mcp" {
				res.MCPReady = true
			}
		}
	}
	if b, ok := hResp.Body["mcp_ready"].(bool); ok && b {
		res.MCPReady = true
	}
	if !res.MCPReady {
		res.ConnectedNeedsMCP = true
	} else {
		hsResp := rs.ProxyRequest(ctx, engine.BusinessRequest{
			Method: "POST",
			Path:   "/api/agent/handshake",
			Body:   map[string]any{"agent_type": "remote_probe"},
		})
		if hsResp.OK && hsResp.Body != nil {
			if sp, ok := stringSlice(hsResp.Body["allowed_spaces"]); ok {
				res.AllowedSpaces = sp
			}
			if rm, ok := hsResp.Body["retrieval_mode"].(string); ok {
				res.RetrievalMode = rm
			}
		}
	}
	rs.mu.Lock()
	rs.lastProbe = &res
	rs.mu.Unlock()
	return res
}

func (rs *RelayServer) StatusPayload() map[string]any {
	rs.mu.RLock()
	cfg := rs.cfg
	eng := rs.eng
	probe := rs.lastProbe
	rs.mu.RUnlock()

	engStatus := engine.Status{
		State:        "stopped",
		Mode:         "tsnet",
		Hostname:     cfg.LocalHostname,
		TailscaleIPs: []string{},
		Peers:        []engine.PeerInfo{},
	}
	canLogin := false
	if eng != nil {
		engStatus = eng.Status()
		canLogin = trustedTailscaleLoginURL(engStatus.AuthURL)
		engStatus.AuthURL = "" // Never expose raw auth_url in status JSON; only open via POST /api/engine/login.
	}
	return map[string]any{
		"ok":         true,
		"config":     cfg,
		"engine":     engStatus,
		"can_login":  canLogin,
		"last_probe": probe,
		"exe_path":   rs.exePath,
		"data_dir":   rs.dataDir,
	}
}

func (rs *RelayServer) Handler(triggerShutdown func()) http.Handler {
	mux := http.NewServeMux()

	requireAuth := func(next http.HandlerFunc) http.HandlerFunc {
		expected := []byte(rs.token)
		return func(w http.ResponseWriter, r *http.Request) {
			got := []byte(r.Header.Get("X-EDCA-Relay-Token"))
			if len(got) == 0 || subtle.ConstantTimeCompare(got, expected) != 1 {
				writeRelayJSON(w, http.StatusUnauthorized, map[string]any{"ok": false, "error": "unauthorized"})
				return
			}
			next(w, r)
		}
	}

	mux.HandleFunc("/", func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Path != "/" && r.URL.Path != "/index.html" {
			writeRelayJSON(w, http.StatusNotFound, map[string]any{"error": "not_found"})
			return
		}
		tokJSON, _ := json.Marshal(rs.token)
		inject := fmt.Sprintf("<script>window.__RELAY_TOKEN__=%s;</script>", string(tokJSON))
		page := strings.Replace(relayUIHTML, "</head>", inject+"</head>", 1)
		w.Header().Set("Content-Type", "text/html; charset=utf-8")
		w.Header().Set("Cache-Control", "no-store")
		w.WriteHeader(http.StatusOK)
		_, _ = io.WriteString(w, page)
	})

	mux.HandleFunc("/api/ping", func(w http.ResponseWriter, r *http.Request) {
		writeRelayJSON(w, http.StatusOK, map[string]any{"ok": true, "service": "edca-remote-relay"})
	})

	mux.HandleFunc("/api/status", requireAuth(func(w http.ResponseWriter, r *http.Request) {
		writeRelayJSON(w, http.StatusOK, rs.StatusPayload())
	}))

	mux.HandleFunc("/api/config", requireAuth(func(w http.ResponseWriter, r *http.Request) {
		if r.Method != http.MethodPost {
			writeRelayJSON(w, http.StatusMethodNotAllowed, map[string]any{"error": "method_not_allowed"})
			return
		}
		var patch struct {
			Mode           *string `json:"mode"`
			TargetHost     *string `json:"target_host"`
			TargetHostname *string `json:"target_hostname"`
			TargetPort     *int    `json:"target_port"`
			LocalHostname  *string `json:"local_hostname"`
		}
		if err := json.NewDecoder(io.LimitReader(r.Body, 32*1024)).Decode(&patch); err != nil {
			writeRelayJSON(w, http.StatusBadRequest, map[string]any{"error": "invalid_json"})
			return
		}
		rs.mu.Lock()
		if patch.Mode != nil && (*patch.Mode == "tsnet" || *patch.Mode == "direct") {
			rs.cfg.Mode = *patch.Mode
		}
		if patch.TargetHost != nil {
			rs.cfg.TargetHost = strings.TrimSpace(*patch.TargetHost)
		}
		if patch.TargetHostname != nil {
			rs.cfg.TargetHostname = strings.TrimSpace(*patch.TargetHostname)
		}
		if patch.TargetPort != nil && *patch.TargetPort > 0 && *patch.TargetPort <= 65535 && *patch.TargetPort != 47821 {
			rs.cfg.TargetPort = *patch.TargetPort
		}
		if patch.LocalHostname != nil && strings.TrimSpace(*patch.LocalHostname) != "" {
			rs.cfg.LocalHostname = strings.TrimSpace(*patch.LocalHostname)
		}
		saveRelayConfig(filepath.Join(rs.dataDir, "relay_config.json"), rs.cfg)
		rs.mu.Unlock()
		writeRelayJSON(w, http.StatusOK, rs.StatusPayload())
	}))

	mux.HandleFunc("/api/engine/start", requireAuth(func(w http.ResponseWriter, r *http.Request) {
		ctx, cancel := context.WithTimeout(r.Context(), 15*time.Second)
		defer cancel()
		if err := rs.StartEngine(ctx); err != nil {
			writeRelayJSON(w, http.StatusInternalServerError, map[string]any{"ok": false, "error": err.Error()})
			return
		}
		writeRelayJSON(w, http.StatusOK, rs.StatusPayload())
	}))

	mux.HandleFunc("/api/engine/stop", requireAuth(func(w http.ResponseWriter, r *http.Request) {
		ctx, cancel := context.WithTimeout(r.Context(), 10*time.Second)
		defer cancel()
		_ = rs.StopEngine(ctx)
		writeRelayJSON(w, http.StatusOK, rs.StatusPayload())
	}))

	mux.HandleFunc("/api/engine/login", requireAuth(func(w http.ResponseWriter, r *http.Request) {
		rs.mu.RLock()
		eng := rs.eng
		rs.mu.RUnlock()
		if eng == nil {
			writeRelayJSON(w, http.StatusConflict, map[string]any{"ok": false, "error": "引擎未启动"})
			return
		}
		authURL := eng.Status().AuthURL
		if !trustedTailscaleLoginURL(authURL) {
			writeRelayJSON(w, http.StatusConflict, map[string]any{"ok": false, "error": "当前无可用登录授权链接，请稍等引擎状态变为「待浏览器登录授权」"})
			return
		}
		if err := openBrowserURL(authURL); err != nil {
			writeRelayJSON(w, http.StatusInternalServerError, map[string]any{"ok": false, "error": err.Error()})
			return
		}
		writeRelayJSON(w, http.StatusOK, rs.StatusPayload())
	}))

	mux.HandleFunc("/api/probe", requireAuth(func(w http.ResponseWriter, r *http.Request) {
		ctx, cancel := context.WithTimeout(r.Context(), 15*time.Second)
		defer cancel()
		_ = rs.Probe(ctx)
		writeRelayJSON(w, http.StatusOK, rs.StatusPayload())
	}))

	mux.HandleFunc("/v1/proxy", requireAuth(func(w http.ResponseWriter, r *http.Request) {
		if r.Method != http.MethodPost {
			writeRelayJSON(w, http.StatusMethodNotAllowed, map[string]any{"error": "method_not_allowed"})
			return
		}
		var req engine.BusinessRequest
		if err := json.NewDecoder(io.LimitReader(r.Body, 128<<10)).Decode(&req); err != nil {
			writeRelayJSON(w, http.StatusBadRequest, map[string]any{"error": "invalid_json"})
			return
		}
		ctx, cancel := context.WithTimeout(r.Context(), 35*time.Second)
		defer cancel()
		resp := rs.ProxyRequest(ctx, req)
		code := resp.StatusCode
		if code == 0 {
			code = http.StatusBadGateway
		}
		body := resp.Body
		if body == nil {
			body = map[string]any{"ok": resp.OK, "error": resp.Error}
		}
		writeRelayJSON(w, code, body)
	}))

	mux.HandleFunc("/api/agents/scan", requireAuth(func(w http.ResponseWriter, r *http.Request) {
		writeRelayJSON(w, http.StatusOK, map[string]any{
			"ok":     true,
			"agents": ScanLocalAgents(rs.exePath, rs.dataDir),
		})
	}))

	mux.HandleFunc("/api/agents/connect", requireAuth(func(w http.ResponseWriter, r *http.Request) {
		var body struct {
			AgentType  string `json:"agent_type"`
			WriteRules *bool  `json:"write_rules"`
		}
		if err := json.NewDecoder(io.LimitReader(r.Body, 16*1024)).Decode(&body); err != nil || body.AgentType == "" {
			writeRelayJSON(w, http.StatusBadRequest, map[string]any{"error": "missing agent_type"})
			return
		}
		wr := true
		if body.WriteRules != nil {
			wr = *body.WriteRules
		}
		res, err := ConnectLocalAgent(body.AgentType, rs.exePath, rs.dataDir, wr)
		if err != nil {
			writeRelayJSON(w, http.StatusBadRequest, map[string]any{"ok": false, "error": err.Error()})
			return
		}
		writeRelayJSON(w, http.StatusOK, res)
	}))

	mux.HandleFunc("/api/agents/disconnect", requireAuth(func(w http.ResponseWriter, r *http.Request) {
		var body struct {
			AgentType string `json:"agent_type"`
		}
		if err := json.NewDecoder(io.LimitReader(r.Body, 16*1024)).Decode(&body); err != nil || body.AgentType == "" {
			writeRelayJSON(w, http.StatusBadRequest, map[string]any{"error": "missing agent_type"})
			return
		}
		res, err := DisconnectLocalAgent(body.AgentType)
		if err != nil {
			writeRelayJSON(w, http.StatusBadRequest, map[string]any{"ok": false, "error": err.Error()})
			return
		}
		writeRelayJSON(w, http.StatusOK, res)
	}))

	mux.HandleFunc("/api/shutdown", requireAuth(func(w http.ResponseWriter, r *http.Request) {
		writeRelayJSON(w, http.StatusOK, map[string]any{"ok": true, "shutting_down": true})
		go triggerShutdown()
	}))

	return mux
}

func writeRelayJSON(w http.ResponseWriter, code int, v any) {
	w.Header().Set("Content-Type", "application/json; charset=utf-8")
	w.Header().Set("Cache-Control", "no-store")
	w.WriteHeader(code)
	_ = json.NewEncoder(w).Encode(v)
}

func checkExistingRelay(dataDir string) (int, bool) {
	raw, err := os.ReadFile(filepath.Join(dataDir, "runtime_relay.json"))
	if err != nil {
		return 0, false
	}
	var rt runtimeRelayInfo
	if err := json.Unmarshal(raw, &rt); err != nil || rt.Host != "127.0.0.1" || rt.Port <= 0 {
		return 0, false
	}
	client := &http.Client{Timeout: 800 * time.Millisecond}
	resp, err := client.Get(fmt.Sprintf("http://127.0.0.1:%d/api/ping", rt.Port))
	if err != nil {
		return 0, false
	}
	defer resp.Body.Close()
	var obj map[string]any
	if err := json.NewDecoder(resp.Body).Decode(&obj); err != nil {
		return 0, false
	}
	if obj["service"] == "edca-remote-relay" {
		return rt.Port, true
	}
	return 0, false
}

// RunRelay is the entrypoint for `edca-link.exe relay`.
func RunRelay(args []string) {
	fs := flag.NewFlagSet("relay", flag.ExitOnError)
	dataDirFlag := fs.String("data-dir", "", "directory for remote relay state and config")
	portFlag := fs.Int("port", defaultRelayPort, "loopback HTTP port for remote relay UI & proxy")
	openUI := fs.Bool("open-ui", false, "open local setup UI in browser on startup")
	_ = fs.Parse(args)

	dataDir := resolveDefaultDataDir(*dataDirFlag)
	if existingPort, alive := checkExistingRelay(dataDir); alive {
		if *openUI {
			_ = openBrowserURL(fmt.Sprintf("http://127.0.0.1:%d/", existingPort))
		}
		return
	}

	exePath, _ := os.Executable()
	if absExe, err := filepath.Abs(exePath); err == nil {
		exePath = absExe
	}

	rs, err := NewRelayServer(dataDir, exePath)
	if err != nil {
		log.Fatalf("failed to init relay server: %v", err)
	}

	// Auto-start embedded tsnet engine if configured in tsnet mode and previous identity exists.
	if rs.cfg.Mode == "tsnet" {
		stateDir := filepath.Join(dataDir, "tsnet-state")
		if entries, err := os.ReadDir(stateDir); err == nil && len(entries) > 0 {
			go func() {
				ctx, cancel := context.WithTimeout(context.Background(), 15*time.Second)
				defer cancel()
				_ = rs.StartEngine(ctx)
			}()
		}
	}

	ln, err := net.Listen("tcp", fmt.Sprintf("127.0.0.1:%d", *portFlag))
	if err != nil {
		ln, err = net.Listen("tcp", "127.0.0.1:0")
		if err != nil {
			log.Fatalf("failed to bind loopback relay port: %v", err)
		}
	}
	actualPort := ln.Addr().(*net.TCPAddr).Port

	rtPath := filepath.Join(dataDir, "runtime_relay.json")
	rtBytes, _ := json.MarshalIndent(runtimeRelayInfo{
		Host:      "127.0.0.1",
		Port:      actualPort,
		PID:       os.Getpid(),
		StartedAt: time.Now().Format(time.RFC3339),
	}, "", "  ")
	_ = os.WriteFile(rtPath, append(rtBytes, '\n'), 0o600)
	defer os.Remove(rtPath)

	shutdownCh := make(chan struct{}, 1)
	triggerShutdown := func() {
		select {
		case shutdownCh <- struct{}{}:
		default:
		}
	}

	srv := &http.Server{
		Handler:           rs.Handler(triggerShutdown),
		ReadHeaderTimeout: 5 * time.Second,
	}

	go func() {
		if err := srv.Serve(ln); err != nil && !errors.Is(err, http.ErrServerClosed) {
			log.Printf("relay HTTP error: %v", err)
			triggerShutdown()
		}
	}()

	if *openUI {
		_ = openBrowserURL(fmt.Sprintf("http://127.0.0.1:%d/", actualPort))
	}

	sigCh := make(chan os.Signal, 1)
	signal.Notify(sigCh, os.Interrupt, syscall.SIGTERM)

	select {
	case <-shutdownCh:
	case <-sigCh:
	}

	stopCtx, cancel := context.WithTimeout(context.Background(), 5*time.Second)
	defer cancel()
	_ = rs.StopEngine(stopCtx)
	_ = srv.Shutdown(stopCtx)
}
