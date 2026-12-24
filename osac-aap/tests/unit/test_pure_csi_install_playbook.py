"""Run the CSP-admin OSAC CSI driver playbooks with recorded modules."""

import json
import os
import secrets
import subprocess
from pathlib import Path

OSAC_AAP = Path(__file__).resolve().parents[2]

# Stateful module doubles for the CSP-admin OSAC CSI driver playbook tests.
# k8s stores applied definitions; k8s_info synthesizes the driver resources
# the playbooks wait for (CSIDriver registration after the Helm install,
# available DaemonSet/Deployment status) and returns stored Secrets,
# ConfigMaps and StorageClasses. helm records the release values and
# registers the csi.osac.openshift.io CSIDriver in the shared state file,
# the way the chart would; helm_info reports a previously-installed release
# so the vendorSockets convergence can be exercised.
PX_CSI_RECORDER = """
import json
import os
from pathlib import Path
from ansible.module_utils.basic import AnsibleModule

_K8S_SPEC = {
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
}
_SPECS = {
    "k8s": _K8S_SPEC,
    "k8s_info": _K8S_SPEC,
    "helm": {
        "name": {"type": "str"},
        "chart_ref": {"type": "str"},
        "chart_version": {"type": "str"},
        "release_namespace": {"type": "str"},
        "release_state": {"type": "str"},
        "release_values": {"type": "dict"},
        "reuse_values": {"type": "bool", "default": False},
        "reset_values": {"type": "bool", "default": True},
        "kubeconfig": {"type": "str"},
    },
    "helm_info": {
        "name": {"type": "str"},
        "release_namespace": {"type": "str"},
        "kubeconfig": {"type": "str"},
    },
}
module = AnsibleModule(argument_spec=_SPECS[Path(__file__).stem])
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
        state_path.write_text(json.dumps(state))
        module.exit_json(changed=True, result=definition)
    if params.get("state") == "absent":
        state.pop(key, None)
        state_path.write_text(json.dumps(state))
        module.exit_json(changed=True)
    module.exit_json(changed=False)

if Path(__file__).stem == "helm":
    release_namespace = params.get("release_namespace")
    release_key = json.dumps(("HelmRelease", name, release_namespace))
    state[release_key] = {"values": params.get("release_values") or {}}
    # Double for the csi-driver chart: installing the release registers the
    # meta-driver's CSIDriver, which the install playbook waits for.
    state[json.dumps(("CSIDriver", "csi.osac.openshift.io", None))] = {
        "apiVersion": "storage.k8s.io/v1",
        "kind": "CSIDriver",
        "metadata": {"name": "csi.osac.openshift.io"},
    }
    state_path.write_text(json.dumps(state))
    module.exit_json(changed=True)

if Path(__file__).stem == "helm_info":
    release = state.get(
        json.dumps(("HelmRelease", name, params.get("release_namespace")))
    )
    if release:
        module.exit_json(changed=False, status={"values": release["values"]})
    module.exit_json(changed=False, status=None)

stored = state.get(key)
if resource == "DaemonSet":
    resources = [{"metadata": {"name": name, "namespace": namespace},
                  "status": {"numberUnavailable": 0}}]
elif resource == "Deployment":
    resources = [{"metadata": {"name": name, "namespace": namespace},
                  "status": {"availableReplicas": 1}}]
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
    """Run one CSP-admin playbook with recorded Kubernetes and Helm modules."""
    modules = tmp_path / "ansible_collections/kubernetes/core/plugins/modules"
    modules.mkdir(parents=True, exist_ok=True)
    for name in ("k8s", "k8s_info", "helm", "helm_info"):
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
        "OSAC_CSI_DRIVER_CHART_REF": "",
        "OSAC_CSI_DRIVER_CHART_VERSION": "1.2.3",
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


INSTALL_VARS = {
    "remote_cluster_kubeconfig": "/fixture/workload.kubeconfig",
    "pure_storage_flashblade_mgmt_endpoint": "flashblade-mgmt.example.com",
    "pure_storage_flashblade_nfs_endpoint": "flashblade-nfs.example.com",
    "pure_storage_flashblade_api_token": secrets.token_hex(16),
    "pure_storage_realm": "demo-realm",
    "pure_storage_csi_target_namespace": "portworx",
    "pure_storage_csi_fulfillment_endpoint": "fulfillment-api.osac.svc:8000",
    "pure_storage_csi_fulfillment_issuer_url": "https://keycloak.example/realms/osac",
}

HUB_CREDENTIALS_KEY = json.dumps(
    ("Secret", "fulfillment-controller-credentials", "osac")
)
HUB_CA_BUNDLE_KEY = json.dumps(("ConfigMap", "ca-bundle", "osac"))

HUB_SEED = {
    HUB_CREDENTIALS_KEY: {
        "apiVersion": "v1",
        "kind": "Secret",
        "metadata": {
            "name": "fulfillment-controller-credentials",
            "namespace": "osac",
        },
        "data": {"client-id": "aGVsbG8=", "client-secret": "c2VjcmV0"},
    },
    HUB_CA_BUNDLE_KEY: {
        "apiVersion": "v1",
        "kind": "ConfigMap",
        "metadata": {"name": "ca-bundle", "namespace": "osac"},
        "data": {"bundle.pem": "LS0tLS1CRUdJTiBDRVJUSUZJQ0FURS0tLS0tCg=="},
    },
}


def seeded_storageclasses(tiers: list[dict]) -> dict:
    """State seed with the meta-driver CSIDriver registered."""
    return {
        json.dumps(("CSIDriver", "csi.osac.openshift.io", None)): {
            "apiVersion": "storage.k8s.io/v1",
            "kind": "CSIDriver",
            "metadata": {"name": "csi.osac.openshift.io"},
        },
        **{
            json.dumps(("StorageClass", sc["metadata"]["name"], None)): sc
            for sc in tiers
        },
    }


def test_install_playbook_requires_target_kubeconfig(tmp_path: Path) -> None:
    vars = {k: v for k, v in INSTALL_VARS.items() if k != "remote_cluster_kubeconfig"}
    result, calls = run_playbook(tmp_path, "playbook_osac_install_pure_csi_driver.yml", vars)
    assert result.returncode != 0
    assert "Set remote_cluster_kubeconfig" in result.stdout
    assert calls == []


def test_install_playbook_fails_fast_on_missing_flashblade_inputs(tmp_path: Path) -> None:
    """Input validation runs before the first cluster access."""
    for missing in (
        "pure_storage_flashblade_mgmt_endpoint",
        "pure_storage_flashblade_nfs_endpoint",
        "pure_storage_flashblade_api_token",
        "pure_storage_realm",
        "pure_storage_csi_target_namespace",
    ):
        vars = {k: v for k, v in INSTALL_VARS.items() if k != missing}
        result, calls = run_playbook(
            tmp_path, "playbook_osac_install_pure_csi_driver.yml", vars
        )
        assert result.returncode != 0, result.stdout + result.stderr
        assert missing in result.stdout
        assert calls == []


def test_install_playbook_fails_fast_on_missing_fulfillment_wiring(tmp_path: Path) -> None:
    """The fulfillment endpoint and issuer URL are required together."""
    for missing in (
        "pure_storage_csi_fulfillment_endpoint",
        "pure_storage_csi_fulfillment_issuer_url",
    ):
        vars = {k: v for k, v in INSTALL_VARS.items() if k != missing}
        result, calls = run_playbook(
            tmp_path, "playbook_osac_install_pure_csi_driver.yml", vars
        )
        assert result.returncode != 0, result.stdout + result.stderr
        assert "pure_storage_csi_fulfillment" in result.stdout
        assert calls == []


def test_install_playbook_fails_fast_without_chart_version(tmp_path: Path) -> None:
    result, calls = run_playbook(
        tmp_path,
        "playbook_osac_install_pure_csi_driver.yml",
        INSTALL_VARS,
        env_overrides={"OSAC_CSI_DRIVER_CHART_VERSION": None},
    )
    assert result.returncode != 0, result.stdout + result.stderr
    assert "csi-driver chart version" in result.stdout
    assert calls == []


def test_install_playbook_happy_path(tmp_path: Path) -> None:
    """The install wires credentials and Helm values for the meta-driver."""
    result, calls = run_playbook(
        tmp_path,
        "playbook_osac_install_pure_csi_driver.yml",
        INSTALL_VARS,
        state_seed=HUB_SEED,
    )
    assert result.returncode == 0, result.stdout + result.stderr

    assert all(
        call["kubeconfig"] in ("/fixture/workload.kubeconfig", None) for call in calls
    )

    # Hub-side reads never inherit the target kubeconfig (the target-side
    # CA-bundle availability check does use it, hence the filter).
    hub_reads = [
        call
        for call in calls
        if call["module"] == "k8s_info" and call["kubeconfig"] is None
    ]
    assert {call["name"] for call in hub_reads} == {
        "fulfillment-controller-credentials",
        "ca-bundle",
    }

    definitions = applied_definitions(calls)
    namespaces = sorted(d["metadata"]["name"] for d in definitions if d.get("kind") == "Namespace")
    assert namespaces == ["portworx"]
    namespace = namespaces and definitions[0]
    assert namespace["metadata"]["labels"] == {
        "app.kubernetes.io/managed-by": "osac-aap",
        "osac.openshift.io/tenant": "csp-managed",
        "pod-security.kubernetes.io/enforce": "privileged",
        "pod-security.kubernetes.io/warn": "privileged",
    }

    secret_defs = [d for d in definitions if d.get("kind") == "Secret"]
    assert [s["metadata"]["name"] for s in secret_defs] == [
        "px-pure-secret",
        "fulfillment-controller-credentials",
    ]
    pure_json = json.loads(
        next(s for s in secret_defs if s["metadata"]["name"] == "px-pure-secret")["stringData"]["pure.json"]
    )
    assert pure_json["FlashBlades"] == [{
        "MgmtEndPoint": "flashblade-mgmt.example.com",
        "NFSEndPoint": "flashblade-nfs.example.com",
        "APIToken": INSTALL_VARS["pure_storage_flashblade_api_token"],
        "Realm": "demo-realm",
    }]
    copied_credentials = next(
        s for s in secret_defs if s["metadata"]["name"] == "fulfillment-controller-credentials"
    )
    assert copied_credentials["metadata"]["namespace"] == "portworx"
    assert copied_credentials["data"] == {"client-id": "aGVsbG8=", "client-secret": "c2VjcmV0"}

    config_maps = [d for d in definitions if d.get("kind") == "ConfigMap"]
    assert [c["metadata"]["name"] for c in config_maps] == ["ca-bundle"]
    assert config_maps[0]["metadata"]["namespace"] == "portworx"
    assert config_maps[0]["data"]["bundle.pem"] == HUB_SEED[HUB_CA_BUNDLE_KEY]["data"]["bundle.pem"]

    # px-pure-secret exists before the Helm install.
    assert index_of_applied(calls, "Secret", "px-pure-secret") < next(
        i for i, call in enumerate(calls) if call["module"] == "helm"
    )

    helm_calls = [call for call in calls if call["module"] == "helm"]
    assert len(helm_calls) == 1
    helm = helm_calls[0]
    assert helm["name"] == "csi-driver"
    assert helm["release_namespace"] == "portworx"
    assert helm["chart_ref"] == "oci://ghcr.io/osac-project/charts/csi-driver"
    assert helm["chart_version"] == "1.2.3"
    # reset_values must be explicitly false: the module default (true) would
    # silently discard reuse_values, mirroring the main csi_driver_install
    # role's helm call.
    assert helm["reuse_values"] is True
    assert helm["reset_values"] is False
    values = helm["release_values"]
    assert values["driverName"] == "csi.osac.openshift.io"
    assert values["namespace"] == "portworx"
    assert values["controller"]["vendorControllers"] == "lvms=none,pure=none"
    assert values["controller"]["fulfillment"] == {
        "endpoint": "fulfillment-api.osac.svc:8000",
        "issuerUrl": "https://keycloak.example/realms/osac",
        "credentials": {
            "secretName": "fulfillment-controller-credentials",
            "clientIdKey": "client-id",
            "clientSecretKey": "client-secret",
        },
        "allowStub": False,
        "tls": {
            "useCABundle": True,
            "caBundle": {"configMap": "ca-bundle", "key": "bundle.pem"},
        },
    }
    assert values["node"]["vendorSockets"] == (
        "pure=/var/lib/kubelet/plugins/csi.pure.purestorage.com/csi.sock"
    )
    assert values["vendors"]["pure"] == {
        "enabled": True,
        "image": {
            "repository": "docker.io/portworx/px-pure-csi-driver",
            "tag": "26.3.0",
        },
        "config": {"credentialsSecret": "px-pure-secret", "clusterUuid": ""},
        "node": {
            "socketPath": "/var/lib/kubelet/plugins/csi.pure.purestorage.com",
            "sanType": "ISCSI",
            "clusterName": "",
        },
    }

    # The install waits for the meta-driver's CSIDriver and the pods.
    assert any(
        call["module"] == "k8s_info"
        and call.get("kind") == "CSIDriver"
        and call.get("name") == "csi.osac.openshift.io"
        for call in calls
    )
    assert any(
        call["module"] == "k8s_info"
        and call.get("kind") == "DaemonSet"
        and call.get("name") == "csi-driver-pure-node"
        for call in calls
    )
    assert any(
        call["module"] == "k8s_info"
        and call.get("kind") == "Deployment"
        and call.get("name") == "csi-driver-controller"
        for call in calls
    )


def test_install_playbook_merges_prior_vendor_sockets(tmp_path: Path) -> None:
    """A release already serving another vendor keeps its socket."""
    release_key = json.dumps(("HelmRelease", "csi-driver", "portworx"))
    seed = {
        **HUB_SEED,
        release_key: {
            "values": {
                "node": {
                    "vendorSockets": (
                        "vast=/var/lib/kubelet/plugins/csi.vast.vastdata.com/csi.sock"
                    )
                }
            }
        },
    }
    result, calls = run_playbook(
        tmp_path, "playbook_osac_install_pure_csi_driver.yml", INSTALL_VARS, state_seed=seed
    )
    assert result.returncode == 0, result.stdout + result.stderr
    helm = next(call for call in calls if call["module"] == "helm")
    assert helm["release_values"]["node"]["vendorSockets"] == (
        "pure=/var/lib/kubelet/plugins/csi.pure.purestorage.com/csi.sock,"
        "vast=/var/lib/kubelet/plugins/csi.vast.vastdata.com/csi.sock"
    )


def test_install_playbook_merges_prior_controller_routes(tmp_path: Path) -> None:
    """A release already serving other vendors keeps their controller routes."""
    release_key = json.dumps(("HelmRelease", "csi-driver", "portworx"))
    seed = {
        **HUB_SEED,
        release_key: {
            "values": {
                "controller": {
                    "vendorControllers": (
                        "netapp=trident-csi-controller.osac-csi-backends.svc:50051,"
                        "vast=vast-csi-controller.osac-csi-backends.svc:50051"
                    )
                }
            }
        },
    }
    result, calls = run_playbook(
        tmp_path, "playbook_osac_install_pure_csi_driver.yml", INSTALL_VARS, state_seed=seed
    )
    assert result.returncode == 0, result.stdout + result.stderr
    helm = next(call for call in calls if call["module"] == "helm")
    # This install's routes win per provider; other providers' deployed
    # routes are preserved verbatim.
    assert helm["release_values"]["controller"]["vendorControllers"] == (
        "lvms=none,"
        "netapp=trident-csi-controller.osac-csi-backends.svc:50051,"
        "pure=none,"
        "vast=vast-csi-controller.osac-csi-backends.svc:50051"
    )


def test_install_playbook_overrides_prior_pure_route(tmp_path: Path) -> None:
    """A stale deployed pure route is replaced by this install's route."""
    release_key = json.dumps(("HelmRelease", "csi-driver", "portworx"))
    seed = {
        **HUB_SEED,
        release_key: {
            "values": {
                "controller": {
                    "vendorControllers": "pure=stale-controller.osac-csi-backends.svc:50051"
                }
            }
        },
    }
    result, calls = run_playbook(
        tmp_path, "playbook_osac_install_pure_csi_driver.yml", INSTALL_VARS, state_seed=seed
    )
    assert result.returncode == 0, result.stdout + result.stderr
    helm = next(call for call in calls if call["module"] == "helm")
    assert helm["release_values"]["controller"]["vendorControllers"] == (
        "lvms=none,pure=none"
    )


def test_install_playbook_without_ca_bundle_skips_tls_values(tmp_path: Path) -> None:
    seed = {HUB_CREDENTIALS_KEY: HUB_SEED[HUB_CREDENTIALS_KEY]}
    result, calls = run_playbook(
        tmp_path, "playbook_osac_install_pure_csi_driver.yml", INSTALL_VARS, state_seed=seed
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert "found neither in the driver namespace" in result.stdout
    helm = next(call for call in calls if call["module"] == "helm")
    assert "tls" not in helm["release_values"]["controller"]["fulfillment"]


def test_install_playbook_reuses_propagated_ca_bundle(tmp_path: Path) -> None:
    """Single-cluster: trust-manager's bundle in the driver namespace is reused."""
    target_ca_key = json.dumps(("ConfigMap", "ca-bundle", "portworx"))
    seed = {
        HUB_CREDENTIALS_KEY: HUB_SEED[HUB_CREDENTIALS_KEY],
        target_ca_key: {
            "apiVersion": "v1",
            "kind": "ConfigMap",
            "metadata": {"name": "ca-bundle", "namespace": "portworx"},
            "data": {"bundle.pem": "LS0tLS1CRUdJTiBDRVJUSUZJQ0FURS0tLS0tCg=="},
        },
    }
    result, calls = run_playbook(
        tmp_path, "playbook_osac_install_pure_csi_driver.yml", INSTALL_VARS, state_seed=seed
    )
    assert result.returncode == 0, result.stdout + result.stderr
    # The platform-managed ConfigMap is never re-applied and the hub-side
    # CA-bundle read is skipped entirely.
    assert not any(d.get("kind") == "ConfigMap" for d in applied_definitions(calls))
    assert not any(
        call["module"] == "k8s_info"
        and call.get("name") == "ca-bundle"
        and call["kubeconfig"] is None
        for call in calls
    )
    # The pre-existing bundle still enables TLS verification.
    helm = next(call for call in calls if call["module"] == "helm")
    assert helm["release_values"]["controller"]["fulfillment"]["tls"] == {
        "useCABundle": True,
        "caBundle": {"configMap": "ca-bundle", "key": "bundle.pem"},
    }


def test_install_playbook_fails_when_hub_credentials_missing(tmp_path: Path) -> None:
    result, calls = run_playbook(
        tmp_path, "playbook_osac_install_pure_csi_driver.yml", INSTALL_VARS
    )
    assert result.returncode != 0
    assert "was not found on the hub" in result.stdout
    # The failure happens after px-pure-secret but before the Helm install.
    assert not any(call["module"] == "helm" for call in calls)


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
        INSTALL_VARS,
        state_seed=seeded_secret,
    )
    assert result.returncode != 0
    assert "was not created by this playbook" in result.stdout
    # The ownership preflight runs before the first mutation: a rejected run
    # must not have created namespaces or the Helm release.
    assert applied_definitions(calls) == []
    assert not any(call["module"] == "helm" for call in calls)


STORAGECLASS_VARS = {
    "remote_cluster_kubeconfig": "/fixture/workload.kubeconfig",
    "pure_storage_csp_storage_tiers": [{"name": "gold"}, {"name": "silver"}],
}


def test_storageclasses_playbook_requires_registered_driver(tmp_path: Path) -> None:
    result, calls = run_playbook(
        tmp_path,
        "playbook_osac_create_pure_csp_storageclasses.yml",
        STORAGECLASS_VARS,
    )
    assert result.returncode != 0
    assert "csi.osac.openshift.io" in result.stdout
    assert "playbook_osac_install_pure_csi_driver.yml" in result.stdout
    assert applied_definitions(calls) == []


def test_storageclasses_playbook_creates_csp_owned_classes(tmp_path: Path) -> None:
    result, calls = run_playbook(
        tmp_path,
        "playbook_osac_create_pure_csp_storageclasses.yml",
        STORAGECLASS_VARS,
        state_seed=seeded_storageclasses([]),
    )
    assert result.returncode == 0, result.stdout + result.stderr
    definitions = applied_definitions(calls)
    classes = sorted(definitions, key=lambda d: d["metadata"]["name"])
    assert [sc["metadata"]["name"] for sc in classes] == [
        "pure-nfs-csp-managed-gold",
        "pure-nfs-csp-managed-silver",
    ]
    for sc in classes:
        tier = "gold" if sc["metadata"]["name"].endswith("gold") else "silver"
        assert sc["metadata"]["labels"] == {
            "osac.openshift.io/tenant": "csp-managed",
            "osac.openshift.io/storage-tier": tier,
        }
        assert sc["provisioner"] == "csi.osac.openshift.io"
        assert sc["parameters"] == {"osac.tier": tier, "tenant": "csp-managed"}
        assert sc["mountOptions"] == ["nfsvers=4.1"]
        assert sc["reclaimPolicy"] == "Delete"
        assert sc["volumeBindingMode"] == "WaitForFirstConsumer"


def test_storageclasses_playbook_refuses_foreign_class(tmp_path: Path) -> None:
    foreign = {
        "apiVersion": "storage.k8s.io/v1",
        "kind": "StorageClass",
        "metadata": {"name": "pure-nfs-csp-managed-gold"},
        "provisioner": "pxd.portworx.com",
    }
    result, calls = run_playbook(
        tmp_path,
        "playbook_osac_create_pure_csp_storageclasses.yml",
        STORAGECLASS_VARS,
        state_seed=seeded_storageclasses([foreign]),
    )
    assert result.returncode != 0
    assert "pure-nfs-csp-managed-gold" in result.stdout
    assert "csp-managed label" in result.stdout
    assert applied_definitions(calls) == []


def test_storageclasses_playbook_parses_json_tier_string(tmp_path: Path) -> None:
    vars = {
        **STORAGECLASS_VARS,
        "pure_storage_csp_storage_tiers": json.dumps(
            [{"name": "gold", "mount_options": ["nfsvers=4.1", "tcp"]}]
        ),
    }
    result, calls = run_playbook(
        tmp_path,
        "playbook_osac_create_pure_csp_storageclasses.yml",
        vars,
        state_seed=seeded_storageclasses([]),
    )
    assert result.returncode == 0, result.stdout + result.stderr
    [sc] = applied_definitions(calls)
    assert sc["metadata"]["name"] == "pure-nfs-csp-managed-gold"
    assert sc["parameters"] == {"osac.tier": "gold", "tenant": "csp-managed"}
    assert sc["mountOptions"] == ["nfsvers=4.1", "tcp"]


def test_storageclasses_playbook_rejects_tier_parameters(tmp_path: Path) -> None:
    """Arbitrary class parameters are inert on the meta-driver path."""
    vars = {
        **STORAGECLASS_VARS,
        "pure_storage_csp_storage_tiers": [
            {"name": "gold", "parameters": {"pure_nfs_policy": "tenant-gold"}},
        ],
    }
    result, calls = run_playbook(
        tmp_path,
        "playbook_osac_create_pure_csp_storageclasses.yml",
        vars,
        state_seed=seeded_storageclasses([]),
    )
    assert result.returncode != 0
    assert "not supported on the meta-driver classes" in result.stdout
    assert "gold" in result.stdout
    assert applied_definitions(calls) == []


def test_storageclasses_playbook_rejects_duplicate_effective_names(tmp_path: Path) -> None:
    vars = {
        **STORAGECLASS_VARS,
        "pure_storage_csp_storage_tiers": [
            {"name": "gold"},
            {"name": "silver", "storageclass_name": "pure-nfs-csp-managed-gold"},
        ],
    }
    result, calls = run_playbook(
        tmp_path,
        "playbook_osac_create_pure_csp_storageclasses.yml",
        vars,
        state_seed=seeded_storageclasses([]),
    )
    assert result.returncode != 0
    assert "duplicate StorageClass names" in result.stdout
    assert applied_definitions(calls) == []


def test_install_playbook_accepts_kubeconfig_content(tmp_path: Path) -> None:
    kubeconfig = tmp_path / "delivered.kubeconfig"
    kubeconfig.write_text("apiVersion: v1\nkind: Config\n")
    vars = {
        **INSTALL_VARS,
        "remote_cluster_kubeconfig": kubeconfig.read_text(),
    }
    result, calls = run_playbook(
        tmp_path, "playbook_osac_install_pure_csi_driver.yml", vars, state_seed=HUB_SEED
    )
    assert result.returncode == 0, result.stdout + result.stderr
    kubeconfig_arg = next(call["kubeconfig"] for call in calls)
    assert kubeconfig_arg.endswith(".kubeconfig")
    assert Path(kubeconfig_arg).read_text() == kubeconfig.read_text()


def test_install_playbook_falls_back_to_worker_mounted_kubeconfig(tmp_path: Path) -> None:
    mounted = tmp_path / "mounted.kubeconfig"
    mounted.write_text("apiVersion: v1\nkind: Config\n")
    vars = {k: v for k, v in INSTALL_VARS.items() if k != "remote_cluster_kubeconfig"}
    result, calls = run_playbook(
        tmp_path,
        "playbook_osac_install_pure_csi_driver.yml",
        vars,
        state_seed=HUB_SEED,
        env_overrides={"OSAC_REMOTE_CLUSTER_KUBECONFIG": str(mounted)},
    )
    assert result.returncode == 0, result.stdout + result.stderr
    # Every target-cluster call uses the worker-mounted kubeconfig; only the
    # hub-side reads use the ambient context (kubeconfig None).
    assert {call["kubeconfig"] for call in calls} == {str(mounted), None}
    assert all(
        call["kubeconfig"] is None
        for call in calls
        if call["module"] == "k8s_info" and call["kubeconfig"] is None
    )
