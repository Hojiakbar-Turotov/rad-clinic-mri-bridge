from __future__ import annotations

import shutil
import tempfile
from pathlib import Path
from typing import Any, Callable

from .api_client import ApiStandbyError, RadAssistantApiClient
from .zip_and_telegram import (
    DEFAULT_TG_API_BASE,
    build_single_study_zip,
    build_telegram_zip_parts,
    send_telegram_documents,
    send_telegram_message,
)


def process_completed_study(
    study_dir: Path,
    study_info: dict[str, Any],
    cfg: dict[str, Any],
    *,
    log_fn: Callable[[str], None] = print,
    api_client: RadAssistantApiClient | None = None,
) -> dict[str, Any]:
    """
    Full pipeline triggered once an MRI patient transfer stops (idle timeout):
    1) Build single DICOM .zip for API analysis
    2) Request AI report from rad-assistant.uz API (gated by purchased API key)
    3) Build Telegram-safe .zip part(s) (auto-split <=45 MB if >50 MB)
    4) Send AI report + DICOM .zip part(s) to configured Telegram group
    """
    meta = study_info.get("meta") or {}
    pat_id = str(meta.get("patient_id") or "NOID")
    pat_name = str(meta.get("patient_name") or "UNKNOWN")
    s_date = str(meta.get("study_date") or "")
    f_count = int(study_info.get("file_count") or 0)
    base_name = f"{s_date}_{pat_id}".strip("_") or study_dir.name

    log_fn(f"📦 Qabul tugadi: {pat_name} ({pat_id}) — {f_count} ta fayl. Qayta ishlanmoqda...")

    client = api_client or RadAssistantApiClient(
        base_url=str(cfg.get("rad_api_url") or "https://rad-assistant.uz"),
        api_key=str(cfg.get("rad_api_key") or ""),
    )
    bot_token = str(cfg.get("telegram_bot_token") or "").strip()
    group_id = str(cfg.get("telegram_group_id") or "").strip()
    tg_base = str(cfg.get("telegram_api_base") or DEFAULT_TG_API_BASE).strip() or DEFAULT_TG_API_BASE
    max_part_mb = float(cfg.get("max_tg_part_mb") or 45.0)
    organ = str(cfg.get("organ") or "auto").strip()
    languages = str(cfg.get("languages") or "en,uz,ru").strip()

    tmp_dir = Path(tempfile.mkdtemp(prefix="rad_bridge_"))
    try:
        api_zip = build_single_study_zip(study_dir, tmp_dir / f"{base_name}_api.zip")
        size_mb = api_zip.stat().st_size / (1024 * 1024)
        log_fn(f"🗜️ ZIP tayyor: {size_mb:.1f} MB ({f_count} fayl)")

        # 1) Call rad-assistant.uz API for report
        ai_res: dict[str, Any] | None = None
        standby_reason = ""
        try:
            ai_res = client.analyze_mri_zip(api_zip, organ=organ, languages=languages)
            log_fn(
                f"🧠 AI xulosa tayyor! Organ: {ai_res.get('organ')} | "
                f"Vaqt: {ai_res.get('inference_seconds')}s | Qolgan kredit: {ai_res.get('credits_remaining')}"
            )
        except ApiStandbyError as exc:
            standby_reason = str(exc)
            log_fn(f"⏳ KUTISH REJIMI (API): {standby_reason}")
            return {"status": "standby_api_key", "error": standby_reason, "study_dir": str(study_dir)}

        # 2) Build Telegram-compatible ZIP part(s) (handles >50 MB automatically!)
        tg_parts = build_telegram_zip_parts(
            study_dir,
            tmp_dir / "tg_parts",
            base_name,
            max_part_mb=max_part_mb,
            telegram_api_base=tg_base,
        )
        log_fn(f"📤 Telegram paketlari: {len(tg_parts)} ta .zip (har biri ≤ {max_part_mb:.0f} MB)")

        # 3) Deliver to Telegram group
        if not bot_token or not group_id:
            log_fn("⚠️ Telegram bot_token yoki group_id kiritilmagan — yuborilmadi.")
            return {"status": "no_telegram_group", "ai_res": ai_res, "parts": len(tg_parts)}

        header = (
            f"🧠 MRT AI XULOSASI (rad-assistant.uz)\n"
            f"👤 Bemor: {pat_name} | ID: {pat_id}\n"
            f"📅 Sana: {s_date or '—'} | Fayllar: {f_count} ta ({size_mb:.1f} MB)\n"
            f"🫁 Organ: {ai_res.get('organ')} | Indeks: {ai_res.get('dicom_index_code')}\n"
            f"────────────────────\n"
        )
        report_body = str(ai_res.get("report_uz") or ai_res.get("report_ru") or ai_res.get("report_en") or "")
        footer = "\n\n⚠️ Dastlabki AI xulosasi. Yakuniy tashxisni radiolog shifokor tasdiqlaydi."
        send_telegram_message(bot_token, group_id, header + report_body + footer, telegram_api_base=tg_base)
        sent_docs = send_telegram_documents(
            bot_token,
            group_id,
            tg_parts,
            caption_prefix=f"🗂 {pat_name} ({pat_id}) — DICOM",
            telegram_api_base=tg_base,
        )
        log_fn(f"✅ Telegram guruhga yuborildi! Xulosa + {sent_docs} ta DICOM .zip qism.")
        return {"status": "sent", "parts_sent": sent_docs, "ai_res": ai_res}
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)
