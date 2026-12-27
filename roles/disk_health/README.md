# Disk Health

Installs a periodic physical-disk health report for Proxmox. The report is always logged locally and is emailed through `proxmox-mail-forward` only when warnings are present unless
`disk_health_email_on_ok: true` is set, so delivery follows the notification target configured in Proxmox.

Every physical disk reported by `lsblk` is checked, excluding loop, zram, device-mapper, and ZFS zvol devices. Reports include:

- device path, model, and size;
- overall SMART health and latest self-test result;
- SATA temperature, power-on hours, wear, reallocated sectors, pending sectors, offline-uncorrectable sectors, and UDMA CRC errors;
- NVMe temperature, available spare, spare threshold, percentage used, data units written, power-on hours, unsafe shutdowns, and media/data-integrity errors.

A device that exposes no SMART data at all -- a USB flash drive behind a bridge with no SAT passthrough, for example -- is still listed, with a health of `SMART not available`, but does not raise a warning and
is skipped for self-tests. Only a disk that reports a health verdict and fails it, or that trips a metric threshold, counts toward the warning total that triggers a `WARNING` email (or sets the `OK`/`WARNING`
subject line when `disk_health_email_on_ok: true`).

Historical cumulative error counters (`udma_crc_errors`, `reallocated_sectors`, `pending_sectors`, `offline_uncorrectable`, `media_integrity_errors`) can be baselined per disk serial number via
`disk_health_metric_baselines`. Always quote serial numbers in YAML so numeric- or octal-looking serials are not coerced. A baselined counter is still printed in every report alongside `(baseline: N)` and
raises a warning only if its value increases above `N`. If the baselines file fails to load at runtime, the report still runs with no baselines and sends a `WARNING` email noting the configuration error.

Prometheus SMART collection belongs to the `telemetry_agent` role's upstream `smartctl_exporter`. This role remains responsible for the human-readable report and scheduled self-tests, avoiding a second
implementation of SMART metric parsing.

On Sundays, the role starts alternating short and long SMART self-tests on rotational (HDD) disks. Odd weeks use short tests and even weeks use long tests, preserving the schedule previously owned by the ZFS
role. SSD and NVMe devices are skipped by default (`disk_health_enable_ssd_self_tests: false`) because NVMe self-tests can severely degrade synchronous write latency on ZFS VM pools while ZFS scrubs and
`smartctl_exporter` already cover flash health.

## Role variables

- `disk_health_on_calendar`: systemd calendar expression. Default: `*-*-* 04:00:00`.
- `disk_health_email_recipient`: report recipient. Default: `root`.
- `disk_health_enable_email`: allow sending report emails (warnings only by default, or all reports when `disk_health_email_on_ok: true`). Default: `true`.
- `disk_health_email_on_ok`: also send an `OK` email when no warnings are detected. Default: `false`.
- `disk_health_enable_self_tests`: schedule Sunday SMART tests on rotational disks. Default: `true`.
- `disk_health_enable_ssd_self_tests`: also include SSD and NVMe devices in scheduled Sunday SMART tests. Default: `false`.
- `disk_health_log_file`: report log. Default: `/var/log/disk_health.log`.
- `disk_health_baselines_file`: JSON file storing per-disk metric baselines. Default: `/etc/disk_health/baselines.json`.
- `disk_health_metric_baselines`: mapping of disk serial number to cumulative error-counter baselines. Default: `{}`.

## Example

```yaml
- hosts: proxmox
  roles:
    - role: disk_health
      disk_health_on_calendar: "*-*-* 05:30:00"
      disk_health_metric_baselines:
        "1940E222C00F":
          udma_crc_errors: 1
```

## License

BSD-3-Clause
