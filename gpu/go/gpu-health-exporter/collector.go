// Author: Sai Kolanupaka

package main

import (
	"bytes"
	"context"
	"log/slog"
	"os/exec"
	"strings"
	"sync"
	"time"
)

// Runner executes a command and returns its stdout. Swapped out in tests.
type Runner func(ctx context.Context, name string, args ...string) ([]byte, error)

func execRunner(ctx context.Context, name string, args ...string) ([]byte, error) {
	var stdout, stderr bytes.Buffer
	cmd := exec.CommandContext(ctx, name, args...)
	cmd.Stdout, cmd.Stderr = &stdout, &stderr
	if err := cmd.Run(); err != nil {
		return nil, &commandError{err: err, stderr: strings.TrimSpace(stderr.String())}
	}
	return stdout.Bytes(), nil
}

type commandError struct {
	err    error
	stderr string
}

func (e *commandError) Error() string { return e.err.Error() + ": " + e.stderr }
func (e *commandError) Unwrap() error { return e.err }

// Snapshot is what a scrape sees: the last good GPU list, plus whether the
// most recent collection failed. A failed collection keeps the previous GPUs
// so dashboards do not blank, while gpu_exporter_up goes to 0.
type Snapshot struct {
	GPUs        []GPU
	LastSuccess time.Time
	Err         error
}

// Collector runs nvidia-smi on its own schedule, so a slow or hung driver
// never makes a Prometheus scrape time out.
type Collector struct {
	run       Runner
	nvidiaSMI string
	timeout   time.Duration
	now       func() time.Time

	mu       sync.RWMutex
	snapshot Snapshot
}

func NewCollector(run Runner, nvidiaSMI string, timeout time.Duration) *Collector {
	return &Collector{run: run, nvidiaSMI: nvidiaSMI, timeout: timeout, now: time.Now}
}

// Collect runs nvidia-smi once and updates the snapshot.
func (c *Collector) Collect(ctx context.Context) error {
	ctx, cancel := context.WithTimeout(ctx, c.timeout)
	defer cancel()

	out, err := c.run(ctx, c.nvidiaSMI,
		"--query-gpu="+strings.Join(queryFields, ","), "--format=csv,noheader,nounits")
	var gpus []GPU
	if err == nil {
		gpus, err = parseGPUs(bytes.NewReader(out))
	}

	c.mu.Lock()
	defer c.mu.Unlock()
	c.snapshot.Err = err
	if err == nil {
		c.snapshot.GPUs = gpus
		c.snapshot.LastSuccess = c.now()
	}
	return err
}

// Snapshot returns a copy that is safe to read while collection continues.
func (c *Collector) Snapshot() Snapshot {
	c.mu.RLock()
	defer c.mu.RUnlock()
	s := c.snapshot
	s.GPUs = append([]GPU(nil), s.GPUs...)
	return s
}

// Run collects every interval until ctx is cancelled.
func (c *Collector) Run(ctx context.Context, interval time.Duration, log *slog.Logger) {
	ticker := time.NewTicker(interval)
	defer ticker.Stop()
	for {
		if err := c.Collect(ctx); err != nil && ctx.Err() == nil {
			log.Warn("collection failed", "err", err)
		}
		select {
		case <-ctx.Done():
			return
		case <-ticker.C:
		}
	}
}
