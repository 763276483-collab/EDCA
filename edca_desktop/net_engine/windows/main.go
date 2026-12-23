package main

import (
	"context"
	"crypto/subtle"
	"encoding/json"
	"errors"
	"flag"
	"fmt"
	"io"
	"log"
	"net"
	"net/http"
	"os"
	"os/signal"
	"strings"
	"syscall"
	"time"

	"edca.local/tsnet-helper/internal/engine"
	"edca.local/tsnet-helper/internal/remote"
)

const (
	defaultIPCPort   = 47831
	defaultProtoPort = 47841
	forbiddenEDCA    = 47821
	tokenEnvVar      = "EDCA_TSNET_IPC_TOKEN"
	tokenHeaderName  = "X-EDCA-Tsnet-Token"
)

func writeJSON(w http.ResponseWriter, status int, v any) {
	w.Header().Set("Content-Type", "application/json; charset=utf-8")
	w.WriteHeader(status)
	_ = json.NewEncoder(w).Encode(v)
}

func requireToken(expected string, next http.HandlerFunc) http.HandlerFunc {
	expectedBytes := []byte(expected)
	return func(w http.ResponseWriter, r *http.Request) {
		got := []byte(r.Header.Get(tokenHeaderName))
		if len(got) == 0 || subtle.ConstantTimeCompare(got, expectedBytes) != 1 {
			writeJSON(w, http.StatusUnauthorized, map[string]any{
				"ok":    false,
				"error": "unauthorized: invalid or missing IPC token",
			})
			return
		}
		next(w, r)
	}
}

func newIPCMux(eng engine.NetworkEngine, token string, triggerShutdown func()) http.Handler {
	mux := http.NewServeMux()

	mux.HandleFunc("/v1/status", requireToken(token, func(w http.ResponseWriter, r *http.Request) {
		if r.Method != http.MethodGet {
			writeJSON(w, http.StatusMethodNotAllowed, map[string]any{"ok": false, "error": "method not allowed"})
			return
		}
		writeJSON(w, http.StatusOK, eng.Status())
	}))

	mux.HandleFunc("/v1/start", requireToken(token, func(w http.ResponseWriter, r *http.Request) {
		if r.Method != http.MethodPost {
			writeJSON(w, http.StatusMethodNotAllowed, map[string]any{"ok": false, "error": "method not allowed"})
			return
		}
		ctx, cancel := context.WithTimeout(r.Context(), 15*time.Second)
		defer cancel()
		if err := eng.Start(ctx); err != nil {
			writeJSON(w, http.StatusInternalServerError, map[string]any{
				"ok":     false,
				"error":  err.Error(),
				"status": eng.Status(),
			})
			return
		}
		writeJSON(w, http.StatusOK, eng.Status())
	}))

	mux.HandleFunc("/v1/stop", requireToken(token, func(w http.ResponseWriter, r *http.Request) {
		if r.Method != http.MethodPost {
			writeJSON(w, http.StatusMethodNotAllowed, map[string]any{"ok": false, "error": "method not allowed"})
			return
		}
		ctx, cancel := context.WithTimeout(r.Context(), 10*time.Second)
		defer cancel()
		if err := eng.Stop(ctx); err != nil {
			writeJSON(w, http.StatusInternalServerError, map[string]any{
				"ok":     false,
				"error":  err.Error(),
				"status": eng.Status(),
			})
			return
		}
		writeJSON(w, http.StatusOK, eng.Status())
	}))

	mux.HandleFunc("/v1/peers", requireToken(token, func(w http.ResponseWriter, r *http.Request) {
		if r.Method != http.MethodGet {
			writeJSON(w, http.StatusMethodNotAllowed, map[string]any{"ok": false, "error": "method not allowed"})
			return
		}
		writeJSON(w, http.StatusOK, map[string]any{
			"ok":    true,
			"peers": eng.Peers(),
		})
	}))

	mux.HandleFunc("/v1/ping-peer", requireToken(token, func(w http.ResponseWriter, r *http.Request) {
		if r.Method != http.MethodPost {
			writeJSON(w, http.StatusMethodNotAllowed, map[string]any{"ok": false, "error": "method not allowed"})
			return
		}
		var req struct {
			TargetURL string `json:"target_url"`
			Message   string `json:"message"`
		}
		if err := json.NewDecoder(io.LimitReader(r.Body, 16*1024)).Decode(&req); err != nil {
			writeJSON(w, http.StatusBadRequest, map[string]any{"ok": false, "error": "invalid JSON body"})
			return
		}
		if strings.TrimSpace(req.TargetURL) == "" {
			writeJSON(w, http.StatusBadRequest, map[string]any{"ok": false, "error": "target_url is required"})
			return
		}
		ctx, cancel := context.WithTimeout(r.Context(), 12*time.Second)
		defer cancel()
		result := eng.PingPeer(ctx, req.TargetURL, req.Message)
		code := http.StatusOK
		if !result.OK && strings.HasPrefix(result.Error, "forbidden:") {
			code = http.StatusForbidden
		}
		writeJSON(w, code, result)
	}))

	mux.HandleFunc("/v1/call-peer", requireToken(token, func(w http.ResponseWriter, r *http.Request) {
		if r.Method != http.MethodPost {
			writeJSON(w, http.StatusMethodNotAllowed, map[string]any{"ok": false, "error": "method not allowed"})
			return
		}
		var req struct {
			TargetHost string         `json:"target_host"`
			TargetPort int            `json:"target_port"`
			Method     string         `json:"method"`
			Path       string         `json:"path"`
			Body       map[string]any `json:"body"`
		}
		if err := json.NewDecoder(io.LimitReader(r.Body, 128<<10)).Decode(&req); err != nil {
			writeJSON(w, http.StatusBadRequest, map[string]any{"ok": false, "error": "invalid JSON body"})
			return
		}
		if strings.TrimSpace(req.TargetHost) == "" || strings.TrimSpace(req.Path) == "" {
			writeJSON(w, http.StatusBadRequest, map[string]any{"ok": false, "error": "target_host and path are required"})
			return
		}
		ctx, cancel := context.WithTimeout(r.Context(), 35*time.Second)
		defer cancel()
		result := eng.CallPeer(ctx, req.TargetHost, req.TargetPort, engine.BusinessRequest{
			Method: req.Method,
			Path:   req.Path,
			Body:   req.Body,
		})
		writeJSON(w, http.StatusOK, result)
	}))

	mux.HandleFunc("/v1/shutdown", requireToken(token, func(w http.ResponseWriter, r *http.Request) {
		if r.Method != http.MethodPost {
			writeJSON(w, http.StatusMethodNotAllowed, map[string]any{"ok": false, "error": "method not allowed"})
			return
		}
		writeJSON(w, http.StatusOK, map[string]any{"ok": true, "shutting_down": true})
		go triggerShutdown()
	}))

	return mux
}

func main() {
	if len(os.Args) > 1 {
		switch os.Args[1] {
		case "relay":
			remote.RunRelay(os.Args[2:])
			return
		case "mcp":
			remote.RunMCP(os.Args[2:])
			return
		}
	}

	var (
		stateDir   = flag.String("state-dir", "", "directory for tsnet state")
		hostname   = flag.String("hostname", "edca-desktop-proto", "node hostname on the tailnet")
		controlURL = flag.String("control-url", "", "optional self-hosted control server URL")
		ipcPort    = flag.Int("ipc-port", defaultIPCPort, "loopback IPC port")
		protoPort  = flag.Int("proto-port", defaultProtoPort, "prototype service port inside tailnet")
		parentPID  = flag.Int("parent-pid", 0, "optional parent PID; helper exits when parent dies")
		mockMode   = flag.Bool("mock-mode", false, "run loopback-only mock engine for offline tests")
	)
	flag.Parse()

	if *ipcPort <= 0 || *ipcPort > 65535 {
		log.Fatalf("invalid --ipc-port: %d", *ipcPort)
	}
	if *protoPort <= 0 || *protoPort > 65535 {
		log.Fatalf("invalid --proto-port: %d", *protoPort)
	}
	if *ipcPort == forbiddenEDCA || *protoPort == forbiddenEDCA {
		log.Fatalf("forbidden: port %d is reserved for the real EDCA desktop daemon", forbiddenEDCA)
	}

	token := strings.TrimSpace(os.Getenv(tokenEnvVar))
	if token == "" {
		log.Fatalf("missing required environment variable %s", tokenEnvVar)
	}

	cfg := engine.Config{
		StateDir:   *stateDir,
		Hostname:   *hostname,
		ControlURL: *controlURL,
		ProtoPort:  *protoPort,
		MockMode:   *mockMode,
	}

	var (
		eng engine.NetworkEngine
		err error
	)
	if cfg.MockMode {
		eng, err = engine.NewMockEngine(cfg)
	} else {
		eng, err = engine.NewTsnetEngine(cfg)
	}
	if err != nil {
		log.Fatalf("failed to initialize engine: %v", err)
	}

	ln, err := net.Listen("tcp", fmt.Sprintf("127.0.0.1:%d", *ipcPort))
	if err != nil {
		log.Fatalf("failed to bind loopback IPC on 127.0.0.1:%d: %v", *ipcPort, err)
	}

	shutdownCh := make(chan struct{}, 1)
	triggerShutdown := func() {
		select {
		case shutdownCh <- struct{}{}:
		default:
		}
	}
	watchParentProcess(*parentPID, triggerShutdown)

	srv := &http.Server{
		Handler:           newIPCMux(eng, token, triggerShutdown),
		ReadHeaderTimeout: 5 * time.Second,
	}

	go func() {
		if err := srv.Serve(ln); err != nil && !errors.Is(err, http.ErrServerClosed) {
			log.Printf("IPC server error: %v", err)
			triggerShutdown()
		}
	}()

	sigCh := make(chan os.Signal, 1)
	signal.Notify(sigCh, os.Interrupt, syscall.SIGTERM)

	log.Printf("edca-tsnet helper listening on 127.0.0.1:%d (mock=%v)", *ipcPort, cfg.MockMode)

	select {
	case <-shutdownCh:
	case <-sigCh:
	}

	stopCtx, cancel := context.WithTimeout(context.Background(), 5*time.Second)
	defer cancel()
	_ = eng.Stop(stopCtx)
	_ = srv.Shutdown(stopCtx)
}
