#!/usr/bin/env bash
# Fail-closed services.jar patch pipeline for Kaorios v2.0.6.4:
# ComputerEngine (visibility + package states + installer + FakeGApps),
# SystemServer (initSystemServer), optional AppsFilterBase, and optional AccessibilityManagerService.
set -euo pipefail

TASK_DIR=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
TASK_INPUT=
TASK_OUTPUT=
TASK_KAORIOS_DEX=
TASK_BAKSMALI=
TASK_SMALI=
TASK_API=37
TASK_SMALI_API=
TASK_UPDATE=()

usage() {
    cat <<'EOF'
Usage: patch-services-a17-artifact.sh --input services.jar --output services-patched.jar \
    --baksmali baksmali.jar --smali smali.jar [--kaorios-dex classes.dex] \
    [--api 37] [--smali-api 37] [--update]

The input JAR must contain classes*.dex. The script disassembles the DEXes defining
ComputerEngine, SystemServer, and (when present) AppsFilterBase and AccessibilityManagerService,
patches all hooks, reassembles modified DEXes, verifies all untouched DEXes are byte-identical,
and runs caller (and optional payload ABI) verification on candidate output before atomic publish.
EOF
}

while (($#)); do
    case "$1" in
        --input) TASK_INPUT=$2; shift 2 ;;
        --output) TASK_OUTPUT=$2; shift 2 ;;
        --kaorios-dex) TASK_KAORIOS_DEX=$2; shift 2 ;;
        --baksmali) TASK_BAKSMALI=$2; shift 2 ;;
        --smali) TASK_SMALI=$2; shift 2 ;;
        --api) TASK_API=$2; shift 2 ;;
        --smali-api) TASK_SMALI_API=$2; shift 2 ;;
        --update) TASK_UPDATE=(--update); shift ;;
        -h|--help) usage; exit 0 ;;
        *) echo "Unknown argument: $1" >&2; usage >&2; exit 2 ;;
    esac
done

for TASK_REQUIRED in "$TASK_INPUT" "$TASK_OUTPUT" "$TASK_BAKSMALI" "$TASK_SMALI"; do
    if [[ -z "$TASK_REQUIRED" ]]; then
        usage >&2
        exit 2
    fi
done
test -f "$TASK_INPUT"
test -f "$TASK_BAKSMALI"
test -f "$TASK_SMALI"
if [[ -n "$TASK_KAORIOS_DEX" ]]; then
    test -f "$TASK_KAORIOS_DEX"
fi
if [[ $(realpath -m -- "$TASK_INPUT") == $(realpath -m -- "$TASK_OUTPUT") ]] || [[ -e "$TASK_OUTPUT" && "$TASK_INPUT" -ef "$TASK_OUTPUT" ]]; then
    echo "Input and output must be different files." >&2
    exit 2
fi

TASK_SMALI_API=${TASK_SMALI_API:-$TASK_API}
if [[ ! "$TASK_API" =~ ^[1-9][0-9]*$ || ! "$TASK_SMALI_API" =~ ^[1-9][0-9]*$ ]]; then
    echo "API levels must be positive integers." >&2
    exit 2
fi
printf 'Target API: %s; smali opcode API: %s\n' "$TASK_API" "$TASK_SMALI_API"

run_baksmali() {
    local dex=$1 out_dir=$2
    if java -jar "$TASK_BAKSMALI" --version >/dev/null 2>&1; then
        java -jar "$TASK_BAKSMALI" disassemble "$dex" --api "$TASK_SMALI_API" --output "$out_dir"
    else
        local lib_dir
        lib_dir=$(dirname "$TASK_BAKSMALI")
        local cp="$TASK_BAKSMALI:$lib_dir/smali-dexlib2.jar:$lib_dir/smali-util.jar:$lib_dir/antlr-runtime.jar:$lib_dir/jcommander.jar:$lib_dir/guava.jar"
        java -cp "$cp" com.android.tools.smali.baksmali.Main disassemble "$dex" --api "$TASK_SMALI_API" --output "$out_dir"
    fi
}

run_smali() {
    local smali_dir=$1 out_dex=$2
    if java -jar "$TASK_SMALI" --version >/dev/null 2>&1; then
        java -jar "$TASK_SMALI" assemble "$smali_dir" --api "$TASK_SMALI_API" --output "$out_dex"
    else
        local lib_dir
        lib_dir=$(dirname "$TASK_SMALI")
        local cp="$TASK_SMALI:$lib_dir/smali-dexlib2.jar:$lib_dir/smali-util.jar:$lib_dir/antlr-runtime.jar:$lib_dir/jcommander.jar:$lib_dir/guava.jar"
        java -cp "$cp" com.android.tools.smali.smali.Main assemble "$smali_dir" --api "$TASK_SMALI_API" --output "$out_dex"
    fi
}

TASK_WORK=$(mktemp -d /tmp/kaorios-services-a17.XXXXXX)
trap 'rm -rf -- "$TASK_WORK"' EXIT
TASK_UNPACKED="$TASK_WORK/unpacked"
mkdir -p "$TASK_UNPACKED"

# 1. Unpack services.jar
unzip -q "$TASK_INPUT" -d "$TASK_UNPACKED"

# 2. Plan patch: discover required and optional target owner DEXes, snapshot hashes
TASK_PLAN_OUTPUT="$TASK_WORK/plan.txt"
TASK_HASHES_JSON="$TASK_WORK/before_hashes.json"
python3 -I "$TASK_DIR/patch-dex-artifact-plan.py" plan "$TASK_UNPACKED" \
    "Lcom/android/server/pm/ComputerEngine;" \
    "Lcom/android/server/SystemServer;" \
    --optional "Lcom/android/server/pm/AppsFilterBase;" \
    --optional "Lcom/android/server/accessibility/AccessibilityManagerService;" \
    --save-hashes "$TASK_HASHES_JSON" > "$TASK_PLAN_OUTPUT"

TASK_DEX_CE=$(grep '^OWNER_DEX_ComputerEngine=' "$TASK_PLAN_OUTPUT" | cut -d= -f2 || true)
TASK_DEX_SS=$(grep '^OWNER_DEX_SystemServer=' "$TASK_PLAN_OUTPUT" | cut -d= -f2 || true)
TASK_DEX_AF=$(grep '^OWNER_DEX_AppsFilterBase=' "$TASK_PLAN_OUTPUT" | cut -d= -f2 || true)
TASK_DEX_A11Y=$(grep '^OWNER_DEX_AccessibilityManagerService=' "$TASK_PLAN_OUTPUT" | cut -d= -f2 || true)
TASK_MODIFIED_DEXES=$(grep '^MODIFIED_DEXES=' "$TASK_PLAN_OUTPUT" | cut -d= -f2 || true)

if [[ -z "$TASK_DEX_CE" || -z "$TASK_DEX_SS" || -z "$TASK_MODIFIED_DEXES" ]]; then
    echo "Failed to find owner DEXes for ComputerEngine or SystemServer" >&2
    exit 1
fi

# 3. Disassemble each unique affected DEX once, patch its targets, and reassemble
IFS=',' read -r -a TASK_DEXES <<< "$TASK_MODIFIED_DEXES"
TASK_TREES="$TASK_WORK/trees"
mkdir -p "$TASK_TREES"
for TASK_DEX in "${TASK_DEXES[@]}"; do
    TASK_SMALI_DIR="$TASK_TREES/$TASK_DEX"
    run_baksmali "$TASK_UNPACKED/$TASK_DEX" "$TASK_SMALI_DIR"

    if [[ "$TASK_DEX" == "$TASK_DEX_CE" ]]; then
        python3 -I "$TASK_DIR/patch-services-a17.py" "$TASK_SMALI_DIR/com/android/server/pm/ComputerEngine.smali" "${TASK_UPDATE[@]}"
    fi
    if [[ "$TASK_DEX" == "$TASK_DEX_SS" ]]; then
        python3 -I "$TASK_DIR/patch-systemserver-a17.py" "$TASK_SMALI_DIR/com/android/server/SystemServer.smali" "${TASK_UPDATE[@]}"
    fi
    if [[ -n "$TASK_DEX_AF" && "$TASK_DEX" == "$TASK_DEX_AF" ]]; then
        python3 -I "$TASK_DIR/patch-appsfilter-a17.py" "$TASK_SMALI_DIR/com/android/server/pm/AppsFilterBase.smali"
    fi
    if [[ -n "$TASK_DEX_A11Y" && "$TASK_DEX" == "$TASK_DEX_A11Y" ]]; then
        python3 -I "$TASK_DIR/patch-accessibility-a17.py" "$TASK_SMALI_DIR/com/android/server/accessibility/AccessibilityManagerService.smali"
    fi
done

# Pre-assembly verification across all patched trees
python3 -I "$TASK_DIR/verify-services-a17-hooks.py" "$TASK_TREES"
python3 -I "$TASK_DIR/verify-systemserver-a17-hooks.py" "$TASK_TREES"

for TASK_DEX in "${TASK_DEXES[@]}"; do
    TASK_NEW_DEX="$TASK_WORK/$TASK_DEX"
    run_smali "$TASK_TREES/$TASK_DEX" "$TASK_NEW_DEX"
    test -s "$TASK_NEW_DEX"
    mv "$TASK_NEW_DEX" "$TASK_UNPACKED/$TASK_DEX"
done

# 4. Assert all untouched DEX files are byte-for-byte identical
python3 -I "$TASK_DIR/patch-dex-artifact-plan.py" verify-untouched "$TASK_HASHES_JSON" "$TASK_UNPACKED" "$TASK_MODIFIED_DEXES"

# 5. Pack candidate patched services JAR in temporary workspace
TASK_CANDIDATE="$TASK_WORK/services-candidate.jar"
(cd "$TASK_UNPACKED" && zip -q -0 -r "$TASK_CANDIDATE" .)
unzip -tq "$TASK_CANDIDATE"

# 6. Re-extract the actual candidate before verifying all caller hooks (and optional payload ABI).
TASK_CANDIDATE_DEX="$TASK_WORK/candidate_dex"
TASK_VERIFY_ROOT="$TASK_WORK/verify_smali"
mkdir -p "$TASK_CANDIDATE_DEX" "$TASK_VERIFY_ROOT"
unzip -q "$TASK_CANDIDATE" -d "$TASK_CANDIDATE_DEX"
python3 -I "$TASK_DIR/patch-dex-artifact-plan.py" verify-untouched "$TASK_HASHES_JSON" "$TASK_CANDIDATE_DEX" "$TASK_MODIFIED_DEXES"

for TASK_DEX in "${TASK_DEXES[@]}"; do
    run_baksmali "$TASK_CANDIDATE_DEX/$TASK_DEX" "$TASK_VERIFY_ROOT/$TASK_DEX"
done
python3 -I "$TASK_DIR/verify-services-a17-hooks.py" "$TASK_VERIFY_ROOT"
python3 -I "$TASK_DIR/verify-systemserver-a17-hooks.py" "$TASK_VERIFY_ROOT"

if [[ -n "$TASK_KAORIOS_DEX" ]]; then
    TASK_KAORIOS_SMALI="$TASK_WORK/kaorios_smali"
    mkdir -p "$TASK_KAORIOS_SMALI"
    run_baksmali "$TASK_KAORIOS_DEX" "$TASK_KAORIOS_SMALI"
    python3 -I "$TASK_DIR/verify-payload-abi.py" "$TASK_VERIFY_ROOT" \
        --payload-smali "$TASK_KAORIOS_SMALI"
fi

# 7. Publish via destination-local staging
TASK_OUTPUT_ABS=$(realpath -m "$TASK_OUTPUT")
python3 -I "$TASK_DIR/publish-verified-artifact.py" "$TASK_CANDIDATE" "$TASK_OUTPUT_ABS"
echo "Successfully published verified services.jar to $TASK_OUTPUT_ABS (modified: $TASK_MODIFIED_DEXES)"
