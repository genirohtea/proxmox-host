#!/usr/bin/env python3
"""Publish Proxmox host compute and per-VM/LXC cgroup v2 PSI metrics.

Reads kernel sysfs/cgroup/debugfs/SMBIOS interfaces read-only and atomically
writes a Prometheus textfile for Grafana Alloy's embedded node_exporter
textfile collector:

  * Per-VM (qemu) and per-LXC (lxc) Pressure Stall Information (CPU, memory,
    and I/O) from cgroup v2 ``*.pressure`` counters.
  * Physical host GPU metrics (Intel i915/xe including SR-IOV PFs, AMD amdgpu,
    and optional NVIDIA via nvidia-smi): idle residency / utilization, clock
    frequency, power/energy, temperature, VRAM, SR-IOV VFs, and render clients.
  * Host CPU frequency & governor (``cpufreq`` with ``/proc/cpuinfo`` fallback),
    CPU temperature (``coretemp``/``k10temp``/``zenpower``/``x86_pkg_temp``),
    core C-state residency (``cpuidle``), Intel package C-state residency
    (``pmc_core``), host power/energy (root-readable RAPL ``powercap`` domains
    and non-GPU ``hwmon`` power/energy sensors), and populated DRAM speed and
    capacity (SMBIOS Type 17 via ``dmidecode``).

Pure Python standard library; safe to run on a 15s systemd timer.
"""

from __future__ import annotations

import argparse
import dataclasses
import datetime
import os
import re
import shutil
import subprocess
import sys
from collections.abc import Sequence

_DEFAULT_CGROUP_ROOT = "/sys/fs/cgroup"
_DEFAULT_PVE_CONFIG_ROOT = "/etc/pve/local"
_DEFAULT_SYS_DRM_ROOT = "/sys/class/drm"
_DEFAULT_SYS_CPU_ROOT = "/sys/devices/system/cpu"
_DEFAULT_SYS_HWMON_ROOT = "/sys/class/hwmon"
_DEFAULT_SYS_THERMAL_ROOT = "/sys/class/thermal"
_DEFAULT_SYS_POWERCAP_ROOT = "/sys/class/powercap"
_DEFAULT_PMC_CORE_ROOT = "/sys/kernel/debug/pmc_core"
_DEFAULT_PROC_ROOT = "/proc"
_DEFAULT_PROMETHEUS_FILE = (
    "/var/lib/node_exporter/textfile_collector/proxmox_compute.prom"
)

# Virtual or BMC 2D display adapters that are not compute/transcode GPUs.
_IGNORED_DRM_DRIVERS = frozenset(
    {
        "ast",
        "bochs",
        "cirrus",
        "efifb",
        "mgag200",
        "qxl",
        "simpledrm",
        "vboxvideo",
        "vesafb",
        "virtio-pci",
        "virtio_gpu",
        "vmwgfx",
    },
)
_CPU_TEMP_HWMON_DRIVERS = frozenset(
    {
        "coretemp",
        "cpu_thermal",
        "k10temp",
        "soc_thermal",
        "zenpower",
        "zenpower3",
    },
)
_CPU_THERMAL_ZONE_TYPES = frozenset({"cpu-thermal", "x86_pkg_temp"})
_GPU_HWMON_DRIVERS = frozenset({"amdgpu", "i915", "nouveau", "radeon", "xe"})
_SIZE_UNIT_BYTES = {
    "kb": 1024,
    "kib": 1024,
    "mb": 1024**2,
    "mib": 1024**2,
    "gb": 1024**3,
    "gib": 1024**3,
    "tb": 1024**4,
    "tib": 1024**4,
    "pb": 1024**5,
    "pib": 1024**5,
}
_DMIDECODE_UNKNOWN_VALUES = frozenset(
    {
        "",
        "no module installed",
        "none",
        "not installed",
        "not provided",
        "not specified",
        "unknown",
    },
)

_CARD_RE = re.compile(r"^card(\d+)$")
_RENDER_RE = re.compile(r"^render[D](\d+)$")
_QEMU_SCOPE_RE = re.compile(r"^(\d+)\.scope$")
_LXC_DIR_RE = re.compile(r"^(\d+)$")
_PRESSURE_TOTAL_RE = re.compile(r"\btotal=(\d+)\b")
_CPU_DIR_RE = re.compile(r"^cpu(\d+)$")
_CPUIDLE_STATE_RE = re.compile(r"^state(\d+)$")
_TEMP_INPUT_RE = re.compile(r"^temp(\d+)_input$")
_POWER_SENSOR_RE = re.compile(r"^power(\d+)_(average|input)$")
_ENERGY_SENSOR_RE = re.compile(r"^energy(\d+)_input$")
_PACKAGE_CSTATE_RE = re.compile(
    r"^Package\s+(C\d+\w*)\s*:\s*(0x[0-9a-fA-F]+|\d+)\b",
    re.IGNORECASE,
)
_DMIDECODE_SPEED_RE = re.compile(r"^(\d+)\s*(?:MT/s|MHz)\b", re.IGNORECASE)
_DMIDECODE_SIZE_RE = re.compile(r"^(\d+(?:\.\d+)?)\s*([KMGTP]i?B)\b", re.IGNORECASE)


@dataclasses.dataclass(frozen=True)
class GuestPressure:
    """Cumulative PSI counters (seconds) for one running Proxmox guest."""

    vmid: str
    guest_type: str  # "qemu" or "lxc"
    name: str
    cpu_waiting_seconds: float | None = None
    cpu_stalled_seconds: float | None = None
    memory_waiting_seconds: float | None = None
    memory_stalled_seconds: float | None = None
    io_waiting_seconds: float | None = None
    io_stalled_seconds: float | None = None

    @property
    def guest_id(self) -> str:
        return f"{self.guest_type}/{self.vmid}"


@dataclasses.dataclass(frozen=True)
class GpuMetrics:
    """Host-level GPU telemetry for one physical GPU / SR-IOV PF."""

    card: str
    driver: str
    pci_slot: str
    render_node: str = ""
    utilization_ratio: float | None = None
    idle_residency_seconds: float | None = None
    frequency_actual_hertz: float | None = None
    frequency_max_hertz: float | None = None
    temperature_celsius: float | None = None
    power_watts: float | None = None
    power_limit_watts: float | None = None
    energy_joules_total: float | None = None
    memory_used_bytes: int | None = None
    memory_total_bytes: int | None = None
    sriov_vfs_configured: int | None = None
    sriov_vfs_total: int | None = None
    render_clients: int | None = None


@dataclasses.dataclass(frozen=True)
class CpuFrequency:
    """Frequency and scaling governor telemetry for one logical CPU."""

    cpu: str
    frequency_hertz: float | None = None
    min_hertz: float | None = None
    max_hertz: float | None = None
    governor: str = ""
    driver: str = ""


@dataclasses.dataclass(frozen=True)
class CpuTemperature:
    """CPU thermal sensor reading from hwmon or thermal_zone."""

    hwmon: str
    chip: str
    sensor: str
    label: str
    temperature_celsius: float
    max_celsius: float | None = None
    crit_celsius: float | None = None


@dataclasses.dataclass(frozen=True)
class CpuCstate:
    """Core C-state idle residency counter for one logical CPU."""

    cpu: str
    state: str
    residency_seconds: float | None = None
    entries: int | None = None


@dataclasses.dataclass(frozen=True)
class PackageCstate:
    """Package C-state hardware residency ticks from intel_pmc_core."""

    state: str
    ticks: int


@dataclasses.dataclass(frozen=True)
class HostPowerMetric:
    """Host-level power/energy telemetry from RAPL powercap or hwmon."""

    source: str
    zone: str
    name: str
    energy_joules_total: float | None = None
    power_watts: float | None = None
    power_limit_watts: float | None = None


@dataclasses.dataclass(frozen=True)
class DramModule:
    """Populated DIMM speed and capacity from SMBIOS Type 17."""

    locator: str
    bank_locator: str
    memory_type: str
    configured_speed_mts: int | None = None
    rated_speed_mts: int | None = None
    size_bytes: int | None = None


def _read_text(path: str) -> str | None:
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as handle:
            return handle.read().strip()
    except OSError:
        return None


def _read_int(path: str) -> int | None:
    raw = _read_text(path)
    if raw is None:
        return None
    try:
        return int(raw)
    except ValueError:
        return None


def _read_float(path: str) -> float | None:
    raw = _read_text(path)
    if raw is None:
        return None
    try:
        return float(raw)
    except ValueError:
        return None


def _first_float(paths: Sequence[str]) -> float | None:
    for path in paths:
        val = _read_float(path)
        if val is not None:
            return val
    return None


def _first_int(paths: Sequence[str]) -> int | None:
    for path in paths:
        val = _read_int(path)
        if val is not None:
            return val
    return None


def parse_pressure_file(content: str) -> tuple[float | None, float | None]:
    """Parse Linux PSI file into ``(some_seconds, full_seconds)``."""
    some_seconds: float | None = None
    full_seconds: float | None = None
    for raw_line in content.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        match = _PRESSURE_TOTAL_RE.search(line)
        if not match:
            continue
        seconds = int(match.group(1)) / 1_000_000.0
        if line.startswith("some "):
            some_seconds = seconds
        elif line.startswith("full "):
            full_seconds = seconds
    return some_seconds, full_seconds


def resolve_guest_name(
    pve_config_root: str,
    guest_type: str,
    vmid: str,
) -> str:
    """Resolve a Proxmox VM or LXC display name from ``/etc/pve/local``."""
    if guest_type == "qemu":
        conf_path = os.path.join(pve_config_root, "qemu-server", f"{vmid}.conf")
        key_prefix = "name:"
        fallback = f"vm-{vmid}"
    else:
        conf_path = os.path.join(pve_config_root, "lxc", f"{vmid}.conf")
        key_prefix = "hostname:"
        fallback = f"ct-{vmid}"

    text = _read_text(conf_path)
    if not text:
        return fallback
    for raw_line in text.splitlines():
        stripped = raw_line.strip()
        if stripped.startswith("["):
            # Stop before snapshot config sections.
            break
        if stripped.startswith(key_prefix):
            value = stripped[len(key_prefix) :].strip()
            if value:
                return value
    return fallback


def collect_guest_pressure(
    cgroup_root: str = _DEFAULT_CGROUP_ROOT,
    pve_config_root: str = _DEFAULT_PVE_CONFIG_ROOT,
) -> list[GuestPressure]:
    """Collect cgroup v2 PSI counters for running QEMU VMs and LXC containers."""
    candidates: dict[tuple[str, str], str] = {}

    qemu_slice = os.path.join(cgroup_root, "qemu.slice")
    if os.path.isdir(qemu_slice):
        for entry in sorted(os.listdir(qemu_slice)):
            match = _QEMU_SCOPE_RE.match(entry)
            if not match:
                continue
            path = os.path.join(qemu_slice, entry)
            if os.path.isdir(path):
                candidates[("qemu", match.group(1))] = path

    lxc_root = os.path.join(cgroup_root, "lxc")
    if os.path.isdir(lxc_root):
        for entry in sorted(os.listdir(lxc_root)):
            match = _LXC_DIR_RE.match(entry)
            if not match:
                continue
            path = os.path.join(lxc_root, entry)
            if os.path.isdir(path):
                candidates[("lxc", match.group(1))] = path

    lxc_slice = os.path.join(cgroup_root, "lxc.slice")
    if os.path.isdir(lxc_slice):
        for entry in sorted(os.listdir(lxc_slice)):
            match = _QEMU_SCOPE_RE.match(entry)
            if not match:
                continue
            key = ("lxc", match.group(1))
            path = os.path.join(lxc_slice, entry)
            if key not in candidates and os.path.isdir(path):
                candidates[key] = path

    results: list[GuestPressure] = []
    for (guest_type, vmid), cg_dir in sorted(
        candidates.items(),
        key=lambda item: (item[0][0], int(item[0][1])),
    ):
        cpu_text = _read_text(os.path.join(cg_dir, "cpu.pressure"))
        mem_text = _read_text(os.path.join(cg_dir, "memory.pressure"))
        io_text = _read_text(os.path.join(cg_dir, "io.pressure"))
        if cpu_text is None and mem_text is None and io_text is None:
            continue

        cpu_some, cpu_full = parse_pressure_file(cpu_text) if cpu_text else (None, None)
        mem_some, mem_full = parse_pressure_file(mem_text) if mem_text else (None, None)
        io_some, io_full = parse_pressure_file(io_text) if io_text else (None, None)

        results.append(
            GuestPressure(
                vmid=vmid,
                guest_type=guest_type,
                name=resolve_guest_name(pve_config_root, guest_type, vmid),
                cpu_waiting_seconds=cpu_some,
                cpu_stalled_seconds=cpu_full,
                memory_waiting_seconds=mem_some,
                memory_stalled_seconds=mem_full,
                io_waiting_seconds=io_some,
                io_stalled_seconds=io_full,
            ),
        )
    return results


def _count_render_clients(proc_root: str, render_node_path: str) -> int:
    """Count distinct processes currently holding ``render_node_path`` open."""
    if not render_node_path or not os.path.isdir(proc_root):
        return 0
    pids = set()
    try:
        entries = os.listdir(proc_root)
    except OSError:
        return 0
    for pid in entries:
        if not pid.isdigit():
            continue
        fd_dir = os.path.join(proc_root, pid, "fd")
        try:
            fds = os.listdir(fd_dir)
        except OSError:
            continue
        for fd_name in fds:
            try:
                target = os.readlink(os.path.join(fd_dir, fd_name))
            except OSError:
                continue
            if target == render_node_path:
                pids.add(pid)
                break
    return len(pids)


def _map_device_to_render_node(sys_drm_root: str) -> dict[str, str]:
    """Map resolved ``card/device`` realpaths to DRM ``/dev/dri/render*`` paths."""
    mapping: dict[str, str] = {}
    if not os.path.isdir(sys_drm_root):
        return mapping
    for entry in sorted(os.listdir(sys_drm_root)):
        if not _RENDER_RE.match(entry):
            continue
        dev_link = os.path.join(sys_drm_root, entry, "device")
        if os.path.exists(dev_link):
            mapping[os.path.realpath(dev_link)] = f"/dev/dri/{entry}"
    return mapping


def _read_gpu_hwmon(
    device_dir: str,
) -> tuple[float | None, float | None, float | None, float | None]:
    """Read (temp_c, power_w, power_limit_w, energy_j) from device hwmon."""
    hwmon_root = os.path.join(device_dir, "hwmon")
    if not os.path.isdir(hwmon_root):
        return None, None, None, None

    temp_c: float | None = None
    power_w: float | None = None
    power_limit_w: float | None = None
    energy_j: float | None = None

    for entry in sorted(os.listdir(hwmon_root)):
        hwmon_dir = os.path.join(hwmon_root, entry)
        if not os.path.isdir(hwmon_dir):
            continue
        if temp_c is None:
            raw_temp = _read_float(os.path.join(hwmon_dir, "temp1_input"))
            if raw_temp is not None:
                temp_c = raw_temp / 1000.0
        if power_w is None:
            raw_power = _first_float(
                [
                    os.path.join(hwmon_dir, "power1_average"),
                    os.path.join(hwmon_dir, "power1_input"),
                ],
            )
            if raw_power is not None:
                power_w = raw_power / 1_000_000.0
        if power_limit_w is None:
            raw_cap = _first_float(
                [
                    os.path.join(hwmon_dir, "power1_cap"),
                    os.path.join(hwmon_dir, "power1_max"),
                ],
            )
            if raw_cap is not None:
                power_limit_w = raw_cap / 1_000_000.0
        if energy_j is None:
            raw_energy = _read_float(os.path.join(hwmon_dir, "energy1_input"))
            if raw_energy is not None:
                energy_j = raw_energy / 1_000_000.0
    return temp_c, power_w, power_limit_w, energy_j


def _collect_nvidia_smi_gpus(existing_slots: Sequence[str]) -> list[GpuMetrics]:
    """Collect GPU metrics via nvidia-smi when NVIDIA proprietary driver is used."""
    nvidia_smi = shutil.which("nvidia-smi")
    if not nvidia_smi:
        return []
    result = subprocess.run(
        [
            nvidia_smi,
            "--query-gpu=index,pci.bus_id,utilization.gpu,memory.used,memory.total,temperature.gpu,power.draw,power.limit,clocks.current.graphics,clocks.max.graphics",
            "--format=csv,noheader,nounits",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode != 0:
        return []

    existing = {slot.lower() for slot in existing_slots}
    gpus: list[GpuMetrics] = []
    for raw_line in result.stdout.splitlines():
        parts = [field.strip() for field in raw_line.split(",")]
        if len(parts) < 10:
            continue
        index, bus_id = parts[0], parts[1].lower()
        # Normalize 00000000:01:00.0 -> 0000:01:00.0
        if bus_id.startswith("00000000:"):
            bus_id = bus_id[4:]
        if bus_id in existing:
            continue

        def _opt_float(token: str) -> float | None:
            if not token or token in ("N/A", "[N/A]", "[Not Supported]"):
                return None
            try:
                return float(token)
            except ValueError:
                return None

        util_pct = _opt_float(parts[2])
        mem_used_mib = _opt_float(parts[3])
        mem_total_mib = _opt_float(parts[4])
        temp_c = _opt_float(parts[5])
        power_w = _opt_float(parts[6])
        power_limit_w = _opt_float(parts[7])
        cur_mhz = _opt_float(parts[8])
        max_mhz = _opt_float(parts[9])

        gpus.append(
            GpuMetrics(
                card=f"nvidia{index}",
                driver="nvidia",
                pci_slot=bus_id,
                utilization_ratio=util_pct / 100.0 if util_pct is not None else None,
                frequency_actual_hertz=(
                    cur_mhz * 1_000_000.0 if cur_mhz is not None else None
                ),
                frequency_max_hertz=(
                    max_mhz * 1_000_000.0 if max_mhz is not None else None
                ),
                temperature_celsius=temp_c,
                power_watts=power_w,
                power_limit_watts=power_limit_w,
                memory_used_bytes=(
                    int(mem_used_mib * 1024 * 1024)
                    if mem_used_mib is not None
                    else None
                ),
                memory_total_bytes=(
                    int(mem_total_mib * 1024 * 1024)
                    if mem_total_mib is not None
                    else None
                ),
            ),
        )
    return gpus


def collect_gpu_metrics(
    sys_drm_root: str = _DEFAULT_SYS_DRM_ROOT,
    proc_root: str = _DEFAULT_PROC_ROOT,
    include_nvidia_smi: bool = True,
) -> list[GpuMetrics]:
    """Collect physical GPU metrics from ``/sys/class/drm`` (and optional nvidia-smi)."""
    gpus: list[GpuMetrics] = []
    seen_slots: list[str] = []
    render_by_device = _map_device_to_render_node(sys_drm_root)

    if os.path.isdir(sys_drm_root):
        for entry in sorted(os.listdir(sys_drm_root)):
            if not _CARD_RE.match(entry):
                continue
            card_dir = os.path.join(sys_drm_root, entry)
            device_dir = os.path.join(card_dir, "device")
            if not os.path.isdir(device_dir):
                continue

            # Skip SR-IOV virtual functions; report physical GPU / PF once.
            if os.path.exists(os.path.join(device_dir, "physfn")):
                continue

            driver_link = os.path.join(device_dir, "driver")
            driver = (
                os.path.basename(os.path.realpath(driver_link))
                if os.path.exists(driver_link)
                else "unknown"
            )
            if driver in _IGNORED_DRM_DRIVERS:
                continue

            device_real = os.path.realpath(device_dir)
            pci_slot = os.path.basename(device_real)
            render_node = render_by_device.get(device_real, "")

            # Frequency (MHz -> Hz on Intel i915/xe; Hz on amdgpu hwmon).
            act_mhz = _first_float(
                [
                    os.path.join(card_dir, "gt", "gt0", "rps_act_freq_mhz"),
                    os.path.join(card_dir, "gt_act_freq_mhz"),
                    os.path.join(device_dir, "tile0", "gt0", "freq0", "act_freq"),
                ],
            )
            max_mhz = _first_float(
                [
                    os.path.join(card_dir, "gt", "gt0", "rps_max_freq_mhz"),
                    os.path.join(card_dir, "gt_max_freq_mhz"),
                    os.path.join(card_dir, "gt_RP0_freq_mhz"),
                    os.path.join(device_dir, "tile0", "gt0", "freq0", "max_freq"),
                ],
            )
            freq_act_hz = act_mhz * 1_000_000.0 if act_mhz is not None else None
            freq_max_hz = max_mhz * 1_000_000.0 if max_mhz is not None else None

            # Idle residency counter (ms -> seconds) for Intel i915 RC6 / xe gtidle.
            idle_ms = _first_float(
                [
                    os.path.join(card_dir, "gt", "gt0", "rc6_residency_ms"),
                    os.path.join(card_dir, "power", "rc6_residency_ms"),
                    os.path.join(
                        device_dir,
                        "tile0",
                        "gt0",
                        "gtidle",
                        "idle_residency_ms",
                    ),
                ],
            )
            idle_seconds = idle_ms / 1000.0 if idle_ms is not None else None

            # Direct utilization gauge (amdgpu).
            busy_pct = _read_float(os.path.join(device_dir, "gpu_busy_percent"))
            util_ratio = busy_pct / 100.0 if busy_pct is not None else None

            # VRAM usage (amdgpu).
            vram_used = _read_int(os.path.join(device_dir, "mem_info_vram_used"))
            vram_total = _read_int(os.path.join(device_dir, "mem_info_vram_total"))

            # SR-IOV VF counts.
            sriov_numvfs = _read_int(os.path.join(device_dir, "sriov_numvfs"))
            sriov_totalvfs = _read_int(os.path.join(device_dir, "sriov_totalvfs"))

            temp_c, power_w, power_limit_w, energy_j = _read_gpu_hwmon(device_dir)
            render_clients = (
                _count_render_clients(proc_root, render_node) if render_node else None
            )

            seen_slots.append(pci_slot)
            gpus.append(
                GpuMetrics(
                    card=entry,
                    driver=driver,
                    pci_slot=pci_slot,
                    render_node=render_node,
                    utilization_ratio=util_ratio,
                    idle_residency_seconds=idle_seconds,
                    frequency_actual_hertz=freq_act_hz,
                    frequency_max_hertz=freq_max_hz,
                    temperature_celsius=temp_c,
                    power_watts=power_w,
                    power_limit_watts=power_limit_w,
                    energy_joules_total=energy_j,
                    memory_used_bytes=vram_used,
                    memory_total_bytes=vram_total,
                    sriov_vfs_configured=sriov_numvfs,
                    sriov_vfs_total=sriov_totalvfs,
                    render_clients=render_clients,
                ),
            )

    if include_nvidia_smi:
        gpus.extend(_collect_nvidia_smi_gpus(seen_slots))

    return gpus


def _iter_cpu_dirs(sys_cpu_root: str) -> list[tuple[str, str]]:
    """Return ``[(cpu_id, cpu_dir), ...]`` sorted numerically by CPU index."""
    if not os.path.isdir(sys_cpu_root):
        return []
    cpus: list[tuple[int, str, str]] = []
    for entry in os.listdir(sys_cpu_root):
        match = _CPU_DIR_RE.match(entry)
        if not match:
            continue
        path = os.path.join(sys_cpu_root, entry)
        if os.path.isdir(path):
            cpus.append((int(match.group(1)), match.group(1), path))
    cpus.sort(key=lambda item: item[0])
    return [(cpu_id, path) for _, cpu_id, path in cpus]


def _collect_cpuinfo_frequencies(proc_root: str) -> list[CpuFrequency]:
    """Fallback CPU frequency parser reading ``cpu MHz`` from ``/proc/cpuinfo``."""
    text = _read_text(os.path.join(proc_root, "cpuinfo"))
    if not text:
        return []
    results: list[CpuFrequency] = []
    current_cpu: str | None = None
    current_mhz: float | None = None

    def _flush() -> None:
        if current_cpu is not None and current_mhz is not None:
            results.append(
                CpuFrequency(
                    cpu=current_cpu,
                    frequency_hertz=current_mhz * 1_000_000.0,
                ),
            )

    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line:
            _flush()
            current_cpu = None
            current_mhz = None
            continue
        key, sep, value = line.partition(":")
        if not sep:
            continue
        key_norm = key.strip().lower()
        val_norm = value.strip()
        if key_norm == "processor":
            if current_cpu is not None:
                _flush()
                current_mhz = None
            current_cpu = val_norm
        elif key_norm == "cpu mhz":
            try:
                current_mhz = float(val_norm)
            except ValueError:
                current_mhz = None
    _flush()
    return results


def collect_cpu_frequencies(
    sys_cpu_root: str = _DEFAULT_SYS_CPU_ROOT,
    proc_root: str = _DEFAULT_PROC_ROOT,
) -> list[CpuFrequency]:
    """Collect per-CPU frequency and governor from sysfs cpufreq or /proc/cpuinfo."""
    results: list[CpuFrequency] = []
    for cpu_id, cpu_dir in _iter_cpu_dirs(sys_cpu_root):
        cpufreq_dir = os.path.join(cpu_dir, "cpufreq")
        if not os.path.isdir(cpufreq_dir):
            continue
        # cpuinfo_cur_freq is 0400 root:root and reflects actual hardware clock
        # on drivers where scaling_cur_freq only tracks the target frequency.
        cur_khz = _first_float(
            [
                os.path.join(cpufreq_dir, "cpuinfo_cur_freq"),
                os.path.join(cpufreq_dir, "scaling_cur_freq"),
            ],
        )
        min_khz = _first_float(
            [
                os.path.join(cpufreq_dir, "scaling_min_freq"),
                os.path.join(cpufreq_dir, "cpuinfo_min_freq"),
            ],
        )
        max_khz = _first_float(
            [
                os.path.join(cpufreq_dir, "scaling_max_freq"),
                os.path.join(cpufreq_dir, "cpuinfo_max_freq"),
            ],
        )
        governor = _read_text(os.path.join(cpufreq_dir, "scaling_governor")) or ""
        driver = _read_text(os.path.join(cpufreq_dir, "scaling_driver")) or ""
        if cur_khz is None and min_khz is None and max_khz is None and not governor:
            continue
        results.append(
            CpuFrequency(
                cpu=cpu_id,
                frequency_hertz=cur_khz * 1000.0 if cur_khz is not None else None,
                min_hertz=min_khz * 1000.0 if min_khz is not None else None,
                max_hertz=max_khz * 1000.0 if max_khz is not None else None,
                governor=governor,
                driver=driver,
            ),
        )
    if results:
        return results
    return _collect_cpuinfo_frequencies(proc_root)


def collect_cpu_temperatures(
    sys_hwmon_root: str = _DEFAULT_SYS_HWMON_ROOT,
    sys_thermal_root: str = _DEFAULT_SYS_THERMAL_ROOT,
) -> list[CpuTemperature]:
    """Collect CPU package and core temperatures from hwmon (or thermal_zone fallback)."""
    temps: list[CpuTemperature] = []
    if os.path.isdir(sys_hwmon_root):
        for entry in sorted(os.listdir(sys_hwmon_root)):
            hwmon_dir = os.path.join(sys_hwmon_root, entry)
            if not os.path.isdir(hwmon_dir):
                continue
            chip = (_read_text(os.path.join(hwmon_dir, "name")) or "").lower()
            if chip not in _CPU_TEMP_HWMON_DRIVERS:
                continue
            sensor_ids: list[int] = []
            for filename in os.listdir(hwmon_dir):
                match = _TEMP_INPUT_RE.match(filename)
                if match:
                    sensor_ids.append(int(match.group(1)))
            for sensor_num in sorted(sensor_ids):
                raw_temp = _read_float(
                    os.path.join(hwmon_dir, f"temp{sensor_num}_input"),
                )
                if raw_temp is None:
                    continue
                sensor = f"temp{sensor_num}"
                label = (
                    _read_text(os.path.join(hwmon_dir, f"temp{sensor_num}_label"))
                    or sensor
                )
                raw_max = _read_float(
                    os.path.join(hwmon_dir, f"temp{sensor_num}_max"),
                )
                raw_crit = _read_float(
                    os.path.join(hwmon_dir, f"temp{sensor_num}_crit"),
                )
                temps.append(
                    CpuTemperature(
                        hwmon=entry,
                        chip=chip,
                        sensor=sensor,
                        label=label,
                        temperature_celsius=raw_temp / 1000.0,
                        max_celsius=raw_max / 1000.0 if raw_max is not None else None,
                        crit_celsius=(
                            raw_crit / 1000.0 if raw_crit is not None else None
                        ),
                    ),
                )

    if temps or not os.path.isdir(sys_thermal_root):
        return temps

    for entry in sorted(os.listdir(sys_thermal_root)):
        if not entry.startswith("thermal_zone"):
            continue
        zone_dir = os.path.join(sys_thermal_root, entry)
        if not os.path.isdir(zone_dir):
            continue
        zone_type = _read_text(os.path.join(zone_dir, "type")) or ""
        if zone_type not in _CPU_THERMAL_ZONE_TYPES:
            continue
        raw_temp = _read_float(os.path.join(zone_dir, "temp"))
        if raw_temp is None:
            continue
        temps.append(
            CpuTemperature(
                hwmon=entry,
                chip=zone_type,
                sensor="temp",
                label=zone_type,
                temperature_celsius=raw_temp / 1000.0,
            ),
        )
    return temps


def collect_cpu_cstates(
    sys_cpu_root: str = _DEFAULT_SYS_CPU_ROOT,
) -> list[CpuCstate]:
    """Collect per-CPU C-state idle residency counters from sysfs cpuidle."""
    results: list[CpuCstate] = []
    for cpu_id, cpu_dir in _iter_cpu_dirs(sys_cpu_root):
        cpuidle_dir = os.path.join(cpu_dir, "cpuidle")
        if not os.path.isdir(cpuidle_dir):
            continue
        states: list[tuple[int, str]] = []
        for entry in os.listdir(cpuidle_dir):
            match = _CPUIDLE_STATE_RE.match(entry)
            if not match:
                continue
            state_dir = os.path.join(cpuidle_dir, entry)
            if os.path.isdir(state_dir):
                states.append((int(match.group(1)), state_dir))
        states.sort(key=lambda item: item[0])

        seen_names: set[str] = set()
        for state_idx, state_dir in states:
            raw_name = (
                _read_text(os.path.join(state_dir, "name")) or f"state{state_idx}"
            )
            state_name = raw_name
            if state_name in seen_names:
                state_name = f"{raw_name}_state{state_idx}"
            seen_names.add(state_name)

            time_us = _read_int(os.path.join(state_dir, "time"))
            usage = _read_int(os.path.join(state_dir, "usage"))
            if time_us is None and usage is None:
                continue
            results.append(
                CpuCstate(
                    cpu=cpu_id,
                    state=state_name,
                    residency_seconds=(
                        time_us / 1_000_000.0
                        if time_us is not None and time_us >= 0
                        else None
                    ),
                    entries=usage if usage is not None and usage >= 0 else None,
                ),
            )
    return results


def parse_package_cstate_show(content: str) -> list[PackageCstate]:
    """Parse ``/sys/kernel/debug/pmc_core/package_cstate_show`` output."""
    states: list[PackageCstate] = []
    seen: set[str] = set()
    for raw_line in content.splitlines():
        match = _PACKAGE_CSTATE_RE.match(raw_line.strip())
        if not match:
            continue
        state = f"P{match.group(1).upper()}"
        if state in seen:
            continue
        token = match.group(2)
        try:
            ticks = int(token, 16) if token.lower().startswith("0x") else int(token, 10)
        except ValueError:
            continue
        if ticks < 0:
            continue
        seen.add(state)
        states.append(PackageCstate(state=state, ticks=ticks))
    return states


def collect_package_cstates(
    pmc_core_root: str = _DEFAULT_PMC_CORE_ROOT,
) -> tuple[list[PackageCstate], float | None]:
    """Collect Intel package C-state ticks and SLP_S0 residency from debugfs."""
    if not os.path.isdir(pmc_core_root):
        return [], None
    cstate_text = _read_text(os.path.join(pmc_core_root, "package_cstate_show"))
    pkg_states = parse_package_cstate_show(cstate_text) if cstate_text else []

    slp_s0_us = _read_int(os.path.join(pmc_core_root, "slp_s0_residency_usec"))
    slp_s0_seconds = (
        slp_s0_us / 1_000_000.0 if slp_s0_us is not None and slp_s0_us >= 0 else None
    )
    return pkg_states, slp_s0_seconds


def collect_host_power(
    sys_powercap_root: str = _DEFAULT_SYS_POWERCAP_ROOT,
    sys_hwmon_root: str = _DEFAULT_SYS_HWMON_ROOT,
    gpu_pci_slots: Sequence[str] = (),
) -> list[HostPowerMetric]:
    """Collect root-readable RAPL energy/limits and non-GPU hwmon power sensors."""
    metrics: list[HostPowerMetric] = []

    if os.path.isdir(sys_powercap_root):
        for entry in sorted(os.listdir(sys_powercap_root)):
            zone_dir = os.path.join(sys_powercap_root, entry)
            if not os.path.isdir(zone_dir):
                continue
            energy_uj = _read_int(os.path.join(zone_dir, "energy_uj"))
            if energy_uj is None or energy_uj < 0:
                continue
            name = _read_text(os.path.join(zone_dir, "name")) or entry
            limit_uw = _read_int(
                os.path.join(zone_dir, "constraint_0_power_limit_uw"),
            )
            metrics.append(
                HostPowerMetric(
                    source="rapl",
                    zone=entry,
                    name=name,
                    energy_joules_total=energy_uj / 1_000_000.0,
                    power_limit_watts=(
                        limit_uw / 1_000_000.0
                        if limit_uw is not None and limit_uw > 0
                        else None
                    ),
                ),
            )

    gpu_slots = {slot.lower() for slot in gpu_pci_slots}
    if os.path.isdir(sys_hwmon_root):
        for entry in sorted(os.listdir(sys_hwmon_root)):
            hwmon_dir = os.path.join(sys_hwmon_root, entry)
            if not os.path.isdir(hwmon_dir):
                continue
            chip = (_read_text(os.path.join(hwmon_dir, "name")) or entry).lower()
            if chip in _GPU_HWMON_DRIVERS:
                continue
            dev_link = os.path.join(hwmon_dir, "device")
            if os.path.exists(dev_link):
                dev_slot = os.path.basename(os.path.realpath(dev_link)).lower()
                if dev_slot in gpu_slots:
                    continue

            power_ids: set[int] = set()
            energy_ids: set[int] = set()
            for filename in os.listdir(hwmon_dir):
                power_match = _POWER_SENSOR_RE.match(filename)
                if power_match:
                    power_ids.add(int(power_match.group(1)))
                    continue
                energy_match = _ENERGY_SENSOR_RE.match(filename)
                if energy_match:
                    energy_ids.add(int(energy_match.group(1)))

            for sensor_num in sorted(power_ids):
                raw_power = _first_float(
                    [
                        os.path.join(hwmon_dir, f"power{sensor_num}_average"),
                        os.path.join(hwmon_dir, f"power{sensor_num}_input"),
                    ],
                )
                if raw_power is None:
                    continue
                raw_limit = _first_float(
                    [
                        os.path.join(hwmon_dir, f"power{sensor_num}_cap"),
                        os.path.join(hwmon_dir, f"power{sensor_num}_max"),
                    ],
                )
                label = (
                    _read_text(os.path.join(hwmon_dir, f"power{sensor_num}_label"))
                    or f"power{sensor_num}"
                )
                metrics.append(
                    HostPowerMetric(
                        source="hwmon",
                        zone=f"{entry}:power{sensor_num}",
                        name=f"{chip}:{label}",
                        power_watts=raw_power / 1_000_000.0,
                        power_limit_watts=(
                            raw_limit / 1_000_000.0
                            if raw_limit is not None and raw_limit > 0
                            else None
                        ),
                    ),
                )

            for sensor_num in sorted(energy_ids):
                raw_energy = _read_int(
                    os.path.join(hwmon_dir, f"energy{sensor_num}_input"),
                )
                if raw_energy is None or raw_energy < 0:
                    continue
                label = (
                    _read_text(os.path.join(hwmon_dir, f"energy{sensor_num}_label"))
                    or f"energy{sensor_num}"
                )
                metrics.append(
                    HostPowerMetric(
                        source="hwmon",
                        zone=f"{entry}:energy{sensor_num}",
                        name=f"{chip}:{label}",
                        energy_joules_total=raw_energy / 1_000_000.0,
                    ),
                )

    return metrics


def _parse_dmidecode_speed_mts(raw: str) -> int | None:
    match = _DMIDECODE_SPEED_RE.match(raw.strip())
    if not match:
        return None
    speed = int(match.group(1))
    return speed if speed > 0 else None


def _parse_dmidecode_size_bytes(raw: str) -> int | None:
    match = _DMIDECODE_SIZE_RE.match(raw.strip())
    if not match:
        return None
    multiplier = _SIZE_UNIT_BYTES.get(match.group(2).lower())
    if multiplier is None:
        return None
    size_bytes = int(float(match.group(1)) * multiplier)
    return size_bytes if size_bytes > 0 else None


def parse_dmidecode_memory(output: str) -> list[DramModule]:
    """Parse populated DIMM speed and size from ``dmidecode --type 17`` output."""
    modules: list[DramModule] = []
    seen_keys: dict[tuple[str, str, str], int] = {}
    in_device = False
    fields: dict[str, str] = {}
    dimm_index = 0

    def _flush() -> None:
        nonlocal dimm_index
        if not fields:
            return
        size_raw = fields.get("size", "")
        if size_raw.strip().lower() in _DMIDECODE_UNKNOWN_VALUES:
            return
        size_bytes = _parse_dmidecode_size_bytes(size_raw)
        if size_bytes is None:
            return

        locator = fields.get("locator", "").strip()
        if locator.lower() in _DMIDECODE_UNKNOWN_VALUES:
            locator = f"dimm{dimm_index}"
        bank_locator = fields.get("bank locator", "").strip()
        if bank_locator.lower() in _DMIDECODE_UNKNOWN_VALUES:
            bank_locator = ""
        memory_type = fields.get("type", "").strip()
        if memory_type.lower() in _DMIDECODE_UNKNOWN_VALUES:
            memory_type = "unknown"

        rated_speed = _parse_dmidecode_speed_mts(fields.get("speed", ""))
        configured_speed = _parse_dmidecode_speed_mts(
            fields.get("configured memory speed")
            or fields.get("configured clock speed")
            or "",
        )

        key = (locator, bank_locator, memory_type)
        count = seen_keys.get(key, 0) + 1
        seen_keys[key] = count
        if count > 1:
            locator = f"{locator}#{count}"

        dimm_index += 1
        modules.append(
            DramModule(
                locator=locator,
                bank_locator=bank_locator,
                memory_type=memory_type,
                configured_speed_mts=configured_speed,
                rated_speed_mts=rated_speed,
                size_bytes=size_bytes,
            ),
        )

    for raw_line in output.splitlines():
        stripped = raw_line.strip()
        if not stripped:
            if in_device:
                _flush()
                in_device = False
                fields = {}
            continue
        if stripped == "Memory Device":
            if in_device:
                _flush()
            in_device = True
            fields = {}
            continue
        if not in_device:
            continue
        if not raw_line[0].isspace():
            _flush()
            in_device = False
            fields = {}
            continue
        key, sep, value = stripped.partition(":")
        if sep:
            fields[key.strip().lower()] = value.strip()

    if in_device:
        _flush()
    return modules


def collect_dram_modules(include_dmidecode: bool = True) -> list[DramModule]:
    """Collect populated DRAM module speeds via ``dmidecode --type 17``."""
    if not include_dmidecode:
        return []
    dmidecode = shutil.which("dmidecode")
    if not dmidecode:
        return []
    try:
        result = subprocess.run(
            [dmidecode, "--type", "17"],
            capture_output=True,
            text=True,
            check=False,
            timeout=5,
        )
    except (OSError, subprocess.TimeoutExpired):
        return []
    if result.returncode != 0:
        return []
    return parse_dmidecode_memory(result.stdout)


def _prometheus_escape(value: str) -> str:
    return value.replace("\\", "\\\\").replace("\n", "\\n").replace('"', '\\"')


def _format_labels(labels: dict[str, str]) -> str:
    return ",".join(
        f'{key}="{_prometheus_escape(value)}"' for key, value in labels.items()
    )


def render_metrics(
    guests: Sequence[GuestPressure],
    gpus: Sequence[GpuMetrics],
    collected_at: datetime.datetime,
    *,
    cpu_frequencies: Sequence[CpuFrequency] = (),
    cpu_temperatures: Sequence[CpuTemperature] = (),
    cpu_cstates: Sequence[CpuCstate] = (),
    package_cstates: Sequence[PackageCstate] = (),
    slp_s0_residency_seconds: float | None = None,
    host_power: Sequence[HostPowerMetric] = (),
    dram_modules: Sequence[DramModule] = (),
) -> str:
    """Render Prometheus textfile exposition lines."""
    lines: list[str] = []

    guest_specs = (
        (
            "proxmox_guest_pressure_cpu_waiting_seconds_total",
            "Total time in seconds at least one task in the Proxmox guest was delayed waiting for CPU (PSI some).",
            "cpu_waiting_seconds",
        ),
        (
            "proxmox_guest_pressure_cpu_stalled_seconds_total",
            "Total time in seconds all non-idle tasks in the Proxmox guest were stalled waiting for CPU (PSI full).",
            "cpu_stalled_seconds",
        ),
        (
            "proxmox_guest_pressure_memory_waiting_seconds_total",
            "Total time in seconds at least one task in the Proxmox guest was delayed waiting for memory (PSI some).",
            "memory_waiting_seconds",
        ),
        (
            "proxmox_guest_pressure_memory_stalled_seconds_total",
            "Total time in seconds all non-idle tasks in the Proxmox guest were stalled waiting for memory (PSI full).",
            "memory_stalled_seconds",
        ),
        (
            "proxmox_guest_pressure_io_waiting_seconds_total",
            "Total time in seconds at least one task in the Proxmox guest was delayed waiting for I/O (PSI some).",
            "io_waiting_seconds",
        ),
        (
            "proxmox_guest_pressure_io_stalled_seconds_total",
            "Total time in seconds all non-idle tasks in the Proxmox guest were stalled waiting for I/O (PSI full).",
            "io_stalled_seconds",
        ),
    )

    for metric_name, help_text, attr in guest_specs:
        samples = []
        for guest in guests:
            val = getattr(guest, attr)
            if val is None:
                continue
            lbl = _format_labels(
                {
                    "id": guest.guest_id,
                    "vmid": guest.vmid,
                    "type": guest.guest_type,
                    "name": guest.name,
                },
            )
            samples.append(f"{metric_name}{{{lbl}}} {val:.6f}")
        if samples:
            lines.append(f"# HELP {metric_name} {help_text}")
            lines.append(f"# TYPE {metric_name} counter")
            lines.extend(samples)

    if gpus:
        lines.append(
            "# HELP proxmox_gpu_info Physical host GPU discovered on the Proxmox node.",
        )
        lines.append("# TYPE proxmox_gpu_info gauge")
        for gpu in gpus:
            lbl = _format_labels(
                {
                    "card": gpu.card,
                    "driver": gpu.driver,
                    "pci_slot": gpu.pci_slot,
                    "render_node": gpu.render_node,
                },
            )
            lines.append(f"proxmox_gpu_info{{{lbl}}} 1")

        gpu_specs = (
            (
                "proxmox_gpu_utilization_ratio",
                "gauge",
                "Direct GPU utilization ratio (0..1) reported by the GPU driver.",
                "utilization_ratio",
                "{:.4f}",
            ),
            (
                "proxmox_gpu_idle_residency_seconds_total",
                "counter",
                "Cumulative GPU hardware idle residency (RC6 / GT idle) in seconds.",
                "idle_residency_seconds",
                "{:.6f}",
            ),
            (
                "proxmox_gpu_frequency_actual_hertz",
                "gauge",
                "Actual GPU clock frequency in hertz.",
                "frequency_actual_hertz",
                "{:.0f}",
            ),
            (
                "proxmox_gpu_frequency_max_hertz",
                "gauge",
                "Maximum configured GPU clock frequency in hertz.",
                "frequency_max_hertz",
                "{:.0f}",
            ),
            (
                "proxmox_gpu_temperature_celsius",
                "gauge",
                "GPU temperature in degrees Celsius.",
                "temperature_celsius",
                "{:.2f}",
            ),
            (
                "proxmox_gpu_power_watts",
                "gauge",
                "GPU power draw in watts.",
                "power_watts",
                "{:.3f}",
            ),
            (
                "proxmox_gpu_power_limit_watts",
                "gauge",
                "GPU configured power cap/limit in watts.",
                "power_limit_watts",
                "{:.3f}",
            ),
            (
                "proxmox_gpu_energy_joules_total",
                "counter",
                "Cumulative GPU energy consumption in joules.",
                "energy_joules_total",
                "{:.6f}",
            ),
            (
                "proxmox_gpu_memory_used_bytes",
                "gauge",
                "GPU VRAM currently allocated in bytes.",
                "memory_used_bytes",
                "{:d}",
            ),
            (
                "proxmox_gpu_memory_total_bytes",
                "gauge",
                "Total GPU VRAM capacity in bytes.",
                "memory_total_bytes",
                "{:d}",
            ),
            (
                "proxmox_gpu_sriov_vfs_configured",
                "gauge",
                "Number of active SR-IOV Virtual Functions configured on the GPU PF.",
                "sriov_vfs_configured",
                "{:d}",
            ),
            (
                "proxmox_gpu_sriov_vfs_total",
                "gauge",
                "Maximum SR-IOV Virtual Functions supported by the GPU PF.",
                "sriov_vfs_total",
                "{:d}",
            ),
            (
                "proxmox_gpu_render_clients",
                "gauge",
                "Distinct host/LXC processes holding the GPU DRM render node open.",
                "render_clients",
                "{:d}",
            ),
        )

        for metric_name, metric_type, help_text, attr, fmt in gpu_specs:
            samples = []
            for gpu in gpus:
                val = getattr(gpu, attr)
                if val is None:
                    continue
                lbl = _format_labels(
                    {
                        "card": gpu.card,
                        "driver": gpu.driver,
                        "pci_slot": gpu.pci_slot,
                    },
                )
                samples.append(f"{metric_name}{{{lbl}}} {fmt.format(val)}")
            if samples:
                lines.append(f"# HELP {metric_name} {help_text}")
                lines.append(f"# TYPE {metric_name} {metric_type}")
                lines.extend(samples)

    if cpu_frequencies:
        cpu_freq_specs = (
            (
                "proxmox_cpu_frequency_hertz",
                "Current CPU frequency in hertz (preferring root-readable cpuinfo_cur_freq).",
                "frequency_hertz",
            ),
            (
                "proxmox_cpu_frequency_min_hertz",
                "Minimum configured CPU scaling frequency in hertz.",
                "min_hertz",
            ),
            (
                "proxmox_cpu_frequency_max_hertz",
                "Maximum configured CPU scaling frequency in hertz.",
                "max_hertz",
            ),
        )
        for metric_name, help_text, attr in cpu_freq_specs:
            samples = []
            for cpu_freq in cpu_frequencies:
                val = getattr(cpu_freq, attr)
                if val is None:
                    continue
                lbl = _format_labels({"cpu": cpu_freq.cpu})
                samples.append(f"{metric_name}{{{lbl}}} {val:.0f}")
            if samples:
                lines.append(f"# HELP {metric_name} {help_text}")
                lines.append(f"# TYPE {metric_name} gauge")
                lines.extend(samples)

        gov_samples = [
            f"proxmox_cpu_scaling_governor_info{{{_format_labels({'cpu': cpu_freq.cpu, 'governor': cpu_freq.governor, 'driver': cpu_freq.driver})}}} 1"
            for cpu_freq in cpu_frequencies
            if cpu_freq.governor
        ]
        if gov_samples:
            lines.append(
                "# HELP proxmox_cpu_scaling_governor_info Active Linux cpufreq scaling governor and driver per CPU.",
            )
            lines.append("# TYPE proxmox_cpu_scaling_governor_info gauge")
            lines.extend(gov_samples)

    if cpu_temperatures:
        cpu_temp_specs = (
            (
                "proxmox_cpu_temperature_celsius",
                "CPU temperature in degrees Celsius.",
                "temperature_celsius",
            ),
            (
                "proxmox_cpu_temperature_max_celsius",
                "CPU sensor maximum temperature threshold in degrees Celsius.",
                "max_celsius",
            ),
            (
                "proxmox_cpu_temperature_crit_celsius",
                "CPU sensor critical temperature threshold in degrees Celsius.",
                "crit_celsius",
            ),
        )
        for metric_name, help_text, attr in cpu_temp_specs:
            samples = []
            for sensor in cpu_temperatures:
                val = getattr(sensor, attr)
                if val is None:
                    continue
                lbl = _format_labels(
                    {
                        "hwmon": sensor.hwmon,
                        "chip": sensor.chip,
                        "sensor": sensor.sensor,
                        "label": sensor.label,
                    },
                )
                samples.append(f"{metric_name}{{{lbl}}} {val:.2f}")
            if samples:
                lines.append(f"# HELP {metric_name} {help_text}")
                lines.append(f"# TYPE {metric_name} gauge")
                lines.extend(samples)

    if cpu_cstates:
        residency_samples = []
        entry_samples = []
        for cstate in cpu_cstates:
            lbl = _format_labels({"cpu": cstate.cpu, "state": cstate.state})
            if cstate.residency_seconds is not None:
                residency_samples.append(
                    f"proxmox_cpu_cstate_residency_seconds_total{{{lbl}}} {cstate.residency_seconds:.6f}",
                )
            if cstate.entries is not None:
                entry_samples.append(
                    f"proxmox_cpu_cstate_entries_total{{{lbl}}} {cstate.entries:d}",
                )
        if residency_samples:
            lines.append(
                "# HELP proxmox_cpu_cstate_residency_seconds_total Cumulative time each logical CPU spent in a cpuidle C-state, in seconds.",
            )
            lines.append("# TYPE proxmox_cpu_cstate_residency_seconds_total counter")
            lines.extend(residency_samples)
        if entry_samples:
            lines.append(
                "# HELP proxmox_cpu_cstate_entries_total Cumulative number of entries into a cpuidle C-state per logical CPU.",
            )
            lines.append("# TYPE proxmox_cpu_cstate_entries_total counter")
            lines.extend(entry_samples)

    if package_cstates:
        lines.append(
            "# HELP proxmox_cpu_package_cstate_residency_ticks_total Cumulative hardware TSC ticks spent in each Intel package C-state (from pmc_core).",
        )
        lines.append("# TYPE proxmox_cpu_package_cstate_residency_ticks_total counter")
        for pkg_state in package_cstates:
            lbl = _format_labels({"state": pkg_state.state})
            lines.append(
                f"proxmox_cpu_package_cstate_residency_ticks_total{{{lbl}}} {pkg_state.ticks:d}",
            )

    if slp_s0_residency_seconds is not None:
        lines.extend(
            [
                "# HELP proxmox_cpu_slp_s0_residency_seconds_total Cumulative time spent in Intel SLP_S0 low-power idle state, in seconds.",
                "# TYPE proxmox_cpu_slp_s0_residency_seconds_total counter",
                f"proxmox_cpu_slp_s0_residency_seconds_total {slp_s0_residency_seconds:.6f}",
            ],
        )

    if host_power:
        power_specs = (
            (
                "proxmox_host_power_energy_joules_total",
                "counter",
                "Cumulative host energy consumption in joules (RAPL powercap and non-GPU hwmon); use rate() for watts.",
                "energy_joules_total",
                "{:.6f}",
            ),
            (
                "proxmox_host_power_watts",
                "gauge",
                "Instantaneous or averaged host power draw in watts from non-GPU hwmon sensors.",
                "power_watts",
                "{:.3f}",
            ),
            (
                "proxmox_host_power_limit_watts",
                "gauge",
                "Configured host power limit/cap in watts (RAPL constraint 0 or hwmon cap).",
                "power_limit_watts",
                "{:.3f}",
            ),
        )
        for metric_name, metric_type, help_text, attr, fmt in power_specs:
            samples = []
            for item in host_power:
                val = getattr(item, attr)
                if val is None:
                    continue
                lbl = _format_labels(
                    {
                        "source": item.source,
                        "zone": item.zone,
                        "name": item.name,
                    },
                )
                samples.append(f"{metric_name}{{{lbl}}} {fmt.format(val)}")
            if samples:
                lines.append(f"# HELP {metric_name} {help_text}")
                lines.append(f"# TYPE {metric_name} {metric_type}")
                lines.extend(samples)

    if dram_modules:
        dram_specs = (
            (
                "proxmox_host_dram_configured_speed_mts",
                "Configured operating DRAM transfer rate per populated DIMM in MT/s (actual clock is MT/s / 2 MHz for DDR).",
                "configured_speed_mts",
            ),
            (
                "proxmox_host_dram_rated_speed_mts",
                "Rated maximum DRAM transfer rate per populated DIMM in MT/s from SMBIOS.",
                "rated_speed_mts",
            ),
            (
                "proxmox_host_dram_size_bytes",
                "Capacity of each populated DRAM module in bytes from SMBIOS.",
                "size_bytes",
            ),
        )
        for metric_name, help_text, attr in dram_specs:
            samples = []
            for dimm in dram_modules:
                val = getattr(dimm, attr)
                if val is None:
                    continue
                lbl = _format_labels(
                    {
                        "locator": dimm.locator,
                        "bank_locator": dimm.bank_locator,
                        "type": dimm.memory_type,
                    },
                )
                samples.append(f"{metric_name}{{{lbl}}} {val:d}")
            if samples:
                lines.append(f"# HELP {metric_name} {help_text}")
                lines.append(f"# TYPE {metric_name} gauge")
                lines.extend(samples)

    lines.extend(
        [
            "# HELP proxmox_compute_metrics_last_collection_timestamp_seconds Unix timestamp of the last Proxmox host compute and guest PSI collection.",
            "# TYPE proxmox_compute_metrics_last_collection_timestamp_seconds gauge",
            f"proxmox_compute_metrics_last_collection_timestamp_seconds {int(collected_at.timestamp())}",
        ],
    )
    return "\n".join(lines) + "\n"


def write_metrics_atomic(path: str, content: str) -> None:
    """Atomically write Prometheus textfile metrics."""
    directory = os.path.dirname(path) or "."
    os.makedirs(directory, mode=0o755, exist_ok=True)
    tmp_path = f"{path}.{os.getpid()}.tmp"
    try:
        with open(tmp_path, "w", encoding="utf-8") as handle:
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(tmp_path, 0o644)
        os.replace(tmp_path, path)
    finally:
        if os.path.exists(tmp_path):
            os.unlink(tmp_path)


def _parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Publish Proxmox host compute (CPU/power/DRAM/GPU) and per-VM/LXC PSI Prometheus metrics.",
    )
    parser.add_argument(
        "--prometheus-file",
        default=_DEFAULT_PROMETHEUS_FILE,
        help="Destination .prom file in node_exporter textfile directory.",
    )
    parser.add_argument(
        "--cgroup-root",
        default=_DEFAULT_CGROUP_ROOT,
        help="Path to cgroup v2 mount.",
    )
    parser.add_argument(
        "--pve-config-root",
        default=_DEFAULT_PVE_CONFIG_ROOT,
        help="Path to /etc/pve/local.",
    )
    parser.add_argument(
        "--sys-drm-root",
        default=_DEFAULT_SYS_DRM_ROOT,
        help="Path to /sys/class/drm.",
    )
    parser.add_argument(
        "--sys-cpu-root",
        default=_DEFAULT_SYS_CPU_ROOT,
        help="Path to /sys/devices/system/cpu.",
    )
    parser.add_argument(
        "--sys-hwmon-root",
        default=_DEFAULT_SYS_HWMON_ROOT,
        help="Path to /sys/class/hwmon.",
    )
    parser.add_argument(
        "--sys-thermal-root",
        default=_DEFAULT_SYS_THERMAL_ROOT,
        help="Path to /sys/class/thermal.",
    )
    parser.add_argument(
        "--sys-powercap-root",
        default=_DEFAULT_SYS_POWERCAP_ROOT,
        help="Path to /sys/class/powercap.",
    )
    parser.add_argument(
        "--pmc-core-root",
        default=_DEFAULT_PMC_CORE_ROOT,
        help="Path to /sys/kernel/debug/pmc_core.",
    )
    parser.add_argument(
        "--proc-root",
        default=_DEFAULT_PROC_ROOT,
        help="Path to /proc.",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Print rendered Prometheus metrics to stdout without writing.",
    )
    return parser.parse_args(argv)


def main(argv: Sequence[str] | None = None) -> int:
    args = _parse_args(argv)
    guests = collect_guest_pressure(args.cgroup_root, args.pve_config_root)
    gpus = collect_gpu_metrics(args.sys_drm_root, args.proc_root)
    cpu_frequencies = collect_cpu_frequencies(args.sys_cpu_root, args.proc_root)
    cpu_temperatures = collect_cpu_temperatures(
        args.sys_hwmon_root,
        args.sys_thermal_root,
    )
    cpu_cstates = collect_cpu_cstates(args.sys_cpu_root)
    package_cstates, slp_s0_seconds = collect_package_cstates(args.pmc_core_root)
    host_power = collect_host_power(
        args.sys_powercap_root,
        args.sys_hwmon_root,
        gpu_pci_slots=[gpu.pci_slot for gpu in gpus],
    )
    dram_modules = collect_dram_modules()
    rendered = render_metrics(
        guests,
        gpus,
        datetime.datetime.now(datetime.UTC),
        cpu_frequencies=cpu_frequencies,
        cpu_temperatures=cpu_temperatures,
        cpu_cstates=cpu_cstates,
        package_cstates=package_cstates,
        slp_s0_residency_seconds=slp_s0_seconds,
        host_power=host_power,
        dram_modules=dram_modules,
    )
    if args.dry_run:
        sys.stdout.write(rendered)
        return 0
    write_metrics_atomic(args.prometheus_file, rendered)
    return 0


if __name__ == "__main__":
    sys.exit(main())
