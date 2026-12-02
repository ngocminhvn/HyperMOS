work_dir=$(pwd)
source $work_dir/functions.sh
tools_dir=${work_dir}/bin/$(uname)/$(uname -m)export PATH=$(pwd)/bin/$(uname)/$(uname -m)/:$PATH
super_list="vendor mi_ext odm odm_dlkm system system_dlkm vendor_dlkm product product_dlkm system_ext"
os_type=$(cat $work_dir/bin/ddevice/os_type.txt)
base_rom_code=$(cat $work_dir/bin/ddevice/base_rom_code.txt)
androidVER=$(cat $work_dir/bin/ddevice/androidver.txt)
rom_os=$(cat $work_dir/bin/ddevice/rom_os.txt)
regionTYPE=$(cat $work_dir/bin/ddevice/device_type.txt)
device_code=$(cat $work_dir/bin/ddevice/device_f.txt)
getvar=$(cat $work_dir/bin/ddevice/device_f.txt)
PACK_TYPE=$(cat $work_dir/bin/ddevice/fstype.txt)

case "$androidVER" in
    15|16|17) ;;
    *)
        error "Repack: unsupported Android version: $androidVER (supported: 15, 16, 17)"
        exit 1
        ;;
esac

if [[ $(git branch --show-current) == "beta" ]]; then
    polyxver="$(cat Version)"
	status="Development"
else
    polyxver="$(cat Version)"
	status="Official"
fi

if [[ $rom_os == "MIUI" ]];then
    os_type="MIUI"
else
    os_type="HyperOS"
fi

# Image-only mode uses the same patched partition trees and mkfs path as a
# normal ROM build, but skips constructing super.img and any firmware package.
if [[ "${HYPERMOS_FASTBOOTD_ONLY:-0}" == "1" ]]; then
    [[ -n "${FASTBOOTD_PARTITIONS:-}" ]] || {
        error "FastbootD: select at least one partition"
        exit 1
    }
    super_list="$(python3 "$work_dir/bin/fastbootd/export.py" --select "$FASTBOOTD_PARTITIONS")" || exit 1
    phase "4/4 Repack selected FastbootD partition images"
    repack "Export selection: $super_list"
else
    phase "4/4 Repack partitions and super image"
    superSize=$(bash "$work_dir/bin/getSuperSize.sh" "$getvar") || exit 1
    repack "Super image size: ${superSize}"
    repack "Packing super.img"
fi

# mkfs.erofs already uses CPU internally. Two concurrent partition packers
# are a better default on GitHub's 4-core hosted runner than four competing jobs.
PACK_JOBS="${PACK_JOBS:-2}"
if ! [[ "$PACK_JOBS" =~ ^[0-9]+$ ]] || [ "$PACK_JOBS" -lt 1 ]; then
    PACK_JOBS=1
fi
CPU_JOBS="$(nproc)"
if [ "$PACK_JOBS" -gt "$CPU_JOBS" ]; then
    PACK_JOBS="$CPU_JOBS"
fi
if [ "$PACK_JOBS" -gt 4 ]; then
    PACK_JOBS=4
fi

pack_partition() {
    local pname="$1"
    local part_dir="$work_dir/build/baserom/images/$pname"
    local config_dir="$work_dir/build/baserom/images/config"
    local thisSize
    local addSize

    [ -d "$part_dir" ] || return 0

    local config_files=("$part_dir" "$config_dir/${pname}_fs_config" "$config_dir/${pname}_file_contexts")
    if [[ -n "${HYPERMOS_CORE_BIN:-}" ]]; then
        "$HYPERMOS_CORE_BIN" selinux "${config_files[@]}" || {
            error "HyperMOS Core SELinux config generation failed for [$pname]"
            return 1
        }
    else
        python3 "$work_dir/bin/fix_selinux.py" "${config_files[@]}" >/dev/null 2>&1 || {
            error "SELinux config generation failed for [$pname]"
            return 1
        }
    fi

    if [[ "$PACK_TYPE" == "EXT" ]]; then
        thisSize=$(du -sb "$part_dir" | awk '{print $1}')
        case "$pname" in
            mi_ext) addSize=100000000 ;;
            odm) addSize=100000000 ;;
            system) addSize=100000000 ;;
            vendor) addSize=100000000 ;;
            system_ext) addSize=100000000 ;;
            product) addSize=100000000 ;;
            *) addSize=8054432 ;;
        esac

        thisSize=$((thisSize + addSize))

        make_ext4fs -J -T "$(date +%s)"             -S "$config_dir/${pname}_file_contexts"             -l "$thisSize"             -C "$config_dir/${pname}_fs_config"             -L "$pname"             -a "$pname"             "$work_dir/build/baserom/images/${pname}.img"             "$part_dir" >/dev/null 2>&1 || {
                error "Packing [${pname}] as EXT failed"
                return 1
            }
    elif [[ "$PACK_TYPE" == "EROFS" ]]; then
        local mkfs_bin="mkfs.erofs"
        local worker_args=()
        if [[ -n "${HYPERMOS_EROFS_BIN:-}" && -x "${HYPERMOS_EROFS_BIN}" ]]; then
            mkfs_bin="$HYPERMOS_EROFS_BIN"
            if [[ "${HYPERMOS_EROFS_WORKERS:-0}" =~ ^[1-9][0-9]*$ ]]; then
                worker_args=("--workers=${HYPERMOS_EROFS_WORKERS}")
            fi
        fi
        "$mkfs_bin" --quiet "${worker_args[@]}" -zlz4hc,9             --mount-point "$pname"             --fs-config-file="$config_dir/${pname}_fs_config"             --file-contexts="$config_dir/${pname}_file_contexts"             "$work_dir/build/baserom/images/${pname}.img"             "$part_dir" >/dev/null 2>&1 || {
                error "Packing [${pname}] as EROFS failed"
                return 1
            }
    else
        error "Unable to handle filesystem type: $PACK_TYPE"
        return 1
    fi

    if [ -s "$work_dir/build/baserom/images/${pname}.img" ]; then
        if [[ -n "${HYPERMOS_CORE_BIN:-}" ]]; then
            local fs_check=erofs
            [[ "$PACK_TYPE" != EXT ]] || fs_check=ext4
            "$HYPERMOS_CORE_BIN" validate image --filesystem "$fs_check" \
                "$work_dir/build/baserom/images/${pname}.img" || return 1
        fi
        repack "Packing [${pname}.img] success"
        return 0
    fi

    error "Packing [${pname}] failed: output image missing or empty"
    return 1
}

pack_order=()
declare -A eligible_parts scheduled_parts
for pname in $super_list; do
    eligible_parts["$pname"]=1
done
partition_order="$work_dir/build/baserom/images/.pack-order"
if [[ -n "${HYPERMOS_CORE_BIN:-}" && "${HYPERMOS_UNPACK_JOBS:-0}" =~ ^[1-4]$ &&
      -f "$partition_order" ]]; then
    while IFS= read -r pname; do
        [[ "$pname" =~ ^[A-Za-z0-9_]+$ && -n "${eligible_parts[$pname]:-}" &&
           -z "${scheduled_parts[$pname]:-}" ]] || continue
        pack_order+=("$pname")
        scheduled_parts["$pname"]=1
    done < "$partition_order"
fi
for pname in $super_list; do
    [[ -n "${scheduled_parts[$pname]:-}" ]] || pack_order+=("$pname")
done

repack "Packing partitions with up to ${PACK_JOBS} parallel jobs"

if [[ "${HYPERMOS_VALIDATE_ONLY:-0}" == "1" && -n "${HYPERMOS_CORE_BIN:-}" && "$PACK_TYPE" == "EROFS" && -d "$work_dir/build/baserom/images/odm" ]]; then
    echo "=== EROFS_ODM_BENCH_START ==="
    odm_dir="$work_dir/build/baserom/images/odm"
    odm_cfg="$work_dir/build/baserom/images/config"
    "$HYPERMOS_CORE_BIN" selinux "$odm_dir" "$odm_cfg/odm_fs_config" "$odm_cfg/odm_file_contexts"
    aosp_mkfs="$work_dir/build/tools/mkfs.erofs"
    bash "$work_dir/bin/Linux/x86_64/build_mkfs_erofs.sh" "$aosp_mkfs" || {
        echo "build_mkfs_erofs.sh failed"
        exit 1
    }
    bench_tmp="$work_dir/build/erofs_bench"
    rm -rf "$bench_tmp"; mkdir -p "$bench_tmp"
    /usr/bin/time -f "odm_legacy: wall=%e s user=%U s sys=%S s rss=%M KiB io=%I/%O" \
        mkfs.erofs --quiet -zlz4hc,9 --mount-point odm \
        --fs-config-file="$odm_cfg/odm_fs_config" --file-contexts="$odm_cfg/odm_file_contexts" \
        "$bench_tmp/odm_legacy.img" "$odm_dir" 2>&1
    echo "odm_legacy_size=$(stat -c%s "$bench_tmp/odm_legacy.img")"
    "$HYPERMOS_CORE_BIN" validate image --filesystem erofs "$bench_tmp/odm_legacy.img"

    snapshot_erofs() {
        local img="$1" tag="$2"
        local stem
        stem=$(basename "$img" .img)
        local out="$bench_tmp/extract_${tag}"
        rm -rf "$out"; mkdir -p "$out"
        "$work_dir/bin/Linux/x86_64/extract.erofs" -x -i "$img" -o "$out" >/dev/null 2>&1 || {
            echo "extract.erofs failed for $img"
            return 1
        }
        (cd "$out/$stem" && find . -type f -print0 | LC_ALL=C sort -z | xargs -0 -r sha256sum) > "$bench_tmp/${tag}.sha256"
        (cd "$out/$stem" && find . -type l -printf '%P -> %l\n' | LC_ALL=C sort) > "$bench_tmp/${tag}.symlinks"
        (cd "$out/$stem" && find . -type f -links +1 -printf '%n %P\n' | LC_ALL=C sort) > "$bench_tmp/${tag}.hardlinks"
        LC_ALL=C sort "$out/config/${stem}_fs_config" > "$bench_tmp/${tag}.fs_config"
        LC_ALL=C sort "$out/config/${stem}_file_contexts" > "$bench_tmp/${tag}.file_contexts"
        if command -v getfattr >/dev/null 2>&1; then
            (cd "$out/$stem" && getfattr -h -R -d -m - . 2>/dev/null) > "$bench_tmp/${tag}.xattr"
        else
            : > "$bench_tmp/${tag}.xattr"
        fi
    }
    snapshot_erofs "$bench_tmp/odm_legacy.img" "legacy"

    for w in 1 2 4; do
        /usr/bin/time -f "odm_w${w}: wall=%e s user=%U s sys=%S s rss=%M KiB io=%I/%O" \
            "$aosp_mkfs" --quiet --workers="$w" -zlz4hc,9 --mount-point odm \
            --fs-config-file="$odm_cfg/odm_fs_config" --file-contexts="$odm_cfg/odm_file_contexts" \
            "$bench_tmp/odm_w${w}.img" "$odm_dir" 2>&1
        echo "odm_w${w}_size=$(stat -c%s "$bench_tmp/odm_w${w}.img")"
        "$HYPERMOS_CORE_BIN" validate image --filesystem erofs "$bench_tmp/odm_w${w}.img"
        snapshot_erofs "$bench_tmp/odm_w${w}.img" "w${w}"
        for kind in sha256 symlinks hardlinks fs_config file_contexts xattr; do
            if cmp -s "$bench_tmp/legacy.${kind}" "$bench_tmp/w${w}.${kind}"; then
                echo "odm_w${w}_cmp_${kind}=PASS"
            else
                echo "odm_w${w}_cmp_${kind}=DIFF"
                diff -u "$bench_tmp/legacy.${kind}" "$bench_tmp/w${w}.${kind}" | head -n 20 || true
            fi
        done
    done
    rm -rf "$bench_tmp"
    echo "=== EROFS_ODM_BENCH_END ==="
fi
pack_failed=0
running_jobs=0

for pname in "${pack_order[@]}"; do
    if [ -d "$work_dir/build/baserom/images/$pname" ]; then
        time_build_step "Pack $pname" pack_partition "$pname" &
        running_jobs=$((running_jobs + 1))

        if [ "$running_jobs" -ge "$PACK_JOBS" ]; then
            wait -n || pack_failed=1
            running_jobs=$((running_jobs - 1))
        fi
    fi
done

while [ "$running_jobs" -gt 0 ]; do
    wait -n || pack_failed=1
    running_jobs=$((running_jobs - 1))
done

if [ "$pack_failed" -ne 0 ]; then
    error "One or more partition repack jobs failed."
    exit 1
fi

if [[ "${HYPERMOS_FASTBOOTD_ONLY:-0}" == "1" ]]; then
    python3 "$work_dir/bin/fastbootd/export.py" --export \
        --root "$work_dir" --select "$FASTBOOTD_PARTITIONS" \
        --out "$work_dir/out/fastbootd" || {
        error "FastbootD: unable to stage selected images"
        exit 1
    }
    ok "FastbootD selected partition images exported; no super/ROM ZIP created"
    exit 0
fi

if grep -q "ro.build.ab_update=true" build/baserom/images/vendor/build.prop;  then
    is_ab_device=true
else
    is_ab_device=false

fi

# Pack super.img
if [[ "$is_ab_device" == false ]]; then
    repack "Packing super.img for A-only device"
    GROUP_SIZE=$((superSize - 268435456))   
    lpargs="-F --output build/baserom/images/super.img --metadata-size 65536 --super-name super --metadata-slots 2 --block-size 4096 --device super:$superSize --group=qti_dynamic_partitions:$GROUP_SIZE"
    
    for pname in ${super_list}; do
        if [ -f "build/baserom/images/${pname}.img" ]; then
            if [[ "$OSTYPE" == "darwin"* ]]; then
                subsize=$(stat -f%z "build/baserom/images/${pname}.img")
            else
                subsize=$(du -sb "build/baserom/images/${pname}.img" | awk '{print $1}')
            fi
            repack "Super sub-partition [$pname] size: [$subsize]"
            lpargs="$lpargs --partition ${pname}:readonly:${subsize}:qti_dynamic_partitions --image ${pname}=build/baserom/images/${pname}.img"
        fi
    done

else
    repack "Packing super.img for V-AB device"
    
    GROUP_SIZE=$((superSize - 268435456))   # 256MB margin - Fix for error -22
    
    lpargs="-F --sparse --virtual-ab --output $work_dir/build/baserom/images/super.img --metadata-size 65536 --super-name super --metadata-slots 3 --block-size 4096 --device super:$superSize --group=qti_dynamic_partitions_a:$GROUP_SIZE --group=qti_dynamic_partitions_b:$GROUP_SIZE"
    
    for pname in ${super_list}; do
        if [ -f "build/baserom/images/${pname}.img" ]; then
            subsize=$(du -sb "build/baserom/images/${pname}.img" | awk '{print $1}')
            repack "Super sub-partition [$pname] size: [$subsize]"
            lpargs="$lpargs --partition ${pname}_a:readonly:${subsize}:qti_dynamic_partitions_a --image ${pname}_a=build/baserom/images/${pname}.img --partition ${pname}_b:readonly:0:qti_dynamic_partitions_b"
        fi
    done
fi

# Run lpmake
if [[ "$lpargs" != *"--partition "* ]]; then
    repack "Error: No partitions to pack into super.img (Partition table must have at least one entry)."
    exit 1
fi
lpmake $lpargs || exit 1

if [ -f "$work_dir/build/baserom/images/super.img" ]; then
    if [[ -n "${HYPERMOS_CORE_BIN:-}" ]]; then
        expected_parts=()
        for pname in ${super_list}; do
            [[ -f "build/baserom/images/${pname}.img" ]] || continue
            if [[ "$is_ab_device" == true ]]; then
                pname="${pname}_a"
            fi
            expected_parts+=(-p "$pname")
        done
        "$HYPERMOS_CORE_BIN" validate super --max-bytes "$superSize" "${expected_parts[@]}" \
            "$work_dir/build/baserom/images/super.img" || exit 1
    fi
    repack "Successfully packed super.img."
else
    repack "Unable to pack super.img."
    exit 1
fi

for pname in ${super_list}; do
    rm -rf "$work_dir/build/baserom/images/${pname}.img" 2>/dev/null
done

find "$work_dir/build" -exec touch -t 200901010000.00 {} + 2> /dev/null || true
ok "Partition and super image repack completed"
