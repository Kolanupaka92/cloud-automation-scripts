// Author: Sai Kolanupaka

package main

import (
	"fmt"
	"io"
	"math"
	"strings"
)

var labelEscaper = strings.NewReplacer(`\`, `\\`, `"`, `\"`, "\n", `\n`)

type metricWriter struct {
	w   io.Writer
	err error
}

func (m *metricWriter) header(name, kind, help string) {
	m.printf("# HELP %s %s\n# TYPE %s %s\n", name, help, name, kind)
}

func (m *metricWriter) sample(name string, labels [][2]string, value float64) {
	if math.IsNaN(value) {
		return // not reported by this GPU; absent beats a misleading zero
	}
	var b strings.Builder
	for i, kv := range labels {
		if i > 0 {
			b.WriteByte(',')
		}
		fmt.Fprintf(&b, `%s="%s"`, kv[0], labelEscaper.Replace(kv[1]))
	}
	m.printf("%s{%s} %g\n", name, b.String(), value)
}

func (m *metricWriter) printf(format string, args ...any) {
	if m.err == nil {
		_, m.err = fmt.Fprintf(m.w, format, args...)
	}
}

// writeMetrics renders a snapshot in the Prometheus text exposition format.
func writeMetrics(w io.Writer, s Snapshot) error {
	m := &metricWriter{w: w}
	up := 0.0
	if s.Err == nil {
		up = 1
	}
	m.header("gpu_exporter_up", "gauge", "Whether the last nvidia-smi collection succeeded.")
	m.printf("gpu_exporter_up %g\n", up)
	m.header("gpu_exporter_last_success_timestamp_seconds", "gauge", "Unix time of the last good collection.")
	if !s.LastSuccess.IsZero() {
		m.printf("gpu_exporter_last_success_timestamp_seconds %d\n", s.LastSuccess.Unix())
	}
	m.header("gpu_count", "gauge", "GPUs listed by nvidia-smi in the last good collection.")
	m.printf("gpu_count %d\n", len(s.GPUs))

	type gauge struct {
		name, help string
		value      func(GPU) float64
	}
	gauges := []gauge{
		{"gpu_temperature_celsius", "GPU core temperature.", func(g GPU) float64 { return g.TemperatureC }},
		{"gpu_power_watts", "Board power draw.", func(g GPU) float64 { return g.PowerW }},
		{"gpu_utilization_ratio", "GPU busy fraction, 0 to 1.", func(g GPU) float64 { return g.UtilizationPct / 100 }},
		{"gpu_memory_used_bytes", "Framebuffer memory in use.", func(g GPU) float64 { return g.MemUsedMiB * 1024 * 1024 }},
		{"gpu_memory_total_bytes", "Framebuffer memory size.", func(g GPU) float64 { return g.MemTotalMiB * 1024 * 1024 }},
		{"gpu_ecc_corrected_volatile_errors", "Corrected ECC errors since the last reset.", func(g GPU) float64 { return g.ECCCorrected }},
		{"gpu_ecc_uncorrected_volatile_errors", "Uncorrected ECC errors since the last reset; any is a drain.", func(g GPU) float64 { return g.ECCUncorrected }},
		{"gpu_pcie_link_generation", "Current PCIe generation; drops at idle by design.", func(g GPU) float64 { return g.PCIeGen }},
		{"gpu_pcie_link_generation_max", "Maximum PCIe generation.", func(g GPU) float64 { return g.PCIeGenMax }},
		{"gpu_pcie_link_width", "Current PCIe lane count; below max means a hardware fault.", func(g GPU) float64 { return g.PCIeWidth }},
		{"gpu_pcie_link_width_max", "Maximum PCIe lane count.", func(g GPU) float64 { return g.PCIeWidthMax }},
	}
	for _, gg := range gauges {
		m.header(gg.name, "gauge", gg.help)
		for _, g := range s.GPUs {
			m.sample(gg.name, gpuLabels(g), gg.value(g))
		}
	}

	m.header("gpu_clock_throttle_active", "gauge", "1 while the named throttle reason holds clocks down.")
	for _, g := range s.GPUs {
		if !g.ThrottleKnown {
			continue
		}
		for _, r := range throttleReasons {
			active := 0.0
			if g.ThrottleReasons&r.bit != 0 {
				active = 1
			}
			m.sample("gpu_clock_throttle_active", append(gpuLabels(g), [2]string{"reason", r.name}), active)
		}
	}
	return m.err
}

func gpuLabels(g GPU) [][2]string {
	return [][2]string{{"gpu", g.Index}, {"bus_id", g.BusID}, {"uuid", g.UUID}, {"model", g.Name}}
}
