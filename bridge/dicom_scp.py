from __future__ import annotations

import hashlib
import logging
import re
import threading
import time
from pathlib import Path
from typing import Any, Callable

import pydicom
from pynetdicom import AE, ALL_TRANSFER_SYNTAXES, AllStoragePresentationContexts, evt
from pynetdicom.sop_class import Verification
from pynetdicom import sop_class as _sop_class

logger = logging.getLogger(__name__)

_NON_MRI_IMAGING_MODALITIES = {
    "CT", "CR", "DX", "US", "XA", "RF", "MG", "NM", "PT", "BMD", "IO", "PX", "OPT", "OCT",
}
_SIDECAR_MODALITIES = {"SR", "PR", "KO", "REG", "SEG", "DOC", "OT", "SC"}

_PRIORITY_SOP_NAMES = (
    "MRImageStorage",
    "EnhancedMRImageStorage",
    "MRSpectroscopyStorage",
    "EnhancedMRColorImageStorage",
    "LegacyConvertedEnhancedMRImageStorage",
    "SecondaryCaptureImageStorage",
    "BasicTextSRStorage",
    "EnhancedSRStorage",
    "ComprehensiveSRStorage",
    "GrayscaleSoftcopyPresentationStateStorage",
)


def _safe_name(val: str, fallback: str = "study") -> str:
    cleaned = re.sub(r"[^A-Za-z0-9._-]+", "_", str(val or "").strip()).strip("._-")
    return cleaned[:48] or fallback


class StudyIdleTracker:
    """Groups incoming DICOM slices by StudyInstanceUID and fires callback once idle."""

    MAX_PIN_SECONDS = 600.0

    def __init__(
        self,
        idle_timeout_seconds: float,
        on_study_complete: Callable[[Path, dict[str, Any]], None],
        dedup_window_seconds: float = 90.0,
        on_progress: Callable[[int, str], None] | None = None,
    ) -> None:
        self.idle_timeout_seconds = max(1.0, float(idle_timeout_seconds))
        self.on_study_complete = on_study_complete
        self.dedup_window_seconds = max(0.0, float(dedup_window_seconds))
        self.on_progress = on_progress
        self._lock = threading.Lock()
        self._dispatched_lock = threading.Lock()
        self._recent_dispatched: dict[str, float] = {}
        self._active: dict[str, dict[str, Any]] = {}
        self._pinned: dict[str, float] = {}
        self._stop_evt = threading.Event()
        self._thread: threading.Thread | None = None

    def pin_study(self, study_uid: str) -> None:
        """Prevent idle flush while an active C-MOVE transfer is in progress."""
        with self._lock:
            self._pinned[study_uid] = time.monotonic()

    def unpin_study(self, study_uid: str) -> None:
        """Release C-MOVE pin and refresh last_seen so full idle timeout runs afterward."""
        now = time.monotonic()
        with self._lock:
            self._pinned.pop(study_uid, None)
            entry = self._active.get(study_uid)
            if entry is not None:
                entry["last_seen"] = now

    def clear_dedup(self, study_uid: str) -> None:
        """Clear dedup entry so an explicit manual re-pull is processed immediately."""
        with self._dispatched_lock:
            self._recent_dispatched.pop(study_uid, None)

    def register_file(self, study_uid: str, study_dir: Path, meta: dict[str, Any]) -> bool:
        now = time.monotonic()
        with self._dispatched_lock:
            prev_ts = self._recent_dispatched.get(study_uid)
            if prev_ts is not None and (now - prev_ts) < self.dedup_window_seconds:
                return False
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
        return True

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
        waiting_snapshot: list[tuple[str, float, int]] = []
        with self._lock:
            expired_pins = [
                uid
                for uid, pin_ts in self._pinned.items()
                if (now - pin_ts) >= self.MAX_PIN_SECONDS
            ]
            for uid in expired_pins:
                self._pinned.pop(uid, None)
            done_keys = [
                uid
                for uid, entry in self._active.items()
                if uid not in self._pinned and (now - entry["last_seen"]) >= self.idle_timeout_seconds
            ]
            for uid in done_keys:
                ready.append(self._active.pop(uid))
            for entry in self._active.values():
                pid = str((entry.get("meta") or {}).get("patient_id") or entry["study_uid"][-8:])
                waiting_snapshot.append((pid, max(0.0, now - entry["last_seen"]), int(entry.get("file_count") or 0)))
        if not ready and waiting_snapshot and self.on_progress is not None:
            pid, elapsed, cnt = max(waiting_snapshot, key=lambda x: x[1])
            frac = min(1.0, elapsed / max(1.0, self.idle_timeout_seconds))
            pct = 30 + int(5 * frac)
            self.on_progress(
                pct,
                f"⏳ Yakunlanish kutilmoqda ({pid}): {int(elapsed)}/{int(self.idle_timeout_seconds)}s ({cnt} fayl)",
            )
        if ready:
            with self._dispatched_lock:
                # Prune expired entries
                cutoff = now - self.dedup_window_seconds
                for old_uid in [k for k, ts in self._recent_dispatched.items() if ts < cutoff]:
                    self._recent_dispatched.pop(old_uid, None)
                for item in ready:
                    self._recent_dispatched[item["study_uid"]] = now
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
        idle_timeout_seconds: float = 45.0,
        reject_ct: bool = True,
        on_study_complete: Callable[[Path, dict[str, Any]], None],
        on_log: Callable[[str], None] | None = None,
        on_progress: Callable[[int, str], None] | None = None,
    ) -> None:
        self.host = host
        self.port = int(port)
        self.ae_title = ae_title
        self.incoming_dir = Path(incoming_dir)
        self.incoming_dir.mkdir(parents=True, exist_ok=True)
        self.reject_ct = bool(reject_ct)
        self.on_log = on_log or (lambda msg: logger.info(msg))
        self.on_progress = on_progress
        self.tracker = StudyIdleTracker(idle_timeout_seconds, on_study_complete, on_progress=on_progress)
        self._ae: AE | None = None
        self._server: Any = None
        self._recv_counts: dict[str, int] = {}
        self._dedup_logged: set[str] = set()
        self._recv_lock = threading.Lock()

    def allow_study_repull(self, study_uid: str) -> None:
        """Allow an explicit manual re-pull of a recently dispatched study."""
        self.tracker.clear_dedup(study_uid)
        with self._recv_lock:
            self._recv_counts.pop(study_uid, None)
            self._dedup_logged.discard(study_uid)

    def begin_cmove_pull(self, study_uid: str) -> None:
        """Clear dedup and pin study so C-STORE idle timeout never fires mid-C-MOVE."""
        self.allow_study_repull(study_uid)
        self.tracker.pin_study(study_uid)

    def end_cmove_pull(self, study_uid: str, ok: bool = True) -> None:
        """Unpin study after C-MOVE completes so full idle timeout runs before processing."""
        self.tracker.unpin_study(study_uid)

    def _log(self, msg: str) -> None:
        self.on_log(msg)

    def _handle_echo(self, event: Any) -> int:
        self._log("📡 C-ECHO (ping) qabul qilindi — MRI qurilmasi ulangan!")
        return 0x0000

    def _handle_store(self, event: Any) -> int:
        ds: pydicom.Dataset = event.dataset
        ds.file_meta = event.file_meta
        modality = str(getattr(ds, "Modality", "MR") or "MR").strip().upper()
        if self.reject_ct and modality in _NON_MRI_IMAGING_MODALITIES:
            self._log(f"🚫 Rad etildi: Modality={modality} (faqat MRT qabul qilinadi!)")
            return 0xA700  # Refused

        if modality in _SIDECAR_MODALITIES:
            # Acknowledge Siemens/GE/Philips SR/PR/KO/OT/SC helper objects silently without aborting transfer
            return 0x0000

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
        series_dir = study_dir / _safe_name(series_uid[-16:], "series")
        series_dir.mkdir(parents=True, exist_ok=True)

        short_hash = hashlib.sha1(sop_uid.encode("utf-8")).hexdigest()[:6]
        out_file = series_dir / f"{_safe_name(sop_uid[-24:], 'slice')}_{short_hash}.dcm"
        try:
            ds.save_as(str(out_file), enforce_file_format=True)
        except TypeError:
            ds.save_as(str(out_file), write_like_original=False)

        accepted = self.tracker.register_file(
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
        if accepted:
            with self._recv_lock:
                cnt = self._recv_counts.get(study_uid, 0) + 1
                self._recv_counts[study_uid] = cnt
            if self.on_progress is not None:
                self.on_progress(min(30, 10 + cnt), f"📥 Qabul qilinmoqda ({patient_id}): {cnt} ta fayl")
            if cnt == 1 or cnt % 5 == 0:
                self._log(f"📥 Qabul qilinmoqda: {patient_id} ({modality}) — {cnt} ta fayl")
        else:
            with self._recv_lock:
                first_skip = study_uid not in self._dedup_logged
                if first_skip:
                    self._dedup_logged.add(study_uid)
            if first_skip:
                self._log(f"ℹ️ Dublikat o‘tkazib yuborildi ({patient_id} — yaqinda yuborilgan).")
        return 0x0000

    def _build_ae(self) -> AE:
        ae = AE(ae_title=self.ae_title)
        ae.add_supported_context(Verification)
        added: set[str] = {str(Verification)}

        for sop_name in _PRIORITY_SOP_NAMES:
            uid = getattr(_sop_class, sop_name, None)
            if uid is None:
                continue
            uid_str = str(uid)
            if uid_str in added:
                continue
            ae.add_supported_context(uid, ALL_TRANSFER_SYNTAXES)
            added.add(uid_str)

        for cx in AllStoragePresentationContexts:
            if len(added) >= 127:
                break
            uid_str = str(cx.abstract_syntax)
            if uid_str in added:
                continue
            ae.add_supported_context(cx.abstract_syntax, ALL_TRANSFER_SYNTAXES)
            added.add(uid_str)
        return ae

    def start(self) -> None:
        ae = self._build_ae()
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
