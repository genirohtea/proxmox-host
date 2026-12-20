"""Unit tests for Proxmox guest PSI and host GPU metrics collector."""

import datetime
import importlib.util
import os
import pathlib
import sys
import tempfile
import unittest

_SCRIPT = pathlib.Path(__file__).parents[1] / "files" / "proxmox_compute_metrics.py"
_SPEC = importlib.util.spec_from_file_location("proxmox_compute_metrics", _SCRIPT)
assert _SPEC is not None and _SPEC.loader is not None
proxmox_compute_metrics = importlib.util.module_from_spec(_SPEC)
sys.modules["proxmox_compute_metrics"] = proxmox_compute_metrics
_SPEC.loader.exec_module(proxmox_compute_metrics)


def _write(path: pathlib.Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")


class ProxmoxComputeMetricsTest(unittest.TestCase):
    def test_collect_guest_pressure_qemu_and_lxc(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            cg = root / "cgroup"
            pve = root / "pve"

            _write(
                cg / "qemu.slice" / "101.scope" / "cpu.pressure",
                "some avg10=1.20 avg60=0.50 avg300=0.10 total=2500000\n"
                "full avg10=0.00 avg60=0.00 avg300=0.00 total=100000\n",
            )
            _write(
                cg / "qemu.slice" / "101.scope" / "memory.pressure",
                "some avg10=0.00 avg60=0.00 avg300=0.00 total=500000\n"
                "full avg10=0.00 avg60=0.00 avg300=0.00 total=250000\n",
            )
            _write(
                cg / "qemu.slice" / "101.scope" / "io.pressure",
                "some avg10=0.00 avg60=0.00 avg300=0.00 total=1200000\n"
                "full avg10=0.00 avg60=0.00 avg300=0.00 total=300000\n",
            )
            _write(
                pve / "qemu-server" / "101.conf",
                "cores: 4\nname: nas-prod-0\n[snap1]\nname: old-name\n",
            )

            _write(
                cg / "lxc" / "202" / "cpu.pressure",
                "some avg10=0.10 avg60=0.05 avg300=0.01 total=750000\n",
            )
            _write(
                cg / "lxc" / "202" / "memory.pressure",
                "some avg10=0.00 avg60=0.00 avg300=0.00 total=10000\n"
                "full avg10=0.00 avg60=0.00 avg300=0.00 total=5000\n",
            )
            _write(
                pve / "lxc" / "202.conf",
                "arch: amd64\nhostname: frigate-ct\n",
            )

            guests = proxmox_compute_metrics.collect_guest_pressure(str(cg), str(pve))
            self.assertEqual(len(guests), 2)

            lxc_guest, qemu_guest = guests[0], guests[1]
            self.assertEqual(lxc_guest.guest_id, "lxc/202")
            self.assertEqual(lxc_guest.name, "frigate-ct")
            self.assertAlmostEqual(lxc_guest.cpu_waiting_seconds or 0.0, 0.75)
            self.assertIsNone(lxc_guest.cpu_stalled_seconds)

            self.assertEqual(qemu_guest.guest_id, "qemu/101")
            self.assertEqual(qemu_guest.name, "nas-prod-0")
            self.assertAlmostEqual(qemu_guest.cpu_waiting_seconds or 0.0, 2.5)
            self.assertAlmostEqual(qemu_guest.memory_stalled_seconds or 0.0, 0.25)
            self.assertAlmostEqual(qemu_guest.io_waiting_seconds or 0.0, 1.2)

    def test_collect_gpu_metrics_i915_pf_skips_vf_and_bmc_vga(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            drm = root / "drm"
            proc = root / "proc"
            drivers = root / "drivers"
            (drivers / "i915").mkdir(parents=True)
            (drivers / "ast").mkdir(parents=True)

            # Real Intel iGPU PF on 0000:00:02.0
            pf_pci = root / "pci" / "0000:00:02.0"
            pf_pci.mkdir(parents=True)
            os.symlink(drivers / "i915", pf_pci / "driver")
            _write(pf_pci / "sriov_numvfs", "7\n")
            _write(pf_pci / "sriov_totalvfs", "7\n")
            _write(pf_pci / "hwmon" / "hwmon2" / "temp1_input", "47500\n")
            _write(pf_pci / "hwmon" / "hwmon2" / "energy1_input", "123456789\n")

            card0 = drm / "card0"
            card0.mkdir(parents=True)
            os.symlink(pf_pci, card0 / "device")
            _write(card0 / "gt" / "gt0" / "rps_act_freq_mhz", "600\n")
            _write(card0 / "gt" / "gt0" / "rps_max_freq_mhz", "1300\n")
            _write(card0 / "gt" / "gt0" / "rc6_residency_ms", "987650\n")

            render128 = drm / "renderD128"
            render128.mkdir(parents=True)
            os.symlink(pf_pci, render128 / "device")

            # SR-IOV VF should be skipped
            vf_pci = root / "pci" / "0000:00:02.1"
            vf_pci.mkdir(parents=True)
            os.symlink(drivers / "i915", vf_pci / "driver")
            os.symlink(pf_pci, vf_pci / "physfn")
            card1 = drm / "card1"
            card1.mkdir(parents=True)
            os.symlink(vf_pci, card1 / "device")

            # BMC ASPEED VGA should be skipped
            ast_pci = root / "pci" / "0000:04:00.0"
            ast_pci.mkdir(parents=True)
            os.symlink(drivers / "ast", ast_pci / "driver")
            card2 = drm / "card2"
            card2.mkdir(parents=True)
            os.symlink(ast_pci, card2 / "device")

            # One process holding /dev/dri/renderD128 open twice -> 1 client
            fd_dir = proc / "4321" / "fd"
            fd_dir.mkdir(parents=True)
            os.symlink("/dev/dri/renderD128", fd_dir / "3")
            os.symlink("/dev/dri/renderD128", fd_dir / "4")

            gpus = proxmox_compute_metrics.collect_gpu_metrics(
                str(drm),
                str(proc),
                include_nvidia_smi=False,
            )
            self.assertEqual(len(gpus), 1)
            gpu = gpus[0]
            self.assertEqual(gpu.card, "card0")
            self.assertEqual(gpu.driver, "i915")
            self.assertEqual(gpu.pci_slot, "0000:00:02.0")
            self.assertEqual(gpu.render_node, "/dev/dri/renderD128")
            self.assertAlmostEqual(gpu.idle_residency_seconds or 0.0, 987.65)
            self.assertEqual(gpu.frequency_actual_hertz, 600_000_000.0)
            self.assertEqual(gpu.frequency_max_hertz, 1_300_000_000.0)
            self.assertAlmostEqual(gpu.temperature_celsius or 0.0, 47.5)
            self.assertAlmostEqual(gpu.energy_joules_total or 0.0, 123.456789)
            self.assertEqual(gpu.sriov_vfs_configured, 7)
            self.assertEqual(gpu.render_clients, 1)

            rendered = proxmox_compute_metrics.render_metrics(
                [],
                gpus,
                datetime.datetime(2026, 8, 9, tzinfo=datetime.timezone.utc),
            )
            for needle in (
                'proxmox_gpu_info{card="card0",driver="i915",pci_slot="0000:00:02.0",render_node="/dev/dri/renderD128"} 1',
                'proxmox_gpu_idle_residency_seconds_total{card="card0",driver="i915",pci_slot="0000:00:02.0"} 987.650000',
                'proxmox_gpu_frequency_actual_hertz{card="card0",driver="i915",pci_slot="0000:00:02.0"} 600000000',
                'proxmox_gpu_sriov_vfs_configured{card="card0",driver="i915",pci_slot="0000:00:02.0"} 7',
                'proxmox_gpu_render_clients{card="card0",driver="i915",pci_slot="0000:00:02.0"} 1',
                "proxmox_compute_metrics_last_collection_timestamp_seconds 1786233600",
            ):
                self.assertIn(needle, rendered)


if __name__ == "__main__":
    unittest.main()
