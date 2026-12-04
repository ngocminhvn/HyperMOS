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

# Stable hash for a fully disassembled Smali directory. This keeps the
# CorePatch verification independent from the optional Rust DEX scanner.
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
  mkdir -p "$output_dir"

  backup_original_jar "$jar_file"

  # Extract all JAR contents
  unzip -o "$jar_file" -d "$output_dir" > /dev/null 2>&1

  # Disassemble each DEX file with baksmali v2
  for dex in "$output_dir"/*.dex; do
    [ -f "$dex" ] || continue
    local dex_name
    dex_name=$(basename "$dex" .dex)
    local smali_dir
    if [ "$dex_name" = "classes" ]; then
      smali_dir="$output_dir/smali"
    else
      # classes2 -> smali_classes2, classes3 -> smali_classes3, etc.
      smali_dir="$output_dir/smali_${dex_name}"
    fi

    java -jar "$TOOLS_DIR/baksmaliv2.jar" d $api_flag "$dex" -o "$smali_dir" || {
      err "baksmali failed to disassemble $(basename "$dex")"
      return 1
    }
    # Remove original DEX after successful disassembly
    [ -d "$smali_dir" ] && rm -f "$dex"
  done

  # Snapshot the complete legacy Baksmali output for CorePatch verification.
  # Unlike the Rust-targeted path, this pipeline disassembles every DEX,
  # so class presence and patch results can be checked directly from Smali.
  if [[ "${COREPATCH_VERIFY:-0}" == "1" ]]; then
    : > "$output_dir/.corepatch_verify"
    : > "$output_dir/.corepatch_smali_hashes"
    local smali_dir req req_rel req_file req_sha req_rel_path
    for smali_dir in "$output_dir"/smali "$output_dir"/smali_classes*; do
      [ -d "$smali_dir" ] || continue
      printf '%s\t%s\n' "$(basename "$smali_dir")" "$(_smali_dir_hash "$smali_dir")" >> "$output_dir/.corepatch_smali_hashes"
    done
    for req in ${COREPATCH_REQUIRED_CLASSES:-}; do
      req_rel="${req#L}"
      req_rel="${req_rel%;}.smali"
      req_file=$(find "$output_dir" -type f -path "*/$req_rel" -print -quit)
      if [ -z "$req_file" ]; then
        err "CorePatch: required class missing from ${jar_file##*/}: $req"
        return 1
      fi
      req_sha=$(sha256sum "$req_file" | cut -d' ' -f1)
      req_rel_path="${req_file#"$output_dir"/}"
      printf 'required\t%s\t%s\t%s\n' "$req" "$req_sha" "$req_rel_path" >> "$output_dir/.corepatch_verify"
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

  # Verify CorePatch changes before assembling any DEX. A jar with mandatory
  # classes must contain every required class and each one must be modified.
  # Optional-only jars may legitimately have no matching patch on a ROM;
  # warn and preserve the original JAR instead of failing the whole build.
  if [ -f "$output_dir/.corepatch_verify" ]; then
    local -A orig_hashes=()
    local hdir hval required_count changed_any=0 vdir vhash
    while IFS=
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

    java -jar "$TOOLS_DIR/smaliv2.jar" a $api_flag "$smali_dir" -o "$output_dir/$dex_name" || {
      err "smali failed to assemble $dir_name"
      return 1
    }
    # Remove smali dir after successful assembly
    [ -f "$output_dir/$dex_name" ] && rm -rf "$smali_dir"
  done

  # Remove internal CorePatch verification metadata before creating the JAR.
  rm -f "$output_dir/.corepatch_verify" "$output_dir/.corepatch_smali_hashes"
  # Remove apktool artifacts if leftover from previous runs
  rm -f "$output_dir/apktool.yml" 2>/dev/null || true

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

  java -jar "$TOOLS_DIR/timestamp.jar" "$patched_jar" 1199145600

  log "Created patched JAR: $patched_jar"
  echo "$patched_jar"
}
\t' read -r hdir hval; do
      [ -n "$hdir" ] && orig_hashes["$hdir"]="$hval"
    done < "$output_dir/.corepatch_smali_hashes"

    required_count=$(grep -c 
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

    java -jar "$TOOLS_DIR/smaliv2.jar" a $api_flag "$smali_dir" -o "$output_dir/$dex_name" || {
      err "smali failed to assemble $dir_name"
      return 1
    }
    # Remove smali dir after successful assembly
    [ -f "$output_dir/$dex_name" ] && rm -rf "$smali_dir"
  done

  # Remove apktool artifacts if leftover from previous runs
  rm -f "$output_dir/apktool.yml" 2>/dev/null || true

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

  java -jar "$TOOLS_DIR/timestamp.jar" "$patched_jar" 1199145600

  log "Created patched JAR: $patched_jar"
  echo "$patched_jar"
}
^required\t' "$output_dir/.corepatch_verify" || true)
    for vdir in "${!orig_hashes[@]}"; do
      vhash=$(_smali_dir_hash "$output_dir/$vdir")
      if [ "$vhash" != "${orig_hashes[$vdir]}" ]; then
        changed_any=1
        break
      fi
    done

    if [ "$changed_any" -eq 0 ]; then
      if [ "$required_count" -gt 0 ]; then
        err "CorePatch: no Smali changes in $output_dir; refusing to ship an unpatched JAR"
        return 1
      fi
      warn "CorePatch: no Smali changes in $output_dir (no required classes for this JAR); preserving the original JAR unchanged"
      cp -f "$jar_file" "$WORK_DIR/$patched_jar" || {
        err "CorePatch: unable to preserve original JAR: $jar_file"
        return 1
      }
      rm -f "$output_dir/.corepatch_verify" "$output_dir/.corepatch_smali_hashes"
      log "Preserved original JAR: $patched_jar"
      echo "$patched_jar"
      return 0
    fi

    local vkind vdesc vsha vrel vfile
    while IFS=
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

    java -jar "$TOOLS_DIR/smaliv2.jar" a $api_flag "$smali_dir" -o "$output_dir/$dex_name" || {
      err "smali failed to assemble $dir_name"
      return 1
    }
    # Remove smali dir after successful assembly
    [ -f "$output_dir/$dex_name" ] && rm -rf "$smali_dir"
  done

  # Remove apktool artifacts if leftover from previous runs
  rm -f "$output_dir/apktool.yml" 2>/dev/null || true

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

  java -jar "$TOOLS_DIR/timestamp.jar" "$patched_jar" 1199145600

  log "Created patched JAR: $patched_jar"
  echo "$patched_jar"
}
\t' read -r vkind vdesc vsha vrel; do
      [ "$vkind" = "required" ] || continue
      vfile="$output_dir/$vrel"
      if [ ! -f "$vfile" ]; then
        err "CorePatch: required class Smali missing after patching: $vdesc ($vrel)"
        return 1
      fi
      if [ "$(sha256sum "$vfile" | cut -d' ' -f1)" = "$vsha" ]; then
        err "CorePatch: required patch did not change $vdesc ($vrel)"
        return 1
      fi
    done < "$output_dir/.corepatch_verify"
  fi

  # Reassemble each smali directory -> DEX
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

    java -jar "$TOOLS_DIR/smaliv2.jar" a $api_flag "$smali_dir" -o "$output_dir/$dex_name" || {
      err "smali failed to assemble $dir_name"
      return 1
    }
    # Remove smali dir after successful assembly
    [ -f "$output_dir/$dex_name" ] && rm -rf "$smali_dir"
  done

  # Remove apktool artifacts if leftover from previous runs
  rm -f "$output_dir/apktool.yml" 2>/dev/null || true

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

  java -jar "$TOOLS_DIR/timestamp.jar" "$patched_jar" 1199145600

  log "Created patched JAR: $patched_jar"
  echo "$patched_jar"
}
