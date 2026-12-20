package engine

import (
	"bytes"
	"compress/gzip"
	"io"
	"net/http"
	"os"
	"strconv"
	"strings"
	"tailscale.com/tsnet"
	"time"
)

func withBusiness(s *tsnet.Server, proto http.Handler) http.Handler {
	port, err := strconv.Atoi(os.Getenv("EDCA_LINK_PORT"))
	token := os.Getenv("EDCA_LINK_KEY")
	if err != nil || port < 1024 || port > 65535 || port == 47821 || len(token) < 32 {
		return proto
	}
	endpoint := "http://127.0.0.1:" + strconv.Itoa(port) + "/request"
	client := &http.Client{
		Transport: &http.Transport{
			MaxIdleConns:        8,
			MaxIdleConnsPerHost: 8,
			IdleConnTimeout:     30 * time.Second,
		},
		Timeout: 35 * time.Second,
	}
	disableRedirects(client)
	return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Path != "/edca-link/request" {
			proto.ServeHTTP(w, r)
			return
		}
		w.Header().Set("Content-Type", "application/json")
		deny := func(code int) { w.WriteHeader(code); io.WriteString(w, `{"error":"link_rejected"}`) }
		if r.Method != "POST" || r.Header.Get("Content-Type") != "application/json" || r.URL.RawQuery != "" {
			deny(400)
			return
		}
		lc, err := s.LocalClient()
		if err != nil {
			deny(503)
			return
		}
		who, err := lc.WhoIs(r.Context(), r.RemoteAddr)
		if err != nil || who == nil || who.Node == nil || who.Node.StableID == "" {
			deny(403)
			return
		}
		body, err := io.ReadAll(http.MaxBytesReader(w, r.Body, 128<<10))
		if err != nil {
			deny(413)
			return
		}
		req, err := http.NewRequestWithContext(r.Context(), "POST", endpoint, bytes.NewReader(body))
		if err != nil {
			deny(500)
			return
		}
		req.Header.Set("X-Link-Key", token)
		req.Header.Set("X-Link-Peer", string(who.Node.StableID))
		resp, err := client.Do(req)
		if err != nil {
			deny(502)
			return
		}
		defer resp.Body.Close()
		if resp.StatusCode/100 == 3 {
			deny(502)
			return
		}
		respBody, err := io.ReadAll(io.LimitReader(resp.Body, (8<<20)+1))
		if err != nil {
			deny(502)
			return
		}
		if len(respBody) > 1024 && strings.Contains(r.Header.Get("Accept-Encoding"), "gzip") {
			var gzBuf bytes.Buffer
			if gz, gzErr := gzip.NewWriterLevel(&gzBuf, gzip.BestSpeed); gzErr == nil {
				_, wErr := gz.Write(respBody)
				cErr := gz.Close()
				if wErr == nil && cErr == nil && gzBuf.Len() < len(respBody) {
					w.Header().Set("Content-Encoding", "gzip")
					w.Header().Set("Vary", "Accept-Encoding")
					w.WriteHeader(resp.StatusCode)
					_, _ = w.Write(gzBuf.Bytes())
					return
				}
			}
		}
		w.WriteHeader(resp.StatusCode)
		_, _ = w.Write(respBody)
	})
}
