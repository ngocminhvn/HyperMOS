#!/usr/bin/env bash
work_dir=$(pwd)
# APK/JAR manipulation functions
TOOLS_DIR="$work_dir/bin/apktool"
WORK_DIR="$work_dir"
BACKUP_DIR="$WORK_DIR/backup"
SCRIPT_DIR="$work_dir/bin/package/COREPATCH"

decompile_apk() {
  local apk_file="$1"
  local base_name
  base_name="$(basename "$apk_file" .apk)"
  local output_dir="$WORK_DIR/${base_name}_decompile"

  echo "Decompiling $apk_file with apkeditor..."

  # Validate apk file before processing
  if [ ! -f "$apk_file" ]; then
    echo "Error: apk file $apk_file not found!"
    exit 1
  fi

  rm -rf "$output_dir"

  # Run apkeditor
  if ! java -jar "$TOOLS_DIR/apkeditor.jar" d -i "$apk_file" -o "$output_dir"; then
    echo "Error: Failed to decompile $apk_file with apkeditor"
    exit 1
  fi
}

recompile_apk() {
  local apk_file="$1"
  local base_name
  base_name="$(basename "$apk_file" .apk)"
  local output_dir="$WORK_DIR/${base_name}_decompile"
  local patched_apk="${base_name}_patched.apk"

  echo "Recompiling $apk_file with apkeditor..."

  # Check if decompiled directory exists
  if [ ! -d "$output_dir" ]; then
    echo "Error: Decompiled directory $output_dir not found!"
    echo "This means the decompilation step failed."
    exit 1
  fi

  # Run apkeditor
  if ! java -jar "$TOOLS_DIR/apkeditor.jar" b -i "$output_dir" -o "$patched_apk"; then
    echo "Error: Failed to recompile $output_dir with apkeditor"
    exit 1
  fi
}

backup_original_jar() {
  local jar_file="$1"
  local base_name
  base_name=$(basename "$jar_file" .jar)
  mkdir -p "$BACKUP_DIR/$base_name"
  # Save META-INF and res if present (silently ignore missing)
  unzip -o "$jar_file" "META-INF/*" "res/*" -d "$BACKUP_DIR/$base_name" > /dev/null 2>&1 || true
  # Also copy whole jar for safety
  cp -a "$jar_file" "$BACKUP_DIR/${base_name}.orig.jar"
  log "Backed up $jar_file -> $BACKUP_DIR/$base_name"
}

_corepatch_stat() {
  local key="$1"
  printf '%s\n' "$key" >> "${WORK_DIR}/.corepatch_stats" 2>/dev/null || true
}

_smali_dir_hash() {
  local dir="$1"
  if [ ! -d "$dir" ]; then
    printf 'missing\n'
    return 0
  fi
  (cd "$dir" && find . -type f -print0 | LC_ALL=C sort -z | xargs -0 -r sha256sum) | sha256sum | cut -d' ' -f1
}

# Decompile JAR using baksmali v2
# Uses API_LEVEL if set (e.g. API_LEVEL=33 for Android 13)
decompile_jar() {
  local jar_file="$1"
  local base_name
  base_name=$(basename "$jar_file" .jar)
  local output_dir="${WORK_DIR}/${base_name}_decompile"
  local api_flag=""
  # smali v2 bundled in the ROM build cannot assemble API 36/37 DEX.
  # Use its supported compatibility API level (Android 14) for the DEX toolchain.
  local dex_api="${API_LEVEL:-}"
  case "$dex_api" in 36|37) dex_api=34 ;; esac
  [ -n "$dex_api" ] && api_flag="--api $dex_api"

  log "Decompiling $jar_file -> $output_dir (baksmali v2)"

  # Validate JAR file
  if [ ! -f "$jar_file" ]; then
    err "JAR file $jar_file not found!"
    return 1
  fi

  # Check if JAR file is valid ZIP
  if ! unzip -t "$jar_file" > /dev/null 2>&1; then
    err "$jar_file is corrupted or not a valid ZIP file!"
    return 1
  fi

  rm -rf "$output_dir" > /dev/null 2>&1 || true
  mkdir -p "$output_dir" "$output_dir/.orig_dex"
  : > "$output_dir/.smali_hashes"

  backup_original_jar "$jar_file"

  # Extract all JAR contents
  unzip -o "$jar_file" -d "$output_dir" > /dev/null 2>&1

  # Determine which DEX files actually need disassembly.
  # Safety: the Rust lookup may return an empty or invalid list (every
  # target class renamed or absent on this Android version). Enabling
  # targeted mode on such a result would skip every DEX below and the
  # jar would be "patched" with its original classes.dex untouched.
  # An empty/invalid result therefore falls back to full disassembly,
  # like the legacy pipeline. A missing REQUIRED class is a hard error:
  # the class is not in the jar at all, so no disassembly mode can help.
  local -A selected_dex=()
  local use_targeted=0
  if [ -n "${COREPATCH_TARGET_CLASSES:-}" ] && [ -n "${HYPERMOS_CORE_BIN:-}" ] && [ -x "${HYPERMOS_CORE_BIN}" ]; then
    local dex_inputs=()
    local d
    for d in "$output_dir"/classes*.dex; do
      [ -f "$d" ] && dex_inputs+=("$d")
    done
    if [ ${#dex_inputs[@]} -gt 0 ]; then
      local desc_args=() desc
      for desc in ${COREPATCH_TARGET_CLASSES}; do
        desc_args+=(--descriptor "$desc")
      done
      # --map reports "descriptor<TAB>dex-path" per found class, so a
      # partial match can be audited instead of silently skipped.
      local matched_map=""
      if matched_map=$("$HYPERMOS_CORE_BIN" dex-find-classes --allow-missing --map "${desc_args[@]}" "${dex_inputs[@]}" 2>"$output_dir/.dex_find.err"); then
        local -A found_desc=()
        local map_desc map_path
        while IFS=$'\t' read -r map_desc map_path; do
          [ -n "$map_desc" ] && [ -n "$map_path" ] || continue
          # Only accept DEX files that really exist in this decompile dir.
          [ -f "$map_path" ] || continue
          found_desc["$map_desc"]=1
          selected_dex["$(basename "$map_path")"]=1
        done <<< "$matched_map"
        # Audit the match before trusting it.
        local missing_required=() req is_required
        for desc in ${COREPATCH_TARGET_CLASSES}; do
          [ -n "${found_desc[$desc]:-}" ] && continue
          is_required=0
          for req in ${COREPATCH_REQUIRED_CLASSES:-}; do
            [ "$req" = "$desc" ] && is_required=1 && break
          done
          if [ "$is_required" -eq 1 ]; then
            missing_required+=("$desc")
          else
            warn "CorePatch: optional target class not found (may be absent on this Android version): $desc"
          fi
        done
        if [ ${#missing_required[@]} -gt 0 ]; then
          err "CorePatch: required target class(es) missing from ${jar_file##*/}: ${missing_required[*]}"
          return 1
        fi
        if [ ${#selected_dex[@]} -gt 0 ]; then
          use_targeted=1
          for d in ${COREPATCH_FORCE_DEX:-}; do
            [ -f "$output_dir/$d" ] && selected_dex["$d"]=1
          done
        else
          warn "CorePatch: no target class found in ${jar_file##*/}; falling back to full disassembly"
        fi
      else
        warn "CorePatch: dex-find-classes failed for ${jar_file##*/} (see $output_dir/.dex_find.err); falling back to full disassembly"
      fi
    fi
  fi

  # Disassemble selected (or all) DEX files with baksmali v2
  for dex in "$output_dir"/*.dex; do
    [ -f "$dex" ] || continue
    local dex_base
    dex_base=$(basename "$dex")
    if [ "$use_targeted" -eq 1 ] && [ -z "${selected_dex[$dex_base]:-}" ]; then
      continue
    fi
    local dex_name
    dex_name=$(basename "$dex" .dex)
    local smali_dir
    if [ "$dex_name" = "classes" ]; then
      smali_dir="$output_dir/smali"
    else
      # classes2 -> smali_classes2, classes3 -> smali_classes3, etc.
      smali_dir="$output_dir/smali_${dex_name}"
    fi

    _corepatch_stat jvm
    _corepatch_stat disassemble
    java -jar "$TOOLS_DIR/baksmaliv2.jar" d $api_flag "$dex" -o "$smali_dir" || {
      err "baksmali failed to disassemble $(basename "$dex")"
      return 1
    }
    # Preserve original DEX in .orig_dex/ so unmodified smali dirs skip reassembly
    if [ -d "$smali_dir" ]; then
      mv -f "$dex" "$output_dir/.orig_dex/$dex_base"
      printf '%s\t%s\n' "$(basename "$smali_dir")" "$(_smali_dir_hash "$smali_dir")" >> "$output_dir/.smali_hashes"
    fi
  done

  # Record the CorePatch attempt for recompile_jar to verify against.
  # recompile_jar must prove the mandatory patches really landed instead
  # of trusting the patch helpers' exit codes (they only warn on a miss).
  # The marker also carries the decompile-time hash of every required
  # class file, so recompile can check that each one actually changed.
  if [ -n "${COREPATCH_TARGET_CLASSES:-}" ]; then
    : > "$output_dir/.corepatch_targeted"
    if [ "$use_targeted" -eq 1 ]; then
      printf 'mode=targeted\n' >> "$output_dir/.corepatch_targeted"
    else
      printf 'mode=full\n' >> "$output_dir/.corepatch_targeted"
    fi
    local req req_rel req_file req_dir
    for req in ${COREPATCH_REQUIRED_CLASSES:-}; do
      req_rel="${req#L}"
      req_rel="${req_rel%;}.smali"
      req_file=""
      for req_dir in "$output_dir"/smali "$output_dir"/smali_classes*; do
        [ -f "$req_dir/$req_rel" ] && req_file="$req_dir/$req_rel" && break
      done
      if [ -z "$req_file" ]; then
        err "CorePatch: required class $req was found in DEX but has no disassembled smali file"
        return 1
      fi
      printf 'required\t%s\t%s\t%s\n' "$req" "$(sha256sum "$req_file" | cut -d' ' -f1)" "${req_file#"$output_dir"/}" >> "$output_dir/.corepatch_targeted"
    done
  fi

  log "Decompile finished: $output_dir"

  # Provide compatibility symlinks (classes -> smali, classesN -> smali_classesN)
  if [ -d "$output_dir/smali" ] && [ ! -e "$output_dir/classes" ]; then
    ln -s "smali" "$output_dir/classes" 2>/dev/null || true
  fi
  for n in 2 3 4 5 6 7 8 9; do
    if [ -d "$output_dir/smali_classes${n}" ] && [ ! -e "$output_dir/classes${n}" ]; then
      ln -s "smali_classes${n}" "$output_dir/classes${n}" 2>/dev/null || true
    fi
  done

  echo "$output_dir"
}

# Recompile JAR using smali v2
# Uses API_LEVEL if set (e.g. API_LEVEL=33 for Android 13)
recompile_jar() {
  local jar_file="$1" # original jar file path (used only for name)
  local base_name
  base_name=$(basename "$jar_file" .jar)
  local output_dir="${WORK_DIR}/${base_name}_decompile"
  local patched_jar="${base_name}_patched.jar"
  local api_flag=""
  # smali v2 bundled in the ROM build cannot assemble API 36/37 DEX.
  # Use its supported compatibility API level (Android 14) for the DEX toolchain.
  local dex_api="${API_LEVEL:-}"
  case "$dex_api" in 36|37) dex_api=34 ;; esac
  [ -n "$dex_api" ] && api_flag="--api $dex_api"

  log "Recompiling $output_dir -> $patched_jar (smali v2)"
  if [ ! -d "$output_dir" ]; then
    err "Recompile failed: decompile dir not found: $output_dir"
    return 1
  fi

  # Remove compatibility symlinks before assembly
  for link in "$output_dir/classes" "$output_dir"/classes[0-9]*; do
    [ -L "$link" ] && rm -f "$link"
  done

  local -A orig_hashes=()
  if [ -f "$output_dir/.smali_hashes" ]; then
    local hdir hval
    while IFS=$'\t' read -r hdir hval; do
      [ -n "$hdir" ] && orig_hashes["$hdir"]="$hval"
    done < "$output_dir/.smali_hashes"
  fi

  # CorePatch verification (only for jars that went through a targeted
  # CorePatch decompile -- see .corepatch_targeted). Patch helpers only
  # warn when a target is missing, so a zero exit code cannot prove a
  # mandatory patch landed. Refuse to ship a jar that did not change --
  # but only when the jar carries REQUIRED (mandatory) classes. Jars
  # with no required classes (services, miui-services, miui-framework)
  # carry only optional feature patches that may legitimately have no
  # target on a given ROM; refusing there blocked whole builds on ROMs
  # where the optional patch simply does not apply (verified live:
  # services.jar on OS3 308/309, Circle to Search patterns absent).
  # A no-op on such a jar is a loud warning, not a build failure.
  if [ -f "$output_dir/.corepatch_targeted" ]; then
    local required_count=0
    required_count=$(grep -c $'^required\t' "$output_dir/.corepatch_targeted" || true)
    local changed_any=0 vdir vhash
    for vdir in "${!orig_hashes[@]}"; do
      vhash=$(_smali_dir_hash "$output_dir/$vdir")
      if [ "$vhash" != "${orig_hashes[$vdir]}" ]; then
        changed_any=1
        break
      fi
    done
    if [ "$changed_any" -eq 0 ]; then
      if [ "$required_count" -gt 0 ]; then
        err "CorePatch: no smali changes in $output_dir; refusing to ship an unpatched JAR"
        return 1
      fi
      warn "CorePatch: no smali changes in $output_dir (no required classes for this jar); shipping the jar unchanged -- check whether the optional feature patch applies to this ROM"
    fi
    local vkind vdesc vsha vrel vfile
    while IFS=$'\t' read -r vkind vdesc vsha vrel; do
      [ "$vkind" = "required" ] || continue
      vfile="$output_dir/$vrel"
      if [ ! -f "$vfile" ]; then
        err "CorePatch: required class smali missing after patching: $vdesc ($vrel)"
        return 1
      fi
      if [ "$(sha256sum "$vfile" | cut -d' ' -f1)" = "$vsha" ]; then
        err "CorePatch: required patch did not change $vdesc ($vrel)"
        return 1
      fi
    done < "$output_dir/.corepatch_targeted"
  fi

  # Reassemble each modified smali directory -> DEX; restore unchanged DEX directly
  for smali_dir in "$output_dir"/smali "$output_dir"/smali_classes*; do
    [ -d "$smali_dir" ] || continue
    local dir_name
    dir_name=$(basename "$smali_dir")
    local dex_name
    if [ "$dir_name" = "smali" ]; then
      dex_name="classes.dex"
    else
      # smali_classes2 -> classes2.dex
      dex_name="${dir_name#smali_}.dex"
    fi

    if [ -f "$output_dir/.orig_dex/$dex_name" ] && [ -n "${orig_hashes[$dir_name]:-}" ]; then
      local cur_hash
      cur_hash=$(_smali_dir_hash "$smali_dir")
      if [ "$cur_hash" = "${orig_hashes[$dir_name]}" ]; then
        mv -f "$output_dir/.orig_dex/$dex_name" "$output_dir/$dex_name"
        rm -rf "$smali_dir"
        continue
      fi
    fi

    _corepatch_stat jvm
    _corepatch_stat assemble
    java -jar "$TOOLS_DIR/smaliv2.jar" a $api_flag "$smali_dir" -o "$output_dir/$dex_name" || {
      err "smali failed to assemble $dir_name"
      return 1
    }
    # Remove smali dir after successful assembly
    [ -f "$output_dir/$dex_name" ] && rm -rf "$smali_dir"
  done

  # Remove internal metadata and apktool artifacts before zipping
  rm -rf "$output_dir/.orig_dex" "$output_dir/.smali_hashes" "$output_dir/apktool.yml" "$output_dir/.corepatch_targeted" "$output_dir/.dex_find.err" 2>/dev/null || true

  # Create JAR (uncompressed ZIP) - try 7z first, fall back to zip
  rm -f "$WORK_DIR/$patched_jar" 2>/dev/null || true
  if command -v 7z > /dev/null 2>&1; then
    (cd "$output_dir" && 7z a -tzip -mx=0 "$WORK_DIR/$patched_jar" . > /dev/null 2>&1) || {
      err "7z failed to create JAR archive"
      return 1
    }
  else
    (cd "$output_dir" && zip -r -0 "$WORK_DIR/$patched_jar" . > /dev/null 2>&1) || {
      err "zip failed to create JAR archive"
      return 1
    }
  fi

  _corepatch_stat jvm
  java -jar "$TOOLS_DIR/timestamp.jar" "$patched_jar" 1199145600

  log "Created patched JAR: $patched_jar"
  echo "$patched_jar"
}
