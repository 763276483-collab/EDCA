package engine

import (
	"bytes"
	"compress/gzip"
	"context"
	"encoding/json"
	"fmt"
	"io"
	"net"
	"net/http"
	"strconv"
	"strings"
	"time"
)

// BusinessRequest mirrors the /edca-link/request envelope accepted by EDCA Host PC.
type BusinessRequest struct {
	Method string         `json:"method"`
	Path   string         `json:"path"`
	Body   map[string]any `json:"body,omitempty"`
}

// BusinessResponse represents the decoded reply from a remote EDCA Host PC.
type BusinessResponse struct {
	OK         bool           `json:"ok"`
	StatusCode int            `json:"status_code,omitempty"`
	Body       map[string]any `json:"body,omitempty"`
	Error      string         `json:"error,omitempty"`
	LatencyMS  int64          `json:"latency_ms"`
}

// CallPeerHTTP sends one EDCA link business request to http://<targetHost>:<targetPort>/edca-link/request
// using the supplied HTTP client (either tsnet.Server.HTTPClient() or a direct net/http client).
func CallPeerHTTP(ctx context.Context, client *http.Client, targetHost string, targetPort int, req BusinessRequest) BusinessResponse {
	res := BusinessResponse{}
	host := strings.TrimSpace(strings.TrimSuffix(targetHost, "."))
	if host == "" {
		res.Error = "target_host is required"
		return res
	}
	if targetPort <= 0 {
		targetPort = 47841
	}
	if targetPort == 47821 || targetPort > 65535 {
		res.Error = fmt.Sprintf("forbidden or invalid target port: %d", targetPort)
		return res
	}
	method := strings.ToUpper(strings.TrimSpace(req.Method))
	if method == "" {
		method = http.MethodGet
	}
	path := strings.TrimSpace(req.Path)
	if !strings.HasPrefix(path, "/api/") {
		res.Error = "request path must start with /api/"
		return res
	}
	bodyMap := req.Body
	if bodyMap == nil {
		bodyMap = map[string]any{}
	}
	payload, err := json.Marshal(BusinessRequest{
		Method: method,
		Path:   path,
		Body:   bodyMap,
	})
	if err != nil {
		res.Error = err.Error()
		return res
	}
	if len(payload) > 128<<10 {
		res.Error = "request payload exceeds 128KB limit"
		return res
	}

	targetURL := "http://" + net.JoinHostPort(host, strconv.Itoa(targetPort)) + "/edca-link/request"
	httpReq, err := http.NewRequestWithContext(ctx, http.MethodPost, targetURL, bytes.NewReader(payload))
	if err != nil {
		res.Error = err.Error()
		return res
	}
	httpReq.Header.Set("Content-Type", "application/json")
	httpReq.Header.Set("Accept-Encoding", "gzip")

	if client == nil {
		client = &http.Client{Timeout: 35 * time.Second}
	}
	// Clone check-redirect guardrail without mutating shared client unnecessarily.
	localClient := *client
	if localClient.Timeout <= 0 {
		localClient.Timeout = 35 * time.Second
	}
	disableRedirects(&localClient)

	start := time.Now()
	resp, err := localClient.Do(httpReq)
	res.LatencyMS = time.Since(start).Milliseconds()
	if err != nil {
		res.Error = err.Error()
		return res
	}
	defer resp.Body.Close()
	res.StatusCode = resp.StatusCode

	var reader io.Reader = io.LimitReader(resp.Body, (8<<20)+1)
	if strings.EqualFold(resp.Header.Get("Content-Encoding"), "gzip") {
		gz, gzErr := gzip.NewReader(reader)
		if gzErr != nil {
			res.Error = fmt.Sprintf("gzip decode failed: %v", gzErr)
			return res
		}
		defer gz.Close()
		reader = io.LimitReader(gz, (8<<20)+1)
	}
	raw, err := io.ReadAll(reader)
	if err != nil {
		res.Error = fmt.Sprintf("read response failed: %v", err)
		return res
	}
	if len(raw) > 8<<20 {
		res.Error = "response exceeds 8MB limit"
		return res
	}

	var decoded map[string]any
	if len(bytes.TrimSpace(raw)) > 0 {
		if jErr := json.Unmarshal(raw, &decoded); jErr == nil {
			res.Body = decoded
		}
	}
	res.OK = resp.StatusCode >= 200 && resp.StatusCode < 300
	if !res.OK {
		if decoded != nil {
			if msg, ok := decoded["error"].(string); ok && msg != "" {
				res.Error = msg
			} else if msg, ok := decoded["reason"].(string); ok && msg != "" {
				res.Error = msg
			}
		}
		if res.Error == "" {
			res.Error = fmt.Sprintf("host returned HTTP %d", resp.StatusCode)
		}
	}
	return res
}

// CallPeer sends an authenticated business request through the embedded tsnet server.
func (e *TsnetEngine) CallPeer(ctx context.Context, targetHost string, targetPort int, req BusinessRequest) BusinessResponse {
	e.mu.RLock()
	s := e.server
	st := cloneStatus(e.status)
	e.mu.RUnlock()
	if s == nil || st.State != "running" {
		return BusinessResponse{OK: false, Error: "tsnet engine is not running"}
	}
	if targetPort <= 0 {
		targetPort = st.ProtoPort
	}
	client := s.HTTPClient()
	client.Timeout = 35 * time.Second
	return CallPeerHTTP(ctx, client, targetHost, targetPort, req)
}

// CallPeer in MockEngine allows loopback testing of client-to-host business calls.
func (m *MockEngine) CallPeer(ctx context.Context, targetHost string, targetPort int, req BusinessRequest) BusinessResponse {
	st := m.Status()
	if st.State != "running" {
		return BusinessResponse{OK: false, Error: "mock engine is not running"}
	}
	if targetPort <= 0 {
		targetPort = st.ProtoPort
	}
	client := &http.Client{Timeout: 10 * time.Second}
	return CallPeerHTTP(ctx, client, targetHost, targetPort, req)
}
