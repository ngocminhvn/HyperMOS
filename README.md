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

## Disclaimer

This project is provided for development, testing, and educational purposes. You are responsible for any changes made to your device and for verifying compatibility before flashing.

## License and Attribution

Copyright (c) 2026 [ngocminhvn](https://github.com/ngocminhvn).

Original HyperMOS code and documentation for which the copyright holders have authority to grant permission are licensed under the [GNU General Public License, version 3](LICENSE) (GPL-3.0-only). The original project is https://github.com/ngocminhvn/HyperMOS.

Redistribution and modification, including commercial distribution, are permitted under the GPLv3 terms. Preserve applicable copyright and license notices and provide corresponding source when required by the license.

**Third-party rights:** Xiaomi firmware, Xiaomi.eu files, and third-party mods, tools, patches, and other bundled assets are not automatically relicensed under GPLv3. Their original licenses and required notices continue to apply. Previously granted rights remain in effect; see the [historical license text](https://github.com/ngocminhvn/HyperMOS/blob/b0b89eb4cbe156ecfaefa4e586b1d1362f04640c/LICENSE) for earlier grants.
