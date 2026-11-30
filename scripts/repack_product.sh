#!/usr/bin/env bash
# Unpack Base & Stock product.img (EROFS or EXT4), run patch_product.py,
# and repack Base product.img at maximum multi-core speed preserving SELinux & permissions.

set -euo pipefail

BASE_IMG="${1:?Missing base product.img}"
STOCK_IMG="${2:?Missing stock product.img}"
WORK_DIR="${3:?Missing work dir}"
CODENAME="${4:?Missing device codename}"
DOLBY="${5:?Missing dolby (true/false)}"
BATTERY="${6:?Missing battery capacity}"
FPS_LIST="${7:?Missing fps list}"
AOD="${8:?Missing aod (true/false)}"
DENSITY="${9:?Missing lcd density}"

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
NPROC=$(nproc)

PWORK="$WORK_DIR/product_patch"
rm -rf "$PWORK"
mkdir -p "$PWORK"

MOUNTS=()
cleanup() {
  for m in "${MOUNTS[@]}"; do
    if mountpoint -q "$m" 2>/dev/null; then
      sudo umount "$m" || sudo umount -l "$m" || true
    fi
  done
}
trap cleanup EXIT

detect_fs() {
  python3 -c '
import struct, sys
with open(sys.argv[1], "rb") as f:
    f.seek(1024)
    erofs_m = struct.unpack("<I", f.read(4))[0]
    f.seek(1080)
    ext4_m = struct.unpack("<H", f.read(2))[0]
if erofs_m == 0xE0F5E1E2:
    print("erofs")
elif ext4_m == 0xEF53:
    print("ext4")
else:
    print("unknown")
' "$1"
}

BASE_FS=$(detect_fs "$BASE_IMG")
STOCK_FS=$(detect_fs "$STOCK_IMG")
echo ">>> Detected filesystems: base product.img = ${BASE_FS}, stock product.img = ${STOCK_FS}"

# 1. Extract / mount Stock product.img (read-only)
STOCK_PROD_ROOT=""
STOCK_FS_CFG=""
STOCK_FC=""

if [ "$STOCK_FS" = "erofs" ]; then
  echo ">>> Extracting stock product.img (EROFS, ${NPROC} threads)..."
  mkdir -p "$PWORK/stock_out"
  extract.erofs -i "$STOCK_IMG" -x -s -T"$NPROC" -o "$PWORK/stock_out"
  STOCK_PROD_ROOT="$PWORK/stock_out/product"
  [ -d "$STOCK_PROD_ROOT" ] || STOCK_PROD_ROOT=$(find "$PWORK/stock_out" -maxdepth 1 -mindepth 1 -type d ! -name config | head -n1)
  STOCK_FS_CFG=$(find "$PWORK/stock_out/config" -name "*_fs_config" 2>/dev/null | head -n1 || true)
  STOCK_FC=$(find "$PWORK/stock_out/config" -name "*_file_contexts" 2>/dev/null | head -n1 || true)
elif [ "$STOCK_FS" = "ext4" ]; then
  echo ">>> Mounting stock product.img (EXT4 read-only)..."
  mkdir -p "$PWORK/stock_mnt"
  sudo mount -t ext4 -o ro,loop "$STOCK_IMG" "$PWORK/stock_mnt"
  MOUNTS+=("$PWORK/stock_mnt")
  STOCK_PROD_ROOT="$PWORK/stock_mnt"
else
  echo ">>> Unknown stock product FS; trying read-only mount..."
  mkdir -p "$PWORK/stock_mnt"
  sudo mount -o ro,loop "$STOCK_IMG" "$PWORK/stock_mnt"
  MOUNTS+=("$PWORK/stock_mnt")
  STOCK_PROD_ROOT="$PWORK/stock_mnt"
fi

# 2. Unpack, patch & repack Base product.img
if [ "$BASE_FS" = "erofs" ]; then
  echo ">>> Extracting base product.img (EROFS, ${NPROC} threads)..."
  mkdir -p "$PWORK/base_out"
  extract.erofs -i "$BASE_IMG" -x -s -T"$NPROC" -o "$PWORK/base_out"

  BASE_PROD_ROOT="$PWORK/base_out/product"
  [ -d "$BASE_PROD_ROOT" ] || BASE_PROD_ROOT=$(find "$PWORK/base_out" -maxdepth 1 -mindepth 1 -type d ! -name config | head -n1)
  BASE_FS_CFG=$(find "$PWORK/base_out/config" -name "*_fs_config" | head -n1)
  BASE_FC=$(find "$PWORK/base_out/config" -name "*_file_contexts" | head -n1)
  BASE_OPTS=$(find "$PWORK/base_out/config" \( -name "*_mkfs_options" -o -name "*_fs_options" \) 2>/dev/null | head -n1 || true)

  EXTRA_ARGS=(--fs-config "$BASE_FS_CFG" --file-contexts "$BASE_FC")
  [ -n "$STOCK_FS_CFG" ] && EXTRA_ARGS+=(--stock-fs-config "$STOCK_FS_CFG")
  [ -n "$STOCK_FC" ] && EXTRA_ARGS+=(--stock-file-contexts "$STOCK_FC")

  python3 "$SCRIPT_DIR/patch_product.py" \
    --base-product "$BASE_PROD_ROOT" \
    --stock-product "$STOCK_PROD_ROOT" \
    --codename "$CODENAME" \
    --dolby "$DOLBY" \
    --battery "$BATTERY" \
    --fps-list "$FPS_LIST" \
    --aod "$AOD" \
    --density "$DENSITY" \
    "${EXTRA_ARGS[@]}"

  # Match original EROFS mkfs options (UUID, pcluster, mount-point prefix)
  EXTRA_MKFS=()
  if [ -n "$BASE_OPTS" ] && [ -f "$BASE_OPTS" ]; then
    echo ">>> Original EROFS options:"
    cat "$BASE_OPTS"
    ORIG_UUID=$(grep -oE '[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}' "$BASE_OPTS" | head -n1 || true)
    [ -n "$ORIG_UUID" ] && EXTRA_MKFS+=(-U "$ORIG_UUID")
    grep -q -- '-C 16384' "$BASE_OPTS" && EXTRA_MKFS+=(-C 16384)
    grep -q -- '--xattr-inode-digest' "$BASE_OPTS" && EXTRA_MKFS+=(--xattr-inode-digest)
  fi

  # Only pass --mount-point=/product if file_contexts uses /product/ paths
  if grep -qE '^/product/' "$BASE_FC"; then
    EXTRA_MKFS+=(--mount-point=/product)
  fi

  if mkfs.erofs --help 2>&1 | grep -q -- '--workers'; then
    EXTRA_MKFS+=("--workers=$NPROC")
  fi

  NEW_IMG="$PWORK/product_repacked.img"
  echo ">>> Repacking modified product.img (EROFS lz4hc,9, ${NPROC} cores)..."
  mkfs.erofs \
    -zlz4hc,9 \
    -T 1230768000 \
    "${EXTRA_MKFS[@]}" \
    --fs-config-file="$BASE_FS_CFG" \
    --file-contexts="$BASE_FC" \
    "$NEW_IMG" \
    "$BASE_PROD_ROOT"

  NEW_FS=$(detect_fs "$NEW_IMG")
  if [ "$NEW_FS" != "erofs" ]; then
    echo "::error::Repacked product.img is not a valid EROFS image!"
    exit 1
  fi

  OLD_SZ=$(numfmt --to=iec-i --suffix=B "$(stat -c%s "$BASE_IMG")")
  NEW_SZ=$(numfmt --to=iec-i --suffix=B "$(stat -c%s "$NEW_IMG")")
  mv -f "$NEW_IMG" "$BASE_IMG"
  echo ">>> Repacked EROFS product.img successfully: $OLD_SZ -> $NEW_SZ"

elif [ "$BASE_FS" = "ext4" ]; then
  echo ">>> Preparing base product.img (EXT4 rw loop mount)..."
  e2fsck -E unshare_blocks -y "$BASE_IMG" || true
  truncate -s +1G "$BASE_IMG"
  e2fsck -fy "$BASE_IMG" || true
  resize2fs "$BASE_IMG"

  mkdir -p "$PWORK/base_mnt"
  sudo mount -t ext4 -o rw,loop "$BASE_IMG" "$PWORK/base_mnt"
  MOUNTS+=("$PWORK/base_mnt")

  sudo python3 "$SCRIPT_DIR/patch_product.py" \
    --base-product "$PWORK/base_mnt" \
    --stock-product "$STOCK_PROD_ROOT" \
    --codename "$CODENAME" \
    --dolby "$DOLBY" \
    --battery "$BATTERY" \
    --fps-list "$FPS_LIST" \
    --aod "$AOD" \
    --density "$DENSITY" \
    --set-xattrs

  sync
  sudo umount "$PWORK/base_mnt"
  MOUNTS=("${MOUNTS[@]/$PWORK\/base_mnt}")

  echo ">>> Shrinking modified EXT4 product.img..."
  e2fsck -fy "$BASE_IMG" || true
  resize2fs -M "$BASE_IMG"
  e2fsck -fy "$BASE_IMG" || true
  NEW_SZ=$(numfmt --to=iec-i --suffix=B "$(stat -c%s "$BASE_IMG")")
  echo ">>> Repacked EXT4 product.img successfully: $NEW_SZ"
else
  echo "::error::Unsupported base product.img filesystem: $BASE_FS"
  exit 1
fi

# Clean unmount before removing temporary working tree
cleanup
MOUNTS=()
rm -rf "$PWORK"
