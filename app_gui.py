from __future__ import annotations

import argparse
import ctypes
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
STATE_PATH = ROOT_DIR / "processed_studies.json"

if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from bridge.api_client import RadAssistantApiClient
from bridge.dicom_pull import (
    MriAutoPuller,
    query_mri_studies,
    retrieve_study_cget,
    retrieve_study_cmove,
    test_mri_connection,
)
from bridge.dicom_scp import DicomScpReceiver
from bridge.security import (
    MASK_PLACEHOLDER,
    MIN_PASSWORD_LEN,
    has_settings_password,
    set_settings_password_in_cfg,
    verify_settings_password,
)
from bridge.tray import TrayManager, create_tray_icon_image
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
    data.setdefault("port", 11115)
    data.setdefault("idle_timeout_seconds", 45)
    data.setdefault("incoming_dir", str(ROOT_DIR / "incoming"))
    data.setdefault("reject_ct", True)
    data.setdefault("organ", "auto")
    data.setdefault("languages", "en,uz,ru")
    data.setdefault("rad_api_url", "https://api.rad-assistant.uz")
    data.setdefault("rad_api_key", "")
    data.setdefault("telegram_bot_token", "")
    data.setdefault("telegram_group_id", "")
    data.setdefault("telegram_api_base", DEFAULT_TG_API_BASE)
    data.setdefault("max_tg_part_mb", 45)
    data.setdefault("auto_pull_enabled", True)
    data.setdefault("mri_host", "")
    data.setdefault("mri_port", 104)
    data.setdefault("mri_ae_title", "")
    data.setdefault("retrieve_mode", "C-MOVE")
    data.setdefault("poll_interval_seconds", 30)
    data.setdefault("study_settle_seconds", 900)
    data.setdefault("fast_finish_seconds", 180)
    data.setdefault("max_auto_repulls", 0)
    data.setdefault("min_series_count", 4)
    data.setdefault("pull_existing_on_start", False)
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

    def _on_done(d: Path, info: dict[str, Any]) -> None:
        process_completed_study(d, info, load_cfg(), log_fn=lambda m: print(m, flush=True))

    receiver = DicomScpReceiver(
        port=int(cfg["port"]),
        ae_title=str(cfg["ae_title"]),
        incoming_dir=Path(cfg["incoming_dir"]),
        idle_timeout_seconds=float(cfg["idle_timeout_seconds"]),
        reject_ct=bool(cfg.get("reject_ct", True)),
        on_study_complete=_on_done,
        on_log=lambda m: print(m, flush=True),
    )
    receiver.start()

    puller: MriAutoPuller | None = None
    if cfg.get("auto_pull_enabled", True) and str(cfg.get("mri_host") or "").strip():
        puller = MriAutoPuller(
            get_cfg=load_cfg,
            on_study_ready=_on_done,
            on_log=lambda m: print(m, flush=True),
            state_path=STATE_PATH,
            on_cmove_begin=receiver.begin_cmove_pull,
            on_cmove_end=receiver.end_cmove_pull,
        )
        puller.start()

    try:
        while True:
            time.sleep(1.0)
    except KeyboardInterrupt:
        if puller:
            puller.stop()
        receiver.stop()
    return 0


class BridgeApp(tk.Tk):
    def __init__(self) -> None:
        super().__init__()
        self.title("RadClinic MRI Bridge — DICOM → API → Telegram (v2.6.0)")
        self.geometry("840x900")
        self._win_icon_photo: Any = None
        try:
            from PIL import ImageTk

            self._win_icon_photo = ImageTk.PhotoImage(create_tray_icon_image())
            self.iconphoto(True, self._win_icon_photo)
        except Exception:
            pass
        self.cfg = load_cfg()
        self.receiver: DicomScpReceiver | None = None
        self.puller: MriAutoPuller | None = None
        self._settings_locked = False
        self._tray_notified = False
        self._prog_active = False
        self._prog_started_ts = 0.0
        self._prog_pulse = False
        self._prog_last_pct = 0
        self._prog_done_reset_ts = 0.0
        self._latest_study_snapshot: dict[str, Any] | None = None
        self._show_evt_handle = _create_show_event()
        self.tray = TrayManager(
            on_show=lambda: self.after(0, self._restore_from_tray),
            on_exit=lambda: self.after(0, self._exit_from_tray),
            title="RadClinic MRI Bridge",
        )
        self.protocol("WM_DELETE_WINDOW", self._hide_to_tray)

        self._build_ui()
        self.after(200, self.tray.start)
        self.after(500, self._poll_show_event)
        self.after(1000, self._tick_progress_clock)
        self._log(f"🌐 Ushbu kompyuter LAN IP: {get_lan_ip()} (MRI qurilmasi sozlamasiga kiriting)")
        if not self.cfg.get("rad_api_key"):
            self._log("⏳ API kalit hali kiritilmagan — kalit sotib olingach kiritib, tizimni ishga tushiring.")

        if has_settings_password(self.cfg):
            self._set_locked(True)
            self._log("🔒 Sozlamalar parol bilan himoyalangan (****). Tahrirlash uchun parol kiriting.")
            self.after(400, self._auto_start_on_launch)
        else:
            self.after(150, self._first_run_password_setup)

    def _auto_start_on_launch(self) -> None:
        if self.receiver is None:
            self._log("🚀 Server va MRI avto-monitoring avtomatik ishga tushirilmoqda...")
            self._toggle_server()

    def _build_ui(self) -> None:
        pad = {"padx": 6, "pady": 4}

        top = ttk.LabelFrame(self, text="1. MRI tarmoq qabul qilgichi (DICOM C-STORE SCP)")
        top.pack(fill="x", padx=10, pady=5)
        ttk.Label(top, text=f"LAN IP: {get_lan_ip()}", font=("Segoe UI", 10, "bold")).grid(row=0, column=0, sticky="w", **pad)
        ttk.Label(top, text="AE Title:").grid(row=0, column=1, sticky="e", **pad)
        self.var_ae = tk.StringVar(value=str(self.cfg["ae_title"]))
        self.ent_ae = ttk.Entry(top, textvariable=self.var_ae, width=15)
        self.ent_ae.grid(row=0, column=2, **pad)
        ttk.Label(top, text="Port:").grid(row=0, column=3, sticky="e", **pad)
        self.var_port = tk.StringVar(value=str(self.cfg["port"]))
        self.ent_port = ttk.Entry(top, textvariable=self.var_port, width=8)
        self.ent_port.grid(row=0, column=4, **pad)

        ttk.Label(top, text="Kutish (soniya):").grid(row=1, column=0, sticky="e", **pad)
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

        pull = ttk.LabelFrame(self, text="2. MRI qurilmasidan avto-olish (C-FIND + C-GET / C-MOVE)")
        pull.pack(fill="x", padx=10, pady=5)
        ttk.Label(pull, text="MRI IP:").grid(row=0, column=0, sticky="e", **pad)
        self.var_mri_host = tk.StringVar(value=str(self.cfg["mri_host"]))
        self.ent_mri_host = ttk.Entry(pull, textvariable=self.var_mri_host, width=16)
        self.ent_mri_host.grid(row=0, column=1, sticky="w", **pad)
        ttk.Label(pull, text="Port:").grid(row=0, column=2, sticky="e", **pad)
        self.var_mri_port = tk.StringVar(value=str(self.cfg["mri_port"]))
        self.ent_mri_port = ttk.Entry(pull, textvariable=self.var_mri_port, width=7)
        self.ent_mri_port.grid(row=0, column=3, sticky="w", **pad)
        ttk.Label(pull, text="MRI AE:").grid(row=0, column=4, sticky="e", **pad)
        self.var_mri_ae = tk.StringVar(value=str(self.cfg["mri_ae_title"]))
        self.ent_mri_ae = ttk.Entry(pull, textvariable=self.var_mri_ae, width=14)
        self.ent_mri_ae.grid(row=0, column=5, sticky="w", **pad)

        ttk.Label(pull, text="Usul:").grid(row=1, column=0, sticky="e", **pad)
        self.var_ret_mode = tk.StringVar(value=str(self.cfg["retrieve_mode"]))
        self.cmb_ret_mode = ttk.Combobox(pull, textvariable=self.var_ret_mode, values=["C-GET", "C-MOVE"], width=10, state="readonly")
        self.cmb_ret_mode.grid(row=1, column=1, sticky="w", **pad)
        ttk.Label(pull, text="Yakunlash (s):").grid(row=1, column=2, sticky="e", **pad)
        self.var_settle = tk.StringVar(value=str(self.cfg["study_settle_seconds"]))
        self.ent_settle = ttk.Entry(pull, textvariable=self.var_settle, width=7)
        self.ent_settle.grid(row=1, column=3, sticky="w", **pad)
        ttk.Label(pull, text="Min seriya:").grid(row=1, column=4, sticky="e", **pad)
        self.var_min_ser = tk.StringVar(value=str(self.cfg["min_series_count"]))
        self.ent_min_ser = ttk.Entry(pull, textvariable=self.var_min_ser, width=6)
        self.ent_min_ser.grid(row=1, column=5, sticky="w", **pad)

        self.var_auto_pull = tk.BooleanVar(value=bool(self.cfg.get("auto_pull_enabled", True)))
        self.chk_auto_pull = ttk.Checkbutton(pull, text="Avto-olish yoqiq (tekshiruv yakunlangach)", variable=self.var_auto_pull)
        self.chk_auto_pull.grid(row=2, column=0, columnspan=3, sticky="w", **pad)
        ttk.Button(pull, text="🔍 MRI ni tekshirish", command=self._check_mri).grid(row=2, column=3, columnspan=2, sticky="e", **pad)
        ttk.Button(pull, text="📥 Bugungi MRT lar", command=self._open_today_mri_picker).grid(row=2, column=5, sticky="w", **pad)

        api = ttk.LabelFrame(self, text="3. rad-assistant.uz API (xulosa olish uchun — sotib olingan kalit)")
        api.pack(fill="x", padx=10, pady=5)
        ttk.Label(api, text="API URL:").grid(row=0, column=0, sticky="e", **pad)
        self.var_api_url = tk.StringVar(value=str(self.cfg["rad_api_url"]))
        self.ent_api_url = ttk.Entry(api, textvariable=self.var_api_url, width=48)
        self.ent_api_url.grid(row=0, column=1, sticky="w", **pad)
        ttk.Label(api, text="API Key:").grid(row=1, column=0, sticky="e", **pad)
        self.var_api_key = tk.StringVar(value=str(self.cfg["rad_api_key"]))
        self.ent_api_key = ttk.Entry(api, textvariable=self.var_api_key, width=48)
        self.ent_api_key.grid(row=1, column=1, sticky="w", **pad)
        ttk.Button(api, text="🔑 API kalitni tekshirish", command=self._check_api).grid(row=1, column=2, **pad)

        tg = ttk.LabelFrame(self, text="4. Telegram guruh (Server orqali 2 GB gacha 1 ta yaxlit ZIP + Word .docx)")
        tg.pack(fill="x", padx=10, pady=5)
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
        btns_row2.pack(fill="x", padx=10, pady=(2, 5))
        ttk.Button(btns_row2, text="🔄 Mavjud papkani yuborish", command=self._process_existing_folder).pack(side="left", padx=4)
        ttk.Button(btns_row2, text="📂 Qabul qilingan papka", command=self._open_incoming).pack(side="left", padx=4)
        ttk.Button(btns_row2, text="⬇️ Fonga yashirish", command=self._hide_to_tray).pack(side="left", padx=4)

        active_box = ttk.LabelFrame(self, text="🩺 Hozirgi MRT tekshiruvi (Tezkor yuborish)")
        active_box.pack(fill="x", padx=10, pady=(2, 4))
        active_left = ttk.Frame(active_box)
        active_left.pack(side="left", fill="x", expand=True, padx=8, pady=6)
        self.lbl_active_patient = ttk.Label(
            active_left,
            text="🟢 Hozir faol MRT tekshiruvi kutilmoqda...",
            font=("Segoe UI", 9, "bold"),
        )
        self.lbl_active_patient.pack(anchor="w")
        self.lbl_active_detail = ttk.Label(
            active_left,
            text="Tekshiruv tugasa 15 daq barqarorlikdan so‘ng (yoki keyingi bemor kirsa 3 daq) avtomatik olinadi.",
            font=("Segoe UI", 8),
            foreground="#475569",
        )
        self.lbl_active_detail.pack(anchor="w", pady=(1, 0))
        self.btn_send_now = ttk.Button(
            active_box,
            text="✅ Tekshiruv tugadi — Hozir yuborish",
            command=self._send_active_study_now,
            state="disabled",
        )
        self.btn_send_now.pack(side="right", padx=8, pady=6)

        prog_box = ttk.LabelFrame(self, text="Jarayon holati")
        prog_box.pack(fill="x", padx=10, pady=(2, 4))
        prog_top = ttk.Frame(prog_box)
        prog_top.pack(fill="x", padx=8, pady=(4, 2))
        self.lbl_prog_pct = ttk.Label(prog_top, text="0%", font=("Segoe UI", 10, "bold"), foreground="#0284c7", width=6)
        self.lbl_prog_pct.pack(side="left")
        self.lbl_prog_stage = ttk.Label(prog_top, text="🟢 Kutish rejimida — MRI monitoring faol", font=("Segoe UI", 9))
        self.lbl_prog_stage.pack(side="left", fill="x", expand=True, padx=(4, 8))
        self.lbl_prog_heartbeat = ttk.Label(prog_top, text="● Monitoring faol", font=("Segoe UI", 9, "bold"), foreground="#16a34a")
        self.lbl_prog_heartbeat.pack(side="right")
        self.progress_bar = ttk.Progressbar(prog_box, orient="horizontal", mode="determinate", maximum=100, value=0)
        self.progress_bar.pack(fill="x", padx=8, pady=(2, 6))

        log_box = ttk.LabelFrame(self, text="Jonli jurnal")
        log_box.pack(fill="both", expand=True, padx=10, pady=5)
        self.log_text = scrolledtext.ScrolledText(log_box, height=8, state="disabled", font=("Consolas", 9))
        self.log_text.pack(fill="both", expand=True, padx=6, pady=6)

    def _on_active_study_update(self, snap: dict[str, Any] | None) -> None:
        def _apply() -> None:
            self._latest_study_snapshot = snap
            if not snap:
                self.lbl_active_patient.configure(text="🟢 Hozir faol MRT tekshiruvi kutilmoqda...")
                self.lbl_active_detail.configure(
                    text="Tekshiruv tugasa 15 daq barqarorlikdan so‘ng (yoki keyingi bemor kirsa 3 daq) avtomatik olinadi.",
                    foreground="#475569",
                )
                self.btn_send_now.configure(state="disabled")
                return
            name = str(snap.get("patient_name") or "").strip()
            pid = str(snap.get("patient_id") or "").strip()
            desc = str(snap.get("study_desc") or "MRT").strip()
            diag = int(snap.get("diagnostic_mr_series") or 0)
            ns = int(snap.get("num_series") or 0)
            mr_ni = int(snap.get("mr_instances") or 0)
            stable = int(snap.get("stable_seconds") or 0)
            target = int(snap.get("target_settle_seconds") or 900)
            newer = bool(snap.get("newer_patient_active"))
            status = str(snap.get("status") or "")
            pulled_diag = int(snap.get("pulled_diag_series") or 0)

            self.lbl_active_patient.configure(text=f"👤 {name or pid} ({pid}) — {desc}")
            if status == "scanning":
                detail = f"🔄 Skan davom etmoqda: {diag} diagnostik / {ns} jami seriya ({mr_ni} fayl)"
                color = "#0284c7"
                btn_state = "normal"
            elif status == "waiting_settle":
                rem = max(0, target - stable)
                why = "keyingi bemor boshlandi" if newer else f"{max(1, target // 60)} daq himoya"
                detail = (
                    f"⏳ Barqaror: {stable // 60}m {stable % 60:02d}s · "
                    f"Avto-olishgacha ~{rem // 60}m {rem % 60:02d}s ({why}) · {diag} seriya"
                )
                color = "#b45309"
                btn_state = "normal"
            elif status == "pulling":
                detail = f"📤 MRI dan yuklanmoqda... ({diag} diagnostik seriya)"
                color = "#0284c7"
                btn_state = "disabled"
            elif status == "done_with_new_series":
                detail = f"⚠️ Yangi seriyalar qo‘shildi ({pulled_diag} → {diag}) — to‘liq qayta yuborish uchun tugmani bosing!"
                color = "#dc2626"
                btn_state = "normal"
            elif status == "done":
                detail = f"✅ Yuborilgan ({diag} diagnostik seriya, {mr_ni} fayl) — kerak bo‘lsa qayta yuborish mumkin"
                color = "#15803d"
                btn_state = "normal"
            elif status == "failed":
                detail = f"❌ Oxirgi yuklashda xato — qayta yuborish uchun tugmani bosing ({diag} seriya)"
                color = "#dc2626"
                btn_state = "normal"
            else:
                detail = f"ℹ️ {diag} diagnostik / {ns} jami seriya ({mr_ni} fayl)"
                color = "#475569"
                btn_state = "normal"

            self.lbl_active_detail.configure(text=detail, foreground=color)
            self.btn_send_now.configure(state=btn_state)

        self.after(0, _apply)

    def _send_active_study_now(self) -> None:
        snap = self._latest_study_snapshot
        if not snap:
            return
        st = snap.get("raw_study")
        if not isinstance(st, dict) or not st.get("study_uid"):
            return
        self._trigger_manual_pull(st, confirm_prompt=True)

    def _trigger_manual_pull(self, st: dict[str, Any], *, confirm_prompt: bool = False) -> None:
        cfg = self._get_effective_cfg()
        uid = str(st.get("study_uid") or "").strip()
        if not uid:
            return
        pid = str(st.get("patient_id") or uid[-8:])
        pname = str(st.get("patient_name") or pid)
        diag_ns = int(st.get("diagnostic_mr_series") or st.get("num_series") or 0)
        if confirm_prompt:
            if not messagebox.askyesno(
                "Tekshiruvni hozir yuborish",
                f"{pname} ({pid})\n"
                f"Diagnostik seriyalar: {diag_ns} ta\n\n"
                "Tekshiruv to‘liq yakunlanganiga ishonchingiz komilmi?\n"
                "Hozir yuklab olib, AI xulosa tayyorlashga yuborilsinmi?",
                parent=self,
            ):
                return

        mode = str(cfg.get("retrieve_mode") or "C-MOVE").strip().upper()
        if mode == "C-MOVE" and self.receiver is None:
            self._toggle_server()
        if mode == "C-MOVE" and self.receiver is not None:
            self.receiver.allow_study_repull(uid)
        if self.puller is not None:
            self.puller.tracker.mark_pulling(uid, st)

        def _check_cmove_idle() -> None:
            if (
                self.receiver is not None
                and self.receiver.tracker.active_count() == 0
                and self._prog_active
                and self._prog_last_pct <= 30
            ):
                self._prog_active = False
                self._prog_last_pct = 0
                self._prog_done_reset_ts = 0.0
                self.progress_bar["value"] = 0
                self.lbl_prog_pct.configure(text="0%", foreground="#0284c7")
                self.lbl_prog_stage.configure(text="🟢 Kutish rejimida — MRI monitoring faol")
                self.lbl_prog_heartbeat.configure(text="● Monitoring faol", foreground="#16a34a")

        def _do_pull() -> None:
            try:
                if mode == "C-MOVE":
                    self._log(f"📥 Qo‘lda C-MOVE so‘ralmoqda ({pid})...")
                    self._set_progress(5, f"📤 C-MOVE so‘ralmoqda ({pid})...")
                    ok = False
                    msg = ""
                    if self.receiver is not None:
                        self.receiver.begin_cmove_pull(uid)
                    try:
                        ok, msg = retrieve_study_cmove(
                            cfg["mri_host"],
                            int(cfg["mri_port"]),
                            cfg["mri_ae_title"],
                            cfg["ae_title"],
                            cfg["ae_title"],
                            uid,
                            on_log=self._log,
                            on_progress=self._set_progress,
                        )
                    finally:
                        if self.receiver is not None:
                            self.receiver.end_cmove_pull(uid, ok)
                    self._log(msg if ok else f"❌ {msg}")
                    if not ok:
                        if self.puller is not None:
                            self.puller.tracker.mark_failed(uid, msg)
                        self._set_progress(0, f"❌ {msg[:80]}")
                    else:
                        if self.puller is not None:
                            self.puller.tracker.mark_done(uid, st)
                        self.after(3500, _check_cmove_idle)
                else:
                    self._log(f"📥 Qo‘lda yuklanmoqda ({pid})...")
                    self._set_progress(5, f"📥 C-GET yuklanmoqda ({pid})...")
                    res = retrieve_study_cget(
                        cfg["mri_host"],
                        int(cfg["mri_port"]),
                        cfg["mri_ae_title"],
                        cfg["ae_title"],
                        uid,
                        Path(cfg["incoming_dir"]),
                        reject_ct=bool(cfg.get("reject_ct", True)),
                        on_log=self._log,
                        on_progress=self._set_progress,
                    )
                    if res.get("ok"):
                        merged_meta = dict(st)
                        merged_meta.update(res.get("meta") or {})
                        if self.puller is not None:
                            self.puller.tracker.mark_done(uid, merged_meta)
                        info = {
                            "study_uid": uid,
                            "study_dir": res["study_dir"],
                            "file_count": res["file_count"],
                            "meta": merged_meta,
                        }
                        process_completed_study(
                            res["study_dir"],
                            info,
                            cfg,
                            log_fn=self._log,
                            on_progress=self._set_progress,
                        )
                    else:
                        err_txt = str(res.get("error") or "C-GET bo‘sh")
                        if self.puller is not None:
                            self.puller.tracker.mark_failed(uid, err_txt)
                        self._log(f"❌ C-GET bo‘sh ({pid}): {err_txt}")
                        self._set_progress(0, f"❌ C-GET bo‘sh ({pid})")
            except Exception as exc:
                if self.puller is not None:
                    self.puller.tracker.mark_failed(uid, str(exc))
                self._log(f"❌ Yuklash xatosi ({pid}): {exc}")
                self._set_progress(0, f"❌ Yuklash xatosi ({pid})")

        threading.Thread(target=_do_pull, daemon=True).start()

    def _set_progress(self, pct: int, text: str) -> None:
        clamped = max(0, min(100, int(pct)))
        msg = str(text or "")

        def _apply() -> None:
            now = time.monotonic()
            self.progress_bar["value"] = clamped
            self.lbl_prog_pct.configure(text=f"{clamped}%")
            if msg:
                self.lbl_prog_stage.configure(text=msg)
            is_terminal = clamped >= 100 or (clamped == 0 and any(ch in msg for ch in ("❌", "⚠️", "Kutish")))
            if is_terminal:
                self._prog_active = False
                self._prog_last_pct = clamped
                self._prog_done_reset_ts = now + (12.0 if clamped >= 100 else 0.0)
                if clamped >= 100:
                    self.lbl_prog_pct.configure(foreground="#16a34a")
                    self.lbl_prog_heartbeat.configure(text="● Yakunlandi", foreground="#16a34a")
                elif "❌" in msg:
                    self.lbl_prog_pct.configure(foreground="#dc2626")
                    self.lbl_prog_heartbeat.configure(text="● Xato", foreground="#dc2626")
                else:
                    self.lbl_prog_pct.configure(foreground="#0284c7")
                    self.lbl_prog_heartbeat.configure(text="● Kutish rejimi", foreground="#0284c7")
            else:
                if not self._prog_active or clamped < self._prog_last_pct - 20:
                    self._prog_started_ts = now
                self._prog_active = True
                self._prog_last_pct = clamped
                self._prog_done_reset_ts = 0.0
                self.lbl_prog_pct.configure(foreground="#0284c7")
                self._render_active_heartbeat(now)

        self.after(0, _apply)

    def _render_active_heartbeat(self, now: float) -> None:
        elapsed = max(0, int(now - self._prog_started_ts))
        mm, ss = divmod(elapsed, 60)
        dot = "●" if self._prog_pulse else "○"
        self.lbl_prog_heartbeat.configure(text=f"{dot} Faol · ⏱ {mm:02d}:{ss:02d}", foreground="#0284c7")

    def _tick_progress_clock(self) -> None:
        now = time.monotonic()
        self._prog_pulse = not self._prog_pulse
        if self._prog_active:
            self._render_active_heartbeat(now)
        elif self._prog_done_reset_ts and now >= self._prog_done_reset_ts:
            self._prog_done_reset_ts = 0.0
            self.progress_bar["value"] = 0
            self.lbl_prog_pct.configure(text="0%", foreground="#0284c7")
            self.lbl_prog_stage.configure(text="🟢 Kutish rejimida — MRI monitoring faol")
            self.lbl_prog_heartbeat.configure(text="● Monitoring faol", foreground="#16a34a")
        elif not self._prog_done_reset_ts:
            if self.receiver is not None:
                dot = "●" if self._prog_pulse else "○"
                self.lbl_prog_heartbeat.configure(text=f"{dot} Monitoring faol", foreground="#16a34a")
            else:
                self.lbl_prog_heartbeat.configure(text="● To‘xtatilgan", foreground="#64748b")
        self.after(1000, self._tick_progress_clock)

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
        entries = (
            self.ent_ae,
            self.ent_port,
            self.ent_idle,
            self.ent_mri_host,
            self.ent_mri_port,
            self.ent_mri_ae,
            self.ent_settle,
            self.ent_min_ser,
            self.ent_api_url,
            self.ent_api_key,
            self.ent_tg_group,
        )
        if self._settings_locked:
            self.var_ae.set(MASK_PLACEHOLDER)
            self.var_port.set(MASK_PLACEHOLDER)
            self.var_idle.set(MASK_PLACEHOLDER)
            self.var_organ.set(MASK_PLACEHOLDER)
            self.var_mri_host.set(MASK_PLACEHOLDER)
            self.var_mri_port.set(MASK_PLACEHOLDER)
            self.var_mri_ae.set(MASK_PLACEHOLDER)
            self.var_ret_mode.set(MASK_PLACEHOLDER)
            self.var_settle.set(MASK_PLACEHOLDER)
            self.var_min_ser.set(MASK_PLACEHOLDER)
            self.var_api_url.set(MASK_PLACEHOLDER)
            self.var_api_key.set(MASK_PLACEHOLDER)
            self.var_tg_group.set(MASK_PLACEHOLDER)
            for ent in entries:
                ent.configure(state="readonly")
            self.ent_api_key.configure(show="*")
            self.cmb_organ.configure(state="disabled")
            self.cmb_ret_mode.configure(state="disabled")
            self.chk_auto_pull.configure(state="disabled")
            self.btn_save.configure(state="disabled")
            self.btn_change_pw.configure(state="disabled")
            self.btn_unlock.configure(text="🔓 Tahrirlash (Parol)")
            self.lbl_lock_status.configure(
                text="🔒 Sozlamalar qulflangan (****) — tahrirlash uchun «Tahrirlash (Parol)» tugmasini bosing.",
                foreground="#0f4c81",
            )
        else:
            self.var_ae.set(str(self.cfg.get("ae_title") or "RAD_BRIDGE"))
            self.var_port.set(str(self.cfg.get("port") or 11115))
            self.var_idle.set(str(self.cfg.get("idle_timeout_seconds") or 45))
            self.var_organ.set(str(self.cfg.get("organ") or "auto"))
            self.var_mri_host.set(str(self.cfg.get("mri_host") or ""))
            self.var_mri_port.set(str(self.cfg.get("mri_port") or 104))
            self.var_mri_ae.set(str(self.cfg.get("mri_ae_title") or ""))
            self.var_ret_mode.set(str(self.cfg.get("retrieve_mode") or "C-GET"))
            self.var_settle.set(str(self.cfg.get("study_settle_seconds") or 900))
            self.var_min_ser.set(str(self.cfg.get("min_series_count") or 4))
            self.var_auto_pull.set(bool(self.cfg.get("auto_pull_enabled", True)))
            self.var_api_url.set(str(self.cfg.get("rad_api_url") or "https://api.rad-assistant.uz"))
            self.var_api_key.set(str(self.cfg.get("rad_api_key") or ""))
            self.var_tg_group.set(str(self.cfg.get("telegram_group_id") or ""))
            for ent in entries:
                ent.configure(state="normal")
            self.ent_api_key.configure(show="")
            self.cmb_organ.configure(state="readonly")
            self.cmb_ret_mode.configure(state="readonly")
            self.chk_auto_pull.configure(state="normal")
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
                "port": int(self.var_port.get().strip() or 11115),
                "idle_timeout_seconds": float(self.var_idle.get().strip() or 45),
                "organ": self.var_organ.get().strip() or "auto",
                "mri_host": self.var_mri_host.get().strip(),
                "mri_port": int(self.var_mri_port.get().strip() or 104),
                "mri_ae_title": self.var_mri_ae.get().strip(),
                "retrieve_mode": self.var_ret_mode.get().strip().upper() or "C-GET",
                "study_settle_seconds": float(self.var_settle.get().strip() or 900),
                "min_series_count": max(1, int(self.var_min_ser.get().strip() or 4)),
                "auto_pull_enabled": bool(self.var_auto_pull.get()),
                "rad_api_url": self.var_api_url.get().strip() or "https://api.rad-assistant.uz",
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

    def _check_mri(self) -> None:
        cfg = self._get_effective_cfg()

        def _go() -> None:
            ok, msg, _ = test_mri_connection(
                cfg.get("mri_host", ""),
                int(cfg.get("mri_port") or 104),
                cfg.get("mri_ae_title", ""),
                cfg.get("ae_title", "RAD_BRIDGE"),
            )
            self._log(msg if ok else f"❌ {msg}")

        threading.Thread(target=_go, daemon=True).start()

    def _open_today_mri_picker(self) -> None:
        cfg = self._get_effective_cfg()
        if not str(cfg.get("mri_host") or "").strip() or not str(cfg.get("mri_ae_title") or "").strip():
            messagebox.showwarning("Diqqat", "Avval MRI IP va AE Title ni kiriting.", parent=self)
            return
        win = tk.Toplevel(self)
        win.title("📥 Bugungi MRT lar (MRI qurilmasidan)")
        win.transient(self)
        self._center_modal(win, 740, 420)

        lbl = ttk.Label(win, text="⏳ MRI dan bugungi tekshiruvlar olinmoqda...")
        lbl.pack(padx=12, pady=(10, 4), anchor="w")

        cols = ("date", "time", "pid", "desc", "series", "inst")
        tree = ttk.Treeview(win, columns=cols, show="headings", height=12)
        for cid, txt, w in (
            ("date", "Sana", 90),
            ("time", "Vaqt", 75),
            ("pid", "ID", 110),
            ("desc", "Tekshiruv", 220),
            ("series", "Seriya", 70),
            ("inst", "Fayl", 70),
        ):
            tree.heading(cid, text=txt)
            tree.column(cid, width=w, anchor="w")
        tree.pack(fill="both", expand=True, padx=12, pady=6)

        studies_map: dict[str, dict[str, Any]] = {}

        def _pull_selected() -> None:
            sel = tree.selection()
            if not sel:
                messagebox.showinfo("Tanlang", "Ro‘yxatdan bitta MRT ni tanlang.", parent=win)
                return
            st = studies_map.get(sel[0])
            if not st:
                return
            win.destroy()
            self._trigger_manual_pull(st, confirm_prompt=False)

        btn_f = ttk.Frame(win)
        btn_f.pack(fill="x", padx=12, pady=(0, 10))
        ttk.Button(btn_f, text="⬇️ Tanlangan MRT ni olish va yuborish", command=_pull_selected).pack(side="left", padx=4)
        ttk.Button(btn_f, text="Yopish", command=win.destroy).pack(side="right", padx=4)

        def _fetch() -> None:
            try:
                rows = query_mri_studies(
                    cfg["mri_host"],
                    int(cfg["mri_port"]),
                    cfg["mri_ae_title"],
                    cfg["ae_title"],
                    days_back=0,
                )

                def _fill() -> None:
                    lbl.configure(text=f"Bugun MRI da topildi: {len(rows)} ta MRT")
                    for i, st in enumerate(rows):
                        iid = f"s{i}"
                        studies_map[iid] = st
                        t_raw = str(st.get("study_time") or "").split(".")[0]
                        t_fmt = f"{t_raw[:2]}:{t_raw[2:4]}" if len(t_raw) >= 4 else t_raw
                        tree.insert(
                            "",
                            "end",
                            iid=iid,
                            values=(
                                st.get("study_date", ""),
                                t_fmt,
                                st.get("patient_id", ""),
                                st.get("study_desc", ""),
                                st.get("num_series", 0),
                                st.get("num_instances", 0),
                            ),
                        )

                self.after(0, _fill)
            except Exception as exc:
                self.after(0, lambda: lbl.configure(text=f"❌ Xato: {exc}"))

        threading.Thread(target=_fetch, daemon=True).start()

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
            kwargs={"log_fn": self._log, "on_progress": self._set_progress},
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

                def _on_ready(d: Path, info: dict[str, Any]) -> None:
                    threading.Thread(
                        target=process_completed_study,
                        args=(d, info, load_cfg()),
                        kwargs={"log_fn": self._log, "on_progress": self._set_progress},
                        daemon=True,
                    ).start()

                self.receiver = DicomScpReceiver(
                    port=int(cfg["port"]),
                    ae_title=str(cfg["ae_title"]),
                    incoming_dir=Path(cfg["incoming_dir"]),
                    idle_timeout_seconds=float(cfg["idle_timeout_seconds"]),
                    reject_ct=bool(cfg.get("reject_ct", True)),
                    on_study_complete=_on_ready,
                    on_log=self._log,
                    on_progress=self._set_progress,
                )
                self.receiver.start()

                if cfg.get("auto_pull_enabled", True) and str(cfg.get("mri_host") or "").strip() and str(cfg.get("mri_ae_title") or "").strip():
                    self.puller = MriAutoPuller(
                        get_cfg=load_cfg,
                        on_study_ready=_on_ready,
                        on_log=self._log,
                        on_progress=self._set_progress,
                        state_path=STATE_PATH,
                        on_cmove_begin=self.receiver.begin_cmove_pull,
                        on_cmove_end=self.receiver.end_cmove_pull,
                        on_active_study=self._on_active_study_update,
                    )
                    self.puller.start()
                self.btn_toggle.configure(text="⏹ Serverni to‘xtatish")
            except Exception as exc:
                messagebox.showerror("Xato", str(exc))
                if self.puller:
                    self.puller.stop()
                    self.puller = None
                self.receiver = None
        else:
            if self.puller is not None:
                self.puller.stop()
                self.puller = None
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
        try:
            self.state("normal")
        except Exception:
            pass
        self.lift()
        try:
            self.attributes("-topmost", True)
            self.after(250, lambda: self.attributes("-topmost", False))
        except Exception:
            pass
        self.focus_force()

    def _poll_show_event(self) -> None:
        if os.name == "nt" and self._show_evt_handle:
            try:
                if ctypes.windll.kernel32.WaitForSingleObject(self._show_evt_handle, 0) == 0:
                    self._restore_from_tray()
            except Exception:
                pass
        self.after(500, self._poll_show_event)

    def _exit_from_tray(self) -> None:
        self._restore_from_tray()
        if has_settings_password(self.cfg) and self._settings_locked:
            if not self._prompt_password_verify("🚪 Dasturdan chiqish", "Dasturdan to‘liq chiqish uchun parolni kiriting:"):
                return
        self._force_exit()

    def _force_exit(self) -> None:
        if self.puller is not None:
            try:
                self.puller.stop()
            except Exception:
                pass
            self.puller = None
        if self.receiver is not None:
            try:
                self.receiver.stop()
            except Exception:
                pass
            self.receiver = None
        if os.name == "nt" and self._show_evt_handle:
            try:
                ctypes.windll.kernel32.CloseHandle(self._show_evt_handle)
            except Exception:
                pass
            self._show_evt_handle = None
        self.tray.stop()
        self.destroy()


_SINGLE_INSTANCE_HANDLE: Any = None
_SHOW_EVENT_NAME = "Local\\RadClinicMriBridgeShowEvent"


def _create_show_event() -> Any:
    if os.name != "nt":
        return None
    try:
        return ctypes.windll.kernel32.CreateEventW(None, False, False, _SHOW_EVENT_NAME)
    except Exception:
        return None


def _signal_existing_instance_show() -> bool:
    if os.name != "nt":
        return False
    try:
        kernel32 = ctypes.windll.kernel32
        evt = kernel32.OpenEventW(0x0002, False, _SHOW_EVENT_NAME)  # EVENT_MODIFY_STATE
        if not evt:
            return False
        try:
            return bool(kernel32.SetEvent(evt))
        finally:
            kernel32.CloseHandle(evt)
    except Exception:
        return False


def _acquire_single_instance_mutex() -> bool:
    """Prevent two GUI copies from competing for the same DICOM port on Windows."""
    global _SINGLE_INSTANCE_HANDLE
    if os.name != "nt":
        return True
    try:
        kernel32 = ctypes.windll.kernel32
        handle = kernel32.CreateMutexW(None, False, "Local\\RadClinicMriBridgeSingleInstance")
        if not handle:
            return True
        if kernel32.GetLastError() == 183:  # ERROR_ALREADY_EXISTS
            kernel32.CloseHandle(handle)
            return False
        _SINGLE_INSTANCE_HANDLE = handle
        return True
    except Exception:
        return True


def main() -> int:
    parser = argparse.ArgumentParser(description="RadClinic MRI Bridge (Windows DICOM SCP + Auto-Pull -> API -> Telegram)")
    parser.add_argument("--headless", action="store_true", help="Run without GUI window.")
    args = parser.parse_args()
    if args.headless:
        return run_headless()
    if not _acquire_single_instance_mutex():
        if _signal_existing_instance_show():
            return 0
        root = tk.Tk()
        root.withdraw()
        messagebox.showinfo(
            "RadClinic MRI Bridge",
            "Dastur allaqachon ishlamoqda!\n\nUni ochish uchun soat yonidagi (System Tray) RA belgisini bosing.",
        )
        root.destroy()
        return 0
    app = BridgeApp()
    app.mainloop()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
