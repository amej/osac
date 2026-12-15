# NTP Configuration — clock.corp.redhat.com

This document explains how to configure NTP for OSAC clusters that must sync to the corporate NTP server `clock.corp.redhat.com` (instead of the default `pool 2.rhel.pool.ntp.org`, which is blocked on test-infra subnets).

## When to use

- **Symptoms:** `chronyc tracking` shows `Stratum 0`, `Leap Not synchronised`, `System clock synchronized: no`; `chronyc sources -v` shows `^? Stratum 0 Reach 0` for all pool sources; `NodeClockNotSynchronising` alert firing; JWT `Token issued in future` / `API 401` after a few minutes (see `docs/guides/installation/external-services-support-guide.md` §2.3, §7.1.gotcha).
- **Corp network:** `getent hosts clock.corp.redhat.com` resolves to `10.2.32.37/.38`, `10.11.160.238` and `ping` succeeds, but the default pool never replies (firewall 123/udp to internet blocked).
- **Impact:** TLS cert validation, metering/billing timestamps, AAP job ordering, log correlation, and MCO own drift detection all assume <30 s skew.

## Decision tree

| Cluster type | Where NTP is set | How |
|---|---|---|
| **HyperShift (caas-target, caashub-managed SNO)** | Management cluster (`caashub`) `HostedCluster.spec.config` or `NodePool.spec.config` | `ConfigMap` → `MachineConfig` that writes `/etc/chrony.conf` (see sample `osac-installer/extra-manifests/99-master-chrony-clock-corp.yaml`) |
| **Assisted-installer SNO / bare-metal** | `install-config.yaml` (Day-1) | `additionalNTPSources: [clock.corp.redhat.com]` |
| **Already-provisioned standalone** | `oc apply -f MachineConfig` directly | Same MachineConfig YAML, `role: master` (SNO) or `worker` (multi-node) |

For `caas-target` (`52-54-00-bb-cc-25.test-infra-cluster-caashub.redhat.com`), use the **HyperShift path** (`KUBECONFIG=/home/asathe/.kube/caashub.kubeconfig`, `hostedcluster order-j2jvg` in `osac-order-j2jvg`).

## Sample MachineConfig

`osac-installer/extra-manifests/99-master-chrony-clock-corp.yaml` (Ignition 3.2.0, `role: master` for SNO):

```yaml
apiVersion: machineconfiguration.openshift.io/v1
kind: MachineConfig
metadata:
  labels: {machineconfiguration.openshift.io/role: master}
  name: 99-master-chrony-clock-corp
spec:
  config:
    ignition: {version: 3.2.0}
    storage:
      files:
      - path: /etc/chrony.conf
        mode: 0644
        overwrite: true
        contents:
          source: data:text/plain;charset=utf-8;base64,c2VydmVyIGNsb2NrLmNvcnAucmVkaGF0LmNvbSBpYnVyc3QKZHJpZnRmaWxlIC92YXIvbGliL2Nocm9ueS9kcmlmdAptYWtlc3RlcCAxLjAgMwpydGNzeW5jCmtleWZpbGUgL2V0Yy9jaHJvbnkua2V5cwpsZWFwc2VjdHogcmlnaHQvVVRDCm50c2R1bXBkaXIgL3Zhci9saWIvY2hyb255CmxvZ2RpciAvdmFyL2xvZy9jaHJvbnkK
    systemd:
      units:
      - name: chronyd.service
        enabled: true
```

Decoded `chrony.conf`:

```
server clock.corp.redhat.com iburst
driftfile /var/lib/chrony/drift
makestep 1.0 3
rtcsync
keyfile /etc/chrony.keys
leapsectz right/UTC
ntsdumpdir /var/lib/chrony
logdir /var/log/chrony
```

For `worker` pools duplicate with `role: worker` and `name: 99-worker-chrony-clock-corp`.

## Apply (HyperShift)

```bash
export MGMT_KUBECONFIG=/home/asathe/.kube/caashub.kubeconfig
export HOSTED_NS=osac-order-j2jvg
export HOSTED_NAME=order-j2jvg

# 1. Create ConfigMap wrapping the MachineConfig
oc --kubeconfig $MGMT_KUBECONFIG create configmap 99-master-chrony-clock-corp \
  --from-file=config=osac-installer/extra-manifests/99-master-chrony-clock-corp.yaml \
  -n $HOSTED_NS --dry-run=client -o yaml | oc --kubeconfig $MGMT_KUBECONFIG apply -f -

# 2. Reference from HostedCluster (or NodePool)
oc --kubeconfig $MGMT_KUBECONFIG patch hostedcluster $HOSTED_NAME -n $HOSTED_NS --type merge \
  -p '{"spec":{"config":[{"name":"99-master-chrony-clock-corp"}]}}'

# Monitor rollout (SNO reboots once, ~2-3 min)
oc --kubeconfig $MGMT_KUBECONFIG get hostedcluster $HOSTED_NAME -n $HOSTED_NS -o jsonpath='{.status.conditions}' | jq
oc --kubeconfig /home/asathe/.kube/caas-target.kubeconfig get nodes -w
```

## Diagnose

```bash
export KUBECONFIG=/home/asathe/.kube/caas-target.kubeconfig
oc get nodes -o wide; oc get clusterversion; oc get co

NODE=52-54-00-bb-cc-25.test-infra-cluster-caashub.redhat.com
oc debug node/$NODE -- chroot /host bash -c 'cat /etc/chrony.conf; echo "---"; chronyc tracking; echo "---"; chronyc sources -v; echo "---"; timedatectl; echo "---"; getent hosts clock.corp.redhat.com; ss -lunp | grep :123'

# Expected healthy output:
# chronyc tracking: Leap status : Normal, Stratum 3-4, System clock offset <50ms
# chronyc sources -v: ^* clock.corp.redhat.com  Reach 377
# timedatectl: System clock synchronized: yes
# grep clock.corp /etc/chrony.conf → server clock.corp.redhat.com iburst

# Firewall / DNS:
ping -c2 clock.corp.redhat.com
timeout 2 bash -c 'echo > /dev/udp/clock.corp.redhat.com/123 && echo udp-open'

# Logs:
oc debug node/$NODE -- chroot /host journalctl -u chronyd --since "30 min ago" --no-pager | tail -n 30
oc get events -A --sort-by=.lastTimestamp | grep -iE "clock|ntp|chrony" | tail -n 20
```

## Immediate (ephemeral) fix — no reboot

```bash
export KUBECONFIG=/home/asathe/.kube/caas-target.kubeconfig
NODE=52-54-00-bb-cc-25.test-infra-cluster-caashub.redhat.com
oc debug node/$NODE -- chroot /host bash -c '
cat > /etc/chrony.conf <<EOF
server clock.corp.redhat.com iburst
driftfile /var/lib/chrony/drift
makestep 1.0 3
rtcsync
keyfile /etc/chrony.keys
leapsectz right/UTC
ntsdumpdir /var/lib/chrony
logdir /var/log/chrony
EOF
systemctl restart chronyd; sleep 2; chronyc tracking; chronyc sources -v'
```

Reverts on next MCO rollout/reboot; use MachineConfig for persistence.

## Verify gates (exit criteria)

1. `chronyc tracking` → `Leap Normal`, `Stratum 3-4`, `Root delay <50ms`, `offset <50ms`.
2. `chronyc sources -v` → `^* clock.corp.redhat.com` `Reach 377`, no `^? ... Reach 0` for pool only.
3. `timedatectl` → `synchronized: yes`.
4. `oc get co` all `Available=True`, `oc get nodes` `Ready`, `journalctl -u chronyd` quiet (no `Source X replaced` churn).
5. `oc get prometheusrule` / `NodeClockNotSynchronising` alert clears (was firing 2026-12-14 on this SNO class).

## References

- Live evidence 2026-12-15 05:21 UTC: `chrony.conf` (pool only), `tracking` (Not synchronised), `sources` (Reach 0), `ping` 9.6 ms to `10.2.32.37`, `udp-open`, `platform-chrony.conf` drop-in.
- `docs/guides/installation/external-services-support-guide.md` §2.3 (§162, §405 `chronyc -a makestep`, §1492 `401 → check NTP`).
- Samples: `docs/networking/setup-bpg-vrf-lite/README.md:518-530`, `docs/storage/providers/netapp.md:234-272` (MachineConfig pattern).
- Follow-up: wire `ClusterOrderSpec.ntpServers` → `HostedCluster.Spec.Configuration.AdditionalNTPSources` + Helm knob + preflight `chronyc` gate to prevent drift regression.
