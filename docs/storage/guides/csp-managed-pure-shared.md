# CSP-managed Pure Storage with a shared storage tenant

> **Status: Proposed — ready for review, deployment unverified.** This
> guide covers the profile combining
> [CSP-managed ownership](../ownership/csp-managed.md), the
> [Pure Storage provider](../providers/pure.md), and
> [shared tenancy](../tenancy/shared.md) on VMaaS. NetApp remains the only
> validated CSP-managed provider; every caveat below applies until a real
> OpenShift + FlashBlade run is recorded (OSAC-9168).

In this profile, the Cloud Provider Admin operates a Pure FlashBlade
storage service and offers its tiers to tenants through OSAC. One shared
Realm serves all tenants; PX-CSI creates filesystems in the Realm on
demand as tenants provision VM disks. OSAC verifies the offered classes
exist and maps tenant workload disks to them; OSAC never modifies the
CSP-owned storage resources.

Unlike the NetApp profile, where the CSP installs Trident outside OSAC,
the Pure profile ships its install as OSAC automation: the Cloud Provider
Admin launches two admin AAP job templates — one installs PX-CSI on the
VMaaS target cluster, the other creates the labeled StorageClasses.

```
CSP admin (outside OSAC)                    CSP admin (in OSAC)
  prepare FlashBlade Realm          launch <prefix>-install-pure-csi-driver
  (mgmt + NFS endpoints,             (AAP installs PX-CSI on the target)
   export policy, API token)        launch <prefix>-create-pure-csp-storageclasses
          |                                  (AAP creates one class per tier)
          |                            create StorageBackend (cspManaged)
          |                              + StorageTiers
          v                                     |
  OSAC readiness check <-----------------------+
  (one class per configured tier)
          |
          v
  StorageReady + resolved classes
          |
          v
  Tenant users create ComputeInstances,
  selecting a tier per disk
```

## Prerequisites

Complete these before onboarding tenants to the storage service:

**Storage side (outside OSAC)**

- [ ] A FlashBlade array with a Realm serving the tenants. In the
      shared-tenancy profile one Realm serves all tenants (see
      [tenancy/shared.md](../tenancy/shared.md)).
- [ ] The Realm's NFS export policy and NFS server (VIP) that tenant VM
      disks mount. PX-CSI creates filesystems in the Realm on demand; no
      per-tier pools are prepared ahead of time.
- [ ] Network reachability, validated by the CSP: the PX-CSI controller
      reaches the FlashBlade management endpoint, and every node of the
      VMaaS target cluster reaches the NFS endpoint.
- [ ] A Realm-scoped API token: a FlashBlade user with access to the
      Realm, per the vendor's secure-multi-tenancy token model.

**VMaaS target cluster**

- [ ] NFS utilities (`mount.nfs`, usually `nfs-common` / `nfs-utils`) on
      every node that can run tenant VMs, including control-plane nodes,
      and node-level DNS that resolves the NFS endpoint. PX-CSI 26.1.1+
      performs NFS mounts in the host network and mount namespace, so
      cluster DNS (CoreDNS) is not used. See
      [providers/pure.md](../providers/pure.md#worker-node-preparation).
- [ ] The Portworx Operator package exposed on the `certified-operators`
      catalog with the `stable` channel, and reachability of
      `install.portworx.com` for the operator's version manifest.
      Air-gapped targets need the `px-versions` ConfigMap and a mirrored
      PX-CSI image instead.

**OSAC side**

- [ ] The two admin AAP job templates published by config-as-code
      (`<prefix>-install-pure-csi-driver` and
      `<prefix>-create-pure-csp-storageclasses`), launched manually by a
      Cloud Provider Admin. See
      [the AAP job templates](#install-the-driver-and-create-the-classes-aap).
- [ ] The osac-operator is deployed with access to the VMaaS target
      cluster it should check, as in the NetApp profile: the operator
      queries its explicitly configured target and reports an error rather
      than falling back to the local cluster.
- [ ] No backend management credentials are needed: CSP-managed readiness
      does not depend on hub Secrets or provider automation. Credentials
      supplied at registration are not used by the readiness path.

### Verifying the prerequisites

The OSAC readiness check only verifies StorageClass presence. Before
onboarding the first tenant, confirm the storage side on the VMaaS
target:

```shell
# PX-CSI is registered and the StorageCluster is healthy (phase Running)
oc get csidriver
oc get storagecluster -n <target-namespace>

# One class per offered tier; the last column is each class's tier label
oc get storageclass -l osac.openshift.io/tenant=csp-managed \
  -L osac.openshift.io/storage-tier

# Every class carries the FlashBlade backend contract: no empty cells
oc get storageclass -l osac.openshift.io/tenant=csp-managed \
  -o custom-columns=NAME:.metadata.name,BACKEND:.parameters.backend,NFS-SERVER:.parameters.pure_nfs_server,POLICY:.parameters.pure_nfs_policy

# Every node that can run tenant VMs has an NFS client
oc debug node/<node> -- chroot /host sh -c 'command -v mount.nfs'
```

OSAC lists the classes by the same tenant label during onboarding, then
resolves each configured tier by the `osac.openshift.io/storage-tier`
label. Each configured tier must appear exactly once in the last column.
A class whose tier label is missing or misspelled is listed but does not
count for its tier, and two classes with the same tier make that tier
ambiguous. Either one surfaces later as a `StorageReady=False` condition.
See the [resolution rules](../concepts/storageclass.md#resolution-rules).

The node check has no OSAC equivalent. A node without an NFS client
passes onboarding, and first fails when a tenant VM attaches a disk
there. See
[Worker node preparation](../providers/pure.md#worker-node-preparation).

## Install the driver and create the classes (AAP)

The Cloud Provider Admin launches the two admin job templates manually
from the AAP controller; neither is part of any tenant workflow, and
neither is ever triggered by OSAC tenant onboarding.

1. **`<prefix>-install-pure-csi-driver`** installs PX-CSI on the selected
   VMaaS target cluster per the vendor's documented method: the Portworx
   Operator from `certified-operators`, a StorageCluster that selects
   PX-CSI explicitly (`spec.image` plus the `--oem px-csi` license
   annotation), the operator's default StorageClasses disabled, and the
   FlashBlade credentials in a same-namespace `px-pure-secret`. The survey
   collects the FlashBlade endpoints, the Realm-scoped API token, the
   Realm name, and the target-cluster kubeconfig.

2. **`<prefix>-create-pure-csp-storageclasses`** creates one CSP-owned
   StorageClass per offered tier. The survey collects the tier list, the
   Realm's NFS server and export policy, and the target-cluster
   kubeconfig. Every class carries the
   [FlashBlade backend contract](../providers/pure.md#storageclass-contract)
   automatically; tier parameters that would override the backend
   contract keys are rejected.

Both jobs refuse to take over objects they did not create (unowned
Subscriptions, Secrets, StorageClasses, or StorageClusters), so reruns
stay idempotent and a foreign installation is never silently
reconciled. The full survey inventory, the deviations from the vendor's
documented install, and the post-install verification commands are in the
[pure_storage role README](../../../osac-aap/collections/ansible_collections/osac/templates/roles/pure_storage/README.md).

## Configure storage in OSAC

Register one backend for the FlashBlade array and one tier per offered
service level:

```shell
# 1. Register the CSP-managed backend (endpoint/credentials optional)
osac create storagebackend --name pure-shared \
  --provider pure \
  --csp-managed

# 2. Create a tier per offered service level
osac create storagetier --name gold \
  --backend-id <backend-id> \
  --protocol NFS

osac describe storagebackend pure-shared   # note the backend ID
osac get storagetier
```

Unlike NetApp, a Pure backend may also be registered OSAC-managed
(credentials plus the tenant-dispatch path); this guide covers the
CSP-managed profile only. CSP-managed Pure tiers are never dispatched to
provider automation — they are served by the readiness check against the
CSP-owned classes, exactly like NetApp.

The StorageClass-to-tier contract the operator matches against:

```yaml
metadata:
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

The AAP create-classes job writes exactly this contract (default class
names `pure-nfs-csp-managed-<tier>`). Hand-created classes must match it.

## Onboard a tenant and verify readiness

Onboard the tenant through the normal OSAC flow. The operator then checks
the target cluster for exactly one matching class per configured tier and
latches the result:

```shell
# Conditions on the operator's Tenant resource (management cluster)
oc get tenant <tenant-name> -o jsonpath='{.status.conditions}'

# Resolved tier-to-class mapping
oc get tenant <tenant-name> -o jsonpath='{.status.storageClasses}'
# [{"name":"pure-nfs-csp-managed-gold","tier":"gold"},...]
```

`StorageReady=True` records that every configured tier resolved to
exactly one class when the milestone was set. It remains `True` when
tiers are added later, so inspect the current tier mapping before using a
newly added tier. See [concepts/readiness.md](../concepts/readiness.md)
for the full semantics.

Tenant users can then create ComputeInstances, selecting a tier for the
boot disk and each additional disk (see
[Storage tier selection](../../guides/developer/computeinstance-guide.md#storage-tier-selection)).

## Ownership boundaries

OSAC reads the CSP-provided classes and consumes their tier mapping. It
does **not**:

- Create, update, or delete the CSP-owned StorageClasses, the
  StorageCluster, the `px-pure-secret`, the Portworx Operator
  Subscription, or anything on the FlashBlade array, including during
  tenant teardown. The two AAP jobs are explicit Cloud Provider Admin
  actions, not steps of the tenant lifecycle.
- Use backend management credentials for readiness, even when supplied at
  registration.
- Validate the classes' parameters against the array, FlashBlade health,
  PX-CSI's operational state, the NFS transport, or worker-node NFS
  client preparation. Readiness is StorageClass presence only.

## Troubleshooting

| Symptom | Cause | Resolution |
|---|---|---|
| `StorageReady=False`, reason `NotFound`; message names a tier | The tier has no matching StorageClass on the target cluster | Run `<prefix>-create-pure-csp-storageclasses`, or create the class with both labels. See the contract above |
| `StorageReady=False`, reason `MultipleFound`; message lists class names | More than one class matches a tier | Remove or relabel the duplicate so exactly one class matches |
| Readiness not evaluated; operator logs show target access errors | The operator cannot reach its configured target cluster | Check the operator's target access configuration; the operator fails closed and never queries the local cluster as a fallback |
| Classes exist but PVCs stay pending; no `pxd.portworx.com` CSIDriver on the target | PX-CSI is not installed | Run `<prefix>-install-pure-csi-driver` first; the create-classes job gates on the CSIDriver being registered |
| `StorageReady=True`, but a pod mounting a tenant disk stays in `ContainerCreating` on one node | That node has no NFS client, or cannot resolve the NFS endpoint | Prepare the node. See [Worker node preparation](../providers/pure.md#worker-node-preparation) |
| Provisioning fails with backend errors after onboarding | The classes' `pure_nfs_server`/`pure_nfs_policy` point somewhere other than the Realm `px-pure-secret` authenticates against | Align the class contract inputs with the Realm the install job authenticated; the AAP job rejects per-tier overrides of these keys |
| The create-classes job refuses an existing class | The class was not created by the job (no `csp-managed` label) | Have the owner remove or rename the foreign class; the job never reconciles classes it did not create |

Warning events on the Tenant (reason `DuplicateStorageClass`) repeat the
duplicate details:

```shell
oc describe tenant <tenant-name>
```

## Proposed-status caveats

- **Unverified against a real bundle.** Confirm on the target cluster
  that the StorageCluster selected PX-CSI (not Portworx Enterprise) and
  capture the real readiness condition pair and the resolved CSV, per the
  vendor-doc caveats in the
  [pure_storage role README](../../../osac-aap/collections/ansible_collections/osac/templates/roles/pure_storage/README.md).
  Validate the PX-CSI version against the vendor's compatibility matrix
  for the Purity//FB version in play.
- **The VM-disk lifecycle is unproven.** A successful install and
  readiness pass do not prove that a Pure-backed VM disk provisions,
  mounts, serves guest I/O, and deletes cleanly. Real-FlashBlade testing
  is tracked by OSAC-9168; the in-tree integration gap by OSAC-4845.
- **CSP-shared only.** One cluster-wide `px-pure-secret` serves all
  tenants; dedicated per-tenant tenancy on the same native instance is
  not supported. See
  [providers/pure.md](../providers/pure.md#tenancy-declaration).
- NetApp remains the only validated CSP-managed provider; the general
  CSP-managed Dev Preview caveats (backend UI selection, hard-blocking
  ComputeInstance creation) in the
  [NetApp guide](csp-managed-netapp-shared.md#dev-preview-caveats)
  apply here unchanged.
