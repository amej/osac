# Pure Storage

> **Status: Proposed (experimental meta-driver variant; ready for review,
> deployment unverified).** This page documents the Pure provider as
> integrated through the **OSAC CSI meta-driver** on this branch. The
> sibling `purecsi` branch integrates the same provider through the
> vendor's PX-CSI natively; the working group decides between the two
> models. NetApp remains the only validated CSP-managed provider today.

Pure storage is integrated through FlashBlade and the OSAC CSI
meta-driver with the pure backend:

```
FlashBlade
  └── Realm  <->  OSAC StorageTiers
        ├── NFS export policy + NFS server (VIP)
        └── filesystems created by the per-tenant hub controller
                    |
                    v
OSAC CSI driver (csi.osac.openshift.io, on the VMaaS target)
  ├── controller: delegates CreateVolume to the fulfillment Volume API
  └── node plugin → pure node plugin socket
        (px-pure-csi-driver image; the only PX-CSI component on the
         target — no Portworx Operator, no StorageCluster, no vendor
         sidecars; the vendor controller runs per-tenant on the hub,
         pure=none route)
```

Refer to the
[Portworx PX-CSI documentation](https://docs.portworx.com/portworx-csi/)
for the vendor driver this integration derives its node plugin from, and
the CSI provider onboarding guide proposed in
[PR #3359](https://github.com/osac-project/osac/pull/3359) for the
meta-driver model this branch follows. The install is delivered as OSAC
automation; see the
[pure_storage role README](../../../osac-aap/collections/ansible_collections/osac/templates/roles/pure_storage/README.md).

## Requirements

Preparing Pure storage for this integration involves:

1. **A FlashBlade array with a Realm** serving the tenants that will
   consume storage (the vendor's secure-multi-tenancy boundary).
2. **The Realm's NFS export policy and NFS server (VIP)** backing the
   offered tiers.
3. **Network reachability**, configured and validated by the storage
   operator: the target cluster reaches the FlashBlade endpoints and the
   Fulfillment gRPC endpoint.
4. **A Realm-scoped API token** for the node plugin's discovery Secret
   (`px-pure-secret`, the vendor-documented `pure.json` shape).
5. **Hub-side prerequisites the install does not provide:** a reachable
   fulfillment-service and OIDC issuer; the osac-operator with the
   `PureVendorProvisioner` **enabled** — the operator constructs it only
   when `operator.vendorControllers` (rendered to the
   `OSAC_VENDOR_CONTROLLERS` env) contains a `pure` key, and the
   installer default is an empty map, which disables volume provisioning
   entirely; the per-tenant Pure controllers
   (`pure-csi-<hash>`, created by the tenant-dispatch `setup.yaml`); and
   the `fulfillment-controller-credentials` Secret in the platform
   namespace.
6. **The OSAC CSI driver installed on the VMaaS target cluster** with the
   pure backend — in this profile through the OSAC AAP install job.
7. **StorageClasses**: one per offered tier, carrying the OSAC labels and
   the [meta-driver class contract](#storageclass-contract).

## Protocols and data plane

The supported Pure profile provides **NFS (file) storage only**;
FlashArray block volumes are out of scope. Volume provisioning routes
through the fulfillment Volume API and the hub-side
`PureVendorProvisioner` (the `pure=none` attach route); only the mount
operation runs on the target cluster through the pure node plugin socket.
OSAC's readiness check verifies **StorageClass presence only**.

## Worker node preparation

As in the native variant: every node that can run tenant VMs — including
control-plane nodes and live-migration targets — needs an NFS client
(`mount.nfs`) and node-level DNS for the NFS endpoint; mounts happen in
the host network namespace and cluster DNS is not used. OSAC does not
apply or check this. Check a node with:

```shell
oc debug node/<node> -- chroot /host sh -c 'command -v mount.nfs'
```

## StorageClass contract

OSAC resolves Pure-backed tiers by label. For the shared-tenancy
CSP-managed profile, each class carries:

```yaml
apiVersion: storage.k8s.io/v1
kind: StorageClass
metadata:
  name: pure-nfs-csp-managed-gold
  labels:
    osac.openshift.io/tenant: csp-managed
    osac.openshift.io/storage-tier: gold
provisioner: csi.osac.openshift.io
parameters:
  osac.tier: gold
  tenant: csp-managed
```

Exactly one class must exist per configured tier; `osac.tier` must match
the StorageTier name registered in OSAC, since it is the key fulfillment
resolves the volume against. The AAP create-classes job writes exactly
this contract and **rejects arbitrary tier `parameters`**: the
meta-driver consumes only `osac.tier` and `tenant`, and the vendor
`CreateVolume` parameters are built hub-side by the provisioner from the
resolved backend and tier — extra class parameters would be inert
controls.

## Install surfaces

- **CSP-managed (this branch):** two admin AAP job templates launched
  manually by a Cloud Provider Admin —
  `<prefix>-install-pure-csi-driver` (installs the OSAC CSI driver with
  the pure backend on the selected VMaaS target: node plugin,
  fulfillment wiring with `allowStub: false`, copied credentials and CA
  bundle) and `<prefix>-create-pure-csp-storageclasses` (one CSP-owned
  class per tier). Neither is triggered by tenant onboarding, though the
  operator-driven gated dispatch (OSAC-9188) can converge the same Helm
  release on single-cluster profiles. See the
  [pure_storage role README](../../../osac-aap/collections/ansible_collections/osac/templates/roles/pure_storage/README.md).
- **OSAC-managed (tenant dispatch, unchanged from `main`):** registering
  the backend without `cspManaged` dispatches tenant onboarding to the
  `pure_storage` role, which claims one Realm per tenant and creates
  per-tenant StorageClasses with provisioner `pxd.portworx.com`. This
  path requires the **native** PX-CSI driver, which this branch does not
  install — the two surfaces are alternatives until the dispatch is
  rerouted (the working-group decision this branch exists to inform;
  OSAC-8964, OSAC-8981).

## Tenancy declaration

- **CSP-managed profile: shared, and currently blocked.** The classes
  carry `tenant: csp-managed`, which the meta-driver forwards to
  fulfillment as the volume's tenant identity. Fulfillment has no
  `csp-managed` mapping, and `PureVendorProvisioner` reads per-tenant
  configuration from `pure-tenant-config-<tenant>` hub Secrets — a Secret
  the tenant dispatch never creates for `csp-managed`. A shared,
  CSP-managed Pure backend behind the meta-driver therefore requires a
  new identity and ownership design; publishing these classes without it
  does not yield a working volume path.
- **OSAC-managed dispatch: dedicated.** One Realm per tenant with
  per-tenant credentials (see [tenancy/dedicated.md](../tenancy/dedicated.md)).
  The VM-disk lifecycle through OSAC CSI for real tenants is tracked by
  OSAC-8981; until it lands, this surface is the documented future, not
  a working path.
- **What a tenant sees on failure:** an unresolvable tier surfaces as
  `StorageReady=False` during onboarding; a class whose tenant cannot be
  resolved by fulfillment fails at provisioning time with the
  fulfillment error.

## Proposed-status boundaries

- **Ownership:** the CSP-managed meta-driver surface is delivered here as
  an experimental variant; the working group decides between it and the
  native variant on the sibling `purecsi` branch.
- **Profile:** VMaaS (both single-cluster and two-cluster topologies; see
  the role README).
- **Protocols:** NFS only.
- **Validation:** none yet. A successful install proves the driver,
  CSIDriver registration, node plugin, and controller-to-Fulfillment
  authentication — **not** that a Pure-backed VM disk provisions
  (OSAC-9168; in-tree integration gap OSAC-4845).
