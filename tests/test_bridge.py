from __future__ import annotations

import os
import sys
import tempfile
import time
import zipfile
from pathlib import Path
from unittest.mock import patch

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from bridge.dicom_scp import StudyIdleTracker
from bridge.worker import process_completed_study
from bridge.zip_and_telegram import build_telegram_zip_parts


def main() -> int:
    with tempfile.TemporaryDirectory() as td:
        base = Path(td)

        # 1) Multi-part >50MB-style ZIP split verification (3 incompressible 1.2 MB files -> max_part_mb=2.0)
        study_dir = base / "study_big"
        study_dir.mkdir()
        for i in range(4):
            (study_dir / f"slice_{i:02d}.dcm").write_bytes(os.urandom(900 * 1024))  # ~0.9 MB each -> ~3.6 MB total

        parts = build_telegram_zip_parts(study_dir, base / "parts", "20261227_P001", max_part_mb=2.0)
        assert len(parts) >= 2, f"Expected multi-part split, got {len(parts)}"
        seen_names = set()
        for p in parts:
            assert p.stat().st_size <= 2 * 1024 * 1024, f"Part too large: {p.stat().st_size}"
            with zipfile.ZipFile(p, "r") as zf:
                assert zf.testzip() is None
                seen_names.update(zf.namelist())
        assert seen_names == {f"slice_{i:02d}.dcm" for i in range(4)}, seen_names

        # 2) Idle-completion tracker separates 2 patients cleanly
        completed = []
        tracker = StudyIdleTracker(idle_timeout_seconds=1.0, on_study_complete=lambda d, info: completed.append((d.name, info["file_count"])))
        tracker.register_file("UID_1", base / "pat1", {"patient_id": "P1"})
        tracker.register_file("UID_1", base / "pat1", {"patient_id": "P1"})
        tracker.register_file("UID_2", base / "pat2", {"patient_id": "P2"})
        assert tracker.active_count() == 2
        time.sleep(1.15)
        tracker.flush_ready()
        assert sorted(completed) == [("pat1", 2), ("pat2", 1)], completed

        # 3) Standby mode when API key is empty (does NOT crash or call Telegram)
        res_wait = process_completed_study(
            study_dir,
            {"file_count": 4, "meta": {"patient_id": "P1", "patient_name": "TEST"}},
            {"rad_api_key": "", "telegram_bot_token": "tok", "telegram_group_id": "-100123"},
            log_fn=lambda _: None,
        )
        assert res_wait["status"] == "standby_api_key", res_wait

        # 4) Full mocked API + Telegram delivery with split ZIP parts
        class _FakeClient:
            def analyze_mri_zip(self, zip_path, **kwargs):
                return {
                    "organ": "brain",
                    "dicom_index_code": "RAD-MOCK01",
                    "inference_seconds": 11.2,
                    "credits_remaining": 19,
                    "report_uz": "XULOSA: O'tkir patologiya aniqlanmadi.",
                }

        sent_msgs = []
        sent_docs = []
        with patch("bridge.worker.send_telegram_message", side_effect=lambda tok, cid, txt, **kw: sent_msgs.append((cid, txt)) or True), \
             patch("bridge.worker.send_telegram_documents", side_effect=lambda tok, cid, ps, **kw: sent_docs.extend(ps) or len(ps)):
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
        assert len(sent_msgs) == 1 and "RAD-MOCK01" in sent_msgs[0][1]
        assert len(sent_docs) >= 2

    print("ALL RADCLINIC MRI BRIDGE TESTS PASSED (MULTI-PART ZIP, IDLE TRACKER, API STANDBY & TG DELIVERY)!")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
