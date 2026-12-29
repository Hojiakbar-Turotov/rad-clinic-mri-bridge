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

from bridge.api_client import _build_multipart_stream
from bridge.dicom_pull import StudyCompletionTracker, _is_non_diagnostic_series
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
        with zipfile.ZipFile(docx_out, "r") as zf_doc:
            doc_xml = zf_doc.read("word/document.xml").decode("utf-8")
        br_pos = doc_xml.find('w:type="page"')
        assert br_pos > 0, "Expected page break between Uzbek (page 1) and Russian (page 2)"
        assert "O‘ZBEKCHA XULOSA" in doc_xml[:br_pos] and "O‘tkir patologiya aniqlanmadi." in doc_xml[:br_pos]
        assert "KICHIK CHANOQ A’ZOLARINING MRT TEKSHIRUVI BAYONNOMASI" in doc_xml[:br_pos]
        assert "РУССКОЕ ЗАКЛЮЧЕНИЕ" not in doc_xml[:br_pos]
        assert "РУССКОЕ ЗАКЛЮЧЕНИЕ" in doc_xml[br_pos:] and "Острой патологии не выявлено." in doc_xml[br_pos:]
        assert "ПРОТОКОЛ МРТ-ИССЛЕДОВАНИЯ ОРГАНОВ МАЛОГО ТАЗА" in doc_xml[br_pos:]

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
        # Explicit manual re-pull clears dedup and allows processing again
        tracker.clear_dedup("UID_1")
        assert tracker.register_file("UID_1", base / "pat1", {"patient_id": "P1"}) is True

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

        # 10) v2.3 3-layer StudyCompletionTracker tests
        state_file = base / "processed_studies.json"
        tracker_p = StudyCompletionTracker(
            state_path=state_file,
            min_series_count=4,
            study_settle_seconds=180.0,
            fast_finish_seconds=30.0,
        )
        # Seed existing morning exam -> never auto-pulled
        old_st = {"study_uid": "UID_OLD", "patient_id": "OLD1", "study_date": "20261228", "study_time": "080000", "num_series": 16, "num_instances": 30}
        assert tracker_p.seed_existing([old_st]) == 1
        r0, _ = tracker_p.evaluate([old_st], now_ts=1000.0)
        assert r0 == []

        # Localizer-only (<4 series) ignored
        loc_st = {"study_uid": "UID_NEW1", "patient_id": "P100", "study_date": "20261228", "study_time": "100000", "num_series": 2, "num_instances": 10}
        assert tracker_p.evaluate([old_st, loc_st], now_ts=1000.0)[0] == []

        # Active scan grows -> timer resets, NOT pulled early
        scan_a = {**loc_st, "num_series": 8, "num_instances": 18}
        assert tracker_p.evaluate([old_st, scan_a], now_ts=1000.0)[0] == []
        scan_b = {**loc_st, "num_series": 12, "num_instances": 25}
        assert tracker_p.evaluate([old_st, scan_b], now_ts=1120.0)[0] == []
        assert tracker_p.evaluate([old_st, scan_b], now_ts=1250.0)[0] == []  # only 130s stable

        # Stable for >= 180s -> confirmed complete & pulled!
        r_done, _ = tracker_p.evaluate([old_st, scan_b], now_ts=1305.0)
        assert len(r_done) == 1 and r_done[0]["study_uid"] == "UID_NEW1"
        tracker_p.mark_done("UID_NEW1", scan_b)
        assert tracker_p.evaluate([old_st, scan_b], now_ts=2000.0)[0] == []  # never double-pulled!

        # Next-patient fast-finish (30s) on UID_NEW2 when UID_NEW3 starts
        st2 = {"study_uid": "UID_NEW2", "patient_id": "P200", "study_date": "20261228", "study_time": "110000", "num_series": 10, "num_instances": 20}
        st3 = {"study_uid": "UID_NEW3", "patient_id": "P300", "study_date": "20261228", "study_time": "111500", "num_series": 3, "num_instances": 8}
        assert tracker_p.evaluate([st2], now_ts=3000.0)[0] == []
        r_ff, _ = tracker_p.evaluate([st2, st3], now_ts=3035.0)
        assert len(r_ff) == 1 and r_ff[0]["study_uid"] == "UID_NEW2"

        # 11) v2.4.2 file-like _MultipartStreamReader sends ONLY Content-Length (NO Transfer-Encoding: chunked!)
        import requests
        stream_zip = base / "stream_test.zip"
        stream_zip.write_bytes(os.urandom(700 * 1024))
        up_events: list[tuple[int, int]] = []
        ct_hdr, total_len, reader = _build_multipart_stream(
            {"organ": "pelvis", "patient_label": "TEST"},
            "dicom_zip",
            stream_zip,
            "application/zip",
            on_progress=lambda s, t: up_events.append((s, t)),
        )
        assert len(reader) == total_len
        chunks: list[bytes] = []
        try:
            while True:
                blk = reader.read(8192)
                if not blk:
                    break
                chunks.append(blk)
        finally:
            reader.close()
        body_bytes = b"".join(chunks)
        assert ct_hdr.startswith("multipart/form-data; boundary=")
        assert len(body_bytes) == total_len, f"Content-Length mismatch: {len(body_bytes)} != {total_len}"
        assert b'name="dicom_zip"; filename="stream_test.zip"' in body_bytes
        assert up_events and up_events[-1][0] == stream_zip.stat().st_size
        assert [s for s, _ in up_events] == sorted(s for s, _ in up_events)

        ct_hdr2, total_len2, reader2 = _build_multipart_stream(
            {"organ": "pelvis"},
            "dicom_zip",
            stream_zip,
            "application/zip",
        )
        try:
            prep = requests.Request(
                "POST",
                "https://rad-assistant.uz/api/v1/mri/analyze",
                headers={"Content-Type": ct_hdr2},
                data=reader2,
            ).prepare()
            assert "Transfer-Encoding" not in prep.headers, f"Unexpected Transfer-Encoding: {prep.headers}"
            assert prep.headers.get("Content-Length") == str(total_len2), prep.headers
        finally:
            reader2.close()

        prog_events: list[tuple[int, str]] = []

        class _ProgFakeClient:
            def analyze_mri_zip(self, zip_path, **kwargs):
                cb = kwargs.get("on_upload_progress")
                if cb:
                    cb(50, 100)
                    cb(100, 100)
                return {
                    "organ": "pelvis",
                    "dicom_index_code": "RAD-PROG01",
                    "inference_seconds": 0.2,
                    "credits_remaining": 17,
                    "telegram_delivered": True,
                    "telegram_error": "",
                    "report_uz": "**XULOSA:** Norma.",
                    "report_ru": "**ЗАКЛЮЧЕНИЕ:** Норма.",
                }

        res_prog = process_completed_study(
            study_dir,
            {"file_count": 4, "meta": {"patient_id": "P9", "patient_name": "PROG"}},
            {"rad_api_key": "rad_live_fake", "telegram_bot_token": "", "telegram_group_id": "-100999"},
            log_fn=lambda _: None,
            on_progress=lambda p, m: prog_events.append((p, m)),
            api_client=_ProgFakeClient(),
        )
        assert res_prog["status"] == "sent"
        pcts = [p for p, _ in prog_events]
        assert pcts and pcts[-1] == 100, pcts
        assert pcts == sorted(pcts), f"Non-monotonic progress: {pcts}"

        # 12) v2.5.0 non-diagnostic series filter
        assert _is_non_diagnostic_series("SR", "PhoenixZIPReport") is True
        assert _is_non_diagnostic_series("MR", "localizer") is True
        assert _is_non_diagnostic_series("MR", "AAhead_scout_MPR_sag") is True
        assert _is_non_diagnostic_series("MR", "localizer_haste") is True
        assert _is_non_diagnostic_series("SC", "Screenshot") is True
        assert _is_non_diagnostic_series("MR", "t1_qtse_cor_p2_320") is False
        assert _is_non_diagnostic_series("MR", "t2_tse_tra") is False
        assert _is_non_diagnostic_series("MR", "ep2d_diff_3scan_trace_p2_TRACEW") is False

        # 13) v2.6.0 StudyCompletionTracker: 900s settle (survives 611s contrast pause) + 180s next-patient fast-finish
        tr26 = StudyCompletionTracker(
            state_path=base / "processed_v26.json",
            min_series_count=4,
            study_settle_seconds=900.0,
            fast_finish_seconds=180.0,
            max_auto_repulls=0,
        )
        neck_early = {
            "study_uid": "UID_NECK",
            "patient_id": "3908499",
            "study_date": "20261229",
            "study_time": "085933",
            "num_series": 5,
            "num_instances": 15,
            "mr_series": 4,
            "diagnostic_mr_series": 1,
            "mr_instances": 5,
            "latest_series_time": "090823",
        }
        assert tr26.evaluate([neck_early], now_ts=1000.0)[0] == []
        assert tr26.evaluate([neck_early], now_ts=2000.0)[0] == []  # 1000s later, still only 1 diag series!

        brain_pre = {
            "study_uid": "UID_BRAIN",
            "patient_id": "3913674",
            "study_date": "20261229",
            "study_time": "175829",
            "num_series": 20,
            "num_instances": 30,
            "mr_series": 19,
            "diagnostic_mr_series": 15,
            "mr_instances": 22,
            "latest_series_time": "182141",
        }
        assert tr26.evaluate([brain_pre], now_ts=2000.0)[0] == []
        # 611s contrast pause (longest measured on MAGNETOM Altea) MUST NOT pull early!
        assert tr26.evaluate([brain_pre], now_ts=2611.0)[0] == []
        # Post-contrast series arrives -> timer resets
        brain_post = {**brain_pre, "num_series": 21, "diagnostic_mr_series": 16, "mr_instances": 23, "latest_series_time": "182831"}
        assert tr26.evaluate([brain_post], now_ts=2620.0)[0] == []
        assert tr26.evaluate([brain_post], now_ts=3500.0)[0] == []  # 880s < 900s
        # Same-patient 2nd study MUST NOT trigger fast-finish
        same_pat_next = {
            "study_uid": "UID_SAME_PAT",
            "patient_id": "3913674",
            "study_date": "20261229",
            "study_time": "183200",
            "num_series": 5,
            "num_instances": 10,
            "mr_series": 4,
            "diagnostic_mr_series": 3,
            "mr_instances": 5,
            "latest_series_time": "183500",
        }
        assert tr26.evaluate([brain_post, same_pat_next], now_ts=2900.0)[0] == []  # 280s stable, same patient_id!
        # Scout-only next patient (diag=0) or 1-series next patient (diag=1) MUST NOT trigger fast-finish
        next_scout = {**same_pat_next, "study_uid": "UID_NEXT", "patient_id": "NEXT1", "diagnostic_mr_series": 0}
        next_one = {**next_scout, "diagnostic_mr_series": 1}
        assert tr26.evaluate([brain_post, next_scout], now_ts=2900.0)[0] == []
        assert tr26.evaluate([brain_post, next_one], now_ts=2900.0)[0] == []
        # Different patient with >= 2 diagnostic MR series -> fast-finish waits full 180s
        next_diag2 = {**next_scout, "diagnostic_mr_series": 2}
        assert tr26.evaluate([brain_post, next_diag2], now_ts=2790.0)[0] == []  # 170s < 180s
        r_ff26, _ = tr26.evaluate([brain_post, next_diag2], now_ts=2805.0)  # 185s >= 180s
        assert len(r_ff26) == 1 and r_ff26[0]["study_uid"] == "UID_BRAIN"

        # 14) v2.6.0 default max_auto_repulls=0 prevents double-billing & flags done_with_new_series
        base_st = {
            "study_uid": "UID_RP",
            "patient_id": "RP1",
            "patient_name": "TEST BEMOR",
            "study_date": "20261229",
            "study_time": "100000",
            "study_desc": "Body Abdomen",
            "num_series": 7,
            "num_instances": 12,
            "mr_series": 6,
            "diagnostic_mr_series": 5,
            "mr_instances": 8,
            "latest_series_time": "100500",
        }
        tr_nodup = StudyCompletionTracker(
            state_path=base / "processed_nodup.json",
            min_series_count=4,
            study_settle_seconds=10.0,
            fast_finish_seconds=5.0,
        )
        assert tr_nodup.max_auto_repulls == 0
        tr_nodup.mark_done("UID_RP", base_st)
        plus_two = {**base_st, "num_series": 10, "diagnostic_mr_series": 7, "mr_instances": 10, "latest_series_time": "101000"}
        assert tr_nodup.is_candidate_for_series_check(plus_two) is True
        assert tr_nodup.evaluate([plus_two], now_ts=5200.0)[0] == []
        assert tr_nodup.evaluate([plus_two], now_ts=6200.0)[0] == []  # NO silent 2nd pull!
        snap_new = tr_nodup.get_live_snapshot([plus_two], now_ts=6200.0)
        assert snap_new is not None and snap_new["status"] == "done_with_new_series", snap_new

        # Explicit opt-in max_auto_repulls=1 still works
        tr_rp = StudyCompletionTracker(
            state_path=base / "processed_rp.json",
            min_series_count=4,
            study_settle_seconds=10.0,
            fast_finish_seconds=5.0,
            max_auto_repulls=1,
        )
        tr_rp.mark_done("UID_RP", base_st)
        plus_one = {**base_st, "num_series": 9, "diagnostic_mr_series": 6, "mr_instances": 9, "latest_series_time": "100800"}
        assert tr_rp.evaluate([plus_one], now_ts=5000.0)[0] == []
        assert tr_rp.evaluate([plus_one], now_ts=5100.0)[0] == []
        assert tr_rp.evaluate([plus_two], now_ts=5200.0)[0] == []
        r_rp1, _ = tr_rp.evaluate([plus_two], now_ts=5215.0)
        assert len(r_rp1) == 1 and r_rp1[0]["study_uid"] == "UID_RP"
        tr_rp.mark_done("UID_RP", plus_two)
        plus_five = {**base_st, "num_series": 14, "diagnostic_mr_series": 10, "mr_instances": 14, "latest_series_time": "102000"}
        assert tr_rp.evaluate([plus_five], now_ts=6000.0)[0] == []
        assert tr_rp.evaluate([plus_five], now_ts=6200.0)[0] == []

        # 15) v2.5.0 StudyIdleTracker pin_study / unpin_study during C-MOVE
        pin_done: list[str] = []
        pin_tracker = StudyIdleTracker(
            idle_timeout_seconds=1.0,
            on_study_complete=lambda _d, info: pin_done.append(info["study_uid"]),
        )
        pin_tracker.pin_study("UID_PIN")
        assert pin_tracker.register_file("UID_PIN", base / "pin_dir", {"patient_id": "PIN"}) is True
        time.sleep(1.15)
        pin_tracker.flush_ready()
        assert pin_done == [], f"Pinned study flushed prematurely: {pin_done}"
        pin_tracker.unpin_study("UID_PIN")
        pin_tracker.flush_ready()
        assert pin_done == [], "Study should wait full idle timeout after unpin"
        time.sleep(1.15)
        pin_tracker.flush_ready()
        assert pin_done == ["UID_PIN"], pin_done

        # 16) v2.6.0 get_live_snapshot() countdowns + manual mark_done() dedup
        tr_snap = StudyCompletionTracker(
            state_path=base / "processed_snap.json",
            min_series_count=4,
            study_settle_seconds=900.0,
            fast_finish_seconds=180.0,
        )
        cur_st = {
            "study_uid": "UID_CUR",
            "patient_id": "P500",
            "patient_name": "ACTIVE PAT",
            "study_date": "20261229",
            "study_time": "110000",
            "study_desc": "Body Abdomen",
            "num_series": 10,
            "num_instances": 15,
            "mr_series": 9,
            "diagnostic_mr_series": 8,
            "mr_instances": 10,
            "latest_series_time": "111500",
        }
        assert tr_snap.evaluate([cur_st], now_ts=1000.0)[0] == []
        s1 = tr_snap.get_live_snapshot([cur_st], now_ts=1120.0)
        assert s1 is not None and s1["status"] == "waiting_settle", s1
        assert s1["stable_seconds"] == 120 and s1["target_settle_seconds"] == 900, s1
        newer_st = {**cur_st, "study_uid": "UID_NEWP", "patient_id": "P501", "study_time": "113000", "diagnostic_mr_series": 2}
        tr_snap.mark_done("UID_CUR", cur_st)  # simulate 1-click manual send
        assert tr_snap.evaluate([cur_st, newer_st], now_ts=1500.0)[0] == []
        assert tr_snap.evaluate([cur_st, newer_st], now_ts=2500.0)[0] == []

    print("ALL RADCLINIC MRI BRIDGE V2.6 TESTS PASSED (HYBRID 900s/180s, NO DOUBLE-BILL, LIVE SNAPSHOT, DIAG FILTER, PIN, LIVE PROGRESS)!")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
