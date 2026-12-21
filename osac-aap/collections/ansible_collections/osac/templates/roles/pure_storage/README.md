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

## Prerequisites (documented, never auto-remediated)

The install does not install packages or mutate nodes. Before running it:

- **Worker nodes**: an NFS client (`mount.nfs`, usually `nfs-common` /
  `nfs-utils`) must be installed on every node that will mount FlashBlade
  volumes.
- **Network**: the PX-CSI controller must reach the FlashBlade management
  endpoint, and workload nodes must reach the NFS data endpoint.
- **Catalog**: the target OpenShift cluster must expose the Portworx Operator
  package on `certified-operators` with the channel configured above.
- **Existing Subscription**: install.yml refuses to reconcile a Portworx
  Subscription it did not create (identified by the
  `app.kubernetes.io/managed-by: osac-aap` label). Have the owner remove it
  first.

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
> supported: confirm the minimal StorageCluster spec actually selects **PX-CSI
> (not Portworx Enterprise)** — `pxd.portworx.com` alone does not distinguish
> them; capture the real readiness phase/condition pair (upstream distinguishes
> phase `Running` from condition `Online`) and the controller/node pod names;
> record the resolved CSV and driver image from the install summary; and verify
> the controller actually consumes the same-namespace `px-pure-secret`.

## StorageClass creation (`storageclass.yml`)

Requires the CSIDriver to be registered (run the install playbook first).
Input: `pure_storage_csp_storage_tiers`, a non-empty list of tiers, each with
a `name`; optional per tier: `storageclass_name`, `parameters`,
`mount_options` (defaults to `[pure_storage_nfs_version]`, `nfsvers=4.1`).

Classes are labeled `osac.openshift.io/tenant: csp-managed` and
`osac.openshift.io/storage-tier: <tier>` so OSAC discovers exactly one class
per tier and reports StorageReady; OSAC never manages or deletes them.

> The StorageClass `parameters` set must be confirmed against the PX-CSI
> vendor documentation for the target cluster before relying on defaults.
