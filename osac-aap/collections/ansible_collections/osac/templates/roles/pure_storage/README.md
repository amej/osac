# pure_storage

Pure Storage provider role for OSAC. Two independent surfaces live in this
role:

1. **Tenant dispatch** (`setup.yaml`, `ensure_storage_class.yaml`, teardown
   tasks): invoked by `osac.service.storage_provider` during tenant
   onboarding. This change set leaves that path exactly as it is on `main`;
   enforcing NFS-only tiers there is planned as a separate follow-up.
2. **CSP-admin entry points** (`install.yml`, `storageclass.yml`): run
   explicitly by a CSP administrator on the **selected VMaaS target cluster**
   — the OpenShift cluster where tenant VMs run and where VM-disk
   StorageClasses live — via the playbooks below. This is never a
   CaaS/ClusterOrder guest cluster: guest-cluster storage is a separate path
   that does not run the provider-native install. OSAC tenant onboarding
   never triggers these entry points, and OSAC discovers the resulting
   StorageClasses read-only. The admin path never touches the hub
   `csi-backends` chart or the per-tenant CSI controller.

This README covers the CSP-admin path.

## Scope and support status

- **FlashBlade NFS only.** One Realm per controller in this PX-CSI build;
  FlashArray block support is tracked separately (OSAC-2117 excludes it).
- **NetApp remains the only validated CSP-managed VMaaS provider** (Dev
  Preview). This role does not change the support matrix; until a real
  OpenShift + FlashBlade run is recorded, present it as *ready for review,
  deployment unverified*.
- **Install approval is Automatic**, matching the NetApp/VAST precedent. Who
  owns operator upgrades for CSP-managed Pure is an open review question for
  the WG.

## Playbooks

| Playbook | Runs | Creates |
|---|---|---|
| `playbook_osac_install_pure_csi_driver.yml` | `tasks/install.yml` | Portworx Operator Subscription, `px-pure-secret`, `StorageCluster` |
| `playbook_osac_create_pure_csp_storageclasses.yml` | `tasks/storageclass.yml` | One CSP-owned StorageClass per tier |

Both require an explicit target kubeconfig (`remote_cluster_kubeconfig` or
`pure_storage_csi_kubeconfig`) pointing at the selected VMaaS target cluster —
the OpenShift cluster where tenant VMs run, never a CaaS/ClusterOrder guest
cluster. The run fails fast when it is not set.

### AAP job templates

Both playbooks are published as admin-only AAP job templates by config-as-code
(`config_as_code/roles/aap/vars/controller.yml`):
`<prefix>-install-pure-csi-driver` and
`<prefix>-create-pure-csp-storageclasses`, both on the `storage-operations`
inventory and instance group, `allow_simultaneous: false`, never part of any
workflow and never triggered by OSAC tenant onboarding — a CSP administrator
launches them by hand.

The install template's survey prompts for the five required FlashBlade inputs
(the API token field is masked) plus an optional kubeconfig textarea; the
StorageClass template's survey prompts for the tier list as JSON and the same
optional kubeconfig textarea. The kubeconfig field accepts kubeconfig *content*
(the playbook writes it to a temp file); when left empty the playbook uses the
storage-operations worker's mounted `OSAC_REMOTE_CLUSTER_KUBECONFIG`
(`REMOTE_CLUSTER_KUBECONFIG_SECRET_NAME`).

## Required inputs (`install.yml`)

Fail fast, before any cluster access:

| Variable | Meaning |
|---|---|
| `pure_storage_flashblade_mgmt_endpoint` | FlashBlade management API endpoint |
| `pure_storage_flashblade_nfs_endpoint` | FlashBlade NFS data endpoint |
| `pure_storage_flashblade_api_token` | Realm-scoped API token (only handled in `no_log` tasks) |
| `pure_storage_realm` | FlashBlade Realm holding the tenant filesystems |
| `pure_storage_csi_target_namespace` | Namespace for the StorageCluster and `px-pure-secret` |

`Realm` is mandatory with a Realm-scoped token: without it the driver requests
an array-scoped filesystem name and the array rejects it with `Operation not
permitted`, or an array-admin token creates the filesystem outside the Realm.

The FlashBlade credentials are written only to the same-namespace
`px-pure-secret` (`pure.json` payload with `MgmtEndPoint`, `NFSEndPoint`,
`APIToken`, `Realm`). They never appear in the StorageCluster CR, playbook
output, or Helm values.

## Defaults (verify before first use)

`pure_storage_csi_operator_package` (`portworx-operator`),
`pure_storage_csi_operator_channel` (`stable`),
`pure_storage_csi_operator_catalog_source` (`certified-operators`),
`pure_storage_csi_operator_catalog_namespace` (`openshift-marketplace`),
`pure_storage_csi_operator_namespace` (`portworx-operator`),
`pure_storage_csi_operator_group` (`portworx-operator-group`),
`pure_storage_csi_secret_name` (`px-pure-secret`),
`pure_storage_storagecluster_name` (`px-pure-csi`).

The install tasks verify the package, catalog source and channel against the
target cluster's PackageManifest at runtime and fail with an actionable
message on mismatch. Confirm them once with:

```bash
oc get packagemanifest portworx-operator \
  -o jsonpath='{.status.catalogSource}{" "}{.status.defaultChannel}{"\n"}'
```

## Deployment topologies

Both single-cluster VMaaS (hub-local) and two-cluster VMaaS are supported:
the install always targets the cluster where tenant VM disk PVCs are
created — never a CaaS/ClusterOrder guest cluster. The native PX-CSI
driver talks to the FlashBlade directly and never to Fulfillment, so the
topology only changes FlashBlade reachability from the target cluster;
no cross-cluster network path to the hub is needed for the install
itself. On single-cluster deployments the gated OSAC-9188 meta-driver
install may coexist with the native driver — they register different
CSIDrivers (`csi.osac.openshift.io` vs `pxd.portworx.com`) and serve
different StorageClasses. That structural coexistence is separate from
the tenancy question: one native instance with the cluster-wide
`px-pure-secret` serves the CSP-shared model only (see the support-status
caveat above).

## Prerequisites (documented, never auto-remediated)

The install does not install packages or mutate nodes. Before running it:

- **All nodes**: NFS utilities (`mount.nfs`, usually `nfs-common` /
  `nfs-utils`) on every node that will mount FlashBlade volumes — per the
  vendor's OpenShift install requirements this includes control-plane
  nodes, not only workers.
- **Node DNS**: each node must resolve the FlashBlade NFS endpoint with its
  own DNS configuration. PX-CSI 26.1.1+ performs NFS mounts in the host
  network and mount namespace, so cluster DNS (CoreDNS) is not used.
- **Network**: the PX-CSI controller must reach the FlashBlade management
  endpoint, workload nodes must reach the NFS data endpoint, and the
  Portworx Operator must reach `install.portworx.com` for its version
  manifest (refreshed every 3 hours). Air-gapped targets need the
  `px-versions` ConfigMap and a mirrored image registry instead
  (`pure_storage_csi_image` override).
- **Catalog**: the target OpenShift cluster must expose the Portworx Operator
  package on `certified-operators` with the channel configured above.
- **Existing Subscription**: install.yml refuses to reconcile a Portworx
  Subscription it did not create (identified by the
  `app.kubernetes.io/managed-by: osac-aap` label). Have the owner remove it
  first.

## Vendor-documented install method and deviations

The install follows the vendor's officially supported PX-CSI procedure
(Portworx CSI docs, "Install PX-CSI on OpenShift"): operator from the
catalog, `px-pure-secret` holding `pure.json` in the StorageCluster
namespace, then a StorageCluster that selects PX-CSI. PX-CSI is selected by
`spec.image` (the StorageCluster CRD reference documents **no default** for
it, so it must be set explicitly; the vendor's generated PX-CSI specs pin
the `px-pure-csi-driver` image here) together with the
`portworx.io/misc-args: "--oem px-csi"` annotation the CRD reference
documents as selecting the CSI FA/FB license and build.

Deviations from the documented procedure, and why:

| Deviation | Vendor method | This install |
|---|---|---|
| Operator install | OperatorHub / Software Catalog UI into `portworx` | AAP-managed OLM Subscription into `portworx-operator` (isolated so the AllNamespaces CSV cannot affect unrelated InstallPlans); equivalent OLM objects |
| Namespace | `portworx` | CSP-chosen `pure_storage_csi_target_namespace`; the vendor requires only that `px-pure-secret` and the StorageCluster share a namespace |
| StorageCluster name | Central-generated `px-cluster-<uuid>` | `px-pure-csi` (`pure_storage_storagecluster_name`) |
| Spec generation | Portworx Central spec generator (recommended) | Minimal hand-built spec per the documented StorageCluster schema; compare against a Central-generated spec when adopting a new PX-CSI version |
| Default StorageClasses | Auto-created by the operator | Disabled (`portworx.io/disable-storage-class: "true"`): OSAC maps tenant disks per tier via the csp-managed labels, and unlabelled vendor defaults would bypass that mapping |
| Ownership | — | `app.kubernetes.io/managed-by: osac-aap` labels; foreign Subscriptions, Secrets and StorageClusters are never reconciled |

## Post-install verification

install.yml waits for the StorageCluster `Online` condition and for the
`pxd.portworx.com` CSIDriver registration. Before creating StorageClasses,
also verify the driver pods directly:

```bash
kubectl get storagecluster -n <target-namespace>
kubectl get csidriver pxd.portworx.com
kubectl get csinode <node-name> -o jsonpath='{.spec.drivers[*].name}'
```

> Vendor-doc caveats to settle on the target bundle before calling this
> supported: PX-CSI selection is now explicit (`spec.image` +
> `--oem px-csi`), but still confirm the deployed pods run the PX-CSI image
> and consume the same-namespace `px-pure-secret`; capture the real
> readiness phase/condition pair (upstream distinguishes phase `Running`
> from condition `Online`) and the controller/node pod names; record the
> resolved CSV and driver image from the install summary; and validate the
> image tag against the vendor's compatibility matrix for the target
> Purity//FB version.

## StorageClass creation (`storageclass.yml`)

Requires the CSIDriver to be registered (run the install playbook first).
Inputs: `pure_storage_csp_storage_tiers`, a non-empty list of tiers, each
with a `name`; optional per tier: `storageclass_name`, `parameters` (may
not override `backend`, `pure_nfs_server` or `pure_nfs_policy`),
`mount_options` (defaults to `[pure_storage_nfs_version]`,
`nfsvers=4.1`); plus `pure_storage_csp_nfs_server` and
`pure_storage_csp_nfs_policy` — the shared Realm's NFS server and export
policy.

Every class carries the same FlashBlade NFS backend contract as the
tenant-dispatch StorageClasses: `backend: pure_file`, the Realm's
`pure_nfs_server` and `pure_nfs_policy`, and
`pure_fb_hard_limit_enabled: "true"` (per the vendor's StorageClass
reference these parameters select the backend; `nfsvers=4.1` is only a
mount option). Credentials are not referenced per class — the CSP-shared
driver authenticates with the cluster-wide `px-pure-secret`.

Classes are labeled `osac.openshift.io/tenant: csp-managed` and
`osac.openshift.io/storage-tier: <tier>` so OSAC discovers exactly one class
per tier and reports StorageReady; OSAC never manages or deletes them.

> Vendor-doc caveats to settle on the target bundle before calling this
> supported: confirm the parameter names against the PX-CSI StorageClass
> reference for the deployed PX-CSI version, and prove the full VM-disk
> lifecycle (bind, mount, guest I/O, clean delete) against the shared
> Realm — a registered CSIDriver alone proves none of that.
