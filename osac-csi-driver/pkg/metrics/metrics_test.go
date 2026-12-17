package metrics

import (
	"io"
	"net/http"
	"strings"
	"testing"
)

// TestRegistryContainsDriverMetrics verifies the driver's own metric
// families are registered alongside the standard collectors: after one
// observation per family, a gather must yield the osac_csi_* series plus
// the Go collector's go_gc_duration_seconds. Empty label vectors expose
// no series until observed, so this doubles as a smoke test of the
// observe path.
func TestRegistryContainsDriverMetrics(t *testing.T) {
	CSIRequestDuration.WithLabelValues("/csi.v1.Controller/CreateVolume", "OK").Observe(0.1)
	FulfillmentRequestDuration.WithLabelValues("/osac.private.v1.Volumes/Get", "OK").Observe(0.005)
	PollDuration.Observe(1)
	PollIterations.Observe(2)

	for _, name := range []string{
		"osac_csi_request_duration_seconds",
		"osac_csi_fulfillment_request_duration_seconds",
		"osac_csi_poll_duration_seconds",
		"osac_csi_poll_iterations",
		"go_gc_duration_seconds",
	} {
		if !gathered(t, name) {
			t.Errorf("metric family %q missing from the registry", name)
		}
	}
}

// TestServeExposesMetrics binds the endpoint on an ephemeral port and
// scrapes it, verifying the response carries the observed driver metrics
// with the expected labels and the _bucket/_sum/_count histogram parts.
func TestServeExposesMetrics(t *testing.T) {
	srv, err := Serve("127.0.0.1:0")
	if err != nil {
		t.Fatalf("Serve: %v", err)
	}
	defer srv.Close()

	resp, err := http.Get("http://" + srv.Addr + "/metrics")
	if err != nil {
		t.Fatalf("GET /metrics: %v", err)
	}
	defer resp.Body.Close()
	body, err := io.ReadAll(resp.Body)
	if err != nil {
		t.Fatalf("reading body: %v", err)
	}
	scrape := string(body)
	for _, want := range []string{
		`osac_csi_request_duration_seconds_count{code="OK",method="/csi.v1.Controller/CreateVolume"} 1`,
		"osac_csi_poll_duration_seconds_bucket",
		"go_gc_duration_seconds",
	} {
		if !strings.Contains(scrape, want) {
			t.Errorf("scrape output missing %q", want)
		}
	}
}

func gathered(t *testing.T, name string) bool {
	t.Helper()
	mfs, err := Registry.Gather()
	if err != nil {
		t.Fatalf("Gather: %v", err)
	}
	for _, mf := range mfs {
		if mf.GetName() == name {
			return true
		}
	}
	return false
}
