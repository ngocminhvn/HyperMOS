#!/usr/bin/env bash
set -euo pipefail

# Build AOSP mkfs.erofs with --workers (-DEROFS_MT_ENABLED) and Android fs_config/selinux support.
# Pinned upstream AOSP commits:
#   platform/external/erofs-utils: 7293c06aaf1a792ff4fd94b1baa5a2194406c5a5 (1.8.3 + multithreading)
#   platform/system/core:          a3b721a32242006b59cb12bd62c9133632af3a2d (libcutils canned_fs_config)

OUT_BIN="${1:?usage: build_mkfs_erofs.sh <output-bin>}"
EROFS_COMMIT="7293c06aaf1a792ff4fd94b1baa5a2194406c5a5"
CORE_COMMIT="a3b721a32242006b59cb12bd62c9133632af3a2d"

if [[ -x "$OUT_BIN" ]] && "$OUT_BIN" --help 2>&1 | grep -q -- '--workers'; then
  exit 0
fi

if command -v apt-get >/dev/null 2>&1; then
  missing_pkgs=()
  for pkg in liblz4-dev libselinux1-dev uuid-dev; do
    dpkg -s "$pkg" >/dev/null 2>&1 || missing_pkgs+=("$pkg")
  done
  if (( ${#missing_pkgs[@]} > 0 )); then
    export DEBIAN_FRONTEND=noninteractive
    apt-get update -qq >/dev/null 2>&1 || true
    apt-get install -y -qq "${missing_pkgs[@]}" >/dev/null
  fi
fi

BUILD_TMP=$(mktemp -d "${TMPDIR:-/tmp}/mkfs-erofs-build.XXXXXX")
trap 'rm -rf "$BUILD_TMP"' EXIT

git clone --quiet --filter=blob:none --no-checkout \
  https://android.googlesource.com/platform/external/erofs-utils "$BUILD_TMP/erofs-utils"
git -C "$BUILD_TMP/erofs-utils" checkout --quiet "$EROFS_COMMIT"
sed -i 's/cfg\.c_mt_workers = strtoul(/errno = 0; cfg.c_mt_workers = strtoul(/' "$BUILD_TMP/erofs-utils/mkfs/main.c"

mkdir -p "$BUILD_TMP/shim/private" "$BUILD_TMP/shim/selinux" \
  "$BUILD_TMP/shim/android-base" "$BUILD_TMP/shim/cutils" "$BUILD_TMP/shim/log"

for f in \
  libcutils/canned_fs_config.cpp \
  libcutils/include/private/canned_fs_config.h \
  libcutils/include/private/fs_config.h \
  libcutils/include/private/android_filesystem_config.h
do
  dest="$BUILD_TMP/shim/$(basename "$f")"
  case "$f" in
    *include/private/*) dest="$BUILD_TMP/shim/private/$(basename "$f")" ;;
  esac
  curl -fsSL "https://android.googlesource.com/platform/system/core/+/$CORE_COMMIT/$f?format=TEXT" \
    | base64 -d > "$dest"
done

cat > "$BUILD_TMP/shim/selinux/android.h" << 'EOF'
#pragma once
EOF

: > "$BUILD_TMP/shim/config.h"

cat > "$BUILD_TMP/shim/android-base/strings.h" << 'EOF'
#pragma once
#include <string>
#include <string_view>
#include <vector>
namespace android::base {
inline bool StartsWith(std::string_view s, std::string_view prefix) {
  return s.size() >= prefix.size() && s.substr(0, prefix.size()) == prefix;
}
inline bool ConsumePrefix(std::string_view* s, std::string_view prefix) {
  if (!StartsWith(*s, prefix)) return false;
  s->remove_prefix(prefix.size());
  return true;
}
inline std::vector<std::string> Tokenize(const std::string& s, const std::string& delimiters) {
  std::vector<std::string> result;
  size_t start = s.find_first_not_of(delimiters);
  while (start != std::string::npos) {
    size_t end = s.find_first_of(delimiters, start);
    if (end == std::string::npos) {
      result.push_back(s.substr(start));
      break;
    }
    result.push_back(s.substr(start, end - start));
    start = s.find_first_not_of(delimiters, end);
  }
  return result;
}
}
EOF

cat > "$BUILD_TMP/shim/fs_config_stub.c" << 'EOF'
#include <private/fs_config.h>
void fs_config(const char* path, int dir, const char* target_out_path,
               unsigned* uid, unsigned* gid, unsigned* mode, uint64_t* capabilities) {
  (void)path; (void)dir; (void)target_out_path;
  *uid = 0; *gid = 0; *mode = dir ? 0755 : 0644; *capabilities = 0;
}
EOF

VER=$(sed -n '1p' "$BUILD_TMP/erofs-utils/VERSION" | tr -d '\r\n')
printf '#define PACKAGE_VERSION "%s"\n' "$VER" > "$BUILD_TMP/shim/erofs-utils-version.h"

CFLAGS=(
  -O2 -Wall -Wno-ignored-qualifiers -Wno-pointer-arith -Wno-unused-parameter -Wno-unused-function
  -DHAVE_FALLOCATE -DHAVE_LINUX_TYPES_H -DHAVE_LIBSELINUX -DHAVE_LIBUUID
  -DLZ4_ENABLED -DLZ4HC_ENABLED -DWITH_ANDROID -DHAVE_MEMRCHR -DHAVE_SYS_IOCTL_H
  -DHAVE_LLISTXATTR -DHAVE_LGETXATTR -D_FILE_OFFSET_BITS=64 -DEROFS_MAX_BLOCK_SIZE=16384
  -DHAVE_UTIMENSAT -DHAVE_UNISTD_H -DHAVE_SYSCONF -DEROFS_MT_ENABLED
  -DHAVE_SYS_SYSMACROS_H -DHAVE_PTHREAD_H -DHAVE_SYS_RANDOM_H
  -DHAVE_LINUX_FALLOC_H -DHAVE_LINUX_FS_H -DHAVE_LINUX_XATTR_H
  -DHAVE_PREAD64 -DHAVE_PWRITE64 -DHAVE_LSEEK64 -DHAVE_FSTATFS -DHAVE_SYS_STATFS_H
  -include "$BUILD_TMP/shim/erofs-utils-version.h"
  -I"$BUILD_TMP/erofs-utils/include"
  -I"$BUILD_TMP/shim"
  -I/usr/include/uuid
)

mkdir -p "$BUILD_TMP/obj"
objs=()
for src in "$BUILD_TMP/erofs-utils"/lib/*.c "$BUILD_TMP/erofs-utils"/mkfs/*.c "$BUILD_TMP/shim/fs_config_stub.c"; do
  base=$(basename "$src")
  case "$base" in
    compressor_libdeflate.c|compressor_liblzma.c|compressor_libzstd.c) continue ;;
  esac
  obj="$BUILD_TMP/obj/${base%.c}.o"
  gcc "${CFLAGS[@]}" -c "$src" -o "$obj"
  objs+=("$obj")
done

g++ -O2 -std=c++17 -I"$BUILD_TMP/shim" -c "$BUILD_TMP/shim/canned_fs_config.cpp" -o "$BUILD_TMP/obj/canned_fs_config.o"
objs+=("$BUILD_TMP/obj/canned_fs_config.o")

mkdir -p "$(dirname "$OUT_BIN")"
g++ -O2 "${objs[@]}" -o "$OUT_BIN" -llz4 -lselinux -luuid -lpthread
chmod +x "$OUT_BIN"
