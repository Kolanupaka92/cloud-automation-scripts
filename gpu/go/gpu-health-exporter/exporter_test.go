// Author: Sai Kolanupaka

package main

import (
	"context"
	"errors"
	"io"
	"log/slog"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync"
	"testing"
	"time"
)

const twoGPUs = `0, 00000000:18:00.0, NVIDIA H100 80GB HBM3, GPU-aaa, 41, 118.52, 97, 70321, 81559, 0x0000000000000000, 3, 0, 5, 5, 16, 16
1, 00000000:2A:00.0, NVIDIA H100 80GB HBM3, GPU-bbb, 88, 699.10, 100, 80100, 81559, 0x0000000000000048, [N/A], 2, 4, 5, 8, 16
`

func fakeRunner(out string, err error) Runner {
	return func(context.Context, string, ...string) ([]byte, error) { return []byte(out), err }
}

func TestParseGPUs(t *testing.T) {
	gpus, err := parseGPUs(strings.NewReader(twoGPUs))
	if err != nil {
		t.Fatal(err)
	}
	if len(gpus) != 2 {
		t.Fatalf("got %d GPUs, want 2", len(gpus))
	}
	g := gpus[1]
	if g.TemperatureC != 88 || g.PCIeWidth != 8 || g.ECCUncorrected != 2 {
		t.Errorf("unexpected values: %+v", g)
	}
	if g.ECCCorrected == g.ECCCorrected { // NaN is the only value not equal to itself
		t.Errorf("[N/A] should parse as NaN, got %v", g.ECCCorrected)
	}
	if !g.ThrottleKnown || g.ThrottleReasons != 0x48 {
		t.Errorf("throttle bits = %#x known=%v", g.ThrottleReasons, g.ThrottleKnown)
	}
}

func TestParseRejectsWrongFieldCount(t *testing.T) {
	if _, err := parseGPUs(strings.NewReader("0, 00000000:18:00.0\n")); err == nil {
		t.Fatal("expected an error for a short row")
	}
}

func TestMetricsOutput(t *testing.T) {
	c := NewCollector(fakeRunner(twoGPUs, nil), "nvidia-smi", time.Second)
	c.now = func() time.Time { return time.Unix(1700000000, 0) }
	if err := c.Collect(context.Background()); err != nil {
		t.Fatal(err)
	}
	var b strings.Builder
	if err := writeMetrics(&b, c.Snapshot()); err != nil {
		t.Fatal(err)
	}
	out := b.String()
	for _, want := range []string{
		"gpu_exporter_up 1\n",
		"gpu_exporter_last_success_timestamp_seconds 1700000000\n",
		"gpu_count 2\n",
		`gpu_pcie_link_width{gpu="1",bus_id="00000000:2A:00.0",uuid="GPU-bbb",model="NVIDIA H100 80GB HBM3"} 8`,
		`gpu_clock_throttle_active{gpu="1",bus_id="00000000:2A:00.0",uuid="GPU-bbb",model="NVIDIA H100 80GB HBM3",reason="hw_slowdown"} 1`,
		`gpu_clock_throttle_active{gpu="1",bus_id="00000000:2A:00.0",uuid="GPU-bbb",model="NVIDIA H100 80GB HBM3",reason="hw_thermal_slowdown"} 1`,
		`gpu_clock_throttle_active{gpu="0",bus_id="00000000:18:00.0",uuid="GPU-aaa",model="NVIDIA H100 80GB HBM3",reason="hw_slowdown"} 0`,
		`gpu_utilization_ratio{gpu="0",bus_id="00000000:18:00.0",uuid="GPU-aaa",model="NVIDIA H100 80GB HBM3"} 0.97`,
	} {
		if !strings.Contains(out, want) {
			t.Errorf("missing %q in:\n%s", want, out)
		}
	}
	if strings.Contains(out, `gpu_ecc_corrected_volatile_errors{gpu="1"`) {
		t.Error("an [N/A] value must be left out, not published")
	}
}

func TestLabelEscaping(t *testing.T) {
	var b strings.Builder
	m := &metricWriter{w: &b}
	m.sample("x", [][2]string{{"model", "a\"b\\c\nd"}}, 1)
	if got, want := b.String(), `x{model="a\"b\\c\nd"} 1`+"\n"; got != want {
		t.Errorf("got %q, want %q", got, want)
	}
}

func TestFailedCollectionKeepsLastGoodData(t *testing.T) {
	c := NewCollector(fakeRunner(twoGPUs, nil), "nvidia-smi", time.Second)
	if err := c.Collect(context.Background()); err != nil {
		t.Fatal(err)
	}
	c.run = fakeRunner("", errors.New("driver hung"))
	if err := c.Collect(context.Background()); err == nil {
		t.Fatal("expected the failure to be returned")
	}
	s := c.Snapshot()
	if s.Err == nil || len(s.GPUs) != 2 {
		t.Fatalf("want error and 2 stale GPUs, got err=%v gpus=%d", s.Err, len(s.GPUs))
	}
	var b strings.Builder
	_ = writeMetrics(&b, s)
	if !strings.Contains(b.String(), "gpu_exporter_up 0\n") {
		t.Error("gpu_exporter_up should be 0 after a failed collection")
	}
}

func TestCollectionTimeoutIsEnforced(t *testing.T) {
	hang := func(ctx context.Context, _ string, _ ...string) ([]byte, error) {
		<-ctx.Done()
		return nil, ctx.Err()
	}
	c := NewCollector(hang, "nvidia-smi", 20*time.Millisecond)
	start := time.Now()
	if err := c.Collect(context.Background()); !errors.Is(err, context.DeadlineExceeded) {
		t.Fatalf("want deadline exceeded, got %v", err)
	}
	if time.Since(start) > time.Second {
		t.Fatal("timeout not enforced")
	}
}

func TestHandlers(t *testing.T) {
	c := NewCollector(fakeRunner("", errors.New("not yet")), "nvidia-smi", time.Second)
	srv := httptest.NewServer(newHandler(c))
	defer srv.Close()

	get := func(path string) (int, string) {
		resp, err := http.Get(srv.URL + path)
		if err != nil {
			t.Fatal(err)
		}
		defer resp.Body.Close()
		body, _ := io.ReadAll(resp.Body)
		return resp.StatusCode, string(body)
	}

	if code, _ := get("/healthz"); code != http.StatusServiceUnavailable {
		t.Errorf("healthz before any collection = %d, want 503", code)
	}
	c.run = fakeRunner(twoGPUs, nil)
	_ = c.Collect(context.Background())
	if code, _ := get("/healthz"); code != http.StatusOK {
		t.Errorf("healthz after a good collection = %d, want 200", code)
	}
	if code, body := get("/metrics"); code != http.StatusOK || !strings.Contains(body, "gpu_count 2") {
		t.Errorf("metrics = %d %q", code, body)
	}
	resp, err := http.Post(srv.URL+"/metrics", "text/plain", nil)
	if err != nil {
		t.Fatal(err)
	}
	resp.Body.Close()
	if resp.StatusCode != http.StatusMethodNotAllowed {
		t.Errorf("POST /metrics = %d, want 405", resp.StatusCode)
	}
}

// Scrapes and collections run concurrently; go test -race checks the locking.
func TestConcurrentScrapesAndCollections(t *testing.T) {
	c := NewCollector(fakeRunner(twoGPUs, nil), "nvidia-smi", time.Second)
	ctx, cancel := context.WithCancel(context.Background())
	done := make(chan struct{})
	go func() {
		c.Run(ctx, time.Millisecond, slog.New(slog.NewTextHandler(io.Discard, nil)))
		close(done)
	}()

	var wg sync.WaitGroup
	for i := 0; i < 8; i++ {
		wg.Add(1)
		go func() {
			defer wg.Done()
			for j := 0; j < 50; j++ {
				_ = writeMetrics(io.Discard, c.Snapshot())
			}
		}()
	}
	wg.Wait()
	cancel()
	select {
	case <-done:
	case <-time.After(time.Second):
		t.Fatal("Run did not stop after cancel")
	}
}
