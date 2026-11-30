#!/usr/bin/env python3
"""
Build and mathematically validate an Android sparse super.img via lpmake.

Combines:
  - Base ROM (modified): product, system, system_ext, mi_ext
  - Stock ROM:           vendor, odm, vendor_dlkm, odm_dlkm, system_dlkm

Prevents chunk size overflow by:
  - Converting any sparse input partition to raw & 4096-byte aligning sizes
  - Reserving exact 4 MiB for LP metadata (group_size = super_size - 4 MiB)
  - Verifying total partition size <= group_size before invoking lpmake
  - Generating sparse output directly via `lpmake --sparse`
  - Validating every sparse chunk header, block total, file size, and LP geometry magic
"""

import argparse
import json
import math
import os
import struct
import subprocess
import sys
from pathlib import Path

SPARSE_MAGIC = 0xED26FF3A
LP_GEOMETRY_MAGIC = 0x616C4467
ALIGN_4M = 4 * 1024 * 1024
ALIGN_4K = 4096

BASE_PARTS = ["system", "system_ext", "product", "mi_ext"]
STOCK_PARTS = ["vendor", "odm", "vendor_dlkm", "odm_dlkm", "system_dlkm"]

LAYOUT_PRESETS = {
    "virtual_ab_mediatek": ("mediatek_dynamic_partitions", True, True),
    "virtual_ab_mtk": ("mtk_dynamic_partitions", True, True),
    "virtual_ab_main": ("main", True, True),
    "virtual_ab_qti": ("qti_dynamic_partitions", True, True),
    "virtual_ab_xiaomi": ("xiaomi_dynamic_partitions", True, True),
    "ab_mediatek": ("mediatek_dynamic_partitions", True, False),
    "ab_mtk": ("mtk_dynamic_partitions", True, False),
    "ab_main": ("main", True, False),
    "ab_qti": ("qti_dynamic_partitions", True, False),
    "a_only_mediatek": ("mediatek_dynamic_partitions", False, False),
    "a_only_mtk": ("mtk_dynamic_partitions", False, False),
    "a_only_main": ("main", False, False),
    "a_only_qti": ("qti_dynamic_partitions", False, False),
}


def log(msg):
    print(f"[build_super] {msg}", flush=True)


def is_sparse(path: Path) -> bool:
    with open(path, "rb") as f:
        b = f.read(4)
    return len(b) == 4 and struct.unpack("<I", b)[0] == SPARSE_MAGIC


def ensure_raw_aligned(path: Path) -> int:
    if is_sparse(path):
        raw_tmp = path.with_suffix(".img.raw")
        log(f"  Converting sparse {path.name} -> raw...")
        subprocess.run(["simg2img", str(path), str(raw_tmp)], check=True)
        os.replace(raw_tmp, path)

    sz = path.stat().st_size
    rem = sz % ALIGN_4K
    if rem != 0:
        pad = ALIGN_4K - rem
        with open(path, "ab") as f:
            f.write(b"\x00" * pad)
        sz += pad
        log(f"  Padded {path.name} by {pad} bytes -> {sz} bytes (4K aligned)")
    return sz


def parse_super_size(spec: str, stock_meta: dict, total_parts_bytes: int) -> int:
    s = spec.strip().lower()
    if s in ("", "auto"):
        meta_sz = int(stock_meta.get("super_size") or 0)
        if meta_sz >= 2 * 1024**3:
            aligned = (meta_sz // ALIGN_4M) * ALIGN_4M
            log(f"Auto-detected super size from Stock ROM: {aligned} bytes ({aligned / 1024**3:.2f} GiB)")
            return aligned
        # Fallback auto-fit: total + 128 MiB rounded up to 512 MiB
        step = 512 * 1024 * 1024
        auto_sz = math.ceil((total_parts_bytes + 128 * 1024 * 1024) / step) * step
        log(f"Stock super size unknown; auto-fitted super size: {auto_sz} bytes ({auto_sz / 1024**3:.2f} GiB)")
        return auto_sz

    # Strip trailing 'gb' / 'gib' / 'g'
    cleaned = s.replace("gib", "").replace("gb", "").replace("g", "").strip()
    val = float(cleaned)
    if val >= 1_000_000_000:
        # Exact byte size
        raw_bytes = int(val)
    else:
        # Size in GiB (e.g. 7 -> 7 * 1024^3 = 7516192768, 8.5 -> 9126805504)
        raw_bytes = int(val * 1024 * 1024 * 1024)
    aligned = (raw_bytes // ALIGN_4M) * ALIGN_4M
    log(f"User-selected super size '{spec}' -> {aligned} bytes ({aligned / 1024**3:.2f} GiB)")
    return aligned


def resolve_layout(layout: str, stock_meta: dict):
    if layout != "auto" and layout in LAYOUT_PRESETS:
        return LAYOUT_PRESETS[layout]

    # Auto-detect from stock ROM LP metadata
    if stock_meta:
        gname = stock_meta.get("group_name") or "main"
        is_ab = bool(stock_meta.get("is_ab", True))
        vab = bool(stock_meta.get("virtual_ab", is_ab))
        log(f"Auto-detected layout from Stock ROM ({stock_meta.get('source', 'unknown')}): "
            f"group='{gname}', is_ab={is_ab}, virtual_ab={vab}")
        return gname, is_ab, vab

    log("No Stock ROM LP metadata available; defaulting to Virtual A/B with group 'main'")
    return "main", True, True


def lpmake_supports_virtual_ab() -> bool:
    res = subprocess.run(["lpmake", "--help"], capture_output=True, text=True, check=False)
    combined = (res.stdout or "") + (res.stderr or "")
    return "--virtual-ab" in combined


def validate_sparse_super(super_path: Path, expected_raw_size: int):
    log(f"Validating generated sparse image: {super_path.name}...")
    file_size = super_path.stat().st_size
    with open(super_path, "rb") as f:
        hdr = f.read(28)
        magic, ma, mi, fh, ch, bs, tb, tc, _cs = struct.unpack("<IHHHHIIII", hdr)
        if magic != SPARSE_MAGIC:
            raise RuntimeError("Validation FAILED: not a valid Android sparse image!")

        raw_bytes = tb * bs
        log(f"  Sparse v{ma}.{mi}: block={bs}B, blocks={tb}, chunks={tc}, "
            f"raw={raw_bytes / 1024**3:.2f} GiB, sparse_file={file_size / 1024**3:.2f} GiB")

        f.seek(fh)
        blocks = 0
        bad_chunks = 0
        prefix = bytearray()
        need_prefix = 8192

        for i in range(tc):
            chdr = f.read(ch)
            if len(chdr) < ch:
                raise RuntimeError(f"Validation FAILED: truncated chunk header at chunk {i}")
            ctype, _, cs, ts = struct.unpack("<HHII", chdr[:12])
            expected_ts = {
                0xCAC1: ch + cs * bs,  # RAW
                0xCAC2: ch + 4,        # FILL
                0xCAC3: ch,            # DONT_CARE
                0xCAC4: ch + 4,        # CRC32
            }.get(ctype)
            if expected_ts is None or expected_ts != ts:
                bad_chunks += 1

            payload_len = ts - ch
            if len(prefix) < need_prefix:
                want = min(cs * bs, need_prefix - len(prefix))
                if ctype == 0xCAC1:
                    data = f.read(want)
                    prefix.extend(data)
                    if payload_len > want:
                        f.seek(payload_len - want, 1)
                elif ctype == 0xCAC2:
                    pat = f.read(4)
                    prefix.extend((pat * ((want + 3) // 4))[:want])
                    if payload_len > 4:
                        f.seek(payload_len - 4, 1)
                elif ctype == 0xCAC3:
                    prefix.extend(b"\x00" * want)
                    if payload_len > 0:
                        f.seek(payload_len, 1)
                else:
                    if payload_len > 0:
                        f.seek(payload_len, 1)
            else:
                if payload_len > 0:
                    f.seek(payload_len, 1)

            blocks += cs

        end_pos = f.tell()

    if bad_chunks or blocks != tb or end_pos != file_size:
        raise RuntimeError(
            f"Validation FAILED: bad_chunks={bad_chunks}, blocks={blocks}/{tb}, end={end_pos}/{file_size}"
        )
    if raw_bytes != expected_raw_size:
        raise RuntimeError(f"Validation FAILED: decoded size {raw_bytes} != expected {expected_raw_size}")

    geom_magic = struct.unpack_from("<I", prefix, 4096)[0]
    if geom_magic != LP_GEOMETRY_MAGIC:
        raise RuntimeError(f"Validation FAILED: LP geometry magic mismatch (got 0x{geom_magic:08x})")

    log("  [PASS] Sparse chunk structure OK (zero overflow), LP geometry magic OK!")


def main():
    parser = argparse.ArgumentParser(description="Pack & validate sparse super.img via lpmake")
    parser.add_argument("--base-dir", required=True, help="Directory with base partitions (product, system, system_ext, mi_ext)")
    parser.add_argument("--stock-dir", required=True, help="Directory with stock partitions (vendor, odm, vendor_dlkm, odm_dlkm, system_dlkm)")
    parser.add_argument("--super-size", required=True, help="Super partition size in GB (e.g. 7, 8.5), exact bytes, or 'auto'")
    parser.add_argument("--layout", default="auto", help="Partition layout preset or 'auto'")
    parser.add_argument("--stock-meta", default="", help="Optional lp_inspect JSON file from stock ROM")
    parser.add_argument("--output", required=True, help="Output sparse super.img path")
    args = parser.parse_args()

    base_dir = Path(args.base_dir)
    stock_dir = Path(args.stock_dir)
    out_path = Path(args.output)
    out_path.parent.mkdir(parents=True, exist_ok=True)

    stock_meta = {}
    if args.stock_meta and Path(args.stock_meta).is_file():
        stock_meta = json.loads(Path(args.stock_meta).read_text(encoding="utf-8"))

    # Collect partitions
    parts = []  # list of (name, source_label, path, raw_size)
    missing_required = []

    for p in BASE_PARTS:
        fp = base_dir / f"{p}.img"
        if fp.is_file() and fp.stat().st_size > 0:
            sz = ensure_raw_aligned(fp)
            parts.append((p, "BASE", fp, sz))
        else:
            if p in ("system", "product"):
                missing_required.append(f"base/{p}.img")
            else:
                log(f"  Note: optional base partition {p}.img not present — skipping")

    for p in STOCK_PARTS:
        fp = stock_dir / f"{p}.img"
        if fp.is_file() and fp.stat().st_size > 0:
            sz = ensure_raw_aligned(fp)
            parts.append((p, "STOCK", fp, sz))
        else:
            if p == "vendor":
                missing_required.append(f"stock/{p}.img")
            else:
                log(f"  Note: optional stock partition {p}.img not present — skipping")

    if missing_required:
        sys.exit(f"ERROR: Missing required partition image(s): {', '.join(missing_required)}")

    total_bytes = sum(sz for _, _, _, sz in parts)
    log("=== Partition Size Breakdown ===")
    for name, src, _, sz in parts:
        log(f"  {name:<14} [{src:<5}] : {sz / 1024**2:8.2f} MiB ({sz} bytes)")
    log(f"  {'TOTAL':<22} : {total_bytes / 1024**2:8.2f} MiB ({total_bytes / 1024**3:.3f} GiB)")

    super_size = parse_super_size(args.super_size, stock_meta, total_bytes)
    group_size = super_size - ALIGN_4M  # 4 MiB reserved for LP metadata
    if group_size <= 0:
        sys.exit(f"ERROR: Invalid super_size ({super_size} bytes)")

    if total_bytes > group_size:
        min_gib = math.ceil(((total_bytes + ALIGN_4M) / 1024**3) * 2) / 2
        sys.exit(
            f"ERROR: Total partitions ({total_bytes / 1024**3:.3f} GiB = {total_bytes} B) "
            f"exceed usable super group size ({group_size / 1024**3:.3f} GiB = {group_size} B) "
            f"for super_size={args.super_size}!\n"
            f"Please re-run with super_size_gb >= {min_gib:.1f} (or 'auto')."
        )

    free_mib = (group_size - total_bytes) / 1024**2
    log(f"Super headroom: {free_mib:.2f} MiB free inside {super_size / 1024**3:.2f} GiB super partition")

    group_name, is_ab, virtual_ab = resolve_layout(args.layout, stock_meta)

    cmd = [
        "lpmake",
        "--metadata-size", "65536",
        "--super-name", "super",
        "--device", f"super:{super_size}",
    ]

    if is_ab:
        cmd += ["--metadata-slots", "3"]
        if virtual_ab and lpmake_supports_virtual_ab():
            cmd += ["--virtual-ab"]
        cmd += [
            "--group", f"{group_name}_a:{group_size}",
            "--group", f"{group_name}_b:{group_size}",
        ]
        for name, _, fp, sz in parts:
            cmd += [
                "--partition", f"{name}_a:readonly:{sz}:{group_name}_a",
                "--image", f"{name}_a={fp}",
                "--partition", f"{name}_b:readonly:0:{group_name}_b",
            ]
    else:
        cmd += [
            "--metadata-slots", "2",
            "--group", f"{group_name}:{group_size}",
        ]
        for name, _, fp, sz in parts:
            cmd += [
                "--partition", f"{name}:readonly:{sz}:{group_name}",
                "--image", f"{name}={fp}",
            ]

    cmd += ["--sparse", "--output", str(out_path)]

    log("Running lpmake...")
    log("  " + " ".join(cmd))
    subprocess.run(cmd, check=True)

    validate_sparse_super(out_path, super_size)
    log(f"Successfully built & verified: {out_path} ({out_path.stat().st_size / 1024**3:.2f} GiB sparse)")


if __name__ == "__main__":
    main()
