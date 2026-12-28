from __future__ import annotations

import time
import uuid
from pathlib import Path
from typing import Any, Callable, Iterator

import requests

_UPLOAD_CHUNK_BYTES = 262144  # 256 KB


def _escape_hdr_val(val: str) -> str:
    return str(val or "").replace("\\", "\\\\").replace('"', '\\"').replace("\r", " ").replace("\n", " ")


def _build_multipart_stream(
    fields: dict[str, str],
    file_field: str,
    file_path: Path,
    content_type: str,
    on_progress: Callable[[int, int], None] | None = None,
) -> tuple[str, int, Callable[[], Iterator[bytes]]]:
    """Build an RFC 7578 streaming multipart/form-data body with exact Content-Length."""
    boundary = f"----RadBridge{uuid.uuid4().hex}"
    parts_prefix: list[bytes] = []
    for k, v in fields.items():
        safe_k = _escape_hdr_val(k)
        parts_prefix.append(
            (
                f"--{boundary}\r\n"
                f'Content-Disposition: form-data; name="{safe_k}"\r\n\r\n'
                f"{v}\r\n"
            ).encode("utf-8")
        )
    safe_field = _escape_hdr_val(file_field)
    safe_name = _escape_hdr_val(file_path.name)
    file_header = (
        f"--{boundary}\r\n"
        f'Content-Disposition: form-data; name="{safe_field}"; filename="{safe_name}"\r\n'
        f"Content-Type: {content_type}\r\n\r\n"
    ).encode("utf-8")
    trailer = f"\r\n--{boundary}--\r\n".encode("utf-8")
    file_size = file_path.stat().st_size
    total_len = sum(len(p) for p in parts_prefix) + len(file_header) + file_size + len(trailer)
    ct_header = f"multipart/form-data; boundary={boundary}"

    def _iter_body() -> Iterator[bytes]:
        for p in parts_prefix:
            yield p
        yield file_header
        sent = 0
        last_emit = 0.0
        if on_progress is not None:
            on_progress(0, file_size)
        with open(file_path, "rb") as f:
            while True:
                chunk = f.read(_UPLOAD_CHUNK_BYTES)
                if not chunk:
                    break
                yield chunk
                sent += len(chunk)
                now = time.monotonic()
                if on_progress is not None and ((now - last_emit) >= 0.25 or sent >= file_size):
                    last_emit = now
                    on_progress(sent, file_size)
        if on_progress is not None and sent < file_size:
            on_progress(file_size, file_size)
        yield trailer

    return ct_header, total_len, _iter_body


class ApiStandbyError(RuntimeError):
    """Raised when no purchased RAD_API_KEY is configured or credits are empty."""


class RadAssistantApiClient:
    """Client calling rad-assistant.uz Public MRI API v1 (purchase-gated by API key)."""

    def __init__(self, base_url: str = "https://rad-assistant.uz", api_key: str = "", timeout: int = 600) -> None:
        self.base_url = str(base_url or "https://rad-assistant.uz").rstrip("/")
        self.api_key = str(api_key or "").strip()
        self.timeout = int(timeout)

    def _headers(self) -> dict[str, str]:
        return {"X-API-Key": self.api_key} if self.api_key else {}

    def verify_key(self) -> tuple[bool, str, dict[str, Any]]:
        if not self.api_key:
            return False, "⏳ API kalit kiritilmagan (kutish rejimi). rad-assistant.uz dan kalit sotib olib kiriting.", {}
        try:
            r = requests.get(f"{self.base_url}/api/v1/me", headers=self._headers(), timeout=15)
            if r.status_code == 401:
                return False, "❌ API kalit noto‘g‘ri.", {}
            if r.status_code == 403:
                return False, "🚫 Ushbu API kalit bloklangan.", {}
            r.raise_for_status()
            info = r.json()
            bal = int(info.get("credits_balance") or 0)
            msg = f"✅ Ulangan: {info.get('client_name')} | Qolgan kredit: {bal} ta (${float(info.get('price_per_mri_usd') or 0.5):.2f}/MRT)"
            return bal >= 0, msg, info
        except Exception as exc:
            return False, f"⚠️ Serverga ulanib bo‘lmadi: {exc}", {}

    def test_telegram_group(self, telegram_group_id: str) -> tuple[bool, str]:
        if not self.api_key:
            return False, "Avval API kalitni kiriting."
        gid = str(telegram_group_id or "").strip()
        if not gid:
            return False, "Telegram Guruh ID ni kiriting (masalan: -100... yoki -533...)."
        try:
            r = requests.post(
                f"{self.base_url}/api/v1/telegram/test",
                headers=self._headers(),
                json={"telegram_group_id": gid},
                timeout=30,
            )
            if r.status_code >= 400:
                try:
                    detail = str(r.json().get("detail") or r.text)
                except Exception:
                    detail = r.text
                return False, f"HTTP {r.status_code}: {detail}"
            data = r.json()
            cap = int(data.get("max_file_mb") or 2000)
            return True, f"✅ Server orqali Telegram guruhga test xabari yuborildi! (Limit: {cap} MB yaxlit ZIP)"
        except Exception as exc:
            return False, f"⚠️ Ulanish xatosi: {exc}"

    def analyze_mri_zip(
        self,
        zip_path: Path | str,
        *,
        organ: str = "auto",
        clinical_context: str = "",
        languages: str = "en,uz,ru",
        telegram_group_id: str = "",
        patient_label: str = "",
        study_date: str = "",
        file_count: int = 0,
        on_upload_progress: Callable[[int, int], None] | None = None,
    ) -> dict[str, Any]:
        if not self.api_key:
            raise ApiStandbyError("API kalit kiritilmagan — dastur kutish rejimida (DICOM papkada saqlandi).")
        zp = Path(zip_path)
        form_data: dict[str, str] = {
            "organ": organ,
            "clinical_context": clinical_context,
            "languages": languages,
        }
        if str(telegram_group_id or "").strip():
            form_data["telegram_group_id"] = str(telegram_group_id).strip()
        if str(patient_label or "").strip():
            form_data["patient_label"] = str(patient_label).strip()
        if str(study_date or "").strip():
            form_data["study_date"] = str(study_date).strip()
        if int(file_count or 0) > 0:
            form_data["file_count"] = str(int(file_count))

        ct_hdr, total_len, body_factory = _build_multipart_stream(
            form_data,
            "dicom_zip",
            zp,
            "application/zip",
            on_progress=on_upload_progress,
        )
        hdrs = {
            **self._headers(),
            "Content-Type": ct_hdr,
            "Content-Length": str(total_len),
        }
        r = requests.post(
            f"{self.base_url}/api/v1/mri/analyze",
            headers=hdrs,
            data=body_factory(),
            timeout=self.timeout,
        )
        if r.status_code in (401, 402, 403):
            detail = ""
            try:
                detail = str(r.json().get("detail") or "")
            except Exception:
                detail = r.text
            raise ApiStandbyError(f"HTTP {r.status_code}: {detail}")
        if r.status_code >= 400:
            try:
                detail = str(r.json().get("detail") or r.text)
            except Exception:
                detail = r.text
            raise RuntimeError(f"API xatosi (HTTP {r.status_code}): {detail}")
        return r.json()
