# HyperMOS

HyperMOS is a Xiaomi HyperOS ROM build and modification project designed to automate ROM unpacking, customization, patching, repacking, and distribution through GitHub Actions.

## Tested Device

| Item | Information |
| --- | --- |
| Device | **Xiaomi 15 Pro** |
| Variant | **China (CN)** |
| Codename | **haotian** |
| Test status | **Tested / Primary test device** |
| ROM base | **Xiaomi HyperOS China ROM** |

> Xiaomi 15 Pro (China) is currently used as the primary device for testing HyperMOS builds.

## Repository Information

- **Project:** HyperMOS
- **Current build script version:** `1.3PS`
- **Platform:** Xiaomi HyperOS
- **Supported Android versions:** **15, 16, and 17**
- **Build sources:** **Xiaomi China (tested)** and **Xiaomi.eu fastboot ZIP (experimental)**
- **Build environment:** GitHub Actions / Ubuntu
- **Build input:** Xiaomi China ROM package URL or Xiaomi.eu fastboot ZIP URL
- **Supported ROM layouts:** `payload.bin`, `super.img`, and `*.new.dat.br`
- **Build process:** Unpack → Debloat → Apply mods → Apply patches → Repack
- **Upload options:** Google Drive via rclone or Pixeldrain
- **Notifications:** Build status and result notifications are supported through Telegram

## Important Notes

**China remains the tested default. Xiaomi.eu source handling is experimental and has not yet passed an end-to-end ROM build and on-device verification.**

Xiaomi.eu ZIP filenames (`xiaomi.eu_<DEVICE>_<VERSION>_...`) select
`rom_source=xiaomi_eu`, independently from the `CNXM` base region tag.
This enables `bin/modfile/UpdateFile/EU/update.sh` to remove only stock
`/product/priv-app/XiaomiEUExt`. All existing China/shared mods are still
applied, but the China-only `NOTIFICATION_FIX` stage is skipped; EU retains
its original notification/PowerKeeper behavior. The final ROM filename uses
`XEU` instead of `CN` to distinguish the build source.

Other Global, EEA, India, Taiwan, Russia, Indonesia, Turkey, and unrelated
non-China ROM bases have not been validated for this pipeline.

Always keep a working backup and make sure you know how to restore the original firmware before flashing a modified ROM.

## HyperMOS Core

HyperMOS Core is a Linux host CLI. Build it with `cargo +stable build --release --locked`.
To use it locally, set `HYPERMOS_CORE_BIN` to the absolute path of
`target/release/hypermos-core` before running the existing build commands.
In GitHub Actions, enable `hypermos_core` on either ROM workflow.
Leave it disabled to use the existing Python and shell paths.

Core reads raw and numbered Android sparse super images, verifies liblp
geometry and metadata hashes, and extracts selected logical partitions
without a temporary raw super image. It also generates SELinux build
metadata and streams full block OTA conversion from native Brotli when
needed. Batch APK manifest lookups share a build-local package index; aapt
handles unsupported manifests and verifies packages before the debloat
script deletes them. The DEX reader checks identifier bounds and selects the
DEX to disassemble for FixDelayPowerMenu and TNM App Privacy. The filesystem
extractors, Smali compilers, and FastbootD exporter use the established tools.

Enable `benchmark_core` in **HyperMOS ROM Build** for the same-runner
comparisons and cold/warm Cargo timings. Enable `validate_only` in either
workflow to build and check outputs on the runner with uploads and build
notifications disabled. Validation logs include elapsed times for partition
extraction, repacking, and patch modules.

Use `hypermos-core validate --help` for standalone image, super, APK/JAR, DEX
and tree checks. For a raw EROFS-only set, Core can extract independent
partitions in parallel with the native extractor and start larger images
first during repack. Set `HYPERMOS_UNPACK_JOBS` to a worker count from 1 to 4
to try this mode. Sequential unpacking and the original pack order are the
defaults. Errors produce a nonzero exit code. Unresolved relative
symlinks and use of a backup liblp copy are reported as warnings. These
are static checks. Device boot and runtime require testing on hardware.
A super image spanning multiple physical devices and incremental block OTA
commands require tooling beyond this CLI.

## Disclaimer

This project is provided for development, testing, and educational purposes. You are responsible for any changes made to your device and for verifying compatibility before flashing.

## License and Attribution

Copyright (c) 2026 [ngocminhvn](https://github.com/ngocminhvn).

Original HyperMOS code and documentation for which the copyright holders have authority to grant permission are licensed under the [GNU General Public License, version 3](LICENSE) (GPL-3.0-only). The original project is https://github.com/ngocminhvn/HyperMOS.

Redistribution and modification, including commercial distribution, are permitted under the GPLv3 terms. Preserve applicable copyright and license notices and provide corresponding source when required by the license.

**Third-party rights:** Xiaomi firmware, Xiaomi.eu files, and third-party mods, tools, patches, and other bundled assets are not automatically relicensed under GPLv3. Their original licenses and required notices continue to apply. Previously granted rights remain in effect; see the [historical license text](https://github.com/ngocminhvn/HyperMOS/blob/b0b89eb4cbe156ecfaefa4e586b1d1362f04640c/LICENSE) for earlier grants.
