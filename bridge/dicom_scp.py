from __future__ import annotations

import logging
import re
import threading
import time
from pathlib import Path
from typing import Any, Callable

import pydicom
from pynetdicom import AE, evt, AllStoragePresentationContexts
from pynetdicom.sop_class import Verification

logger = logging.getLogger(__name__)


def _safe_name(val: str, fallback: str = "study") -> str:
    cleaned = re.sub(r"[^A-Za-z0-9._-]+", "_", str(val or "").strip()).strip("._-")
    return cleaned[:48] or fallback


class StudyIdleTracker:
    """Groups incoming DICOM slices by StudyInstanceUID and fires callback once idle."""

    def __init__(
        self,
        idle_timeout_seconds: float,
        on_study_complete: Callable[[Path, dict[str, Any]], None],
    ) -> None:
        self.idle_timeout_seconds = max(1.0, float(idle_timeout_seconds))
        self.on_study_complete = on_study_complete
        self._lock = threading.Lock()
        self._active: dict[str, dict[str, Any]] = {}
        self._stop_evt = threading.Event()
        self._thread: threading.Thread | None = None

    def register_file(self, study_uid: str, study_dir: Path, meta: dict[str, Any]) -> None:
        now = time.monotonic()
        with self._lock:
            entry = self._active.get(study_uid)
            if entry is None:
                self._active[study_uid] = {
                    "study_uid": study_uid,
                    "study_dir": study_dir,
                    "file_count": 1,
                    "first_seen": now,
                    "last_seen": now,
                    "meta": dict(meta),
                }
            else:
                entry["file_count"] += 1
                entry["last_seen"] = now
                for k, v in meta.items():
                    if v and not entry["meta"].get(k):
                        entry["meta"][k] = v

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop_evt.clear()
        self._thread = threading.Thread(target=self._loop, daemon=True, name="StudyIdleTracker")
        self._thread.start()

    def stop(self) -> None:
        self._stop_evt.set()
        if self._thread:
            self._thread.join(timeout=3.0)

    def flush_ready(self) -> list[dict[str, Any]]:
        now = time.monotonic()
        ready: list[dict[str, Any]] = []
        with self._lock:
            done_keys = [
                uid
                for uid, entry in self._active.items()
                if (now - entry["last_seen"]) >= self.idle_timeout_seconds
            ]
            for uid in done_keys:
                ready.append(self._active.pop(uid))
        for item in ready:
            try:
                self.on_study_complete(item["study_dir"], item)
            except Exception as exc:
                logger.exception("on_study_complete failed for %s: %s", item["study_uid"], exc)
        return ready

    def active_count(self) -> int:
        with self._lock:
            return len(self._active)

    def _loop(self) -> None:
        poll = min(1.0, max(0.2, self.idle_timeout_seconds / 4.0))
        while not self._stop_evt.is_set():
            self.flush_ready()
            self._stop_evt.wait(poll)


class DicomScpReceiver:
    """Embedded Windows DICOM C-STORE SCP server separating incoming MRI files per patient/study."""

    def __init__(
        self,
        *,
        host: str = "0.0.0.0",
        port: int = 11112,
        ae_title: str = "RAD_BRIDGE",
        incoming_dir: Path | str = "incoming",
        idle_timeout_seconds: float = 25.0,
        reject_ct: bool = True,
        on_study_complete: Callable[[Path, dict[str, Any]], None],
        on_log: Callable[[str], None] | None = None,
    ) -> None:
        self.host = host
        self.port = int(port)
        self.ae_title = ae_title
        self.incoming_dir = Path(incoming_dir)
        self.incoming_dir.mkdir(parents=True, exist_ok=True)
        self.reject_ct = bool(reject_ct)
        self.on_log = on_log or (lambda msg: logger.info(msg))
        self.tracker = StudyIdleTracker(idle_timeout_seconds, on_study_complete)
        self._ae: AE | None = None
        self._server: Any = None

    def _log(self, msg: str) -> None:
        self.on_log(msg)

    def _handle_echo(self, event: Any) -> int:
        self._log("📡 C-ECHO (ping) qabul qilindi — MRI qurilmasi ulangan!")
        return 0x0000

    def _handle_store(self, event: Any) -> int:
        ds: pydicom.Dataset = event.dataset
        ds.file_meta = event.file_meta
        modality = str(getattr(ds, "Modality", "MR") or "MR").upper()
        if self.reject_ct and modality not in ("MR", "MRI", ""):
            self._log(f"🚫 Rad etildi: Modality={modality} (faqat MRT qabul qilinadi, KT emas!)")
            return 0xA700  # Refused

        study_uid = str(getattr(ds, "StudyInstanceUID", "") or "UNKNOWN_STUDY")
        series_uid = str(getattr(ds, "SeriesInstanceUID", "") or "UNKNOWN_SERIES")
        sop_uid = str(getattr(ds, "SOPInstanceUID", "") or f"inst_{time.time_ns()}")
        patient_id = str(getattr(ds, "PatientID", "") or "NOID")
        patient_name = str(getattr(ds, "PatientName", "") or "UNKNOWN")
        study_date = str(getattr(ds, "StudyDate", "") or time.strftime("%Y%m%d"))
        study_desc = str(getattr(ds, "StudyDescription", "") or "")
        body_part = str(getattr(ds, "BodyPartExamined", "") or "")

        folder_name = f"{_safe_name(study_date, 'date')}_{_safe_name(patient_id, 'pat')}_{_safe_name(study_uid[-10:], 'uid')}"
        study_dir = self.incoming_dir / folder_name
        series_dir = study_dir / _safe_name(series_uid[-12:], "series")
        series_dir.mkdir(parents=True, exist_ok=True)

        out_file = series_dir / f"{_safe_name(sop_uid[-16:], 'slice')}.dcm"
        try:
            ds.save_as(str(out_file), enforce_file_format=True)
        except TypeError:
            ds.save_as(str(out_file), write_like_original=False)

        self.tracker.register_file(
            study_uid,
            study_dir,
            {
                "patient_id": patient_id,
                "patient_name": patient_name,
                "study_date": study_date,
                "study_desc": study_desc,
                "body_part": body_part,
                "modality": modality,
            },
        )
        return 0x0000

    def start(self) -> None:
        ae = AE(ae_title=self.ae_title)
        ae.supported_contexts = AllStoragePresentationContexts[:120]
        ae.add_supported_context(Verification)
        handlers = [
            (evt.EVT_C_ECHO, self._handle_echo),
            (evt.EVT_C_STORE, self._handle_store),
        ]
        self.tracker.start()
        self._ae = ae
        self._server = ae.start_server(
            (self.host, self.port),
            block=False,
            evt_handlers=handlers,
        )
        self._log(f"✅ DICOM SCP server yoniq: {self.host}:{self.port} (AE Title: {self.ae_title})")

    def stop(self) -> None:
        self.tracker.stop()
        if self._server is not None:
            try:
                self._server.shutdown()
            except Exception:
                pass
            self._server = None
        if self._ae is not None:
            try:
                self._ae.shutdown()
            except Exception:
                pass
            self._ae = None
        self._log("⏹ DICOM SCP server to‘xtatildi.")
