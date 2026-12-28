from __future__ import annotations

import time
import uuid
from pathlib import Path
from typing import Any, Callable

import requests


def _escape_hdr_val(val: str) -> str:
    return str(val or "").replace("\\", "\\\\").replace('"', '\\"').replace("\r", " ").replace("\n", " ")


class _MultipartStreamReader:
    """File-like streaming multipart/form-data reader with exact __len__.

    Using a file-like object with __len__() ensures `requests` sends ONLY
    `Content-Length` (and NEVER adds `Transfer-Encoding: chunked`, which
    causes Caddy/HTTP proxies to abort with `invalid byte in chunk length`).
    """

    def __init__(
        self,
        prefix_bytes: bytes,
        file_path: Path,
        file_size: int,
        trailer_bytes: bytes,
        on_progress: Callable[[int, int], None] | None = None,
    ) -> None:
        self._prefix = prefix_bytes
        self._prefix_pos = 0
        self._file_path = file_path
        self._file_size = int(file_size)
        self._file_obj: Any = None
        self._file_sent = 0
        self._file_done = False
        self._trailer = trailer_bytes
        self._trailer_pos = 0
        self._on_progress = on_progress
        self._last_emit = 0.0
        self._started_emit = False
        self.total_len = len(prefix_bytes) + self._file_size + len(trailer_bytes)

    def __len__(self) -> int:
        return self.total_len

    def read(self, amt: int = -1) -> bytes:
        want = -1 if amt is None else int(amt)
        chunks: list[bytes] = []
        remaining = want

        # 1) Prefix (form fields + file part header)
        if self._prefix_pos < len(self._prefix):
            if remaining < 0:
                chunks.append(self._prefix[self._prefix_pos :])
                self._prefix_pos = len(self._prefix)
            else:
                take = self._prefix[self._prefix_pos : self._prefix_pos + remaining]
                chunks.append(take)
                self._prefix_pos += len(take)
                remaining -= len(take)
                if remaining <= 0:
                    return b"".join(chunks)

        # 2) File body (streamed from disk in requested chunk sizes)
        if not self._file_done:
            if self._file_obj is None:
                self._file_obj = open(self._file_path, "rb")
                if self._on_progress is not None and not self._started_emit:
                    self._started_emit = True
                    self._on_progress(0, self._file_size)
            data = self._file_obj.read() if remaining < 0 else self._file_obj.read(remaining)
            if data:
                chunks.append(data)
                self._file_sent += len(data)
                if remaining >= 0:
                    remaining -= len(data)
                now = time.monotonic()
                if self._on_progress is not None and (
                    (now - self._last_emit) >= 0.25 or self._file_sent >= self._file_size
                ):
                    self._last_emit = now
                    self._on_progress(self._file_sent, self._file_size)
                if remaining == 0:
                    return b"".join(chunks)
            else:
                self._file_done = True
                self.close()
                if self._on_progress is not None and self._file_sent < self._file_size:
                    self._on_progress(self._file_size, self._file_size)

        # 3) Closing multipart boundary trailer
        if self._trailer_pos < len(self._trailer):
            if remaining < 0:
                chunks.append(self._trailer[self._trailer_pos :])
                self._trailer_pos = len(self._trailer)
            else:
                take = self._trailer[self._trailer_pos : self._trailer_pos + remaining]
                chunks.append(take)
                self._trailer_pos += len(take)

        return b"".join(chunks)

    def close(self) -> None:
        fh = self._file_obj
        self._file_obj = None
        if fh is not None:
            try:
                fh.close()
            except Exception:
                pass


def _build_multipart_stream(
    fields: dict[str, str],
    file_field: str,
    file_path: Path,
    content_type: str,
    on_progress: Callable[[int, int], None] | None = None,
) -> tuple[str, int, _MultipartStreamReader]:
    """Build an RFC 7578 streaming multipart/form-data reader with exact Content-Length."""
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
    prefix_bytes = b"".join(parts_prefix) + file_header
    trailer_bytes = f"\r\n--{boundary}--\r\n".encode("utf-8")
    file_size = file_path.stat().st_size
    ct_header = f"multipart/form-data; boundary={boundary}"
    reader = _MultipartStreamReader(
        prefix_bytes,
        file_path,
        file_size,
        trailer_bytes,
        on_progress=on_progress,
    )
    return ct_header, reader.total_len, reader


class ApiStandbyError(RuntimeError):
    """Raised when no purchased RAD_API_KEY is configured or credits are empty."""


class RadAssistantApiClient:
    """Client calling rad-assistant.uz Public MRI API v1 (purchase-gated by API key)."""

    def __init__(self, base_url: str = "https://api.rad-assistant.uz", api_key: str = "", timeout: int = 600) -> None:
        self.base_url = str(base_url or "https://api.rad-assistant.uz").rstrip("/")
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

        ct_hdr, _total_len, reader = _build_multipart_stream(
            form_data,
            "dicom_zip",
            zp,
            "application/zip",
            on_progress=on_upload_progress,
        )
        hdrs = {
            **self._headers(),
            "Content-Type": ct_hdr,
        }
        try:
            r = requests.post(
                f"{self.base_url}/api/v1/mri/analyze",
                headers=hdrs,
                data=reader,
                timeout=self.timeout,
            )
        finally:
            reader.close()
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
