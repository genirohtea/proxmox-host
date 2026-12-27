"""Focused parser tests for the disk health reporter."""

import dataclasses
import datetime
import importlib.util
import json
import pathlib
import subprocess
import tempfile
import unittest
from unittest import mock

_SCRIPT = pathlib.Path(__file__).parents[1] / "files" / "disk_health.py"
_SPEC = importlib.util.spec_from_file_location("disk_health", _SCRIPT)
assert _SPEC is not None and _SPEC.loader is not None
disk_health = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(disk_health)


class DiskHealthParserTest(unittest.TestCase):
    """Verify representative smartctl output from SATA and NVMe devices."""

    def test_sata_metrics(self) -> None:
        output = """
194 Temperature_Celsius     0x0022  100 100 000 Old_age Always - 31
  9 Power_On_Hours          0x0032  099 099 000 Old_age Always - 12345
177 Wear_Leveling_Count     0x0013  095 095 000 Pre-fail Always - 5
  5 Reallocated_Sector_Ct   0x0033  100 100 010 Pre-fail Always - 2
197 Current_Pending_Sector  0x0012  100 100 000 Old_age Always - 3
198 Offline_Uncorrectable   0x0010  100 100 000 Old_age Offline - 4
199 UDMA_CRC_Error_Count    0x003e  200 200 000 Old_age Always - 6
"""
        metrics = disk_health.parse_sata_metrics(output)
        self.assertEqual(metrics["temperature"], "31")
        self.assertEqual(metrics["power_on_hours"], "12345")
        self.assertEqual(metrics["wear"], "5")
        self.assertEqual(metrics["reallocated_sectors"], "2")
        self.assertEqual(metrics["pending_sectors"], "3")
        self.assertEqual(metrics["offline_uncorrectable"], "4")
        self.assertEqual(metrics["udma_crc_errors"], "6")

    def test_sata_media_wearout_fallback(self) -> None:
        output = "233 Media_Wearout_Indicator 0x0032 099 099 000 Old_age Always - 88\n"
        self.assertEqual(disk_health.parse_sata_metrics(output)["wear"], "88")

    def test_nvme_metrics(self) -> None:
        output = """
Temperature:                        42 Celsius
Available Spare:                   98%
Available Spare Threshold:         10%
Percentage Used:                   12%
Data Units Written:                1,234,567 [632 GB]
Power On Hours:                    5,432
Unsafe Shutdowns:                  7
Media and Data Integrity Errors:   2
"""
        metrics = disk_health.parse_nvme_metrics(output)
        self.assertEqual(metrics["temperature"], "42 Celsius")
        self.assertEqual(metrics["available_spare"], "98%")
        self.assertEqual(metrics["available_spare_threshold"], "10%")
        self.assertEqual(metrics["percentage_used"], "12%")
        self.assertEqual(metrics["data_units_written"], "1,234,567 [632 GB]")
        self.assertEqual(metrics["power_on_hours"], "5,432")
        self.assertEqual(metrics["unsafe_shutdowns"], "7")
        self.assertEqual(metrics["media_integrity_errors"], "2")

    def test_warning_indicators(self) -> None:
        sata_warnings = disk_health._metric_warnings(
            "SATA",
            {
                "reallocated_sectors": "1",
                "pending_sectors": "0",
                "offline_uncorrectable": "2",
                "udma_crc_errors": "3",
            },
        )
        self.assertEqual(len(sata_warnings), 3)

        nvme_warnings = disk_health._metric_warnings(
            "NVMe",
            {
                "available_spare": "9%",
                "available_spare_threshold": "10%",
                "percentage_used": "100%",
                "media_integrity_errors": "1",
            },
        )
        self.assertEqual(len(nvme_warnings), 3)

    def test_health_and_self_test_parsing(self) -> None:
        health = disk_health._parse_health(
            "SMART overall-health self-assessment test result: PASSED\n",
        )
        self.assertEqual(health, "PASSED")
        latest = disk_health._latest_self_test(
            "# 1  Short offline Completed without error 00% 1234 -\n",
        )
        self.assertIn("Completed without error", latest)

    def test_disk_without_smart_does_not_warn(self) -> None:
        # A USB flash drive behind a bridge smartctl cannot talk SAT to. It
        # reports no health verdict, which is not a fault -- it must not push
        # the whole report into WARNING.
        output = (
            "/dev/sde: Unknown USB bridge [0x154b:0x1007 (0x110)]\n"
            "Please specify device type with the -d option.\n"
        )
        report = self._inspect_with_smartctl_output(
            disk_health.Disk(path="/dev/sde", model="USB 3.2.2 FD", size_bytes=500),
            output,
            returncode=1,
        )
        self.assertEqual(report.health, "SMART not available")
        self.assertEqual(report.warnings, [])

    def test_failing_smart_health_still_warns(self) -> None:
        report = self._inspect_with_smartctl_output(
            disk_health.Disk(path="/dev/sda", model="Dying SSD", size_bytes=500),
            "SMART overall-health self-assessment test result: FAILED!\n",
            returncode=0,
        )
        self.assertEqual(report.warnings, ["Overall SMART health: FAILED!"])

    def _inspect_with_smartctl_output(
        self,
        disk: "disk_health.Disk",
        output: str,
        returncode: int,
    ) -> "disk_health.DiskReport":
        with mock.patch.object(
            disk_health,
            "_run",
            side_effect=lambda _command: subprocess.CompletedProcess(
                [],
                returncode,
                stdout=output,
                stderr="",
            ),
        ):
            return disk_health.inspect_disk(disk)

    def test_virtual_zvols_are_not_physical_disks(self) -> None:
        devices = {
            "blockdevices": [
                {
                    "name": "sda",
                    "type": "disk",
                    "model": "Physical",
                    "size": 10,
                    "serial": "SER-SDA",
                    "rota": True,
                },
                {
                    "name": "nvme0n1",
                    "type": "disk",
                    "model": "NVMe",
                    "size": 20,
                    "serial": "SER-NVME",
                    "rota": False,
                },
                {"name": "zd0", "type": "disk", "model": None, "size": 1},
                {"name": "zd112", "type": "disk", "model": None, "size": 2},
            ],
        }
        with mock.patch.object(
            disk_health,
            "_run",
            side_effect=lambda _command: subprocess.CompletedProcess(
                [],
                0,
                stdout=json.dumps(devices),
                stderr="",
            ),
        ):
            disks = disk_health.list_physical_disks()
        self.assertEqual([disk.path for disk in disks], ["/dev/nvme0n1", "/dev/sda"])
        self.assertEqual([disk.serial for disk in disks], ["SER-NVME", "SER-SDA"])
        self.assertEqual([disk.rotational for disk in disks], [False, True])

    def test_metric_baselines_suppress_at_threshold_and_warn_above(self) -> None:
        sata_metrics = {"udma_crc_errors": "4", "reallocated_sectors": "0"}
        self.assertEqual(
            disk_health._metric_warnings(
                "SATA",
                sata_metrics,
                {"udma_crc_errors": 4},
            ),
            [],
        )
        self.assertEqual(
            disk_health._metric_warnings(
                "SATA",
                {"udma_crc_errors": "5"},
                {"udma_crc_errors": 4},
            ),
            ["UDMA CRC errors: 5 (baseline: 4)"],
        )

        nvme_metrics = {"media_integrity_errors": "2"}
        self.assertEqual(
            disk_health._metric_warnings(
                "NVMe",
                nvme_metrics,
                {"media_integrity_errors": 2},
            ),
            [],
        )
        self.assertEqual(
            disk_health._metric_warnings(
                "NVMe",
                {"media_integrity_errors": "3"},
                {"media_integrity_errors": 2},
            ),
            ["Media/data-integrity errors: 3 (baseline: 2)"],
        )

    def test_format_report_displays_serial_and_baseline(self) -> None:
        report = disk_health.DiskReport(
            disk=disk_health.Disk(
                path="/dev/sda",
                model="CT1000MX500SSD1",
                size_bytes=1000,
                serial="1940E222C00F",
            ),
            protocol="SATA",
            health="PASSED",
            metrics={"udma_crc_errors": "1"},
            latest_self_test="No self-tests have been logged",
            warnings=[],
            smartctl_exit_status=0,
            baselines={"udma_crc_errors": 1},
        )
        rendered = disk_health.format_report(report)
        self.assertIn("  Serial: 1940E222C00F", rendered)
        self.assertIn("  UDMA CRC Errors: 1 (baseline: 1)", rendered)
        self.assertIn("  Indicators: OK", rendered)

    def test_cross_protocol_baseline_warns(self) -> None:
        self.assertEqual(
            disk_health._metric_warnings(
                "NVMe",
                {},
                {"udma_crc_errors": 1},
            ),
            ["Baseline metric 'udma_crc_errors' does not apply to NVMe disk"],
        )
        self.assertEqual(
            disk_health._metric_warnings(
                "SATA",
                {},
                {"media_integrity_errors": 1},
            ),
            ["Baseline metric 'media_integrity_errors' does not apply to SATA disk"],
        )

    def test_load_baselines_parses_valid_json_and_rejects_invalid(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            valid = pathlib.Path(tmpdir) / "baselines.json"
            valid.write_text(
                json.dumps(
                    {
                        "1940E222C00F": {
                            "udma_crc_errors": 1,
                            "unknown_metric": 99,
                        },
                    },
                ),
                encoding="utf-8",
            )
            with self.assertLogs("disk_health", level="WARNING") as logs:
                loaded = disk_health.load_baselines(str(valid))
            self.assertEqual(loaded, {"1940E222C00F": {"udma_crc_errors": 1}})
            self.assertTrue(
                any("unknown_metric" in entry for entry in logs.output),
            )

            invalid_neg = pathlib.Path(tmpdir) / "neg.json"
            invalid_neg.write_text(
                json.dumps({"SERIAL1": {"udma_crc_errors": -1}}),
                encoding="utf-8",
            )
            with self.assertRaises(RuntimeError):
                disk_health.load_baselines(str(invalid_neg))

            invalid_bool = pathlib.Path(tmpdir) / "bool.json"
            invalid_bool.write_text(
                json.dumps({"SERIAL1": {"udma_crc_errors": True}}),
                encoding="utf-8",
            )
            with self.assertRaises(RuntimeError):
                disk_health.load_baselines(str(invalid_bool))

            invalid_json = pathlib.Path(tmpdir) / "bad.json"
            invalid_json.write_text("{not json", encoding="utf-8")
            with self.assertRaises(RuntimeError):
                disk_health.load_baselines(str(invalid_json))

            non_object = pathlib.Path(tmpdir) / "list.json"
            non_object.write_text("[]", encoding="utf-8")
            with self.assertRaises(RuntimeError):
                disk_health.load_baselines(str(non_object))

            duplicate_serial = pathlib.Path(tmpdir) / "dup.json"
            duplicate_serial.write_text(
                json.dumps(
                    {
                        "SERIAL1": {"udma_crc_errors": 1},
                        "SERIAL1 ": {"udma_crc_errors": 2},
                    },
                ),
                encoding="utf-8",
            )
            with self.assertRaises(RuntimeError):
                disk_health.load_baselines(str(duplicate_serial))

            missing = pathlib.Path(tmpdir) / "missing.json"
            with self.assertRaises(RuntimeError):
                disk_health.load_baselines(str(missing))

            with mock.patch.object(
                disk_health,
                "_DEFAULT_BASELINES_FILE",
                str(missing),
            ):
                self.assertEqual(disk_health.load_baselines(None), {})

    def test_run_wires_baselines_by_serial(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            baselines_path = pathlib.Path(tmpdir) / "baselines.json"
            baselines_path.write_text(
                json.dumps({"SER-A": {"udma_crc_errors": 2}}),
                encoding="utf-8",
            )
            disks = [
                disk_health.Disk(
                    path="/dev/sda",
                    model="SSD-A",
                    size_bytes=100,
                    serial="SER-A",
                ),
                disk_health.Disk(
                    path="/dev/sdb",
                    model="SSD-NoSerial",
                    size_bytes=100,
                    serial="",
                ),
            ]
            smart_outputs = {
                "/dev/sda": (
                    "SMART overall-health self-assessment test result: PASSED\n"
                    "199 UDMA_CRC_Error_Count 0x003e 200 200 000 Old_age Always - 2\n"
                ),
                "/dev/sdb": (
                    "SMART overall-health self-assessment test result: PASSED\n"
                    "199 UDMA_CRC_Error_Count 0x003e 200 200 000 Old_age Always - 0\n"
                ),
            }
            sent = []

            def fake_run(cmd: list[str]) -> subprocess.CompletedProcess:
                if cmd[0] == "smartctl" and cmd[1] == "-a":
                    return subprocess.CompletedProcess(
                        cmd,
                        0,
                        stdout=smart_outputs[cmd[2]],
                        stderr="",
                    )
                return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

            config = disk_health.Config(
                log_file=str(pathlib.Path(tmpdir) / "disk_health.log"),
                recipient="root",
                email_enabled=True,
                self_tests_enabled=False,
                mail_forward_bin=None,
                now=datetime.datetime(2026, 11, 30, 4, 0, 0),
                baselines_file=str(baselines_path),
            )
            with (
                self.assertLogs("disk_health", level="INFO") as logs,
                mock.patch.object(
                    disk_health,
                    "list_physical_disks",
                    return_value=disks,
                ),
                mock.patch.object(disk_health, "_run", side_effect=fake_run),
                mock.patch.object(
                    disk_health,
                    "send_email",
                    side_effect=lambda _cfg, subject, body: (
                        sent.append((subject, body)) or True
                    ),
                ),
            ):
                rc = disk_health.run(config)

            self.assertEqual(rc, 0)
            self.assertEqual(sent, [])
            logged = "\n".join(logs.output)
            self.assertIn("Disks: 2; warnings: 0", logged)
            self.assertIn("UDMA CRC Errors: 2 (baseline: 2)", logged)
            self.assertIn("skipping OK email", logged)

            ok_config = dataclasses.replace(config, email_on_ok=True)
            with (
                self.assertLogs("disk_health", level="INFO"),
                mock.patch.object(
                    disk_health,
                    "list_physical_disks",
                    return_value=disks,
                ),
                mock.patch.object(disk_health, "_run", side_effect=fake_run),
                mock.patch.object(
                    disk_health,
                    "send_email",
                    side_effect=lambda _cfg, subject, body: (
                        sent.append((subject, body)) or True
                    ),
                ),
            ):
                rc = disk_health.run(ok_config)

            self.assertEqual(rc, 0)
            self.assertEqual(len(sent), 1)
            subject, body = sent[0]
            self.assertIn("[Disk Health] OK on ", subject)
            self.assertIn("Disks: 2; warnings: 0", body)
            self.assertIn("UDMA CRC Errors: 2 (baseline: 2)", body)

    def test_run_sends_warning_email_by_default_and_respects_no_email(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            disks = [
                disk_health.Disk(
                    path="/dev/sda",
                    model="SSD-A",
                    size_bytes=100,
                    serial="SER-A",
                ),
            ]
            smart_out = (
                "SMART overall-health self-assessment test result: PASSED\n"
                "199 UDMA_CRC_Error_Count 0x003e 200 200 000 Old_age Always - 3\n"
            )
            sent = []

            def fake_run(cmd: list[str]) -> subprocess.CompletedProcess:
                if cmd[0] == "smartctl" and cmd[1] == "-a":
                    return subprocess.CompletedProcess(
                        cmd,
                        0,
                        stdout=smart_out,
                        stderr="",
                    )
                return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

            config = disk_health.Config(
                log_file=str(pathlib.Path(tmpdir) / "disk_health.log"),
                recipient="root",
                email_enabled=True,
                self_tests_enabled=False,
                mail_forward_bin=None,
                now=datetime.datetime(2026, 11, 30, 4, 0, 0),
                baselines_file=None,
            )
            with (
                self.assertLogs("disk_health", level="WARNING"),
                mock.patch.object(disk_health, "load_baselines", return_value={}),
                mock.patch.object(
                    disk_health,
                    "list_physical_disks",
                    return_value=disks,
                ),
                mock.patch.object(disk_health, "_run", side_effect=fake_run),
                mock.patch.object(
                    disk_health,
                    "send_email",
                    side_effect=lambda _cfg, subject, body: (
                        sent.append((subject, body)) or True
                    ),
                ),
            ):
                rc = disk_health.run(config)

            self.assertEqual(rc, 0)
            self.assertEqual(len(sent), 1)
            subject, body = sent[0]
            self.assertIn("[Disk Health] WARNING on ", subject)
            self.assertIn("Disks: 1; warnings: 1", body)
            self.assertIn("- UDMA CRC errors: 3", body)

            no_email_config = dataclasses.replace(config, email_enabled=False)
            with (
                self.assertLogs("disk_health", level="INFO") as logs,
                mock.patch.object(disk_health, "load_baselines", return_value={}),
                mock.patch.object(
                    disk_health,
                    "list_physical_disks",
                    return_value=disks,
                ),
                mock.patch.object(disk_health, "_run", side_effect=fake_run),
                mock.patch.object(disk_health.subprocess, "run") as mock_subproc,
            ):
                rc = disk_health.run(no_email_config)

            self.assertEqual(rc, 0)
            mock_subproc.assert_not_called()
            self.assertTrue(
                any("Email disabled" in entry for entry in logs.output),
            )

    def test_parse_args_email_flags(self) -> None:
        defaults = disk_health._parse_args([])
        self.assertTrue(defaults.email_enabled)
        self.assertFalse(defaults.email_on_ok)
        self.assertFalse(defaults.ssd_self_tests_enabled)

        with_ok = disk_health._parse_args(["--email-on-ok"])
        self.assertTrue(with_ok.email_enabled)
        self.assertTrue(with_ok.email_on_ok)

        without_email = disk_health._parse_args(["--no-email"])
        self.assertFalse(without_email.email_enabled)
        self.assertFalse(without_email.email_on_ok)

        with_ssd = disk_health._parse_args(["--ssd-self-tests"])
        self.assertTrue(with_ssd.ssd_self_tests_enabled)

    def test_solid_state_detection(self) -> None:
        nvme = disk_health.Disk(
            path="/dev/nvme0n1",
            model="WD_BLACK SN850X 4000GB",
            size_bytes=4000,
            rotational=False,
        )
        sata_ssd = disk_health.Disk(
            path="/dev/sda",
            model="Samsung SSD 870 EVO",
            size_bytes=2000,
            rotational=False,
        )
        sata_ssd_misreported_rota = disk_health.Disk(
            path="/dev/sdb",
            model="Samsung SSD 870 EVO",
            size_bytes=2000,
            rotational=True,
        )
        hdd = disk_health.Disk(
            path="/dev/sdc",
            model="WDC WD140EDGZ",
            size_bytes=14000,
            rotational=True,
        )
        self.assertTrue(disk_health._is_solid_state(nvme, "NVMe", ""))
        self.assertTrue(disk_health._is_solid_state(sata_ssd, "SATA", ""))
        self.assertTrue(
            disk_health._is_solid_state(
                sata_ssd_misreported_rota,
                "SATA",
                "Rotation Rate:    Solid State Device\n",
            ),
        )
        self.assertFalse(
            disk_health._is_solid_state(
                hdd,
                "SATA",
                "Rotation Rate:    7200 rpm\n",
            ),
        )

    def test_parse_rotational_variants(self) -> None:
        self.assertTrue(disk_health._parse_rotational(True))
        self.assertFalse(disk_health._parse_rotational(False))
        self.assertTrue(disk_health._parse_rotational(1))
        self.assertFalse(disk_health._parse_rotational(0))
        self.assertTrue(disk_health._parse_rotational("1"))
        self.assertFalse(disk_health._parse_rotational("0"))
        self.assertTrue(disk_health._parse_rotational("true"))
        self.assertFalse(disk_health._parse_rotational("false"))
        self.assertIsNone(disk_health._parse_rotational(None))
        self.assertIsNone(disk_health._parse_rotational("unknown"))

    def test_run_skips_ssd_and_nvme_self_tests_by_default_on_sunday(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            disks = [
                disk_health.Disk(
                    path="/dev/nvme0n1",
                    model="WD_BLACK SN850X",
                    size_bytes=4000,
                    serial="SER-NVME",
                    rotational=False,
                ),
                disk_health.Disk(
                    path="/dev/sda",
                    model="Samsung SSD 870 EVO",
                    size_bytes=2000,
                    serial="SER-SSD",
                    rotational=False,
                ),
                disk_health.Disk(
                    path="/dev/sdb",
                    model="WDC HDD",
                    size_bytes=14000,
                    serial="SER-HDD",
                    rotational=True,
                ),
                disk_health.Disk(
                    path="/dev/sde",
                    model="USB FD",
                    size_bytes=500,
                    serial="SER-USB",
                    rotational=True,
                ),
            ]
            smart_outputs = {
                "/dev/nvme0n1": (
                    0,
                    "SMART overall-health self-assessment test result: PASSED\n",
                ),
                "/dev/sda": (
                    0,
                    (
                        "Rotation Rate:    Solid State Device\n"
                        "SMART overall-health self-assessment test result: PASSED\n"
                    ),
                ),
                "/dev/sdb": (
                    0,
                    (
                        "Rotation Rate:    7200 rpm\n"
                        "SMART overall-health self-assessment test result: PASSED\n"
                    ),
                ),
                "/dev/sde": (1, "Unknown USB bridge\n"),
            }
            started_commands: list[list[str]] = []

            def fake_run(cmd: list[str]) -> subprocess.CompletedProcess:
                if cmd[0] == "smartctl" and cmd[1] == "-a":
                    rc, out = smart_outputs[cmd[2]]
                    return subprocess.CompletedProcess(cmd, rc, stdout=out, stderr="")
                if cmd[0] == "smartctl" and cmd[1] == "-t":
                    started_commands.append(cmd)
                    return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
                return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

            # Sunday, week 52 (even -> long self-test)
            sunday_even = datetime.datetime(2026, 12, 27, 4, 0, 0)
            config = disk_health.Config(
                log_file=str(pathlib.Path(tmpdir) / "disk_health.log"),
                recipient="root",
                email_enabled=False,
                self_tests_enabled=True,
                mail_forward_bin=None,
                now=sunday_even,
                baselines_file=None,
            )
            with (
                self.assertLogs("disk_health", level="INFO") as logs,
                mock.patch.object(disk_health, "load_baselines", return_value={}),
                mock.patch.object(
                    disk_health,
                    "list_physical_disks",
                    return_value=disks,
                ),
                mock.patch.object(disk_health, "_run", side_effect=fake_run),
            ):
                rc = disk_health.run(config)

            self.assertEqual(rc, 0)
            self.assertEqual(started_commands, [["smartctl", "-t", "long", "/dev/sdb"]])
            logged = "\n".join(logs.output)
            self.assertIn("/dev/nvme0n1: skipped long self-test (SSD/NVMe)", logged)
            self.assertIn("/dev/sda: skipped long self-test (SSD/NVMe)", logged)
            self.assertIn("/dev/sdb: started long self-test", logged)
            self.assertNotIn("/dev/sde: started", logged)
            self.assertNotIn("/dev/sde: skipped", logged)

            # Opting in via ssd_self_tests_enabled=True runs on all SMART disks.
            started_commands.clear()
            opt_in_config = dataclasses.replace(config, ssd_self_tests_enabled=True)
            with (
                self.assertLogs("disk_health", level="INFO"),
                mock.patch.object(disk_health, "load_baselines", return_value={}),
                mock.patch.object(
                    disk_health,
                    "list_physical_disks",
                    return_value=disks,
                ),
                mock.patch.object(disk_health, "_run", side_effect=fake_run),
            ):
                rc = disk_health.run(opt_in_config)

            self.assertEqual(rc, 0)
            self.assertEqual(
                started_commands,
                [
                    ["smartctl", "-t", "long", "/dev/nvme0n1"],
                    ["smartctl", "-t", "long", "/dev/sda"],
                    ["smartctl", "-t", "long", "/dev/sdb"],
                ],
            )

    def test_run_continues_with_warning_when_baselines_file_fails(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            bad_path = pathlib.Path(tmpdir) / "bad.json"
            bad_path.write_text("{broken", encoding="utf-8")
            disks = [
                disk_health.Disk(
                    path="/dev/sda",
                    model="SSD-A",
                    size_bytes=100,
                    serial="SER-A",
                ),
            ]
            smart_out = (
                "SMART overall-health self-assessment test result: PASSED\n"
                "199 UDMA_CRC_Error_Count 0x003e 200 200 000 Old_age Always - 1\n"
            )
            sent = []

            def fake_run(cmd: list[str]) -> subprocess.CompletedProcess:
                if cmd[0] == "smartctl" and cmd[1] == "-a":
                    return subprocess.CompletedProcess(
                        cmd,
                        0,
                        stdout=smart_out,
                        stderr="",
                    )
                return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

            config = disk_health.Config(
                log_file=str(pathlib.Path(tmpdir) / "disk_health.log"),
                recipient="root",
                email_enabled=True,
                self_tests_enabled=False,
                mail_forward_bin=None,
                now=datetime.datetime(2026, 11, 30, 4, 0, 0),
                baselines_file=str(bad_path),
            )
            with (
                self.assertLogs("disk_health", level="ERROR"),
                mock.patch.object(
                    disk_health,
                    "list_physical_disks",
                    return_value=disks,
                ),
                mock.patch.object(disk_health, "_run", side_effect=fake_run),
                mock.patch.object(
                    disk_health,
                    "send_email",
                    side_effect=lambda _cfg, subject, body: (
                        sent.append((subject, body)) or True
                    ),
                ),
            ):
                rc = disk_health.run(config)

            self.assertEqual(rc, 0)
            self.assertEqual(len(sent), 1)
            subject, body = sent[0]
            self.assertIn("WARNING on", subject)
            self.assertIn("Disks: 1; warnings: 2", body)
            self.assertIn("Configuration warnings:", body)
            self.assertIn("Baselines not loaded", body)
            self.assertIn("- UDMA CRC errors: 1", body)


if __name__ == "__main__":
    unittest.main()
