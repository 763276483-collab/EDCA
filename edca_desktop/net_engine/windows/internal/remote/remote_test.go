package remote

import (
	"bytes"
	"context"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"net/url"
	"strconv"
	"strings"
	"testing"

	"edca.local/tsnet-helper/internal/engine"
)

func TestMCPStdioAndRelayRoundtrip(t *testing.T) {
	// Simulated EDCA Host PC /edca-link/request gateway
	authorized := false
	savedMemories := []map[string]any{}

	hostSrv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Path != "/edca-link/request" || r.Method != http.MethodPost {
			w.WriteHeader(http.StatusNotFound)
			return
		}
		var env engine.BusinessRequest
		if err := json.NewDecoder(r.Body).Decode(&env); err != nil {
			w.WriteHeader(http.StatusBadRequest)
			return
		}
		w.Header().Set("Content-Type", "application/json")
		if !authorized {
			w.WriteHeader(http.StatusForbidden)
			_, _ = w.Write([]byte(`{"error":"device_not_authorized"}`))
			return
		}
		switch env.Path {
		case "/api/health":
			_ = json.NewEncoder(w).Encode(map[string]any{"ok": true, "scopes": []string{"mcp"}, "mcp_ready": true})
		case "/api/agent/handshake":
			_ = json.NewEncoder(w).Encode(map[string]any{
				"ok":             true,
				"connection_id":  "conn_link_pc2",
				"allowed_spaces": []string{"personal"},
				"retrieval_mode": "hybrid_bge_lexical",
			})
		case "/api/agent/ingest":
			rec := map[string]any{
				"memory_id": "mem_remote_001",
				"summary":   env.Body["text"],
				"keywords":  env.Body["keywords"],
			}
			savedMemories = append(savedMemories, rec)
			_ = json.NewEncoder(w).Encode(map[string]any{
				"accepted":       true,
				"memory_created": "mem_remote_001",
				"keywords":       env.Body["keywords"],
			})
		case "/api/agent/retrieve":
			_ = json.NewEncoder(w).Encode(map[string]any{
				"status":          "ok",
				"boundary_notice": "以下为历史参考片段：",
				"records_text":    "[r1|user] 测试跨电脑记忆写入成功",
				"sent_count":      1,
				"retrieval_mode":  "hybrid_bge_lexical",
				"items":           []map[string]any{{"short_id": "r1", "memory_id": "mem_remote_001"}},
			})
		case "/api/agent/fragment":
			_ = json.NewEncoder(w).Encode(map[string]any{
				"ok":     true,
				"memory": map[string]any{"memory_id": env.Body["memory_id"], "verbatim_quote": "完整原文内容"},
			})
		default:
			w.WriteHeader(http.StatusForbidden)
			_, _ = w.Write([]byte(`{"error":"operation_not_allowed"}`))
		}
	}))
	defer hostSrv.Close()

	u, _ := url.Parse(hostSrv.URL)
	port, _ := strconv.Atoi(u.Port())

	caller := &DirectTailscaleCaller{TargetHost: u.Hostname(), TargetPort: port}

	// 1. Before authorization: self-test returns friendly 403 hint
	resp := HandleJSONRPC(context.Background(), map[string]any{
		"jsonrpc": "2.0", "id": 1, "method": "tools/call",
		"params": map[string]any{"name": "edca_connection_self_test", "arguments": map[string]any{}},
	}, "antigravity", caller)
	resObj := resp["result"].(map[string]any)
	if !resObj["isError"].(bool) {
		t.Fatalf("expected isError=true before authorization, got %+v", resp)
	}
	txt := resObj["content"].([]map[string]any)[0]["text"].(string)
	if !strings.Contains(txt, "remote_mcp_not_authorized") {
		t.Fatalf("expected remote_mcp_not_authorized hint, got %s", txt)
	}

	// 2. Authorize host, then test full MCP stdio stream (initialize -> list -> save -> search -> read_fragment)
	authorized = true
	inLines := []string{
		`{"jsonrpc":"2.0","id":1,"method":"initialize","params":{}}`,
		`{"jsonrpc":"2.0","method":"notifications/initialized"}`,
		`{"jsonrpc":"2.0","id":2,"method":"tools/list","params":{}}`,
		`{"jsonrpc":"2.0","id":3,"method":"tools/call","params":{"name":"edca_save_memory","arguments":{"text":"测试跨电脑记忆写入成功","keywords":["跨电脑","Tailscale"],"category":"项目进展","importance":0.8}}}`,
		`{"jsonrpc":"2.0","id":4,"method":"tools/call","params":{"name":"edca_search_memory","arguments":{"query":"跨电脑记忆"}}}`,
		`{"jsonrpc":"2.0","id":5,"method":"tools/call","params":{"name":"edca_read_fragment","arguments":{"memory_id":"mem_remote_001"}}}`,
	}
	var outBuf bytes.Buffer
	ServeStdio(strings.NewReader(strings.Join(inLines, "\n")+"\n"), &outBuf, "antigravity", caller)

	outLines := strings.Split(strings.TrimSpace(outBuf.String()), "\n")
	if len(outLines) != 5 {
		t.Fatalf("expected 5 JSON-RPC responses (notification skipped), got %d: %s", len(outLines), outBuf.String())
	}
	if len(savedMemories) != 1 {
		t.Fatalf("expected 1 saved memory on host, got %d", len(savedMemories))
	}
	if !strings.Contains(outLines[3], "edca_memory_candidates") || !strings.Contains(outLines[3], "mem_remote_001") {
		t.Fatalf("unexpected search response: %s", outLines[3])
	}
	if !strings.Contains(outLines[4], "完整原文内容") {
		t.Fatalf("unexpected fragment response: %s", outLines[4])
	}

	// 3. Test RelayServer proxy + probe in direct mode
	rs, err := NewRelayServer(t.TempDir(), "edca-link.exe")
	if err != nil {
		t.Fatalf("NewRelayServer failed: %v", err)
	}
	rs.cfg.Mode = "direct"
	rs.cfg.TargetHost = u.Hostname()
	rs.cfg.TargetPort = port
	probe := rs.Probe(context.Background())
	if !probe.OK || !probe.MCPReady || len(probe.AllowedSpaces) != 1 || probe.AllowedSpaces[0] != "personal" {
		t.Fatalf("unexpected probe result: %+v", probe)
	}
}
