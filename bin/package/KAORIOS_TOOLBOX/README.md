# KAORIOS_TOOLBOX — HyperMOS integration (upstream v2.0.6.4)

Integrates:
- [Kaorios Patcher v2.0.6.4 (`53da631`)](https://github.com/hzzmonetvn/Kaorios-Patcher/releases/tag/v2.0.6.4): offline framework payload `classes.dex` (`6d974b6`, pure `bcprov` A12–17 compatibility, OemPorts10T hardware-first Keystore2/PIF hooks, VINTF KeyMint clamp, Android 14 RKP fallback, re-sign scrub), unified native PIF/diagnostics library `libkaoripif.so` (`6d974b6`, `resetprop-rs` + ARM64 PAC/BTI), and v2.0.6.4 framework/services hook contract.
- [Kaorios Toolbox v2.0.6.4 (`miuix-g630eb2c`)](https://github.com/hzzmonetvn/Kaorios-Toolbox/releases/tag/2.0.6.4): official signed MIUIX (HyperOS glass) UI `KaoriosToolbox.apk` (`system_ext` priv-app, same Kousei signing certificate) and `com.kousei.kaorios.xml`.

## Layout

| Path | Content |
|---|---|
| `script/` | Fail-closed v2.0.6.4 patcher/verifier pipeline ported from upstream `Kaorios-Patcher` (`framework.jar` and `services.jar`, plus `verify-payload-abi.py`). |
| `app/` | Pinned assets: `classes.dex` (`6d974b6`), `KaoriosToolbox.apk` (`miuix-g630eb2c`), unified `lib/*/libkaoripif.so` (`6d974b6`, includes both `KaoriosPifInstaller` and `PifNative` diagnostics), and `com.kousei.kaorios.xml`. `patch.sh` verifies every asset's SHA-256 before patching. |
| `mod/kaorios_mod.py` | HyperMOS-only commands: `config`, `secure-flag`, `selinux`. |
| `patch.sh` | Glue script wiring framework/services pipelines and HyperMOS extras (`build_spoof`, static `secure_flag`, `native_pif`, `system_ext` priv-app). |
| `config.json` | `enabled`, `build_spoof`, `secure_flag`, `native_pif`. |

## What runs

1. `framework.jar` — `script/patch-framework-a17-artifact.sh`: imports `app/classes.dex` class-by-class and patches/verifies `ActivityThread`, `Instrumentation` (with entry `Context` preservation when ROM hooks clobber `p1`/`p2`/`p3`), `ApplicationPackageManager` (`hasSystemFeature` + `getInstallerPackageName` + `getInstallSourceInfo`), `Settings$NameValueCache`, `AndroidKeyStoreKeyPairGeneratorSpi`, `AndroidKeyStoreSpi` (with ProjectRYU coexist support), `KeyStoreSecurityLevel` (`mSecurityLevelInt` + `maybeGenerateKey`/`postGenerateKey`), `KeyStore2` (`preGetKeyEntry`/`postGetKeyEntry`/`deleteKeyIfVirtual` + `setSecurityLevelInt`), and (when present) `ContentProvider$Transport` (`maybeSpoofSettingsCall`/`maybeSpoofSettingsQuery`), then verifies the payload ABI.
2. Android 17 + `build_spoof` — `kaorios_patcher.py --mode 2` on `Build` / `Build$VERSION`.
3. `services.jar` — `script/patch-services-a17-artifact.sh`: patches/verifies `ComputerEngine` (`shouldFilterApplication`, `getPackageStates`, installer provenance), `SystemServer` (`initSystemServer`), and (when present) `AppsFilterBase` (`shouldHidePackageForUid`) and `AccessibilityManagerService` (`addClient` out-of-try trampoline + service list hiding), then verifies payload ABI against `app/classes.dex`.
4. `secure_flag` — static FLAG_SECURE bypass in `services.jar` and, if present, `miui-services.jar` (`mod secure-flag`).
5. `native_pif` — unified `libkaoripif.so` installed to `/system_ext/lib64` and `/system_ext/lib` (`libkaoripif_diagnostic.so` is no longer separate; `PifNative` loads `kaoripif`).
6. Toolbox APK as `system_ext` priv-app with `com.kousei.kaorios.xml`.
7. `patchpackage.sh` afterwards installs and re-checks the `kaorios_advanced_policy` SELinux contract (`mod selinux`).

Kaorios CorePatch and FakeGApps auto-patch are not run; HyperMOS `COREPATCH/` runs first. The static Secure Flag pass here is idempotent on top of it (Android 15/16/17).

## Updating

Update `app/classes.dex` and `app/lib/*/libkaoripif.so` from `Kaorios-Patcher` (`app/src/main/assets/kaorios-payload/`) or `Kaorios-Toolbox` releases, update `app/KaoriosToolbox.apk` and `app/com.kousei.kaorios.xml`, sync any hook changes in `script/`, and update the `PIN` SHA-256 hashes in `patch.sh`.
