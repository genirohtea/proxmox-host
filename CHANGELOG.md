# Changelog

## [1.1.0](https://github.com/genirohtea/proxmox-host/compare/v1.0.0...v1.1.0) (2026-12-29)


### Features

* **admin user:** added admin user creation to prevent root usage ([5fc9b94](https://github.com/genirohtea/proxmox-host/commit/5fc9b944ca1d33d17fedf970a0c8a42376fb6355))
* **coral:** added coral firmware installation role ([06c9dac](https://github.com/genirohtea/proxmox-host/commit/06c9dac28928b9ce0023b506737c7807fc2cd4e9))
* **disk health:** add metric baselines and email only on warnings ([40ed425](https://github.com/genirohtea/proxmox-host/commit/40ed4252eb542f4da04175777f47ef544b7575ab))
* **disk health:** moved physical disk monitoring into dedicated role ([4e8fa08](https://github.com/genirohtea/proxmox-host/commit/4e8fa08d81ce7aabbc1929e1f2fb1e80c509cca5))
* **download isos:** added role that downloads common VM images ([0248b62](https://github.com/genirohtea/proxmox-host/commit/0248b62a5e15150c240386000371e3ef59dc463e))
* **download isos:** updated download ISOs to rename downloaded ISOs to be more terraform friendly ([e51a815](https://github.com/genirohtea/proxmox-host/commit/e51a815b7be259a4480d47877e689587d5a5be0d))
* **gmail notifications:** added role to setup gmail notifications for Proxmox ([71ce932](https://github.com/genirohtea/proxmox-host/commit/71ce932af47d0beebe0896e3410c15a28fe7ae6d))
* **google drive:** added google drive integration for etc backups ([4b77e15](https://github.com/genirohtea/proxmox-host/commit/4b77e1589ed43544dfc53c4462d15cd79aee0da9))
* **gpu passthrough:** added full GPU passthrough role ([a5e9eb0](https://github.com/genirohtea/proxmox-host/commit/a5e9eb0a7bcc6b9e72b0af52effc9087c7151f5b))
* **gpu passthrough:** added Intel Arc and shared VFIO binding ([4c4917f](https://github.com/genirohtea/proxmox-host/commit/4c4917f1297cfe31fb840aafdcd64b0bd31ee726))
* **host tuning:** added CPU scaling and hugepage roles ([44f4088](https://github.com/genirohtea/proxmox-host/commit/44f40888ed058e50fcc439c197f46c8e3acb43e3))
* **hugepages:** support removing a previously managed reservation ([94cec68](https://github.com/genirohtea/proxmox-host/commit/94cec68883eee5299b982d490b8bf2e8ddf61c28))
* **iommu enable:** adds a role that enables IOMMU on the proxmox host ([feb3af6](https://github.com/genirohtea/proxmox-host/commit/feb3af62aec0938e555aefccf9a3b18726e3c52d))
* **ipmi fan control:** adds script PID based IPMI fan control ([d524a19](https://github.com/genirohtea/proxmox-host/commit/d524a19b6c8e4a2253a2badd8bc48c0d0470e543))
* **nvidia vgpu:** added role that enables nvidia vgpu ([c5d20c6](https://github.com/genirohtea/proxmox-host/commit/c5d20c626c1648f1db87b6ecc2dbacd5b0ddd6ab))
* **playbook:** integrated new Proxmox host roles ([f00220d](https://github.com/genirohtea/proxmox-host/commit/f00220d8b0b4eb9083910cc85b52429c2be79713))
* **pve storage:** added storage content management role ([8e880be](https://github.com/genirohtea/proxmox-host/commit/8e880bee0dabfa3e2b8a164ec53bad31174220b8))
* **telemetry_agent:** add host CPU/C-state/power/DRAM metrics and MCE/RAS logs ([9c39981](https://github.com/genirohtea/proxmox-host/commit/9c399818b68e6ec51500baf078feef881ae50aa6))
* **telemetry:** add host GPU, VM/LXC PSI, ZFS pool/dataset, and syslog_identifier telemetry ([74bc9ab](https://github.com/genirohtea/proxmox-host/commit/74bc9ab99095b1694cccba04c961e814f36fe06e))
* **telemetry:** export Proxmox hardware health ([5c20d04](https://github.com/genirohtea/proxmox-host/commit/5c20d04bc80e75fdc8cc1bc6c78e3952fe53461e))
* **telemetry:** push Proxmox metrics and logs ([c6cb447](https://github.com/genirohtea/proxmox-host/commit/c6cb4473e594444e072343a9c62b3b2370acc001))
* **terraform user:** added role to add the terraform user for use with the terraform provider ([afe4249](https://github.com/genirohtea/proxmox-host/commit/afe42498fc367299709909c02023a57836550d23))
* **vfio drivers:** added vfio drivers role that fixes graphics drivers to allow passthrough ([6a135ec](https://github.com/genirohtea/proxmox-host/commit/6a135eca0befb7bbaf1c889f5f8f93a2cdbcbe4a))
* **vfio:** re-enumerate passthrough devices before guest start ([bf13c67](https://github.com/genirohtea/proxmox-host/commit/bf13c679f1c2a07c59bb0e196095fedcf25cb298))
* **zfs:** added ZFS + Smart monitoring for ZFS pools ([b5fd878](https://github.com/genirohtea/proxmox-host/commit/b5fd8782fc7c67f96b1df781e8cbbd4825bfe11c))
* **zfs:** email alerts on unhealthy pools and vdevs ([ff811be](https://github.com/genirohtea/proxmox-host/commit/ff811bedaf537bda1921fea547773920b5544221))


### Bug Fixes

* **ansible callbacks:** updated ansible.posix to 2.2.0 ([c10a0ab](https://github.com/genirohtea/proxmox-host/commit/c10a0ab25e0bc76e385b5bce999c177437031e5c))
* **ansible lint:** fixed lint to ignore line length ([24b8920](https://github.com/genirohtea/proxmox-host/commit/24b8920bfda04202ab165e6122caf23344bb2f86))
* **ansible lint:** resolved pre-commit violations ([9e5cd9e](https://github.com/genirohtea/proxmox-host/commit/9e5cd9ebba1497245a1c17e426a9c374017ec0e3))
* **ansible sudo method:** moved sudo install to after repo fix due to required apt update ([1279fbb](https://github.com/genirohtea/proxmox-host/commit/1279fbbf8eeead3e02cf234e205020053533c231))
* **ansible vars:** fixed issue where feature flags were not being used since they were not in vars ([c81dbbf](https://github.com/genirohtea/proxmox-host/commit/c81dbbf3ed19d69928d09083fbd27f4f7319c6e4))
* **coral:** updated USB passthrough instructions ([37883cf](https://github.com/genirohtea/proxmox-host/commit/37883cfd0c2f728135040c944c4d9f49a1518f98))
* **cpu_microcode:** use hostvars to access allow_reboot variable to ensure correct context is used for reboot permission check ([ae84a1f](https://github.com/genirohtea/proxmox-host/commit/ae84a1fbe4f3992adfbf3dde2d170f702b9d3397))
* **disk health:** don't warn when SMART is unavailable ([16c90e7](https://github.com/genirohtea/proxmox-host/commit/16c90e71c39af6d1ef1cfa6246386f6baaca9142))
* **disk health:** skip scheduled SMART self-tests on SSD and NVMe disks ([47141db](https://github.com/genirohtea/proxmox-host/commit/47141db68cf10b9b65cc5f9a4c472dca8d694b60))
* **driver script:** fixed overlapping flag for use_ssh ([ae4ca00](https://github.com/genirohtea/proxmox-host/commit/ae4ca00ec7b9df46fd302c384ac835aa80aabc63))
* **google drive:** fixed requirements for google drive role ([6e67b1a](https://github.com/genirohtea/proxmox-host/commit/6e67b1ae5da840a4f1aed110764b068eb3b8e294))
* **gpu passthrough:** fixed iommu and vfio being run regardless of gpu_passthrough ([1c1120c](https://github.com/genirohtea/proxmox-host/commit/1c1120c425774de40acd57da9720bc6b14fce80d))
* **intel graphics:** fixed kernel pinning role not being a correct dependency ([0a3ca62](https://github.com/genirohtea/proxmox-host/commit/0a3ca6241dce59f2cb2f9fcc628b8eb2407f8a3f))
* **intel graphics:** fixed meta kernel pinning that wasnt correctly feature flag scoped ([997566c](https://github.com/genirohtea/proxmox-host/commit/997566c3d4d65d33bba6784f67342f24fbbcdd02))
* **intel sriov:** changed kernel dkms module SHA now that bug has been fixed ([dbb43c4](https://github.com/genirohtea/proxmox-host/commit/dbb43c4680764059aec9ba427a0fde5026af9d16))
* **iommu_enable:** fixed false CPU vendor detection ([2349922](https://github.com/genirohtea/proxmox-host/commit/23499221d596f6bf2bce506b724acfc79b9cb214))
* **ipmi fan control:** fixed autostart ansible to fail correctly using rescue ([9855f8b](https://github.com/genirohtea/proxmox-host/commit/9855f8b5c2d15baceaf5dccb7ea2b2a4e9000516))
* **ipmi fan control:** fixed issue where per-host ipmi installation was installing on all hosts ([3bab259](https://github.com/genirohtea/proxmox-host/commit/3bab2590d862c51b90184eb4af9a133fc117035c))
* **ipmi fan control:** retuned solid-state drive cooling ([a50723b](https://github.com/genirohtea/proxmox-host/commit/a50723b5e946cc148339570a29585011276cc313))
* **kernel pinning:** fixed case where kernel pinning as a dependent role was ending its parent role ([1bc2ba8](https://github.com/genirohtea/proxmox-host/commit/1bc2ba814efeb0e0c6cc9c96cf85e99b0bbf4231))
* **kernel pinning:** fixed case where the kernel would not get pinned due to ansible var resolution ([1fd60f1](https://github.com/genirohtea/proxmox-host/commit/1fd60f1a2d784a0cd10becc5c052dbe26ac24c60))
* **molecule:** skip hardware-dependent scaling_governor in molecule tests ([88df00d](https://github.com/genirohtea/proxmox-host/commit/88df00d952ca3c158c493bdb658796613195b56b))
* **molecule:** supply required inventory vars and guard hugepages removal ([68480e3](https://github.com/genirohtea/proxmox-host/commit/68480e36606604cb23d54c2e83bfdadcb3f2ccb1))
* **nvidia vgpu:** fixed kernel pinning required for vGPU + required tooling to install drivers ([30308f1](https://github.com/genirohtea/proxmox-host/commit/30308f179404b82d2f79f891e5446133cfd35ca7))
* **package repos:** enable non-free-firmware on bookworm sources ([60da284](https://github.com/genirohtea/proxmox-host/commit/60da2842619a88aa2ecf615b76d01077d0afe1d5))
* **package repos:** gate bookworm Proxmox repos on release keyring ([ed6aa49](https://github.com/genirohtea/proxmox-host/commit/ed6aa495c76bf6ffab3acfcfddff1f94529d08c7))
* **reboots:** increased host reboot timeout ([1359ff0](https://github.com/genirohtea/proxmox-host/commit/1359ff0d99859e4c96d1f646ba93a8b317871c8e))
* **run script:** simplified run script verbosity and tag addtions ([a6b7204](https://github.com/genirohtea/proxmox-host/commit/a6b7204393e7ff5be67ee4170e10a68b64ffb8e1))
* **terraform:** fixed case where terraform role creation fails if it already exists ([77b4ad9](https://github.com/genirohtea/proxmox-host/commit/77b4ad981cf473abb54f780a9ba6c87d604914af))
* **terraform:** updated to bgp/proxmox terraform provider requiring user with sudo ([2e8ea34](https://github.com/genirohtea/proxmox-host/commit/2e8ea34264b973bfde30c79a782738ba9702d8f4))


### Miscellaneous Chores

* **ci:** update github-actions-template to v2.1.0 ([099d0ff](https://github.com/genirohtea/proxmox-host/commit/099d0ff7e8cbf1edfb628ab83f1b6297b9148585))
* **ci:** update github-actions-template to v2.1.1 ([3d1d220](https://github.com/genirohtea/proxmox-host/commit/3d1d2205dd061aa68fd96d1416681897281710d0))
* **secrets:** add pragma to allowlist git commit SHAs ([8f5692b](https://github.com/genirohtea/proxmox-host/commit/8f5692b4aa3d8f07c6f7de055da88eff7db2cfb7))

## 1.0.0 (2024-04-19)


### Features

* **proxmox host:** added initial proxmox host provisioning ansible playbook ([f5fb328](https://github.com/genirohtea/proxmox-host/commit/f5fb328f9bb14a86e6688d3f00193d2ef2233ad3))
