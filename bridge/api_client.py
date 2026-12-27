from __future__ import annotations

from pathlib import Path
from typing import Any

import requests


class ApiStandbyError(RuntimeError):
    """Raised when no purchased RAD_API_KEY is configured or credits are empty."""


class RadAssistantApiClient:
    """Client calling rad-assistant.uz Public MRI API v1 (purchase-gated by API key)."""

    def __init__(self, base_url: str = "https://rad-assistant.uz", api_key: str = "", timeout: int = 360) -> None:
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

    def analyze_mri_zip(
        self,
        zip_path: Path | str,
        *,
        organ: str = "auto",
        clinical_context: str = "",
        languages: str = "en,uz,ru",
    ) -> dict[str, Any]:
        if not self.api_key:
            raise ApiStandbyError("API kalit kiritilmagan — dastur kutish rejimida (DICOM papkada saqlandi).")
        zp = Path(zip_path)
        with open(zp, "rb") as f:
            r = requests.post(
                f"{self.base_url}/api/v1/mri/analyze",
                headers=self._headers(),
                files={"dicom_zip": (zp.name, f, "application/zip")},
                data={
                    "organ": organ,
                    "clinical_context": clinical_context,
                    "languages": languages,
                },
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
