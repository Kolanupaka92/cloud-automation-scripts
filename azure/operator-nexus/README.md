# Operator Nexus

Bare metal automation for [Azure Operator Nexus](https://learn.microsoft.com/en-us/azure/operator-nexus/overview):
fleet health, disk and network audits, and the quarterly maintenance window.

Everything goes through the Network Cloud resource provider
(`Microsoft.NetworkCloud`) rather than the classic compute provider. There is no
SSH path into a rack in any of this; on-machine inspection uses
`begin_run_read_commands`, which the platform restricts to an allow list of
read-only commands.

## Setup

```bash
pip install -r ../../requirements.txt
ansible-galaxy collection install kubernetes.core azure.azcollection

az login
export AZURE_SUBSCRIPTION_ID=<subscription>
export NEXUS_RESOURCE_GROUP=<rg holding the BMMs>
export K8S_AUTH_KUBECONFIG=<nexus kubernetes kubeconfig>
```

Reader on the cluster resource group covers the read scripts. The maintenance
driver additionally needs the Network Cloud power and cordon actions. Worth
putting those in a narrow custom role rather than handing out Contributor.

## Quarterly window

```bash
# days before: is the rack in a state to be worked on at all?
./python/nexus_bmm_health.py --rack rack-03 --maintenance-readiness
./python/nexus_disk_network_audit.py --rack rack-03 --min-severity WARN

# rehearse. changes nothing.
ansible-playbook ansible/nexus_quarterly_maintenance.yml \
    -e rack=rack-03 -e change_id=CHG0041827 --check

# window opens
ansible-playbook ansible/nexus_quarterly_maintenance.yml \
    -e rack=rack-03 -e change_id=CHG0041827 -e phase=shutdown

# ... hardware team does the physical work ...

ansible-playbook ansible/nexus_quarterly_maintenance.yml \
    -e rack=rack-03 -e change_id=CHG0041827 -e phase=restore
```

The playbook runs five stages:

1. **Pre-flight.** Fleet health, disk/network audit, Kubernetes health, and a
   GO/NO-GO. A NO-GO stops before anything is touched.
2. **Snapshot.** Written to `reports/<change>-<rack>-pre.json`. This is the bit
   that stops pre-existing hardware findings getting blamed on the maintenance.
3. **Shutdown.** Cordon (evacuating tenant workloads), then power off, one
   machine at a time. Rack headroom is checked before each cordon and again
   before each power-off, because the fleet can change during a long window. A
   machine blocked after its cordon is uncordoned again.
4. **Restore.** Power on, wait Ready, uncordon, verify. Every transition is
   polled, never assumed.
5. **Post-flight.** Re-run the checks and diff against the snapshot.

Splitting shutdown and restore means the machines can stay down as long as the
physical work needs.

### If it gets interrupted

State is journalled to `state/<change_id>.json` after each step. Re-running skips
what already completed:

```bash
./python/nexus_bmm_maintenance.py --resume state/CHG0041827.json --rack rack-03
```

### Constraints worth knowing

One machine at a time, never a whole rack. Graceful shutdown by default;
`--skip-shutdown` is there for a hung machine and is a deliberate choice. The
driver refuses to run without `--rack` or `--machine`. `begin_replace` and
reimaging are out of scope on purpose, since neither belongs in an unattended
loop.

## Day to day

```bash
./python/nexus_bmm_health.py                                 # per-rack summary
./python/nexus_bmm_health.py --unhealthy-only --format json  # for a ticket
./python/nexus_disk_network_audit.py --machine bmm-r03-s04 --control-plane-only
ansible-playbook ansible/nexus_k8s_cluster_health.yml
```

That last one exists because a NotReady node and an unhealthy BMM are usually
the same incident seen from two layers. It joins them and says which layer to
work on:

| Node | BMM | What it means |
| --- | --- | --- |
| NotReady | powered off | expected, machine is down for maintenance |
| NotReady | unhealthy | hardware first, the node will follow |
| NotReady | healthy | kubelet, CNI or the node itself |

## Certificates, credentials and patching

Nexus owns the certificates and credentials on its machines. Operators cannot
replace a BMM or iDRAC certificate; what they can do is see whether the
platform is keeping up, and rotate the credentials a cluster lists as managed.

```bash
# expiring CAs, stalled rotation (and why), iDRAC certificate
./python/nexus_cert_check.py --rack rack-03 --bmc-tls

# any TLS endpoint, verified against a machine's platform CA
./python/nexus_cert_check.py --skip-machines --endpoint 10.1.2.3:6443 \
    --verify-with-bmm-ca bmm-r01-s01

# rotate a managed credential early
./python/nexus_credential_rotate.py --cluster nc-dfw --cluster-resource-group rg-nc
./python/nexus_credential_rotate.py --cluster nc-dfw --cluster-resource-group rg-nc \
    --credential <name> --change CHG0041827
```

Rotation pauses while a machine is unhealthy, cordoned or not provisioned, so a
long maintenance window shows up as overdue rotations. Never change a managed
credential by hand: the next rotation fails against it.

Machines are patched by a cluster runtime upgrade: control plane, then
management, then compute one rack at a time.

```bash
./python/nexus_runtime_upgrade.py --cluster nc-dfw --cluster-resource-group rg-nc
./python/nexus_runtime_upgrade.py --cluster nc-dfw --cluster-resource-group rg-nc \
    --action start --target 4.1.2 --change CHG0041827 --watch
./python/nexus_runtime_upgrade.py --cluster nc-dfw --cluster-resource-group rg-nc \
    --action status --target 4.1.2
```

The preflight applies Microsoft's documented prerequisites. The platform runs
its own as well, and with the default `--safeguard-mode All` refuses an upgrade
that fails them. These scripts need azure-mgmt-networkcloud 3.x.

## Monitoring

Four Azure Monitor workbooks in `workbooks/`, one folder per template in the
same layout as the
[Application Insights Workbooks](https://github.com/microsoft/Application-Insights-Workbooks)
gallery:

| Workbook | Covers |
| --- | --- |
| `BMM Fleet Health` | Status tiles, rack GO/NO-GO against a healthy-machine floor, machines needing attention, power/cordon/detailed-status split, machines that lost power in the range. |
| `BMM Hardware` | Alerts fired on BMMs, hardware validation and replacement candidates, iDRAC and hwmon temperatures, per-PSU input watts, filesystem device errors and read-only remounts. |
| `BMM Network` | NIC link down and flaps, receive/transmit and CRC errors, degraded bonds and LACP mismatches, fabric port state, CRC/errors/discards, optics loss of signal, fabric device state. |
| `BMM Lifecycle` | Power and cordon state, machines being replaced or reimaged, `actionStates` history, Resource Graph state changes, and who ran each action. |

**Import.** Azure portal > Monitor > Workbooks > New > Advanced Editor (`</>`),
paste the contents of the `.workbook` file, Apply, then Save. Every workbook
starts with Subscription, Nexus cluster, Rack, Machines and Time range filters.

**Data each one needs.**

- Machine state, hardware inventory, lifecycle actions and alerts come from
  Azure Resource Graph. Reader on the subscriptions is enough.
- Sensors, power, NIC and fabric port telemetry are platform metrics on the
  `bareMetalMachines` and `networkDevices` resources. No diagnostic setting or
  workspace is needed.
- Only the Lifecycle **Audit** tab needs a Log Analytics workspace, receiving
  the subscription activity log (`AzureActivity`).
- The Hardware **Alerts** tab shows whatever alert rules exist. Its Hardware /
  Network category is read from the rule name and description, so name rules
  accordingly. Microsoft's sample BMM alert rules are in
  [AzureMonitorCommunity](https://github.com/microsoft/AzureMonitorCommunity/tree/master/Azure%20Services/Azure%20Operator%20Nexus).

**Not verified against a live cluster.** Metric names, dimensions and property
enums follow the Azure Monitor and Network Cloud REST references, but a few
things could not be confirmed and may need adjusting in the portal:

- `Mountpoint` as the dimension name on the filesystem metrics (one Microsoft
  page spells it `Mount Point`).
- `NodeNetworkStatus` with the Minimum aggregation; its documented default is
  Count.
- Whether Resource Graph change history records Nexus status fields such as
  `powerState` and `cordonStatus` (the **State changes** tab).
- Lifecycle action names other than `reimage`; the workbooks read whatever
  `actionStates` and the activity log contain rather than matching names.

`kql/bmm_health_signals.kql` holds the same Resource Graph queries standalone,
for Resource Graph Explorer, `az graph query`, or log-search alert rules.

## Exit codes

0 clean, 1 warnings or a failed step, 2 blocking (not ready, NO-GO, or nothing in
scope). Stable, so these can gate a pipeline stage or a change task.
