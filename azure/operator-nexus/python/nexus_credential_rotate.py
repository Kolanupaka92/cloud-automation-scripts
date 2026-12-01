#!/usr/bin/env python3
# Author: Sai Kolanupaka
"""On-demand rotation of a Nexus cluster's platform-managed credentials.

Nexus rotates these on its own schedule. This is for rotating one early: a
suspected leak, a departing engineer, an audit finding. Only the credentials
the cluster lists in managedCredentials can be rotated this way; for anything
else, Microsoft's route is a support request.

    ./nexus_credential_rotate.py --cluster nc-dfw --cluster-resource-group rg-nc
    ./nexus_credential_rotate.py --cluster nc-dfw --cluster-resource-group rg-nc \\
        --credential <name> --change CHG0041827

Never change a managed credential by hand: the next automatic rotation fails
against it, and recovery means a machine replace.

Exit 0 done or listed, 1 aborted, 2 refused.
"""

from __future__ import annotations

from nexus_common import (
    LOG,
    base_parser,
    client,
    confirm,
    prop,
    render,
    setup_logging,
    text,
)

try:
    from azure.core.exceptions import HttpResponseError
    from azure.mgmt.networkcloud.models import ClusterRotateCredentialParameters
except ImportError:  # pragma: no cover
    raise SystemExit("pip install -r requirements.txt")

COLUMNS = ("credential", "status")


def blockers(cluster) -> list[str]:
    """Reasons not to rotate right now."""
    found = []
    status = text(prop(cluster, "detailed_status"))
    if status != "Running":
        found.append(f"cluster is {status}, not Running")
    connection = text(prop(cluster, "cluster_connection_status"))
    if connection != "Connected":
        found.append(f"cluster connection is {connection or 'unknown'}")
    busy = [text(getattr(a, "action_type", "")) for a in prop(cluster, "action_states") or []
            if text(getattr(a, "status", "")) == "InProgress"]
    if busy:
        found.append(f"action in progress: {', '.join(busy)}")
    return found


def main() -> int:
    parser = base_parser(__doc__.splitlines()[0])
    parser.add_argument("--cluster-resource-group", required=True,
                        help="resource group of the Nexus cluster resource itself")
    parser.add_argument("--credential", action="append", default=[],
                        help="managed credential to rotate (repeatable); omit to list them")
    parser.add_argument("--change", help="change record; required to rotate")
    parser.add_argument("--yes", action="store_true", help="skip the confirmation prompt")
    args = parser.parse_args()
    setup_logging(args.verbose)

    if not args.cluster:
        parser.error("--cluster is required")
    if args.credential and not args.change:
        parser.error("rotating needs --change CHG#######")

    nc = client(args.subscription)
    try:
        cluster = nc.clusters.get(args.cluster_resource_group, args.cluster)
    except HttpResponseError as exc:
        LOG.error("cannot read cluster %s: %s", args.cluster, exc.message or exc)
        return 2

    managed = list(prop(cluster, "managed_credentials") or [])
    if not args.credential:
        render([{"credential": c, "status": "rotatable on demand"} for c in managed],
               COLUMNS, args.format)
        return 0

    # Names are matched exactly as the cluster lists them; a near miss is an error.
    unknown = [c for c in args.credential if c not in managed]
    if unknown:
        LOG.error("not managed by this cluster: %s (managed: %s)",
                  ", ".join(unknown), ", ".join(managed) or "none")
        return 2
    reasons = blockers(cluster)
    if reasons:
        LOG.error("not rotating: %s", "; ".join(reasons))
        return 2

    wanted = list(dict.fromkeys(args.credential))
    if args.dry_run:
        render([{"credential": c, "status": "would rotate"} for c in wanted], COLUMNS, args.format)
        return 0
    if not confirm(f"Rotate {', '.join(wanted)} on {args.cluster} under {args.change}?", args.yes):
        LOG.info("aborted")
        return 1

    try:
        result = nc.clusters.begin_rotate_credential(
            args.cluster_resource_group, args.cluster,
            ClusterRotateCredentialParameters(credentials=wanted),
        ).result()
    except HttpResponseError as exc:
        LOG.error("rotation refused: %s", exc.message or exc)
        return 2

    status = text(getattr(result, "status", None), "unknown")
    render([{"credential": c, "status": status} for c in wanted], COLUMNS, args.format)
    return 0 if status.lower() == "succeeded" else 2


if __name__ == "__main__":
    raise SystemExit(main())
