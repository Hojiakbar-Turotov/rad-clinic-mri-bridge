from __future__ import annotations

import argparse
import json
import os
import socket
import subprocess
import sys
import threading
import time
import tkinter as tk
from pathlib import Path
from tkinter import filedialog, messagebox, scrolledtext, ttk
from typing import Any

ROOT_DIR = Path(__file__).resolve().parent
CONFIG_PATH = ROOT_DIR / "config.json"
EXAMPLE_PATH = ROOT_DIR / "config.example.json"

if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from bridge.api_client import RadAssistantApiClient
from bridge.dicom_scp import DicomScpReceiver
from bridge.worker import process_completed_study
from bridge.zip_and_telegram import DEFAULT_TG_API_BASE, send_test_message


def get_lan_ip() -> str:
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("8.8.8.8", 80))
        ip = s.getsockname()[0]
        s.close()
        return ip
    except Exception:
        return "127.0.0.1"


def load_cfg() -> dict[str, Any]:
    src = CONFIG_PATH if CONFIG_PATH.is_file() else EXAMPLE_PATH
    data: dict[str, Any] = {}
    if src.is_file():
        data = json.loads(src.read_text(encoding="utf-8-sig"))
    data.setdefault("ae_title", "RAD_BRIDGE")
    data.setdefault("port", 11112)
    data.setdefault("idle_timeout_seconds", 45)
    data.setdefault("incoming_dir", str(ROOT_DIR / "incoming"))
    data.setdefault("reject_ct", True)
    data.setdefault("organ", "auto")
    data.setdefault("languages", "en,uz,ru")
    data.setdefault("rad_api_url", "https://rad-assistant.uz")
    data.setdefault("rad_api_key", "")
    data.setdefault("telegram_bot_token", "")
    data.setdefault("telegram_group_id", "")
    data.setdefault("telegram_api_base", DEFAULT_TG_API_BASE)
    data.setdefault("max_tg_part_mb", 45)
    return data


def save_cfg(data: dict[str, Any]) -> None:
    CONFIG_PATH.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")


def run_headless() -> int:
    cfg = load_cfg()
    print(f"[BRIDGE] LAN IP: {get_lan_ip()} | AE Title: {cfg['ae_title']} | Port: {cfg['port']}", flush=True)
    ok_k, msg_k, _ = RadAssistantApiClient(cfg["rad_api_url"], cfg["rad_api_key"]).verify_key()
    print(f"[BRIDGE] API: {msg_k}", flush=True)
    if not ok_k:
        print("[BRIDGE] Kutish rejimida — DICOM fayllar qabul qilinadi va API kalit kiritilishini kutadi.", flush=True)

    receiver = DicomScpReceiver(
        port=int(cfg["port"]),
        ae_title=str(cfg["ae_title"]),
        incoming_dir=Path(cfg["incoming_dir"]),
        idle_timeout_seconds=float(cfg["idle_timeout_seconds"]),
        reject_ct=bool(cfg.get("reject_ct", True)),
        on_study_complete=lambda d, info: process_completed_study(d, info, load_cfg(), log_fn=lambda m: print(m, flush=True)),
        on_log=lambda m: print(m, flush=True),
    )
    receiver.start()
    try:
        while True:
            time.sleep(1.0)
    except KeyboardInterrupt:
        receiver.stop()
    return 0


class BridgeApp(tk.Tk):
    def __init__(self) -> None:
        super().__init__()
        self.title("RadClinic MRI Bridge — DICOM → API → Telegram")
        self.geometry("760x660")
        self.cfg = load_cfg()
        self.receiver: DicomScpReceiver | None = None
        self._build_ui()
        self._log(f"🌐 Ushbu kompyuter LAN IP: {get_lan_ip()} (MRI qurilmasi sozlamasiga kiriting)")
        if not self.cfg.get("rad_api_key"):
            self._log("⏳ API kalit hali kiritilmagan — kalit sotib olingach kiritib, tizimni ishga tushiring.")

    def _build_ui(self) -> None:
        pad = {"padx": 8, "pady": 4}
        top = ttk.LabelFrame(self, text="1. MRI tarmoq sozlamalari (DICOM C-STORE SCP)")
        top.pack(fill="x", padx=10, pady=6)

        ttk.Label(top, text=f"LAN IP: {get_lan_ip()}", font=("Segoe UI", 10, "bold")).grid(row=0, column=0, sticky="w", **pad)
        ttk.Label(top, text="AE Title:").grid(row=0, column=1, sticky="e", **pad)
        self.var_ae = tk.StringVar(value=str(self.cfg["ae_title"]))
        ttk.Entry(top, textvariable=self.var_ae, width=16).grid(row=0, column=2, **pad)
        ttk.Label(top, text="Port:").grid(row=0, column=3, sticky="e", **pad)
        self.var_port = tk.StringVar(value=str(self.cfg["port"]))
        ttk.Entry(top, textvariable=self.var_port, width=8).grid(row=0, column=4, **pad)

        ttk.Label(top, text="Kutish vaqti (soniya):").grid(row=1, column=0, sticky="e", **pad)
        self.var_idle = tk.StringVar(value=str(self.cfg["idle_timeout_seconds"]))
        ttk.Entry(top, textvariable=self.var_idle, width=8).grid(row=1, column=1, sticky="w", **pad)
        ttk.Label(top, text="MRT Organ:").grid(row=1, column=2, sticky="e", **pad)
        self.var_organ = tk.StringVar(value=str(self.cfg["organ"]))
        ttk.Combobox(top, textvariable=self.var_organ, values=["auto", "brain", "spine", "joints", "abdomen", "pelvis", "other_mri"], width=14, state="readonly").grid(row=1, column=3, columnspan=2, sticky="w", **pad)

        api = ttk.LabelFrame(self, text="2. rad-assistant.uz API (xulosa olish uchun — sotib olingan kalit)")
        api.pack(fill="x", padx=10, pady=6)
        ttk.Label(api, text="API URL:").grid(row=0, column=0, sticky="e", **pad)
        self.var_api_url = tk.StringVar(value=str(self.cfg["rad_api_url"]))
        ttk.Entry(api, textvariable=self.var_api_url, width=48).grid(row=0, column=1, sticky="w", **pad)
        ttk.Label(api, text="API Key:").grid(row=1, column=0, sticky="e", **pad)
        self.var_api_key = tk.StringVar(value=str(self.cfg["rad_api_key"]))
        ttk.Entry(api, textvariable=self.var_api_key, width=48, show="*").grid(row=1, column=1, sticky="w", **pad)
        ttk.Button(api, text="🔑 API kalitni tekshirish", command=self._check_api).grid(row=1, column=2, **pad)

        tg = ttk.LabelFrame(self, text="3. Telegram guruh (DICOM + xulosa, >50 MB avtomatik bo‘linadi)")
        tg.pack(fill="x", padx=10, pady=6)
        ttk.Label(tg, text="Bot Token:").grid(row=0, column=0, sticky="e", **pad)
        self.var_tg_token = tk.StringVar(value=str(self.cfg["telegram_bot_token"]))
        ttk.Entry(tg, textvariable=self.var_tg_token, width=48, show="*").grid(row=0, column=1, sticky="w", **pad)
        ttk.Label(tg, text="Guruh ID:").grid(row=1, column=0, sticky="e", **pad)
        self.var_tg_group = tk.StringVar(value=str(self.cfg["telegram_group_id"]))
        ttk.Entry(tg, textvariable=self.var_tg_group, width=28).grid(row=1, column=1, sticky="w", **pad)
        ttk.Button(tg, text="✈️ Guruhni sinash", command=self._test_tg).grid(row=1, column=2, **pad)
        ttk.Label(tg, text="Max ZIP qism (MB):").grid(row=2, column=0, sticky="e", **pad)
        self.var_part_mb = tk.StringVar(value=str(self.cfg["max_tg_part_mb"]))
        ttk.Entry(tg, textvariable=self.var_part_mb, width=8).grid(row=2, column=1, sticky="w", **pad)
        ttk.Label(tg, text="(Telegram cloud ≤ 45 MB · Word .docx yuboriladi)").grid(row=2, column=2, sticky="w", **pad)

        btns = ttk.Frame(self)
        btns.pack(fill="x", padx=10, pady=6)
        self.btn_toggle = ttk.Button(btns, text="▶ Serverni yoqish", command=self._toggle_server)
        self.btn_toggle.pack(side="left", padx=4)
        ttk.Button(btns, text="💾 Sozlamalarni saqlash", command=self._save_from_ui).pack(side="left", padx=4)
        ttk.Button(btns, text="🔄 Mavjud papkani yuborish", command=self._process_existing_folder).pack(side="left", padx=4)
        ttk.Button(btns, text="📂 Qabul qilingan papka", command=self._open_incoming).pack(side="left", padx=4)

        log_box = ttk.LabelFrame(self, text="Jonli jurnal")
        log_box.pack(fill="both", expand=True, padx=10, pady=6)
        self.log_text = scrolledtext.ScrolledText(log_box, height=14, state="disabled", font=("Consolas", 9))
        self.log_text.pack(fill="both", expand=True, padx=6, pady=6)

    def _log(self, msg: str) -> None:
        stamp = time.strftime("%H:%M:%S")
        line = f"[{stamp}] {msg}\n"

        def _append() -> None:
            self.log_text.configure(state="normal")
            self.log_text.insert("end", line)
            self.log_text.see("end")
            self.log_text.configure(state="disabled")

        self.after(0, _append)

    def _save_from_ui(self) -> dict[str, Any]:
        self.cfg.update(
            {
                "ae_title": self.var_ae.get().strip() or "RAD_BRIDGE",
                "port": int(self.var_port.get().strip() or 11112),
                "idle_timeout_seconds": float(self.var_idle.get().strip() or 25),
                "organ": self.var_organ.get().strip() or "auto",
                "rad_api_url": self.var_api_url.get().strip() or "https://rad-assistant.uz",
                "rad_api_key": self.var_api_key.get().strip(),
                "telegram_bot_token": self.var_tg_token.get().strip(),
                "telegram_group_id": self.var_tg_group.get().strip(),
                "max_tg_part_mb": float(self.var_part_mb.get().strip() or 45),
            }
        )
        save_cfg(self.cfg)
        self._log("💾 Sozlamalar config.json ga saqlandi.")
        return self.cfg

    def _check_api(self) -> None:
        cfg = self._save_from_ui()
        threading.Thread(
            target=lambda: self._log(RadAssistantApiClient(cfg["rad_api_url"], cfg["rad_api_key"]).verify_key()[1]),
            daemon=True,
        ).start()

    def _test_tg(self) -> None:
        cfg = self._save_from_ui()
        def _go() -> None:
            try:
                send_test_message(cfg["telegram_bot_token"], cfg["telegram_group_id"], telegram_api_base=cfg.get("telegram_api_base", DEFAULT_TG_API_BASE))
                self._log("✅ Telegram test xabari guruhga yuborildi!")
            except Exception as exc:
                self._log(f"❌ Telegram xatosi: {exc}")
        threading.Thread(target=_go, daemon=True).start()

    def _open_incoming(self) -> None:
        p = Path(self.cfg["incoming_dir"])
        p.mkdir(parents=True, exist_ok=True)
        if os.name == "nt":
            os.startfile(str(p))
        else:
            subprocess.Popen(["xdg-open", str(p)])

    def _process_existing_folder(self) -> None:
        cfg = self._save_from_ui()
        init_dir = Path(cfg["incoming_dir"])
        init_dir.mkdir(parents=True, exist_ok=True)
        chosen = filedialog.askdirectory(title="DICOM papkani tanlang", initialdir=str(init_dir))
        if not chosen:
            return
        study_dir = Path(chosen)
        files = [f for f in study_dir.rglob("*") if f.is_file() and f.suffix.lower() not in {".docx", ".doc", ".pdf", ".txt", ".json"}]
        if not files:
            self._log(f"⚠️ Tanlangan papkada DICOM fayl topilmadi: {study_dir}")
            return
        meta: dict[str, Any] = {"patient_id": study_dir.name, "patient_name": "UNKNOWN", "study_date": ""}
        try:
            import pydicom

            ds = pydicom.dcmread(str(files[0]), stop_before_pixels=True, force=True)
            meta = {
                "patient_id": str(getattr(ds, "PatientID", "") or study_dir.name),
                "patient_name": str(getattr(ds, "PatientName", "") or "UNKNOWN"),
                "study_date": str(getattr(ds, "StudyDate", "") or ""),
                "modality": str(getattr(ds, "Modality", "MR") or "MR"),
            }
        except Exception:
            pass
        info = {"study_uid": study_dir.name, "study_dir": study_dir, "file_count": len(files), "meta": meta}
        threading.Thread(
            target=process_completed_study,
            args=(study_dir, info, cfg),
            kwargs={"log_fn": self._log},
            daemon=True,
        ).start()

    def _toggle_server(self) -> None:
        if self.receiver is None:
            try:
                cfg = self._save_from_ui()
                self.receiver = DicomScpReceiver(
                    port=int(cfg["port"]),
                    ae_title=str(cfg["ae_title"]),
                    incoming_dir=Path(cfg["incoming_dir"]),
                    idle_timeout_seconds=float(cfg["idle_timeout_seconds"]),
                    reject_ct=bool(cfg.get("reject_ct", True)),
                    on_study_complete=lambda d, info: threading.Thread(
                        target=process_completed_study,
                        args=(d, info, load_cfg()),
                        kwargs={"log_fn": self._log},
                        daemon=True,
                    ).start(),
                    on_log=self._log,
                )
                self.receiver.start()
                self.btn_toggle.configure(text="⏹ Serverni to‘xtatish")
            except Exception as exc:
                messagebox.showerror("Xato", str(exc))
                self.receiver = None
        else:
            self.receiver.stop()
            self.receiver = None
            self.btn_toggle.configure(text="▶ Serverni yoqish")


def main() -> int:
    parser = argparse.ArgumentParser(description="RadClinic MRI Bridge (Windows DICOM SCP -> API -> Telegram)")
    parser.add_argument("--headless", action="store_true", help="Run without GUI window.")
    args = parser.parse_args()
    if args.headless:
        return run_headless()
    app = BridgeApp()
    app.mainloop()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
