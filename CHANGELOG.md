# [1.4.0](https://github.com/colac/homelab-proxmox-monitoring/compare/v1.3.1...v1.4.0) (2026-12-28)

### Bug Fixes

* **alerting:** park the TrueNAS rules that have no data ([abab8f8](https://github.com/colac/homelab-proxmox-monitoring/commit/abab8f8b47e9d05cdb8f57481467bdb48933d188))

### Features

* **agent:** add the investigation runner, obs.py and hostctl.py ([56e6878](https://github.com/colac/homelab-proxmox-monitoring/commit/56e687803f82bc86d9752a5be6a0b23d2e11fdca))
* **agent:** read the ntfy tokens from core's encrypted secrets ([fcff5b5](https://github.com/colac/homelab-proxmox-monitoring/commit/fcff5b54b31f6771490625484db1e0f9a6cb7a3e))
* **alerting:** manage Kibana alert rules and API keys as code ([f416eb5](https://github.com/colac/homelab-proxmox-monitoring/commit/f416eb596c358255b5adf924f987d09ec045126b))
* **alerting:** pass the healthchecks ping URL to the notifier play ([507a953](https://github.com/colac/homelab-proxmox-monitoring/commit/507a953f5ac85fb809d24dd4d6b3f1193fd3c16a))
* **alerting:** publish alerts to the private ntfy from the Pi ([8666a99](https://github.com/colac/homelab-proxmox-monitoring/commit/8666a99667bd0a53bd13a50b41d080d712dc2cb5))
* **ansible:** give the monitoring VM the AI agent's account ([6490a35](https://github.com/colac/homelab-proxmox-monitoring/commit/6490a358fdd25f6382828adabcc2005a09f57215))

## [1.3.1](https://github.com/colac/homelab-proxmox-monitoring/compare/v1.3.0...v1.3.1) (2026-11-10)


### Bug Fixes

* **update:** report Fleet Server's version from its own container ([c556f69](https://github.com/colac/homelab-proxmox-monitoring/commit/c556f69957daf1fd564dd7d48817f6c4d6afe624))

# [1.3.0](https://github.com/colac/homelab-proxmox-monitoring/compare/v1.2.0...v1.3.0) (2026-10-23)


### Features

* **ansible:** adopt the homelab update procedure for the monitoring vm ([b7935e0](https://github.com/colac/homelab-proxmox-monitoring/commit/b7935e04312254f97f1c990a5cb00fb8e196606d))
* **ansible:** enroll core's pi-hole and fix the monitoring agent's exporters ([52edffd](https://github.com/colac/homelab-proxmox-monitoring/commit/52edffdce52bd3fdf7bd315a9a5759c543cde8ea))

# [1.2.0](https://github.com/colac/homelab-proxmox-monitoring/compare/v1.1.0...v1.2.0) (2026-10-07)


### Features

* **mise:** deps:dev also points Terraform at the sibling core ([d945c89](https://github.com/colac/homelab-proxmox-monitoring/commit/d945c89efb42b29d729ee2b2c608e27eae902a9e))

# [1.1.0](https://github.com/colac/homelab-proxmox-monitoring/compare/v1.0.0...v1.1.0) (2026-10-06)


### Features

* standalone monitoring repo with mise and per-command secrets ([1d8fdf6](https://github.com/colac/homelab-proxmox-monitoring/commit/1d8fdf657d0abbd079aefafd0a5972efaf4a8ee8))

# 1.0.0 (2026-10-06)


### Bug Fixes

* **docker_data:** keep containerd images on the data disk ([6cf7a8a](https://github.com/colac/homelab-proxmox-monitoring/commit/6cf7a8a9bea726ab02bb5264dafb73b3f6adc148))


### Features

* convert tf to module & docs ([e41d4ed](https://github.com/colac/homelab-proxmox-monitoring/commit/e41d4ed598f2673e802863a66520d1332b281676))
* deployed nextcloud+TrueNAS(manual) ([3105c64](https://github.com/colac/homelab-proxmox-monitoring/commit/3105c64e558551e630061547e587fc47cf36a697))
* packer+terraform working ([86ad337](https://github.com/colac/homelab-proxmox-monitoring/commit/86ad337ba338ecfc715efcaf5804309a5e6692bf))
* single-VM Elastic monitoring stack, SOPS secrets, Ubuntu 26.04 template ([cba676c](https://github.com/colac/homelab-proxmox-monitoring/commit/cba676c82c887504ff21eb720402144835c38a2a))
