# RadClinic MRI Bridge (Windows)

Standalone Windows desktop application connecting an **MRI scanner directly over LAN (DICOM C-STORE SCP)** to the **rad-assistant.uz Public MRI API v1** and a **Telegram group**.

## What it does
1. **LAN DICOM Server (`C-STORE SCP`):** Receives MRI slices directly from the scanner (`AE Title: RAD_BRIDGE`, `Port: 11112`). Supports `C-ECHO` ping and automatically rejects CT (`Modality != MR`).
2. **Automatic per-patient splitting:** Groups incoming slices into separate folders by `StudyInstanceUID`.
3. **Transfer-complete detection:** When files stop arriving for `idle_timeout_seconds` (default `25s`), finalizes the study automatically.
4. **AI Report via `rad-assistant.uz` API:** Sends the study `.zip` to `POST /api/v1/mri/analyze` (**purchase-gated** — stays safely in standby mode until a valid `RAD_API_KEY` with credits is entered!).
5. **Smart >50 MB Telegram ZIP delivery:**
   - Under 45 MB → sends 1 `.zip` directly.
   - Over 50 MB → **automatically splits into valid standalone `part1_of_N.zip`, `part2_of_N.zip`, ...** (each ≤ 45 MB, openable directly on Windows/phone without WinRAR/7-Zip!).
   - Also supports a custom local `telegram-bot-api` server (`telegram_api_base`) for single files up to **2 GB**.

## Quickstart
1. Copy `config.example.json` → `config.json` (on this PC, `config.json` is already pre-filled with your Telegram bot token; leave `rad_api_key` empty until the client purchases a key!).
2. Enter the target **Telegram Group ID** (e.g. `-1001234567890`) in `config.json` or inside the GUI.
3. Run `START_RAD_CLINIC_BRIDGE.bat` and click **▶ Serverni yoqish**.
4. On the MRI scanner console, add destination: **IP = shown LAN IP**, **AE Title = `RAD_BRIDGE`**, **Port = `11112`**.
