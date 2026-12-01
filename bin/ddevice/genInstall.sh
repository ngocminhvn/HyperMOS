#!/bin/bash
# Generate Windows and Unix flashers from the same firmware partition list.
# Legacy device .install metadata is unused and must not be packaged.
work_dir=$(pwd)
device_code=$(cat "$work_dir/bin/ddevice/device_code.txt" 2>/dev/null)
codename="$device_code"
for suffix in EEAGlobal EEAGLOBAL Global GLOBAL EEA IN RU TR TW ID JP KR; do
    codename="${codename%$suffix}"
done
base_rom_code=$(cat "$work_dir/bin/ddevice/base_rom_code.txt" 2>/dev/null)
if [ -z "$device_code" ]; then
    device_code="unknown"
    codename="unknown"
fi
# Generate both fastboot flash scripts next to the ROM contents.
# Keep the PenguinOS/HalcyonOS flow: flash firmware and the complete super.img
# directly from bootloader fastboot, without rebooting into fastbootd.
FLASH_FILE="$work_dir/bin/script2flash/FLASH.bat"
flash_codename="$(echo "$codename" | tr '[:upper:]' '[:lower:]' | tr -cd 'a-z0-9_-')"

UNIX_FLASH_FILE="$work_dir/bin/script2flash/FLASH.sh"
firmware_partitions='
    abl aop aop_config bluetooth boot cpucp cpucp_dtb devcfg dsp dtbo
    featenabler hyp idmanager imagefv init_boot keymaster modem modemfirmware
    multiimgqti pdp pdp_cdb pvmfw qupfw shrm soccp_dcd soccp_debug
    spuservice tz uefi uefisecapp vbmeta vbmeta_system vendor_boot
    vendor_kernel_boot vm-bootsys xbl xbl_config xbl_ramdump
'

cat <<EOF > "$FLASH_FILE" || exit 1
@echo off
setlocal EnableExtensions EnableDelayedExpansion
cd /d "%~dp0"
title XM_build ROM Flasher - ${flash_codename}

set "EXPECTED_DEVICE=${flash_codename}"
set "ROM_VERSION=${base_rom_code:-Unknown}"
set "FASTBOOT="

echo.
echo ============================================================
echo                 XM_build ROM FLASHER
echo ============================================================
echo Device  : %EXPECTED_DEVICE%
echo ROM     : %ROM_VERSION%
echo.
echo WARNING: Bootloader must be unlocked.
echo Keep the USB cable connected until the script finishes.
echo ============================================================
echo.

rem Locate fastboot.exe. Put platform-tools beside FLASH.bat or add it to PATH.
if exist "%~dp0fastboot.exe" set "FASTBOOT=%~dp0fastboot.exe"
if not defined FASTBOOT if exist "%~dp0platform-tools\fastboot.exe" set "FASTBOOT=%~dp0platform-tools\fastboot.exe"
if not defined FASTBOOT if exist "%~dp0META-INF\fastboot.exe" set "FASTBOOT=%~dp0META-INF\fastboot.exe"
if not defined FASTBOOT (
    for /f "delims=" %%F in ('where fastboot.exe 2^>nul') do (
        if not defined FASTBOOT set "FASTBOOT=%%F"
    )
)

if not defined FASTBOOT (
    echo [ERROR] fastboot.exe was not found.
    echo Install Android platform-tools, add fastboot to PATH,
    echo or place fastboot.exe next to this FLASH.bat.
    goto :fail
)

if not exist "images" (
    echo [ERROR] images folder is missing.
    goto :fail
)

if not exist "super\super.img" (
    echo [ERROR] super\super.img is missing.
    goto :fail
)

echo [INFO] Fastboot: "%FASTBOOT%"
echo [INFO] Waiting for device in bootloader fastboot mode...
call :wait_fastboot 90
if errorlevel 1 goto :fail

set "DEVICE="
set "FB_PRODUCT=%TEMP%\xm_fastboot_product_%RANDOM%_%RANDOM%.txt"
"%FASTBOOT%" getvar product >"!FB_PRODUCT!" 2>&1
for /f "usebackq delims=" %%L in ("!FB_PRODUCT!") do (
    set "LINE=%%L"
    set "LINE=!LINE:(bootloader) =!"
    for /f "tokens=1,* delims=:" %%A in ("!LINE!") do (
        if /I "%%A"=="product" set "DEVICE=%%B"
    )
)
del /q "!FB_PRODUCT!" >nul 2>&1
if defined DEVICE for /f "tokens=* delims= " %%D in ("!DEVICE!") do set "DEVICE=%%D"

if not defined DEVICE (
    echo [ERROR] Could not read device codename.
    echo [INFO] Try running: "%FASTBOOT%" getvar product
    goto :fail
)

echo [INFO] Connected device: !DEVICE!
if /I not "!DEVICE!"=="%EXPECTED_DEVICE%" (
    echo [ERROR] Wrong device.
    echo Expected: %EXPECTED_DEVICE%
    echo Found   : !DEVICE!
    goto :fail
)

echo.
choice /C YN /N /M "Dirty flash (keep data)? [Y/N]: "
if errorlevel 255 goto :fail
if errorlevel 2 (
    echo [WARNING] Clean flash will erase ALL user data.
    choice /C YN /N /M "Confirm clean flash? [Y/N]: "
    if errorlevel 255 goto :fail
    if errorlevel 2 goto :cancel
    if not errorlevel 1 goto :cancel
    set "WIPE_DATA=1"
) else (
    if not errorlevel 1 goto :cancel
    set "WIPE_DATA=0"
)

echo.
echo [1/2] Flashing firmware images in bootloader fastboot...
for %%P in (
$firmware_partitions
) do (
    call :flash_partition "%%P"
    if errorlevel 1 goto :fail
)

echo.
echo [2/2] Flashing super.img directly in bootloader fastboot...
"%FASTBOOT%" flash super "super\super.img"
if errorlevel 1 (
    echo [ERROR] super.img flash failed.
    goto :fail
)

if "%WIPE_DATA%"=="1" (
    echo.
    echo [WIPE] Erasing userdata without fastboot -w...
    "%FASTBOOT%" erase userdata
    if errorlevel 1 (
        echo [ERROR] Userdata erase failed.
        goto :fail
    )

    echo.
    echo [WIPE] Trying to erase metadata...
    "%FASTBOOT%" erase metadata
    if errorlevel 1 (
        echo [WARN] metadata erase is not supported or failed. Continuing...
    ) else (
        echo [OK] metadata erased.
    )
)

echo.
echo [INFO] Setting active slot A when supported...
"%FASTBOOT%" set_active a >nul 2>&1

echo.
echo [INFO] Rebooting to Android...
"%FASTBOOT%" reboot
if errorlevel 1 goto :fail
echo [DONE] Flash completed successfully.
echo.
echo First boot can take several minutes.
pause
exit /b 0

:flash_partition
set "PART=%~1"
set "IMG=images\%~1.img"

if not exist "!IMG!" (
    echo [SKIP] !PART!.img not present
    exit /b 0
)

echo [FLASH] !PART! ^<- !IMG!

rem Query whether this partition is slotted. If yes, flash both A and B.
set "FB_SLOT=%TEMP%\xm_fastboot_slot_%RANDOM%_%RANDOM%.txt"
"%FASTBOOT%" getvar has-slot:!PART! >"!FB_SLOT!" 2>&1
findstr /i /c:"yes" "!FB_SLOT!" >nul
set "IS_SLOTTED=!ERRORLEVEL!"
del /q "!FB_SLOT!" >nul 2>&1
if "!IS_SLOTTED!"=="0" (
    "%FASTBOOT%" flash !PART!_a "!IMG!"
    if errorlevel 1 exit /b 1
    "%FASTBOOT%" flash !PART!_b "!IMG!"
    if errorlevel 1 exit /b 1
) else (
    "%FASTBOOT%" flash !PART! "!IMG!"
    if errorlevel 1 exit /b 1
)

exit /b 0

:wait_fastboot
set /a WAIT_LEFT=%~1
:wait_fastboot_loop
set "FB_DEVICES=%TEMP%\xm_fastboot_devices_%RANDOM%_%RANDOM%.txt"
"%FASTBOOT%" devices >"!FB_DEVICES!" 2>nul
for /f "usebackq tokens=1" %%D in ("!FB_DEVICES!") do (
    if not "%%D"=="" (
        del /q "!FB_DEVICES!" >nul 2>&1
        exit /b 0
    )
)
del /q "!FB_DEVICES!" >nul 2>&1
if !WAIT_LEFT! LEQ 0 (
    echo [ERROR] Fastboot device timeout.
    echo [INFO] Fastboot used: "%FASTBOOT%"
    exit /b 1
)
set /a WAIT_LEFT-=2
timeout /t 2 /nobreak >nul
goto :wait_fastboot_loop

:cancel
echo [INFO] Flash cancelled. No partitions changed.
exit /b 1

:fail
echo.
echo ============================================================
echo FLASH FAILED - DO NOT DISCONNECT WHILE A FLASH IS RUNNING.
echo Check the error above, cable/driver, and fastboot mode.
echo ============================================================
pause
exit /b 1
EOF

# Use printf %q for build-time metadata and a quoted heredoc for runtime Bash.
{
    printf '#!/usr/bin/env bash\n'
    printf 'EXPECTED_DEVICE=%q\n' "$flash_codename"
    printf 'ROM_VERSION=%q\n' "${base_rom_code:-Unknown}"
    printf 'PARTITIONS=(%s)\n' "$firmware_partitions"
    cat <<'UNIX_FLASH'
set -euo pipefail
cd -- "$(dirname -- "${BASH_SOURCE[0]}")"

fail() {
    echo "[ERROR] $*" >&2
    exit 1
}

getvar_value() {
    local name="$1"
    awk -v name="$name" '
        { sub(/\r$/, ""); sub(/^[[:space:]]*\(bootloader\)[[:space:]]*/, "")
          sub(/^[[:space:]]*/, "")
          if (tolower(substr($0, 1, length(name)+1)) == tolower(name ":")) {
              value = substr($0, length(name)+2)
              gsub(/^[[:space:]]+|[[:space:]]+$/, "", value)
              print value; exit
          }
        }'
}

echo "============================================================"
echo "                    HyperMOS ROM FLASHER"
echo "============================================================"
echo "Device  : $EXPECTED_DEVICE"
echo "ROM     : $ROM_VERSION"
echo "WARNING: Bootloader must be unlocked."
echo "Keep the USB cable connected until the script finishes."

FASTBOOT=""
for candidate in ./fastboot ./platform-tools/fastboot ./META-INF/fastboot; do
    if [[ -x "$candidate" && -f "$candidate" ]]; then
        FASTBOOT="$candidate"
        break
    fi
done
if [[ -z "$FASTBOOT" ]]; then
    FASTBOOT="$(command -v fastboot || true)"
fi
if [[ -z "$FASTBOOT" ]]; then
    echo "[ERROR] fastboot was not found. Install Android platform-tools." >&2
    echo "Ubuntu/Debian: sudo apt install fastboot"
    echo "Fedora: sudo dnf install android-tools"
    echo "Arch: sudo pacman -S android-tools"
    echo "macOS: brew install --cask android-platform-tools"
    exit 1
fi

[[ -d images ]] || fail "images folder is missing."
[[ -s super/super.img ]] || fail "super/super.img is missing or empty."
[[ -n "$EXPECTED_DEVICE" && "$EXPECTED_DEVICE" != unknown ]] || fail "Invalid ROM codename."

echo "[INFO] Waiting for device in bootloader fastboot mode..."
for ((elapsed=0; ; elapsed+=2)); do
    devices="$("$FASTBOOT" devices 2>/dev/null || true)"
    count="$(printf '%s\n' "$devices" | awk 'NF {n++} END {print n+0}')"
    if (( count > 1 )); then
        fail "Multiple fastboot devices connected. Connect only the target device."
    fi
    if (( count == 1 )); then
        break
    fi
    (( elapsed < 90 )) || fail "Fastboot device timeout."
    sleep 2
done

product_out="$("$FASTBOOT" getvar product 2>&1)" || fail "Could not read device codename."
device="$(printf '%s\n' "$product_out" | getvar_value product | tr '[:upper:]' '[:lower:]')"
[[ "$device" == "$EXPECTED_DEVICE" ]] || fail "Wrong device: expected $EXPECTED_DEVICE, found ${device:-unknown}."
echo "[INFO] Connected device: $device"
mode_out="$("$FASTBOOT" getvar is-userspace 2>&1 || true)"
mode="$(printf '%s\n' "$mode_out" | getvar_value is-userspace)"
[[ "$mode" != yes ]] || fail "Exit fastbootd and enter bootloader fastboot first."

ask_yn() {
    local answer
    while true; do
        if ! read -r -p "$1 [Y/N]: " answer; then
            return 2
        fi
        case "$answer" in
            y|Y) return 0 ;;
            n|N) return 1 ;;
            *) echo "Please enter Y or N." ;;
        esac
    done
}

wipe_data=0
if ask_yn "Dirty flash (keep data)?"; then
    echo "[KEEP] User data will not be erased."
else
    result=$?
    [[ "$result" == 1 ]] || fail "Flash cancelled. No partitions changed."
    echo "[WARNING] Clean flash will erase ALL user data."
    if ask_yn "Confirm clean flash?"; then
        wipe_data=1
    else
        fail "Flash cancelled. No partitions changed."
    fi
fi

run_fastboot() {
    "$FASTBOOT" "$@" || fail "Fastboot command failed: $*"
}

echo "[1/2] Flashing firmware images in bootloader fastboot..."
for part in "${PARTITIONS[@]}"; do
    image="images/$part.img"
    if [[ ! -f "$image" ]]; then
        echo "[SKIP] $part.img not present"
        continue
    fi
    echo "[FLASH] $part <- $image"
    slot_out="$("$FASTBOOT" getvar "has-slot:$part" 2>&1 || true)"
    slot="$(printf '%s\n' "$slot_out" | getvar_value "has-slot:$part" | tr '[:upper:]' '[:lower:]')"
    if [[ "$slot" == yes ]]; then
        run_fastboot flash "${part}_a" "$image"
        run_fastboot flash "${part}_b" "$image"
    else
        run_fastboot flash "$part" "$image"
    fi
done

echo "[2/2] Flashing super.img directly in bootloader fastboot..."
run_fastboot flash super super/super.img

if (( wipe_data )); then
    echo "[WIPE] Erasing userdata without fastboot -w..."
    run_fastboot erase userdata
    echo "[WIPE] Trying to erase metadata..."
    if ! "$FASTBOOT" erase metadata; then
        echo "[WARN] metadata erase is not supported or failed. Continuing..."
    fi
fi

echo "[INFO] Setting active slot A when supported..."
"$FASTBOOT" set_active a >/dev/null 2>&1 || echo "[WARN] Could not set active slot A."
echo "[INFO] Rebooting to Android..."
run_fastboot reboot
echo "[DONE] Flash completed successfully. First boot can take several minutes."
UNIX_FLASH
} > "$UNIX_FLASH_FILE" || exit 1

bash -n "$UNIX_FLASH_FILE" || exit 1
chmod 755 "$UNIX_FLASH_FILE" || exit 1
echo "Generated $FLASH_FILE and $UNIX_FLASH_FILE"
