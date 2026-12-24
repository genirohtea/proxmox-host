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
                datetime.datetime(2026, 8, 9, tzinfo=datetime.UTC),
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

    def test_collect_cpu_frequencies_cpufreq_and_cpuinfo_fallback(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            cpu_root = root / "cpu"
            proc_root = root / "proc"

            # cpu0 has root-only cpuinfo_cur_freq (preferred over scaling_cur_freq)
            _write(cpu_root / "cpu0" / "cpufreq" / "cpuinfo_cur_freq", "3450000\n")
            _write(cpu_root / "cpu0" / "cpufreq" / "scaling_cur_freq", "3200000\n")
            _write(cpu_root / "cpu0" / "cpufreq" / "scaling_min_freq", "800000\n")
            _write(cpu_root / "cpu0" / "cpufreq" / "scaling_max_freq", "4900000\n")
            _write(cpu_root / "cpu0" / "cpufreq" / "scaling_governor", "schedutil\n")
            _write(cpu_root / "cpu0" / "cpufreq" / "scaling_driver", "intel_pstate\n")

            # cpu1 only exposes scaling_cur_freq
            _write(cpu_root / "cpu1" / "cpufreq" / "scaling_cur_freq", "2100000\n")
            _write(cpu_root / "cpu1" / "cpufreq" / "cpuinfo_min_freq", "800000\n")
            _write(cpu_root / "cpu1" / "cpufreq" / "cpuinfo_max_freq", "4900000\n")
            _write(cpu_root / "cpu1" / "cpufreq" / "scaling_governor", "powersave\n")
            _write(cpu_root / "cpu1" / "cpufreq" / "scaling_driver", "intel_pstate\n")

            freqs = proxmox_compute_metrics.collect_cpu_frequencies(
                str(cpu_root),
                str(proc_root),
            )
            self.assertEqual(len(freqs), 2)
            self.assertEqual(freqs[0].cpu, "0")
            self.assertEqual(freqs[0].frequency_hertz, 3_450_000_000.0)
            self.assertEqual(freqs[0].min_hertz, 800_000_000.0)
            self.assertEqual(freqs[0].max_hertz, 4_900_000_000.0)
            self.assertEqual(freqs[0].governor, "schedutil")
            self.assertEqual(freqs[0].driver, "intel_pstate")
            self.assertEqual(freqs[1].cpu, "1")
            self.assertEqual(freqs[1].frequency_hertz, 2_100_000_000.0)

            # Fallback to /proc/cpuinfo when cpufreq sysfs is absent
            _write(
                proc_root / "cpuinfo",
                "processor\t: 0\n"
                "cpu MHz\t\t: 2800.500\n"
                "\n"
                "processor\t: 1\n"
                "cpu MHz\t\t: 1400.250\n",
            )
            fallback = proxmox_compute_metrics.collect_cpu_frequencies(
                str(root / "missing_cpu"),
                str(proc_root),
            )
            self.assertEqual(len(fallback), 2)
            self.assertAlmostEqual(
                fallback[0].frequency_hertz or 0.0,
                2_800_500_000.0,
            )
            self.assertAlmostEqual(
                fallback[1].frequency_hertz or 0.0,
                1_400_250_000.0,
            )

    def test_collect_cpu_temperatures_hwmon_and_thermal_fallback(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            hwmon = root / "hwmon"
            thermal = root / "thermal"

            # Intel coretemp
            _write(hwmon / "hwmon1" / "name", "coretemp\n")
            _write(hwmon / "hwmon1" / "temp1_input", "51250\n")
            _write(hwmon / "hwmon1" / "temp1_label", "Package id 0\n")
            _write(hwmon / "hwmon1" / "temp1_max", "80000\n")
            _write(hwmon / "hwmon1" / "temp1_crit", "100000\n")
            _write(hwmon / "hwmon1" / "temp2_input", "48000\n")
            _write(hwmon / "hwmon1" / "temp2_label", "Core 0\n")

            # AMD k10temp
            _write(hwmon / "hwmon2" / "name", "k10temp\n")
            _write(hwmon / "hwmon2" / "temp1_input", "62500\n")
            _write(hwmon / "hwmon2" / "temp1_label", "Tctl\n")

            # Non-CPU hwmon should be ignored
            _write(hwmon / "hwmon3" / "name", "nvme\n")
            _write(hwmon / "hwmon3" / "temp1_input", "39000\n")

            temps = proxmox_compute_metrics.collect_cpu_temperatures(
                str(hwmon),
                str(thermal),
            )
            self.assertEqual(len(temps), 3)
            self.assertEqual(temps[0].chip, "coretemp")
            self.assertEqual(temps[0].label, "Package id 0")
            self.assertAlmostEqual(temps[0].temperature_celsius, 51.25)
            self.assertAlmostEqual(temps[0].max_celsius or 0.0, 80.0)
            self.assertAlmostEqual(temps[0].crit_celsius or 0.0, 100.0)
            self.assertEqual(temps[2].chip, "k10temp")
            self.assertEqual(temps[2].label, "Tctl")
            self.assertAlmostEqual(temps[2].temperature_celsius, 62.5)

            # Fallback to thermal_zone when CPU hwmon is missing
            _write(thermal / "thermal_zone0" / "type", "x86_pkg_temp\n")
            _write(thermal / "thermal_zone0" / "temp", "46000\n")
            _write(thermal / "thermal_zone1" / "type", "iwlwifi_1\n")
            _write(thermal / "thermal_zone1" / "temp", "35000\n")

            fallback = proxmox_compute_metrics.collect_cpu_temperatures(
                str(root / "empty_hwmon"),
                str(thermal),
            )
            self.assertEqual(len(fallback), 1)
            self.assertEqual(fallback[0].chip, "x86_pkg_temp")
            self.assertAlmostEqual(fallback[0].temperature_celsius, 46.0)

    def test_collect_cpu_cstates_and_package_cstates(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            cpu_root = root / "cpu"
            pmc_root = root / "pmc_core"

            _write(cpu_root / "cpu0" / "cpuidle" / "state0" / "name", "POLL\n")
            _write(cpu_root / "cpu0" / "cpuidle" / "state0" / "time", "500000\n")
            _write(cpu_root / "cpu0" / "cpuidle" / "state0" / "usage", "42\n")
            _write(cpu_root / "cpu0" / "cpuidle" / "state1" / "name", "C6\n")
            _write(cpu_root / "cpu0" / "cpuidle" / "state1" / "time", "12500000\n")
            _write(cpu_root / "cpu0" / "cpuidle" / "state1" / "usage", "900\n")
            # Duplicate ACPI state name should be disambiguated cleanly
            _write(cpu_root / "cpu0" / "cpuidle" / "state2" / "name", "C6\n")
            _write(cpu_root / "cpu0" / "cpuidle" / "state2" / "time", "2000000\n")
            _write(cpu_root / "cpu0" / "cpuidle" / "state2" / "usage", "100\n")

            cstates = proxmox_compute_metrics.collect_cpu_cstates(str(cpu_root))
            self.assertEqual(len(cstates), 3)
            self.assertEqual(
                [(item.cpu, item.state) for item in cstates],
                [("0", "POLL"), ("0", "C6"), ("0", "C6_state2")],
            )
            self.assertAlmostEqual(cstates[0].residency_seconds or 0.0, 0.5)
            self.assertEqual(cstates[0].entries, 42)
            self.assertAlmostEqual(cstates[1].residency_seconds or 0.0, 12.5)

            _write(
                pmc_root / "package_cstate_show",
                "Package C2 : 62446551\n"
                "Package C3 : 3208504760\n"
                "Package C6 : 0x100\n"
                "Package C10 : 0\n",
            )
            _write(pmc_root / "slp_s0_residency_usec", "4500000\n")
            pkg_states, slp_s0 = proxmox_compute_metrics.collect_package_cstates(
                str(pmc_root),
            )
            self.assertEqual(
                [(item.state, item.ticks) for item in pkg_states],
                [("PC2", 62446551), ("PC3", 3208504760), ("PC6", 256), ("PC10", 0)],
            )
            self.assertAlmostEqual(slp_s0 or 0.0, 4.5)

    def test_collect_host_power_rapl_and_non_gpu_hwmon(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            powercap = root / "powercap"
            hwmon = root / "hwmon"

            # Top-level controller dir has no energy_uj -> ignored
            (powercap / "intel-rapl").mkdir(parents=True)
            _write(powercap / "intel-rapl:0" / "name", "package-0\n")
            _write(powercap / "intel-rapl:0" / "energy_uj", "9876543210\n")
            _write(
                powercap / "intel-rapl:0" / "constraint_0_power_limit_uw",
                "65000000\n",
            )
            _write(powercap / "intel-rapl:0:2" / "name", "dram\n")
            _write(powercap / "intel-rapl:0:2" / "energy_uj", "1234567000\n")
            _write(powercap / "intel-rapl:0:2" / "constraint_0_power_limit_uw", "0\n")

            # Non-GPU hwmon power + energy sensors
            _write(hwmon / "hwmon4" / "name", "acpi_power_meter\n")
            _write(hwmon / "hwmon4" / "power1_average", "84500000\n")
            _write(hwmon / "hwmon4" / "power1_cap", "250000000\n")
            _write(hwmon / "hwmon5" / "name", "amd_energy\n")
            _write(hwmon / "hwmon5" / "energy1_input", "555000000\n")
            _write(hwmon / "hwmon5" / "energy1_label", "Esocket0\n")

            # GPU hwmon should be skipped (by driver name and by GPU PCI slot)
            _write(hwmon / "hwmon6" / "name", "i915\n")
            _write(hwmon / "hwmon6" / "energy1_input", "999999\n")
            gpu_pci = root / "pci" / "0000:03:00.0"
            gpu_pci.mkdir(parents=True)
            _write(hwmon / "hwmon7" / "name", "custom_gpu_mon\n")
            _write(hwmon / "hwmon7" / "power1_input", "40000000\n")
            os.symlink(gpu_pci, hwmon / "hwmon7" / "device")

            power = proxmox_compute_metrics.collect_host_power(
                str(powercap),
                str(hwmon),
                gpu_pci_slots=["0000:03:00.0"],
            )
            by_zone = {(item.source, item.zone): item for item in power}
            self.assertEqual(
                set(by_zone.keys()),
                {
                    ("rapl", "intel-rapl:0"),
                    ("rapl", "intel-rapl:0:2"),
                    ("hwmon", "hwmon4:power1"),
                    ("hwmon", "hwmon5:energy1"),
                },
            )
            self.assertAlmostEqual(
                by_zone[("rapl", "intel-rapl:0")].energy_joules_total or 0.0,
                9876.54321,
            )
            self.assertAlmostEqual(
                by_zone[("rapl", "intel-rapl:0")].power_limit_watts or 0.0,
                65.0,
            )
            self.assertIsNone(by_zone[("rapl", "intel-rapl:0:2")].power_limit_watts)
            self.assertAlmostEqual(
                by_zone[("hwmon", "hwmon4:power1")].power_watts or 0.0,
                84.5,
            )
            self.assertAlmostEqual(
                by_zone[("hwmon", "hwmon5:energy1")].energy_joules_total or 0.0,
                555.0,
            )

    def test_parse_dmidecode_memory_and_render_all_host_metrics(self) -> None:
        dmidecode_out = (
            "# dmidecode 3.6\n"
            "Getting SMBIOS data from sysfs.\n"
            "\n"
            "Handle 0x0047, DMI type 17, 92 bytes\n"
            "Memory Device\n"
            "\tSize: 32 GB\n"
            "\tLocator: DIMMA1\n"
            "\tBank Locator: BANK 0\n"
            "\tType: DDR5\n"
            "\tSpeed: 5600 MT/s\n"
            "\tConfigured Memory Speed: 4800 MT/s\n"
            "\n"
            "Handle 0x0048, DMI type 17, 92 bytes\n"
            "Memory Device\n"
            "\tSize: No Module Installed\n"
            "\tLocator: DIMMA2\n"
            "\tBank Locator: BANK 1\n"
            "\tType: Unknown\n"
            "\tSpeed: Unknown\n"
            "\n"
            "Handle 0x0049, DMI type 17, 92 bytes\n"
            "Memory Device\n"
            "\tSize: 16384 MB\n"
            "\tLocator: DIMMB1\n"
            "\tBank Locator: Not Specified\n"
            "\tType: DDR4\n"
            "\tSpeed: 3200 MHz\n"
            "\tConfigured Clock Speed: 2933 MHz\n"
        )
        dimms = proxmox_compute_metrics.parse_dmidecode_memory(dmidecode_out)
        self.assertEqual(len(dimms), 2)
        self.assertEqual(dimms[0].locator, "DIMMA1")
        self.assertEqual(dimms[0].bank_locator, "BANK 0")
        self.assertEqual(dimms[0].memory_type, "DDR5")
        self.assertEqual(dimms[0].configured_speed_mts, 4800)
        self.assertEqual(dimms[0].rated_speed_mts, 5600)
        self.assertEqual(dimms[0].size_bytes, 32 * 1024**3)
        self.assertEqual(dimms[1].locator, "DIMMB1")
        self.assertEqual(dimms[1].bank_locator, "")
        self.assertEqual(dimms[1].configured_speed_mts, 2933)
        self.assertEqual(dimms[1].size_bytes, 16384 * 1024**2)

        rendered = proxmox_compute_metrics.render_metrics(
            [],
            [],
            datetime.datetime(2026, 8, 9, tzinfo=datetime.UTC),
            cpu_frequencies=[
                proxmox_compute_metrics.CpuFrequency(
                    cpu="0",
                    frequency_hertz=3_450_000_000.0,
                    min_hertz=800_000_000.0,
                    max_hertz=4_900_000_000.0,
                    governor="schedutil",
                    driver="intel_pstate",
                ),
            ],
            cpu_temperatures=[
                proxmox_compute_metrics.CpuTemperature(
                    hwmon="hwmon1",
                    chip="coretemp",
                    sensor="temp1",
                    label="Package id 0",
                    temperature_celsius=51.25,
                    max_celsius=80.0,
                    crit_celsius=100.0,
                ),
            ],
            cpu_cstates=[
                proxmox_compute_metrics.CpuCstate(
                    cpu="0",
                    state="C6",
                    residency_seconds=12.5,
                    entries=900,
                ),
            ],
            package_cstates=[
                proxmox_compute_metrics.PackageCstate(state="PC6", ticks=256),
            ],
            slp_s0_residency_seconds=4.5,
            host_power=[
                proxmox_compute_metrics.HostPowerMetric(
                    source="rapl",
                    zone="intel-rapl:0",
                    name="package-0",
                    energy_joules_total=9876.54321,
                    power_limit_watts=65.0,
                ),
                proxmox_compute_metrics.HostPowerMetric(
                    source="hwmon",
                    zone="hwmon4:power1",
                    name="acpi_power_meter:power1",
                    power_watts=84.5,
                ),
            ],
            dram_modules=dimms,
        )
        for expected in (
            'proxmox_cpu_frequency_hertz{cpu="0"} 3450000000',
            'proxmox_cpu_scaling_governor_info{cpu="0",governor="schedutil",driver="intel_pstate"} 1',
            'proxmox_cpu_temperature_celsius{hwmon="hwmon1",chip="coretemp",sensor="temp1",label="Package id 0"} 51.25',
            'proxmox_cpu_cstate_residency_seconds_total{cpu="0",state="C6"} 12.500000',
            'proxmox_cpu_cstate_entries_total{cpu="0",state="C6"} 900',
            'proxmox_cpu_package_cstate_residency_ticks_total{state="PC6"} 256',
            "proxmox_cpu_slp_s0_residency_seconds_total 4.500000",
            'proxmox_host_power_energy_joules_total{source="rapl",zone="intel-rapl:0",name="package-0"} 9876.543210',
            'proxmox_host_power_limit_watts{source="rapl",zone="intel-rapl:0",name="package-0"} 65.000',
            'proxmox_host_power_watts{source="hwmon",zone="hwmon4:power1",name="acpi_power_meter:power1"} 84.500',
            'proxmox_host_dram_configured_speed_mts{locator="DIMMA1",bank_locator="BANK 0",type="DDR5"} 4800',
            'proxmox_host_dram_rated_speed_mts{locator="DIMMA1",bank_locator="BANK 0",type="DDR5"} 5600',
            'proxmox_host_dram_size_bytes{locator="DIMMA1",bank_locator="BANK 0",type="DDR5"} 34359738368',
        ):
            self.assertIn(expected, rendered)


if __name__ == "__main__":
    unittest.main()
