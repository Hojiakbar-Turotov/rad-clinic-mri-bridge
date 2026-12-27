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
from bridge.security import (
    MASK_PLACEHOLDER,
    MIN_PASSWORD_LEN,
    has_settings_password,
    set_settings_password_in_cfg,
    verify_settings_password,
)
from bridge.tray import TrayManager
from bridge.worker import process_completed_study
from bridge.zip_and_telegram import DEFAULT_TG_API_BASE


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
    data.setdefault("settings_password_salt", "")
    data.setdefault("settings_password_hash", "")
    return data


def save_cfg(data: dict[str, Any]) -> None:
    clean = dict(data)
    clean.pop("settings_password", None)
    CONFIG_PATH.write_text(json.dumps(clean, ensure_ascii=False, indent=2), encoding="utf-8")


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
        self.title("RadClinic MRI Bridge — DICOM → API → Telegram (v2.2)")
        self.geometry("780x700")
        self.cfg = load_cfg()
        self.receiver: DicomScpReceiver | None = None
        self._settings_locked = False
        self._tray_notified = False
        self.tray = TrayManager(
            on_show=lambda: self.after(0, self._restore_from_tray),
            on_exit=lambda: self.after(0, self._exit_from_tray),
            title="RadClinic MRI Bridge",
        )
        self.protocol("WM_DELETE_WINDOW", self._hide_to_tray)

        self._build_ui()
        self._log(f"🌐 Ushbu kompyuter LAN IP: {get_lan_ip()} (MRI qurilmasi sozlamasiga kiriting)")
        if not self.cfg.get("rad_api_key"):
            self._log("⏳ API kalit hali kiritilmagan — kalit sotib olingach kiritib, tizimni ishga tushiring.")

        if has_settings_password(self.cfg):
            self._set_locked(True)
            self._log("🔒 Sozlamalar parol bilan himoyalangan (****). Tahrirlash uchun parol kiriting.")
        else:
            self.after(150, self._first_run_password_setup)

    def _build_ui(self) -> None:
        pad = {"padx": 8, "pady": 4}
        top = ttk.LabelFrame(self, text="1. MRI tarmoq sozlamalari (DICOM C-STORE SCP)")
        top.pack(fill="x", padx=10, pady=6)

        ttk.Label(top, text=f"LAN IP: {get_lan_ip()}", font=("Segoe UI", 10, "bold")).grid(row=0, column=0, sticky="w", **pad)
        ttk.Label(top, text="AE Title:").grid(row=0, column=1, sticky="e", **pad)
        self.var_ae = tk.StringVar(value=str(self.cfg["ae_title"]))
        self.ent_ae = ttk.Entry(top, textvariable=self.var_ae, width=16)
        self.ent_ae.grid(row=0, column=2, **pad)
        ttk.Label(top, text="Port:").grid(row=0, column=3, sticky="e", **pad)
        self.var_port = tk.StringVar(value=str(self.cfg["port"]))
        self.ent_port = ttk.Entry(top, textvariable=self.var_port, width=8)
        self.ent_port.grid(row=0, column=4, **pad)

        ttk.Label(top, text="Kutish vaqti (soniya):").grid(row=1, column=0, sticky="e", **pad)
        self.var_idle = tk.StringVar(value=str(self.cfg["idle_timeout_seconds"]))
        self.ent_idle = ttk.Entry(top, textvariable=self.var_idle, width=8)
        self.ent_idle.grid(row=1, column=1, sticky="w", **pad)
        ttk.Label(top, text="MRT Organ:").grid(row=1, column=2, sticky="e", **pad)
        self.var_organ = tk.StringVar(value=str(self.cfg["organ"]))
        self.cmb_organ = ttk.Combobox(
            top,
            textvariable=self.var_organ,
            values=["auto", "brain", "spine", "joints", "abdomen", "pelvis", "other_mri"],
            width=14,
            state="readonly",
        )
        self.cmb_organ.grid(row=1, column=3, columnspan=2, sticky="w", **pad)

        api = ttk.LabelFrame(self, text="2. rad-assistant.uz API (xulosa olish uchun — sotib olingan kalit)")
        api.pack(fill="x", padx=10, pady=6)
        ttk.Label(api, text="API URL:").grid(row=0, column=0, sticky="e", **pad)
        self.var_api_url = tk.StringVar(value=str(self.cfg["rad_api_url"]))
        self.ent_api_url = ttk.Entry(api, textvariable=self.var_api_url, width=48)
        self.ent_api_url.grid(row=0, column=1, sticky="w", **pad)
        ttk.Label(api, text="API Key:").grid(row=1, column=0, sticky="e", **pad)
        self.var_api_key = tk.StringVar(value=str(self.cfg["rad_api_key"]))
        self.ent_api_key = ttk.Entry(api, textvariable=self.var_api_key, width=48)
        self.ent_api_key.grid(row=1, column=1, sticky="w", **pad)
        ttk.Button(api, text="🔑 API kalitni tekshirish", command=self._check_api).grid(row=1, column=2, **pad)

        tg = ttk.LabelFrame(self, text="3. Telegram guruh (Server orqali 2 GB gacha 1 ta yaxlit ZIP + Word .docx)")
        tg.pack(fill="x", padx=10, pady=6)
        ttk.Label(tg, text="Guruh ID:").grid(row=0, column=0, sticky="e", **pad)
        self.var_tg_group = tk.StringVar(value=str(self.cfg["telegram_group_id"]))
        self.ent_tg_group = ttk.Entry(tg, textvariable=self.var_tg_group, width=28)
        self.ent_tg_group.grid(row=0, column=1, sticky="w", **pad)
        ttk.Button(tg, text="✈️ Guruhni sinash", command=self._test_tg).grid(row=0, column=2, **pad)
        ttk.Label(
            tg,
            text="🔒 Bot token lokal kompyuterda saqlanmaydi — fayllar rad-assistant.uz serveri orqali yaxlit yuboriladi.",
        ).grid(row=1, column=0, columnspan=3, sticky="w", **pad)

        self.lbl_lock_status = ttk.Label(self, text="", font=("Segoe UI", 9, "bold"))
        self.lbl_lock_status.pack(fill="x", padx=12, pady=(2, 0))

        btns_row1 = ttk.Frame(self)
        btns_row1.pack(fill="x", padx=10, pady=(4, 2))
        self.btn_toggle = ttk.Button(btns_row1, text="▶ Serverni yoqish", command=self._toggle_server)
        self.btn_toggle.pack(side="left", padx=4)
        self.btn_unlock = ttk.Button(btns_row1, text="🔓 Tahrirlash (Parol)", command=self._toggle_lock)
        self.btn_unlock.pack(side="left", padx=4)
        self.btn_save = ttk.Button(btns_row1, text="💾 Sozlamalarni saqlash", command=self._save_and_lock)
        self.btn_save.pack(side="left", padx=4)
        self.btn_change_pw = ttk.Button(btns_row1, text="🔑 Parol", command=self._change_password)
        self.btn_change_pw.pack(side="left", padx=4)

        btns_row2 = ttk.Frame(self)
        btns_row2.pack(fill="x", padx=10, pady=(2, 6))
        ttk.Button(btns_row2, text="🔄 Mavjud papkani yuborish", command=self._process_existing_folder).pack(side="left", padx=4)
        ttk.Button(btns_row2, text="📂 Qabul qilingan papka", command=self._open_incoming).pack(side="left", padx=4)
        ttk.Button(btns_row2, text="⬇️ Fonga yashirish", command=self._hide_to_tray).pack(side="left", padx=4)

        log_box = ttk.LabelFrame(self, text="Jonli jurnal")
        log_box.pack(fill="both", expand=True, padx=10, pady=6)
        self.log_text = scrolledtext.ScrolledText(log_box, height=13, state="disabled", font=("Consolas", 9))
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

    def _center_modal(self, win: tk.Toplevel, width: int, height: int) -> None:
        win.update_idletasks()
        px = self.winfo_rootx()
        py = self.winfo_rooty()
        pw = max(self.winfo_width(), 400)
        ph = max(self.winfo_height(), 300)
        x = max(20, px + (pw - width) // 2)
        y = max(20, py + (ph - height) // 2)
        win.geometry(f"{width}x{height}+{x}+{y}")

    def _prompt_password_verify(self, title: str, prompt_text: str) -> bool:
        result = {"ok": False}
        win = tk.Toplevel(self)
        win.title(title)
        win.resizable(False, False)
        win.transient(self)
        win.grab_set()
        self._center_modal(win, 360, 150)

        ttk.Label(win, text=prompt_text, wraplength=320).pack(padx=16, pady=(14, 6), anchor="w")
        var_pw = tk.StringVar()
        ent = ttk.Entry(win, textvariable=var_pw, show="*", width=36)
        ent.pack(padx=16, pady=4, fill="x")
        ent.focus_set()

        def _submit(_event: Any = None) -> None:
            cand = var_pw.get()
            if verify_settings_password(
                cand,
                str(self.cfg.get("settings_password_salt") or ""),
                str(self.cfg.get("settings_password_hash") or ""),
            ):
                result["ok"] = True
                win.destroy()
            else:
                messagebox.showerror("Xato", "❌ Parol noto‘g‘ri!", parent=win)
                var_pw.set("")
                ent.focus_set()

        def _cancel() -> None:
            win.destroy()

        btn_row = ttk.Frame(win)
        btn_row.pack(pady=12)
        ttk.Button(btn_row, text="✅ Tasdiqlash", command=_submit).pack(side="left", padx=6)
        ttk.Button(btn_row, text="Bekor qilish", command=_cancel).pack(side="left", padx=6)
        win.bind("<Return>", _submit)
        win.bind("<Escape>", lambda _e: _cancel())
        win.protocol("WM_DELETE_WINDOW", _cancel)
        self.wait_window(win)
        return result["ok"]

    def _prompt_password_double_entry(self, title: str, allow_cancel: bool = True) -> str | None:
        result: dict[str, str | None] = {"pw": None}
        win = tk.Toplevel(self)
        win.title(title)
        win.resizable(False, False)
        win.transient(self)
        win.grab_set()
        self._center_modal(win, 380, 210)

        ttk.Label(
            win,
            text=f"Sozlamalarni himoyalash uchun parolni ikki marta kiriting (kamida {MIN_PASSWORD_LEN} belgi):",
            wraplength=340,
        ).pack(padx=16, pady=(12, 8), anchor="w")

        frm = ttk.Frame(win)
        frm.pack(padx=16, fill="x")
        ttk.Label(frm, text="Yangi parol:").grid(row=0, column=0, sticky="w", pady=4)
        var_p1 = tk.StringVar()
        ent_p1 = ttk.Entry(frm, textvariable=var_p1, show="*", width=26)
        ent_p1.grid(row=0, column=1, sticky="ew", padx=(8, 0), pady=4)
        ttk.Label(frm, text="Parolni takrorlang:").grid(row=1, column=0, sticky="w", pady=4)
        var_p2 = tk.StringVar()
        ent_p2 = ttk.Entry(frm, textvariable=var_p2, show="*", width=26)
        ent_p2.grid(row=1, column=1, sticky="ew", padx=(8, 0), pady=4)
        frm.columnconfigure(1, weight=1)
        ent_p1.focus_set()

        def _submit(_event: Any = None) -> None:
            p1 = var_p1.get()
            p2 = var_p2.get()
            if len(p1) < MIN_PASSWORD_LEN:
                messagebox.showwarning("Diqqat", f"Parol kamida {MIN_PASSWORD_LEN} ta belgidan iborat bo‘lishi kerak.", parent=win)
                ent_p1.focus_set()
                return
            if p1 != p2:
                messagebox.showerror("Xato", "❌ Kiritilgan ikkita parol bir-biriga mos emas!", parent=win)
                var_p2.set("")
                ent_p2.focus_set()
                return
            result["pw"] = p1
            win.destroy()

        def _cancel() -> None:
            if not allow_cancel:
                if not messagebox.askyesno("Chiqish", "Parol o‘rnatmasdan dasturni yopmoqchimisiz?", parent=win):
                    return
            result["pw"] = None
            win.destroy()

        btn_row = ttk.Frame(win)
        btn_row.pack(pady=14)
        ttk.Button(btn_row, text="🔐 Saqlash", command=_submit).pack(side="left", padx=6)
        ttk.Button(btn_row, text="Chiqish" if not allow_cancel else "Bekor qilish", command=_cancel).pack(side="left", padx=6)
        win.bind("<Return>", _submit)
        win.protocol("WM_DELETE_WINDOW", _cancel)
        self.wait_window(win)
        return result["pw"]

    def _first_run_password_setup(self) -> None:
        if has_settings_password(self.cfg):
            return
        pw = self._prompt_password_double_entry("🔐 Sozlamalar parolini o‘rnatish", allow_cancel=False)
        if not pw:
            self._force_exit()
            return
        set_settings_password_in_cfg(self.cfg, pw)
        save_cfg(self.cfg)
        self._log("🔐 Sozlamalar paroli muvaffaqiyatli o‘rnatildi (PBKDF2 shifrlangan).")
        if self.cfg.get("rad_api_key"):
            self._set_locked(True)
        else:
            self._set_locked(False)
            self._log("ℹ️ Sozlamalarni kiritib «Sozlamalarni saqlash» tugmasini bosing — saqlangach avtomatik **** qulflanadi.")

    def _set_locked(self, locked: bool) -> None:
        self._settings_locked = bool(locked)
        entries = (self.ent_ae, self.ent_port, self.ent_idle, self.ent_api_url, self.ent_api_key, self.ent_tg_group)
        if self._settings_locked:
            self.var_ae.set(MASK_PLACEHOLDER)
            self.var_port.set(MASK_PLACEHOLDER)
            self.var_idle.set(MASK_PLACEHOLDER)
            self.var_organ.set(MASK_PLACEHOLDER)
            self.var_api_url.set(MASK_PLACEHOLDER)
            self.var_api_key.set(MASK_PLACEHOLDER)
            self.var_tg_group.set(MASK_PLACEHOLDER)
            for ent in entries:
                ent.configure(state="readonly")
            self.ent_api_key.configure(show="*")
            self.cmb_organ.configure(state="disabled")
            self.btn_save.configure(state="disabled")
            self.btn_change_pw.configure(state="disabled")
            self.btn_unlock.configure(text="🔓 Tahrirlash (Parol)")
            self.lbl_lock_status.configure(
                text="🔒 Sozlamalar qulflangan (****) — tahrirlash uchun «Tahrirlash (Parol)» tugmasini bosing.",
                foreground="#0f4c81",
            )
        else:
            self.var_ae.set(str(self.cfg.get("ae_title") or "RAD_BRIDGE"))
            self.var_port.set(str(self.cfg.get("port") or 11112))
            self.var_idle.set(str(self.cfg.get("idle_timeout_seconds") or 45))
            self.var_organ.set(str(self.cfg.get("organ") or "auto"))
            self.var_api_url.set(str(self.cfg.get("rad_api_url") or "https://rad-assistant.uz"))
            self.var_api_key.set(str(self.cfg.get("rad_api_key") or ""))
            self.var_tg_group.set(str(self.cfg.get("telegram_group_id") or ""))
            for ent in entries:
                ent.configure(state="normal")
            self.ent_api_key.configure(show="")
            self.cmb_organ.configure(state="readonly")
            self.btn_save.configure(state="normal")
            self.btn_change_pw.configure(state="normal")
            self.btn_unlock.configure(text="🔒 Qulflash")
            self.lbl_lock_status.configure(
                text="🔓 Tahrirlash rejimi ochiq — «Sozlamalarni saqlash» bosilganda qayta **** qulflanadi.",
                foreground="#b45309",
            )

    def _toggle_lock(self) -> None:
        if self._settings_locked:
            if not has_settings_password(self.cfg):
                self._first_run_password_setup()
                return
            if self._prompt_password_verify("🔓 Sozlamalarni ochish", "Sozlamalarni ko‘rish va tahrirlash uchun parolni kiriting:"):
                self._set_locked(False)
                self._log("🔓 Sozlamalar tahrirlash uchun ochildi.")
        else:
            self._set_locked(True)
            self._log("🔒 Sozlamalar qayta qulflandi (****).")

    def _change_password(self) -> None:
        if self._settings_locked:
            return
        pw = self._prompt_password_double_entry("🔑 Parolni yangilash", allow_cancel=True)
        if not pw:
            return
        set_settings_password_in_cfg(self.cfg, pw)
        save_cfg(self.cfg)
        self._log("🔑 Sozlamalar paroli yangilandi.")

    def _read_ui_into_cfg(self) -> dict[str, Any]:
        """Return live effective config; NEVER reads '****' placeholders while locked."""
        if self._settings_locked:
            return dict(self.cfg)
        updated = dict(self.cfg)
        updated.update(
            {
                "ae_title": self.var_ae.get().strip() or "RAD_BRIDGE",
                "port": int(self.var_port.get().strip() or 11112),
                "idle_timeout_seconds": float(self.var_idle.get().strip() or 45),
                "organ": self.var_organ.get().strip() or "auto",
                "rad_api_url": self.var_api_url.get().strip() or "https://rad-assistant.uz",
                "rad_api_key": self.var_api_key.get().strip(),
                "telegram_bot_token": "",
                "telegram_group_id": self.var_tg_group.get().strip(),
                "max_tg_part_mb": 45.0,
            }
        )
        return updated

    def _get_effective_cfg(self) -> dict[str, Any]:
        return self._read_ui_into_cfg()

    def _save_and_lock(self) -> dict[str, Any]:
        if self._settings_locked:
            return dict(self.cfg)
        try:
            self.cfg = self._read_ui_into_cfg()
        except ValueError as exc:
            messagebox.showerror("Xato", f"Noto‘g‘ri raqamli qiymat: {exc}", parent=self)
            return dict(self.cfg)
        save_cfg(self.cfg)
        self._log("💾 Sozlamalar config.json ga saqlandi.")
        if has_settings_password(self.cfg):
            self._set_locked(True)
            self._log("🔒 Sozlamalar avtomatik qulflandi (****).")
        return dict(self.cfg)

    def _check_api(self) -> None:
        cfg = self._get_effective_cfg()
        threading.Thread(
            target=lambda: self._log(RadAssistantApiClient(cfg["rad_api_url"], cfg["rad_api_key"]).verify_key()[1]),
            daemon=True,
        ).start()

    def _test_tg(self) -> None:
        cfg = self._get_effective_cfg()

        def _go() -> None:
            ok, msg = RadAssistantApiClient(cfg["rad_api_url"], cfg["rad_api_key"]).test_telegram_group(cfg["telegram_group_id"])
            self._log(msg if ok else f"❌ {msg}")

        threading.Thread(target=_go, daemon=True).start()

    def _open_incoming(self) -> None:
        p = Path(self.cfg["incoming_dir"])
        p.mkdir(parents=True, exist_ok=True)
        if os.name == "nt":
            os.startfile(str(p))
        else:
            subprocess.Popen(["xdg-open", str(p)])

    def _process_existing_folder(self) -> None:
        cfg = self._get_effective_cfg()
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
                cfg = self._get_effective_cfg()
                if not self._settings_locked:
                    self.cfg = cfg
                    save_cfg(self.cfg)
                    if has_settings_password(self.cfg):
                        self._set_locked(True)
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

    def _hide_to_tray(self) -> None:
        if self.tray.start():
            self.withdraw()
            if not self._tray_notified:
                self._tray_notified = True
                self.tray.notify("Dastur fonda ishlamoqda. Ochish uchun soat yonidagi belgini bosing.")
            self._log("⬇️ Dastur fonga yashirildi (System Tray).")
        else:
            self.iconify()
            self._log("ℹ️ pystray mavjud emas — oyna pastga yig‘ildi (pip install pystray Pillow).")

    def _restore_from_tray(self) -> None:
        self.deiconify()
        self.lift()
        self.focus_force()

    def _exit_from_tray(self) -> None:
        self._restore_from_tray()
        if has_settings_password(self.cfg) and self._settings_locked:
            if not self._prompt_password_verify("🚪 Dasturdan chiqish", "Dasturdan to‘liq chiqish uchun parolni kiriting:"):
                return
        self._force_exit()

    def _force_exit(self) -> None:
        if self.receiver is not None:
            try:
                self.receiver.stop()
            except Exception:
                pass
            self.receiver = None
        self.tray.stop()
        self.destroy()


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
