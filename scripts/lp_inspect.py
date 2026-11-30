#!/usr/bin/env python3
"""
Inspect Android dynamic partition layout from either:
  1. A raw or sparse super.img (LP metadata geometry + header + groups + block devices)
  2. An Android OTA payload.bin (DeltaArchiveManifest -> dynamic_partition_metadata)

Outputs a clean JSON summary with:
  - source: "super" | "payload"
  - super_size: int (bytes, if known, else 0)
  - group_name: str (base group name without _a/_b suffix, e.g. "main", "qti_dynamic_partitions")
  - group_max_size: int (bytes, if known, else 0)
  - is_ab: bool
  - virtual_ab: bool
  - partitions: list[str]
"""

import argparse
import json
import os
import struct
import sys

LP_METADATA_GEOMETRY_MAGIC = 0x616C4467
LP_METADATA_HEADER_MAGIC = 0x414C5030
LP_HEADER_FLAG_VIRTUAL_AB_DEVICE = 0x1
SPARSE_MAGIC = 0xED26FF3A
PAYLOAD_MAGIC = b"CrAU"


def _read_varint(buf, pos):
    val = 0
    shift = 0
    while pos < len(buf):
        b = buf[pos]
        pos += 1
        val |= (b & 0x7F) << shift
        if not (b & 0x80):
            return val, pos
        shift += 7
    raise ValueError("Truncated varint")


def _iter_proto_fields(buf):
    pos = 0
    n = len(buf)
    while pos < n:
        tag, pos = _read_varint(buf, pos)
        field_num = tag >> 3
        wire_type = tag & 0x7
        if wire_type == 0:
            val, pos = _read_varint(buf, pos)
            yield field_num, wire_type, val
        elif wire_type == 1:
            yield field_num, wire_type, buf[pos : pos + 8]
            pos += 8
        elif wire_type == 2:
            length, pos = _read_varint(buf, pos)
            yield field_num, wire_type, buf[pos : pos + length]
            pos += length
        elif wire_type == 5:
            yield field_num, wire_type, buf[pos : pos + 4]
            pos += 4
        else:
            break


def inspect_payload(path):
    with open(path, "rb") as f:
        magic = f.read(4)
        if magic != PAYLOAD_MAGIC:
            raise ValueError("Not a valid Android payload.bin (missing CrAU magic)")
        version, manifest_size = struct.unpack(">QQ", f.read(16))
        if version != 2:
            raise ValueError(f"Unsupported payload version: {version}")
        _sig_size = struct.unpack(">I", f.read(4))[0]
        manifest = f.read(manifest_size)

    groups = []
    snapshot_enabled = False
    vabc_enabled = False
    partitions = []

    for fnum, wtype, val in _iter_proto_fields(manifest):
        # Field 13: repeated PartitionUpdate partitions (name is field 1)
        if fnum == 13 and wtype == 2:
            for pf, pw, pv in _iter_proto_fields(val):
                if pf == 1 and pw == 2:
                    partitions.append(pv.decode("utf-8", errors="replace"))
                    break
        # Field 15: DynamicPartitionMetadata dynamic_partition_metadata
        elif fnum == 15 and wtype == 2:
            for df, dw, dv in _iter_proto_fields(val):
                if df == 1 and dw == 2:
                    gname = ""
                    gsize = 0
                    gparts = []
                    for gf, gw, gv in _iter_proto_fields(dv):
                        if gf == 1 and gw == 2:
                            gname = gv.decode("utf-8", errors="replace")
                        elif gf == 2 and gw == 0:
                            gsize = gv
                        elif gf == 3 and gw == 2:
                            gparts.append(gv.decode("utf-8", errors="replace"))
                    groups.append({"name": gname, "size": gsize, "partitions": gparts})
                elif df == 2 and dw == 0:
                    snapshot_enabled = bool(dv)
                elif df == 3 and dw == 0:
                    vabc_enabled = bool(dv)

    # Pick the primary group (usually the largest non-default group)
    best_group = None
    for g in groups:
        if g["name"] and g["name"] != "default":
            if best_group is None or g["size"] > best_group["size"]:
                best_group = g

    base_group = best_group["name"] if best_group else "main"
    for suf in ("_a", "_b"):
        if base_group.endswith(suf):
            base_group = base_group[: -len(suf)]
    group_max_size = best_group["size"] if best_group else 0

    # In Virtual A/B payloads, super_size is typically group_max_size + 4 MiB
    # (for non-VAB A/B it can be 2*group + 4MiB, so we report group_max_size clearly)
    virtual_ab = snapshot_enabled or vabc_enabled
    super_size = (group_max_size + 4194304) if (group_max_size > 0 and virtual_ab) else 0

    # Modern payload.bin devices with Xiaomi HyperOS are A/B (and VAB if snapshot/vabc enabled)
    is_ab = True if (virtual_ab or any(g["name"].endswith("_a") for g in groups)) else True

    return {
        "source": "payload",
        "super_size": super_size,
        "group_name": base_group,
        "group_max_size": group_max_size,
        "is_ab": is_ab,
        "virtual_ab": virtual_ab,
        "partitions": partitions,
        "all_groups": groups,
    }


def _read_sparse_prefix(path, need_bytes=131072):
    """Read the first `need_bytes` of logical raw data from a sparse image without decoding the whole file."""
    out = bytearray()
    with open(path, "rb") as f:
        hdr = f.read(28)
        magic, _ma, _mi, fh, ch, bs, _tb, tc, _cs = struct.unpack("<IHHHHIIII", hdr)
        if magic != SPARSE_MAGIC:
            raise ValueError("Not a sparse image")
        f.seek(fh)
        for _ in range(tc):
            if len(out) >= need_bytes:
                break
            chdr = f.read(ch)
            ctype, _, cs, ts = struct.unpack("<HHII", chdr[:12])
            data_bytes = cs * bs
            take = min(data_bytes, need_bytes - len(out))
            if ctype == 0xCAC1:  # RAW
                out.extend(f.read(take))
                rem = (ts - ch) - take
                if rem > 0:
                    f.seek(rem, 1)
            elif ctype == 0xCAC2:  # FILL
                pat = f.read(4)
                reps = (take + 3) // 4
                out.extend((pat * reps)[:take])
                rem = (ts - ch) - 4
                if rem > 0:
                    f.seek(rem, 1)
            elif ctype == 0xCAC3:  # DONT_CARE
                out.extend(b"\x00" * take)
                rem = ts - ch
                if rem > 0:
                    f.seek(rem, 1)
            else:
                f.seek(ts - ch, 1)
    return bytes(out)


def inspect_super(path):
    with open(path, "rb") as f:
        magic = struct.unpack("<I", f.read(4))[0]

    if magic == SPARSE_MAGIC:
        buf = _read_sparse_prefix(path, 262144)
    else:
        with open(path, "rb") as f:
            buf = f.read(262144)

    # Locate LpMetadataGeometry at offset 4096 (or 0 for retrofit)
    geom_off = None
    for cand in (4096, 0):
        if len(buf) >= cand + 52 and struct.unpack_from("<I", buf, cand)[0] == LP_METADATA_GEOMETRY_MAGIC:
            geom_off = cand
            break
    if geom_off is None:
        raise ValueError("LP metadata geometry magic (0x616C4467) not found in super image")

    # LpMetadataGeometry: magic(4), struct_size(4), checksum(32), metadata_max_size(4), metadata_slot_count(4), logical_block_size(4)
    _, _, _, meta_max_size, slot_count, _lblock = struct.unpack_from("<II32sIII", buf, geom_off)

    # Primary metadata starts after 2 geometry copies (offset 4096 + 4096 = 8192)
    meta_off = geom_off + 8192
    if len(buf) < meta_off + 128 or struct.unpack_from("<I", buf, meta_off)[0] != LP_METADATA_HEADER_MAGIC:
        # Try offset 4096 if geom_off == 0
        meta_off = 4096
        if struct.unpack_from("<I", buf, meta_off)[0] != LP_METADATA_HEADER_MAGIC:
            raise ValueError("LP metadata header magic (0x414C5030) not found")

    # LpMetadataHeader:
    # magic(4), major(2), minor(2), header_size(4), header_checksum(32),
    # tables_size(4), tables_checksum(32),
    # partitions(12), extents(12), groups(12), block_devices(12)
    # [+ flags(4) if header_size >= 132]
    magic_h, major, minor, hdr_size = struct.unpack_from("<IHHI", buf, meta_off)
    tables_base = meta_off + hdr_size
    p_off, p_num, p_esize = struct.unpack_from("<III", buf, meta_off + 80)
    _e_off, _e_num, _e_esize = struct.unpack_from("<III", buf, meta_off + 92)
    g_off, g_num, g_esize = struct.unpack_from("<III", buf, meta_off + 104)
    b_off, b_num, b_esize = struct.unpack_from("<III", buf, meta_off + 116)

    flags = 0
    if hdr_size >= 132:
        flags = struct.unpack_from("<I", buf, meta_off + 128)[0]
    virtual_ab = bool(flags & LP_HEADER_FLAG_VIRTUAL_AB_DEVICE) or (slot_count >= 3)

    # Read block devices -> super size
    super_size = 0
    for i in range(b_num):
        pos = tables_base + b_off + i * b_esize
        _first_sec, _align, _align_off, bsize = struct.unpack_from("<QIIQ", buf, pos)
        bname = buf[pos + 24 : pos + 60].split(b"\x00", 1)[0].decode("utf-8", errors="replace")
        if bname == "super" or super_size == 0:
            super_size = bsize

    # Read groups
    groups = []
    for i in range(g_num):
        pos = tables_base + g_off + i * g_esize
        gname = buf[pos : pos + 36].split(b"\x00", 1)[0].decode("utf-8", errors="replace")
        _gflags, gmax = struct.unpack_from("<IQ", buf, pos + 36)
        groups.append({"name": gname, "size": gmax})

    # Read partitions
    partitions = []
    for i in range(p_num):
        pos = tables_base + p_off + i * p_esize
        pname = buf[pos : pos + 36].split(b"\x00", 1)[0].decode("utf-8", errors="replace")
        if pname:
            partitions.append(pname)

    is_ab = any(p.endswith("_a") or p.endswith("_b") for p in partitions) or any(
        g["name"].endswith("_a") or g["name"].endswith("_b") for g in groups
    )

    best_group = None
    for g in groups:
        if g["name"] and g["name"] != "default":
            if best_group is None or g["size"] > best_group["size"]:
                best_group = g

    base_group = best_group["name"] if best_group else "main"
    for suf in ("_a", "_b"):
        if base_group.endswith(suf):
            base_group = base_group[: -len(suf)]
    group_max_size = best_group["size"] if best_group else 0

    return {
        "source": "super",
        "super_size": super_size,
        "group_name": base_group,
        "group_max_size": group_max_size,
        "is_ab": is_ab,
        "virtual_ab": virtual_ab,
        "metadata_slots": slot_count,
        "partitions": partitions,
        "all_groups": groups,
    }


def main():
    parser = argparse.ArgumentParser(description="Inspect Android super.img or payload.bin LP layout")
    parser.add_argument("input_file", help="Path to super.img or payload.bin")
    parser.add_argument("-o", "--output", help="Optional path to save JSON result")
    args = parser.parse_args()

    if not os.path.isfile(args.input_file):
        sys.exit(f"File not found: {args.input_file}")

    with open(args.input_file, "rb") as f:
        head = f.read(4)

    if head == PAYLOAD_MAGIC:
        info = inspect_payload(args.input_file)
    else:
        info = inspect_super(args.input_file)

    text = json.dumps(info, indent=2)
    print(text)
    if args.output:
        with open(args.output, "w", encoding="utf-8") as out:
            out.write(text + "\n")


if __name__ == "__main__":
    main()
