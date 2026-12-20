"""Focused tests for ZFS vdev Prometheus reporting."""

import datetime
import importlib.util
import pathlib
import tempfile
import unittest

_SCRIPT = pathlib.Path(__file__).parents[1] / "files" / "zfs_pool_check.py"
_SPEC = importlib.util.spec_from_file_location("zfs_pool_check", _SCRIPT)
assert _SPEC is not None and _SPEC.loader is not None
zfs_pool_check = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(zfs_pool_check)


class ZfsVdevMetricsTest(unittest.TestCase):
    def test_parse_vdev_health_omits_pool_and_tracks_classes(self) -> None:
        status = """
  pool: tank
  state: DEGRADED
config:

        NAME                         STATE     READ WRITE CKSUM
        tank                         DEGRADED     0     0     0
          mirror-0                   DEGRADED     0     0     0
            /dev/disk/by-id/disk-a   ONLINE       0     0     0
            /dev/disk/by-id/disk-b   FAULTED      2     0     0
        cache
          /dev/nvme0n1               ONLINE       0     0     0
        spares
          /dev/sdc                   AVAIL

errors: No known data errors
"""
        vdevs = zfs_pool_check.parse_vdev_health("tank", status)
        self.assertEqual(
            [(item.vdev, item.vdev_class, item.state) for item in vdevs],
            [
                ("mirror-0", "data", "DEGRADED"),
                ("/dev/disk/by-id/disk-a", "data", "ONLINE"),
                ("/dev/disk/by-id/disk-b", "data", "FAULTED"),
                ("/dev/nvme0n1", "cache", "ONLINE"),
                ("/dev/sdc", "spares", "AVAIL"),
            ],
        )

    def test_write_vdev_metrics_marks_failed_state_unhealthy(self) -> None:
        vdevs = [
            zfs_pool_check.VdevHealth("tank", "mirror-0", "data", "DEGRADED"),
            zfs_pool_check.VdevHealth("tank", "/dev/sda", "data", "ONLINE"),
        ]
        with tempfile.TemporaryDirectory() as directory:
            path = pathlib.Path(directory) / "zfs.prom"
            zfs_pool_check.write_vdev_metrics(
                str(path),
                vdevs,
                datetime.datetime(2026, 8, 9, tzinfo=datetime.timezone.utc),
            )
            output = path.read_text(encoding="utf-8")
        self.assertIn('vdev="mirror-0",class="data",state="DEGRADED"} 0', output)
        self.assertIn('vdev="/dev/sda",class="data",state="ONLINE"} 1', output)
        self.assertIn(
            "proxmox_zfs_vdev_last_collection_timestamp_seconds 1786233600",
            output,
        )

    def test_parse_vdev_errors_and_scan_status(self) -> None:
        status = "\n".join(
            [
                "  pool: rpool",
                " state: ONLINE",
                "  scan: scrub repaired 0B in 00:05:12 with 0 errors on Sun Aug  9 00:36:35 2026",
                "config:",
                "",
                "        NAME                               STATE     READ WRITE CKSUM",
                "        rpool                              ONLINE       0     0     0",
                "          mirror-0                         ONLINE       0     0     0",
                "            /dev/disk/by-id/nvme-a         ONLINE       1     2     3",
                "            /dev/disk/by-id/nvme-b         ONLINE       0     0     0",
                "        spares",
                "          /dev/sdc                         AVAIL",
                "",
                "errors: No known data errors",
            ],
        )
        vdevs = zfs_pool_check.parse_vdev_health("rpool", status)
        self.assertEqual(vdevs[1].read_errors, 1)
        self.assertEqual(vdevs[1].write_errors, 2)
        self.assertEqual(vdevs[1].checksum_errors, 3)
        self.assertIsNone(vdevs[3].read_errors)

        scan = zfs_pool_check.parse_scan_status("rpool", status)
        self.assertFalse(scan.scrub_in_progress)
        self.assertFalse(scan.resilver_in_progress)
        self.assertGreater(scan.last_scrub_unixtime, 0)

        scrubbing = zfs_pool_check.parse_scan_status(
            "rpool",
            "  scan: scrub in progress since Sun Aug  9 00:24:01 2026\n",
        )
        self.assertTrue(scrubbing.scrub_in_progress)
        self.assertFalse(scrubbing.resilver_in_progress)
        self.assertEqual(scrubbing.last_scrub_unixtime, 0)

        resilvering = zfs_pool_check.parse_scan_status(
            "rpool",
            "  scan: resilver in progress since Sun Aug  9 00:24:01 2026\n",
        )
        self.assertFalse(resilvering.scrub_in_progress)
        self.assertTrue(resilvering.resilver_in_progress)

    def test_parse_pool_list_capacity_and_datasets_and_write_all(self) -> None:
        # Real OpenZFS `zpool list -vHp <pool>` format:
        # 10 tab-delimited columns (name,size,alloc,free,ckpoint,expandsz,frag,cap,dedup,health)
        # with space-separated class headers (`special`, `cache`, `spare`).
        list_output = "\n".join(
            [
                "rpool\t1000000000\t400000000\t600000000\t-\t-\t12%\t40%\t1.00x\tONLINE",
                "\tmirror-0\t800000000\t320000000\t480000000\t-\t-\t10%\t40%\t-\tONLINE",
                "\t\t/dev/nvme0n1\t-\t-\t-\t-\t-\t-\t-\t-\tONLINE",
                "\t\t/dev/nvme1n1\t-\t-\t-\t-\t-\t-\t-\t-\tONLINE",
                "special  -  -  -  -  -  -  -  -  -",
                "\tmirror-1\t200000000\t80000000\t120000000\t-\t-\t20%\t40%\t-\tONLINE",
                "\t\t/dev/nvme2n1\t-\t-\t-\t-\t-\t-\t-\t-\tONLINE",
                "cache  -  -  -  -  -  -  -  -  -",
                "\t/dev/nvme3n1\t100000000\t50000000\t50000000\t-\t-\t-\t50%\t-\tONLINE",
                "spare  -  -  -  -  -  -  -  -  -",
                "\t/dev/nvme4n1\t800000000\t0\t800000000\t-\t-\t-\t0%\t-\tAVAIL",
            ],
        )
        pool_cap, cls_caps = zfs_pool_check.parse_pool_list_capacity(
            "rpool",
            list_output,
        )
        assert pool_cap is not None
        self.assertEqual(pool_cap.size_bytes, 1000000000)
        self.assertEqual(pool_cap.allocated_bytes, 400000000)
        self.assertEqual(pool_cap.capacity_percent, 40.0)
        self.assertEqual(pool_cap.fragmentation_percent, 12.0)

        cls_by_name = {c.vdev_class: c for c in cls_caps}
        self.assertEqual(set(cls_by_name.keys()), {"data", "special", "cache"})
        self.assertEqual(cls_by_name["data"].size_bytes, 800000000)
        self.assertAlmostEqual(cls_by_name["data"].fragmentation_percent or 0.0, 10.0)
        self.assertEqual(cls_by_name["special"].size_bytes, 200000000)
        self.assertAlmostEqual(cls_by_name["special"].capacity_percent, 40.0)
        self.assertAlmostEqual(
            cls_by_name["special"].fragmentation_percent or 0.0,
            20.0,
        )
        self.assertIsNone(cls_by_name["cache"].fragmentation_percent)

        ds_output = "\n".join(
            [
                "rpool\tfilesystem\t400000000\t600000000\t1048576\t1048576\t0\t1.35x\tnone",
                "rpool/data/vm-100-disk-0\tvolume\t100000000\t600000000\t80000000\t80000000\t20000000\t1.10x\t-",
            ],
        )
        datasets = zfs_pool_check.parse_dataset_usage("rpool", ds_output)
        self.assertEqual(len(datasets), 2)
        self.assertAlmostEqual(datasets[0].compress_ratio, 1.35)
        self.assertEqual(datasets[0].quota_bytes, 0)
        self.assertEqual(datasets[1].dataset_type, "volume")
        self.assertEqual(datasets[1].used_by_snapshots_bytes, 20000000)

        vdevs = [
            zfs_pool_check.VdevHealth("rpool", "mirror-0", "data", "ONLINE", 1, 2, 3),
        ]
        scans = [zfs_pool_check.PoolScanStatus("rpool", False, False, 1786233600)]
        with tempfile.TemporaryDirectory() as directory:
            path = pathlib.Path(directory) / "zfs.prom"
            zfs_pool_check.write_vdev_metrics(
                str(path),
                vdevs,
                datetime.datetime(2026, 8, 9, tzinfo=datetime.timezone.utc),
                scan_statuses=scans,
                pool_capacities=[pool_cap],
                class_capacities=cls_caps,
                datasets=datasets,
            )
            output = path.read_text(encoding="utf-8")

        for expected in (
            'proxmox_zfs_vdev_read_errors_total{pool="rpool",vdev="mirror-0",class="data"} 1',
            'proxmox_zfs_vdev_write_errors_total{pool="rpool",vdev="mirror-0",class="data"} 2',
            'proxmox_zfs_vdev_checksum_errors_total{pool="rpool",vdev="mirror-0",class="data"} 3',
            'proxmox_zfs_scrub_in_progress{pool="rpool"} 0',
            'proxmox_zfs_resilver_in_progress{pool="rpool"} 0',
            'proxmox_zfs_last_scrub_unixtime_seconds{pool="rpool"} 1786233600',
            'proxmox_zfs_pool_size_bytes{pool="rpool"} 1000000000',
            'proxmox_zfs_pool_capacity_percent{pool="rpool"} 40.00',
            'proxmox_zfs_vdev_class_allocated_bytes{pool="rpool",class="special"} 80000000',
            'proxmox_zfs_vdev_class_capacity_percent{pool="rpool",class="cache"} 50.00',
            'proxmox_zfs_dataset_used_bytes{pool="rpool",dataset="rpool/data/vm-100-disk-0",type="volume"} 100000000',
            'proxmox_zfs_dataset_compress_ratio{pool="rpool",dataset="rpool",type="filesystem"} 1.35',
            'proxmox_zfs_dataset_quota_bytes{pool="rpool",dataset="rpool",type="filesystem"} 0',
        ):
            self.assertIn(expected, output)


if __name__ == "__main__":
    unittest.main()
