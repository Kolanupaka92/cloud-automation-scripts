# Author: Sai Kolanupaka
"""Certificate checks, credential rotation and runtime upgrade, against real
azure-mgmt-networkcloud models and, for TLS, a real local endpoint."""
import datetime as dt
import pathlib
import socket
import ssl
import sys
import threading
from types import SimpleNamespace as NS

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / "azure/operator-nexus/python"))
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

import nexus_cert_check as certs
import nexus_credential_rotate as rotate
import nexus_runtime_upgrade as upgrade
import pytest
from azure.mgmt.networkcloud import models as m
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID
from test_nexus_logic import build

NOW = dt.datetime.now(dt.timezone.utc)
HEALTHY = {"ready_state": "True", "power_state": "On", "cordon_status": "Uncordoned",
           "detailed_status": "Provisioned", "provisioning_state": "Succeeded"}
CLUSTER_ID = "/subscriptions/s/resourceGroups/rg-nc/providers/Microsoft.NetworkCloud/clusters/nc-dfw"
ROLE = "platform.afo-nc.microsoft.com/{}=true"


def make_cert(days, cn="nexus-platform-ca"):
    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, cn)])
    cert = (x509.CertificateBuilder().subject_name(name).issuer_name(name)
            .public_key(key.public_key()).serial_number(x509.random_serial_number())
            .not_valid_before(NOW - dt.timedelta(days=1))
            .not_valid_after(NOW + dt.timedelta(days=days))
            .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
            .add_extension(x509.SubjectAlternativeName([x509.DNSName("localhost")]), critical=False)
            .sign(key, hashes.SHA256()))
    return cert, key


def pem(cert):
    return cert.public_bytes(serialization.Encoding.PEM).decode()


def bmm(name="bmm-r01-s01", rack="rack-01", role="compute-plane", **state):
    machine = build(name=name, rack=rack, **{**HEALTHY, **state})
    machine.properties.cluster_id = CLUSTER_ID
    machine.properties.machine_roles = [ROLE.format(role)]
    return machine


def args(**kw):
    return NS(**{"warn_days": 30, "critical_days": 7, "command_timeout": 60,
                 "connect_timeout": 5, **kw})


# ------------------------------------------------------------- CA cert ---
@pytest.mark.parametrize("days,expected", [(400, "INFO"), (20, "WARN"), (3, "CRITICAL"), (-2, "CRITICAL")])
def test_ca_certificate_expiry(days, expected):
    cert, _ = make_cert(days) if days > 0 else make_cert(1)
    if days < 0:   # build an already expired one
        key = ec.generate_private_key(ec.SECP256R1())
        name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "old")])
        cert = (x509.CertificateBuilder().subject_name(name).issuer_name(name)
                .public_key(key.public_key()).serial_number(1)
                .not_valid_before(NOW - dt.timedelta(days=30))
                .not_valid_after(NOW - dt.timedelta(days=2)).sign(key, hashes.SHA256()))
    machine = bmm(ca_certificate=m.CertificateInfo())
    machine.properties.ca_certificate.value = pem(cert)
    [row] = certs.check_ca_certificate(machine, args())
    assert row["severity"] == expected
    assert ("EXPIRED" in row["detail"]) == (days < 0)


def test_missing_or_broken_ca_certificate():
    assert certs.check_ca_certificate(bmm(), args())[0]["severity"] == "WARN"
    broken = bmm(ca_certificate=m.CertificateInfo())
    broken.properties.ca_certificate.value = "-----BEGIN CERTIFICATE-----\nnope\n-----END CERTIFICATE-----"
    assert certs.check_ca_certificate(broken, args())[0]["severity"] == "CRITICAL"


# ------------------------------------------------------------ rotation ---
def rotation(days_ago=None, period=60, expire=90, kind="BMC Credential"):
    status = m.SecretRotationStatus()
    status.secret_type = kind
    status.rotation_period_days = period
    status.expire_period_days = expire
    if days_ago is not None:
        status.last_rotation_time = NOW - dt.timedelta(days=days_ago)
    return status


@pytest.mark.parametrize("days_ago,expected", [
    (10, "INFO"), (62, "WARN"), (70, "WARN"), (91, "CRITICAL"), (None, "WARN")])
def test_rotation_status(days_ago, expected):
    machine = bmm(secret_rotation_status=[rotation(days_ago)])
    [row] = certs.check_rotation(machine, args())
    assert row["severity"] == expected


def test_overdue_rotation_names_the_likely_cause():
    machine = bmm(cordon_status="Cordoned", secret_rotation_status=[rotation(80)])
    [row] = certs.check_rotation(machine, args())
    assert "paused while cordoned" in row["detail"]
    healthy = bmm(secret_rotation_status=[rotation(10)])
    assert "paused" not in certs.check_rotation(healthy, args())[0]["detail"]


# --------------------------------------------------------------- iDRAC ---
RACADM = """SSL Certificate Information
Serial Number          : 01
Subject Information:
Common Name (CN)       : idrac-r01s01
Valid From             : Mar 29 16:42:39 2025 GMT
Valid To               : {valid_to}
"""


def racadm_result(output, exit_code="0"):
    return NS(properties=NS(output_head=output, exit_code=exit_code))


@pytest.mark.parametrize("valid_to,expected", [
    ((NOW + dt.timedelta(days=500)).strftime("%b %d %H:%M:%S %Y GMT"), "INFO"),
    ((NOW + dt.timedelta(days=5)).strftime("%b %d %H:%M:%S %Y GMT"), "CRITICAL"),
])
def test_bmc_certificate_from_racadm(monkeypatch, valid_to, expected):
    sent = []
    monkeypatch.setattr(certs, "run_read_commands",
                        lambda nc, rg, name, cmds, timeout: sent.append(cmds) or
                        racadm_result(RACADM.format(valid_to=valid_to)))
    [row] = certs.check_bmc_tls(None, bmm(), args())
    assert row["severity"] == expected
    assert sent == [[certs.BMC_TLS_COMMAND]]


@pytest.mark.parametrize("result", [None, racadm_result("", "1"), racadm_result("garbage")])
def test_unreadable_bmc_certificate_is_never_a_pass(monkeypatch, result):
    monkeypatch.setattr(certs, "run_read_commands", lambda *a, **k: result)
    assert certs.check_bmc_tls(None, bmm(), args())[0]["severity"] == "WARN"


# ------------------------------------------------------------ endpoint ---
@pytest.fixture
def tls_server(tmp_path):
    cert, key = make_cert(20, cn="localhost")
    (tmp_path / "c.pem").write_text(pem(cert))
    (tmp_path / "k.pem").write_bytes(key.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption()))
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(tmp_path / "c.pem", tmp_path / "k.pem")
    listener = socket.create_server(("127.0.0.1", 0))
    stop = threading.Event()

    def serve():
        listener.settimeout(0.2)
        while not stop.is_set():
            try:
                conn, _ = listener.accept()
            except TimeoutError:
                continue
            try:
                with context.wrap_socket(conn, server_side=True):
                    pass
            except (ssl.SSLError, OSError):
                pass

    thread = threading.Thread(target=serve, daemon=True)
    thread.start()
    yield f"127.0.0.1:{listener.getsockname()[1]}", pem(cert)
    stop.set()
    thread.join()
    listener.close()


def test_endpoint_with_untrusted_chain_is_critical(tls_server):
    endpoint, _ = tls_server
    row = certs.check_endpoint(endpoint, None, args())
    assert row["severity"] == "CRITICAL" and "NOT trusted" in row["detail"]


def test_endpoint_verified_against_the_bmm_ca(tls_server):
    endpoint, ca = tls_server
    row = certs.check_endpoint(endpoint, ca, args())
    assert row["severity"] == "WARN"      # 20 days left
    assert "verified against the BMM CA" in row["detail"]


def test_unreachable_endpoint_is_critical():
    with socket.create_server(("127.0.0.1", 0)) as s:
        port = s.getsockname()[1]
    assert certs.check_endpoint(f"127.0.0.1:{port}", None, args())["severity"] == "CRITICAL"


# ------------------------------------------------------- shared fakes ---
def cluster(status="Running", version="4.0.3", offered=("4.1.2",), actions=(),
            strategy=("PercentSuccess", 80), managed=("bmc-credential",)):
    props = m.ClusterProperties()
    props.detailed_status = status
    props.detailed_status_message = ""
    props.cluster_connection_status = "Connected"
    props.cluster_manager_connection_status = "Connected"
    props.cluster_version = version
    props.available_upgrade_versions = []
    for target in offered:
        choice = m.ClusterAvailableUpgradeVersion()
        choice.target_cluster_version = target
        props.available_upgrade_versions.append(choice)
    props.action_states = list(actions)
    props.update_strategy = m.ClusterUpdateStrategy(threshold_type=strategy[0],
                                                     threshold_value=strategy[1])
    props.managed_credentials = list(managed)
    resource = m.Cluster(location="eastus", properties=props)
    resource.id = CLUSTER_ID
    return resource


def action(kind="Microsoft.NetworkCloud/clusters/updateVersion", status="InProgress"):
    state = m.ActionState()
    state.action_type, state.status = kind, status
    return state


def fleet(*extra):
    machines = [bmm(f"cp-{i}", "rack-00", "control-plane") for i in range(3)]
    machines += [bmm(f"mgmt-{r}-{i}", f"rack-0{r}", "management-plane") for r in (1, 2) for i in range(2)]
    machines += [bmm(f"cmp-{r}-{i}", f"rack-0{r}", "compute-plane") for r in (3, 4) for i in range(5)]
    return machines + list(extra)


def by_name(machines, name):
    return next(x for x in machines if x.name == name)


class Nexus:
    def __init__(self, resource, machines):
        self.calls = []
        self.resource = resource
        self.bare_metal_machines = NS(list_by_resource_group=lambda rg: machines,
                                      list_by_subscription=lambda: machines)
        self.clusters = NS(
            get=lambda rg, name: self.resource,
            begin_update_version=lambda rg, name, p: self.call("update", p),
            begin_continue_update_version=lambda rg, name, p: self.call("continue", p),
            begin_rotate_credential=lambda rg, name, p: self.call("rotate", p),
        )

    def call(self, kind, params):
        self.calls.append((kind, dict(params)))
        return NS(result=lambda: NS(status="Succeeded"))


def run(monkeypatch, module, nexus, *argv):
    monkeypatch.setattr(module, "client", lambda sub: nexus)
    monkeypatch.setattr(sys, "argv", ["x", "--subscription", "s", "--resource-group", "rg-mrg",
                                      "--cluster", "nc-dfw", "--cluster-resource-group", "rg-nc",
                                      *argv])
    return module.main()


# -------------------------------------------------------------- upgrade ---
def test_version_ordering_is_numeric():
    assert upgrade.version_key("3.10.0") > upgrade.version_key("3.9.2")


def test_roles_from_nexus_labels():
    assert [upgrade.role_of(bmm(role=r)) for r in
            ("control-plane", "management-plane", "compute-plane", "storage")] == [
        "control", "management", "compute", "unknown"]


def statuses(rows, check=None):
    return {(r["check"], r["subject"]): r["status"] for r in rows if check in (None, r["check"])}


def test_healthy_cluster_passes_preflight():
    rows = upgrade.check_cluster(cluster(), "4.1.2") + upgrade.check_machines(cluster(), fleet())
    assert not [r for r in rows if r["status"] == "FAIL"], rows


@pytest.mark.parametrize("kw,target", [
    ({"status": "Degraded"}, "4.1.2"),
    ({}, "4.2.0"),                                  # not offered
    ({"version": "4.1.2", "offered": ("4.1.2",)}, "4.1.2"),   # not newer
    ({"actions": [action()]}, "4.1.2"),
])
def test_cluster_level_blockers(kw, target):
    assert any(r["status"] == "FAIL" for r in upgrade.check_cluster(cluster(**kw), target))


def test_control_plane_allows_one_powered_off_spare_only():
    machines = fleet()
    by_name(machines, "cp-0").properties.power_state = "Off"
    assert statuses(upgrade.check_machines(cluster(), machines))[("control-plane", "machines")] == "PASS"
    by_name(machines, "cp-1").properties.ready_state = "False"
    assert statuses(upgrade.check_machines(cluster(), machines))[("control-plane", "machines")] == "FAIL"


def test_management_needs_both_rack_groups():
    machines = fleet()
    for name in ("mgmt-1-0", "mgmt-1-1"):           # the whole odd group down
        by_name(machines, name).properties.cordon_status = "Cordoned"
    result = statuses(upgrade.check_machines(cluster(), machines), "management")
    assert result[("management", "odd racks")] == "FAIL"
    assert result[("management", "even racks")] == "PASS"


@pytest.mark.parametrize("strategy,down,expected", [
    (("PercentSuccess", 80), 1, "PASS"), (("PercentSuccess", 80), 2, "FAIL"),
    (("CountSuccess", 4), 1, "PASS"), (("CountSuccess", 4), 2, "FAIL"),
])
def test_compute_racks_meet_the_strategy_threshold(strategy, down, expected):
    machines = fleet()
    for i in range(down):
        by_name(machines, f"cmp-3-{i}").properties.power_state = "Off"
    rows = upgrade.check_machines(cluster(strategy=strategy), machines)
    assert statuses(rows)[("compute", "rack-03")] == expected


def test_start_refuses_when_preflight_fails(monkeypatch):
    nexus = Nexus(cluster(status="Degraded"), fleet())
    assert run(monkeypatch, upgrade, nexus, "--action", "start", "--target", "4.1.2",
               "--change", "CHG1", "--yes") == 2
    assert nexus.calls == []


def test_start_sends_target_and_safeguard(monkeypatch):
    nexus = Nexus(cluster(), fleet())
    assert run(monkeypatch, upgrade, nexus, "--action", "start", "--target", "4.1.2",
               "--change", "CHG1", "--yes") == 0
    assert nexus.calls == [("update", {"targetClusterVersion": "4.1.2", "safeguardMode": "All"})]


def test_start_dry_run_and_other_clusters_machines(monkeypatch):
    stranger = bmm("other-cp", "rack-00", "control-plane", ready_state="False")
    stranger.properties.cluster_id = CLUSTER_ID.replace("nc-dfw", "nc-iad")
    nexus = Nexus(cluster(), fleet(stranger))
    assert run(monkeypatch, upgrade, nexus, "--action", "start", "--target", "4.1.2",
               "--change", "CHG1", "--dry-run") == 0
    assert nexus.calls == []


def test_continue_only_resumes_a_paused_upgrade(monkeypatch):
    nexus = Nexus(cluster(status="Running"), fleet())
    assert run(monkeypatch, upgrade, nexus, "--action", "continue", "--change", "CHG1", "--yes") == 2
    nexus.resource = cluster(status="UpdatePaused", actions=[])
    assert run(monkeypatch, upgrade, nexus, "--action", "continue", "--change", "CHG1", "--yes") == 0
    assert nexus.calls == [("continue", {"safeguardMode": "All"})]


def test_continue_refuses_an_unhealthy_next_rack(monkeypatch):
    machines = fleet()
    for i in range(3):
        by_name(machines, f"cmp-4-{i}").properties.ready_state = "False"
    nexus = Nexus(cluster(status="UpdatePaused"), machines)
    assert run(monkeypatch, upgrade, nexus, "--action", "continue", "--change", "CHG1", "--yes") == 2
    assert nexus.calls == []


def test_status_reports_versions_and_pending_racks():
    machines = fleet()
    for x in machines:
        x.properties.machine_cluster_version = "4.1.2" if x.name.startswith("cp") else "4.0.3"
    rows = upgrade.progress(cluster(status="Updating"), machines, "4.1.2")
    assert ("pending", "rack-03") in statuses(rows) and ("pending", "rack-00") not in statuses(rows)


def test_start_and_continue_need_a_change(monkeypatch):
    with pytest.raises(SystemExit):
        run(monkeypatch, upgrade, Nexus(cluster(), fleet()), "--action", "start", "--target", "4.1.2")


# ------------------------------------------------------------- rotation ---
def test_rotation_lists_what_the_cluster_manages(monkeypatch, capsys):
    nexus = Nexus(cluster(managed=("bmc-credential", "console-user")), [])
    assert run(monkeypatch, rotate, nexus) == 0
    assert "console-user" in capsys.readouterr().out and nexus.calls == []


@pytest.mark.parametrize("kw,cred", [
    ({}, "not-managed"), ({"status": "Updating"}, "bmc-credential"),
    ({"actions": [action("x/rotateCredential")]}, "bmc-credential"),
])
def test_rotation_refusals(monkeypatch, kw, cred):
    nexus = Nexus(cluster(**kw), [])
    assert run(monkeypatch, rotate, nexus, "--credential", cred, "--change", "C", "--yes") == 2
    assert nexus.calls == []


def test_rotation_sends_exactly_the_named_credentials(monkeypatch):
    nexus = Nexus(cluster(managed=("bmc-credential", "console-user")), [])
    assert run(monkeypatch, rotate, nexus, "--credential", "bmc-credential",
               "--credential", "bmc-credential", "--change", "C", "--yes") == 0
    assert nexus.calls == [("rotate", {"credentials": ["bmc-credential"]})]
