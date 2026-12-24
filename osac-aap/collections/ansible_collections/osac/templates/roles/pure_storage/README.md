# pure_storage

Pure Storage provider role for OSAC. Two independent surfaces live in this
role:

1. **Tenant dispatch** (`setup.yaml`, `ensure_storage_class.yaml`, teardown
   tasks): invoked by `osac.service.storage_provider` during tenant
   onboarding. This change set leaves that path exactly as it is on `main`:
   it still creates `pxd.portworx.com` StorageClasses and still requires
   the native PX-CSI driver. See *Tenant dispatch on this branch* below for
   what adopting the meta-driver model would additionally require.
2. **CSP-admin entry points** (`install.yml`, `storageclass.yml`): run
   explicitly by a CSP administrator on the **selected VMaaS target
   cluster** — the OpenShift cluster where tenant VMs run and where VM-disk
   StorageClasses live — via the playbooks below. This is never a
   CaaS/ClusterOrder guest cluster: guest-cluster storage is a separate
   path. OSAC tenant onboarding never triggers these entry points, and OSAC
   discovers the resulting StorageClasses read-only.

This branch is the **meta-driver variant**: the CSP-admin entry points
install the OSAC CSI routing driver (`csi.osac.openshift.io`) with the pure
backend. The sibling `purecsi` branch installs the vendor's PX-CSI
natively (Portworx Operator + StorageCluster) and its classes provision
through `pxd.portworx.com` directly. The two branches exist side by side so
the working group can compare both models for VMaaS.

## Model and routing

```
Tenant VM disk PVC → StorageClass pure-nfs-csp-managed-<tier>
  provisioner: csi.osac.openshift.io
  parameters: osac.tier, tenant
        │
        ▼
OSAC CSI controller (target cluster)
  delegates CreateVolume to the fulfillment Volume API
        │
        ▼
fulfillment resolves the tier → Volume CR
        │
        ▼
osac-operator Volume reconciler → PureVendorProvisioner
  dials the per-tenant Pure controller on the hub (pure=none route)
        │
        ▼
mount: OSAC node plugin → pure node plugin socket
  (px-pure-csi-driver image, /var/lib/kubelet/plugins/
  csi.pure.purestorage.com/csi.sock)
```

The pure node plugin is the *only* PX-CSI component on the target cluster.
There is no Portworx Operator, no StorageCluster, and no vendor sidecars;
the only registered CSIDriver is `csi.osac.openshift.io`.

## Scope and support status

- **FlashBlade NFS only.** FlashArray block support is tracked separately
  (OSAC-2117 excludes it).
- **NetApp remains the only validated CSP-managed VMaaS provider** (Dev
  Preview). This role does not change the support matrix; until a real
  OpenShift + FlashBlade run is recorded, present it as *ready for review,
  deployment unverified*.
- The hub side (fulfillment Volume API, PureVendorProvisioner, per-tenant
  Pure controllers) exists on `main` but has no real-backend coverage
  (OSAC-4845); CSI sanity runs against a fake vendor and a fulfillment
  stub. A VMaaS volume has never been proven end to end through the
  meta-driver in-tree.

## Deployment topologies and the first installer test

The install always targets the cluster where tenant VM disk PVCs are
created — never a CaaS/ClusterOrder guest cluster. Two VMaaS topologies
are supported:

**Single-cluster VMaaS (hub-local).** The hub control plane and the VMaaS
target are the same cluster. This is the recommended topology for the
**first OSAC CSI installer test**: no cross-cluster network path is
needed — the driver controller reaches Fulfillment through the in-cluster
service endpoint (`pure_storage_csi_fulfillment_endpoint`, e.g.
`fulfillment-api.osac.svc:8000`), and trust-manager has already
propagated the `ca-bundle` ConfigMap into the driver namespace, which the
install detects and reuses instead of copying. Use `osac-csi` as the
target namespace so the release matches the operator-driven dispatch.

**Two-cluster VMaaS.** The VMaaS target is a separate OpenShift cluster.
The install reads the fulfillment credentials Secret and CA bundle on the
hub (the AAP controller's ambient context) and copies both into the
driver namespace on the target. The target cluster additionally needs a
network path to the Fulfillment gRPC endpoint (an externally reachable
Route/VIP, passed via the survey) and must trust the issuer CA — the
copied CA bundle provides that.

**Pass criteria for the installer test** (either topology; run it
hub-local first): the csi-driver release is deployed, the
`csi.osac.openshift.io` CSIDriver is registered, the pure node plugin
DaemonSet and the controller Deployment are available, and the controller
authenticates to the **real** Fulfillment service — `allowStub: false`
with the OAuth client_credentials grant against the copied
`fulfillment-controller-credentials` — visible in the controller logs as
successful token acquisition with no `PERMISSION_DENIED`.

**What a successful install does not prove.** It does not prove that a
Pure-backed VM disk provisions through OSAC CSI. Volume provisioning
additionally requires the hub-side `PureVendorProvisioner` (enabled via
`operator.vendorControllers` — see Prerequisites) with a per-tenant Pure
controller and a registered StorageBackend/StorageTier — none of which
this install touches — and no real-backend lifecycle coverage exists
in-tree (OSAC-4845); the CSP-managed tenant question above is
unresolved. The full VM-disk lifecycle through OSAC CSI is tracked by
OSAC-8981, with real-FlashBlade testing under OSAC-9168.

## Playbooks

| Playbook | Runs | Creates |
|---|---|---|
| `playbook_osac_install_pure_csi_driver.yml` | `tasks/install.yml` | csi-driver Helm release (OSAC controller + node plugin + pure node DaemonSet), `px-pure-secret`, copied fulfillment credentials + CA bundle |
| `playbook_osac_create_pure_csp_storageclasses.yml` | `tasks/storageclass.yml` | One CSP-owned StorageClass per tier |

Both require an explicit target kubeconfig (`remote_cluster_kubeconfig` or
`pure_storage_csi_kubeconfig`) pointing at the selected VMaaS target
cluster — never a CaaS/ClusterOrder guest cluster. The run fails fast when
it is not set.

## Deviations from the vendor's officially supported PX-CSI install

The vendor-documented method (Portworx CSI docs, "Install PX-CSI on
OpenShift") is the Portworx Operator plus a StorageCluster. This variant
deliberately replaces it with the OSAC meta-driver; every deviation:

| # | Deviation | Why |
|---|---|---|
| 1 | No Portworx Operator, no StorageCluster | The OSAC csi-driver Helm chart renders the deployments with explicit values; volumes must route through fulfillment for tier resolution, quota and billing — the vendor operator provisions straight from PVCs with no OSAC in the path |
| 2 | Vendor sidecars dropped (provisioner, attacher, registrar) | The meta-driver hosts its own sidecars; the operator issues raw CSI RPCs. Only the plugin containers are deployed |
| 3 | Pure node plugin registers no CSIDriver of its own | It serves a unix socket the OSAC node plugin dials; `pxd.portworx.com` never appears on the target cluster |
| 4 | Per-tenant controller runs on the **hub**, not the target | `pure=none` route: the hub operator dials `pure-csi-<hash>` from the tenant's hub Secret; the target cluster holds no FlashBlade credentials beyond the node plugin's discovery Secret |
| 5 | `vendorControllers` set to `lvms=none,pure=none` | Advertise only providers with a registered provisioner; the chart default also advertises vast/netapp hub Services that do not exist on a VMaaS target |
| 6 | Fulfillment wiring (`allowStub: false`, copied OAuth credentials, CA bundle) | OSAC-specific; no vendor equivalent |

What is **kept** from the vendor method: the `px-pure-secret` Secret name
and its `pure.json` payload (`FlashBlades[{MgmtEndPoint, NFSEndPoint,
APIToken, Realm}]`, Realm per the secure-multi-tenancy field), and the
vendor plugin image pinned verbatim.

## Prerequisites (documented, never auto-remediated)

**Target cluster:**

- NFS utilities on all nodes including control-plane nodes, and node-level
  DNS resolution for the NFS endpoint (the node plugin mounts in the host
  network namespace; cluster DNS is not used).
- Reachability of both FlashBlade endpoints and of the fulfillment gRPC
  endpoint from the target cluster.
- A csi-driver chart version (`OSAC_CSI_DRIVER_CHART_VERSION` on the job
  pod, or the `pure_storage_csi_chart_version` survey override).

**Hub (this playbook reads, never installs):**

- A running fulfillment-service and its OIDC issuer.
- `fulfillment-controller-credentials` in the platform namespace
  (osac-infra's create-controller-credentials hook).
- The osac-operator with the `PureVendorProvisioner` **enabled**. The
  operator constructs the provisioner only when
  `operator.vendorControllers` (installer values, rendered to the
  operator's `OSAC_VENDOR_CONTROLLERS` env) contains a `pure` key; for
  pure the value is an enablement marker — `pure: none` suffices, the
  actual endpoints are read from each tenant's hub Secret at provision
  time. **The installer default is `vendorControllers: {}`**, which
  leaves volume provisioning disabled entirely: a stock hub logs
  "no vendor controllers configured; volume provisioning disabled" and
  has no PureVendorProvisioner at runtime, so a `provider: pure` Volume
  dead-ends with `ProviderNotImplemented` before it ever reaches
  `readTenantConfig`. This chart-default-vs-installer drift is a
  documented limitation of the CSI provider onboarding guide (PR #3359).
- Per-tenant Pure controllers (`pure-csi-<hash>`, created by this role's
  tenant-dispatch `setup.yaml`).
- A registered StorageBackend (`provider: pure`) and StorageTiers whose
  names match the tiers passed to the StorageClass playbook.

**Existing objects:** install.yml refuses to reconcile a `px-pure-secret`
it did not create (identified by the `app.kubernetes.io/managed-by:
osac-aap` label). Have the owner remove it first.

## Defaults (verify before first use)

`pure_storage_osac_csi_driver_name` (`csi.osac.openshift.io`),
`pure_storage_csi_release_name` (`csi-driver` — matches the
operator-driven `csi_driver_install` role so a single-cluster deployment
converges on one release), `pure_storage_csi_chart_registry`
(`oci://ghcr.io/osac-project/charts`), `pure_storage_csi_image_repository`
/ `pure_storage_csi_image_tag` (`docker.io/portworx/px-pure-csi-driver`,
`26.3.0` — validate against the vendor compatibility matrix),
`pure_storage_csi_secret_name` (`px-pure-secret`),
`pure_storage_csi_node_socket_path`
(`/var/lib/kubelet/plugins/csi.pure.purestorage.com`),
`pure_storage_csi_vendor_controllers` (`lvms=none,pure=none`),
`pure_storage_csi_fulfillment_credentials_namespace` (`osac`),
`pure_storage_csi_fulfillment_ca_bundle_config_map` (`ca-bundle`).

`pure_storage_csi_target_namespace` has no default: the install fails fast
until the CSP admin sets it. On a single-cluster deployment use `osac-csi`
to match the operator-driven dispatch namespace.

The socket path joins the hand-synced copies named in the CSI
provider-onboarding guide (chart values, AAP service role, `osac_csi_storage`
template role, integration targets, and now this role); there is no
automated drift check.

## Post-install verification

install.yml waits for the `csi.osac.openshift.io` CSIDriver, the
`csi-driver-pure-node` DaemonSet and the `csi-driver-controller`
Deployment. Before creating StorageClasses, also verify:

```bash
kubectl get csidriver csi.osac.openshift.io
kubectl get daemonset csi-driver-pure-node -n <target-namespace>
kubectl get secret px-pure-secret -n <target-namespace>
kubectl logs deploy/csi-driver-controller -n <target-namespace> | grep -i fulfillment
```

> Vendor-doc caveats to settle on the target bundle before calling this
> supported: confirm the node plugin's socket-served invocation
> (`--plugin=node --endpoint=...`) matches what the vendor's own node
> DaemonSet needs in standalone mode — the repo's manual install
> (`tests/manual/pure/pure-csi-driver-installation.md`) runs the same image
> with `--mode=standalone`, which the chart does not pass; and validate the
> image tag against the vendor's compatibility matrix for the target
> Purity//FB version.

## StorageClass creation (`storageclass.yml`)

Requires the CSIDriver to be registered (run the install playbook first).
Input: `pure_storage_csp_storage_tiers`, a non-empty list of tiers, each
with a `name`; optional per tier: `storageclass_name`, `mount_options`
(defaults to `[pure_storage_nfs_version]`, `nfsvers=4.1`). Tier
`parameters` are **rejected**: the meta-driver consumes only `osac.tier`
and `tenant` from the class, and the vendor `CreateVolume` parameters are
built hub-side by the PureVendorProvisioner from the resolved backend and
tier — arbitrary class parameters would be inert controls that never
reach the vendor driver.

Classes are named `pure-nfs-csp-managed-<tier>`, labeled
`osac.openshift.io/tenant: csp-managed` and
`osac.openshift.io/storage-tier: <tier>` — the same names and labels as the
native variant so OSAC's discovery is identical across both branches. The
provisioner is `csi.osac.openshift.io` with parameters `osac.tier` and
`tenant: csp-managed`.

**Open design question this variant must answer:** the meta-driver forwards
the class's `tenant` parameter to fulfillment as the volume's tenant
identity. `csp-managed` is a shared-tenancy label convention, not a tenant;
whether fulfillment accepts a csp-managed Volume request — and which
hub-side Pure controller and credentials serve it — is unresolved. The
native variant has no such question because its classes never traverse
fulfillment. Track the decision here before offering these classes to
tenants.

Tier names must match the StorageTier names registered in OSAC:
`osac.tier` is the key fulfillment resolves the volume against.

## Tenant dispatch on this branch

The tenant-dispatch path (`ensure_storage_class.yaml`) is unchanged from
`main`: it still creates `pure-<protocol>-<tenant>-<tier>` classes with
provisioner `pxd.portworx.com` and per-tenant CSI Secrets, and it still
fails when the native PX-CSI driver is absent. On this branch that means
tenant onboarding for pure does not work against the meta-driver install:
adopting the meta-driver model for VMaaS additionally requires rerouting
the VMaaS tenant dispatch to the `osac_csi_storage` role (the CaaS
dispatch path) or extending it — that rerouting is the working-group
decision this branch exists to inform, and it is intentionally out of
scope here.

## Related tracking

- **OSAC-8981** — the Pure FlashBlade NFS VM-disk lifecycle through OSAC
  CSI for an OSAC-managed tier (deployed validation included). This is
  this branch's productionization path: it carries the per-tenant
  identity, hub controller and credential wiring the CSP-shared surface
  here deliberately does not provide.
- **OSAC-8964** — tier-based driver selection on VMaaS: skip the native
  install only for tiers explicitly routed through OSAC CSI. The
  dispatch-side companion to this branch; it explicitly leaves
  CSP-managed tiers and classes unaffected.
- **OSAC-9168** — real-FlashBlade end-to-end testing (CaaS OSAC-CSI
  validation P1, VMaaS Pure workflow regression P2). Neither branch may
  be called validated before it passes.
- **OSAC-4845** — the tree-wide real-vendor CSI component-integration
  gap; the reason both branches ship as "deployment unverified".

## AAP job templates

Both playbooks are published as AAP job templates by config-as-code
(`config_as_code/roles/aap/vars/controller.yml`):
`<prefix>-install-pure-csi-driver` and
`<prefix>-create-pure-csp-storageclasses`, both on the `storage-operations`
inventory and instance group with `allow_simultaneous: false`.

**Launched manually.** Neither template is a node in any workflow and
neither has an automated trigger: a Cloud Provider Admin (the OSAC persona,
the `cloud-provider-admin` role) starts each job by hand from the AAP
controller. OSAC tenant onboarding never launches these templates — but it
can install or converge the **same `csi-driver` Helm release** through its
own gated dispatch (`operator.vmaasCsiDriverInstall.enabled`, OSAC-9188;
the hub is the VMaaS target on single-cluster profiles), which is why the
install playbook merges its values into the deployed release rather than
replacing them. The classes this surface creates are consumed by tenant
onboarding read-only (csp-managed discovery); the install itself is never
onboarding-triggered.

The install survey additionally collects the fulfillment endpoint and
issuer URL next to the FlashBlade inputs and target kubeconfig.
