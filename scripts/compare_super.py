#!/usr/bin/env python3
"""
Deep bit-for-bit & filesystem comparator between:
  - Reference (known-booting) ported super.img
  - Workflow-generated ported super.img

Compares:
  1. LP super metadata (size, slots, virtual_ab, group name, partition list)
  2. Per-partition raw size, filesystem type (EROFS/EXT4), and SHA-256 hash
  3. Deep product.img comparison:
       - EROFS mkfs options (compression, pcluster, UUID)
       - Full file-by-file & symlink SHA-256 diff across entire product/
       - Exact unified diffs for device_features/*.xml, build.prop, displayconfig/
       - Exact SHA-256 comparison for the 4 overlay APKs, bootanimation, and stock camera
       - SELinux file_contexts & fs_config (uid/gid/mode/capabilities) comparison
"""

import argparse
import concurrent.futures
import difflib
import hashlib
import json
import os
import struct
import sys
from pathlib import Path

BASE_PARTITIONS = {"system", "system_ext", "product", "mi_ext"}
STOCK_PARTITIONS = {"vendor", "odm", "vendor_dlkm", "odm_dlkm", "system_dlkm"}
CRITICAL_OVERLAYS = [
    "AospFrameworkResOverlay.apk",
    "DevicesAndroidOverlay.apk",
    "DevicesOverlay.apk",
    "MiuiFrameworkResOverlay.apk",
]


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(4 * 1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def detect_fs(path: Path) -> str:
    try:
        with open(path, "rb") as f:
            f.seek(1024)
            erofs_m = struct.unpack("<I", f.read(4))[0]
            f.seek(1080)
            ext4_m = struct.unpack("<H", f.read(2))[0]
        if erofs_m == 0xE0F5E1E2:
            return "erofs"
        if ext4_m == 0xEF53:
            return "ext4"
    except Exception:
        pass
    return "other"


def human_size(n: int) -> str:
    for unit in ("B", "KiB", "MiB", "GiB"):
        if n < 1024 or unit == "GiB":
            return f"{n:.2f} {unit}" if unit != "B" else f"{n} B"
        n /= 1024.0
    return f"{n:.2f} GiB"


def normalize_part_imgs(img_dir: Path) -> dict:
    """Map normalized partition name (without _a/_b) -> Path (non-zero size only)."""
    out = {}
    for p in sorted(img_dir.glob("*.img")):
        if p.stat().st_size == 0:
            continue
        name = p.stem
        for suf in ("_a", "_b"):
            if name.endswith(suf):
                name = name[: -len(suf)]
        # Prefer _a or unsuffixed
        if name not in out or not p.stem.endswith("_b"):
            out[name] = p
    return out


def scan_tree(root: Path) -> dict:
    """Return {rel_posix: (kind, size_or_target, sha256_or_target)} using thread pool."""
    entries = {}
    file_paths = []
    for cur, dirs, files in os.walk(root):
        cur_p = Path(cur)
        for d in dirs:
            dp = cur_p / d
            rel = dp.relative_to(root).as_posix()
            if dp.is_symlink():
                entries[rel] = ("symlink", 0, os.readlink(dp))
        for fn in files:
            fp = cur_p / fn
            rel = fp.relative_to(root).as_posix()
            if fp.is_symlink():
                entries[rel] = ("symlink", 0, os.readlink(fp))
            else:
                file_paths.append((rel, fp))

    def hash_one(item):
        rel, fp = item
        return rel, fp.stat().st_size, sha256_file(fp)

    with concurrent.futures.ThreadPoolExecutor(max_workers=os.cpu_count() or 4) as ex:
        for rel, sz, digest in ex.map(hash_one, file_paths):
            entries[rel] = ("file", sz, digest)

    return entries


def load_kv_map(path: Path) -> dict:
    """Load fs_config or file_contexts into {normalized_rel_path: rest_of_line}."""
    out = {}
    if not path or not path.is_file():
        return out
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        s = line.strip()
        if not s or s.startswith("#"):
            continue
        parts = s.split(None, 1)
        if len(parts) < 2:
            continue
        k, v = parts[0], parts[1]
        # Normalize /product/foo or product/foo or /foo -> /foo (and unescape \.)
        nk = k.replace("\\", "")
        if nk.startswith("/product/"):
            nk = nk[len("/product"):]
        elif nk.startswith("product/"):
            nk = "/" + nk[len("product/"):]
        elif not nk.startswith("/"):
            nk = "/" + nk
        out[nk] = v
    return out


def unified_text_diff(ref_file: Path, wf_file: Path, label_ref: str, label_wf: str) -> str:
    a = ref_file.read_text(encoding="utf-8", errors="replace").splitlines(keepends=True) if ref_file and ref_file.is_file() else []
    b = wf_file.read_text(encoding="utf-8", errors="replace").splitlines(keepends=True) if wf_file and wf_file.is_file() else []
    diff = list(difflib.unified_diff(a, b, fromfile=label_ref, tofile=label_wf, n=2))
    return "".join(diff)


def main():
    parser = argparse.ArgumentParser(description="Deep compare Reference vs Workflow super.img ports")
    parser.add_argument("--ref-meta", required=True)
    parser.add_argument("--wf-meta", required=True)
    parser.add_argument("--ref-imgs", required=True)
    parser.add_argument("--wf-imgs", required=True)
    parser.add_argument("--ref-product-root", required=True)
    parser.add_argument("--wf-product-root", required=True)
    parser.add_argument("--ref-product-cfg-dir", default="")
    parser.add_argument("--wf-product-cfg-dir", default="")
    parser.add_argument("--report-dir", required=True)
    args = parser.parse_args()

    report_dir = Path(args.report_dir)
    report_dir.mkdir(parents=True, exist_ok=True)

    ref_meta = json.loads(Path(args.ref_meta).read_text(encoding="utf-8"))
    wf_meta = json.loads(Path(args.wf_meta).read_text(encoding="utf-8"))

    ref_imgs = normalize_part_imgs(Path(args.ref_imgs))
    wf_imgs = normalize_part_imgs(Path(args.wf_imgs))

    md = []
    md.append("# HyperOS 4 Port Verification Report (Reference vs Workflow)")
    md.append("")

    # 1. Super LP Metadata Comparison
    md.append("## 1. `super.img` Dynamic Partition Metadata")
    md.append("| Property | Reference (Booted) | Workflow Port | Match? |")
    md.append("| :--- | :--- | :--- | :---: |")
    meta_fields = [
        ("super_size", lambda m: f"`{m.get('super_size', 0)}` ({m.get('super_size', 0)/1024**3:.2f} GiB)"),
        ("group_name", lambda m: f"`{m.get('group_name', '')}`"),
        ("group_max_size", lambda m: f"`{m.get('group_max_size', 0)}` ({m.get('group_max_size', 0)/1024**3:.2f} GiB)"),
        ("is_ab", lambda m: f"`{m.get('is_ab')}`"),
        ("virtual_ab", lambda m: f"`{m.get('virtual_ab')}`"),
        ("metadata_slots", lambda m: f"`{m.get('metadata_slots', 'n/a')}`"),
    ]
    for key, fmt in meta_fields:
        rv, wv = ref_meta.get(key), wf_meta.get(key)
        badge = "MATCH" if rv == wv else "DIFF"
        md.append(f"| **{key}** | {fmt(ref_meta)} | {fmt(wf_meta)} | **{badge}** |")
    md.append("")

    # 2. Partition-level bit-for-bit comparison
    md.append("## 2. Partition Bit-for-Bit Comparison (SHA-256)")
    md.append("| Partition | Source | Reference (FS / Size) | Workflow (FS / Size) | Status |")
    md.append("| :--- | :---: | :--- | :--- | :---: |")

    all_parts = sorted(set(ref_imgs) | set(wf_imgs))
    for p in all_parts:
        src_tag = "BASE" if p in BASE_PARTITIONS else ("STOCK" if p in STOCK_PARTITIONS else "OTHER")
        rp = ref_imgs.get(p)
        wp = wf_imgs.get(p)
        r_info = f"`{detect_fs(rp)}` / {human_size(rp.stat().st_size)}" if rp else "*(missing)*"
        w_info = f"`{detect_fs(wp)}` / {human_size(wp.stat().st_size)}" if wp else "*(missing)*"
        if rp and wp:
            rh = sha256_file(rp)
            wh = sha256_file(wp)
            if rh == wh:
                status = "BIT-IDENTICAL (100%)"
            else:
                status = f"DIFF (`{rh[:10]}..` vs `{wh[:10]}..`)"
        elif rp and not wp:
            status = "MISSING IN WORKFLOW"
        else:
            status = "EXTRA IN WORKFLOW"
        md.append(f"| `{p}` | {src_tag} | {r_info} | {w_info} | **{status}** |")
    md.append("")

    # 3. Deep product.img Tree Comparison
    ref_prod = Path(args.ref_product_root)
    wf_prod = Path(args.wf_product_root)
    print("[compare_super] Scanning & hashing Reference product/...", flush=True)
    ref_tree = scan_tree(ref_prod)
    print(f"[compare_super] Reference product/ entries: {len(ref_tree)}", flush=True)
    print("[compare_super] Scanning & hashing Workflow product/...", flush=True)
    wf_tree = scan_tree(wf_prod)
    print(f"[compare_super] Workflow product/ entries: {len(wf_tree)}", flush=True)

    ref_keys = set(ref_tree)
    wf_keys = set(wf_tree)
    common = ref_keys & wf_keys
    missing_in_wf = sorted(ref_keys - wf_keys)
    extra_in_wf = sorted(wf_keys - ref_keys)
    identical = []
    modified = []
    for k in sorted(common):
        if ref_tree[k][0] == wf_tree[k][0] and ref_tree[k][2] == wf_tree[k][2]:
            identical.append(k)
        else:
            modified.append(k)

    match_pct = (len(identical) / max(len(ref_keys | wf_keys), 1)) * 100.0
    md.append("## 3. Deep `product.img` File-by-File Comparison")
    md.append(f"- **Reference total entries:** `{len(ref_tree)}`")
    md.append(f"- **Workflow total entries:** `{len(wf_tree)}`")
    md.append(f"- **Bit-identical entries:** `{len(identical)}` (**{match_pct:.2f}%**)")
    md.append(f"- **Modified entries (different hash):** `{len(modified)}`")
    md.append(f"- **Missing in Workflow (present in Reference):** `{len(missing_in_wf)}`")
    md.append(f"- **Extra in Workflow (not in Reference):** `{len(extra_in_wf)}`")
    md.append("")

    # Save full file diff list
    file_diff_lines = [
        f"=== MISSING IN WORKFLOW ({len(missing_in_wf)}) ===",
        *missing_in_wf,
        "",
        f"=== EXTRA IN WORKFLOW ({len(extra_in_wf)}) ===",
        *extra_in_wf,
        "",
        f"=== MODIFIED FILES ({len(modified)}) ===",
    ]
    for k in modified:
        rk, rsz, rh = ref_tree[k]
        wk, wsz, wh = wf_tree[k]
        file_diff_lines.append(f"{k} | ref=({rk},{rsz},{rh[:12]}) | wf=({wk},{wsz},{wh[:12]})")
    (report_dir / "product_file_diff.txt").write_text("\n".join(file_diff_lines) + "\n", encoding="utf-8")

    # 4. Critical Porting Targets Audit
    md.append("## 4. Critical Porting Targets Audit")

    # 4a. device_features XML
    ref_dfs = sorted((ref_prod / "etc" / "device_features").glob("*.xml")) if (ref_prod / "etc" / "device_features").is_dir() else []
    wf_dfs = sorted((wf_prod / "etc" / "device_features").glob("*.xml")) if (wf_prod / "etc" / "device_features").is_dir() else []
    md.append("### 4a. `product/etc/device_features/*.xml`")
    md.append(f"- Reference XMLs: `{[p.name for p in ref_dfs]}`")
    md.append(f"- Workflow XMLs: `{[p.name for p in wf_dfs]}`")
    if ref_dfs and wf_dfs:
        xml_diff = unified_text_diff(ref_dfs[0], wf_dfs[0], f"ref/{ref_dfs[0].name}", f"wf/{wf_dfs[0].name}")
        (report_dir / "device_features_diff.txt").write_text(xml_diff or "IDENTICAL\n", encoding="utf-8")
        if not xml_diff:
            md.append("- Content: **100% IDENTICAL**")
        else:
            preview = "\n".join(xml_diff.splitlines()[:60])
            md.append(f"- Content diff ({len(xml_diff.splitlines())} lines):\n```diff\n{preview}\n```")
    md.append("")

    # 4b. build.prop
    ref_bp = ref_prod / "etc" / "build.prop"
    wf_bp = wf_prod / "etc" / "build.prop"
    bp_diff = unified_text_diff(ref_bp, wf_bp, "ref/etc/build.prop", "wf/etc/build.prop")
    (report_dir / "build_prop_diff.txt").write_text(bp_diff or "IDENTICAL\n", encoding="utf-8")
    md.append("### 4b. `product/etc/build.prop`")
    if not bp_diff:
        md.append("- **100% IDENTICAL**")
    else:
        preview = "\n".join(bp_diff.splitlines()[:50])
        md.append(f"```diff\n{preview}\n```")
    md.append("")

    # 4c. displayconfig
    ref_dcs = sorted((ref_prod / "etc" / "displayconfig").glob("display_id_*.xml")) if (ref_prod / "etc" / "displayconfig").is_dir() else []
    wf_dcs = sorted((wf_prod / "etc" / "displayconfig").glob("display_id_*.xml")) if (wf_prod / "etc" / "displayconfig").is_dir() else []
    md.append("### 4c. `product/etc/displayconfig/display_id_*.xml`")
    md.append(f"- Reference: `{[p.name for p in ref_dcs]}`")
    md.append(f"- Workflow: `{[p.name for p in wf_dcs]}`")
    if ref_dcs and wf_dcs:
        dc_diff = unified_text_diff(ref_dcs[0], wf_dcs[0], f"ref/{ref_dcs[0].name}", f"wf/{wf_dcs[0].name}")
        (report_dir / "displayconfig_diff.txt").write_text(dc_diff or "IDENTICAL\n", encoding="utf-8")
        md.append(f"- Content: **{'100% IDENTICAL' if not dc_diff else f'DIFF ({len(dc_diff.splitlines())} lines)'}**")
    md.append("")

    # 4d. Overlays, Bootanimation, Camera
    md.append("### 4d. Overlays, Bootanimation & Camera")
    md.append("| Item | Reference | Workflow | Status |")
    md.append("| :--- | :--- | :--- | :---: |")

    def find_file(root: Path, sub: str, name: str):
        base = root / sub
        if not base.is_dir():
            return None
        direct = base / name
        if direct.is_file():
            return direct
        hits = list(base.rglob(name))
        return hits[0] if hits else None

    for ov in CRITICAL_OVERLAYS:
        rf = find_file(ref_prod, "overlay", ov)
        wf = find_file(wf_prod, "overlay", ov)
        rs = human_size(rf.stat().st_size) if rf else "missing"
        ws = human_size(wf.stat().st_size) if wf else "missing"
        if rf and wf:
            st = "BIT-IDENTICAL" if sha256_file(rf) == sha256_file(wf) else "DIFF (stock version?)"
        else:
            st = "MISMATCH"
        md.append(f"| `overlay/{ov}` | {rs} | {ws} | **{st}** |")

    rf_ba = find_file(ref_prod, "media", "bootanimation.zip")
    wf_ba = find_file(wf_prod, "media", "bootanimation.zip")
    if rf_ba and wf_ba:
        st = "BIT-IDENTICAL" if sha256_file(rf_ba) == sha256_file(wf_ba) else "DIFF (stock version?)"
    else:
        st = "MISMATCH"
    md.append(
        f"| `media/bootanimation.zip` | {human_size(rf_ba.stat().st_size) if rf_ba else 'missing'} | "
        f"{human_size(wf_ba.stat().st_size) if wf_ba else 'missing'} | **{st}** |"
    )

    ref_cam_files = {k: v for k, v in ref_tree.items() if k.startswith("priv-app/MiuiCamera/") or k.startswith("priv-app/MIUICamera/") or k.startswith("priv-app/Camera/")}
    wf_cam_files = {k: v for k, v in wf_tree.items() if k.startswith("priv-app/MiuiCamera/") or k.startswith("priv-app/MIUICamera/") or k.startswith("priv-app/Camera/")}
    cam_same = sum(1 for k in set(ref_cam_files) & set(wf_cam_files) if ref_cam_files[k][2] == wf_cam_files[k][2])
    md.append(
        f"| `priv-app/<Camera>` | {len(ref_cam_files)} files | {len(wf_cam_files)} files | "
        f"**{cam_same}/{max(len(ref_cam_files), len(wf_cam_files))} identical**"
    )
    md.append("")

    # 5. SELinux file_contexts & fs_config Comparison
    md.append("## 5. EROFS Metadata, SELinux `file_contexts` & `fs_config` Audit")
    ref_cfg_dir = Path(args.ref_product_cfg_dir) if args.ref_product_cfg_dir else None
    wf_cfg_dir = Path(args.wf_product_cfg_dir) if args.wf_product_cfg_dir else None

    selinux_lines = []
    if ref_cfg_dir and ref_cfg_dir.is_dir() and wf_cfg_dir and wf_cfg_dir.is_dir():
        ref_fc_p = next(ref_cfg_dir.glob("*_file_contexts"), None)
        wf_fc_p = next(wf_cfg_dir.glob("*_file_contexts"), None)
        ref_fs_p = next(ref_cfg_dir.glob("*_fs_config"), None)
        wf_fs_p = next(wf_cfg_dir.glob("*_fs_config"), None)
        ref_opt_p = next(ref_cfg_dir.glob("*_mkfs_options"), None)
        wf_opt_p = next(wf_cfg_dir.glob("*_mkfs_options"), None)

        if ref_opt_p and wf_opt_p:
            md.append("### EROFS Options")
            md.append(f"- **Reference:** `{ref_opt_p.read_text(errors='ignore').strip().splitlines()[-1]}`")
            md.append(f"- **Workflow:**  `{wf_opt_p.read_text(errors='ignore').strip().splitlines()[-1]}`")
            md.append("")

        ref_fc = load_kv_map(ref_fc_p)
        wf_fc = load_kv_map(wf_fc_p)
        fc_common = sorted(set(ref_fc) & set(wf_fc))
        fc_diffs = [(k, ref_fc[k], wf_fc[k]) for k in fc_common if ref_fc[k] != wf_fc[k]]

        ref_fs = load_kv_map(ref_fs_p)
        wf_fs = load_kv_map(wf_fs_p)
        fs_common = sorted(set(ref_fs) & set(wf_fs))
        fs_diffs = [(k, ref_fs[k], wf_fs[k]) for k in fs_common if ref_fs[k] != wf_fs[k]]

        md.append(f"- **SELinux `file_contexts` common paths:** `{len(fc_common)}` — **Mismatches: `{len(fc_diffs)}`**")
        md.append(f"- **`fs_config` (uid/gid/mode/caps) common paths:** `{len(fs_common)}` — **Mismatches: `{len(fs_diffs)}`**")
        md.append("")

        if fc_diffs:
            md.append("Sample SELinux mismatches (first 15):")
            md.append("```")
            for k, r, w in fc_diffs[:15]:
                md.append(f"{k}: ref={r} | wf={w}")
            md.append("```")
        if fs_diffs:
            md.append("Sample `fs_config` mismatches (first 15):")
            md.append("```")
            for k, r, w in fs_diffs[:15]:
                md.append(f"{k}: ref={r} | wf={w}")
            md.append("```")

        selinux_lines.append(f"=== SELINUX FILE_CONTEXTS DIFFS ({len(fc_diffs)}) ===")
        for k, r, w in fc_diffs:
            selinux_lines.append(f"{k} | ref={r} | wf={w}")
        selinux_lines.append("")
        selinux_lines.append(f"=== FS_CONFIG DIFFS ({len(fs_diffs)}) ===")
        for k, r, w in fs_diffs:
            selinux_lines.append(f"{k} | ref={r} | wf={w}")
    else:
        md.append("- *(One or both product.img files were not EROFS; skipped EROFS config comparison)*")

    (report_dir / "selinux_and_fsconfig_diff.txt").write_text("\n".join(selinux_lines) + "\n", encoding="utf-8")

    # Show top differences in summary (non-camera/non-overlay files)
    other_missing = [k for k in missing_in_wf if not k.startswith("priv-app/MiuiCamera/")]
    other_extra = [k for k in extra_in_wf if not k.startswith("priv-app/MiuiCamera/")]
    other_mod = [k for k in modified if not k.startswith("priv-app/MiuiCamera/") and not k.startswith("overlay/")]
    if other_missing or other_extra or other_mod:
        md.append("## 6. Non-Camera / Non-Overlay Product Differences (Preview)")
        if other_missing:
            md.append(f"- **Missing in Workflow ({len(other_missing)}):** `" + "`, `".join(other_missing[:25]) + "`")
        if other_extra:
            md.append(f"- **Extra in Workflow ({len(other_extra)}):** `" + "`, `".join(other_extra[:25]) + "`")
        if other_mod:
            md.append(f"- **Modified ({len(other_mod)}):** `" + "`, `".join(other_mod[:25]) + "`")
        md.append("")

    summary_text = "\n".join(md) + "\n"
    (report_dir / "summary.md").write_text(summary_text, encoding="utf-8")
    print(summary_text, flush=True)


if __name__ == "__main__":
    main()
