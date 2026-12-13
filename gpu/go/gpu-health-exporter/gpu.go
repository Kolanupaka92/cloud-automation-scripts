// Author: Sai Kolanupaka

package main

import (
	"encoding/csv"
	"fmt"
	"io"
	"math"
	"strconv"
	"strings"
)

// queryFields is the --query-gpu list, in the order parseGPUs expects.
var queryFields = []string{
	"index", "pci.bus_id", "name", "uuid",
	"temperature.gpu", "power.draw", "utilization.gpu", "memory.used", "memory.total",
	"clocks_throttle_reasons.active",
	"ecc.errors.corrected.volatile.total", "ecc.errors.uncorrected.volatile.total",
	"pcie.link.gen.current", "pcie.link.gen.max", "pcie.link.width.current", "pcie.link.width.max",
}

// GPU is one row of nvidia-smi output. Numeric fields are NaN where the GPU
// does not report them ("[N/A]", "[Not Supported]"), so a missing value is
// left out of the metrics rather than published as zero.
type GPU struct {
	Index, BusID, Name, UUID string

	TemperatureC, PowerW, UtilizationPct, MemUsedMiB, MemTotalMiB float64
	ThrottleReasons                                               uint64
	ThrottleKnown                                                 bool
	ECCCorrected, ECCUncorrected                                  float64
	PCIeGen, PCIeGenMax, PCIeWidth, PCIeWidthMax                  float64
}

// throttleReasons are the clocks_throttle_reasons bits worth alerting on, by name.
var throttleReasons = []struct {
	bit  uint64
	name string
}{
	{0x4, "sw_power_cap"},
	{0x8, "hw_slowdown"},
	{0x20, "sw_thermal_slowdown"},
	{0x40, "hw_thermal_slowdown"},
	{0x80, "hw_power_brake"},
}

func parseNumber(field string) float64 {
	field = strings.TrimSpace(field)
	if field == "" || strings.HasPrefix(field, "[") {
		return math.NaN()
	}
	v, err := strconv.ParseFloat(field, 64)
	if err != nil {
		return math.NaN()
	}
	return v
}

// parseGPUs reads `nvidia-smi --query-gpu=<queryFields> --format=csv,noheader,nounits`.
func parseGPUs(r io.Reader) ([]GPU, error) {
	reader := csv.NewReader(r)
	reader.TrimLeadingSpace = true
	reader.FieldsPerRecord = len(queryFields)

	var gpus []GPU
	for {
		rec, err := reader.Read()
		if err == io.EOF {
			return gpus, nil
		}
		if err != nil {
			return nil, fmt.Errorf("nvidia-smi output: %w", err)
		}
		for i := range rec {
			rec[i] = strings.TrimSpace(rec[i])
		}
		g := GPU{
			Index: rec[0], BusID: rec[1], Name: rec[2], UUID: rec[3],
			TemperatureC:   parseNumber(rec[4]),
			PowerW:         parseNumber(rec[5]),
			UtilizationPct: parseNumber(rec[6]),
			MemUsedMiB:     parseNumber(rec[7]),
			MemTotalMiB:    parseNumber(rec[8]),
			ECCCorrected:   parseNumber(rec[10]),
			ECCUncorrected: parseNumber(rec[11]),
			PCIeGen:        parseNumber(rec[12]),
			PCIeGenMax:     parseNumber(rec[13]),
			PCIeWidth:      parseNumber(rec[14]),
			PCIeWidthMax:   parseNumber(rec[15]),
		}
		if bits, err := strconv.ParseUint(strings.TrimPrefix(rec[9], "0x"), 16, 64); err == nil {
			g.ThrottleReasons, g.ThrottleKnown = bits, true
		}
		gpus = append(gpus, g)
	}
}
