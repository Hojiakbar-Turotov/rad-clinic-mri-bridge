from __future__ import annotations

import os
import sys
import tempfile
import time
import zipfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from docx import Document

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from bridge.dicom_scp import DicomScpReceiver, StudyIdleTracker
from bridge.docx_report import build_bridge_report_docx
from bridge.security import (
    MASK_PLACEHOLDER,
    has_settings_password,
    hash_settings_password,
    set_settings_password_in_cfg,
    verify_settings_password,
)
from bridge.tray import create_tray_icon_image
from bridge.worker import process_completed_study
from bridge.zip_and_telegram import DEFAULT_TG_API_BASE, build_telegram_zip_parts


def main() -> int:
    with tempfile.TemporaryDirectory() as td:
        base = Path(td)

        # 1) Multi-part ZIP split verification (4 incompressible ~0.9 MB files -> max_part_mb=2.0)
        study_dir = base / "study_big"
        study_dir.mkdir()
        for i in range(4):
            (study_dir / f"slice_{i:02d}.dcm").write_bytes(os.urandom(900 * 1024))

        parts = build_telegram_zip_parts(study_dir, base / "parts", "20261227_P001", max_part_mb=2.0)
        assert len(parts) >= 2, f"Expected multi-part split, got {len(parts)}"
        seen_names = set()
        for p in parts:
            assert p.stat().st_size <= 2 * 1024 * 1024, f"Part too large: {p.stat().st_size}"
            with zipfile.ZipFile(p, "r") as zf:
                assert zf.testzip() is None
                seen_names.update(zf.namelist())
        assert seen_names == {f"slice_{i:02d}.dcm" for i in range(4)}, seen_names

        # 2) Verify hard clamp <=45 MB on api.telegram.org even if config sets max_part_mb=500
        #    (Use two 26 MB incompressible files -> total ~52 MB must split into 2 parts <= 45 MB!)
        big_dir = base / "study_clamp"
        big_dir.mkdir()
        for i in range(2):
            (big_dir / f"big_{i}.dcm").write_bytes(os.urandom(26 * 1024 * 1024))
        clamp_parts = build_telegram_zip_parts(
            big_dir, base / "clamp_parts", "CLAMP", max_part_mb=500.0, telegram_api_base=DEFAULT_TG_API_BASE
        )
        assert len(clamp_parts) == 2, f"Expected 2 clamped parts, got {len(clamp_parts)}"
        assert all(p.stat().st_size <= 45 * 1024 * 1024 for p in clamp_parts)

        # 3) Word (.docx) generator produces valid document with UZ + RU and no raw '**'
        docx_out = base / "report_test.docx"
        build_bridge_report_docx(
            docx_out,
            patient_name="TEST^BEMOR",
            patient_id="P001",
            study_date="20261227",
            organ="pelvis",
            dicom_index_code="RAD-TEST01",
            file_count=18,
            size_mb=275.5,
            report_uz="**XULOSA:**\n- **Topilma:** O‘tkir patologiya aniqlanmadi.",
            report_ru="**ЗАКЛЮЧЕНИЕ:**\n- Острой патологии не выявлено.",
        )
        parsed = Document(str(docx_out))
        full_txt = "\n".join(p.text for p in parsed.paragraphs)
        assert "O‘tkir patologiya aniqlanmadi." in full_txt
        assert "Острой патологии не выявлено." in full_txt
        assert "**" not in full_txt, full_txt

        # 4) Idle-completion tracker separates 2 patients AND deduplicates late slices
        completed = []
        tracker = StudyIdleTracker(
            idle_timeout_seconds=1.0,
            dedup_window_seconds=60.0,
            on_study_complete=lambda d, info: completed.append((d.name, info["file_count"])),
        )
        assert tracker.register_file("UID_1", base / "pat1", {"patient_id": "P1"}) is True
        assert tracker.register_file("UID_1", base / "pat1", {"patient_id": "P1"}) is True
        assert tracker.register_file("UID_2", base / "pat2", {"patient_id": "P2"}) is True
        assert tracker.active_count() == 2
        time.sleep(1.15)
        tracker.flush_ready()
        assert sorted(completed) == [("pat1", 2), ("pat2", 1)], completed
        # Late trailing slice for UID_1 is ignored within dedup window
        assert tracker.register_file("UID_1", base / "pat1", {"patient_id": "P1"}) is False

        # 5) DicomScpReceiver rejects CT (0xA700) and silently accepts SR (0x0000)
        scp = DicomScpReceiver(incoming_dir=base / "inc", on_study_complete=lambda d, i: None, on_log=lambda _: None)
        ev_ct = SimpleNamespace(dataset=SimpleNamespace(Modality="CT"), file_meta=None)
        ev_sr = SimpleNamespace(dataset=SimpleNamespace(Modality="SR"), file_meta=None)
        assert scp._handle_store(ev_ct) == 0xA700
        assert scp._handle_store(ev_sr) == 0x0000

        # 6) Standby mode when API key is empty
        res_wait = process_completed_study(
            study_dir,
            {"file_count": 4, "meta": {"patient_id": "P1", "patient_name": "TEST"}},
            {"rad_api_key": "", "telegram_bot_token": "tok", "telegram_group_id": "-100123"},
            log_fn=lambda _: None,
        )
        assert res_wait["status"] == "standby_api_key", res_wait

        # 7) Server-relay mode (NO local bot token, 1 upload -> server delivers Word .docx + 1 unsplit ZIP up to 2 GB!)
        class _FakeRelayClient:
            def analyze_mri_zip(self, zip_path, **kwargs):
                assert kwargs.get("telegram_group_id") == "-100999"
                return {
                    "organ": "pelvis",
                    "dicom_index_code": "RAD-RELAY1",
                    "inference_seconds": 12.1,
                    "credits_remaining": 18,
                    "telegram_delivered": True,
                    "telegram_error": "",
                    "report_uz": "**XULOSA:** O'tkir patologiya aniqlanmadi.",
                    "report_ru": "**ЗАКЛЮЧЕНИЕ:** Острой патологии не выявлено.",
                }

        res_relay = process_completed_study(
            study_dir,
            {"file_count": 4, "meta": {"patient_id": "P2", "patient_name": "RELAY"}},
            {
                "rad_api_key": "rad_live_fake",
                "telegram_bot_token": "",
                "telegram_group_id": "-100999",
            },
            log_fn=lambda _: None,
            api_client=_FakeRelayClient(),
        )
        assert res_relay["status"] == "sent" and res_relay["delivery"] == "server_2gb" and res_relay["parts_sent"] == 1
        assert Path(res_relay["docx"]).is_file()

        # 8) Legacy local fallback delivery (only when local bot_token is explicitly provided)
        class _FakeClient:
            def analyze_mri_zip(self, zip_path, **kwargs):
                return {
                    "organ": "pelvis",
                    "dicom_index_code": "RAD-MOCK01",
                    "inference_seconds": 11.2,
                    "credits_remaining": 19,
                    "telegram_delivered": False,
                    "report_uz": "**XULOSA:** O'tkir patologiya aniqlanmadi.",
                    "report_ru": "**ЗАКЛЮЧЕНИЕ:** Острой патологии не выявлено.",
                }

        sent_docx = []
        sent_zips = []
        with patch("bridge.worker.send_telegram_document_file", side_effect=lambda tok, cid, fp, **kw: sent_docx.append((cid, Path(fp), kw.get("content_type"))) or True), \
             patch("bridge.worker.send_telegram_documents", side_effect=lambda tok, cid, ps, **kw: sent_zips.extend(ps) or len(ps)):
            res_ok = process_completed_study(
                study_dir,
                {"file_count": 4, "meta": {"patient_id": "P1", "patient_name": "ALI"}},
                {
                    "rad_api_key": "rad_live_fake",
                    "telegram_bot_token": "tok",
                    "telegram_group_id": "-100999",
                    "max_tg_part_mb": 2.0,
                },
                log_fn=lambda _: None,
                api_client=_FakeClient(),
            )
        assert res_ok["status"] == "sent" and res_ok["parts_sent"] >= 2
        assert len(sent_docx) == 1 and sent_docx[0][1].suffix == ".docx"
        assert "wordprocessingml" in sent_docx[0][2]
        assert len(sent_zips) >= 2 and all(z.suffix == ".zip" for z in sent_zips)

        # 9) v2.2 PBKDF2 settings password lock & tray icon image
        salt, digest = hash_settings_password("password")
        assert salt and digest and digest != "password"
        assert verify_settings_password("password", salt, digest) is True
        assert verify_settings_password("wrong!", salt, digest) is False
        assert verify_settings_password("", salt, digest) is False
        try:
            hash_settings_password("123")
            raise AssertionError("Expected ValueError for short password")
        except ValueError:
            pass
        cfg_pw = {"port": 11115, "rad_api_key": "rad_live_real", "settings_password": "plain"}
        assert has_settings_password(cfg_pw) is False
        set_settings_password_in_cfg(cfg_pw, "password")
        assert has_settings_password(cfg_pw) is True
        assert "settings_password" not in cfg_pw
        assert verify_settings_password("password", cfg_pw["settings_password_salt"], cfg_pw["settings_password_hash"])
        # Ensure placeholder constant matches spec
        assert MASK_PLACEHOLDER == "****"
        assert cfg_pw["rad_api_key"] != MASK_PLACEHOLDER
        icon_img = create_tray_icon_image()
        assert icon_img.size == (64, 64) and icon_img.mode == "RGBA"

    print("ALL RADCLINIC MRI BRIDGE V2.2 TESTS PASSED (CLAMP <=45MB, DOCX, SR/CT, DEDUP, DELIVERY, TRAY, PASSWORD)!")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
