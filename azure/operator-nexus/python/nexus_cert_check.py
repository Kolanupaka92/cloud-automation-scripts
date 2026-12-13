#!/usr/bin/env python3
# Author: Sai Kolanupaka
"""Certificate and credential health for Nexus bare metal machines.

Nexus manages BMM certificates and credentials itself: operators cannot
replace them, only see whether the platform is keeping up. So this reports:

    ca-cert        the platform CA each BMM publishes for its TLS interfaces
                   (properties.caCertificate): parses, expiry
    rotation       each secretRotationStatus entry: overdue against its own
                   rotation period, close to its expiry period, never rotated.
                   Rotation pauses while a machine is unhealthy, cordoned or
                   not provisioned, so the likely cause is named alongside.
    bmc-tls        --bmc-tls: the iDRAC server certificate, read on the
                   machine through the run-read allow list (racadm sslcertview)
    endpoint       --endpoint host:port: any TLS endpoint, optionally verified
                   against a BMM's platform CA (--verify-with-bmm-ca)

Rotating a cluster's managed credentials on demand is
nexus_credential_rotate.py. Anything else needs a support request.

    ./nexus_cert_check.py --rack rack-03
    ./nexus_cert_check.py --machine bmm-r03-s04 --bmc-tls
    ./nexus_cert_check.py --endpoint 10.1.2.3:6443 --verify-with-bmm-ca bmm-r01-s01

Exit 0 clean, 1 warnings, 2 critical.
"""

from __future__ import annotations

import re
import socket
import ssl
from datetime import datetime, timedelta, timezone

from nexus_common import (
    LOG,
    base_parser,
    client,
    list_machines,
    machine_name,
    machine_rg,
    prop,
    rack_name,
    render,
    run_read_commands,
    setup_logging,
    text,
)

try:
    from cryptography import x509
except ImportError:  # pragma: no cover - dependency guard
    raise SystemExit("pip install -r requirements.txt (needs cryptography)")

COLUMNS = ("severity", "machine", "rack", "check", "subject", "detail")
SEVERITY_ORDER = {"CRITICAL": 0, "WARN": 1, "INFO": 2}

# The iDRAC server certificate (type 1), through the nc-toolbox read-only
# prefix the platform requires for racadm. Output format is Dell's; a change
# there surfaces as a WARN, never as a pass.
BMC_TLS_COMMAND = {
    "command": "nc-toolbox nc-toolbox-runread",
    "arguments": ["racadm", "sslcertview", "-t", "1"],
}

# A rotation is not "overdue" the minute its period ends: the platform runs it
# some time after. One day of grace keeps the report quiet about that.
ROTATION_GRACE = timedelta(days=1)


def finding(severity, machine, rack, check, subject, detail) -> dict:
    return {"severity": severity, "machine": machine, "rack": rack,
            "check": check, "subject": subject, "detail": detail}


def now() -> datetime:
    return datetime.now(timezone.utc)


def aware(value) -> datetime | None:
    if value is None:
        return None
    if isinstance(value, str):
        try:
            value = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return None
    return value if value.tzinfo else value.replace(tzinfo=timezone.utc)


def expiry_severity(days_left: float, warn_days: int, critical_days: int) -> str:
    if days_left <= critical_days:
        return "CRITICAL"
    return "WARN" if days_left <= warn_days else "INFO"


def check_ca_certificate(machine, args) -> list[dict]:
    name, rack = machine_name(machine), rack_name(machine)
    ca = prop(machine, "ca_certificate")
    pem = getattr(ca, "value", None) if ca is not None else None
    if not pem:
        return [finding("WARN", name, rack, "ca-cert", "caCertificate",
                        "no platform CA published for this machine")]
    try:
        cert = x509.load_pem_x509_certificate(pem.encode())
    except ValueError as exc:
        return [finding("CRITICAL", name, rack, "ca-cert", "caCertificate",
                        f"does not parse as a PEM certificate: {exc}")]

    not_after = cert.not_valid_after_utc
    days_left = (not_after - now()).total_seconds() / 86400
    severity = expiry_severity(days_left, args.warn_days, args.critical_days)
    state = "EXPIRED" if days_left < 0 else f"{days_left:.0f} day(s) left"
    return [finding(severity, name, rack, "ca-cert", cert.subject.rfc4514_string() or "CA",
                    f"expires {not_after:%Y-%m-%d} ({state})")]


def rotation_blockers(machine) -> list[str]:
    """Why the platform would currently hold off rotating this machine."""
    blockers = []
    if text(prop(machine, "cordon_status"), "Uncordoned") != "Uncordoned":
        blockers.append("cordoned")
    if text(prop(machine, "ready_state")) != "True":
        blockers.append("not ready")
    provisioning = text(prop(machine, "provisioning_state"), "Succeeded")
    if provisioning != "Succeeded":
        blockers.append(f"provisioningState={provisioning}")
    return blockers


def check_rotation(machine, args) -> list[dict]:
    name, rack = machine_name(machine), rack_name(machine)
    statuses = prop(machine, "secret_rotation_status") or []
    if not statuses:
        return [finding("WARN", name, rack, "rotation", "secretRotationStatus",
                        "no rotation status reported")]

    blockers = rotation_blockers(machine)
    cause = f"; rotation is paused while {', '.join(blockers)}" if blockers else ""
    rows = []
    for status in statuses:
        secret = getattr(status, "secret_type", None) or "unknown secret"
        last = aware(getattr(status, "last_rotation_time", None))
        period = getattr(status, "rotation_period_days", None)
        expire = getattr(status, "expire_period_days", None)

        if last is None:
            rows.append(finding("WARN", name, rack, "rotation", secret,
                                f"never rotated{cause}"))
            continue

        age = now() - last
        if expire and age >= timedelta(days=expire):
            severity, detail = "CRITICAL", f"last rotated {age.days}d ago, past its {expire}d expiry"
        elif expire and age >= timedelta(days=expire - args.warn_days):
            severity = "WARN"
            detail = f"last rotated {age.days}d ago, expires in {expire - age.days}d"
        elif period and age > timedelta(days=period) + ROTATION_GRACE:
            severity = "WARN"
            detail = f"last rotated {age.days}d ago, rotation is due every {period}d"
        else:
            severity, detail = "INFO", f"rotated {age.days}d ago"
        rows.append(finding(severity, name, rack, "rotation", secret,
                            detail + (cause if severity != "INFO" else "")))
    return rows


def parse_racadm_valid_to(output: str) -> datetime | None:
    """The 'Valid To' date from racadm sslcertview output."""
    match = re.search(r"Valid\s+To\s*:\s*(.+)", output or "")
    if not match:
        return None
    raw = re.sub(r"\s+", " ", match.group(1).strip())
    for fmt in ("%b %d %H:%M:%S %Y %Z", "%b %d %H:%M:%S %Y", "%Y-%m-%dT%H:%M:%S"):
        try:
            return datetime.strptime(raw, fmt).replace(tzinfo=timezone.utc)
        except ValueError:
            continue
    return None


def check_bmc_tls(nc, machine, args) -> list[dict]:
    name, rack = machine_name(machine), rack_name(machine)
    result = run_read_commands(nc, machine_rg(machine), name, [BMC_TLS_COMMAND],
                               timeout=args.command_timeout)
    properties = getattr(result, "properties", None) if result is not None else None
    output = getattr(properties, "output_head", None) if properties is not None else None
    exit_code = getattr(properties, "exit_code", None) if properties is not None else None
    if not output or (exit_code not in (None, "0")):
        return [finding("WARN", name, rack, "bmc-tls", "iDRAC",
                        f"could not read the iDRAC certificate (exit code {exit_code})")]

    valid_to = parse_racadm_valid_to(output)
    if valid_to is None:
        return [finding("WARN", name, rack, "bmc-tls", "iDRAC",
                        "no 'Valid To' date in racadm output; check it by hand")]
    days_left = (valid_to - now()).total_seconds() / 86400
    state = "EXPIRED" if days_left < 0 else f"{days_left:.0f} day(s) left"
    return [finding(expiry_severity(days_left, args.warn_days, args.critical_days),
                    name, rack, "bmc-tls", "iDRAC", f"expires {valid_to:%Y-%m-%d} ({state})")]


def peer_certificate(host: str, port: int, context: ssl.SSLContext, timeout: int) -> bytes:
    with (socket.create_connection((host, port), timeout=timeout) as sock,
          context.wrap_socket(sock, server_hostname=host) as tls):
        return tls.getpeercert(binary_form=True)


def check_endpoint(endpoint: str, ca_pem: str | None, args) -> dict:
    """Expiry of an endpoint's certificate, and whether it chains to the CA."""
    host, _, port = endpoint.rpartition(":")
    if not host or not port.isdigit():
        return finding("CRITICAL", "-", "-", "endpoint", endpoint, "expected host:port")

    # Read the certificate without verifying, so an untrusted or expired one is
    # still reported on rather than just refused.
    raw = ssl.create_default_context()
    raw.check_hostname, raw.verify_mode = False, ssl.CERT_NONE
    try:
        der = peer_certificate(host, int(port), raw, args.connect_timeout)
    except OSError as exc:
        return finding("CRITICAL", "-", "-", "endpoint", endpoint, f"TLS connection failed: {exc}")

    cert = x509.load_der_x509_certificate(der)
    days_left = (cert.not_valid_after_utc - now()).total_seconds() / 86400
    severity = expiry_severity(days_left, args.warn_days, args.critical_days)
    detail = f"expires {cert.not_valid_after_utc:%Y-%m-%d} ({days_left:.0f}d)"

    trust = ssl.create_default_context()
    if ca_pem:
        trust = ssl.create_default_context(cadata=ca_pem)
        trust.check_hostname = False      # platform endpoints are reached by IP
    try:
        peer_certificate(host, int(port), trust, args.connect_timeout)
        detail += ", chain verified" + (" against the BMM CA" if ca_pem else "")
    except ssl.SSLError as exc:
        severity = "CRITICAL"
        detail += f", NOT trusted: {getattr(exc, 'verify_message', None) or exc}"
    except OSError as exc:
        severity = "CRITICAL"
        detail += f", could not verify: {exc}"
    return finding(severity, "-", "-", "endpoint", endpoint, detail)


def main() -> int:
    parser = base_parser(__doc__.splitlines()[0])
    parser.add_argument("--warn-days", type=int, default=30, help="warn this close to expiry")
    parser.add_argument("--critical-days", type=int, default=7, help="critical this close to expiry")
    parser.add_argument("--bmc-tls", action="store_true",
                        help="also read each iDRAC certificate on the machine (slow)")
    parser.add_argument("--command-timeout", type=int, default=600,
                        help="seconds allowed per run-read command")
    parser.add_argument("--endpoint", action="append", default=[],
                        help="host:port of a TLS endpoint to check (repeatable)")
    parser.add_argument("--verify-with-bmm-ca", metavar="MACHINE",
                        help="verify --endpoint chains against this BMM's platform CA")
    parser.add_argument("--connect-timeout", type=int, default=10, help="TLS connect timeout")
    parser.add_argument("--skip-machines", action="store_true",
                        help="only check --endpoint, not the BMM fleet")
    args = parser.parse_args()
    setup_logging(args.verbose)

    rows: list[dict] = []
    machines = []
    if not args.skip_machines or args.verify_with_bmm_ca:
        nc = client(args.subscription)
        machines = list_machines(nc, args)
        if not machines and not args.skip_machines:
            LOG.error("no bare metal machines matched the given scope")
            return 2

    if not args.skip_machines:
        for machine in machines:
            rows.extend(check_ca_certificate(machine, args))
            rows.extend(check_rotation(machine, args))
            if args.bmc_tls:
                rows.extend(check_bmc_tls(nc, machine, args))

    ca_pem = None
    if args.verify_with_bmm_ca:
        anchor = next((m for m in machines
                       if machine_name(m).lower() == args.verify_with_bmm_ca.lower()), None)
        ca = prop(anchor, "ca_certificate") if anchor is not None else None
        ca_pem = getattr(ca, "value", None) if ca is not None else None
        if not ca_pem:
            LOG.error("no platform CA found for %s", args.verify_with_bmm_ca)
            return 2
    for endpoint in args.endpoint:
        rows.append(check_endpoint(endpoint, ca_pem, args))

    rows.sort(key=lambda r: (SEVERITY_ORDER[r["severity"]], r["machine"], r["check"]))
    render(rows, COLUMNS, args.format)

    severities = {r["severity"] for r in rows}
    if "CRITICAL" in severities:
        return 2
    return 1 if "WARN" in severities else 0


if __name__ == "__main__":
    raise SystemExit(main())
