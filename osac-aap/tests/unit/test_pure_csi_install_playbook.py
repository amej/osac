"""Run the CSP-admin PX-CSI playbooks with recorded Kubernetes modules."""

import json
import os
import secrets
import subprocess
from pathlib import Path

OSAC_AAP = Path(__file__).resolve().parents[2]

# Stateful Kubernetes module doubles for the CSP-admin PX-CI playbook tests.
# The k8s module stores applied definitions; k8s_info synthesizes the OLM and
# Portworx resources the playbooks wait for (Subscription status, Succeeded
# CSV, PackageManifest catalog status, established CRDs, Online StorageCluster)
# and registers the pxd.portworx.com CSIDriver when a StorageCluster is
# created, the way the real operator would.
PX_CSI_RECORDER = """
import json
import os
from pathlib import Path
from ansible.module_utils.basic import AnsibleModule

module = AnsibleModule(argument_spec={
    "api_version": {"type": "str"},
    "kind": {"type": "str"},
    "name": {"type": "str"},
    "namespace": {"type": "str"},
    "kubeconfig": {"type": "str"},
    "validate_certs": {"type": "bool", "default": True},
    "state": {"type": "str"},
    "definition": {"type": "dict"},
    "apply": {"type": "bool"},
    "server_side_apply": {"type": "dict"},
})
params = module.params
with open(os.environ["OSAC_PX_CSI_CAPTURE"], "a") as capture:
    capture.write(json.dumps({"module": Path(__file__).stem, **params}) + "\\n")

state_path = Path(os.environ["OSAC_PX_CSI_STATE"])
state = json.loads(state_path.read_text())
definition = params.get("definition") or {}
resource = definition.get("kind") or params.get("kind")
name = (definition.get("metadata") or {}).get("name") or params.get("name")
namespace = (definition.get("metadata") or {}).get("namespace") or params.get("namespace")
key = json.dumps((resource, name, namespace))

if Path(__file__).stem == "k8s":
    if params.get("state") == "present":
        state[key] = definition
        # Double for the Portworx operator: creating the StorageCluster
        # brings its CSI driver online and registers pxd.portworx.com.
        if resource == "StorageCluster":
            state[json.dumps(("CSIDriver", "pxd.portworx.com", None))] = {
                "apiVersion": "storage.k8s.io/v1",
                "kind": "CSIDriver",
                "metadata": {"name": "pxd.portworx.com"},
            }
        state_path.write_text(json.dumps(state))
        module.exit_json(changed=True, result=definition)
    if params.get("state") == "absent":
        state.pop(key, None)
        state_path.write_text(json.dumps(state))
        module.exit_json(changed=True)
    module.exit_json(changed=False)

stored = state.get(key)
if resource == "Subscription":
    resources = [dict(stored, status={
        "currentCSV": "portworx-operator.v26.2.2",
        "installedCSV": "portworx-operator.v26.2.2",
    })] if stored else []
elif resource == "ClusterServiceVersion":
    resources = [{"metadata": {"name": name}, "status": {"phase": "Succeeded"}}]
elif resource == "PackageManifest":
    resources = [{
        "metadata": {"name": name},
        "status": {
            "catalogSource": "certified-operators",
            "catalogSourceNamespace": "openshift-marketplace",
            "defaultChannel": "stable",
            "packageName": name,
            "channels": [{"name": "stable", "currentCSV": "portworx-operator.v26.2.2"}],
        },
    }]
elif resource == "CustomResourceDefinition":
    resources = [{
        "metadata": {"name": name},
        "status": {"conditions": [{"type": "Established", "status": "True"}]},
    }]
elif resource == "StorageCluster":
    if stored:
        resources = [dict(stored, status={
            "conditions": [{"type": "Online", "status": "True"}]
        })]
    else:
        resources = []
else:
    resources = [stored] if stored else []
module.exit_json(changed=False, resources=resources)
"""


def run_playbook(
    tmp_path: Path,
    playbook: str,
    extra_vars: dict,
    state_seed: dict | None = None,
    env_overrides: dict | None = None,
) -> tuple[subprocess.CompletedProcess, list[dict]]:
    """Run one CSP-admin playbook with recorded Kubernetes module calls."""
    modules = tmp_path / "ansible_collections/kubernetes/core/plugins/modules"
    modules.mkdir(parents=True)
    for name in ("k8s", "k8s_info"):
        (modules / f"{name}.py").write_text(PX_CSI_RECORDER)

    capture = tmp_path / "px-csi-calls.jsonl"
    state = tmp_path / "px-csi-state.json"
    state.write_text(json.dumps(state_seed or {}))

    vars_file = tmp_path / "extra-vars.json"
    vars_file.write_text(json.dumps(extra_vars))

    environment = {
        **os.environ,
        "ANSIBLE_CONFIG": str(OSAC_AAP / "ansible.cfg"),
        "ANSIBLE_COLLECTIONS_PATH": f"{tmp_path}:{OSAC_AAP / 'collections'}:{OSAC_AAP / 'vendor'}",
        "ANSIBLE_FORCE_COLOR": "false",
        "ANSIBLE_STDOUT_CALLBACK": "default",
        "ANSIBLE_INVENTORY_UNPARSED_WARNING": "False",
        "ANSIBLE_LOCALHOST_WARNING": "False",
        "OSAC_PX_CSI_CAPTURE": str(capture),
        "OSAC_PX_CSI_STATE": str(state),
    }
    for key, value in (env_overrides or {}).items():
        if value is None:
            environment.pop(key, None)
        else:
            environment[key] = value
    result = subprocess.run(
        ["ansible-playbook", "-i", "localhost,", str(OSAC_AAP / playbook),
         "-e", f"@{vars_file}"],
        cwd=OSAC_AAP,
        env=environment,
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    calls = []
    if capture.exists():
        calls = [json.loads(line) for line in capture.read_text().splitlines()]
    return result, calls


def applied_definitions(calls: list[dict]) -> list[dict]:
    return [call["definition"] for call in calls if call.get("definition")]


def index_of_applied(calls: list[dict], kind: str, name: str) -> int:
    for i, call in enumerate(calls):
        definition = call.get("definition") or {}
        if definition.get("kind") == kind and definition["metadata"]["name"] == name:
            return i
    raise AssertionError(f"No applied {kind} {name!r} in captured calls")


def test_install_playbook_requires_target_kubeconfig(tmp_path: Path) -> None:
    """Without a target kubeconfig the playbook fails before any cluster call."""
    result, calls = run_playbook(tmp_path, "playbook_osac_install_pure_csi_driver.yml", {
        "pure_storage_flashblade_mgmt_endpoint": "flashblade-mgmt.example.com",
        "pure_storage_flashblade_nfs_endpoint": "flashblade-nfs.example.com",
        "pure_storage_flashblade_api_token": secrets.token_hex(16),
        "pure_storage_realm": "demo-realm",
        "pure_storage_csi_target_namespace": "portworx",
    })
    assert result.returncode != 0
    assert "remote_cluster_kubeconfig" in result.stdout
    assert calls == []


def test_install_playbook_fails_fast_on_missing_flashblade_inputs(tmp_path: Path) -> None:
    """Missing FlashBlade inputs abort before any cluster access."""
    result, calls = run_playbook(tmp_path, "playbook_osac_install_pure_csi_driver.yml", {
        "remote_cluster_kubeconfig": "/fixture/workload.kubeconfig",
        "pure_storage_realm": "demo-realm",
        "pure_storage_csi_target_namespace": "portworx",
    })
    assert result.returncode != 0
    assert "pure_storage_flashblade_mgmt_endpoint" in result.stdout
    assert "must all be set" in result.stdout
    assert calls == []


def test_install_playbook_happy_path(tmp_path: Path) -> None:
    """The install creates the OLM chain, secret and StorageCluster in order."""
    token = secrets.token_hex(16)
    result, calls = run_playbook(tmp_path, "playbook_osac_install_pure_csi_driver.yml", {
        "remote_cluster_kubeconfig": "/fixture/workload.kubeconfig",
        "pure_storage_flashblade_mgmt_endpoint": "flashblade-mgmt.example.com",
        "pure_storage_flashblade_nfs_endpoint": "flashblade-nfs.example.com",
        "pure_storage_flashblade_api_token": token,
        "pure_storage_realm": "demo-realm",
        "pure_storage_csi_target_namespace": "portworx",
    })
    assert result.returncode == 0, result.stdout + result.stderr

    assert calls
    assert all(call["kubeconfig"] == "/fixture/workload.kubeconfig" for call in calls)

    definitions = applied_definitions(calls)
    namespaces = sorted(d["metadata"]["name"] for d in definitions if d.get("kind") == "Namespace")
    assert namespaces == ["portworx", "portworx-operator"]

    operator_groups = [d for d in definitions if d.get("kind") == "OperatorGroup"]
    assert [group["metadata"]["name"] for group in operator_groups] == ["portworx-operator-group"]
    assert all(group["spec"]["targetNamespaces"] == [] for group in operator_groups)

    subscriptions = [d for d in definitions if d.get("kind") == "Subscription"]
    assert len(subscriptions) == 1
    subscription = subscriptions[0]
    assert subscription["metadata"]["name"] == "portworx-operator"
    assert subscription["metadata"]["namespace"] == "portworx-operator"
    assert subscription["metadata"]["labels"]["osac.openshift.io/native-csi-provider"] == "pure"
    assert subscription["spec"] == {
        "channel": "stable",
        "installPlanApproval": "Automatic",
        "name": "portworx-operator",
        "source": "certified-operators",
        "sourceNamespace": "openshift-marketplace",
    }

    secret_defs = [d for d in definitions if d.get("kind") == "Secret"]
    assert [secret["metadata"]["name"] for secret in secret_defs] == ["px-pure-secret"]
    assert secret_defs[0]["metadata"]["namespace"] == "portworx"
    pure_json = json.loads(secret_defs[0]["stringData"]["pure.json"])
    assert pure_json["FlashBlades"] == [{
        "MgmtEndPoint": "flashblade-mgmt.example.com",
        "NFSEndPoint": "flashblade-nfs.example.com",
        "APIToken": token,
        "Realm": "demo-realm",
    }]

    storage_clusters = [d for d in definitions if d.get("kind") == "StorageCluster"]
    assert [cluster["metadata"]["name"] for cluster in storage_clusters] == ["px-pure-csi"]
    assert all(cluster["metadata"]["namespace"] == "portworx" for cluster in storage_clusters)
    # The vendor's documented PX-CSI selection: spec.image is the PX-CSI
    # driver image (the operator default is the Enterprise monitor) and
    # misc-args selects the CSI FA/FB license. Default StorageClasses are
    # disabled so workloads cannot bypass the csp-managed tier classes.
    assert all(
        cluster["spec"]["image"] == "docker.io/portworx/px-pure-csi-driver:26.3.0"
        for cluster in storage_clusters
    )
    assert all(cluster["spec"]["imagePullPolicy"] == "Always" for cluster in storage_clusters)
    assert all(
        cluster["metadata"]["annotations"]["portworx.io/misc-args"] == "--oem px-csi"
        for cluster in storage_clusters
    )
    assert all(
        cluster["metadata"]["annotations"]["portworx.io/disable-storage-class"] == "true"
        for cluster in storage_clusters
    )
    assert all("stringData" not in cluster for cluster in storage_clusters)

    # px-pure-secret exists before the StorageCluster is created.
    assert index_of_applied(calls, "Secret", "px-pure-secret") < index_of_applied(
        calls, "StorageCluster", "px-pure-csi"
    )

    # The catalog verification and the OLM/Portworx waits all ran.
    assert any(
        call.get("kind") == "PackageManifest" and call.get("name") == "portworx-operator"
        for call in calls
    )
    assert any(call.get("kind") == "ClusterServiceVersion" for call in calls)
    assert any(
        call.get("kind") == "CustomResourceDefinition"
        and call.get("name") == "storageclusters.core.libopenstorage.org"
        for call in calls
    )
    assert any(call.get("kind") == "StorageCluster" for call in calls)
    assert any(
        call.get("kind") == "CSIDriver" and call.get("name") == "pxd.portworx.com"
        for call in calls
    )


def test_install_playbook_refuses_unowned_secret(tmp_path: Path) -> None:
    """A pre-existing unlabelled px-pure-secret is never overwritten."""
    seeded_secret = {
        json.dumps(("Secret", "px-pure-secret", "portworx")): {
            "kind": "Secret",
            "metadata": {"name": "px-pure-secret", "namespace": "portworx"},
            "stringData": {"pure.json": "{}"},
        }
    }
    result, calls = run_playbook(
        tmp_path,
        "playbook_osac_install_pure_csi_driver.yml",
        {
            "remote_cluster_kubeconfig": "/fixture/workload.kubeconfig",
            "pure_storage_flashblade_mgmt_endpoint": "flashblade-mgmt.example.com",
            "pure_storage_flashblade_nfs_endpoint": "flashblade-nfs.example.com",
            "pure_storage_flashblade_api_token": secrets.token_hex(16),
            "pure_storage_realm": "demo-realm",
            "pure_storage_csi_target_namespace": "portworx",
        },
        state_seed=seeded_secret,
    )
    assert result.returncode != 0
    assert "was not created by this playbook" in result.stdout
    # The ownership preflight runs before the first mutation: a rejected run
    # must not have created the Subscription, namespaces or StorageCluster.
    assert applied_definitions(calls) == []


def test_storageclasses_playbook_requires_registered_driver(tmp_path: Path) -> None:
    """Class creation refuses to run while the driver is not registered."""
    result, calls = run_playbook(tmp_path, "playbook_osac_create_pure_csp_storageclasses.yml", {
        "remote_cluster_kubeconfig": "/fixture/workload.kubeconfig",
        "pure_storage_csp_nfs_server": "flashblade-nfs.example.com",
        "pure_storage_csp_nfs_policy": "csp-shared-policy",
        "pure_storage_csp_storage_tiers": [{"name": "gold"}],
    })
    assert result.returncode != 0
    assert "is not registered on the target cluster" in result.stdout
    assert not any(d.get("kind") == "StorageClass" for d in applied_definitions(calls))


def test_storageclasses_playbook_creates_csp_owned_classes(tmp_path: Path) -> None:
    """One csp-managed labeled StorageClass is created per input tier."""
    seeded_driver = {
        json.dumps(("CSIDriver", "pxd.portworx.com", None)): {
            "kind": "CSIDriver",
            "metadata": {"name": "pxd.portworx.com"},
        }
    }
    result, calls = run_playbook(
        tmp_path,
        "playbook_osac_create_pure_csp_storageclasses.yml",
        {
            "remote_cluster_kubeconfig": "/fixture/workload.kubeconfig",
            "pure_storage_csp_nfs_server": "flashblade-nfs.example.com",
            "pure_storage_csp_nfs_policy": "csp-shared-policy",
            "pure_storage_csp_storage_tiers": [
                {"name": "gold"},
                {
                    "name": "silver",
                    "storageclass_name": "custom-silver",
                    "parameters": {"pure_fb_hard_limit_enabled": "false"},
                },
            ],
        },
        state_seed=seeded_driver,
    )
    assert result.returncode == 0, result.stdout + result.stderr

    classes = [d for d in applied_definitions(calls) if d.get("kind") == "StorageClass"]
    assert sorted(c["metadata"]["name"] for c in classes) == [
        "custom-silver", "pure-nfs-csp-managed-gold",
    ]
    by_name = {c["metadata"]["name"]: c for c in classes}
    assert by_name["pure-nfs-csp-managed-gold"]["metadata"]["labels"] == {
        "osac.openshift.io/tenant": "csp-managed",
        "osac.openshift.io/storage-tier": "gold",
    }
    assert by_name["pure-nfs-csp-managed-gold"]["provisioner"] == "pxd.portworx.com"
    assert by_name["pure-nfs-csp-managed-gold"]["mountOptions"] == ["nfsvers=4.1"]
    # The base backend contract mirrors the tenant-dispatch StorageClasses;
    # tier parameters may only add to or override non-reserved entries.
    assert by_name["pure-nfs-csp-managed-gold"]["parameters"] == {
        "backend": "pure_file",
        "pure_nfs_server": "flashblade-nfs.example.com",
        "pure_nfs_policy": "csp-shared-policy",
        "pure_fb_hard_limit_enabled": "true",
    }
    assert by_name["custom-silver"]["parameters"] == {
        "backend": "pure_file",
        "pure_nfs_server": "flashblade-nfs.example.com",
        "pure_nfs_policy": "csp-shared-policy",
        "pure_fb_hard_limit_enabled": "false",
    }
    assert by_name["custom-silver"]["metadata"]["labels"]["osac.openshift.io/storage-tier"] == "silver"
    assert all(c["metadata"]["labels"]["osac.openshift.io/tenant"] == "csp-managed" for c in classes)


def test_storageclasses_playbook_refuses_foreign_class(tmp_path: Path) -> None:
    """A pre-existing unlabelled StorageClass is never taken over."""
    seeded = {
        json.dumps(("CSIDriver", "pxd.portworx.com", None)): {
            "kind": "CSIDriver",
            "metadata": {"name": "pxd.portworx.com"},
        },
        json.dumps(("StorageClass", "pure-nfs-csp-managed-gold", None)): {
            "kind": "StorageClass",
            "metadata": {"name": "pure-nfs-csp-managed-gold"},
            "provisioner": "foreign.example.com",
        },
    }
    result, calls = run_playbook(
        tmp_path,
        "playbook_osac_create_pure_csp_storageclasses.yml",
        {
            "remote_cluster_kubeconfig": "/fixture/workload.kubeconfig",
            "pure_storage_csp_nfs_server": "flashblade-nfs.example.com",
            "pure_storage_csp_nfs_policy": "csp-shared-policy",
            "pure_storage_csp_storage_tiers": [{"name": "gold"}],
        },
        state_seed=seeded,
    )
    assert result.returncode != 0
    assert "pure-nfs-csp-managed-gold" in result.stdout
    assert "never reconciles a StorageClass it did not create" in result.stdout
    assert not any(d.get("kind") == "StorageClass" for d in applied_definitions(calls))


def test_install_playbook_accepts_kubeconfig_content(tmp_path: Path) -> None:
    """Survey-style kubeconfig content is written to a temp file and used."""
    kubeconfig_content = (
        "apiVersion: v1\nkind: Config\nclusters: []\ncontexts: []\n"
    )
    result, calls = run_playbook(tmp_path, "playbook_osac_install_pure_csi_driver.yml", {
        "remote_cluster_kubeconfig": kubeconfig_content,
        "pure_storage_flashblade_mgmt_endpoint": "flashblade-mgmt.example.com",
        "pure_storage_flashblade_nfs_endpoint": "flashblade-nfs.example.com",
        "pure_storage_flashblade_api_token": secrets.token_hex(16),
        "pure_storage_realm": "demo-realm",
        "pure_storage_csi_target_namespace": "portworx",
    })
    assert result.returncode == 0, result.stdout + result.stderr
    assert calls
    used = {call["kubeconfig"] for call in calls}
    assert len(used) == 1
    [kubeconfig_path] = used
    assert Path(kubeconfig_path).read_text() == kubeconfig_content
    assert kubeconfig_path != kubeconfig_content


def test_install_playbook_falls_back_to_worker_mounted_kubeconfig(tmp_path: Path) -> None:
    """Without a survey kubeconfig the worker's mounted path is used."""
    result, calls = run_playbook(
        tmp_path,
        "playbook_osac_install_pure_csi_driver.yml",
        {
            "pure_storage_flashblade_mgmt_endpoint": "flashblade-mgmt.example.com",
            "pure_storage_flashblade_nfs_endpoint": "flashblade-nfs.example.com",
            "pure_storage_flashblade_api_token": secrets.token_hex(16),
            "pure_storage_realm": "demo-realm",
            "pure_storage_csi_target_namespace": "portworx",
        },
        env_overrides={"OSAC_REMOTE_CLUSTER_KUBECONFIG": "/etc/osac/remote-cluster-kubeconfig"},
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert calls
    assert all(
        call["kubeconfig"] == "/etc/osac/remote-cluster-kubeconfig" for call in calls
    )


def test_storageclasses_playbook_parses_json_tier_string(tmp_path: Path) -> None:
    """The survey's JSON tier string is parsed into the tier list."""
    seeded_driver = {
        json.dumps(("CSIDriver", "pxd.portworx.com", None)): {
            "kind": "CSIDriver",
            "metadata": {"name": "pxd.portworx.com"},
        }
    }
    result, calls = run_playbook(
        tmp_path,
        "playbook_osac_create_pure_csp_storageclasses.yml",
        {
            "remote_cluster_kubeconfig": "/fixture/workload.kubeconfig",
            "pure_storage_csp_nfs_server": "flashblade-nfs.example.com",
            "pure_storage_csp_nfs_policy": "csp-shared-policy",
            "pure_storage_csp_storage_tiers": json.dumps([
                {"name": "gold"},
                {"name": "silver", "storageclass_name": "custom-silver"},
            ]),
        },
        state_seed=seeded_driver,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    classes = [d for d in applied_definitions(calls) if d.get("kind") == "StorageClass"]
    assert sorted(c["metadata"]["name"] for c in classes) == [
        "custom-silver", "pure-nfs-csp-managed-gold",
    ]


def test_storageclasses_playbook_rejects_duplicate_effective_names(tmp_path: Path) -> None:
    """Two tiers resolving to one StorageClass name abort before any write."""
    result, calls = run_playbook(
        tmp_path,
        "playbook_osac_create_pure_csp_storageclasses.yml",
        {
            "remote_cluster_kubeconfig": "/fixture/workload.kubeconfig",
            "pure_storage_csp_nfs_server": "flashblade-nfs.example.com",
            "pure_storage_csp_nfs_policy": "csp-shared-policy",
            "pure_storage_csp_storage_tiers": [
                {"name": "gold"},
                {"name": "gold"},
            ],
        },
    )
    assert result.returncode != 0
    assert "duplicate StorageClass names" in result.stdout
    assert calls == []


def test_storageclasses_playbook_requires_nfs_contract_inputs(tmp_path: Path) -> None:
    """The shared Realm NFS inputs are validated before any cluster access."""
    result, calls = run_playbook(
        tmp_path,
        "playbook_osac_create_pure_csp_storageclasses.yml",
        {
            "remote_cluster_kubeconfig": "/fixture/workload.kubeconfig",
            "pure_storage_csp_nfs_server": "flashblade-nfs.example.com",
            "pure_storage_csp_storage_tiers": [{"name": "gold"}],
        },
    )
    assert result.returncode != 0
    assert "pure_storage_csp_nfs_server and pure_storage_csp_nfs_policy" in result.stdout
    assert calls == []


def test_storageclasses_playbook_rejects_backend_contract_overrides(tmp_path: Path) -> None:
    """Tier parameters may not override the shared backend contract keys."""
    result, calls = run_playbook(
        tmp_path,
        "playbook_osac_create_pure_csp_storageclasses.yml",
        {
            "remote_cluster_kubeconfig": "/fixture/workload.kubeconfig",
            "pure_storage_csp_nfs_server": "flashblade-nfs.example.com",
            "pure_storage_csp_nfs_policy": "csp-shared-policy",
            "pure_storage_csp_storage_tiers": [
                {"name": "gold", "parameters": {"backend": "pure_block"}},
                {"name": "silver", "parameters": {"pure_nfs_policy": "other-policy"}},
            ],
        },
    )
    assert result.returncode != 0
    assert "may not override backend, pure_nfs_server or pure_nfs_policy" in result.stdout
    assert "gold:backend" in result.stdout
    assert "silver:pure_nfs_policy" in result.stdout
    assert calls == []
