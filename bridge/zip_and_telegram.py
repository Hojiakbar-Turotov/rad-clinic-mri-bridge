from __future__ import annotations

import os
import re
import time
import zipfile
from pathlib import Path
from typing import Any, Callable

import requests

DEFAULT_TG_API_BASE = "https://api.telegram.org"
CLOUD_HARD_MAX_PART_MB = 45.0
CLOUD_HARD_MAX_BYTES = 48 * 1024 * 1024


def _safe_stem(name: str, fallback: str = "mri_study") -> str:
    s = re.sub(r"[^A-Za-z0-9._-]+", "_", str(name or "").strip()).strip("._-")
    return s[:60] or fallback


def _is_dicom_payload_file(path: Path) -> bool:
    """Exclude generated report files (.docx, .pdf, .txt) when packing DICOM ZIP archives."""
    return path.suffix.lower() not in {".docx", ".doc", ".pdf", ".txt", ".json"}


def build_single_study_zip(
    study_dir: Path | str,
    out_zip: Path | str,
    *,
    on_progress: Callable[[int, int], None] | None = None,
) -> Path:
    """Create a single ZIP archive containing all DICOM files in study_dir (for API upload)."""
    src = Path(study_dir)
    out = Path(out_zip)
    out.parent.mkdir(parents=True, exist_ok=True)
    all_files: list[tuple[Path, str]] = []
    for root, _, files in os.walk(src):
        for fname in sorted(files):
            fpath = Path(root) / fname
            if not _is_dicom_payload_file(fpath):
                continue
            rel = str(fpath.relative_to(src)).replace("\\", "/")
            all_files.append((fpath, rel))
    total = len(all_files)
    with zipfile.ZipFile(out, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=4) as zf:
        for idx, (fpath, rel) in enumerate(all_files, start=1):
            zf.write(fpath, arcname=rel)
            if on_progress is not None:
                on_progress(idx, total)
    return out


def _split_oversized_binary(file_path: Path, dest_dir: Path, max_bytes: int) -> list[Path]:
    """Split a single ZIP part exceeding Telegram's 50 MB cap into binary .001, .002 chunks."""
    chunks: list[Path] = []
    idx = 1
    with open(file_path, "rb") as src:
        while True:
            buf = src.read(max_bytes)
            if not buf:
                break
            chunk_p = dest_dir / f"{file_path.name}.{idx:03d}"
            chunk_p.write_bytes(buf)
            chunks.append(chunk_p)
            idx += 1
    file_path.unlink(missing_ok=True)
    return chunks


def build_telegram_zip_parts(
    study_dir: Path | str,
    out_dir: Path | str,
    base_name: str,
    *,
    max_part_mb: float = 45.0,
    telegram_api_base: str = DEFAULT_TG_API_BASE,
) -> list[Path]:
    """
    Create Telegram-safe archive(s):
    - Standard api.telegram.org (50 MB cap): ALWAYS clamps to <= 45 MB!
      Tries standalone valid .zip parts first (compresslevel=6); if any single part
      still exceeds 48 MB (e.g., huge single Enhanced MR file), splits into .zip.001/.002 chunks.
    - Custom local Bot API server (up to 2000 MB): sends 1 single ZIP archive.
    """
    src = Path(study_dir)
    dest = Path(out_dir)
    dest.mkdir(parents=True, exist_ok=True)
    stem = _safe_stem(base_name)

    is_local_bot_api = telegram_api_base.rstrip("/").lower() != DEFAULT_TG_API_BASE
    if is_local_bot_api:
        single = dest / f"{stem}.zip"
        build_single_study_zip(src, single)
        return [single]

    effective_max_mb = min(float(max_part_mb or CLOUD_HARD_MAX_PART_MB), CLOUD_HARD_MAX_PART_MB)
    max_bytes = max(1024 * 1024, int(effective_max_mb * 1024 * 1024))

    all_files: list[tuple[Path, str]] = []
    for root, _, files in os.walk(src):
        for fname in sorted(files):
            fp = Path(root) / fname
            if not _is_dicom_payload_file(fp):
                continue
            rel = str(fp.relative_to(src)).replace("\\", "/")
            all_files.append((fp, rel))
    if not all_files:
        raise ValueError(f"ZIP uchun DICOM fayl topilmadi: {src}")

    # First try creating a single compressed ZIP; if it fits under max_bytes, done!
    single_try = dest / f"{stem}.zip"
    with zipfile.ZipFile(single_try, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=6) as zf:
        for fp, rel in all_files:
            zf.write(fp, arcname=rel)
    if single_try.stat().st_size <= max_bytes:
        return [single_try]

    # If still over limit and only 1 file exists, binary-split the single ZIP cleanly
    if len(all_files) == 1:
        return _split_oversized_binary(single_try, dest, max_bytes)
    single_try.unlink(missing_ok=True)

    # Otherwise split into valid standalone ZIP archives, each strictly <= max_bytes
    temp_parts: list[Path] = []
    part_idx = 1
    cur_zf: zipfile.ZipFile | None = None
    cur_path: Path | None = None
    cur_entries = 0

    def _open_part(idx: int) -> tuple[Path, zipfile.ZipFile]:
        p = dest / f"{stem}_tmp_part{idx}.zip"
        return p, zipfile.ZipFile(p, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=6)

    cur_path, cur_zf = _open_part(part_idx)
    for fp, rel in all_files:
        est_size = fp.stat().st_size
        if cur_entries > 0 and (cur_path.stat().st_size + est_size > max_bytes):
            cur_zf.close()
            temp_parts.append(cur_path)
            part_idx += 1
            cur_path, cur_zf = _open_part(part_idx)
            cur_entries = 0
        cur_zf.write(fp, arcname=rel)
        cur_entries += 1
    if cur_zf is not None:
        cur_zf.close()
    if cur_path is not None and cur_entries > 0:
        temp_parts.append(cur_path)

    total = len(temp_parts)
    final_parts: list[Path] = []
    for i, tp in enumerate(temp_parts, start=1):
        final_p = dest / f"{stem}_part{i}_of_{total}.zip"
        tp.replace(final_p)
        if final_p.stat().st_size > CLOUD_HARD_MAX_BYTES:
            final_parts.extend(_split_oversized_binary(final_p, dest, max_bytes))
        else:
            final_parts.append(final_p)
    return final_parts


def _chunk_text(text: str, max_len: int = 3900) -> list[str]:
    s = str(text or "").strip()
    if not s:
        return []
    chunks: list[str] = []
    while len(s) > max_len:
        cut = s.rfind("\n", 0, max_len)
        if cut < max_len // 2:
            cut = max_len
        chunks.append(s[:cut].strip())
        s = s[cut:].strip()
    if s:
        chunks.append(s)
    return chunks


def _extract_tg_error(resp: requests.Response) -> str:
    try:
        j = resp.json()
        desc = str(j.get("description") or j)
        return f"HTTP {resp.status_code}: {desc}"
    except Exception:
        return f"HTTP {resp.status_code}: {resp.text[:200]}"


def send_telegram_message(
    bot_token: str,
    chat_id: str,
    text: str,
    *,
    telegram_api_base: str = DEFAULT_TG_API_BASE,
) -> bool:
    if not bot_token or not chat_id:
        raise ValueError("Telegram bot_token va group_id majburiy.")
    base = telegram_api_base.rstrip("/")
    url = f"{base}/bot{bot_token}/sendMessage"
    for chunk in _chunk_text(text):
        r = requests.post(
            url,
            json={"chat_id": str(chat_id), "text": chunk},
            timeout=30,
        )
        if r.status_code >= 400:
            raise RuntimeError(f"Telegram sendMessage xatosi — {_extract_tg_error(r)}")
        data = r.json()
        if not data.get("ok"):
            raise RuntimeError(f"Telegram xatosi: {data}")
    return True


def send_telegram_document_file(
    bot_token: str,
    chat_id: str,
    file_path: Path | str,
    *,
    caption: str = "",
    content_type: str = "application/octet-stream",
    telegram_api_base: str = DEFAULT_TG_API_BASE,
    max_retries: int = 2,
) -> bool:
    if not bot_token or not chat_id:
        raise ValueError("Telegram bot_token va group_id majburiy.")
    fp = Path(file_path)
    if not fp.is_file():
        raise FileNotFoundError(f"Yuboriladigan fayl topilmadi: {fp}")
    base = telegram_api_base.rstrip("/")
    url = f"{base}/bot{bot_token}/sendDocument"
    safe_cap = str(caption or "")[:1000]

    last_err: Exception | None = None
    for attempt in range(max(1, int(max_retries) + 1)):
        try:
            with open(fp, "rb") as f:
                r = requests.post(
                    url,
                    data={"chat_id": str(chat_id), "caption": safe_cap},
                    files={"document": (fp.name, f, content_type)},
                    timeout=300,
                )
            if r.status_code == 429 and attempt < max_retries:
                try:
                    wait_s = int((r.json().get("parameters") or {}).get("retry_after") or 3)
                except Exception:
                    wait_s = 3
                time.sleep(min(30, max(1, wait_s)))
                continue
            if r.status_code >= 400:
                raise RuntimeError(f"Telegram sendDocument xatosi ({fp.name}) — {_extract_tg_error(r)}")
            data = r.json()
            if not data.get("ok"):
                raise RuntimeError(f"Telegram sendDocument xatosi ({fp.name}): {data}")
            return True
        except Exception as exc:
            last_err = exc
            if attempt < max_retries:
                time.sleep(2 * (attempt + 1))
                continue
    raise last_err or RuntimeError(f"Telegram sendDocument muvaffaqiyatsiz: {fp.name}")


def send_telegram_documents(
    bot_token: str,
    chat_id: str,
    zip_parts: list[Path],
    caption_prefix: str = "DICOM",
    *,
    telegram_api_base: str = DEFAULT_TG_API_BASE,
) -> int:
    total = len(zip_parts)
    sent = 0
    for i, zp in enumerate(zip_parts, start=1):
        cap = f"{caption_prefix} ({i}/{total}) — {zp.stat().st_size / (1024 * 1024):.1f} MB"
        ctype = "application/zip" if zp.suffix.lower() == ".zip" else "application/octet-stream"
        send_telegram_document_file(
            bot_token,
            chat_id,
            zp,
            caption=cap,
            content_type=ctype,
            telegram_api_base=telegram_api_base,
        )
        sent += 1
    return sent


def send_test_message(
    bot_token: str,
    chat_id: str,
    *,
    telegram_api_base: str = DEFAULT_TG_API_BASE,
) -> bool:
    return send_telegram_message(
        bot_token,
        chat_id,
        "✅ RadClinic MRI Bridge ulandi! MRT tekshiruvlari va Word (.docx) AI xulosalari shu guruhga yuboriladi.",
        telegram_api_base=telegram_api_base,
    )
