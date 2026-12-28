from __future__ import annotations

import inspect
import shutil
import tempfile
import threading
import time
from pathlib import Path
from typing import Any, Callable

from .api_client import ApiStandbyError, RadAssistantApiClient
from .docx_report import build_bridge_report_docx
from .zip_and_telegram import (
    DEFAULT_TG_API_BASE,
    build_single_study_zip,
    build_telegram_zip_parts,
    send_telegram_document_file,
    send_telegram_documents,
)

DOCX_MIME = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"


def process_completed_study(
    study_dir: Path,
    study_info: dict[str, Any],
    cfg: dict[str, Any],
    *,
    log_fn: Callable[[str], None] = print,
    on_progress: Callable[[int, str], None] | None = None,
    api_client: RadAssistantApiClient | None = None,
) -> dict[str, Any]:
    """
    Full server-relay pipeline triggered once an MRI patient transfer stops (idle timeout):
    1) Build ONE single DICOM .zip (excludes .docx/.pdf)
    2) Upload ONCE to rad-assistant.uz API (up to 2 GB, gated by API key; ZERO bot token on clinic PC!)
    3) Server runs AI analysis AND delivers Word (.docx) + 1 unsplit DICOM .zip (up to 2 GB) to Telegram group
    4) Save a local Word (.docx) copy in study_dir for the clinic archive
    """
    prog = on_progress or (lambda _p, _t: None)
    meta = study_info.get("meta") or {}
    pat_id = str(meta.get("patient_id") or "NOID")
    pat_name = str(meta.get("patient_name") or "UNKNOWN")
    s_date = str(meta.get("study_date") or "")
    f_count = int(study_info.get("file_count") or 0)
    base_name = f"{s_date}_{pat_id}".strip("_") or study_dir.name

    log_fn(f"📦 Qabul tugadi: {pat_name} ({pat_id}) — {f_count} ta fayl. Qayta ishlanmoqda...")
    prog(35, f"📦 Qabul tugadi ({pat_id}): ZIP tayyorlanmoqda...")

    client = api_client or RadAssistantApiClient(
        base_url=str(cfg.get("rad_api_url") or "https://api.rad-assistant.uz"),
        api_key=str(cfg.get("rad_api_key") or ""),
        timeout=600,
    )
    bot_token = str(cfg.get("telegram_bot_token") or "").strip()
    group_id = str(cfg.get("telegram_group_id") or "").strip()
    tg_base = str(cfg.get("telegram_api_base") or DEFAULT_TG_API_BASE).strip() or DEFAULT_TG_API_BASE
    max_part_mb = float(cfg.get("max_tg_part_mb") or 45.0)
    organ = str(cfg.get("organ") or "auto").strip()
    languages = str(cfg.get("languages") or "en,uz,ru").strip()

    tmp_dir = Path(tempfile.mkdtemp(prefix="rad_bridge_"))
    try:
        def _on_zip(idx: int, total: int) -> None:
            pct = 35 + int(10 * (idx / max(1, total)))
            prog(min(45, pct), f"🗜️ ZIP tayyorlanmoqda: {idx}/{total} fayl")

        api_zip = build_single_study_zip(
            study_dir,
            tmp_dir / f"{base_name}.zip",
            on_progress=_on_zip if on_progress is not None else None,
        )
        size_mb = api_zip.stat().st_size / (1024 * 1024)
        log_fn(f"🗜️ Yaxlit ZIP tayyor: {size_mb:.1f} MB ({f_count} fayl) — serverga yuborilmoqda...")
        prog(45, f"☁️ Serverga yuklanmoqda: 0.0 / {size_mb:.1f} MB (0%)")

        # 1) Single upload to rad-assistant.uz API (analyzes + delivers Word .docx & 2 GB unsplit ZIP to Telegram!)
        ai_res: dict[str, Any] | None = None
        ai_stop = threading.Event()
        ai_ticker_started = False
        ai_t0 = 0.0

        def _ai_ticker_loop() -> None:
            step = 0
            while not ai_stop.is_set():
                elapsed = int(time.monotonic() - ai_t0)
                pct = min(94, 72 + step)
                prog(pct, f"🧠 Gemini AI tahlil qilmoqda va Telegramga yubormoqda... ({elapsed}s)")
                step += 1
                ai_stop.wait(2.0)

        ai_thread: threading.Thread | None = None

        def _start_ai_ticker() -> None:
            nonlocal ai_ticker_started, ai_t0, ai_thread
            if ai_ticker_started:
                return
            ai_ticker_started = True
            ai_t0 = time.monotonic()
            ai_thread = threading.Thread(target=_ai_ticker_loop, name="AiWaitTicker", daemon=True)
            ai_thread.start()

        def _on_upload(sent: int, total: int) -> None:
            tot = max(1, int(total))
            frac = min(1.0, max(0.0, float(sent) / float(tot)))
            sent_mb = sent / (1024 * 1024)
            tot_mb = tot / (1024 * 1024)
            pct = 45 + int(27 * frac)
            prog(min(72, pct), f"☁️ Serverga yuklanmoqda: {sent_mb:.1f} / {tot_mb:.1f} MB ({int(frac * 100)}%)")
            if sent >= tot:
                _start_ai_ticker()

        analyze_kw: dict[str, Any] = {
            "organ": organ,
            "languages": languages,
            "telegram_group_id": group_id,
            "patient_label": f"{pat_name} ({pat_id})",
            "study_date": s_date,
            "file_count": f_count,
        }
        try:
            sig = inspect.signature(client.analyze_mri_zip)
            if "on_upload_progress" in sig.parameters:
                analyze_kw["on_upload_progress"] = _on_upload
        except (TypeError, ValueError):
            pass

        if "on_upload_progress" not in analyze_kw:
            # Mock or legacy client without streaming upload hook: start AI wait ticker immediately
            _start_ai_ticker()

        try:
            ai_res = client.analyze_mri_zip(api_zip, **analyze_kw)
            log_fn(
                f"🧠 AI xulosa tayyor! Organ: {ai_res.get('organ')} | "
                f"Vaqt: {ai_res.get('inference_seconds')}s | Qolgan kredit: {ai_res.get('credits_remaining')}"
            )
        except ApiStandbyError as exc:
            standby_reason = str(exc)
            log_fn(f"⏳ KUTISH REJIMI (API): {standby_reason}")
            prog(0, f"⏳ Kutish rejimi: {standby_reason[:80]}")
            return {"status": "standby_api_key", "error": standby_reason, "study_dir": str(study_dir)}
        except Exception as exc:
            log_fn(f"❌ AI API xatosi: {exc}")
            prog(0, f"❌ AI API xatosi: {str(exc)[:80]}")
            return {"status": "api_error", "error": str(exc), "study_dir": str(study_dir)}
        finally:
            ai_stop.set()
            if ai_thread is not None:
                ai_thread.join(timeout=1.5)

        # 2) Always save local Word (.docx) copy in study_dir for the clinic archive
        prog(95, "📝 Word (.docx) xulosa saqlanmoqda...")
        docx_name = f"{base_name}_MRT_Xulosa.docx"
        docx_path = study_dir / docx_name
        build_bridge_report_docx(
            docx_path,
            patient_name=pat_name,
            patient_id=pat_id,
            study_date=s_date,
            organ=str(ai_res.get("organ") or organ),
            dicom_index_code=str(ai_res.get("dicom_index_code") or "—"),
            file_count=f_count,
            size_mb=size_mb,
            report_uz=str(ai_res.get("report_uz") or ""),
            report_ru=str(ai_res.get("report_ru") or ""),
            report_en=str(ai_res.get("report_en") or ""),
        )
        log_fn(f"📝 Word xulosa lokal saqlandi: {docx_path.name}")

        # 3) Server-side 2 GB delivery succeeded -> DONE! (ZERO splitting, ZERO local bot token!)
        if ai_res.get("telegram_delivered"):
            log_fn("✅ Server orqali Telegram guruhga yuborildi! Word (.docx) + 1 ta yaxlit DICOM .zip (2 GB gacha).")
            prog(100, "✅ Tayyor! Word (.docx) + yaxlit ZIP Telegram guruhga yuborildi.")
            return {
                "status": "sent",
                "delivery": "server_2gb",
                "docx": str(docx_path),
                "parts_sent": 1,
                "ai_res": ai_res,
            }

        # 4) Optional legacy local fallback ONLY if user explicitly configured a local bot_token
        if bot_token and group_id:
            try:
                prog(96, "📤 Telegram guruhga yuborilmoqda (lokal zaxira)...")
                tg_parts = build_telegram_zip_parts(
                    study_dir,
                    tmp_dir / "tg_parts",
                    base_name,
                    max_part_mb=max_part_mb,
                    telegram_api_base=tg_base,
                )
                summary_cap = (
                    f"🧠 MRT AI Xulosasi (rad-assistant.uz)\n"
                    f"👤 Bemor: {pat_name} | ID: {pat_id}\n"
                    f"📅 Sana: {s_date or '—'} | Fayllar: {f_count} ta ({size_mb:.1f} MB)\n"
                    f"🫁 Organ: {ai_res.get('organ')} | 🏷 Indeks: {ai_res.get('dicom_index_code')}\n"
                    f"⚠️ Dastlabki AI xulosasi — radiolog shifokor tasdiqlashi shart."
                )
                send_telegram_document_file(
                    bot_token,
                    group_id,
                    docx_path,
                    caption=summary_cap,
                    content_type=DOCX_MIME,
                    telegram_api_base=tg_base,
                )
                sent_docs = send_telegram_documents(
                    bot_token,
                    group_id,
                    tg_parts,
                    caption_prefix=f"🗂 {pat_name} ({pat_id}) — DICOM",
                    telegram_api_base=tg_base,
                )
                log_fn(f"✅ Telegram guruhga yuborildi (lokal zaxira)! Word (.docx) + {sent_docs} ta qism.")
                prog(100, f"✅ Tayyor! Word (.docx) + {sent_docs} ta qism yuborildi.")
                return {"status": "sent", "delivery": "local_fallback", "docx": str(docx_path), "parts_sent": sent_docs, "ai_res": ai_res}
            except Exception as exc:
                log_fn(f"❌ Telegram yuborish xatosi: {exc}")
                prog(0, f"❌ Telegram xatosi: {str(exc)[:80]}")
                return {"status": "telegram_error", "error": str(exc), "docx": str(docx_path), "ai_res": ai_res}

        if group_id and ai_res.get("telegram_error"):
            log_fn(f"❌ Server Telegram xatosi: {ai_res['telegram_error']}")
            prog(0, f"❌ Server Telegram xatosi: {str(ai_res['telegram_error'])[:80]}")
            return {"status": "telegram_error", "error": str(ai_res["telegram_error"]), "docx": str(docx_path), "ai_res": ai_res}

        if not group_id:
            log_fn("⚠️ Telegram Guruh ID kiritilmagan — guruhga yuborilmadi.")
            prog(100, "⚠️ Xulosa tayyor (Telegram Guruh ID kiritilmagan).")
            return {"status": "no_telegram_group", "docx": str(docx_path), "ai_res": ai_res}

        prog(100, "✅ Xulosa tayyor.")
        return {"status": "completed_no_relay", "docx": str(docx_path), "ai_res": ai_res}
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)
