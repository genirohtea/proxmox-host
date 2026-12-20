#!/usr/bin/env python3
"""Publish Proxmox host GPU and per-VM/LXC cgroup v2 PSI metrics.

Reads kernel sysfs/cgroup files read-only and atomically writes a Prometheus
textfile for Grafana Alloy's embedded node_exporter textfile collector:

  * Per-VM (qemu) and per-LXC (lxc) Pressure Stall Information (CPU, memory,
    and I/O) from cgroup v2 ``*.pressure`` counters.
  * Physical host GPU metrics (Intel i915/xe including SR-IOV PFs, AMD amdgpu,
    and optional NVIDIA via nvidia-smi): idle residency / utilization, clock
    frequency, power/energy, temperature, VRAM, SR-IOV VFs, and render clients.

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
from typing import Dict, List, Optional, Sequence, Tuple

_DEFAULT_CGROUP_ROOT = "/sys/fs/cgroup"
_DEFAULT_PVE_CONFIG_ROOT = "/etc/pve/local"
_DEFAULT_SYS_DRM_ROOT = "/sys/class/drm"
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

_CARD_RE = re.compile(r"^card(\d+)$")
_RENDER_RE = re.compile(r"^render[D](\d+)$")
_QEMU_SCOPE_RE = re.compile(r"^(\d+)\.scope$")
_LXC_DIR_RE = re.compile(r"^(\d+)$")
_PRESSURE_TOTAL_RE = re.compile(r"\btotal=(\d+)\b")


@dataclasses.dataclass(frozen=True)
class GuestPressure:
    """Cumulative PSI counters (seconds) for one running Proxmox guest."""

    vmid: str
    guest_type: str  # "qemu" or "lxc"
    name: str
    cpu_waiting_seconds: Optional[float] = None
    cpu_stalled_seconds: Optional[float] = None
    memory_waiting_seconds: Optional[float] = None
    memory_stalled_seconds: Optional[float] = None
    io_waiting_seconds: Optional[float] = None
    io_stalled_seconds: Optional[float] = None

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
    utilization_ratio: Optional[float] = None
    idle_residency_seconds: Optional[float] = None
    frequency_actual_hertz: Optional[float] = None
    frequency_max_hertz: Optional[float] = None
    temperature_celsius: Optional[float] = None
    power_watts: Optional[float] = None
    power_limit_watts: Optional[float] = None
    energy_joules_total: Optional[float] = None
    memory_used_bytes: Optional[int] = None
    memory_total_bytes: Optional[int] = None
    sriov_vfs_configured: Optional[int] = None
    sriov_vfs_total: Optional[int] = None
    render_clients: Optional[int] = None


def _read_text(path: str) -> Optional[str]:
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as handle:
            return handle.read().strip()
    except OSError:
        return None


def _read_int(path: str) -> Optional[int]:
    raw = _read_text(path)
    if raw is None:
        return None
    try:
        return int(raw)
    except ValueError:
        return None


def _read_float(path: str) -> Optional[float]:
    raw = _read_text(path)
    if raw is None:
        return None
    try:
        return float(raw)
    except ValueError:
        return None


def _first_float(paths: Sequence[str]) -> Optional[float]:
    for path in paths:
        val = _read_float(path)
        if val is not None:
            return val
    return None


def _first_int(paths: Sequence[str]) -> Optional[int]:
    for path in paths:
        val = _read_int(path)
        if val is not None:
            return val
    return None


def parse_pressure_file(content: str) -> Tuple[Optional[float], Optional[float]]:
    """Parse Linux PSI file into ``(some_seconds, full_seconds)``."""
    some_seconds: Optional[float] = None
    full_seconds: Optional[float] = None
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
) -> List[GuestPressure]:
    """Collect cgroup v2 PSI counters for running QEMU VMs and LXC containers."""
    candidates: Dict[Tuple[str, str], str] = {}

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

    results: List[GuestPressure] = []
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


def _map_device_to_render_node(sys_drm_root: str) -> Dict[str, str]:
    """Map resolved ``card/device`` realpaths to DRM ``/dev/dri/render*`` paths."""
    mapping: Dict[str, str] = {}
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
) -> Tuple[Optional[float], Optional[float], Optional[float], Optional[float]]:
    """Read (temp_c, power_w, power_limit_w, energy_j) from device hwmon."""
    hwmon_root = os.path.join(device_dir, "hwmon")
    if not os.path.isdir(hwmon_root):
        return None, None, None, None

    temp_c: Optional[float] = None
    power_w: Optional[float] = None
    power_limit_w: Optional[float] = None
    energy_j: Optional[float] = None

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


def _collect_nvidia_smi_gpus(existing_slots: Sequence[str]) -> List[GpuMetrics]:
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
    gpus: List[GpuMetrics] = []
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

        def _opt_float(token: str) -> Optional[float]:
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
) -> List[GpuMetrics]:
    """Collect physical GPU metrics from ``/sys/class/drm`` (and optional nvidia-smi)."""
    gpus: List[GpuMetrics] = []
    seen_slots: List[str] = []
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


def _prometheus_escape(value: str) -> str:
    return value.replace("\\", "\\\\").replace("\n", "\\n").replace('"', '\\"')


def _format_labels(labels: Dict[str, str]) -> str:
    return ",".join(
        f'{key}="{_prometheus_escape(value)}"' for key, value in labels.items()
    )


def render_metrics(
    guests: Sequence[GuestPressure],
    gpus: Sequence[GpuMetrics],
    collected_at: datetime.datetime,
) -> str:
    """Render Prometheus textfile exposition lines."""
    lines: List[str] = []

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

    lines.extend(
        [
            "# HELP proxmox_compute_metrics_last_collection_timestamp_seconds Unix timestamp of the last Proxmox guest PSI and host GPU collection.",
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


def _parse_args(argv: Optional[Sequence[str]] = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Publish Proxmox host GPU and per-VM/LXC PSI Prometheus metrics.",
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


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = _parse_args(argv)
    guests = collect_guest_pressure(args.cgroup_root, args.pve_config_root)
    gpus = collect_gpu_metrics(args.sys_drm_root, args.proc_root)
    rendered = render_metrics(
        guests,
        gpus,
        datetime.datetime.now(datetime.timezone.utc),
    )
    if args.dry_run:
        sys.stdout.write(rendered)
        return 0
    write_metrics_atomic(args.prometheus_file, rendered)
    return 0


if __name__ == "__main__":
    sys.exit(main())
