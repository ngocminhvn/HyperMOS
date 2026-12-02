baserom="$1"
repo_name="$2"
prefix_id="$3"
builder_id="$4"
work_dir=$(pwd)
# Import functions
tools_dir=${work_dir}/bin/$(uname)/$(uname -m)export PATH=$(pwd)/bin/$(uname)/$(uname -m)/:$PATH
chmod 777 ${work_dir}/bin/*
chmod 777 ${work_dir}/bin/Linux/x86_64/*
source $work_dir/functions.sh
if [[ $(git branch --show-current) == "beta" ]]; then
    polyxver="$(cat Version)"
	status="Development"
else
    polyxver="$(cat Version)"
	status="Official"
fi

check unzip aria2c 7z 7zz zip java zipalign python3 zstd bc xmlstarlet aapt

rm -rf $work_dir/out
rm -rf $work_dir/build
if [[ -n "${HYPERMOS_CORE_BIN:-}" ]]; then
    export HYPERMOS_APK_INDEX="$work_dir/build/apk-packages"
fi

phase "1/4 Download and inspect base ROM"
if [[ "${HYPERMOS_FASTBOOTD_ONLY:-0}" != "1" && "${HYPERMOS_VALIDATE_ONLY:-0}" != "1" ]]; then
    python3 $work_dir/notify.py download "$repo_name" "$baserom" "$prefix_id" "$builder_id"
fi
source "$work_dir/bin/ddevice/getROM.sh" "$baserom" || exit 1
rom_source="$(tr -d '\r\n' < "$work_dir/bin/ddevice/rom_source.txt")"
info "Detected ROM source: $rom_source"

phase "2/4 Extract base ROM"
unpack_started="$EPOCHREALTIME"
if [[ "${HYPERMOS_FASTBOOTD_ONLY:-0}" != "1" && "${HYPERMOS_VALIDATE_ONLY:-0}" != "1" ]]; then
    python3 $work_dir/notify.py unpack "$repo_name" "$baserom" "$prefix_id" "$builder_id"
fi
if ! rom_entries="$(unzip -Z1 "$baserom")"; then
    error "Cannot list base ROM ZIP"
    exit 1
fi
if grep -Fxq "payload.bin" <<< "$rom_entries"; then
    baserom_type="payload"
    echo $baserom_type > $work_dir/bin/ddevice/romtype.txt
    unpack "Found payload.bin file"
    super_list="vendor mi_ext odm odm_dlkm system system_dlkm vendor_dlkm product product_dlkm system_ext mi_product"
    unpack "ROM validation passed."
elif grep -q 'br$' <<< "$rom_entries"; then
    baserom_type="br"
    echo $baserom_type > $work_dir/bin/ddevice/romtype.txt
    super_list="system vendor product odm system_ext mi_ext"
    unpack "Found broli file"
    unpack "ROM validation passed."
elif grep -Eq '^images/super\.img(\.|$)' <<< "$rom_entries"; then
    unpack "Found super.img.* files"
    is_base_rom_eu=true
    baserom_type="eu_super"
    echo "$baserom_type" > "$work_dir/bin/ddevice/romtype.txt"
    unpack "ROM validation passed."
else
    error "Unpack failed"
    exit 1
fi

rm -rf app
rm -rf tmp
rm -rf config
rm -rf build/baserom/
find . -type d -name 'miui_*' | xargs rm -rf

unpack "Files cleaned up."
mkdir -p build/baserom/images/

# Extract partitions
if [[ ${baserom_type} == 'payload' ]]; then
    unpack "Extracting files payload.bin..."
    if ! unzip "${baserom}" payload.bin -d build/baserom >/dev/null 2>&1 ||
       [[ ! -s "build/baserom/payload.bin" ]]; then
        error "Extracting payload.bin error"
        exit 1
    fi
    unpack "File payload.bin extracted."
    # Once the OTA payload is intact on disk, its downloaded source ZIP only
    # consumes disk space during the costly partition extraction phase.
    # The local-ZIP input case is intentionally never removed.
    if [[ "${downloaded_china_rom:-0}" == "1" ]]; then
        rm -f -- "$work_dir/$baserom" || {
            error "Cannot release downloaded China ROM ZIP before partition extraction"
            exit 1
        }
        info "Released downloaded China OTA archive before unpacking payload.bin"
    fi
elif [[ ${baserom_type} == 'br' ]];then
    unpack "Extracting files *.new.dat.br"
    unzip ${baserom} -d build/baserom >/dev/null 2>&1 || error "Extracting new.dat.br error"
    unpack "File new.dat.br extracted."
elif [[ "${is_base_rom_eu:-false}" == "true" ]]; then
    unpack "Extracting files from BASEROM [super.img]"
    if ! unzip "$baserom" 'images/*' -d build/baserom >/dev/null 2>&1; then
        error "EU: extracting fastboot images from ZIP failed"
        exit 1
    fi

    # GitHub Actions installs android-sdk-libsparse-utils (/usr/bin/simg2img).
    # The bundled bin/Linux/x86_64/simg2img takes PATH precedence but needs
    # libc++.so, which is absent on ubuntu-latest (build #162).
    simg2img_bin="/usr/bin/simg2img"
    if [[ ! -x "$simg2img_bin" ]]; then
        error "EU: system simg2img unavailable (install android-sdk-libsparse-utils)"
        exit 1
    fi

    # Enumerate numbered chunks in numeric order and require a complete run.
    mapfile -d '' -t super_chunks < <(
        find build/baserom/images -maxdepth 1 -type f \
            -regextype posix-extended -regex '.*/super\.img\.[0-9]+' -print0 |
            sort -zV
    )
    (( ${#super_chunks[@]} > 0 )) || {
        error "EU: no numbered super.img chunks extracted"
        exit 1
    }
    for index in "${!super_chunks[@]}"; do
        [[ "${super_chunks[$index]}" == "build/baserom/images/super.img.$index" ]] || {
            error "EU: missing or unordered super.img chunk $index"
            exit 1
        }
    done
    # ZIP extraction succeeded, and all numbered super chunks are present.
    # Release *only* the downloaded Xiaomi.eu ZIP, before creating the raw
    # super image to avoid duplicate multi-GiB copies on the CI runner.
    # Never delete a user-provided local archive.
    if [[ "${eu_rom_downloaded:-0}" == "1" ]]; then
        rm -f -- "$work_dir/$baserom" || {
            error "EU: failed to release downloaded ROM ZIP"
            exit 1
        }
        info "EU: released downloaded source ZIP after successful image extraction"
    fi

    raw_super="build/baserom/super.img"
    eu_active=()
    if [[ -n "${HYPERMOS_CORE_BIN:-}" ]]; then
        eu_core_stage="$(mktemp -d "$work_dir/build/baserom/core-super.XXXXXXXX")" || exit 1
        eu_parts="$eu_core_stage/partitions.txt"
        eu_select=()
        if "$HYPERMOS_CORE_BIN" super list "${super_chunks[@]}" > "$eu_parts"; then
            mapfile -t eu_names < "$eu_parts"
            declare -A eu_destinations=()
            for name in "${eu_names[@]}"; do
                [[ "$name" != *_b ]] || continue
                destination="${name%_a}"
                if [[ -z "$destination" || -n "${eu_destinations[$destination]:-}" ||
                      -e "build/baserom/images/$destination.img" ||
                      -L "build/baserom/images/$destination.img" ]]; then
                    error "EU: duplicate or invalid logical partition $destination"
                    exit 1
                fi
                eu_destinations["$destination"]=1
                eu_active+=("$name")
                eu_select+=(-p "$name")
            done
        fi
        if (( ${#eu_active[@]} > 0 )) &&
           "$HYPERMOS_CORE_BIN" super extract --out "$eu_core_stage" "${eu_select[@]}" "${super_chunks[@]}"; then
            for name in "${eu_active[@]}"; do
                if [[ ! -s "$eu_core_stage/$name.img" ]]; then
                    eu_active=()
                    break
                fi
            done
        else
            eu_active=()
        fi
        if (( ${#eu_active[@]} > 0 )); then
            super_list=""
            for name in "${eu_active[@]}"; do
                destination="${name%_a}"
                mv -- "$eu_core_stage/$name.img" "build/baserom/images/$destination.img" || exit 1
                super_list="$super_list $destination"
            done
            info "EU: extracted logical partitions directly from sparse super with HyperMOS Core"
        else
            info "EU: HyperMOS Core could not extract super; using the legacy reader"
        fi
        rm -rf -- "$eu_core_stage"
    fi
    if (( ${#eu_active[@]} == 0 )); then
        unpack "Converting ${#super_chunks[@]} sparse super.img chunks with system simg2img"
        if ! "$simg2img_bin" "${super_chunks[@]}" "$raw_super" || [[ ! -s "$raw_super" ]]; then
            error "EU: failed to convert sparse super.img (no partial input will be removed)"
            exit 1
        fi
        unpack "[super.img] extracted."
    fi
    rm -f -- "${super_chunks[@]}"

    # Some fastboot packages also split cust.img; convert with the same
    # verified system tool and never delete chunks before success.
    if [[ -f build/baserom/images/cust.img.0 ]]; then
        mapfile -d '' -t cust_chunks < <(
            find build/baserom/images -maxdepth 1 -type f \
                -regextype posix-extended -regex '.*/cust\.img\.[0-9]+' -print0 |
                sort -zV
        )
        for index in "${!cust_chunks[@]}"; do
            [[ "${cust_chunks[$index]}" == "build/baserom/images/cust.img.$index" ]] || {
                error "EU: missing cust.img chunk $index"
                exit 1
            }
        done
        if ! "$simg2img_bin" "${cust_chunks[@]}" build/baserom/images/cust.img ||
           [[ ! -s build/baserom/images/cust.img ]]; then
            error "EU: failed to convert sparse cust.img"
            exit 1
        fi
        rm -f -- "${cust_chunks[@]}"
    fi
fi

if [[ ${baserom_type} == 'payload' ]]; then
    unpack "Unpacking payload.bin"
    if ! payload-extract extract -o build/baserom/images/ build/baserom/payload.bin >/dev/null 2>&1; then
        error "Unpacking payload.bin failed"
        df -h "$work_dir" || true
        exit 1
    fi
elif [[ ${baserom_type} == 'br' ]];then
    super_list=$(cat build/baserom/dynamic_partitions_op_list | grep "add " | awk '{ print $2 }')
    unpack "Unpacking new.dat.br"
        for brotlipart in ${super_list}; do 
            sdat_inputs=("build/baserom/$brotlipart.transfer.list"
                         "build/baserom/$brotlipart.new.dat"
                         "build/baserom/images/$brotlipart.img")
            if [[ -z "${HYPERMOS_CORE_BIN:-}" ]] ||
               ! "$HYPERMOS_CORE_BIN" sdat --brotli "${sdat_inputs[0]}" "${sdat_inputs[1]}.br" "${sdat_inputs[2]}"; then
                brotli -d "${sdat_inputs[1]}.br" >/dev/null 2>&1 || exit 1
                python3 "$work_dir/bin/Linux/x86_64/sdat2img.py" "${sdat_inputs[@]}" >/dev/null || exit 1
            fi
            rm -rf build/baserom/$brotlipart.new.dat* build/baserom/$brotlipart.transfer.list build/baserom/$brotlipart.patch.*
        done
elif [[ ${is_base_rom_eu:-false} == true && ${#eu_active[@]} == 0 ]];then
    unpack "Unpacking BASEROM [super.img]"
    # lpunpack --info may output no JSON/table even for valid EU super metadata.
    # Read the actual liblp partition names, as verified in the EU audit action.
    eu_partition_list="$work_dir/build/baserom/eu-partitions.txt"
    python3 "$work_dir/bin/ddevice/list_super_partitions.py" \
        "$work_dir/bin/lpunpack.py" "$work_dir/build/baserom/super.img" \
        > "$eu_partition_list" || { error "EU: unable to read super partition metadata"; exit 1; }
    mapfile -t eu_partitions < "$eu_partition_list"
    (( ${#eu_partitions[@]} > 0 )) || { error "EU: no super partitions found"; exit 1; }
    super_list=""
    for i in "${eu_partitions[@]}"; do
        # Ignore inactive slot; preserve original partition names for the repacker.
        [[ "$i" != *_b ]] || continue
        part_name="${i%_a}"
        if [[ -f "build/baserom/images/${part_name}.img" ]]; then
            error "EU: duplicate logical partition $part_name"
            exit 1
        fi
        python3 "$work_dir/bin/lpunpack.py" -p "$i" \
            "$work_dir/build/baserom/super.img" "$work_dir/build/baserom/images" >/dev/null || {
                error "EU: failed extracting logical partition $i"
                exit 1
            }
        [[ -s "build/baserom/images/${i}.img" ]] || {
            error "EU: extracted $i is missing/empty"
            exit 1
        }
        if [[ "$i" != "$part_name" ]]; then
            mv "build/baserom/images/${i}.img" "build/baserom/images/${part_name}.img" || exit 1
        fi
        super_list="$super_list $part_name"
    done
    [[ -n "$super_list" ]] || { error "EU: no active super partitions"; exit 1; }
fi

read -r -a extracted_partitions <<< "${super_list//$'\n'/ }"
images="$work_dir/build/baserom/images"
native_ero="$work_dir/bin/Linux/x86_64/extract.erofs"
unpack_jobs="${HYPERMOS_UNPACK_JOBS:-0}"
if [[ -n "${HYPERMOS_CORE_BIN:-}" && "$unpack_jobs" =~ ^[1-4]$ && -x "$native_ero" ]] &&
   "$HYPERMOS_CORE_BIN" extract-erofs --probe --root "$images" --extractor "$native_ero" \
       "${extracted_partitions[@]}" 2>/dev/null; then
    free_disk="$(LC_ALL=C df -PB1 "$images" | awk 'NR == 2 {print $4}')"
    avail_mem="$(awk '$1 == "MemAvailable:" {print $2}' /proc/meminfo)"
    if [[ ! "$free_disk" =~ ^[0-9]+$ || ! "$avail_mem" =~ ^[0-9]+$ ]] ||
       (( free_disk < 8589934592 || avail_mem < 4194304 )); then
        unpack_jobs=1
    fi
    "$HYPERMOS_CORE_BIN" extract-erofs --root "$images" --extractor "$native_ero" \
        --jobs "$unpack_jobs" "${extracted_partitions[@]}" || exit 1
    PACK_TYPE=EROFS
    printf '%s\n' "$PACK_TYPE" > "$work_dir/bin/ddevice/fstype.txt" || exit 1
else
    for part in ${super_list}; do
        time_build_step "Unpack $part" extract_partition \
            "$work_dir/build/baserom/images/${part}.img" "$work_dir/build/baserom/images"
        PACK_TYPE=$(cat $work_dir/bin/ddevice/fstype.txt)
    done
fi
echo $device_f > $work_dir/bin/ddevice/device_f.txt
echo $device_f > $work_dir/bin/script2flash/META-INF/CNAME
getvar=$(cat $work_dir/bin/ddevice/device_f.txt)

rm -rf config

if [ -f $work_dir/${baserom}.zip ]; then
    rm -rf ${baserom}.zip
fi

rm -rf build/baserom/payload.bin
rm -rf build/baserom/images/super.img
if [[ "${is_base_rom_eu:-false}" == "true" ]]; then
    # Original super is no longer needed once its partitions are fully extracted.
    if [[ -f "$work_dir/build/baserom/super.img" ]]; then
        rm -f -- "$work_dir/build/baserom/super.img"
        info "EU: released raw source super.img after partition extraction"
    fi
fi


profile_stage Unpack "$unpack_started"
phase "3/4 Apply HyperMOS modifications"
mods "Gathering device information"

bash $work_dir/bin/ddevice/fetchINFO.sh

android_version="$(tr -d ' \r\n' < "$work_dir/bin/ddevice/androidver.txt")"
case "$android_version" in
    15|16|17) ;;
    *)
        error "Unsupported Android version: $android_version (supported: 15, 16, 17)"
        exit 1
        ;;
esac

# Gửi thông báo đang Build với đầy đủ Codename và Version
if [[ "${HYPERMOS_FASTBOOTD_ONLY:-0}" != "1" && "${HYPERMOS_VALIDATE_ONLY:-0}" != "1" ]]; then
    python3 $work_dir/notify.py build "$repo_name" "$baserom" "$prefix_id" "$builder_id"
fi

debloat_started="$EPOCHREALTIME"
bash $work_dir/bin/ddevice/DEBLOAT/debloat.sh || exit 1
profile_stage Debloat "$debloat_started"
info "Done"

patch_started="$EPOCHREALTIME"
bash "$work_dir/bin/modfile/ModApp/Kashi/insmod.sh" || exit 1
bash "$work_dir/bin/modfile/ModApp/System/update.sh" || exit 1
bash "$work_dir/bin/modfile/ModApp/HyperLight/update.sh" || exit 1
bash $work_dir/bin/modfile/Universal/insfile.sh || exit 1
bash $work_dir/bin/modfile/UpdateFile/insupdate.sh || exit 1
bash $work_dir/bin/package/patchpackage.sh || exit 1

if [[ "$rom_source" == "xiaomi_eu" ]]; then
    bash "$work_dir/bin/modfile/UpdateFile/EU/verify.sh" || exit 1
fi

profile_stage "ROM mods and patch" "$patch_started"

# Preserve vendor/ODM thermal and performance policy.
# EU A16 patches only GMS FCM delivery and retained independent JAR methods.
# Original Xiaomi.eu PowerKeeper.apk remains byte-for-byte unchanged.
if [[ "$rom_source" == "xiaomi_eu" && "$android_version" == "16" ]]; then
    info "EU A16: scoped FCM delivery JAR; original PowerKeeper.apk unchanged"
fi

find "$work_dir/build/baserom/images/" -exec touch -t 200901010000.00 {} + 2> /dev/null || true
ok "ROM modification stage completed"

