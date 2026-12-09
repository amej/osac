package controller

import (
	"context"
	"fmt"
	"time"

	. "github.com/onsi/ginkgo/v2"
	. "github.com/onsi/gomega"

	corev1 "k8s.io/api/core/v1"
	apierrors "k8s.io/apimachinery/pkg/api/errors"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/types"
	k8sscheme "k8s.io/client-go/kubernetes/scheme"
	"k8s.io/utils/ptr"
	ctrl "sigs.k8s.io/controller-runtime"
	config "sigs.k8s.io/controller-runtime/pkg/config"
	metricsserver "sigs.k8s.io/controller-runtime/pkg/metrics/server"
	mcmanager "sigs.k8s.io/multicluster-runtime/pkg/manager"

	osacv1alpha1 "github.com/osac-project/osac/osac-operator/api/v1alpha1"
)

type blockingVolumeProvisioner struct {
	entered chan string
	release chan struct{}
	deleted chan string
}

func (provisioner *blockingVolumeProvisioner) CreateVolume(
	ctx context.Context,
	request VendorCreateVolumeRequest,
) (VendorCreateVolumeResponse, error) {
	select {
	case provisioner.entered <- request.Name:
	case <-ctx.Done():
		return VendorCreateVolumeResponse{}, ctx.Err()
	}

	select {
	case <-provisioner.release:
		return VendorCreateVolumeResponse{
			VendorVolumeID: "vendor-" + request.Name,
			Protocol:       "Block",
		}, nil
	case <-ctx.Done():
		return VendorCreateVolumeResponse{}, ctx.Err()
	}
}

func (provisioner *blockingVolumeProvisioner) DeleteVolume(
	_ context.Context,
	request VendorDeleteVolumeRequest,
) error {
	provisioner.deleted <- request.VendorVolumeID
	return nil
}

var _ = DescribeTable("VolumeReconciler worker concurrency", func(workers int) {
	namespaceName := fmt.Sprintf("volume-concurrency-%d-%d", GinkgoRandomSeed(), workers)
	namespace := &corev1.Namespace{ObjectMeta: metav1.ObjectMeta{Name: namespaceName}}
	Expect(k8sClient.Create(ctx, namespace)).To(Succeed())

	volumes := make([]*osacv1alpha1.Volume, workers+1)
	for index := range volumes {
		volume := &osacv1alpha1.Volume{
			ObjectMeta: metav1.ObjectMeta{
				Name:      fmt.Sprintf("volume-%d", index),
				Namespace: namespaceName,
			},
			Spec: osacv1alpha1.VolumeSpec{
				StorageTier: "gold",
				SizeGiB:     1,
				AccessMode:  osacv1alpha1.VolumeAccessModeReadWriteOnce,
			},
		}
		Expect(k8sClient.Create(ctx, volume)).To(Succeed())
		volume.Status.Provider = "vast-primary"
		volume.Status.Protocol = osacv1alpha1.VolumeProtocolBlock
		Expect(k8sClient.Status().Update(ctx, volume)).To(Succeed())
		volumes[index] = volume
	}

	localManager, err := ctrl.NewManager(cfg, ctrl.Options{
		Scheme:     k8sscheme.Scheme,
		Metrics:    metricsserver.Options{BindAddress: "0"},
		Controller: config.Controller{SkipNameValidation: ptr.To(true)},
	})
	Expect(err).NotTo(HaveOccurred())
	manager, err := mcmanager.WithMultiCluster(localManager, nil)
	Expect(err).NotTo(HaveOccurred())

	provisioner := &blockingVolumeProvisioner{
		entered: make(chan string, 64),
		release: make(chan struct{}),
		deleted: make(chan string, 64),
	}
	reconciler := NewVolumeReconciler(
		manager,
		namespaceName,
		VendorProvisionerRegistry{"vast-primary": provisioner},
		workers,
	)
	Expect(reconciler.SetupWithManager(manager)).To(Succeed())

	managerCtx, stopManager := context.WithCancel(ctx)
	managerDone := make(chan struct{})
	managerErrors := make(chan error, 1)
	go func() {
		managerErrors <- localManager.Start(managerCtx)
		close(managerDone)
	}()
	managerResult := func() error {
		select {
		case <-managerDone:
		case <-time.After(10 * time.Second):
			return fmt.Errorf("timed out waiting for manager shutdown")
		}
		select {
		case err := <-managerErrors:
			return err
		default:
			return fmt.Errorf("manager completed without reporting a result")
		}
	}
	DeferCleanup(func() {
		stopManager()
		Expect(managerResult()).To(Succeed())
	})

	cacheSyncCtx, cancelCacheSync := context.WithTimeout(managerCtx, 10*time.Second)
	cacheSynced := localManager.GetCache().WaitForCacheSync(cacheSyncCtx)
	cancelCacheSync()
	select {
	case <-managerDone:
		Fail(fmt.Sprintf("manager exited before cache sync: %v", managerResult()))
	default:
	}
	if !cacheSynced {
		Fail("timed out waiting for manager cache sync")
	}

	enteredNames := make(map[string]struct{})
	receiveEntered := func() string {
		var name string
		Eventually(provisioner.entered, 10*time.Second, 100*time.Millisecond).Should(Receive(&name))
		return name
	}

	for range workers {
		name := receiveEntered()
		_, duplicate := enteredNames[name]
		Expect(duplicate).To(BeFalse(), "unexpected duplicate vendor call for %s", name)
		enteredNames[name] = struct{}{}
	}
	Consistently(provisioner.entered, 250*time.Millisecond, 50*time.Millisecond).ShouldNot(Receive())

	releaseTimer := time.NewTimer(10 * time.Second)
	defer releaseTimer.Stop()
	select {
	case provisioner.release <- struct{}{}:
	case <-managerDone:
		Fail(fmt.Sprintf("manager exited before releasing a worker: %v", managerResult()))
	case <-managerCtx.Done():
		Fail("manager context canceled before releasing a worker")
	case <-releaseTimer.C:
		Fail("timed out releasing a worker")
	}
	nextName := receiveEntered()
	_, duplicate := enteredNames[nextName]
	Expect(duplicate).To(BeFalse(), "expected a distinct queued Volume to enter after a worker was released")
	close(provisioner.release)

	for _, volume := range volumes {
		current := &osacv1alpha1.Volume{}
		key := types.NamespacedName{Name: volume.Name, Namespace: volume.Namespace}
		Eventually(func() string {
			Expect(k8sClient.Get(ctx, key, current)).To(Succeed())
			return string(current.Status.Phase)
		}, 10*time.Second, 100*time.Millisecond).Should(Equal(string(osacv1alpha1.VolumePhaseReady)))
		Expect(current.Status.VendorVolumeID).To(Equal("vendor-" + volume.Name))
	}

	for _, volume := range volumes {
		Expect(k8sClient.Delete(ctx, volume)).To(Succeed())
	}
	for _, volume := range volumes {
		current := &osacv1alpha1.Volume{}
		key := types.NamespacedName{Name: volume.Name, Namespace: volume.Namespace}
		Eventually(func() bool {
			return apierrors.IsNotFound(k8sClient.Get(ctx, key, current))
		}, 10*time.Second, 100*time.Millisecond).Should(BeTrue())
	}

	deletedIDs := make(map[string]struct{})
	for range volumes {
		var deletedID string
		Eventually(provisioner.deleted, 10*time.Second, 100*time.Millisecond).Should(Receive(&deletedID))
		Expect(deletedIDs).NotTo(HaveKey(deletedID))
		deletedIDs[deletedID] = struct{}{}
	}
	for _, volume := range volumes {
		Expect(deletedIDs).To(HaveKey("vendor-" + volume.Name))
	}
},
	Entry("uses one worker by default", 1),
	Entry("uses the configured worker count", 10),
)
