package engine

import (
	"context"
	"fmt"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
)

func TestValidateTargetURL(t *testing.T) {
	allowed := map[string]struct{}{
		"100.64.0.10":               {},
		"edca-mobile.tailnet.local": {},
	}
	const protoPort = 47841

	tests := []struct {
		name    string
		raw     string
		wantErr string
	}{
		{
			name: "allows discovered peer ip on proto port and echo path",
			raw:  "http://100.64.0.10:47841/edca-proto/echo",
		},
		{
			name: "allows discovered peer dns with trailing dot",
			raw:  "http://EDCA-MOBILE.tailnet.local.:47841/edca-proto/echo",
		},
		{
			name:    "rejects daemon port 47821",
			raw:     "http://100.64.0.10:47821/edca-proto/echo",
			wantErr: "47821",
		},
		{
			name:    "rejects wrong port",
			raw:     "http://100.64.0.10:8080/edca-proto/echo",
			wantErr: "does not match prototype port",
		},
		{
			name:    "rejects missing port",
			raw:     "http://100.64.0.10/edca-proto/echo",
			wantErr: "explicitly specify",
		},
		{
			name:    "rejects disallowed path",
			raw:     "http://100.64.0.10:47841/edca-proto/health",
			wantErr: "path must be",
		},
		{
			name:    "rejects undiscovered host",
			raw:     "http://example.com:47841/edca-proto/echo",
			wantErr: "not a discovered peer",
		},
		{
			name:    "rejects query string",
			raw:     "http://100.64.0.10:47841/edca-proto/echo?x=1",
			wantErr: "query parameters",
		},
		{
			name:    "rejects userinfo",
			raw:     "http://user:pass@100.64.0.10:47841/edca-proto/echo",
			wantErr: "userinfo",
		},
	}

	for _, tc := range tests {
		t.Run(tc.name, func(t *testing.T) {
			_, err := validateTargetURL(tc.raw, protoPort, allowed)
			if tc.wantErr == "" {
				if err != nil {
					t.Fatalf("expected nil error, got %v", err)
				}
				return
			}
			if err == nil || !strings.Contains(err.Error(), tc.wantErr) {
				t.Fatalf("expected error containing %q, got %v", tc.wantErr, err)
			}
		})
	}
}

func TestDisableRedirects(t *testing.T) {
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Path == "/redirect" {
			http.Redirect(w, r, "/target", http.StatusFound)
			return
		}
		w.WriteHeader(http.StatusOK)
	}))
	defer srv.Close()

	client := srv.Client()
	disableRedirects(client)
	resp, err := client.Get(srv.URL + "/redirect")
	if err != nil {
		t.Fatalf("unexpected error: %v", err)
	}
	defer resp.Body.Close()
	if resp.StatusCode != http.StatusFound {
		t.Fatalf("expected 302 without following redirect, got %d", resp.StatusCode)
	}
}

func TestMockEngineLifecycleAndPing(t *testing.T) {
	eng, err := NewMockEngine(Config{
		StateDir:  t.TempDir(),
		Hostname:  "edca-test-mock",
		ProtoPort: 0,
		MockMode:  true,
	})
	if err != nil {
		t.Fatalf("NewMockEngine failed: %v", err)
	}

	if err := eng.Start(context.Background()); err != nil {
		t.Fatalf("Start failed: %v", err)
	}
	defer eng.Stop(context.Background())

	st := eng.Status()
	if st.State != "running" || st.Mode != "mock" || st.ProtoPort <= 0 {
		t.Fatalf("unexpected status: %+v", st)
	}

	target := fmt.Sprintf("http://127.0.0.1:%d/edca-proto/echo", st.ProtoPort)
	res := eng.PingPeer(context.Background(), target, "hello mock")
	if !res.OK || !res.Simulated || res.StatusCode != http.StatusOK {
		t.Fatalf("PingPeer failed: %+v", res)
	}

	blocked := eng.PingPeer(context.Background(), "http://127.0.0.1:47821/edca-proto/echo", "nope")
	if blocked.OK || !strings.Contains(blocked.Error, "47821") {
		t.Fatalf("expected port 47821 to be blocked, got: %+v", blocked)
	}

	if err := eng.Stop(context.Background()); err != nil {
		t.Fatalf("Stop failed: %v", err)
	}
	if got := eng.Status().State; got != "stopped" {
		t.Fatalf("expected stopped state, got %q", got)
	}
}
