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
	"errors"
	"testing"
	"time"

	csi "github.com/container-storage-interface/spec/lib/go/csi"
	"github.com/prometheus/client_golang/prometheus"
	"github.com/prometheus/client_golang/prometheus/testutil"
	dto "github.com/prometheus/client_model/go"
	grpc "google.golang.org/grpc"
	"google.golang.org/grpc/codes"
	grpcstatus "google.golang.org/grpc/status"
	apierrors "k8s.io/apimachinery/pkg/api/errors"
	"k8s.io/apimachinery/pkg/runtime/schema"
	ctrl "sigs.k8s.io/controller-runtime"

	"github.com/osac-project/osac/osac-operator/api/v1alpha1"
)

// stubVendorCSIClient is a vendorCSIClient double for wrapper tests.
type stubVendorCSIClient struct {
	createErr error
	deleteErr error
}

func (s *stubVendorCSIClient) CreateVolume(
	context.Context, *csi.CreateVolumeRequest, ...grpc.CallOption,
) (*csi.CreateVolumeResponse, error) {
	return &csi.CreateVolumeResponse{}, s.createErr
}

func (s *stubVendorCSIClient) DeleteVolume(
	context.Context, *csi.DeleteVolumeRequest, ...grpc.CallOption,
) (*csi.DeleteVolumeResponse, error) {
	return &csi.DeleteVolumeResponse{}, s.deleteErr
}

func histogramSampleCount(t *testing.T, vec *prometheus.HistogramVec, labels ...string) uint64 {
	t.Helper()
	obs, err := vec.GetMetricWithLabelValues(labels...)
	if err != nil {
		t.Fatalf("histogram labels %v: %v", labels, err)
	}
	var m dto.Metric
	if err := obs.(prometheus.Metric).Write(&m); err != nil {
		t.Fatalf("writing histogram metric %v: %v", labels, err)
	}
	return m.GetHistogram().GetSampleCount()
}

func counterValue(t *testing.T, vec *prometheus.CounterVec, labels ...string) float64 {
	t.Helper()
	obs, err := vec.GetMetricWithLabelValues(labels...)
	if err != nil {
		t.Fatalf("counter labels %v: %v", labels, err)
	}
	var m dto.Metric
	if err := obs.(prometheus.Metric).Write(&m); err != nil {
		t.Fatalf("writing counter metric %v: %v", labels, err)
	}
	return m.GetCounter().GetValue()
}

func TestInstrumentedVendorCSIClientRecordsAllLegs(t *testing.T) {
	stub := &stubVendorCSIClient{
		createErr: nil,
		deleteErr: grpcstatus.Error(codes.Unavailable, "controller down"),
	}
	client := instrumentVendorCSIClient(stub, storageProviderVAST, v1alpha1.VolumeProtocolNFS)

	beforeCreate := histogramSampleCount(t, volumeVendorGRPCDuration, "vast", "nfs", "CreateVolume", "OK")
	if _, err := client.CreateVolume(context.Background(), &csi.CreateVolumeRequest{}); err != nil {
		t.Fatalf("CreateVolume: %v", err)
	}
	afterCreate := histogramSampleCount(t, volumeVendorGRPCDuration, "vast", "nfs", "CreateVolume", "OK")
	if afterCreate != beforeCreate+1 {
		t.Fatalf("successful CreateVolume not observed: before %d after %d", beforeCreate, afterCreate)
	}

	beforeDelete := histogramSampleCount(t, volumeVendorGRPCDuration, "vast", "nfs", "DeleteVolume", "Unavailable")
	if _, err := client.DeleteVolume(context.Background(), &csi.DeleteVolumeRequest{}); err == nil {
		t.Fatal("DeleteVolume: expected the stub error to propagate")
	}
	afterDelete := histogramSampleCount(t, volumeVendorGRPCDuration, "vast", "nfs", "DeleteVolume", "Unavailable")
	if afterDelete != beforeDelete+1 {
		t.Fatalf("failed DeleteVolume not observed: before %d after %d", beforeDelete, afterDelete)
	}
}

func TestObserveVolumeCRWriteLabels(t *testing.T) {
	beforeOK := histogramSampleCount(t, volumeCRWriteDuration, volumeWriteOperationUpdate, "OK")
	observeVolumeSpecWrite(nil, time.Millisecond)
	afterOK := histogramSampleCount(t, volumeCRWriteDuration, volumeWriteOperationUpdate, "OK")
	if afterOK != beforeOK+1 {
		t.Fatalf("successful spec write not observed: before %d after %d", beforeOK, afterOK)
	}

	conflict := apierrors.NewConflict(
		schema.GroupResource{Group: "osac.openshift.io", Resource: "volumes"}, "test-vol", errors.New("concurrent"))
	beforeConflict := histogramSampleCount(t, volumeCRWriteDuration, volumeWriteOperationUpdate, "Conflict")
	observeVolumeSpecWrite(conflict, time.Millisecond)
	afterConflict := histogramSampleCount(t, volumeCRWriteDuration, volumeWriteOperationUpdate, "Conflict")
	if afterConflict != beforeConflict+1 {
		t.Fatalf("conflicting spec write not observed: before %d after %d", beforeConflict, afterConflict)
	}
}

func TestObserveVolumeStatusWriteCountsConflicts(t *testing.T) {
	conflictsBefore := testutil.ToFloat64(volumeStatusConflictRetries)
	observeVolumeStatusWrite(nil, time.Millisecond)
	if got := testutil.ToFloat64(volumeStatusConflictRetries); got != conflictsBefore {
		t.Fatalf("successful status write counted as conflict: before %v after %v", conflictsBefore, got)
	}

	conflict := apierrors.NewConflict(
		schema.GroupResource{Group: "osac.openshift.io", Resource: "volumes"}, "test-vol", errors.New("concurrent"))
	beforeObserved := histogramSampleCount(t, volumeCRWriteDuration, volumeWriteOperationStatusUpdate, "Conflict")
	observeVolumeStatusWrite(conflict, time.Millisecond)
	if got := testutil.ToFloat64(volumeStatusConflictRetries); got != conflictsBefore+1 {
		t.Fatalf("conflicting status write not counted: before %v after %v", conflictsBefore, got)
	}
	if after := histogramSampleCount(t, volumeCRWriteDuration, volumeWriteOperationStatusUpdate, "Conflict"); after != beforeObserved+1 {
		t.Fatalf("conflicting status write not observed: before %d after %d", beforeObserved, after)
	}
}

func TestObserveVolumeReconcilePhase(t *testing.T) {
	cases := []struct {
		name       string
		phase      v1alpha1.VolumePhaseType
		res        ctrl.Result
		err        error
		wantPhase  string
		wantResult string
	}{
		{
			name:       "ready success",
			phase:      v1alpha1.VolumePhaseReady,
			wantPhase:  "ready",
			wantResult: "success",
		},
		{
			name:       "progressing requeue",
			phase:      v1alpha1.VolumePhaseProgressing,
			res:        ctrl.Result{RequeueAfter: time.Second},
			wantPhase:  "progressing",
			wantResult: "requeue",
		},
		{
			name:       "failed error",
			phase:      v1alpha1.VolumePhaseFailed,
			err:        errors.New("vendor unreachable"),
			wantPhase:  "failed",
			wantResult: "error",
		},
		{
			name:       "empty phase reports pending",
			wantPhase:  "pending",
			wantResult: "success",
		},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			before := counterValue(t, volumeReconcilePhaseTotal, tc.wantPhase, tc.wantResult)
			observeVolumeReconcilePhase(tc.phase, tc.res, tc.err)
			after := counterValue(t, volumeReconcilePhaseTotal, tc.wantPhase, tc.wantResult)
			if after != before+1 {
				t.Fatalf("phase outcome not observed: before %v after %v", before, after)
			}
		})
	}
}
