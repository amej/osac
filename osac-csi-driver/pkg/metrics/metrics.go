// Package metrics exposes the Prometheus instrumentation for the OSAC CSI
// driver: CSI server-side call durations, fulfillment client-side call
// durations, and the poll-until-Available loop statistics that dominate
// CreateVolume wall time.
package metrics

import (
	"fmt"
	"net"
	"net/http"
	"time"

	"github.com/prometheus/client_golang/prometheus"
	"github.com/prometheus/client_golang/prometheus/collectors"
	"github.com/prometheus/client_golang/prometheus/promhttp"
	"k8s.io/klog/v2"
)

// Registry is the driver's private registry. It carries the standard Go
// runtime and process collectors alongside the driver metrics, so a scrape
// also yields go_gc_duration_seconds and friends for the driver process.
var Registry = prometheus.NewRegistry()

var (
	// CSIRequestDuration observes every unary CSI RPC served by this
	// driver (CreateVolume, DeleteVolume, ControllerPublishVolume, ...),
	// labeled by full method and gRPC status code. CreateVolume includes
	// the blocking poll-until-Available wait, so its tail is long by design.
	CSIRequestDuration = prometheus.NewHistogramVec(prometheus.HistogramOpts{
		Name: "osac_csi_request_duration_seconds",
		Help: "Duration of CSI unary RPCs served by this driver, including the CreateVolume poll-until-Available wait.",
		Buckets: []float64{
			0.01, 0.05, 0.1, 0.25, 0.5, 1, 2, 5,
			10, 30, 60, 120, 300,
		},
	}, []string{"method", "code"})

	// FulfillmentRequestDuration observes the driver's client-side calls
	// to the fulfillment private API, labeled by full method and gRPC
	// status code. This is the client-side complement of the fulfillment
	// server's inbound_unary_request_duration metrics: it includes the
	// network path and token-refresh costs the server cannot see.
	FulfillmentRequestDuration = prometheus.NewHistogramVec(prometheus.HistogramOpts{
		Name: "osac_csi_fulfillment_request_duration_seconds",
		Help: "Client-side duration of the driver's calls to the fulfillment private API.",
		Buckets: []float64{
			0.001, 0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5,
			1, 2.5, 5, 10,
		},
	}, []string{"method", "code"})

	// PollDuration observes the wall time each CreateVolume spends inside
	// pollVolumeUntilAvailable, i.e. waiting for the volume to reach the
	// AVAILABLE state in fulfillment.
	PollDuration = prometheus.NewHistogram(prometheus.HistogramOpts{
		Name: "osac_csi_poll_duration_seconds",
		Help: "Wall time CreateVolume spends polling fulfillment until the volume is AVAILABLE.",
		Buckets: []float64{
			0.1, 0.25, 0.5, 1, 2, 5,
			10, 30, 60, 120,
		},
	})

	// PollIterations observes how many GetVolume poll iterations each
	// CreateVolume needed before the volume reached AVAILABLE.
	PollIterations = prometheus.NewHistogram(prometheus.HistogramOpts{
		Name:    "osac_csi_poll_iterations",
		Help:    "Number of GetVolume poll iterations per CreateVolume before the volume reached AVAILABLE.",
		Buckets: prometheus.ExponentialBuckets(1, 2, 11), // 1 .. 1024
	})
)

func init() {
	Registry.MustRegister(
		collectors.NewGoCollector(),
		collectors.NewProcessCollector(collectors.ProcessCollectorOpts{}),
		CSIRequestDuration,
		FulfillmentRequestDuration,
		PollDuration,
		PollIterations,
	)
}

// Serve binds the Prometheus /metrics endpoint on addr and returns the
// server. Binding happens synchronously so a bad address fails fast at
// startup. The server serves in the background; the caller closes it on
// shutdown via the returned *http.Server. A serve failure is logged but
// never takes the driver down: CSI traffic must keep flowing.
func Serve(addr string) (*http.Server, error) {
	mux := http.NewServeMux()
	mux.Handle("/metrics", promhttp.HandlerFor(Registry, promhttp.HandlerOpts{}))
	srv := &http.Server{Addr: addr, Handler: mux, ReadHeaderTimeout: 10 * time.Second}
	ln, err := net.Listen("tcp", addr)
	if err != nil {
		return nil, fmt.Errorf("binding metrics endpoint %q: %w", addr, err)
	}
	// Reflect the bound address so ":0"-style ephemeral ports are
	// discoverable via srv.Addr by tests and callers.
	srv.Addr = ln.Addr().String()
	klog.Infof("Serving driver metrics on %s", addr)
	go func() {
		if err := srv.Serve(ln); err != nil && err != http.ErrServerClosed {
			klog.Errorf("Metrics endpoint %q stopped: %v", addr, err)
		}
	}()
	return srv, nil
}
