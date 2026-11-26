# Changelog

All notable changes to **TimeForge** are documented in this file.

## [1.0.0] - 2026-11-26

First official production release of **TimeForge** for Windows 10 / 11 (64-bit), licensed under **GPL-3.0-or-later**.

### Highlights

- **< 1 Second Startup & -45% Leaner Bundle**
  - Switched default packaging to a pruned `--onedir` layout (`~34.7 MB` portable ZIP / `~78.6 MB` extracted, down from `60.3 MB` onefile / `143.6 MB` extracted), stripping `~65 MB` of unused Qt6/OpenGL/translation/AVIF/lxml binaries.
  - Full lazy-import pipeline across `main.py`, format handlers (`src/core/handlers`), workers, and hidden UI tabs (`CopyTab`, `ArchiveTab`, `BackupTab`), plus global QSS/font optimization — frozen `--help` dropped from `2,572 ms` to `~190 ms` and frozen `--smoke-test` from `3,558 ms` (`8,041 ms` AV spike) to `~927 ms`.
- **Dual-Track Time Rules & Rule Presets**
  - Independent rule configuration for **Created** and **Modified** timestamps (partial replace, shift, fixed time, work-hours random range, keep original, follow created + edit gap) with cross-year/cross-day edit-gap preservation.
  - 4 built-in presets plus persistent user-defined presets (`%LOCALAPPDATA%\TimeForge\presets.json`) and strict rule validation.
- **Digital Signature Protection & Atomic File Safety**
  - Detects and refuses to corrupt digitally signed PDFs (`/Perms`, `/Sig` — e.g. e-invoices and contracts) and signed Office OOXML documents (`_xmlsignatures`, `vbaSignature.bin`).
  - All format rewrites use sibling UUID temp files with atomic replacement and preserve/restore Windows `READONLY|HIDDEN|SYSTEM` attributes.
  - Hardened format handlers: multi-page TIFF & ICC preservation, PNG `tIME`/`tEXt`/`zTXt`/compressed `iTXt`, WebP `VP8X` alpha/ICC/animation preservation, JPEG `OffsetTime*` & UTC `GPSDateStamp`, extended XMP fields, OOXML `custom.xml` `vt:filetime` & streaming ZIP rewrite, MP4 UTC `©day` & HEIC/AVIF brand exclusion, plus symlink/NTFS junction, Zip Slip, UNC, and Windows reserved-name guards.
- **Responsive Batch UX, Search/Filter/Sort & Reporting**
  - Cooperative cancellation on long-running batch, copy, archive, and restore jobs (eliminating unsafe thread termination and live-mutation races).
  - Live filename search, status filter (`全部 / 含警告 / 失败`), column sorting, multi-row deletion, one-click retry for failed items, UTF-8-BOM CSV result export, one-click "打开输出目录", keyboard shortcuts, and `QSettings` persistence.
- **Backup Integrity & Lifecycle Management**
  - Stores per-file size and **SHA-256** checksums in backup manifests and verifies integrity during atomic restore.
  - Displays total backup storage usage, per-batch file details, and provides one-click pruning (`保留最近 N 份`) and orphan snapshot cleanup.
- **Windows Release Identity, Observability & CI/CD**
  - Embedded multi-size app icon (`16–256 px`), Windows PE `VersionInfo` (`1.0.0.0`), `PerMonitorV2` DPI + `longPathAware` manifest, single-instance guard, rotating UTF-8 logs (`%LOCALAPPDATA%\TimeForge\logs`), `faulthandler`, and friendly GUI crash dialog.
  - Added Inno Setup 6 installer script (`installer/TimeForge.iss`), automated `build_exe.ps1` (`-BuildInstaller`, `-OneFile`, `-SkipTests`, `SHA256SUMS.txt`), and GitHub Actions CI & tag-based Release pipelines (`.github/workflows/ci.yml`, `.github/workflows/release.yml`).
  - Verified by **63** automated tests covering core formats, safety regressions, real background worker E2E flows, adversarial inputs, and 1,000-row UI scale performance.
  - Licensed under **GNU General Public License v3.0 (`GPL-3.0-or-later`)** with full `LICENSE` and `THIRD_PARTY_LICENSES.txt` bundled.
