/*
Copyright 2026.

Licensed under the Apache License, Version 2.0 (the "License"); you may not use this file except in compliance with the
License. You may obtain a copy of the License at

    http://www.apache.org/licenses/LICENSE-2.0

Unless required by applicable law or agreed to in writing, software distributed under the License is distributed on an
"AS IS" BASIS, WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied. See the License for the specific
language governing permissions under the License.
*/

package controller

import (
	"context"
	"strings"
	"time"

	csi "github.com/container-storage-interface/spec/lib/go/csi"
	"github.com/prometheus/client_golang/prometheus"
	grpc "google.golang.org/grpc"
	grpcstatus "google.golang.org/grpc/status"
	apierrors "k8s.io/apimachinery/pkg/api/errors"
	ctrl "sigs.k8s.io/controller-runtime"
	"sigs.k8s.io/controller-runtime/pkg/metrics"

	"github.com/osac-project/osac/osac-operator/api/v1alpha1"
)

// Volume-controller metrics for the OSAC-9022 density analysis. Everything
// registers on the controller-runtime registry, so the collectors are served
// on the operator's existing secure metrics endpoint (:8443 by default); no
// second listener is created. Metric families:
//
//   - osac_volume_vendor_grpc_duration_seconds: client-side CSI RPC
//     durations against vendor controllers, labeled by vendor, protocol
//     (VAST block and NFS legs, Pure NFS), CSI method and gRPC status code.
//     Dial/connect time is excluded; only the RPC is measured.
//   - osac_volume_cr_write_duration_seconds: Volume CR spec/finalizer and
//     status write durations against the hub API server, labeled by
//     operation and the Kubernetes status reason of the failure. This
//     mirrors the fulfillment reconcile engine's hub_write_duration_seconds.
//   - osac_volume_reconcile_phase_total: Volume reconcile passes by the
//     phase the reconciler ended in and the pass outcome (success, requeue
//     or error). Reconciles that return before a phase handler runs (object
//     not found, management state Unmanaged) are not counted; an empty
//     phase (the fulfillment-service provider/protocol stamp poll) is
//     reported as "pending".
//   - osac_volume_status_conflict_retries_total: status write attempts
//     inside the conflict-retry loop that hit a resourceVersion conflict.
var (
	volumeVendorGRPCDuration = prometheus.NewHistogramVec(
		prometheus.HistogramOpts{
			Name: "osac_volume_vendor_grpc_duration_seconds",
			Help: "Client-side duration of the volume controller's CSI RPCs to vendor controllers " +
				"(VAST block and NFS, Pure NFS); dial time is excluded, only the RPC is measured.",
			Buckets: []float64{
				0.01, 0.05, 0.1, 0.25, 0.5, 1, 2, 5,
				10, 30, 60, 120, 300,
			},
		},
		[]string{"vendor", "protocol", "method", "code"},
	)

	volumeCRWriteDuration = prometheus.NewHistogramVec(
		prometheus.HistogramOpts{
			Name: "osac_volume_cr_write_duration_seconds",
			Help: "Duration of the volume controller's Volume CR writes to the hub API server.",
			Buckets: []float64{
				0.001, 0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5,
				1, 2.5, 5, 10,
			},
		},
		[]string{"operation", "code"},
	)

	volumeReconcilePhaseTotal = prometheus.NewCounterVec(
		prometheus.CounterOpts{
			Name: "osac_volume_reconcile_phase_total",
			Help: "Volume reconcile passes by the phase the reconciler ended in and the pass outcome " +
				"(success, requeue or error).",
		},
		[]string{"phase", "outcome"},
	)

	volumeStatusConflictRetries = prometheus.NewCounter(
		prometheus.CounterOpts{
			Name: "osac_volume_status_conflict_retries_total",
			Help: "Volume status writes inside the conflict-retry loop that hit a resourceVersion conflict.",
		},
	)
)

// Volume CR write operation names used as the "operation" label value.
const (
	volumeWriteOperationUpdate       = "update"
	volumeWriteOperationStatusUpdate = "status_update"
)

func init() {
	metrics.Registry.MustRegister(
		volumeVendorGRPCDuration,
		volumeCRWriteDuration,
		volumeReconcilePhaseTotal,
		volumeStatusConflictRetries,
	)
}

// instrumentedVendorCSIClient wraps a vendorCSIClient and records every RPC's
// duration in volumeVendorGRPCDuration. It is applied inside the production
// dialers, so every create and delete leg (VAST block, VAST NFS, Pure NFS) is
// covered and test fakes injected through the dial seam stay unwrapped.
type instrumentedVendorCSIClient struct {
	inner    vendorCSIClient
	vendor   string
	protocol string
}

// instrumentVendorCSIClient wraps inner for the given vendor and protocol.
func instrumentVendorCSIClient(inner vendorCSIClient, vendor string, protocol v1alpha1.VolumeProtocol) vendorCSIClient {
	return &instrumentedVendorCSIClient{
		inner:    inner,
		vendor:   vendor,
		protocol: strings.ToLower(string(protocol)),
	}
}

// record observes one RPC. A nil error and any non-gRPC error map to the OK
// and Unknown codes respectively, matching grpcstatus.Code semantics.
func (c *instrumentedVendorCSIClient) record(method string, err error, d time.Duration) {
	volumeVendorGRPCDuration.WithLabelValues(c.vendor, c.protocol, method, grpcstatus.Code(err).String()).
		Observe(d.Seconds())
}

func (c *instrumentedVendorCSIClient) CreateVolume(
	ctx context.Context, in *csi.CreateVolumeRequest, opts ...grpc.CallOption,
) (*csi.CreateVolumeResponse, error) {
	start := time.Now()
	resp, err := c.inner.CreateVolume(ctx, in, opts...)
	c.record("CreateVolume", err, time.Since(start))
	return resp, err
}

func (c *instrumentedVendorCSIClient) DeleteVolume(
	ctx context.Context, in *csi.DeleteVolumeRequest, opts ...grpc.CallOption,
) (*csi.DeleteVolumeResponse, error) {
	start := time.Now()
	resp, err := c.inner.DeleteVolume(ctx, in, opts...)
	c.record("DeleteVolume", err, time.Since(start))
	return resp, err
}

// observeVolumeCRWrite records one Volume CR write attempt. The code label is
// "OK" on success or the Kubernetes status reason of the failure, mirroring
// the fulfillment reconcile engine's hub write metric.
func observeVolumeCRWrite(operation string, err error, d time.Duration) {
	code := "OK"
	if err != nil {
		if reason := apierrors.ReasonForError(err); reason != "" {
			code = string(reason)
		} else {
			code = "Error"
		}
	}
	volumeCRWriteDuration.WithLabelValues(operation, code).Observe(d.Seconds())
}

// observeVolumeSpecWrite records one Volume spec/finalizer write attempt.
func observeVolumeSpecWrite(err error, d time.Duration) {
	observeVolumeCRWrite(volumeWriteOperationUpdate, err, d)
}

// observeVolumeStatusWrite records one status write attempt made inside the
// conflict-retry loop and counts resourceVersion conflicts for
// osac_volume_status_conflict_retries_total. Status writes outside that loop
// (the deletion path writes status directly) must use observeVolumeCRWrite so
// conflicts there are not miscounted as retried conflicts.
func observeVolumeStatusWrite(err error, d time.Duration) {
	observeVolumeCRWrite(volumeWriteOperationStatusUpdate, err, d)
	if apierrors.IsConflict(err) {
		volumeStatusConflictRetries.Inc()
	}
}

// observeVolumeReconcilePhase counts one reconcile pass by the phase the
// reconciler ended in and the pass outcome: "error" when the handler returned
// an error, "requeue" when it requested one via RequeueAfter (this controller
// never sets the deprecated Result.Requeue field), "success" otherwise.
func observeVolumeReconcilePhase(phase v1alpha1.VolumePhaseType, res ctrl.Result, err error) {
	phaseLabel := strings.ToLower(string(phase))
	if phaseLabel == "" {
		phaseLabel = "pending"
	}
	outcome := "success"
	if err != nil {
		outcome = "error"
	} else if res.RequeueAfter > 0 {
		outcome = "requeue"
	}
	volumeReconcilePhaseTotal.WithLabelValues(phaseLabel, outcome).Inc()
}
