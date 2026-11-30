#!/usr/bin/env python3
"""
HyperOS 4 Universal Port - Product Partition Patcher

Applies all device porting modifications from Stock ROM product/ to Base ROM product/:
  1. Replace product/etc/displayconfig/display_id_*.xml from Stock ROM
  2. Replace 4 overlays in product/overlay/ from Stock ROM:
       - AospFrameworkResOverlay.apk
       - DevicesAndroidOverlay.apk
       - DevicesOverlay.apk
       - MiuiFrameworkResOverlay.apk
  3. Replace product/media/bootanimation*.zip from Stock ROM
  4. Replace Stock Camera in product/priv-app/ from Stock ROM
  5. Rename product/etc/device_features/air.xml -> <codename>.xml (NO stock replace)
     and patch in-place (no duplicate lines):
       - Dolby support (all dolby bool flags -> true/false)
       - Battery capacity (battery_capacity_typ -> user mAh)
       - FPS list (<integer-array name="fpsList"> + smart_fps_value)
       - AOD support (support_aod -> true/false)
  6. Update LCD density (ro.sf.lcd_density & consecutive density props) in product/etc/build.prop
  7. Sync EROFS fs_config + file_contexts (or EXT4 ownership/mode/SELinux xattrs)
"""

import argparse
import glob
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

REQUIRED_OVERLAYS = [
    "AospFrameworkResOverlay.apk",
    "DevicesAndroidOverlay.apk",
    "DevicesOverlay.apk",
    "MiuiFrameworkResOverlay.apk",
]

CAMERA_PRIORITY_NAMES = [
    "MiuiCamera",
    "MIUICamera",
    "MiCamera",
    "Camera",
    "MiuiCameraGlobal",
    "MiuiCameraCN",
]

CAMERA_EXCLUDE_KEYWORDS = (
    "tool",
    "test",
    "extension",
    "service",
    "aux",
    "algo",
    "provider",
    "calibration",
    "helper",
)


def log(msg):
    print(f"[patch_product] {msg}", flush=True)


def escape_fc_path(rel_posix):
    """Escape regex metacharacters for Android file_contexts exact path matching."""
    out = []
    for ch in rel_posix:
        if ch in r".+^$()[]{}|?\\":
            out.append("\\" + ch)
        else:
            out.append(ch)
    return "".join(out)


def default_selinux_context(rel_posix, is_dir):
    if not is_dir and rel_posix.endswith(".so"):
        return "u:object_r:system_lib_file:s0"
    if not is_dir and (rel_posix.startswith("bin/") or "/bin/" in rel_posix):
        return "u:object_r:system_file:s0"
    return "u:object_r:system_file:s0"


def apply_ext4_attrs(path: Path, rel_posix: str, set_xattrs: bool):
    if not set_xattrs:
        return
    is_dir = path.is_dir()
    try:
        os.chown(path, 0, 0)
    except PermissionError:
        pass
    if not path.is_symlink():
        mode = 0o755 if is_dir else 0o644
        os.chmod(path, mode)
        ctx = default_selinux_context(rel_posix, is_dir)
        subprocess.run(
            ["setfattr", "-n", "security.selinux", "-v", ctx, str(path)],
            check=False,
            stderr=subprocess.DEVNULL,
        )


def apply_ext4_tree(root_product: Path, target: Path, set_xattrs: bool):
    if not set_xattrs:
        return
    if target.is_file() or target.is_symlink():
        rel = target.relative_to(root_product).as_posix()
        apply_ext4_attrs(target, rel, True)
        return
    for cur, dirs, files in os.walk(target):
        cur_p = Path(cur)
        apply_ext4_attrs(cur_p, cur_p.relative_to(root_product).as_posix(), True)
        for fn in files:
            fp = cur_p / fn
            apply_ext4_attrs(fp, fp.relative_to(root_product).as_posix(), True)


def patch_displayconfig(base_prod: Path, stock_prod: Path, set_xattrs: bool):
    log("=== [1/6] Display Config (display_id_*.xml) ===")
    stock_dc = stock_prod / "etc" / "displayconfig"
    stock_files = sorted(stock_dc.glob("display_id_*.xml")) if stock_dc.is_dir() else []
    if not stock_files:
        stock_files = sorted((stock_prod / "etc").glob("display_id_*.xml")) if (stock_prod / "etc").is_dir() else []

    if not stock_files:
        log("WARNING: No display_id_*.xml found in stock product/etc/displayconfig/ — skipping!")
        return

    base_dc = base_prod / "etc" / "displayconfig"
    base_dc.mkdir(parents=True, exist_ok=True)
    apply_ext4_attrs(base_dc, "etc/displayconfig", set_xattrs)

    # Remove old display_id_*.xml in base displayconfig/ (and etc/ if any)
    for old_dir in (base_dc, base_prod / "etc"):
        if old_dir.is_dir():
            for old in old_dir.glob("display_id_*.xml"):
                log(f"  Removing base: {old.relative_to(base_prod)}")
                old.unlink()

    for sf in stock_files:
        dst = base_dc / sf.name
        shutil.copy2(sf, dst)
        apply_ext4_attrs(dst, dst.relative_to(base_prod).as_posix(), set_xattrs)
        log(f"  Copied stock -> {dst.relative_to(base_prod)}")


def find_apk_in_overlay(overlay_dir: Path, apk_name: str):
    if not overlay_dir.is_dir():
        return None
    direct = overlay_dir / apk_name
    if direct.is_file():
        return direct
    for p in overlay_dir.rglob(apk_name):
        if p.is_file():
            return p
    return None


def patch_overlays(base_prod: Path, stock_prod: Path, set_xattrs: bool):
    log("=== [2/6] Product Overlays (4 APKs) ===")
    stock_ov = stock_prod / "overlay"
    base_ov = base_prod / "overlay"
    base_ov.mkdir(parents=True, exist_ok=True)
    apply_ext4_attrs(base_ov, "overlay", set_xattrs)

    for apk in REQUIRED_OVERLAYS:
        src = find_apk_in_overlay(stock_ov, apk)
        if not src:
            log(f"  WARNING: {apk} not found in stock product/overlay/ — skipping!")
            continue

        existing = find_apk_in_overlay(base_ov, apk)
        if existing:
            dst = existing
            log(f"  Replacing {dst.relative_to(base_prod)} <- stock/{src.relative_to(stock_prod)}")
        else:
            dst = base_ov / apk
            log(f"  Adding    {dst.relative_to(base_prod)} <- stock/{src.relative_to(stock_prod)}")

        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src, dst)
        apply_ext4_attrs(dst, dst.relative_to(base_prod).as_posix(), set_xattrs)


def patch_bootanimation(base_prod: Path, stock_prod: Path, set_xattrs: bool):
    log("=== [3/6] Bootanimation (product/media/) ===")
    stock_media = stock_prod / "media"
    base_media = base_prod / "media"
    base_media.mkdir(parents=True, exist_ok=True)
    apply_ext4_attrs(base_media, "media", set_xattrs)

    stock_boots = sorted(stock_media.glob("bootanimation*.zip")) if stock_media.is_dir() else []
    if not stock_boots:
        log("  WARNING: No bootanimation*.zip found in stock product/media/ — skipping!")
        return

    for old in base_media.glob("bootanimation*.zip"):
        log(f"  Removing base: {old.relative_to(base_prod)}")
        old.unlink()

    for sb in stock_boots:
        dst = base_media / sb.name
        shutil.copy2(sb, dst)
        apply_ext4_attrs(dst, dst.relative_to(base_prod).as_posix(), set_xattrs)
        log(f"  Copied stock -> {dst.relative_to(base_prod)} ({dst.stat().st_size // 1024} KiB)")


def locate_camera_dir(prod_root: Path):
    for sub in ("priv-app", "app"):
        app_root = prod_root / sub
        if not app_root.is_dir():
            continue
        # 1. Exact priority names
        for name in CAMERA_PRIORITY_NAMES:
            cand = app_root / name
            if cand.is_dir():
                return cand
        # 2. Case-insensitive match containing 'camera' (excluding helper/test packages)
        for entry in sorted(app_root.iterdir()):
            if not entry.is_dir():
                continue
            low = entry.name.lower()
            if "camera" in low and not any(bad in low for bad in CAMERA_EXCLUDE_KEYWORDS):
                if list(entry.glob("*.apk")):
                    return entry
    return None


def patch_camera(base_prod: Path, stock_prod: Path, set_xattrs: bool):
    log("=== [4/6] Stock Camera (product/priv-app/) ===")
    stock_cam = locate_camera_dir(stock_prod)
    if not stock_cam:
        log("  WARNING: Stock camera folder not found in stock product/priv-app/ — skipping!")
        return

    base_priv = base_prod / "priv-app"
    base_priv.mkdir(parents=True, exist_ok=True)
    base_cam = locate_camera_dir(base_prod)

    if base_cam and base_cam.is_dir():
        log(f"  Removing base camera: {base_cam.relative_to(base_prod)}")
        shutil.rmtree(base_cam)

    dst_cam = base_priv / stock_cam.name
    if dst_cam.exists():
        shutil.rmtree(dst_cam)

    shutil.copytree(stock_cam, dst_cam, symlinks=True)
    apply_ext4_tree(base_prod, dst_cam, set_xattrs)
    apk_list = [p.name for p in dst_cam.glob("*.apk")]
    log(f"  Copied stock camera -> {dst_cam.relative_to(base_prod)} (APKs: {apk_list})")


def parse_fps_list(fps_str: str):
    nums = []
    for tok in re.split(r"[\s,;]+", fps_str.strip()):
        if not tok:
            continue
        m = re.search(r"\d+", tok)
        if m:
            v = int(m.group(0))
            if 30 <= v <= 240 and v not in nums:
                nums.append(v)
    if not nums:
        raise ValueError(f"No valid FPS numbers parsed from '{fps_str}'")
    # Sort descending (HyperOS standard: 120, 90, 60)
    nums.sort(reverse=True)
    return nums


def patch_device_features(
    base_prod: Path,
    codename: str,
    dolby: bool,
    battery_str: str,
    fps_str: str,
    aod: bool,
    set_xattrs: bool,
):
    log("=== [5/6] Device Features XML (rename air.xml -> <codename>.xml & patch) ===")
    raw_codename = codename.strip()
    codename = raw_codename.lower()
    if codename.endswith(".xml"):
        codename = codename[:-4]
    if not codename:
        raise ValueError("device_codename cannot be empty")
    if raw_codename != codename:
        log(f"  Normalized codename: '{raw_codename}' -> '{codename}' (Android device_features is lowercase)")

    df_dir = base_prod / "etc" / "device_features"
    if not df_dir.is_dir():
        raise FileNotFoundError(f"Missing directory: {df_dir}")

    src_xml = df_dir / "air.xml"
    if not src_xml.is_file():
        xmls = sorted(df_dir.glob("*.xml"))
        if not xmls:
            raise FileNotFoundError(f"No XML file found in {df_dir}")
        src_xml = xmls[0]
        log(f"  Note: air.xml not found, using {src_xml.name}")

    dst_xml = df_dir / f"{codename}.xml"
    if src_xml.resolve() != dst_xml.resolve():
        if dst_xml.exists():
            dst_xml.unlink()
        src_xml.rename(dst_xml)
        log(f"  Renamed: {src_xml.name} -> {dst_xml.name}")
    else:
        log(f"  Keeping filename: {dst_xml.name}")

    content = dst_xml.read_text(encoding="utf-8", errors="replace")

    # 5a. Dolby support -> update ALL existing <bool name="...dolby..."> lines in-place
    dolby_val = "true" if dolby else "false"
    dolby_hits = []

    def repl_dolby(m):
        name, old = m.group(1), m.group(2)
        dolby_hits.append((name, old, dolby_val))
        return f'<bool name="{name}">{dolby_val}</bool>'

    content = re.sub(
        r'<bool\s+name="([^"]*dolby[^"]*)">\s*(true|false)\s*</bool>',
        repl_dolby,
        content,
        flags=re.IGNORECASE,
    )
    if dolby_hits:
        for name, old, new in dolby_hits:
            log(f"  [Dolby] {name}: {old} -> {new}")
    else:
        log("  [Dolby] WARNING: No dolby <bool> tags found in XML!")

    # 5b. Battery capacity -> extract digits (e.g. "5000 mah" -> "5000")
    bat_match = re.search(r"\d+", battery_str)
    if not bat_match:
        raise ValueError(f"Invalid battery_capacity: '{battery_str}'")
    bat_val = bat_match.group(0)
    bat_hits = []

    def repl_battery(m):
        tag, name, old = m.group(1), m.group(2), m.group(3)
        bat_hits.append((name, old, bat_val))
        return f'<{tag} name="{name}">{bat_val}</{tag}>'

    content = re.sub(
        r'<(string|integer)\s+name="([^"]*battery_capacity[^"]*)">\s*([^<]*?)\s*</\1>',
        repl_battery,
        content,
        flags=re.IGNORECASE,
    )
    if bat_hits:
        for name, old, new in bat_hits:
            log(f"  [Battery] {name}: {old} -> {new}")
    else:
        log("  [Battery] WARNING: No battery_capacity tag found in XML!")

    # 5c. FPS List -> rebuild <integer-array name="fpsList"> items cleanly from existing item template
    fps_values = parse_fps_list(fps_str)
    fps_array_re = re.compile(
        r'([ \t]*<integer-array\s+name="fpsList"\s*>)(.*?)(</integer-array>)',
        flags=re.DOTALL,
    )
    m_fps = fps_array_re.search(content)
    if m_fps:
        open_tag, body, close_tag = m_fps.group(1), m_fps.group(2), m_fps.group(3)
        # Detect exact indentation of existing <item>...</item> (e.g. from <item>60</item>)
        m_indent = re.search(r'\n([ \t]*)<item>\s*\d+\s*</item>', body)
        item_indent = m_indent.group(1) if m_indent else "        "
        m_close_indent = re.search(r'\n([ \t]*)$', body)
        close_indent = m_close_indent.group(1) if m_close_indent else "    "

        new_items = "\n".join(f"{item_indent}<item>{v}</item>" for v in fps_values)
        new_block = f"{open_tag}\n{new_items}\n{close_indent}{close_tag}"
        content = content[: m_fps.start()] + new_block + content[m_fps.end() :]
        log(f"  [FPS] fpsList updated -> {fps_values}")

        # Keep smart_fps_value aligned with max(fps_values) if present
        max_fps = max(fps_values)
        min_fps = min(fps_values)

        def repl_smart_fps(m):
            old = m.group(1)
            log(f"  [FPS] smart_fps_value: {old} -> {max_fps}")
            return f'<integer name="smart_fps_value">{max_fps}</integer>'

        content = re.sub(
            r'<integer\s+name="smart_fps_value">\s*(\d+)\s*</integer>',
            repl_smart_fps,
            content,
        )

        # If defaultFps exists and is not in user's fpsList, set it to min_fps (typically 60)
        def repl_default_fps(m):
            old = int(m.group(1))
            if old not in fps_values:
                log(f"  [FPS] defaultFps: {old} -> {min_fps}")
                return f'<integer name="defaultFps">{min_fps}</integer>'
            return m.group(0)

        content = re.sub(
            r'<integer\s+name="defaultFps">\s*(\d+)\s*</integer>',
            repl_default_fps,
            content,
        )
    else:
        log("  [FPS] WARNING: <integer-array name=\"fpsList\"> not found in XML!")

    # 5d. AOD support -> update in-place (never duplicate)
    aod_val = "true" if aod else "false"
    aod_hits = []
    if not aod:
        # Disable all AOD bool flags
        def repl_aod_false(m):
            name, old = m.group(1), m.group(2)
            aod_hits.append((name, old, "false"))
            return f'<bool name="{name}">false</bool>'

        content = re.sub(
            r'<bool\s+name="([^"]*aod[^"]*)">\s*(true|false)\s*</bool>',
            repl_aod_false,
            content,
            flags=re.IGNORECASE,
        )
    else:
        # Enable primary AOD support flag(s) without turning on hardware-specific AON sensor flags
        def repl_aod_true(m):
            name, old = m.group(1), m.group(2)
            aod_hits.append((name, old, "true"))
            return f'<bool name="{name}">true</bool>'

        content = re.sub(
            r'<bool\s+name="(support_aod|is_support_aod|support_aod_mode)">\s*(true|false)\s*</bool>',
            repl_aod_true,
            content,
            flags=re.IGNORECASE,
        )
        if not aod_hits:
            content = re.sub(
                r'<bool\s+name="([^"]*support_aod[^"]*)">\s*(true|false)\s*</bool>',
                repl_aod_true,
                content,
                flags=re.IGNORECASE,
            )

    if aod_hits:
        for name, old, new in aod_hits:
            log(f"  [AOD] {name}: {old} -> {new}")
    else:
        log("  [AOD] WARNING: No AOD <bool> tags found in XML!")

    dst_xml.write_text(content, encoding="utf-8")
    apply_ext4_attrs(dst_xml, dst_xml.relative_to(base_prod).as_posix(), set_xattrs)


def patch_lcd_density(base_prod: Path, density_str: str, set_xattrs: bool):
    log("=== [6/6] Display LCD Density (product/etc/build.prop) ===")
    m = re.search(r"\d+", density_str)
    if not m:
        raise ValueError(f"Invalid lcd_density: '{density_str}'")
    density = m.group(0)

    candidates = [
        base_prod / "etc" / "build.prop",
        base_prod / "build.prop",
    ]
    prop_re = re.compile(
        r'^((?:ro\.sf\.lcd_density|persist\.miui\.density_v2|qemu\.sf\.lcd_density|ro\.miui\.density)\s*=\s*)(\d+)(.*)$'
    )

    total_changes = 0
    for prop_file in candidates:
        if not prop_file.is_file():
            continue
        lines = prop_file.read_text(encoding="utf-8", errors="replace").splitlines(keepends=True)
        new_lines = []
        file_changes = 0
        for idx, line in enumerate(lines, 1):
            stripped = line.rstrip("\r\n")
            eol = line[len(stripped) :]
            mm = prop_re.match(stripped)
            if mm:
                new_stripped = f"{mm.group(1)}{density}{mm.group(3)}"
                log(f"  {prop_file.relative_to(base_prod)}:{idx}: {stripped} -> {new_stripped}")
                new_lines.append(new_stripped + eol)
                file_changes += 1
            else:
                new_lines.append(line)
        if file_changes:
            prop_file.write_text("".join(new_lines), encoding="utf-8")
            apply_ext4_attrs(prop_file, prop_file.relative_to(base_prod).as_posix(), set_xattrs)
            total_changes += file_changes

    if total_changes == 0:
        log("  WARNING: No ro.sf.lcd_density line found in product/etc/build.prop or product/build.prop!")
    else:
        log(f"  Updated {total_changes} density line(s) to {density}")


def load_fs_config(path: Path):
    entries = {}
    order = []
    if not path or not path.is_file():
        return entries, order
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        s = line.strip()
        if not s:
            continue
        key = s.split()[0]
        if key not in entries:
            order.append(key)
        entries[key] = s
    return entries, order


def load_file_contexts(path: Path):
    entries = {}
    order = []
    if not path or not path.is_file():
        return entries, order
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        s = line.strip()
        if not s or s.startswith("#"):
            continue
        parts = s.split()
        if len(parts) >= 2:
            key = parts[0]
            if key not in entries:
                order.append(key)
            entries[key] = s
    return entries, order


def sync_erofs_configs(
    base_prod: Path,
    base_fs_cfg: Path,
    base_fc: Path,
    stock_fs_cfg: Path = None,
    stock_fc: Path = None,
):
    log("=== Syncing EROFS fs_config & file_contexts ===")
    fs_entries, _ = load_fs_config(base_fs_cfg)
    fc_entries, _ = load_file_contexts(base_fc)
    stock_fs, _ = load_fs_config(stock_fs_cfg) if stock_fs_cfg else ({}, [])
    stock_fc_map, _ = load_file_contexts(stock_fc) if stock_fc else ({}, [])

    # Auto-detect exact path prefix used by extract.erofs in fs_config and file_contexts:
    # sekaiacg/erofs-utils uses "/" (e.g. "/etc/build.prop") while older tools use "product/" or "/product/"
    sample_fs = [k for k in fs_entries if k not in ("/", "product", "/product", "/lost+found", "lost+found")]
    if sample_fs and sample_fs[0].startswith("/product/"):
        fs_prefix = "/product/"
        fs_root_keys = ["/", "/product"]
    elif sample_fs and sample_fs[0].startswith("product/"):
        fs_prefix = "product/"
        fs_root_keys = ["/", "product"]
    else:
        fs_prefix = "/"
        fs_root_keys = ["/"]

    sample_fc = [k for k in fc_entries if k not in ("/", "/product", "/product(/.*)?", "/lost\\+found")]
    if sample_fc and sample_fc[0].startswith("/product/"):
        fc_prefix = "/product/"
        fc_root_keys = ("/", "/product", "/product(/.*)?")
    else:
        fc_prefix = "/"
        fc_root_keys = ("/",)

    log(f"  Detected config prefixes: fs_config='{fs_prefix}', file_contexts='{fc_prefix}'")

    # Walk the final product/ tree
    all_items = []
    for cur, dirs, files in os.walk(base_prod):
        dirs.sort()
        files.sort()
        cur_p = Path(cur)
        for d in dirs:
            dp = cur_p / d
            all_items.append((dp.relative_to(base_prod).as_posix(), True, dp.is_symlink()))
        for f in files:
            fp = cur_p / f
            all_items.append((fp.relative_to(base_prod).as_posix(), False, fp.is_symlink()))

    new_fs_lines = []
    seen_fs = set()
    for rk in fs_root_keys:
        if rk in fs_entries:
            new_fs_lines.append(fs_entries[rk])
            seen_fs.add(rk)
        else:
            new_fs_lines.append(f"{rk} 0 0 0755")
            seen_fs.add(rk)

    new_fc_lines = []
    seen_fc = set()
    for special_fc in fc_root_keys:
        if special_fc in fc_entries:
            new_fc_lines.append(fc_entries[special_fc])
            seen_fc.add(special_fc)
    if not seen_fc:
        new_fc_lines.append("/ u:object_r:system_file:s0")
        seen_fc.add("/")

    added_fs = 0
    added_fc = 0
    for rel, is_dir, is_link in all_items:
        fs_key = f"{fs_prefix}{rel}"
        if fs_key in fs_entries:
            new_fs_lines.append(fs_entries[fs_key])
        elif fs_key in stock_fs:
            new_fs_lines.append(stock_fs[fs_key])
            added_fs += 1
        else:
            mode = "0755" if (is_dir or rel.startswith("bin/")) else ("0777" if is_link else "0644")
            new_fs_lines.append(f"{fs_key} 0 0 {mode}")
            added_fs += 1
        seen_fs.add(fs_key)

        fc_key = f"{fc_prefix}{escape_fc_path(rel)}"
        if fc_key in fc_entries:
            new_fc_lines.append(fc_entries[fc_key])
        elif fc_key in stock_fc_map:
            new_fc_lines.append(stock_fc_map[fc_key])
            added_fc += 1
        else:
            ctx = default_selinux_context(rel, is_dir)
            new_fc_lines.append(f"{fc_key} {ctx}")
            added_fc += 1
        seen_fc.add(fc_key)

    base_fs_cfg.write_text("\n".join(new_fs_lines) + "\n", encoding="utf-8")
    base_fc.write_text("\n".join(new_fc_lines) + "\n", encoding="utf-8")
    log(
        f"  Synced fs_config ({len(new_fs_lines)} entries, +{added_fs} new) & "
        f"file_contexts ({len(new_fc_lines)} entries, +{added_fc} new)"
    )


def main():
    parser = argparse.ArgumentParser(description="Patch HyperOS 4 Base product/ with Stock ROM files & device configs")
    parser.add_argument("--base-product", required=True, help="Path to unpacked base product root directory")
    parser.add_argument("--stock-product", required=True, help="Path to unpacked stock product root directory")
    parser.add_argument("--codename", required=True, help="Target device codename (e.g. spring)")
    parser.add_argument("--dolby", required=True, choices=["true", "false"], help="Enable Dolby support")
    parser.add_argument("--battery", required=True, help="Battery capacity in mAh (e.g. 5000)")
    parser.add_argument("--fps-list", required=True, help="Comma-separated FPS list (e.g. 60,90,120)")
    parser.add_argument("--aod", required=True, choices=["true", "false"], help="Enable AOD support")
    parser.add_argument("--density", required=True, help="Display LCD density (e.g. 420)")
    parser.add_argument("--fs-config", default="", help="Optional EROFS product_fs_config to sync")
    parser.add_argument("--file-contexts", default="", help="Optional EROFS product_file_contexts to sync")
    parser.add_argument("--stock-fs-config", default="", help="Optional stock EROFS product_fs_config")
    parser.add_argument("--stock-file-contexts", default="", help="Optional stock EROFS product_file_contexts")
    parser.add_argument("--set-xattrs", action="store_true", help="Apply chown/chmod/setfattr directly (for EXT4 mount)")
    args = parser.parse_args()

    base_prod = Path(args.base_product).resolve()
    stock_prod = Path(args.stock_product).resolve()
    if not base_prod.is_dir():
        sys.exit(f"Base product directory not found: {base_prod}")
    if not stock_prod.is_dir():
        sys.exit(f"Stock product directory not found: {stock_prod}")

    patch_displayconfig(base_prod, stock_prod, args.set_xattrs)
    patch_overlays(base_prod, stock_prod, args.set_xattrs)
    patch_bootanimation(base_prod, stock_prod, args.set_xattrs)
    patch_camera(base_prod, stock_prod, args.set_xattrs)
    patch_device_features(
        base_prod=base_prod,
        codename=args.codename,
        dolby=(args.dolby == "true"),
        battery_str=args.battery,
        fps_str=args.fps_list,
        aod=(args.aod == "true"),
        set_xattrs=args.set_xattrs,
    )
    patch_lcd_density(base_prod, args.density, args.set_xattrs)

    if args.fs_config and args.file_contexts:
        sync_erofs_configs(
            base_prod=base_prod,
            base_fs_cfg=Path(args.fs_config),
            base_fc=Path(args.file_contexts),
            stock_fs_cfg=Path(args.stock_fs_config) if args.stock_fs_config else None,
            stock_fc=Path(args.stock_file_contexts) if args.stock_file_contexts else None,
        )

    log("All product patches applied successfully!")


if __name__ == "__main__":
    main()
