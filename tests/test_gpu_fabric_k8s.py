# Author: Sai Kolanupaka
"""GPU health, RDMA port health, NCCL regression, Kubernetes security audit,
and the SentinelOne https check. Inputs are captured tool output and a fake
sysfs tree, so these run anywhere."""
import json
import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / "gpu/python"))
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / "fabric/python"))
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / "kubernetes/python"))
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / "security/python"))

import gpu_health_check as gpu
import ib_port_health as ib
import k8s_security_audit as k8s
import nccl_bench_check as nccl
import pytest

# --------------------------------------------------------------- GPU health ---
HEALTHY_GPU = "0, 00000000:18:00.0, NVIDIA H100 80GB HBM3, 1650123456789, 41, 118.5, 0x0000000000000000, 0, 0, 5, 5, 16, 16"
IDLE_GEN_DROP = "1, 00000000:2A:00.0, NVIDIA H100 80GB HBM3, 1650123456790, 38, 70.1, 0x0000000000000001, 0, 0, 1, 5, 16, 16"


def gpu_args(**kw):
    defaults = {"expect_gpus": None, "temp_warn": 85, "temp_critical": 92}
    return type("Args", (), {**defaults, **kw})()


def judge(rows="", remaps="", log="", **kw):
    gpus = gpu.parse_csv(rows, gpu.GPU_FIELDS)
    report = gpu.Report("node-1")
    gpu.check_gpus(report, gpus, gpu_args(**kw))
    gpu.check_remaps(report, gpu.parse_csv(remaps, gpu.REMAP_FIELDS))
    gpu.check_xids(report, log, gpus)
    return report


def test_healthy_node_and_idle_pcie_generation_drop():
    report = judge(f"{HEALTHY_GPU}\n{IDLE_GEN_DROP}\n", expect_gpus=2)
    assert report.verdict == gpu.HEALTHY, report.findings


@pytest.mark.parametrize("row,verdict,check", [
    (HEALTHY_GPU.replace(", 0, 0, 5", ", 2, 2, 5"), gpu.DRAIN, "ecc"),
    (HEALTHY_GPU.replace(", 0, 0, 5", ", 0, 7, 5"), gpu.DEGRADED, "ecc"),
    (HEALTHY_GPU.replace(", 16, 16", ", 8, 16"), gpu.DEGRADED, "pcie"),
    (HEALTHY_GPU.replace(", 41, ", ", 95, "), gpu.DRAIN, "thermal"),
    (HEALTHY_GPU.replace(", 41, ", ", 87, "), gpu.DEGRADED, "thermal"),
    (HEALTHY_GPU.replace("0x0000000000000000", "0x0000000000000040"), gpu.DEGRADED, "throttle"),
    (HEALTHY_GPU.replace("0x0000000000000000", "0x0000000000000004"), gpu.HEALTHY, None),
])
def test_per_gpu_signals(row, verdict, check):
    report = judge(row + "\n")
    assert report.verdict == verdict
    if check:
        assert any(f.check == check for f in report.findings)


def test_missing_gpu_drains():
    assert judge(HEALTHY_GPU + "\n", expect_gpus=8).verdict == gpu.DRAIN


def test_not_supported_fields_are_ignored():
    row = "0, 00000000:18:00.0, Tesla T4, [N/A], 40, [N/A], [Not Supported], [N/A], [N/A], 3, 3, 16, 16"
    assert judge(row + "\n").verdict == gpu.HEALTHY


@pytest.mark.parametrize("xid,verdict", [(79, gpu.DRAIN), (48, gpu.DRAIN), (63, gpu.DEGRADED),
                                         (13, gpu.HEALTHY), (31, gpu.HEALTHY), (999, gpu.DEGRADED)])
def test_xid_policy(xid, verdict):
    log = f"[ 4021.1] NVRM: Xid (PCI:0000:18:00): {xid}, pid=4242, name=python, Ch 00000008\n"
    report = judge(HEALTHY_GPU + "\n", log=log)
    assert report.verdict == verdict
    if verdict != gpu.HEALTHY:
        assert report.findings[0].gpu.startswith("GPU0 0000:18:00")


def test_row_remaps():
    pending = "00000000:18:00.0, Yes, No\n"
    failed = "00000000:18:00.0, No, Yes\n"
    assert judge(HEALTHY_GPU + "\n", remaps=pending).verdict == gpu.DEGRADED
    assert judge(HEALTHY_GPU + "\n", remaps=failed).verdict == gpu.DRAIN


def test_cli_from_captured_output(tmp_path, capsys):
    (tmp_path / "gpus.csv").write_text(HEALTHY_GPU + "\n")
    (tmp_path / "kernel.log").write_text("NVRM: Xid (PCI:0000:18:00): 79, GPU has fallen off the bus.\n")
    code = gpu.main(["--from-dir", str(tmp_path), "--node", "n1", "--cordon", "--format", "json"])
    captured = capsys.readouterr()
    assert code == 2
    assert json.loads(captured.out)["verdict"] == "DRAIN"
    assert "would run: kubectl cordon n1" in captured.err     # dry run without --yes


# ------------------------------------------------------------ RDMA ports ---
def port(root, dev="mlx5_0", num="1", state="4: ACTIVE", phys="5: LinkUp",
         rate="400 Gb/sec (4X NDR)", layer="InfiniBand", counters=None, hw=None):
    base = root / dev / "ports" / num
    (base / "counters").mkdir(parents=True, exist_ok=True)
    (base / "hw_counters").mkdir(exist_ok=True)
    for name, value in (("state", state), ("phys_state", phys), ("rate", rate), ("link_layer", layer)):
        (base / name).write_text(value + "\n")
    for name, value in (counters or {}).items():
        (base / "counters" / name).write_text(f"{value}\n")
    for name, value in (hw or {}).items():
        (base / "hw_counters" / name).write_text(f"{value}\n")


def ib_args(**kw):
    defaults = {"device": None, "interval": 60, "expect_rate": None, "warn_per_minute": 1}
    return type("Args", (), {**defaults, **kw})()


def test_clean_port_is_ok(tmp_path):
    port(tmp_path, counters={"symbol_error": 12, "link_downed": 1})   # since-boot totals only
    snap = ib.snapshot(tmp_path)
    rows = ib.judge(snap, snap, ib_args(expect_rate=400))
    assert [r["severity"] for r in rows] == ["OK"]


def test_down_and_degraded_links(tmp_path):
    port(tmp_path, "mlx5_0", state="1: DOWN", phys="3: Disabled")
    port(tmp_path, "mlx5_1", rate="200 Gb/sec (4X HDR)")
    snap = ib.snapshot(tmp_path)
    rows = {(r["port"], r["check"]): r["severity"] for r in ib.judge(snap, snap, ib_args(expect_rate=400))}
    assert rows[("mlx5_0/1", "state")] == "CRITICAL"
    assert rows[("mlx5_1/1", "rate")] == "CRITICAL"


def test_counter_movement_during_the_sample(tmp_path):
    port(tmp_path, counters={"symbol_error": 10, "link_downed": 0, "port_xmit_discards": 5},
         hw={"local_ack_timeout_err": 0})
    before = ib.snapshot(tmp_path)
    port(tmp_path, counters={"symbol_error": 40, "link_downed": 1, "port_xmit_discards": 5},
         hw={"local_ack_timeout_err": 3})
    rows = {r["check"]: r["severity"] for r in ib.judge(before, ib.snapshot(tmp_path), ib_args())}
    assert rows == {"link_downed": "CRITICAL", "symbol_error": "WARN", "local_ack_timeout_err": "WARN"}


def test_slow_trickle_below_threshold_and_counter_reset(tmp_path):
    port(tmp_path, counters={"symbol_error": 100, "port_rcv_errors": 50})
    before = ib.snapshot(tmp_path)
    port(tmp_path, counters={"symbol_error": 101, "port_rcv_errors": 0})
    rows = ib.judge(before, ib.snapshot(tmp_path), ib_args(interval=600, warn_per_minute=1))
    assert all(r["severity"] == "OK" for r in rows)


def test_cli_exit_code(tmp_path):
    port(tmp_path, rate="100 Gb/sec (4X EDR)")
    assert ib.main(["--sysfs-root", str(tmp_path), "--interval", "0", "--expect-rate", "400"]) == 2
    assert ib.main(["--sysfs-root", str(tmp_path / "missing"), "--interval", "0"]) == 2


# ------------------------------------------------------------------ NCCL ---
NCCL_OUT = """# nThread 1 nGpus 8 minBytes 8 maxBytes 8589934592 step: 2(factor) warmup iters: 5 iters: 20
#                                                              out-of-place                       in-place
#       size         count      type   redop    root     time   algbw   busbw #wrong     time   algbw   busbw #wrong
#        (B)    (elements)                               (us)  (GB/s)  (GB/s)            (us)  (GB/s)  (GB/s)
           8             2     float     sum      -1    30.12    0.00    0.00      0    29.80    0.00    0.00      0
   134217728      33554432     float     sum      -1   1121.5  119.68  209.44      0   1119.2  119.92  209.86      0
  8589934592    2147483648     float     sum      -1  48123.0  178.50  312.38      0  48100.1  178.59  312.53      0
# Out of bounds values : 0 OK
# Avg bus bandwidth    : 173.94
"""


def test_parse_nccl_rows():
    rows = nccl.parse(NCCL_OUT)
    assert set(rows) == {8, 134217728, 8589934592}
    assert rows[8589934592]["busbw"] == 312.38 and rows[8589934592]["wrong"] == 0


def test_regression_and_tolerance():
    run = nccl.parse(NCCL_OUT)
    baseline = {134217728: 210.0, 8589934592: 360.0, 8: 1.0}
    findings = nccl.compare(run, baseline, tolerance=0.05, min_size=64 * 1024 * 1024)
    assert [(f["severity"], f["size"]) for f in findings] == [("REGRESSION", 8589934592)]


def test_wrong_results_are_critical_and_never_a_baseline(tmp_path, monkeypatch):
    bad = NCCL_OUT.replace("312.38      0", "312.38      3")
    (tmp_path / "run.log").write_text(bad)
    assert nccl.main(["--input", str(tmp_path / "run.log")]) == 2
    assert nccl.main(["--input", str(tmp_path / "run.log"),
                      "--record-baseline", str(tmp_path / "b.json")]) == 2
    assert not (tmp_path / "b.json").exists()


def test_baseline_round_trip(tmp_path):
    (tmp_path / "run.log").write_text(NCCL_OUT)
    assert nccl.main(["--input", str(tmp_path / "run.log"), "--record-baseline", str(tmp_path / "b.json")]) == 0
    assert nccl.main(["--input", str(tmp_path / "run.log"), "--baseline", str(tmp_path / "b.json")]) == 0


# ------------------------------------------------------------- Kubernetes ---
def deployment(name="api", ns="apps", container=None, **spec):
    c = {"name": "app", "image": "registry.local/api@sha256:abc",
         "securityContext": {"allowPrivilegeEscalation": False, "runAsNonRoot": True,
                             "readOnlyRootFilesystem": True},
         "resources": {"limits": {"cpu": "1", "memory": "1Gi"}}}
    c.update(container or {})
    return {"kind": "Deployment", "metadata": {"name": name, "namespace": ns},
            "spec": {"template": {"spec": {"automountServiceAccountToken": False,
                                           "containers": [c], **spec}}}}


def namespace(name="apps", enforce="restricted"):
    labels = {"pod-security.kubernetes.io/enforce": enforce} if enforce else {}
    return {"kind": "Namespace", "metadata": {"name": name, "labels": labels}}


def deny_all(ns="apps"):
    return {"kind": "NetworkPolicy", "metadata": {"name": "default-deny", "namespace": ns},
            "spec": {"podSelector": {}, "policyTypes": ["Ingress"]}}


def levels(items, **kw):
    return {(r["object"].split(" [")[0], r["detail"].split(":")[0]): r["level"] for r in k8s.audit(items, **kw)}


def test_hardened_namespace_is_clean():
    assert k8s.audit([namespace(), deny_all(), deployment()]) == []


@pytest.mark.parametrize("container,spec,level,text", [
    ({"securityContext": {"privileged": True}}, {}, "CRITICAL", "privileged container"),
    ({}, {"hostNetwork": True}, "HIGH", "hostNetwork"),
    ({}, {"volumes": [{"name": "s", "hostPath": {"path": "/run/containerd/containerd.sock"}}]},
     "CRITICAL", "mounts the container runtime socket"),
    ({"securityContext": {"capabilities": {"add": ["SYS_ADMIN"]}, "allowPrivilegeEscalation": False,
                          "runAsNonRoot": True, "readOnlyRootFilesystem": True}}, {}, "HIGH", "adds SYS_ADMIN"),
    ({"env": [{"name": "DB_PASSWORD", "value": "hunter2"}]}, {}, "HIGH", "env DB_PASSWORD"),
    ({"securityContext": {"runAsUser": 0, "allowPrivilegeEscalation": False,
                          "readOnlyRootFilesystem": True}}, {}, "MEDIUM", "runs as UID 0"),
    ({"image": "nginx:latest"}, {}, "LOW", "image nginx"),
])
def test_workload_findings(container, spec, level, text):
    rows = k8s.audit([namespace(), deny_all(), deployment(container=container, **spec)])
    assert any(r["level"] == level and r["detail"].startswith(text) for r in rows), rows


def test_secret_from_secretref_is_fine():
    env = [{"name": "DB_PASSWORD", "valueFrom": {"secretKeyRef": {"name": "db", "key": "pw"}}}]
    assert k8s.audit([namespace(), deny_all(), deployment(container={"env": env})]) == []


def test_namespace_without_default_deny_or_psa():
    rows = k8s.audit([namespace(enforce=None), deployment()])
    assert {r["detail"] for r in rows} == {"no default-deny ingress NetworkPolicy",
                                           "Pod Security Admission enforce is unset"}


def test_controller_owned_pods_are_not_double_counted():
    pod = {"kind": "Pod", "metadata": {"name": "api-1", "namespace": "apps",
                                       "ownerReferences": [{"kind": "ReplicaSet"}]},
           "spec": {"containers": [{"name": "app", "securityContext": {"privileged": True}}]}}
    assert k8s.audit([namespace(), deny_all(), pod]) == []


def test_system_namespaces_skipped_unless_asked():
    ds = deployment(ns="kube-system", container={"securityContext": {"privileged": True}})
    assert k8s.audit([ds]) == []
    assert any(r["level"] == "CRITICAL" for r in k8s.audit([ds], include_system=True))


def binding(kind, role_kind, role, subjects, ns=None):
    meta = {"name": f"{role}-binding"}
    if ns:
        meta["namespace"] = ns
    return {"kind": kind, "metadata": meta, "roleRef": {"kind": role_kind, "name": role},
            "subjects": subjects}


def test_rbac_findings():
    user = [{"kind": "User", "name": "alice@example.com"}]
    sa = [{"kind": "ServiceAccount", "name": "ci", "namespace": "build"}]
    reader = {"kind": "ClusterRole", "metadata": {"name": "secret-reader"},
              "rules": [{"apiGroups": [""], "resources": ["secrets"], "verbs": ["get", "list"]}]}
    items = [
        reader,
        binding("ClusterRoleBinding", "ClusterRole", "cluster-admin", user),
        binding("ClusterRoleBinding", "ClusterRole", "secret-reader", sa),
        binding("ClusterRoleBinding", "ClusterRole", "view", [{"kind": "Group", "name": "system:anonymous"}]),
        binding("ClusterRoleBinding", "ClusterRole", "cluster-admin",
                [{"kind": "Group", "name": "system:masters"}]),
    ]
    rows = [(r["level"], r["detail"]) for r in k8s.audit(items)]
    assert ("CRITICAL", "cluster-admin cluster-wide for alice@example.com") in rows
    assert ("HIGH", "system:serviceaccount:build:ci can read secrets cluster-wide via secret-reader") in rows
    assert ("CRITICAL", "view granted to system:anonymous") in rows
    assert not any("system:masters" in d for _, d in rows)


def test_allow_list_needs_reasons_and_suppresses(tmp_path, capsys):
    items = {"items": [namespace(), deny_all(),
                       deployment(name="nvidia-device-plugin",
                                  container={"securityContext": {"privileged": True}})]}
    (tmp_path / "c.json").write_text(json.dumps(items))
    assert k8s.main(["--from-file", str(tmp_path / "c.json")]) == 2

    (tmp_path / "allow.json").write_text(json.dumps([
        {"object": "Deployment/apps/nvidia-device-plugin*", "detail": "privileged*",
         "reason": "device plugin needs /dev access"}]))
    assert k8s.main(["--from-file", str(tmp_path / "c.json"), "--allow", str(tmp_path / "allow.json")]) == 0
    assert "1 accepted exception" in capsys.readouterr().out

    (tmp_path / "bad.json").write_text(json.dumps([{"object": "*"}]))
    with pytest.raises(SystemExit):
        k8s.main(["--from-file", str(tmp_path / "c.json"), "--allow", str(tmp_path / "bad.json")])


# ----------------------------------------------------------- SentinelOne ---
@pytest.mark.parametrize("url", ["http://s1.example.com", "file:///etc/passwd", "s1.example.com"])
def test_sentinelone_refuses_non_https(url):
    import sentinelone_agent_monitor as s1
    with pytest.raises(SystemExit):
        s1.SentinelOneClient(url, "token")
    assert s1.SentinelOneClient("https://s1.example.com", "token").base.startswith("https://")
