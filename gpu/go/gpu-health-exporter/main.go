// Author: Sai Kolanupaka

// gpu-health-exporter publishes NVIDIA GPU health as Prometheus metrics:
// temperature, power, utilisation, memory, ECC errors, PCIe link width and
// generation, and clock throttle reasons.
//
// nvidia-smi runs on a background schedule rather than per scrape, so a hung
// driver shows up as gpu_exporter_up 0 instead of scrape timeouts. Only the
// standard library is used.
//
//	gpu-health-exporter -listen :9835 -interval 15s
package main

import (
	"context"
	"errors"
	"flag"
	"log/slog"
	"net/http"
	"os"
	"os/signal"
	"syscall"
	"time"
)

func newHandler(c *Collector) http.Handler {
	mux := http.NewServeMux()
	mux.HandleFunc("GET /metrics", func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "text/plain; version=0.0.4; charset=utf-8")
		_ = writeMetrics(w, c.Snapshot())
	})
	// Ready once a collection has succeeded and the latest one did too.
	mux.HandleFunc("GET /healthz", func(w http.ResponseWriter, r *http.Request) {
		s := c.Snapshot()
		if s.Err != nil || s.LastSuccess.IsZero() {
			http.Error(w, "nvidia-smi not collecting", http.StatusServiceUnavailable)
			return
		}
		_, _ = w.Write([]byte("ok\n"))
	})
	return mux
}

func main() {
	listen := flag.String("listen", ":9835", "address to serve /metrics and /healthz on")
	interval := flag.Duration("interval", 15*time.Second, "time between nvidia-smi collections")
	timeout := flag.Duration("timeout", 10*time.Second, "limit for one nvidia-smi run")
	nvidiaSMI := flag.String("nvidia-smi", "nvidia-smi", "path to nvidia-smi")
	flag.Parse()

	log := slog.New(slog.NewJSONHandler(os.Stderr, nil))
	ctx, stop := signal.NotifyContext(context.Background(), syscall.SIGINT, syscall.SIGTERM)
	defer stop()

	collector := NewCollector(execRunner, *nvidiaSMI, *timeout)
	go collector.Run(ctx, *interval, log)

	server := &http.Server{
		Addr:              *listen,
		Handler:           newHandler(collector),
		ReadHeaderTimeout: 5 * time.Second,
		WriteTimeout:      10 * time.Second,
		IdleTimeout:       60 * time.Second,
	}
	errs := make(chan error, 1)
	go func() { errs <- server.ListenAndServe() }()
	log.Info("serving", "listen", *listen, "interval", interval.String())

	select {
	case err := <-errs:
		if !errors.Is(err, http.ErrServerClosed) {
			log.Error("server failed", "err", err)
			os.Exit(1)
		}
	case <-ctx.Done():
		shutdown, cancel := context.WithTimeout(context.Background(), 5*time.Second)
		defer cancel()
		if err := server.Shutdown(shutdown); err != nil {
			log.Error("shutdown", "err", err)
		}
	}
}
