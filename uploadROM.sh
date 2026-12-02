#!/usr/bin/env bash

work_dir=$(pwd)
source "$work_dir/functions.sh"

RCLONE_CONFIG_GDRIVE="$work_dir/rclone.conf"


if [ "${1:-}" = "setup" ]; then
    RCLONE_TOKEN_PATH="${2:-${RCLONE_TOKEN_PATH:-}}"

    if [ -z "$RCLONE_TOKEN_PATH" ]; then
        echo "[ERROR] - RCLONE_TOKEN_PATH URL is missing"
        exit 1
    fi

    RCLONE_TOKEN_PATH="$(printf '%s' "$RCLONE_TOKEN_PATH" | xargs)"

    case "$RCLONE_TOKEN_PATH" in
        http://*|https://*) ;;
        //*) RCLONE_TOKEN_PATH="https:${RCLONE_TOKEN_PATH}" ;;
        *)   RCLONE_TOKEN_PATH="https://${RCLONE_TOKEN_PATH}" ;;
    esac

    echo "Downloading rclone config from: $RCLONE_TOKEN_PATH"
    curl --fail --silent --show-error --location \
        --retry 5 --retry-delay 2 --retry-all-errors \
        "$RCLONE_TOKEN_PATH" \
        -o "$RCLONE_CONFIG_GDRIVE"

    if [ ! -s "$RCLONE_CONFIG_GDRIVE" ]; then
        echo "[ERROR] - Cannot download a valid rclone.conf"
        exit 1
    fi

    if ! rclone listremotes --config="$RCLONE_CONFIG_GDRIVE" | grep -q ':$'; then
        echo "[ERROR] - rclone.conf does not contain any valid remote"
        exit 1
    fi

    echo "[OK] - rclone config is ready"
    exit 0
fi

os_type=$(cat "$work_dir/bin/ddevice/os_type.txt")
base_rom_code=$(cat "$work_dir/bin/ddevice/base_rom_code.txt")
androidVER=$(cat "$work_dir/bin/ddevice/androidver.txt")
rom_os=$(cat "$work_dir/bin/ddevice/rom_os.txt")
regionTYPE=$(cat "$work_dir/bin/ddevice/device_type.txt")
device_code=$(cat "$work_dir/bin/ddevice/device_code.txt")
baserom_type=$(cat "$work_dir/bin/ddevice/romtype.txt")
device_f=$(cat "$work_dir/bin/ddevice/device_f.txt")

if [[ $(git branch --show-current) == "beta" ]]; then
    polyxver="$(cat Version)"
    status="Development"
else
    polyxver="$(cat Version)"
    status="Official"
fi

if [[ $rom_os == "MIUI" ]]; then
    os_type="MIUI"
else
    os_type="HyperOS"
fi

phase "Package ROM"
repack "Generating flashing script"
if [[ ${baserom_type} == 'payload' ]]; then
    mkdir -p "$work_dir/out/${os_type}_${device_code}_${base_rom_code}/images/"
    mkdir -p "$work_dir/out/${os_type}_${device_code}_${base_rom_code}/super/"
    mv -f "$work_dir/build/baserom/images/super.img" "$work_dir/out/${os_type}_${device_code}_${base_rom_code}/super/"
    mv -f "$work_dir/build/baserom/images/"*.img "$work_dir/out/${os_type}_${device_code}_${base_rom_code}/images/"
elif [[ ${baserom_type} == 'br' ]]; then
    mkdir -p "$work_dir/out/${os_type}_${device_code}_${base_rom_code}/images/"
    mkdir -p "$work_dir/out/${os_type}_${device_code}_${base_rom_code}/super/"
    mv -f "$work_dir/build/baserom/firmware-update/"* "$work_dir/out/${os_type}_${device_code}_${base_rom_code}/images/"
    mv -f "$work_dir/build/baserom/images/super.img" "$work_dir/out/${os_type}_${device_code}_${base_rom_code}/super/"
elif [[ "${baserom_type}" == "eu_super" ]]; then
    # Xiaomi.eu fastboot packages provide super.img.N + boot/firmware images.
    # Super was already unpacked and repacked in packROM.sh.
    package_dir="$work_dir/out/${os_type}_${device_code}_${base_rom_code}"
    mkdir -p "$package_dir/images" "$package_dir/super"
    [[ -s "$work_dir/build/baserom/images/super.img" ]] || {
        echo "[ERROR] - EU repacked super.img missing" >&2
        exit 1
    }
    mv -f "$work_dir/build/baserom/images/super.img" "$package_dir/super/" || exit 1
    shopt -s nullglob
    eu_firmware=("$work_dir/build/baserom/images/"*.img)
    if (( ${#eu_firmware[@]} > 0 )); then
        mv -f "${eu_firmware[@]}" "$package_dir/images/" || exit 1
    fi
    shopt -u nullglob
    echo "[REPACK] - Xiaomi.eu fastboot images staged (super + ${#eu_firmware[@]} firmware images)"
fi

# ROMs extracted from a fastboot folder stage firmware-update separately.
# Overlay only the verified patched boot image; otherwise the ZIP would flash
# the original image despite a successful root patch in images/.
if [[ "${ROOT_MODE:-stock}" == "root" && "${baserom_type}" == "br" ]]; then
    stage_dir="$work_dir/out/${os_type}_${device_code}_${base_rom_code}/images"
    root_part="$(cat "$work_dir/build/baserom/root-partition.txt" 2>/dev/null || true)"
    case "$root_part" in boot|init_boot) ;; *) echo "[ERROR] Invalid root partition" >&2; exit 1 ;; esac
    test -s "$work_dir/build/baserom/images/$root_part.img" || {
        echo "[ERROR] Missing patched $root_part image from ROM stage" >&2
        exit 1
    }
    cp -f "$work_dir/build/baserom/images/$root_part.img" "$stage_dir/$root_part.img"
    cmp -s "$work_dir/build/baserom/images/$root_part.img" "$stage_dir/$root_part.img" || {
        echo "[ERROR] Failed to stage patched $root_part for fastboot ROM" >&2
        exit 1
    }
fi

# Bundle the official SukiSU manager, metadata and exactly matching stock
# boot/init_boot rollback image. Root mode requires a validated patched image.
if [[ "${ROOT_MODE:-stock}" == "root" ]]; then
    package_dir="$work_dir/out/${os_type}_${device_code}_${base_rom_code}"
    root_dir="$package_dir/Root"
    root_part="$(cat "$work_dir/build/baserom/root-partition.txt" 2>/dev/null || true)"
    case "$root_part" in
        boot|init_boot) ;;
        *) echo "[ERROR] Unknown SukiSU root partition: $root_part" >&2; exit 1 ;;
    esac
    src_stock="$work_dir/build/baserom/root-stock-$root_part.img"
    src_manager="$work_dir/build/baserom/root-package/RootManager.apk"
    src_info="$work_dir/build/baserom/root-package/ROOT-INFO.txt"
    for path in "$src_stock" "$src_manager" "$src_info" "$package_dir/images/$root_part.img"; do
        test -s "$path" || { echo "[ERROR] Missing SukiSU payload: $path" >&2; exit 1; }
    done
    mkdir -p "$root_dir"
    cp -f "$src_stock" "$root_dir/$root_part.stock.img"
    cp -f "$src_manager" "$root_dir/RootManager.apk"
    cp -f "$src_info" "$root_dir/ROOT-INFO.txt"
    for root_file in "$root_part.stock.img" RootManager.apk ROOT-INFO.txt; do
        test -s "$root_dir/$root_file" || {
            echo "[ERROR] Missing packaged Root/$root_file" >&2
            exit 1
        }
    done
    rm -rf "$package_dir/RootBackup"
    rm -f "$package_dir/RootManager.apk" "$package_dir/ROOT-INFO.txt"
    echo "[ROOT] Verified SukiSU assets and stock $root_part backup packaged in Root/"
fi

cp -rf "$work_dir/bin/script2flash/cust.img" "$work_dir/out/${os_type}_${device_code}_${base_rom_code}/images/" 2>/dev/null || true
# Legacy *.install is only a metadata file; FLASH.bat does not use it.
# Do not include HAOTIAN.install (or other device .install files) in the ROM ZIP.
find "$work_dir/out/${os_type}_${device_code}_${base_rom_code}" -maxdepth 1 -type f -name '*.install' -delete
# Always regenerate both launchers from current build metadata before staging.
bash "$work_dir/bin/ddevice/genInstall.sh" || exit 1
package_dir="$work_dir/out/${os_type}_${device_code}_${base_rom_code}"
cp -f "$work_dir/bin/script2flash/FLASH.bat" "$package_dir/FLASH.bat" || exit 1
install -m 755 "$work_dir/bin/script2flash/FLASH.sh" "$package_dir/FLASH.sh" || exit 1
bash -n "$package_dir/FLASH.sh" || exit 1
test -s "$package_dir/FLASH.bat" && test -s "$package_dir/FLASH.sh" || exit 1

# Bundle Windows fastboot runtime so the extracted ROM can be flashed immediately.
if [ -d "$work_dir/bin/script2flash/META-INF" ]; then
    cp -a "$work_dir/bin/script2flash/META-INF" "$work_dir/out/${os_type}_${device_code}_${base_rom_code}/META-INF"
fi

if [ ! -f "$work_dir/out/${os_type}_${device_code}_${base_rom_code}/META-INF/fastboot.exe" ]; then
    echo "[WARN] META-INF/fastboot.exe is missing from output package"
fi

find "out/${os_type}_${device_code}_${base_rom_code}" -exec touch {} +
if ! command -v 7zz >/dev/null 2>&1; then
    echo "[ERROR] 7zz is required for multi-threaded ROM ZIP packaging"
    exit 1
fi
pushd "out/${os_type}_${device_code}_${base_rom_code}/" || exit 1
archive="${os_type}_${device_code}_${base_rom_code}.zip"
rm -f "$archive"
echo "[REPACK] - Creating ROM ZIP with 7zz (Deflate, mx=1, multithreaded)"
if [[ "${HYPERMOS_VALIDATE_ONLY:-0}" == "1" ]]; then
    echo "=== ZIP_BENCH_START ==="
    /usr/bin/time -f "zip_deflate_all: wall=%e s user=%U s sys=%S s rss=%M KiB io=%I/%O" \
        7zz a -tzip -mx=1 -mmt=on "$archive" ./* >/dev/null
    echo "zip_deflate_all_size=$(stat -c%s "$archive")"
    /usr/bin/time -f "zip_deflate_all_test: wall=%e s user=%U s sys=%S s rss=%M KiB io=%I/%O" \
        7zz t "$archive" >/dev/null
    echo "--- ZIP entry compression summary (top 15 by packed size) ---"
    7zz l -slt "$archive" | awk '
        /^Path = / { p=substr($0, 8) }
        /^Size = / { s=substr($0, 8)+0 }
        /^Packed Size = / { ps=substr($0, 15)+0 }
        /^Method = / { m=substr($0, 10); if (s > 0) printf "%12d %12d %5.1f%% %-10s %s\n", s, ps, (ps*100.0)/s, m, p }
    ' | sort -rn -k2 | head -n 15

    if [[ -d super ]]; then
        archive_mix="${archive%.zip}.mix.zip"
        rm -f "$archive_mix"
        other_entries=()
        for e in ./*; do
            [[ "$e" == "./super" || "$e" == "./$archive" || "$e" == "./$archive_mix" ]] && continue
            other_entries+=("$e")
        done
        /usr/bin/time -f "zip_mix_super_store: wall=%e s user=%U s sys=%S s rss=%M KiB io=%I/%O" bash -ec '
            7zz a -tzip -mx=1 -mmt=on "$1" "${@:3}" >/dev/null
            7zz a -tzip -mx=0 "$1" ./super >/dev/null
        ' _ "$archive_mix" "${other_entries[@]}"
        echo "zip_mix_super_store_size=$(stat -c%s "$archive_mix")"
        /usr/bin/time -f "zip_mix_super_store_test: wall=%e s user=%U s sys=%S s rss=%M KiB io=%I/%O" \
            7zz t "$archive_mix" >/dev/null
        if command -v unzip >/dev/null 2>&1; then
            /usr/bin/time -f "zip_mix_super_store_unzip_test: wall=%e s" unzip -tq "$archive_mix" >/dev/null 2>&1 && echo "unzip_tq=PASS" || echo "unzip_tq=FAIL"
        fi
        rm -f "$archive_mix"
    fi
    echo "=== ZIP_BENCH_END ==="
else
    7zz a -tzip -mx=1 -mmt=on "$archive" ./* || exit 1
fi
mv "$archive" ../ || exit 1
popd || exit 1

# Build output filename:
# ROM_HAOTIAN_OS3.0.309.0.WOBCNXM_EU290926.zip
device_name="$(echo "$device_f" | tr '[:lower:]' '[:upper:]' | tr -cd 'A-Z0-9_-')"

case "$regionTYPE" in
    EEAGlobal|EEA|EU) region_short="EU" ;;
    INGlobal|IN)      region_short="IN" ;;
    IDGlobal|ID)      region_short="ID" ;;
    RUGlobal|RU)      region_short="RU" ;;
    TWGlobal|TW)      region_short="TW" ;;
    TRGlobal|TR)      region_short="TR" ;;
    JPGlobal|JP)      region_short="JP" ;;
    Global|GLOBAL)    region_short="GLOBAL" ;;
    China|CN)         region_short="CN" ;;
    *)                region_short="$(echo "$regionTYPE" | tr '[:lower:]' '[:upper:]' | tr -cd 'A-Z0-9')" ;;
esac

# Xiaomi.eu is China-based (CNXM) but should not be mislabeled as stock CN.
rom_source_file="$work_dir/bin/ddevice/rom_source.txt"
if [[ -s "$rom_source_file" ]] &&
   [[ "$(tr -d '\r\n' < "$rom_source_file")" == "xiaomi_eu" ]]; then
    region_short="XEU"
fi

build_date="$(date +%d%m%y)"
# Debug builds use the GitHub Actions run number instead of HHMM.
# Example: ROM_HAOTIAN_OS3.0.308.0.WOBCNXM_CN041026_#50.zip
# Normal builds keep the existing filename without a debug suffix.
if [[ "${DEBUG_BUILD:-false}" == "true" ]]; then
    build_number="${GITHUB_RUN_NUMBER:-local}"
    final_name="ROM_${device_name}_${base_rom_code}_${region_short}${build_date}_#${build_number}.zip"
else
    final_name="ROM_${device_name}_${base_rom_code}_${region_short}${build_date}.zip"
fi

# Label rooted builds; keep stock build naming unchanged.
if [[ "${ROOT_MODE:-stock}" == "root" ]]; then
    final_name="${final_name%.zip}_SUKISU.zip"
fi
mv "out/${os_type}_${device_code}_${base_rom_code}.zip" "out/${final_name}"

ok "ROM archive created: $(pwd)/out/${final_name}"

phase "Upload ROM"
upload "Preparing selected upload method"
output_file="out/${final_name}"
echo "${final_name}" > "$work_dir/bin/ddevice/output_zip.txt"
# Persist the local ZIP for either a direct Pixeldrain upload or a Drive-link fallback.
echo "$output_file" > "$work_dir/bin/ddevice/output_file.txt"
rm -f "$work_dir/bin/ddevice/download_url.txt"

if [[ $rom_os == "MIUI" ]]; then
    uploaddir="MIUI"
else
    uploaddir="HyperOS"
fi

UPLOAD_METHOD="${UPLOAD_METHOD:-drive}"
echo "[UPLOAD] Method: $UPLOAD_METHOD"

if [ "$UPLOAD_METHOD" = "pixeldrain" ]; then
    upload "ROM package is ready for Pixeldrain upload"
    upload "Build ${os_type}_${polyxver} for ${device_code} packaged successfully!"
    exit 0
fi

if [ "$UPLOAD_METHOD" != "drive" ]; then
    upload "Error: unsupported UPLOAD_METHOD=$UPLOAD_METHOD"
    exit 1
fi

if [ ! -s "$RCLONE_CONFIG_GDRIVE" ]; then
    upload "Error: missing rclone config: $RCLONE_CONFIG_GDRIVE"
    exit 1
fi

if ! command -v rclone >/dev/null 2>&1; then
    upload "Error: rclone is not installed"
    exit 1
fi

# Upload to Google Drive directly with rclone.
# Use RCLONE_REMOTE if provided; otherwise use the first remote in rclone.conf.
RCLONE_REMOTE="${RCLONE_REMOTE:-$(rclone listremotes --config="$RCLONE_CONFIG_GDRIVE" | head -n1 | sed 's/:$//')}"

if [ -z "$RCLONE_REMOTE" ]; then
    upload "Error: no rclone remote found in rclone.conf"
    exit 1
fi

remote_path="${RCLONE_REMOTE}:${uploaddir}/${polyxver}/${device_code}/"

upload "Uploading to Google Drive with rclone..."
echo "[RCLONE] Remote: ${RCLONE_REMOTE}"
echo "[RCLONE] Destination: ${remote_path}"

RCLONE_EXTRA_ARGS=()
remote_type="$(rclone config show "$RCLONE_REMOTE" --config="$RCLONE_CONFIG_GDRIVE" 2>/dev/null | awk -F' = ' '/^type = / {print $2; exit}')"

# Optimized for a single large ROM archive (~8 GiB).
# Google Drive benefits from a larger resumable-upload chunk; one transfer avoids
# wasting RAM/connections when only one output ZIP is being uploaded.
if [ "$remote_type" = "drive" ]; then
    RCLONE_EXTRA_ARGS+=(--drive-chunk-size=256M)
fi

if ! rclone copyto "$output_file" "${remote_path}${final_name}" \
    --config="$RCLONE_CONFIG_GDRIVE" \
    --progress \
    --stats=10s \
    --stats-one-line \
    --transfers=1 \
    --checkers=4 \
    --buffer-size=128M \
    --retries=8 \
    --retries-sleep=10s \
    --low-level-retries=20 \
    --timeout=10m \
    --contimeout=30s \
    "${RCLONE_EXTRA_ARGS[@]}"; then
    upload "Error uploading file to Google Drive with rclone"
    exit 1
fi

download_url=""
# A successful Drive upload is not enough: Telegram needs a valid public URL.
# On link failure, leave the ZIP in place for the Actions Pixeldrain fallback.
download_url="$(rclone link "${remote_path}${final_name}" --config="$RCLONE_CONFIG_GDRIVE" 2>/dev/null || true)"
download_url="$(printf '%s' "$download_url" | tr -d '\r\n')"
if [[ "$download_url" =~ ^https?://[^[:space:]]+$ ]]; then
    echo "$download_url" > "$work_dir/bin/ddevice/download_url.txt"
    echo "[RCLONE] Download URL: $download_url"
    if [ -n "${GITHUB_ENV:-}" ]; then
        echo "RCLONE_DOWNLOAD_URL=$download_url" >> "$GITHUB_ENV"
    fi
else
    echo "[WARN] rclone did not produce a valid public Drive URL; switching to Pixeldrain in the workflow."
fi

upload "Upload to Google Drive completed"
upload "Clean Workflow.."
upload "Build ${os_type}_${polyxver} for ${device_code} successfull!"
