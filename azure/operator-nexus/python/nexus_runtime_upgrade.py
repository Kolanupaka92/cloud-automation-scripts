#!/usr/bin/env python3
# Author: Sai Kolanupaka
"""Runtime upgrade of a Nexus cluster, which is how bare metal machines get patched.

There is no per-machine patching on Nexus: a cluster runtime upgrade
re-provisions every BMM, control plane first, then management, then compute
one rack at a time. This wraps that with the checks Microsoft documents and
keeps watching while it runs.

    preflight   (default) is the cluster ready, and is the target version valid
    start       preflight, then update-version. Needs --target and --change
    status      progress: cluster state, current step, BMMs per version
    continue    resume a PauseAfterRack upgrade once the next rack is healthy

    ./nexus_runtime_upgrade.py --cluster nc-dfw --cluster-resource-group rg-nc
    ./nexus_runtime_upgrade.py --cluster nc-dfw --cluster-resource-group rg-nc \\
        --action start --target 4.1.2 --change CHG0041827

Preflight follows Microsoft's published prerequisites:
    cluster detailedStatus Running, cluster and cluster manager Connected,
    target listed in availableUpgradeVersions and newer than the current one,
    no cluster action already in progress,
    control plane: every machine healthy (one powered-off spare allowed),
    management: over 50% healthy in the odd-numbered and in the even-numbered
      racks, and at least 75% overall,
    compute: each rack meets the cluster's update strategy threshold.
The platform runs its own checks too; with --safeguard-mode All (default) it
refuses an upgrade that fails them.

Exit 0 clean, 1 warnings, 2 blocking.
"""

from __future__ import annotations

import re
import time
from collections import Counter, defaultdict

from nexus_common import (
    LOG,
    base_parser,
    client,
    confirm,
    health_summary,
    list_machines,
    machine_name,
    prop,
    rack_name,
    render,
    setup_logging,
    text,
)

try:
    from azure.core.exceptions import HttpResponseError
    from azure.mgmt.networkcloud.models import (
        ClusterContinueUpdateVersionParameters,
        ClusterUpdateVersionParameters,
    )
except ImportError:  # pragma: no cover
    raise SystemExit("pip install -r requirements.txt")

COLUMNS = ("status", "check", "subject", "detail")
UPDATE_ACTION = "microsoft.networkcloud/clusters/updateversion"


def ok(check, subject, detail) -> dict:
    return {"status": "PASS", "check": check, "subject": subject, "detail": detail}


def warn(check, subject, detail) -> dict:
    return {"status": "WARN", "check": check, "subject": subject, "detail": detail}


def fail(check, subject, detail) -> dict:
    return {"status": "FAIL", "check": check, "subject": subject, "detail": detail}


def version_key(version: str) -> tuple:
    """3.10.0 sorts after 3.9.2; anything non-numeric sorts as text."""
    return tuple((0, int(p)) if p.isdigit() else (1, p)
                 for p in re.split(r"[.\-+]", str(version or "")))


def role_of(machine) -> str:
    """control, management or compute, from the machine's role labels.

    Nexus labels look like platform.afo-nc.microsoft.com/management-plane=true.
    """
    roles = " ".join(prop(machine, "machine_roles") or []).lower()
    if "control-plane" in roles:
        return "control"
    if "management-plane" in roles:
        return "management"
    if "compute" in roles:
        return "compute"
    return "unknown"


def rack_parity(rack: str) -> str:
    match = re.search(r"(\d+)$", rack)
    return "odd" if match and int(match.group(1)) % 2 else "even" if match else "all"


def cluster_machines(nc, args, cluster) -> list:
    """Every BMM that belongs to this cluster, whatever --rack or --machine say."""
    scope = type(args)(**{**vars(args), "rack": None, "machine": None, "cluster": None})
    cluster_id = (cluster.id or "").lower()
    return [m for m in list_machines(nc, scope)
            if text(prop(m, "cluster_id")).lower() == cluster_id]


def in_progress_actions(resource) -> list[str]:
    return [text(getattr(a, "action_type", "")) for a in (prop(resource, "action_states") or [])
            if text(getattr(a, "status", "")) == "InProgress"]


def check_cluster(cluster, target: str | None) -> list[dict]:
    rows = []
    status = text(prop(cluster, "detailed_status"))
    message = text(prop(cluster, "detailed_status_message"))
    rows.append((ok if status == "Running" else fail)(
        "cluster", "detailedStatus", f"{status}: {message}" if message else status))

    for field in ("cluster_connection_status", "cluster_manager_connection_status"):
        value = text(prop(cluster, field))
        rows.append((ok if value == "Connected" else fail)("cluster", field, value or "unknown"))

    busy = in_progress_actions(cluster)
    if busy:
        rows.append(fail("cluster", "actionStates", f"already in progress: {', '.join(busy)}"))

    current = text(prop(cluster, "cluster_version"))
    offered = {text(getattr(v, "target_cluster_version", "")): v
               for v in prop(cluster, "available_upgrade_versions") or []}
    listing = ", ".join(sorted(offered, key=version_key)) or "none"
    if target is None:
        rows.append(ok("version", current or "unknown", f"available: {listing}"))
        return rows

    choice = offered.get(target)
    if choice is None:
        rows.append(fail("version", target, f"not offered for this cluster (available: {listing})"))
    elif version_key(target) <= version_key(current):
        rows.append(fail("version", target, f"not newer than the current {current}"))
    else:
        rows.append(ok("version", f"{current} -> {target}",
                       f"expected {text(getattr(choice, 'expected_duration', '')) or '?'}, "
                       f"workload impact {text(getattr(choice, 'workload_impact', '')) or '?'}, "
                       f"supported until {text(getattr(choice, 'support_expiry_date', '')) or '?'}"))
        impact = text(getattr(choice, "impact_description", ""))
        if impact:
            rows.append(warn("version", target, impact))
    return rows


def check_machines(cluster, machines) -> list[dict]:
    rows = []
    by_role = defaultdict(list)
    for machine in machines:
        by_role[role_of(machine)].append(machine)

    unknown = by_role.pop("unknown", [])
    if unknown:
        rows.append(warn("machines", "roles",
                         f"{len(unknown)} machine(s) with unrecognised roles, not counted: "
                         + ", ".join(machine_name(m) for m in unknown[:5])))

    busy = [machine_name(m) for m in machines if in_progress_actions(m)]
    if busy:
        rows.append(fail("machines", "actionStates",
                         f"{len(busy)} machine(s) mid-action: {', '.join(busy[:5])}"))

    # Control plane: all healthy, except one spare that may be powered off.
    control = by_role.get("control", [])
    sick = [m for m in control if health_summary(m)]
    spare_ok = (len(sick) == 1 and text(prop(sick[0], "power_state")) == "Off")
    if not control:
        rows.append(fail("control-plane", "machines", "no control plane machines found"))
    elif not sick or spare_ok:
        rows.append(ok("control-plane", "machines",
                       f"{len(control) - len(sick)}/{len(control)} healthy"
                       + (f", {machine_name(sick[0])} off as the spare" if spare_ok else "")))
    else:
        rows.append(fail("control-plane", "machines",
                         "; ".join(f"{machine_name(m)}: {', '.join(health_summary(m))}"
                                   for m in sick[:5])))

    # Management: >50% in each of the odd and even rack groups, >=75% overall.
    management = by_role.get("management", [])
    if management:
        groups = defaultdict(list)
        for machine in management:
            groups[rack_parity(rack_name(machine))].append(machine)
        for group, members in sorted(groups.items()):
            healthy = sum(1 for m in members if not health_summary(m))
            rows.append((ok if healthy * 2 > len(members) else fail)(
                "management", f"{group} racks", f"{healthy}/{len(members)} healthy, needs over 50%"))
        healthy = sum(1 for m in management if not health_summary(m))
        rows.append((ok if healthy * 4 >= len(management) * 3 else fail)(
            "management", "all racks", f"{healthy}/{len(management)} healthy, needs 75%"))

    # Compute: every rack must meet the strategy's own threshold.
    strategy = prop(cluster, "update_strategy")
    kind = text(getattr(strategy, "threshold_type", None), "PercentSuccess")
    value = getattr(strategy, "threshold_value", None)
    value = 80 if value is None else value
    racks = defaultdict(list)
    for machine in by_role.get("compute", []):
        racks[rack_name(machine)].append(machine)
    for rack, members in sorted(racks.items()):
        healthy = sum(1 for m in members if not health_summary(m))
        if kind == "CountSuccess":
            passed, need = healthy >= value, f"{value} machine(s)"
        else:
            passed, need = healthy * 100 >= value * len(members), f"{value}%"
        rows.append((ok if passed else fail)(
            "compute", rack, f"{healthy}/{len(members)} healthy, threshold {need}"))
    return rows


def progress(cluster, machines, target: str | None) -> list[dict]:
    rows = [ok("cluster", text(prop(cluster, "detailed_status")),
               text(prop(cluster, "detailed_status_message")) or "-")]
    for action in prop(cluster, "action_states") or []:
        if text(getattr(action, "action_type", "")).lower() != UPDATE_ACTION:
            continue
        for step in getattr(action, "step_states", None) or []:
            status = text(getattr(step, "status", ""))
            row = fail if status == "Failed" else ok
            rows.append(row("step", text(getattr(step, "step_name", "")),
                            f"{status} {text(getattr(step, 'message', ''))}".strip()))

    versions = Counter(text(prop(m, "machine_cluster_version"), "unknown") for m in machines)
    for version, count in sorted(versions.items(), key=lambda kv: version_key(kv[0])):
        rows.append(ok("machines", version, f"{count} machine(s)"))
    if target:
        behind = defaultdict(int)
        for machine in machines:
            if text(prop(machine, "machine_cluster_version")) != target:
                behind[rack_name(machine)] += 1
        for rack, count in sorted(behind.items()):
            rows.append(warn("pending", rack, f"{count} machine(s) not yet on {target}"))
    return rows


def wait_for_update(nc, args, target: str) -> int:
    """Follow the upgrade until the cluster is Running again, paused or failed."""
    deadline = time.time() + args.watch_hours * 3600
    last = None
    while time.time() < deadline:
        cluster = nc.clusters.get(args.cluster_resource_group, args.cluster)
        status = text(prop(cluster, "detailed_status"))
        message = text(prop(cluster, "detailed_status_message"))
        if (status, message) != last:
            LOG.info("cluster %s: %s", status, message)
            last = (status, message)
        if status == "Running" and text(prop(cluster, "cluster_version")) == target:
            LOG.info("upgrade to %s complete", target)
            return 0
        if status in ("Failed", "Degraded"):
            return 2
        if status == "UpdatePaused" or "paused" in message.lower():
            LOG.warning("upgrade paused; fix the cause, then --action continue")
            return 1
        time.sleep(args.poll)
    LOG.warning("still upgrading after %sh; check with --action status", args.watch_hours)
    return 1


def main() -> int:
    parser = base_parser(__doc__.splitlines()[0])
    parser.add_argument("--cluster-resource-group", required=True,
                        help="resource group of the Nexus cluster resource itself")
    parser.add_argument("--action", choices=("preflight", "start", "status", "continue"),
                        default="preflight")
    parser.add_argument("--target", help="target cluster version (from availableUpgradeVersions)")
    parser.add_argument("--change", help="change record; required to start or continue")
    parser.add_argument("--safeguard-mode", choices=("All", "None"), default="All",
                        help="All: the platform refuses to upgrade if its own checks fail")
    parser.add_argument("--watch", action="store_true",
                        help="after start/continue, follow the upgrade until it settles")
    parser.add_argument("--watch-hours", type=float, default=12, help="how long --watch waits")
    parser.add_argument("--poll", type=int, default=300, help="seconds between --watch checks")
    parser.add_argument("--yes", action="store_true", help="skip the confirmation prompt")
    args = parser.parse_args()
    setup_logging(args.verbose)

    if not args.cluster:
        parser.error("--cluster is required")
    if args.action in ("start", "continue") and not args.change:
        parser.error(f"--action {args.action} needs --change CHG#######")
    if args.action == "start" and not args.target:
        parser.error("--action start needs --target <version>")
    if args.watch and not args.target:
        parser.error("--watch needs --target, to know when the upgrade is finished")

    nc = client(args.subscription)
    try:
        cluster = nc.clusters.get(args.cluster_resource_group, args.cluster)
    except HttpResponseError as exc:
        LOG.error("cannot read cluster %s: %s", args.cluster, exc.message or exc)
        return 2
    machines = cluster_machines(nc, args, cluster)

    if args.action == "status":
        rows = progress(cluster, machines, args.target)
        render(rows, COLUMNS, args.format)
        return 2 if any(r["status"] == "FAIL" for r in rows) else 0

    if args.action == "continue":
        status = text(prop(cluster, "detailed_status"))
        message = text(prop(cluster, "detailed_status_message"))
        if status != "UpdatePaused" and "paused" not in message.lower():
            LOG.error("cluster is %s (%s); there is no paused upgrade to continue", status, message)
            return 2
        rows = check_machines(cluster, machines)
    else:
        rows = check_cluster(cluster, args.target) + check_machines(cluster, machines)

    render(rows, COLUMNS, args.format)
    failures = [r for r in rows if r["status"] == "FAIL"]
    if args.action == "preflight":
        return 2 if failures else (1 if any(r["status"] == "WARN" for r in rows) else 0)

    if failures:
        LOG.error("%d blocking check(s); not %s the upgrade", len(failures),
                  "starting" if args.action == "start" else "continuing")
        return 2
    if args.dry_run:
        LOG.info("dry-run: would %s the upgrade of %s (safeguard-mode %s)",
                 args.action, args.cluster, args.safeguard_mode)
        return 0

    what = (f"Upgrade {args.cluster} to {args.target}" if args.action == "start"
            else f"Continue the upgrade of {args.cluster} to the next rack")
    if not confirm(f"{what} under {args.change}? Machines will be re-provisioned.", args.yes):
        LOG.info("aborted")
        return 1

    try:
        if args.action == "start":
            nc.clusters.begin_update_version(
                args.cluster_resource_group, args.cluster,
                ClusterUpdateVersionParameters(target_cluster_version=args.target,
                                               safeguard_mode=args.safeguard_mode),
            ).result()
        else:
            nc.clusters.begin_continue_update_version(
                args.cluster_resource_group, args.cluster,
                ClusterContinueUpdateVersionParameters(safeguard_mode=args.safeguard_mode),
            ).result()
    except HttpResponseError as exc:
        LOG.error("%s refused: %s", args.action, exc.message or exc)
        return 2
    LOG.info("%s accepted for %s (%s)", args.action, args.cluster, args.change)

    if args.watch:
        return wait_for_update(nc, args, args.target)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
