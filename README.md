# RadClinic MRI Bridge (Windows) — v2.2

Standalone Windows desktop application connecting an **MRI scanner directly over LAN (DICOM C-STORE SCP)** to the **rad-assistant.uz Public MRI API v1** and a **Telegram group** (with **zero Telegram bot token stored on the clinic PC**!).

## What it does
1. **LAN DICOM Server (`C-STORE SCP`):** Receives MRI & Enhanced Multi-Frame MR slices directly from the scanner (`AE Title: RAD_BRIDGE`, `Port: 11112`). Silently accepts `SR`/`PR`/`KO`/`OT` helper objects and automatically rejects CT/X-ray/US (`Modality != MR`).
2. **Automatic per-patient splitting + dedup:** Groups incoming slices by `StudyInstanceUID`, waits `idle_timeout_seconds` (`45s` default) after transfer stops, and deduplicates late slices (15-min window) to avoid double charges.
3. **Single upload → 2 GB Server Telegram Relay:** Uploads ONE single `.zip` (up to **2 GB**) to `POST /api/v1/mri/analyze` with your purchased `rad_live_...` API key. The `rad-assistant.uz` server:
   - Generates the anonymized AI MRI report (`UZ` / `RU` / `EN`),
   - Builds and delivers a formatted **Word (`.docx`) report** + **1 single unsplit DICOM `.zip` (up to 2 GB)** directly to your Telegram group via the server's Local Bot API!
   - Also saves a local Word (`.docx`) copy inside the clinic's `incoming/<study>/` folder.
4. **Zero bot token on the clinic PC:** Only `rad_api_key` and `telegram_group_id` are needed locally!
5. **Background System Tray mode (`v2.2`):** Clicking **X** or **⬇️ Fonga yashirish** minimizes the app silently into the Windows System Tray (clock area) with no open console window (`pythonw.exe`). Right-click the `RA` tray icon to reopen or exit.
6. **Password-protected `****` settings lock (`v2.2`):** On first run, the app prompts you to set a password **twice** (stored as salted PBKDF2-HMAC-SHA256). Whenever settings are saved, all fields immediately lock and display `****` — unlocking to edit or fully exiting from the tray requires the password.

## Quickstart
1. Copy `config.example.json` → `config.json`.
2. Install Python 3.10+ (check **"Add python.exe to PATH"**), then run:
   ```powershell
   python -m venv .venv
   .\.venv\Scripts\pip.exe install -r requirements.txt
   ```
3. Open Windows Firewall TCP port `11112` (or your chosen port) and run `START_RAD_CLINIC_BRIDGE.bat`.
4. Set your settings password (entered twice). Enter your purchased **API Key** (`rad_live_...`) and **Telegram Group ID** (`-100...`), click **✈️ Guruhni sinash**, **💾 Sozlamalarni saqlash** (locks all fields to `****`), then **▶ Serverni yoqish**.
5. On the MRI scanner console, add destination: **IP = shown LAN IP**, **AE Title = `RAD_BRIDGE`**, **Port = `11112`**.
