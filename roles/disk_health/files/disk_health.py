#!/usr/bin/env python3
"""Report SMART and NVMe health for every physical disk on a Proxmox host."""

import argparse
import dataclasses
import datetime
import email.message
import json
import logging
import os
import re
import socket
import subprocess
import sys
from collections.abc import Mapping, Sequence

VERSION = "1.4.0"
_LOGGER = logging.getLogger("disk_health")
_DEFAULT_LOG_FILE = "/var/log/disk_health.log"
_DEFAULT_BASELINES_FILE = "/etc/disk_health/baselines.json"
_SATA_WARNING_LABELS = {
    "reallocated_sectors": "Reallocated sectors",
    "pending_sectors": "Pending sectors",
    "offline_uncorrectable": "Offline uncorrectable sectors",
    "udma_crc_errors": "UDMA CRC errors",
}
_NVME_BASELINABLE_METRICS = frozenset({"media_integrity_errors"})
_BASELINABLE_METRICS = frozenset(_SATA_WARNING_LABELS) | _NVME_BASELINABLE_METRICS
_MAIL_FORWARD_CANDIDATES = (
    "/usr/libexec/proxmox-mail-forward",
    "/usr/bin/proxmox-mail-forward",
)
_EXCLUDED_DEVICE_PREFIXES = ("loop", "zram", "dm-", "zd")
_SUNDAY = 7

_SATA_ATTRIBUTES = {
    "temperature": ("Temperature_Celsius",),
    "power_on_hours": ("Power_On_Hours",),
    "wear": ("Wear_Leveling_Count", "Media_Wearout_Indicator"),
    "reallocated_sectors": ("Reallocated_Sector_Ct",),
    "pending_sectors": ("Current_Pending_Sector",),
    "offline_uncorrectable": ("Offline_Uncorrectable",),
    "udma_crc_errors": ("UDMA_CRC_Error_Count",),
}

_NVME_LABELS = {
    "temperature": ("Temperature",),
    "available_spare": ("Available Spare",),
    "available_spare_threshold": ("Available Spare Threshold",),
    "percentage_used": ("Percentage Used",),
    "data_units_written": ("Data Units Written",),
    "power_on_hours": ("Power On Hours",),
    "unsafe_shutdowns": ("Unsafe Shutdowns",),
    "media_integrity_errors": ("Media and Data Integrity Errors",),
}


@dataclasses.dataclass(frozen=True)
class Disk:
    """A physical block device returned by lsblk."""

    path: str
    model: str
    size_bytes: int
    serial: str = ""
    rotational: bool | None = None


@dataclasses.dataclass
class DiskReport:
    """Parsed health report for one disk."""

    disk: Disk
    protocol: str
    health: str
    metrics: dict[str, str]
    latest_self_test: str
    warnings: list[str]
    smartctl_exit_status: int
    baselines: dict[str, int] = dataclasses.field(default_factory=dict)
    is_solid_state: bool = False


@dataclasses.dataclass(frozen=True)
class Config:
    """Runtime configuration."""

    log_file: str
    recipient: str
    email_enabled: bool
    self_tests_enabled: bool
    mail_forward_bin: str | None
    now: datetime.datetime
    baselines_file: str | None = None
    email_on_ok: bool = False
    ssd_self_tests_enabled: bool = False

    @property
    def week_number(self) -> int:
        return int(self.now.strftime("%U"))

    @property
    def self_test_type(self) -> str | None:
        if not self.self_tests_enabled or self.now.isoweekday() != _SUNDAY:
            return None
        return "short" if self.week_number % 2 == 1 else "long"


def _parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Report SMART and NVMe health for all physical disks, emailing warnings.",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    parser.add_argument("--version", action="version", version=VERSION)
    parser.add_argument("--log-file", default=_DEFAULT_LOG_FILE)
    parser.add_argument("--recipient", default="root")
    parser.add_argument("--no-email", dest="email_enabled", action="store_false")
    parser.add_argument(
        "--email-on-ok",
        action="store_true",
        help="Also send an email when no warnings are detected.",
    )
    parser.add_argument(
        "--no-self-tests",
        dest="self_tests_enabled",
        action="store_false",
    )
    parser.add_argument(
        "--ssd-self-tests",
        dest="ssd_self_tests_enabled",
        action="store_true",
        help="Also start scheduled SMART self-tests on SSD and NVMe disks.",
    )
    parser.add_argument("--mail-forward-bin", default=None, metavar="PATH")
    parser.add_argument("--baselines-file", default=None, metavar="PATH")
    return parser.parse_args(argv)


def _setup_logging(log_file: str) -> None:
    _LOGGER.setLevel(logging.INFO)
    formatter = logging.Formatter(
        "DISK_HEALTH %(asctime)s [%(levelname)s] %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )
    file_handler = logging.FileHandler(log_file)
    file_handler.setFormatter(formatter)
    _LOGGER.addHandler(file_handler)
    console_handler = logging.StreamHandler(sys.stdout)
    console_handler.setFormatter(formatter)
    _LOGGER.addHandler(console_handler)


def _run(command: Sequence[str]) -> subprocess.CompletedProcess:
    return subprocess.run(
        list(command),
        capture_output=True,
        text=True,
        check=False,
    )


def _human_size(size_bytes: int) -> str:
    value = float(size_bytes)
    for unit in ("B", "KiB", "MiB", "GiB", "TiB", "PiB"):
        if value < 1024 or unit == "PiB":
            return f"{value:.0f} {unit}" if unit == "B" else f"{value:.1f} {unit}"
        value /= 1024
    return f"{size_bytes} B"


def _parse_rotational(value: object) -> bool | None:
    if value is None:
        return None
    if isinstance(value, bool):
        return value
    if isinstance(value, int):
        return bool(value)
    if isinstance(value, str):
        normalized = value.strip().lower()
        if normalized in ("1", "true"):
            return True
        if normalized in ("0", "false"):
            return False
    return None


def list_physical_disks() -> list[Disk]:
    """Enumerate physical disks, excluding virtual and memory-backed devices."""
    result = _run(
        [
            "lsblk",
            "--json",
            "--bytes",
            "--nodeps",
            "--output",
            "NAME,TYPE,MODEL,SIZE,SERIAL,ROTA",
        ],
    )
    if result.returncode != 0:
        raise RuntimeError(f"lsblk failed: {result.stderr.strip()}")
    try:
        devices = json.loads(result.stdout).get("blockdevices", [])
    except (AttributeError, json.JSONDecodeError) as exc:
        raise RuntimeError(f"Could not parse lsblk output: {exc}") from exc

    disks = []
    for device in devices:
        name = str(device.get("name") or "")
        if device.get("type") != "disk":
            continue
        if not name or name.startswith(_EXCLUDED_DEVICE_PREFIXES):
            continue
        try:
            size_bytes = int(device.get("size") or 0)
        except (TypeError, ValueError):
            size_bytes = 0
        disks.append(
            Disk(
                path=f"/dev/{name}",
                model=str(device.get("model") or "Unknown model").strip(),
                size_bytes=size_bytes,
                serial=str(device.get("serial") or "").strip(),
                rotational=_parse_rotational(device.get("rota")),
            ),
        )
    return sorted(disks, key=lambda disk: disk.path)


def load_baselines(path: str | None) -> dict[str, dict[str, int]]:
    """Load per-serial metric baselines from JSON.

    When path is None, loads _DEFAULT_BASELINES_FILE if it exists and returns
    an empty mapping otherwise. An explicit path that is missing or malformed
    raises RuntimeError so misconfiguration does not silently drop alerts.
    """
    resolved_path = path
    if resolved_path is None:
        if not os.path.exists(_DEFAULT_BASELINES_FILE):
            return {}
        resolved_path = _DEFAULT_BASELINES_FILE
    try:
        with open(resolved_path, encoding="utf-8") as handle:
            raw = json.load(handle)
    except (OSError, json.JSONDecodeError) as exc:
        raise RuntimeError(
            f"Could not load baselines from {resolved_path}: {exc}",
        ) from exc

    if not isinstance(raw, dict):
        raise RuntimeError(  # noqa: TRY004
            f"Baselines file {resolved_path} must contain a JSON object",
        )

    baselines: dict[str, dict[str, int]] = {}
    for serial, entries in raw.items():
        normalized_serial = serial.strip()
        if not normalized_serial:
            raise RuntimeError(
                f"Baselines file {resolved_path} has an empty serial key: {serial!r}",
            )
        if normalized_serial in baselines:
            raise RuntimeError(
                f"Baselines file {resolved_path} has duplicate serial key: "
                f"{normalized_serial!r}",
            )
        if not isinstance(entries, dict):
            raise RuntimeError(  # noqa: TRY004
                f"Baselines for serial {serial!r} must be a JSON object",
            )
        disk_baselines: dict[str, int] = {}
        for metric, threshold in entries.items():
            if (
                isinstance(threshold, bool)
                or not isinstance(threshold, int)
                or threshold < 0
            ):
                raise RuntimeError(
                    f"Baseline for {serial}.{metric} must be a non-negative integer",
                )
            if metric not in _BASELINABLE_METRICS:
                _LOGGER.warning(
                    "Ignoring unknown baseline metric %r for serial %s",
                    metric,
                    normalized_serial,
                )
                continue
            disk_baselines[metric] = threshold
        baselines[normalized_serial] = disk_baselines
    return baselines


def _parse_health(output: str) -> str:
    for line in output.splitlines():
        if re.search(r"SMART (?:overall-health|Health Status)", line, re.IGNORECASE):
            return line.split(":", 1)[-1].strip()
    return "SMART not available"


def _parse_sata_attribute(output: str, names: Sequence[str]) -> str | None:
    # Preserve the caller's preference order. In particular,
    # Wear_Leveling_Count should win over Media_Wearout_Indicator when a drive
    # happens to expose both.
    lines = output.splitlines()
    for name in names:
        for line in lines:
            fields = line.split()
            if len(fields) >= 10 and fields[1] == name:
                return fields[9]
    return None


def parse_sata_metrics(output: str) -> dict[str, str]:
    """Parse every SATA metric exposed by the upstream disk-health tool."""
    metrics = {}
    for key, names in _SATA_ATTRIBUTES.items():
        value = _parse_sata_attribute(output, names)
        if value is not None:
            metrics[key] = value
    return metrics


def parse_nvme_metrics(output: str) -> dict[str, str]:
    """Parse every NVMe metric exposed by the upstream disk-health tool."""
    metrics = {}
    for line in output.splitlines():
        if ":" not in line:
            continue
        label, value = (part.strip() for part in line.split(":", 1))
        for key, labels in _NVME_LABELS.items():
            if label in labels and key not in metrics:
                metrics[key] = value
    return metrics


def _latest_self_test(output: str) -> str:
    for line in output.splitlines():
        stripped = line.strip()
        if stripped.startswith(("# 1", "#1")):
            return " ".join(stripped.split())
    lowered = output.lower()
    if "no self-tests have been logged" in lowered:
        return "No self-tests have been logged"
    if "not supported" in lowered or not output.strip():
        return "Self-test log unavailable"
    return "No completed self-test entry found"


def _integer(value: str | None) -> int | None:
    if value is None:
        return None
    match = re.search(r"[\d,]+", value)
    if not match:
        return None
    try:
        return int(match.group().replace(",", ""))
    except ValueError:
        return None


def _percent(value: str | None) -> int | None:
    return _integer(value)


def _smart_available(health: str) -> bool:
    return health.upper() != "SMART NOT AVAILABLE"


def _is_solid_state(disk: Disk, protocol: str, smart_output: str) -> bool:
    """Return True when the device is an NVMe or SATA solid-state drive."""
    if protocol == "NVMe" or disk.rotational is False:
        return True
    return bool(
        re.search(
            r"^\s*Rotation Rate:\s*Solid State Device\b",
            smart_output,
            re.IGNORECASE | re.MULTILINE,
        ),
    )


def _metric_warnings(
    protocol: str,
    metrics: dict[str, str],
    baselines: Mapping[str, int] | None = None,
) -> list[str]:
    baseline_map = baselines or {}
    warnings = []
    valid_metrics = (
        _NVME_BASELINABLE_METRICS
        if protocol == "NVMe"
        else frozenset(_SATA_WARNING_LABELS)
    )
    for key in sorted(baseline_map):
        if key not in valid_metrics:
            warnings.append(
                f"Baseline metric '{key}' does not apply to {protocol} disk",
            )
    if protocol == "NVMe":
        media_errors = _integer(metrics.get("media_integrity_errors"))
        used = _percent(metrics.get("percentage_used"))
        spare = _percent(metrics.get("available_spare"))
        threshold = _percent(metrics.get("available_spare_threshold"))
        media_baseline = baseline_map.get("media_integrity_errors", 0)
        if media_errors is not None and media_errors > media_baseline:
            suffix = f" (baseline: {media_baseline})" if media_baseline > 0 else ""
            warnings.append(f"Media/data-integrity errors: {media_errors}{suffix}")
        if used is not None and used >= 100:
            warnings.append(f"Percentage used is {used}%")
        if spare is not None and threshold is not None and spare <= threshold:
            warnings.append(
                f"Available spare {spare}% is at/below threshold {threshold}%",
            )
    else:
        for key, label in _SATA_WARNING_LABELS.items():
            value = _integer(metrics.get(key))
            baseline = baseline_map.get(key, 0)
            if value is not None and value > baseline:
                suffix = f" (baseline: {baseline})" if baseline > 0 else ""
                warnings.append(f"{label}: {value}{suffix}")
    return warnings


def inspect_disk(
    disk: Disk,
    baselines: Mapping[str, int] | None = None,
) -> DiskReport:
    """Collect health, attributes, and self-test state for one disk."""
    disk_baselines = dict(baselines) if baselines else {}
    smart = _run(["smartctl", "-a", disk.path])
    output = "\n".join(part for part in (smart.stdout, smart.stderr) if part)
    protocol = (
        "NVMe" if disk.path.startswith("/dev/nvme") or "NVMe" in output else "SATA"
    )
    metrics = (
        parse_nvme_metrics(output) if protocol == "NVMe" else parse_sata_metrics(output)
    )
    health = _parse_health(output)
    self_test = _run(["smartctl", "-l", "selftest", disk.path])
    warnings = _metric_warnings(protocol, metrics, disk_baselines)
    # A device that exposes no SMART at all -- USB flash drives behind a bridge
    # with no SAT passthrough, for instance -- is not a failing device, so it
    # must not warn. Only a drive that reports a health verdict *and* fails it
    # does. The report still lists the disk with "SMART not available".
    if _smart_available(health) and health.upper() not in ("PASSED", "OK"):
        warnings.append(f"Overall SMART health: {health}")
    # smartctl uses bits 3-7 for failing health, prefail/past-threshold
    # attributes, error-log entries, and self-test errors.
    if smart.returncode & 0xF8:
        warnings.append(f"smartctl failure flags: 0x{smart.returncode & 0xF8:02x}")
    return DiskReport(
        disk=disk,
        protocol=protocol,
        health=health,
        metrics=metrics,
        latest_self_test=_latest_self_test(self_test.stdout),
        warnings=warnings,
        smartctl_exit_status=smart.returncode,
        baselines=disk_baselines,
        is_solid_state=_is_solid_state(disk, protocol, output),
    )


def _format_metric(label: str, value: str | None, baseline: int = 0) -> str:
    display = value if value is not None else "Unavailable"
    suffix = f" (baseline: {baseline})" if baseline > 0 else ""
    return f"  {label}: {display}{suffix}"


def format_report(report: DiskReport) -> str:
    """Format one report with all upstream disk-health metrics."""
    lines = [
        "=" * 68,
        (
            f"{report.disk.path} | {_human_size(report.disk.size_bytes)} | "
            f"{report.disk.model} | {report.protocol}"
        ),
        "=" * 68,
    ]
    if report.disk.serial:
        lines.append(f"  Serial: {report.disk.serial}")
    lines.extend(
        [
            f"  Health: {report.health}",
            f"  Latest Self-Test: {report.latest_self_test}",
        ],
    )
    if report.protocol == "NVMe":
        labels = (
            ("temperature", "Temperature"),
            ("available_spare", "Available Spare"),
            ("available_spare_threshold", "Available Spare Threshold"),
            ("percentage_used", "Percentage Used"),
            ("data_units_written", "Data Units Written"),
            ("power_on_hours", "Power On Hours"),
            ("unsafe_shutdowns", "Unsafe Shutdowns"),
            ("media_integrity_errors", "Media/Data Integrity Errors"),
        )
    else:
        labels = (
            ("temperature", "Temperature"),
            ("power_on_hours", "Power On Hours"),
            ("wear", "Wear Leveling/Wearout"),
            ("reallocated_sectors", "Reallocated Sectors"),
            ("pending_sectors", "Pending Sectors"),
            ("offline_uncorrectable", "Offline Uncorrectable"),
            ("udma_crc_errors", "UDMA CRC Errors"),
        )
    lines.extend(
        _format_metric(label, report.metrics.get(key), report.baselines.get(key, 0))
        for key, label in labels
    )
    if report.warnings:
        lines.append("  WARNINGS:")
        lines.extend(f"    - {warning}" for warning in report.warnings)
    else:
        lines.append("  Indicators: OK")
    return "\n".join(lines)


def _find_mail_forward(explicit: str | None) -> str | None:
    if explicit:
        return explicit if os.path.exists(explicit) else None
    return next(
        (path for path in _MAIL_FORWARD_CANDIDATES if os.path.exists(path)),
        None,
    )


def send_email(config: Config, subject: str, body: str) -> bool:
    if not config.email_enabled:
        _LOGGER.info("Email disabled; report was not sent")
        return True
    mail_forward = _find_mail_forward(config.mail_forward_bin)
    if mail_forward is None:
        _LOGGER.error("proxmox-mail-forward was not found; report cannot be sent")
        return False
    message = email.message.EmailMessage()
    message["Subject"] = subject
    message["From"] = f"{socket.gethostname()}-disk-health"
    message["To"] = config.recipient
    message.set_content(body)
    result = subprocess.run(
        [mail_forward],
        input=message.as_bytes(),
        capture_output=True,
        check=False,
    )
    if result.returncode != 0:
        _LOGGER.error(
            "proxmox-mail-forward failed (%s): %s",
            result.returncode,
            result.stderr.decode(errors="replace").strip(),
        )
        return False
    return True


def start_self_tests(disks: Sequence[Disk], test_type: str | None) -> list[str]:
    if test_type is None:
        return []
    messages = []
    for disk in disks:
        result = _run(["smartctl", "-t", test_type, disk.path])
        if result.returncode & 0x03:
            messages.append(f"{disk.path}: failed to start {test_type} self-test")
        else:
            messages.append(f"{disk.path}: started {test_type} self-test")
    return messages


def schedule_self_tests(
    reports: Sequence[DiskReport],
    test_type: str | None,
    *,
    include_ssd: bool = False,
) -> list[str]:
    if test_type is None:
        return []
    messages: list[str] = []
    for report in reports:
        if not _smart_available(report.health):
            continue
        if report.is_solid_state and not include_ssd:
            messages.append(
                f"{report.disk.path}: skipped {test_type} self-test (SSD/NVMe)",
            )
            continue
        messages.extend(start_self_tests([report.disk], test_type))
    return messages


def run(config: Config) -> int:
    report_warnings: list[str] = []
    try:
        baselines = load_baselines(config.baselines_file)
    except RuntimeError as exc:
        _LOGGER.error("%s", exc)
        baselines = {}
        report_warnings.append(
            f"Baselines not loaded ({exc}); checking all disks without baselines",
        )
    try:
        disks = list_physical_disks()
    except RuntimeError as exc:
        _LOGGER.error("%s", exc)
        return 1
    if not disks:
        _LOGGER.warning("No physical disks found")
        return 0

    reports = [
        inspect_disk(disk, baselines.get(disk.serial) if disk.serial else None)
        for disk in disks
    ]
    test_messages = schedule_self_tests(
        reports,
        config.self_test_type,
        include_ssd=config.ssd_self_tests_enabled,
    )
    warning_count = len(report_warnings) + sum(
        len(report.warnings) for report in reports
    )
    header = (
        f"Disk health report for {socket.gethostname()} at "
        f"{config.now.isoformat(timespec='seconds')}\n"
        f"Disks: {len(reports)}; warnings: {warning_count}\n"
    )
    if report_warnings:
        header += (
            "\nConfiguration warnings:\n"
            + "\n".join(f"  - {warning}" for warning in report_warnings)
            + "\n"
        )
    if test_messages:
        header += "\nScheduled self-tests:\n" + "\n".join(test_messages) + "\n"
    body = header + "\n" + "\n\n".join(format_report(report) for report in reports)
    for line in body.splitlines():
        _LOGGER.warning(line) if warning_count else _LOGGER.info(line)
    if warning_count == 0 and not config.email_on_ok:
        _LOGGER.info("No warnings detected; skipping OK email")
        return 0
    status = "WARNING" if warning_count else "OK"
    subject = f"[Disk Health] {status} on {socket.gethostname()}"
    return 0 if send_email(config, subject, body) else 1


def main(argv: Sequence[str] | None = None) -> int:
    args = _parse_args(argv)
    _setup_logging(args.log_file)
    config = Config(
        log_file=args.log_file,
        recipient=args.recipient,
        email_enabled=args.email_enabled,
        self_tests_enabled=args.self_tests_enabled,
        mail_forward_bin=args.mail_forward_bin,
        now=datetime.datetime.now(),
        baselines_file=args.baselines_file,
        email_on_ok=args.email_on_ok,
        ssd_self_tests_enabled=args.ssd_self_tests_enabled,
    )
    return run(config)


if __name__ == "__main__":
    sys.exit(main())
