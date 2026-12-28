# RadClinic MRI Bridge (Windows) — v2.3

Standalone Windows desktop application connecting an **MRI scanner directly over LAN** to the **rad-assistant.uz Public MRI API v1** and a **Telegram group** (with **zero Telegram bot token stored on the clinic PC**!).

## What it does
1. **Direct MRI Auto-Pull (`C-FIND` + `C-GET` / `C-MOVE`, `v2.3`):** Automatically queries the MRI scanner (e.g., Siemens `10.34.14.5:104`, `AE: AWP190948`) every `30s`, verifies **study completion** with a 3-layer detector:
   - Ignores localizer-only scans (`num_series < min_series_count`, default `4`),
   - Resets stability timer whenever `num_series` or `num_instances` grows (never pulls in-progress exams!),
   - Triggers download only when stable for `study_settle_seconds` (`180s` default) **OR** when the next patient starts scanning (`30s` fast-finish).
   - Also includes **🔍 MRI ni tekshirish** and **📥 Bugungi MRT lar** (1-click manual pull) in the GUI.
2. **LAN DICOM Receiver (`C-STORE SCP`):** Still accepts direct pushes from MRI scanners (`AE Title`, `Port: 11115`), silently accepting `SR`/`PR`/`KO`/`OT` and rejecting CT/X-ray/US.
3. **Single upload → 2 GB Server Telegram Relay:** Uploads ONE single `.zip` (up to **2 GB**) to `POST /api/v1/mri/analyze`; the server delivers a formatted **Word (`.docx`) report** + **1 unsplit DICOM `.zip` (up to 2 GB)** directly to your Telegram group!
4. **Zero bot token on the clinic PC**, **Background System Tray (`X`)**, and **PBKDF2 password-locked `****` settings (`v2.2`)**.

## Quickstart
1. Copy `config.example.json` → `config.json`.
2. Install Python 3.10+, then run:
   ```powershell
   python -m venv .venv
   .\.venv\Scripts\pip.exe install -r requirements.txt
   ```
3. Run `START_RAD_CLINIC_BRIDGE.bat`, set your password (entered twice), configure MRI IP/AE/Port, API key, and Telegram Group ID, click **💾 Sozlamalarni saqlash**, then **▶ Serverni yoqish**.
