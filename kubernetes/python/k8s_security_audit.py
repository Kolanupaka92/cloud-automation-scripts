#!/usr/bin/env python3
# Author: Sai Kolanupaka
"""Security audit for self-managed Kubernetes on bare metal and private cloud.

Managed services hide the control plane and ship sane defaults; a cluster you
run yourself has neither, so this checks what an attacker on a compromised
pod would reach for first:

    rbac        cluster-admin or wildcard rights given to people and service
                accounts, anonymous bindings, escalate/bind/impersonate,
                reading secrets, exec into pods, the node proxy
    workloads   privileged containers, host namespaces, hostPath (container
                runtime sockets above all), dangerous capabilities, running
                as root, privilege escalation, credentials in plain env
    namespaces  no default-deny NetworkPolicy, no Pod Security Admission level

GPU and storage drivers legitimately need some of this. Accepted exceptions go
in an --allow file, each with a reason, so they are reviewed instead of
becoming noise everyone learns to ignore.

    kubectl get pods,deploy,ds,sts,jobs,cronjobs,ns,netpol,sa,roles,rolebindings,\\
        clusterroles,clusterrolebindings -A -o json > cluster.json
    ./k8s_security_audit.py --from-file cluster.json
    ./k8s_security_audit.py --live --fail-on HIGH --allow allow.yaml

Exit 0 when nothing at or above --fail-on, 2 otherwise.
"""

from __future__ import annotations

import argparse
import fnmatch
import json
import re
import subprocess
import sys
from pathlib import Path

LEVELS = ("LOW", "MEDIUM", "HIGH", "CRITICAL")
KINDS = ("pods,deployments,daemonsets,statefulsets,replicasets,jobs,cronjobs,namespaces,"
         "networkpolicies,serviceaccounts,roles,rolebindings,clusterroles,clusterrolebindings")
SYSTEM_NAMESPACES = {"kube-system", "kube-public", "kube-node-lease"}
WORKLOAD_KINDS = {"Deployment", "DaemonSet", "StatefulSet", "ReplicaSet", "Job", "CronJob", "Pod"}
DANGEROUS_CAPS = {"ALL", "SYS_ADMIN", "NET_ADMIN", "SYS_PTRACE", "SYS_MODULE", "DAC_READ_SEARCH", "BPF"}
RUNTIME_SOCKETS = ("docker.sock", "containerd.sock", "crio.sock", "cri-dockerd.sock")
SECRET_ENV = re.compile(r"(PASS(WORD)?|SECRET|TOKEN|API_?KEY|PRIVATE_?KEY|CREDENTIALS?)$", re.I)


def finding(level, check, obj, detail) -> dict:
    return {"level": level, "check": check, "object": obj, "detail": detail}


def ref(item: dict) -> str:
    meta = item.get("metadata", {})
    ns = meta.get("namespace")
    return f"{item.get('kind')}/{ns + '/' if ns else ''}{meta.get('name')}"


# ------------------------------------------------------------------- RBAC ---
def subject_name(s: dict) -> str:
    if s.get("kind") == "ServiceAccount":
        return f"system:serviceaccount:{s.get('namespace')}:{s.get('name')}"
    return s.get("name", "")


def is_platform(subject: str) -> bool:
    """Kubernetes' own components; their rights are the platform's business."""
    return subject.startswith("system:") and not subject.startswith("system:serviceaccount:") \
        or subject.startswith("system:serviceaccount:kube-system:")


def rule_risks(rule: dict) -> list[tuple[str, str]]:
    verbs = set(rule.get("verbs", []))
    resources = set(rule.get("resources", []))
    groups = set(rule.get("apiGroups", [""]))
    risks = []
    if "*" in verbs and "*" in resources:
        risks.append(("CRITICAL", "every verb on every resource"))
    if verbs & {"escalate", "bind", "impersonate", "*"} and resources & {
            "clusterroles", "roles", "users", "groups", "serviceaccounts", "*"}:
        risks.append(("HIGH", "can escalate, bind or impersonate"))
    if resources & {"secrets", "*"} and verbs & {"get", "list", "watch", "*"} and groups & {"", "*"}:
        risks.append(("HIGH", "can read secrets"))
    if resources & {"pods/exec", "pods/attach"} and verbs & {"create", "get", "*"}:
        risks.append(("MEDIUM", "can exec into pods"))
    if resources & {"nodes/proxy"}:
        risks.append(("HIGH", "can reach kubelets through nodes/proxy"))
    if resources & {"persistentvolumes", "*"} and verbs & {"create", "*"}:
        risks.append(("MEDIUM", "can create persistent volumes, a hostPath route"))
    return risks


def audit_rbac(items: list[dict]) -> list[dict]:
    roles = {}
    for item in items:
        if item.get("kind") in ("Role", "ClusterRole"):
            meta = item.get("metadata", {})
            roles[(item["kind"], meta.get("namespace"), meta.get("name"))] = item

    rows = []
    for binding in items:
        if binding.get("kind") not in ("RoleBinding", "ClusterRoleBinding"):
            continue
        role_ref = binding.get("roleRef", {})
        namespace = binding.get("metadata", {}).get("namespace")
        key = (role_ref.get("kind"), namespace if role_ref.get("kind") == "Role" else None,
               role_ref.get("name"))
        subjects = [subject_name(s) for s in binding.get("subjects") or []]
        exposed = [s for s in subjects if not is_platform(s)]

        anonymous = [s for s in subjects if s in ("system:anonymous", "system:unauthenticated")]
        if anonymous:
            rows.append(finding("CRITICAL", "rbac", ref(binding),
                                f"{role_ref.get('name')} granted to {', '.join(anonymous)}"))
        if not exposed:
            continue
        who = ", ".join(exposed[:3]) + (f" and {len(exposed) - 3} more" if len(exposed) > 3 else "")
        scope = "cluster-wide" if binding["kind"] == "ClusterRoleBinding" else f"in {namespace}"

        if role_ref.get("name") == "cluster-admin":
            rows.append(finding("CRITICAL", "rbac", ref(binding), f"cluster-admin {scope} for {who}"))
            continue
        role = roles.get(key)
        if role is None:
            continue
        risks = {}
        for rule in role.get("rules") or []:
            for level, text in rule_risks(rule):
                if LEVELS.index(level) > LEVELS.index(risks.get(text, "LOW")) or text not in risks:
                    risks[text] = level
        for text, level in risks.items():
            rows.append(finding(level, "rbac", ref(binding), f"{who} {text} {scope} via {role_ref.get('name')}"))
    return rows


# --------------------------------------------------------------- workloads ---
def pod_spec(item: dict) -> dict | None:
    kind = item.get("kind")
    spec = item.get("spec", {})
    if kind == "Pod":
        # Pods owned by a controller are reported through their controller.
        return None if item.get("metadata", {}).get("ownerReferences") else spec
    if kind == "CronJob":
        return spec.get("jobTemplate", {}).get("spec", {}).get("template", {}).get("spec")
    if kind == "ReplicaSet" or kind == "Job":
        # Owned by a Deployment or CronJob, which is audited instead.
        return None if item.get("metadata", {}).get("ownerReferences") else spec.get("template", {}).get("spec")
    return spec.get("template", {}).get("spec")


def audit_workload(item: dict) -> list[dict]:
    spec = pod_spec(item)
    if not spec:
        return []
    obj = ref(item)
    rows = []
    for flag in ("hostPID", "hostIPC", "hostNetwork"):
        if spec.get(flag):
            rows.append(finding("HIGH", "workload", obj, f"{flag}: shares the node's namespace"))
    for volume in spec.get("volumes") or []:
        path = (volume.get("hostPath") or {}).get("path")
        if path is None:
            continue
        if path.endswith(RUNTIME_SOCKETS):
            rows.append(finding("CRITICAL", "workload", obj,
                                f"mounts the container runtime socket {path}: root on the node"))
        else:
            rows.append(finding("HIGH", "workload", obj, f"hostPath {path}"))

    pod_security = spec.get("securityContext") or {}
    if spec.get("automountServiceAccountToken") is not False:
        rows.append(finding("LOW", "workload", obj, "service account token mounted; set "
                            "automountServiceAccountToken: false unless it calls the API"))

    for container in (spec.get("initContainers") or []) + (spec.get("containers") or []):
        name = f"{obj} [{container.get('name')}]"
        ctx = container.get("securityContext") or {}
        if ctx.get("privileged"):
            rows.append(finding("CRITICAL", "workload", name, "privileged container"))
        added = set((ctx.get("capabilities") or {}).get("add") or [])
        if added & DANGEROUS_CAPS:
            rows.append(finding("HIGH", "workload", name, f"adds {', '.join(sorted(added & DANGEROUS_CAPS))}"))
        if ctx.get("allowPrivilegeEscalation") is not False and not ctx.get("privileged"):
            rows.append(finding("MEDIUM", "workload", name, "allowPrivilegeEscalation not set to false"))
        non_root = ctx.get("runAsNonRoot", pod_security.get("runAsNonRoot"))
        user = ctx.get("runAsUser", pod_security.get("runAsUser"))
        if user == 0:
            rows.append(finding("MEDIUM", "workload", name, "runs as UID 0"))
        elif not non_root and user is None:
            rows.append(finding("MEDIUM", "workload", name, "may run as root; set runAsNonRoot: true"))
        if not ctx.get("readOnlyRootFilesystem"):
            rows.append(finding("LOW", "workload", name, "writable root filesystem"))

        image = container.get("image", "")
        if "@sha256:" not in image and (image.endswith(":latest") or ":" not in image.rsplit("/", 1)[-1]):
            rows.append(finding("LOW", "workload", name, f"image {image or '?'} is not pinned"))
        if not (container.get("resources") or {}).get("limits"):
            rows.append(finding("LOW", "workload", name, "no resource limits"))
        for env in container.get("env") or []:
            if SECRET_ENV.search(env.get("name", "")) and env.get("value"):
                rows.append(finding("HIGH", "workload", name,
                                    f"env {env['name']} holds a literal value; use a Secret"))
    return rows


# -------------------------------------------------------------- namespaces ---
def audit_namespaces(items: list[dict], include_system: bool) -> list[dict]:
    default_deny = set()
    for item in items:
        if item.get("kind") != "NetworkPolicy":
            continue
        spec = item.get("spec", {})
        selects_all = not (spec.get("podSelector") or {}).get("matchLabels") \
            and not (spec.get("podSelector") or {}).get("matchExpressions")
        if selects_all and "Ingress" in (spec.get("policyTypes") or ["Ingress"]) and not spec.get("ingress"):
            default_deny.add(item["metadata"].get("namespace"))

    rows = []
    for item in items:
        if item.get("kind") != "Namespace":
            continue
        name = item["metadata"]["name"]
        if name in SYSTEM_NAMESPACES and not include_system:
            continue
        if name not in default_deny:
            rows.append(finding("MEDIUM", "namespace", f"Namespace/{name}",
                                "no default-deny ingress NetworkPolicy"))
        enforce = (item["metadata"].get("labels") or {}).get("pod-security.kubernetes.io/enforce")
        if enforce in (None, "privileged"):
            rows.append(finding("MEDIUM", "namespace", f"Namespace/{name}",
                                f"Pod Security Admission enforce is {enforce or 'unset'}"))
    return rows


# ------------------------------------------------------------------ driver ---
def load_allow(path: str | None) -> list[dict]:
    """[{object: glob, detail: glob (optional), reason: text}] as JSON or YAML."""
    if not path:
        return []
    text = Path(path).read_text()
    try:
        entries = json.loads(text)
    except json.JSONDecodeError:
        import yaml
        entries = yaml.safe_load(text)
    for entry in entries or []:
        if not entry.get("reason"):
            sys.exit(f"allow entry {entry.get('object')} has no reason; every exception needs one")
    return entries or []


def allowed(row: dict, allow: list[dict]) -> bool:
    for entry in allow:
        if fnmatch.fnmatch(row["object"], entry["object"]) and \
                fnmatch.fnmatch(row["detail"], entry.get("detail", "*")):
            return True
    return False


def audit(items: list[dict], include_system: bool = False) -> list[dict]:
    def in_scope(item):
        ns = item.get("metadata", {}).get("namespace")
        return include_system or ns not in SYSTEM_NAMESPACES

    rows = audit_rbac(items)
    for item in items:
        if item.get("kind") in WORKLOAD_KINDS and in_scope(item):
            rows.extend(audit_workload(item))
    rows.extend(audit_namespaces(items, include_system))
    return rows


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--from-file", help="output of kubectl get ... -A -o json")
    source.add_argument("--live", action="store_true", help="run kubectl against the current context")
    parser.add_argument("--allow", help="accepted exceptions (JSON or YAML), each with a reason")
    parser.add_argument("--include-system", action="store_true", help="also audit kube-system and friends")
    parser.add_argument("--min-level", choices=LEVELS, default="LOW", help="hide findings below this")
    parser.add_argument("--fail-on", choices=LEVELS, default="HIGH", help="exit 2 at or above this")
    parser.add_argument("--format", choices=("table", "json"), default="table")
    args = parser.parse_args(argv)

    if args.live:
        proc = subprocess.run(["kubectl", "get", KINDS, "-A", "-o", "json"],
                              capture_output=True, text=True, timeout=300)
        if proc.returncode != 0:
            print(proc.stderr.strip(), file=sys.stderr)
            return 2
        data = json.loads(proc.stdout)
    else:
        data = json.loads(Path(args.from_file).read_text())
    items = data.get("items", [data]) if isinstance(data, dict) else data

    allow = load_allow(args.allow)
    rows = [r for r in audit(items, args.include_system)
            if LEVELS.index(r["level"]) >= LEVELS.index(args.min_level)]
    suppressed = [r for r in rows if allowed(r, allow)]
    rows = [r for r in rows if not allowed(r, allow)]
    rows.sort(key=lambda r: (-LEVELS.index(r["level"]), r["object"]))

    if args.format == "json":
        print(json.dumps({"findings": rows, "suppressed": len(suppressed)}, indent=2))
    else:
        for r in rows:
            print(f"{r['level']:<9} {r['check']:<10} {r['object']:<60} {r['detail']}")
        counts = {level: sum(1 for r in rows if r["level"] == level) for level in reversed(LEVELS)}
        print("\n" + ", ".join(f"{k} {v}" for k, v in counts.items())
              + f"; {len(suppressed)} accepted exception(s)")
    threshold = LEVELS.index(args.fail_on)
    return 2 if any(LEVELS.index(r["level"]) >= threshold for r in rows) else 0


if __name__ == "__main__":
    raise SystemExit(main())
