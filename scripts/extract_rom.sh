#!/usr/bin/env bash
# Universal ultra-fast ROM partition extractor
# Supports: ZIP (payload.bin / super.img / direct imgs / brotli), TGZ/TAR.GZ (pigz),
# TAR.ZST, TAR.XZ, 7Z, direct super.img (.zst/.gz/.xz/.lz4/raw/sparse), direct payload.bin.
#
# Usage:
#   extract_rom.sh <archive_or_img> <out_imgs_dir> <comma_separated_partitions> [lp_meta_json_out]

set -euo pipefail

SRC_PATH="${1:?Usage: extract_rom.sh <archive_or_img> <out_imgs_dir> <partitions_csv> [lp_meta_out]}"
OUT_DIR="${2:?Usage: extract_rom.sh <archive_or_img> <out_imgs_dir> <partitions_csv> [lp_meta_out]}"
PARTS_CSV="${3:?Usage: extract_rom.sh <archive_or_img> <out_imgs_dir> <partitions_csv> [lp_meta_out]}"
META_OUT="${4:-}"

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
TMP_DIR="${OUT_DIR}/.extract_tmp"
rm -rf "$TMP_DIR"
mkdir -p "$OUT_DIR" "$TMP_DIR"

NPROC=$(nproc)
IFS=',' read -r -a WANTED_PARTS <<< "$PARTS_CSV"

is_sparse() {
  python3 -c '
import struct, sys
with open(sys.argv[1], "rb") as f:
    b = f.read(4)
sys.exit(0 if len(b) == 4 and struct.unpack("<I", b)[0] == 0xED26FF3A else 1)
' "$1"
}

decompress_if_needed() {
  local f="$1"
  local lower="${f,,}"
  if [[ "$lower" == *.zst ]]; then
    local out="${f%.*}"
    echo ">>> Decompressing zstd (all cores): $(basename "$f")"
    zstd -d -T0 --rm -f "$f" -o "$out"
    echo "$out"
  elif [[ "$lower" == *.gz ]]; then
    local out="${f%.*}"
    echo ">>> Decompressing gzip (pigz): $(basename "$f")"
    pigz -d -f "$f"
    echo "$out"
  elif [[ "$lower" == *.xz ]]; then
    local out="${f%.*}"
    echo ">>> Decompressing xz (multi-thread): $(basename "$f")"
    xz -d -T0 -f "$f"
    echo "$out"
  elif [[ "$lower" == *.lz4 ]]; then
    local out="${f%.*}"
    echo ">>> Decompressing lz4: $(basename "$f")"
    lz4 -d --rm -f "$f" "$out"
    echo "$out"
  else
    echo "$f"
  fi
}

collect_partition_imgs() {
  local search_dir="$1"
  local found_any=0

  for part in "${WANTED_PARTS[@]}"; do
    # Prefer exact <part>.img or <part>_a.img (non-zero size)
    local cand=""
    for pattern in "${part}.img" "${part}_a.img" "${part}_b.img"; do
      cand=$(find "$search_dir" -type f -iname "$pattern" -size +0c | head -n1 || true)
      [ -n "$cand" ] && break
    done
    if [ -n "$cand" ]; then
      local dest="$OUT_DIR/${part}.img"
      mv -f "$cand" "$dest"
      if is_sparse "$dest"; then
        echo ">>> Converting sparse ${part}.img -> raw..."
        simg2img "$dest" "${dest}.raw"
        mv -f "${dest}.raw" "$dest"
      fi
      local sz
      sz=$(numfmt --to=iec-i --suffix=B "$(stat -c%s "$dest")")
      echo "  [OK] ${part}.img ($sz)"
      found_any=1
    else
      echo "  [--] ${part}.img (not present)"
    fi
  done

  return $(( found_any == 1 ? 0 : 1 ))
}

unpack_super_file() {
  local super_file="$1"
  super_file=$(decompress_if_needed "$super_file")

  echo ">>> Inspecting super container: $(basename "$super_file") ($(numfmt --to=iec-i --suffix=B "$(stat -c%s "$super_file")"))"
  if [ -n "$META_OUT" ]; then
    python3 "$SCRIPT_DIR/lp_inspect.py" "$super_file" -o "$META_OUT" || echo "::warning::lp_inspect failed on $super_file"
  fi

  local raw_super="$super_file"
  if is_sparse "$super_file"; then
    echo ">>> super.img is sparse -> converting to raw via simg2img..."
    raw_super="$TMP_DIR/super_raw.img"
    simg2img "$super_file" "$raw_super"
    # Free sparse copy immediately if it's inside TMP_DIR
    [[ "$super_file" == "$TMP_DIR"* ]] && rm -f "$super_file"
  fi

  local lp_out="$TMP_DIR/lp_unpacked"
  mkdir -p "$lp_out"
  echo ">>> Running lpunpack on super..."
  lpunpack "$raw_super" "$lp_out"
  # Free raw super immediately if inside TMP_DIR
  [[ "$raw_super" == "$TMP_DIR"* ]] && rm -f "$raw_super"

  echo ">>> Logical partitions unpacked:"
  ls -lh "$lp_out"
  collect_partition_imgs "$lp_out"
}

unpack_payload_file() {
  local payload_file="$1"
  echo ">>> Inspecting payload.bin: $(basename "$payload_file")"
  local inspect_json="$TMP_DIR/payload_inspect.json"
  python3 "$SCRIPT_DIR/lp_inspect.py" "$payload_file" -o "$inspect_json" || {
    echo "::warning::lp_inspect failed on $payload_file"
    inspect_json=""
  }
  if [ -n "$META_OUT" ] && [ -n "$inspect_json" ] && [ -f "$inspect_json" ]; then
    cp -f "$inspect_json" "$META_OUT"
  fi

  # Filter requested partitions to ONLY those actually present in payload.bin
  # (payload-dumper-go v2 aborts the whole extraction if any -p name is missing!)
  local filtered_csv="$PARTS_CSV"
  if [ -n "$inspect_json" ] && [ -f "$inspect_json" ]; then
    filtered_csv=$(python3 -c '
import json, sys
wanted = [p.strip() for p in sys.argv[1].split(",") if p.strip()]
avail = set(json.load(open(sys.argv[2])).get("partitions", []))
present = [p for p in wanted if p in avail]
missing = [p for p in wanted if p not in avail]
if missing:
    print(f">>> Skipping optional partitions not in payload.bin: {missing}", file=sys.stderr)
print(",".join(present))
' "$PARTS_CSV" "$inspect_json")
  fi

  if [ -z "$filtered_csv" ]; then
    echo "::error::None of the requested partitions ($PARTS_CSV) exist in payload.bin!"
    exit 1
  fi

  local pd_out="$TMP_DIR/payload_out"
  mkdir -p "$pd_out"
  echo ">>> Extracting [${filtered_csv}] via payload-dumper-go (${NPROC} threads)..."
  payload-dumper-go -c "$NPROC" -p "$filtered_csv" -o "$pd_out" "$payload_file"
  [[ "$payload_file" == "$TMP_DIR"* ]] && rm -f "$payload_file"

  ls -lh "$pd_out" || true
  collect_partition_imgs "$pd_out"
}

echo "============================================================"
echo "Extracting ROM: $(basename "$SRC_PATH")"
echo "Wanted partitions: $PARTS_CSV"
echo "============================================================"

LOWER_SRC="${SRC_PATH,,}"
MAGIC_HEX=$(xxd -p -l 4 "$SRC_PATH" 2>/dev/null || echo "")

# Case 1: Direct payload.bin (magic 'CrAU' = 43724155)
if [ "$MAGIC_HEX" = "43724155" ]; then
  unpack_payload_file "$SRC_PATH"
  rm -rf "$TMP_DIR"
  exit 0
fi

# Case 2: Direct super.img (detected by filename OR sparse magic 3aff26ed OR raw LP geometry magic at 4096)
LP_MAGIC_4K=$(xxd -p -s 4096 -l 4 "$SRC_PATH" 2>/dev/null || echo "")
if [ "$MAGIC_HEX" = "3aff26ed" ] || [ "$LP_MAGIC_4K" = "67446c61" ] || \
   { [[ "$LOWER_SRC" == *super*.img* ]] && [[ "$LOWER_SRC" != *.zip ]] && [[ "$LOWER_SRC" != *.tgz ]] && [[ "$LOWER_SRC" != *.tar* ]]; }; then
  cp_or_use="$SRC_PATH"
  if [[ "$LOWER_SRC" == *.zst || "$LOWER_SRC" == *.gz || "$LOWER_SRC" == *.xz || "$LOWER_SRC" == *.lz4 ]]; then
    mv "$SRC_PATH" "$TMP_DIR/"
    cp_or_use="$TMP_DIR/$(basename "$SRC_PATH")"
  fi
  unpack_super_file "$cp_or_use"
  rm -rf "$TMP_DIR"
  exit 0
fi

# Case 3: ZIP archive (fast selective extraction!)
if [ "$MAGIC_HEX" = "504b0304" ] || [[ "$LOWER_SRC" == *.zip ]]; then
  echo ">>> Inspecting ZIP contents for fast targeted extraction..."
  ZIP_LIST=$(unzip -Z1 "$SRC_PATH" 2>/dev/null || 7z l -ba -slt "$SRC_PATH" | awk -F' = ' '/^Path = /{print $2}')

  # 3a: payload.bin inside ZIP
  PAYLOAD_ENTRY=$(echo "$ZIP_LIST" | grep -iE '(^|/)payload\.bin$' | head -n1 || true)
  if [ -n "$PAYLOAD_ENTRY" ]; then
    echo ">>> Found payload.bin inside ZIP: $PAYLOAD_ENTRY (selective extract!)"
    unzip -q -o -j "$SRC_PATH" "$PAYLOAD_ENTRY" -d "$TMP_DIR"
    unpack_payload_file "$TMP_DIR/payload.bin"
    rm -rf "$TMP_DIR"
    exit 0
  fi

  # 3b: super.img (or compressed super.img.*) inside ZIP
  SUPER_ENTRY=$(echo "$ZIP_LIST" | grep -iE '(^|/)(super|greeshan)[^/]*\.img(\.(zst|gz|xz|lz4))?$' | head -n1 || true)
  if [ -n "$SUPER_ENTRY" ]; then
    echo ">>> Found super image inside ZIP: $SUPER_ENTRY (selective extract!)"
    unzip -q -o -j "$SRC_PATH" "$SUPER_ENTRY" -d "$TMP_DIR"
    SUPER_LOCAL="$TMP_DIR/$(basename "$SUPER_ENTRY")"
    unpack_super_file "$SUPER_LOCAL"
    rm -rf "$TMP_DIR"
    exit 0
  fi

  # 3c: Split super.img.001 / super.img_01 or full extraction fallback
  echo ">>> No top-level payload.bin or single super.img matched; extracting full ZIP..."
  unzip -q -o "$SRC_PATH" -d "$TMP_DIR/arc" || 7z x -y -mmt=on -o"$TMP_DIR/arc" "$SRC_PATH" >/dev/null

# Case 4: TGZ / TAR.GZ (Xiaomi Fastboot ROM) -> parallel pigz!
elif [[ "$LOWER_SRC" == *.tgz || "$LOWER_SRC" == *.tar.gz ]] || [ "$MAGIC_HEX" = "1f8b0800" ]; then
  echo ">>> Extracting tar.gz/tgz with parallel pigz (${NPROC} cores)..."
  mkdir -p "$TMP_DIR/arc"
  tar --use-compress-program="pigz -p $NPROC" -xf "$SRC_PATH" -C "$TMP_DIR/arc"

# Case 5: TAR.ZST
elif [[ "$LOWER_SRC" == *.tar.zst ]]; then
  echo ">>> Extracting tar.zst (all cores)..."
  mkdir -p "$TMP_DIR/arc"
  tar --use-compress-program="zstd -d -T0" -xf "$SRC_PATH" -C "$TMP_DIR/arc"

# Case 6: TAR.XZ / TAR
elif [[ "$LOWER_SRC" == *.tar.xz || "$LOWER_SRC" == *.tar ]]; then
  echo ">>> Extracting tar archive..."
  mkdir -p "$TMP_DIR/arc"
  tar -xf "$SRC_PATH" -C "$TMP_DIR/arc"

# Case 7: 7z / RAR / anything else
else
  echo ">>> Extracting archive with 7z (multi-threaded)..."
  mkdir -p "$TMP_DIR/arc"
  7z x -y -mmt=on -o"$TMP_DIR/arc" "$SRC_PATH" >/dev/null
fi

# Search recursively inside extracted archive directory!
ARC="$TMP_DIR/arc"

# Check for nested payload.bin
FOUND_PAYLOAD=$(find "$ARC" -type f -iname "payload.bin" | head -n1 || true)
if [ -n "$FOUND_PAYLOAD" ]; then
  unpack_payload_file "$FOUND_PAYLOAD"
  rm -rf "$TMP_DIR"
  exit 0
fi

# Check for split super.img.* (e.g. super.img.001, super.img.002)
SPLIT_FIRST=$(find "$ARC" -type f -iname "super.img.001" | head -n1 || true)
if [ -n "$SPLIT_FIRST" ]; then
  echo ">>> Merging split super.img.* parts..."
  SPLIT_DIR=$(dirname "$SPLIT_FIRST")
  cat "$SPLIT_DIR"/super.img.* > "$TMP_DIR/super.img"
  rm -f "$SPLIT_DIR"/super.img.*
  unpack_super_file "$TMP_DIR/super.img"
  rm -rf "$TMP_DIR"
  exit 0
fi

# Check for super.img (anywhere in nested folders like ROM/images/super.img)
FOUND_SUPER=$(find "$ARC" -type f \( -iname "super.img" -o -iname "super*.img" -o -iname "super*.img.zst" -o -iname "super*.img.gz" -o -iname "super*.img.xz" -o -iname "super*.img.lz4" -o -iname "greeshan.img" \) -size +100M | head -n1 || true)
if [ -n "$FOUND_SUPER" ]; then
  unpack_super_file "$FOUND_SUPER"
  rm -rf "$TMP_DIR"
  exit 0
fi

# Check for direct partition .img files (e.g. product.img, system.img already unpacked in images/)
echo ">>> No payload.bin or super.img found; checking for direct partition .img files..."
if collect_partition_imgs "$ARC"; then
  rm -rf "$TMP_DIR"
  exit 0
fi

# Check for brotli/sdat2img (.new.dat.br) as last resort
if find "$ARC" -type f -name "*.new.dat.br" | grep -q .; then
  echo ">>> Detected brotli sparse dat images (*.new.dat.br) — decompressing..."
  for part in "${WANTED_PARTS[@]}"; do
    BR_FILE=$(find "$ARC" -type f -name "${part}.new.dat.br" | head -n1 || true)
    TR_FILE=$(find "$ARC" -type f -name "${part}.transfer.list" | head -n1 || true)
    if [ -n "$BR_FILE" ] && [ -n "$TR_FILE" ]; then
      brotli -d -f "$BR_FILE" -o "$TMP_DIR/${part}.new.dat"
      python3 -c '
import sys
# Minimal sdat2img converter
transfer_list, new_dat, out_img = sys.argv[1:4]
with open(transfer_list) as f:
    lines = [l.strip() for l in f if l.strip()]
cmds = []
max_blk = 0
for line in lines[4:]:
    parts = line.split(" ")
    if parts[0] == "new":
        nums = [int(x) for x in parts[1].split(",")[1:]]
        ranges = [(nums[i], nums[i+1]) for i in range(0, len(nums), 2)]
        for s, e in ranges:
            if e > max_blk: max_blk = e
        cmds.append(ranges)
with open(out_img, "wb") as out, open(new_dat, "rb") as nd:
    out.truncate(max_blk * 4096)
    for ranges in cmds:
        for s, e in ranges:
            out.seek(s * 4096)
            rem = (e - s) * 4096
            while rem > 0:
                chunk = nd.read(min(rem, 4 * 1024 * 1024))
                if not chunk: break
                out.write(chunk)
                rem -= len(chunk)
' "$TR_FILE" "$TMP_DIR/${part}.new.dat" "$OUT_DIR/${part}.img"
      rm -f "$TMP_DIR/${part}.new.dat"
      echo "  [OK] ${part}.img (from .new.dat.br)"
    fi
  done
  rm -rf "$TMP_DIR"
  exit 0
fi

echo "::error::Could not find payload.bin, super.img, or partition .img files inside $SRC_PATH!"
find "$ARC" -maxdepth 4 -ls | head -n 60
rm -rf "$TMP_DIR"
exit 1
