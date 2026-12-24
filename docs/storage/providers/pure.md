# Pure Storage

> **Status: Proposed (CSP-managed; ready for review, deployment
> unverified).** NetApp is the only validated CSP-managed provider today.
> Unlike NetApp, a Pure backend may also be registered OSAC-managed; that
> dispatch path exists on `main` and requires the driver to be
> pre-installed (see [Install surfaces](#install-surfaces)).

Pure storage is integrated through FlashBlade and the Portworx PX-CSI
driver:

```
FlashBlade
  └── Realm  <->  OSAC StorageTiers
        ├── NFS export policy + NFS server (VIP)
        └── filesystems created on demand by PX-CSI
                    |
                    v
PX-CSI (on the VMaaS target cluster)
  ├── StorageCluster + px-pure-secret (FlashBlade credentials)
  └── StorageClasses labeled per the OSAC contract
```

Refer to the
[Portworx PX-CSI documentation](https://docs.portworx.com/portworx-csi/)
for installation and configuration steps. In the CSP-managed profile the
install is delivered as OSAC automation; see
[guides/csp-managed-pure-shared.md](../guides/csp-managed-pure-shared.md).

## Requirements

Preparing Pure storage for OSAC involves:

1. **A FlashBlade array with a Realm** serving the tenants that will
   consume storage. The Realm is the vendor's secure-multi-tenancy
   boundary; in the shared-tenancy profile one Realm serves all tenants
   (see [tenancy/shared.md](../tenancy/shared.md)).
2. **The Realm's NFS export policy and NFS server (VIP)** backing the
   offered tiers. PX-CSI creates filesystems in the Realm on demand when
   PVCs are provisioned; there are no per-tier pools to prepare.
3. **Network reachability**, configured and validated by the storage
   operator: the PX-CSI controller reaches the FlashBlade management
   endpoint, and every node of the VMaaS target cluster reaches the NFS
   endpoint.
4. **A Realm-scoped API token**: a FlashBlade user with access to the
   Realm. The token reaches the cluster only through the same-namespace
   `px-pure-secret`, never through Helm values, logs, or the
   StorageCluster CR.
5. **PX-CSI installed and operated on the VMaaS target cluster** — in the
   CSP-managed profile through the OSAC AAP install job, following the
   vendor's documented method (Portworx Operator, a StorageCluster that
   selects PX-CSI via `spec.image` and the `--oem px-csi` annotation, and
   the operator's default StorageClasses disabled).
6. **StorageClasses**: one per offered tier, carrying the OSAC labels and
   the [FlashBlade backend contract](#storageclass-contract).

## Protocols and data plane

The supported Pure profile provides **NFS (file) storage only**:
PX-CSI creates FlashBlade filesystems on demand and tenant VM disks mount
them over NFS. FlashArray block volumes are out of scope (tracked
separately). OSAC's readiness check verifies **StorageClass presence
only**; it does not validate FlashBlade health, PX-CSI's operational
state, or the NFS transport.

## Worker node preparation

NFS volumes reach a node through the host network and mount namespace.
Every node that can run tenant VMs — including control-plane nodes and
live-migration targets — needs:

- an NFS client (`mount.nfs`, usually `nfs-common` / `nfs-utils`)
  installed, and
- node-level DNS that resolves the NFS server hostname or VIP. PX-CSI
  26.1.1+ performs NFS mounts in the host network namespace, so cluster
  DNS (CoreDNS) is not used.

This is node configuration on the VMaaS target cluster, done once per
cluster by whoever operates it (the CSP in the CSP-managed model). OSAC
does not apply it and does not check it. Nothing fails until a workload
uses a volume: the pod that mounts it stays in `ContainerCreating` while
binding and provisioning succeed. Check a node with:

```shell
oc debug node/<node> -- chroot /host sh -c 'command -v mount.nfs'
```

## StorageClass contract

OSAC resolves Pure-backed tiers by label, regardless of the provisioner
parameters. For the shared-tenancy CSP-managed profile, each class
carries:

```yaml
apiVersion: storage.k8s.io/v1
kind: StorageClass
metadata:
  name: pure-nfs-csp-managed-gold
  labels:
    osac.openshift.io/tenant: csp-managed
    osac.openshift.io/storage-tier: gold
provisioner: pxd.portworx.com
parameters:
  backend: pure_file
  pure_nfs_server: <realm-nfs-vip>
  pure_nfs_policy: <realm-export-policy>
  pure_fb_hard_limit_enabled: "true"
```

Exactly one class must exist per configured tier. See
[concepts/storageclass.md](../concepts/storageclass.md) for the
resolution rules and the full label contract. The
`backend`/`pure_nfs_server`/`pure_nfs_policy` parameters describe the one
shared backend and must match the Realm the cluster-wide `px-pure-secret`
authenticates against. The AAP create-classes job enforces this contract
and rejects per-tier overrides of those three keys; other parameters
(such as `pure_fb_hard_limit_enabled`) may be set per tier.

StorageClass parameters are immutable in Kubernetes: to change one,
delete the class and recreate it with the same name and labels. The AAP
job does this idempotently; already-provisioned volumes are not touched.

## Install surfaces

- **CSP-managed (this profile):** two admin AAP job templates launched
  manually by a Cloud Provider Admin —
  `<prefix>-install-pure-csi-driver` (vendor-method PX-CSI install on the
  selected VMaaS target) and `<prefix>-create-pure-csp-storageclasses`
  (one CSP-owned class per tier). Neither is triggered by tenant
  onboarding. See
  [guides/csp-managed-pure-shared.md](../guides/csp-managed-pure-shared.md)
  and the
  [pure_storage role README](../../../osac-aap/collections/ansible_collections/osac/templates/roles/pure_storage/README.md).
- **OSAC-managed (tenant dispatch):** registering the backend without
  `cspManaged` dispatches tenant onboarding to the `pure_storage` role,
  which claims one Realm per tenant, records per-tenant credentials in a
  hub Secret, and creates per-tenant StorageClasses
  (`pure-nfs-<tenant>-<tier>`) with per-tenant CSI Secrets. This path
  requires PX-CSI to be pre-installed on the target cluster — onboarding
  fails fast otherwise — and is the dedicated-tenancy model (see
  [tenancy/dedicated.md](../tenancy/dedicated.md)).

## Tenancy declaration

- **CSP-managed profile: shared.** One Realm, one export policy, and one
  NFS server serve every tenant; every tenant resolves the same
  csp-managed class per tier. The CSP is responsible for tenant isolation
  *within* the shared storage tenant — the `csp-managed` label is a
  resolution convention, not a security boundary (see
  [tenancy/shared.md](../tenancy/shared.md)).
- **OSAC-managed dispatch: dedicated.** One Realm per tenant with
  per-tenant credentials; isolation is enforced by the storage system's
  own tenant boundary (see [tenancy/dedicated.md](../tenancy/dedicated.md)).
- **What a tenant sees on failure:** an unresolvable tier surfaces as
  `StorageReady=False` during onboarding; a tier whose class exists but
  whose backend is unreachable fails at volume provisioning time with the
  PX-CSI error, since readiness never validates the data plane.

## Proposed-status boundaries

- **Ownership:** the CSP-managed profile is documented here and delivered
  by the AAP jobs; the OSAC-managed dispatch exists on `main`.
- **Profile:** VMaaS.
- **Protocols:** NFS only.
- **Validation:** none yet. The full VM-disk lifecycle (provision, mount,
  guest I/O, clean delete) is unverified against a real FlashBlade
  (OSAC-9168; in-tree integration gap OSAC-4845), and NetApp remains the
  only validated CSP-managed provider.
