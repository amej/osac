package main

import (
	"strconv"
	"strings"
	"testing"
)

func TestVolumeMaxConcurrentReconciles(t *testing.T) {
	tests := []struct {
		name string
		set  bool
		env  string
		want int
	}{
		{name: "unset defaults to one", set: false, want: 1},
		{name: "lower boundary", set: true, env: "1", want: 1},
		{name: "upper boundary", set: true, env: "10", want: 10},
	}
	for _, test := range tests {
		t.Run(test.name, func(t *testing.T) {
			got, err := parseVolumeMaxConcurrentReconciles(test.env, test.set)
			if err != nil {
				t.Fatalf("unexpected error: %v", err)
			}
			if got != test.want {
				t.Fatalf("workers = %d, want %d", got, test.want)
			}
		})
	}
}

func TestVolumeMaxConcurrentReconcilesRejectsInvalidValues(t *testing.T) {
	invalidValues := []string{"", "0", "11", "1.5", "not-a-number"}
	for _, value := range invalidValues {
		t.Run(value, func(t *testing.T) {
			got, err := parseVolumeMaxConcurrentReconciles(value, true)
			if err == nil {
				t.Fatalf("expected an error, got workers %d", got)
			}
			want := "OSAC_VOLUME_MAX_CONCURRENT_RECONCILES must be an integer between 1 and 10 inclusive"
			if err.Error() != want+", got "+strconv.Quote(value) {
				t.Fatalf("error = %q, want it to name the setting, allowed range, and value", err)
			}
		})
	}
}

func TestSetupControllersRejectsInvalidVolumeWorkersWhenVolumeControllerDisabled(t *testing.T) {
	t.Setenv(envVolumeMaxConcurrentReconciles, "11")

	err := setupControllers(nil, nil, &controllerFlags{}, 0, "")
	if err == nil {
		t.Fatal("expected setupControllers to fail when the worker setting is invalid")
	}
	if !strings.Contains(err.Error(), "volume controller configuration") {
		t.Fatalf("error = %q, want it to identify Volume controller configuration", err)
	}
	if !strings.Contains(err.Error(), envVolumeMaxConcurrentReconciles) {
		t.Fatalf("error = %q, want it to name %s", err, envVolumeMaxConcurrentReconciles)
	}
}
