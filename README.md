# HyperOS 4 Port For Any Device (MTK Only)

> [!IMPORTANT]
> **ONLY for MediaTek (MTK) Xiaomi / Redmi / POCO devices — NOT for Qualcomm Snapdragon devices!**
> The base ROM (`AIR.OS4.0.0.8.XONCNXM.A17PORT.zip`) is built for MediaTek (`air`) and is intended strictly for MediaTek-to-MediaTek porting.

Automated, maximum-speed GitHub Actions workflow that ports the fixed **HyperOS 4 Base ROM** (`AIR.OS4.0.0.8.XONCNXM.A17PORT.zip`) to any compatible **MediaTek (MTK)** Xiaomi / Redmi / POCO device using your target device's Stock ROM, builds a validated sparse `super.img` with your chosen super partition size, and uploads it directly to **Gofile.io**.

## What It Does Automatically

1. **Downloads & unpacks the fixed HyperOS 4 Base ROM** (`AIR.OS4.0.0.8.XONCNXM.A17PORT.zip`) — automatically locates `super.img` or `payload.bin` in any nested directory and extracts:
   - `product.img`, `system.img`, `system_ext.img`, `mi_ext.img`
2. **Downloads & unpacks your target Stock ROM** (supports OTA `payload.bin` `.zip`, Fastboot `super.img` `.tgz`/`.zip`/`.7z`, or direct `super.img` from Direct URL, SourceForge, Google Drive, PixelDrain, MediaFire, Gofile, MEGA) and extracts:
   - `product.img`, `odm.img`, `odm_dlkm.img`, `vendor.img`, `vendor_dlkm.img`, `system_dlkm.img`
   - Auto-detects the Stock ROM's dynamic partition layout (`mediatek_dynamic_partitions` / `mtk_dynamic_partitions` / `main` / `qti_dynamic_partitions` / `xiaomi_dynamic_partitions`, Virtual A/B vs A-only).
3. **Patches Base `product.img`** (preserving full SELinux `file_contexts` & `fs_config` for EROFS and xattrs for EXT4):
   - Replaces `product/etc/displayconfig/display_id_*.xml` from Stock ROM.
   - Replaces the 4 core overlays in `product/overlay/` from Stock ROM:
     - `AospFrameworkResOverlay.apk`
     - `DevicesAndroidOverlay.apk`
     - `DevicesOverlay.apk`
     - `MiuiFrameworkResOverlay.apk`
   - Replaces `product/media/bootanimation*.zip` from Stock ROM.
   - Replaces Stock Camera (`product/priv-app/MiuiCamera` / camera app) from Stock ROM.
   - Renames `product/etc/device_features/air.xml` to `<device_codename>.xml` (without overwriting from stock) and updates in-place (no duplicate lines):
     - **Dolby**: sets all existing `dolby` `<bool>` flags to `true` or `false`.
     - **Battery Capacity**: updates `battery_capacity_typ` to your device's mAh value.
     - **FPS List**: rebuilds `<integer-array name="fpsList">` (and aligns `smart_fps_value`) to match your exact refresh rates (e.g., `60,90,120`).
     - **AOD**: toggles `support_aod` (and disables all `aod` flags when `false`).
   - Updates `ro.sf.lcd_density` (and adjacent density lines like `persist.miui.density_v2`) in `product/etc/build.prop`.
4. **Repacks `product.img` & Builds Sparse `super.img`**:
   - Combines Base (`product`, `system`, `system_ext`, `mi_ext`) + Stock (`vendor`, `odm`, `vendor_dlkm`, `odm_dlkm`, `system_dlkm`) into a sparse `super.img` sized to your chosen `super_size_gb` (reserving 4 MiB LP metadata and validating every sparse chunk header to prevent chunk size overflow).
5. **Uploads `super.img` to Gofile.io** via the lowest-latency benchmarked server using HTTP/1.1 + `tcp-nodelay`.

## How to Run

1. Open the **Actions** tab in this repository.
2. Select **HyperOS 4 Universal Port Builder**.
3. Click **Run workflow** and fill in your device parameters:

| Input | Description | Example |
| :--- | :--- | :--- |
| `stock_rom_url` | Direct/SF/GDrive/PixelDrain/MediaFire/Gofile link to your device's Stock ROM | `https://.../spring_global_images_...tgz` |
| `device_codename` | Target codename (renames `air.xml` -> `<codename>.xml`) | `spring` |
| `super_size_gb` | Super partition size in GB (`7`, `7.5`, `8`, `8.5`, `9`, `10`, `12`), exact bytes, or `auto` | `7` |
| `lcd_density` | Display LCD density for `product/etc/build.prop` | `420` |
| `fps_list` | Comma-separated supported refresh rates | `60,90,120` |
| `battery_capacity` | Battery capacity in mAh | `5000` |
| `dolby_support` | Enable Dolby flags in `<codename>.xml` | `true` / `false` |
| `aod_support` | Enable Always-On Display in `<codename>.xml` | `true` / `false` |
| `partition_layout` | Super layout (`auto` auto-detects from Stock ROM) | `auto` |
| `gofile_token` | Optional Gofile API token (or set `GOFILE_TOKEN` repo secret) | *(optional)* |

4. When the run finishes, grab the **Gofile Download Link** directly from the workflow **Summary** page!
