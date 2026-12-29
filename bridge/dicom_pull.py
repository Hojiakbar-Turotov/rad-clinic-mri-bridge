from __future__ import annotations

import json
import re
import threading
import time
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable

import pydicom
from pydicom.dataset import Dataset
from pynetdicom import AE, ALL_TRANSFER_SYNTAXES, build_role, evt
from pynetdicom.sop_class import (
    StudyRootQueryRetrieveInformationModelFind,
    StudyRootQueryRetrieveInformationModelGet,
    StudyRootQueryRetrieveInformationModelMove,
    Verification,
)

MR_GET_SOP_CLASSES: tuple[str, ...] = (
    "1.2.840.10008.5.1.4.1.1.4",     # MR Image Storage
    "1.2.840.10008.5.1.4.1.1.4.1",   # Enhanced MR Image Storage
    "1.2.840.10008.5.1.4.1.1.4.3",   # Enhanced MR Color Image Storage
    "1.2.840.10008.5.1.4.1.1.4.2",   # MR Spectroscopy Storage
    "1.2.840.10008.5.1.4.1.1.88.11", # Basic Text SR
    "1.2.840.10008.5.1.4.1.1.88.22", # Enhanced SR
    "1.2.840.10008.5.1.4.1.1.88.33", # Comprehensive SR
    "1.2.840.10008.5.1.4.1.1.11.1",  # Grayscale Softcopy Presentation State
    "1.2.840.10008.5.1.4.1.1.7",     # Secondary Capture
)

SILENT_HELPER_MODALITIES = {"SR", "PR", "KO", "OT", "SC", "SEG", "REG"}
_NON_DIAGNOSTIC_DESC_RE = re.compile(
    r"(locali[zs]er|scout|survey|autoalign|calibrat|3[-_ ]?pl|\bloc\b|phoenix)",
    re.IGNORECASE,
)


def _is_non_diagnostic_series(modality: str, series_desc: str) -> bool:
    mod = str(modality or "").strip().upper()
    if mod in SILENT_HELPER_MODALITIES:
        return True
    if mod and mod not in ("MR", "MRI"):
        return True
    return bool(_NON_DIAGNOSTIC_DESC_RE.search(str(series_desc or "").strip()))


def _safe_name(val: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9._-]+", "_", str(val or "").strip()).strip("_")
    return cleaned[:48] or "ANON"


def _parse_int(val: Any, default: int = 0) -> int:
    try:
        s = str(val or "").strip()
        if not s:
            return default
        return int(float(s))
    except (TypeError, ValueError):
        return default


def _study_sort_key(study: dict[str, Any]) -> tuple[str, str]:
    d = re.sub(r"\D+", "", str(study.get("study_date") or ""))[:8]
    t = re.sub(r"\D+", "", str(study.get("study_time") or ""))[:6].ljust(6, "0")
    return d, t


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def query_mri_studies(
    host: str,
    port: int,
    remote_ae: str,
    local_ae: str,
    *,
    days_back: int = 0,
    timeout: int = 12,
) -> list[dict[str, Any]]:
    """Query MR studies from an MRI scanner / PACS via DICOM C-FIND (Study Root)."""
    host = str(host or "").strip()
    remote_ae = str(remote_ae or "").strip()
    local_ae = str(local_ae or "RAD_BRIDGE").strip() or "RAD_BRIDGE"
    if not host or not remote_ae:
        raise ValueError("MRI IP va AE Title ko‘rsatilmagan.")

    ae = AE(ae_title=local_ae[:16])
    ae.acse_timeout = timeout
    ae.dimse_timeout = timeout
    ae.network_timeout = timeout
    ae.add_requested_context(StudyRootQueryRetrieveInformationModelFind)

    today = date.today()
    if days_back > 0:
        start_d = (today - timedelta(days=int(days_back))).strftime("%Y%m%d")
        date_query = f"{start_d}-{today.strftime('%Y%m%d')}"
    else:
        date_query = today.strftime("%Y%m%d")

    assoc = ae.associate(host, int(port), ae_title=remote_ae[:16])
    if not assoc.is_established:
        raise ConnectionError(f"MRI ({host}:{port}, AE={remote_ae}) bilan DICOM aloqa o‘rnatilmadi.")

    studies: list[dict[str, Any]] = []
    try:
        ds = Dataset()
        ds.QueryRetrieveLevel = "STUDY"
        ds.StudyDate = date_query
        ds.StudyTime = ""
        ds.ModalitiesInStudy = "MR"
        ds.StudyInstanceUID = ""
        ds.PatientID = ""
        ds.PatientName = ""
        ds.StudyDescription = ""
        ds.NumberOfStudyRelatedSeries = ""
        ds.NumberOfStudyRelatedInstances = ""

        for status, ident in assoc.send_c_find(ds, StudyRootQueryRetrieveInformationModelFind):
            if status and status.Status in (0xFF00, 0xFF01) and ident is not None:
                uid = str(getattr(ident, "StudyInstanceUID", "") or "").strip()
                if not uid:
                    continue
                studies.append(
                    {
                        "study_uid": uid,
                        "patient_id": str(getattr(ident, "PatientID", "") or "UNKNOWN").strip(),
                        "patient_name": str(getattr(ident, "PatientName", "") or "UNKNOWN").strip(),
                        "study_date": str(getattr(ident, "StudyDate", "") or "").strip(),
                        "study_time": str(getattr(ident, "StudyTime", "") or "").strip(),
                        "study_desc": str(getattr(ident, "StudyDescription", "") or "").strip(),
                        "num_series": _parse_int(getattr(ident, "NumberOfStudyRelatedSeries", 0)),
                        "num_instances": _parse_int(getattr(ident, "NumberOfStudyRelatedInstances", 0)),
                    }
                )
    finally:
        if assoc.is_established:
            assoc.release()

    studies.sort(key=_study_sort_key, reverse=True)
    return studies


def query_study_series_summary(
    host: str,
    port: int,
    remote_ae: str,
    local_ae: str,
    study_uid: str,
    *,
    timeout: int = 12,
) -> dict[str, Any]:
    """Query SERIES-level metadata for one study to count real diagnostic MR series."""
    host = str(host or "").strip()
    remote_ae = str(remote_ae or "").strip()
    local_ae = str(local_ae or "RAD_BRIDGE").strip() or "RAD_BRIDGE"
    uid = str(study_uid or "").strip()
    if not host or not remote_ae or not uid:
        raise ValueError("MRI IP, AE Title yoki StudyInstanceUID ko‘rsatilmagan.")

    ae = AE(ae_title=local_ae[:16])
    ae.acse_timeout = timeout
    ae.dimse_timeout = timeout
    ae.network_timeout = timeout
    ae.add_requested_context(StudyRootQueryRetrieveInformationModelFind)

    assoc = ae.associate(host, int(port), ae_title=remote_ae[:16])
    if not assoc.is_established:
        raise ConnectionError(f"MRI ({host}:{port}, AE={remote_ae}) bilan SERIES C-FIND aloqa o‘rnatilmadi.")

    total_series = 0
    total_instances = 0
    mr_series = 0
    diagnostic_mr_series = 0
    mr_instances = 0
    latest_series_time = ""
    try:
        ds = Dataset()
        ds.QueryRetrieveLevel = "SERIES"
        ds.StudyInstanceUID = uid
        ds.SeriesInstanceUID = ""
        ds.SeriesNumber = ""
        ds.SeriesTime = ""
        ds.Modality = ""
        ds.SeriesDescription = ""
        ds.NumberOfSeriesRelatedInstances = ""

        for status, ident in assoc.send_c_find(ds, StudyRootQueryRetrieveInformationModelFind):
            if status and status.Status in (0xFF00, 0xFF01) and ident is not None:
                total_series += 1
                mod = str(getattr(ident, "Modality", "") or "").strip().upper()
                desc = str(getattr(ident, "SeriesDescription", "") or "").strip()
                n_inst = _parse_int(getattr(ident, "NumberOfSeriesRelatedInstances", 0))
                total_instances += n_inst

                st_raw = re.sub(r"\D+", "", str(getattr(ident, "SeriesTime", "") or ""))[:6]
                if len(st_raw) == 6 and st_raw > latest_series_time:
                    latest_series_time = st_raw

                if mod in ("", "MR", "MRI"):
                    mr_series += 1
                    mr_instances += n_inst
                    if not _is_non_diagnostic_series(mod, desc):
                        diagnostic_mr_series += 1
    finally:
        if assoc.is_established:
            assoc.release()

    return {
        "total_series": total_series,
        "total_instances": total_instances,
        "mr_series": mr_series,
        "diagnostic_mr_series": diagnostic_mr_series,
        "mr_instances": mr_instances,
        "latest_series_time": latest_series_time,
    }


def test_mri_connection(
    host: str,
    port: int,
    remote_ae: str,
    local_ae: str,
    *,
    timeout: int = 10,
) -> tuple[bool, str, int]:
    """Run C-ECHO + today's MR C-FIND against the MRI scanner."""
    host = str(host or "").strip()
    remote_ae = str(remote_ae or "").strip()
    local_ae = str(local_ae or "RAD_BRIDGE").strip() or "RAD_BRIDGE"
    if not host or not remote_ae:
        return False, "MRI IP va AE Title kiriting.", 0

    ae = AE(ae_title=local_ae[:16])
    ae.acse_timeout = timeout
    ae.dimse_timeout = timeout
    ae.network_timeout = timeout
    ae.add_requested_context(Verification)
    ae.add_requested_context(StudyRootQueryRetrieveInformationModelFind)
    ae.add_requested_context(StudyRootQueryRetrieveInformationModelMove)
    ae.add_requested_context(StudyRootQueryRetrieveInformationModelGet)

    try:
        assoc = ae.associate(host, int(port), ae_title=remote_ae[:16])
        if not assoc.is_established:
            return False, f"Ulanmadi: {host}:{port} (AE={remote_ae}). IP/port yoki AE Title ni tekshiring.", 0
        try:
            st = assoc.send_c_echo()
            echo_ok = bool(st and st.Status == 0x0000)
            cmove_ok = any(
                str(cx.abstract_syntax) == str(StudyRootQueryRetrieveInformationModelMove)
                for cx in assoc.accepted_contexts
            )
            cget_ok = any(
                str(cx.abstract_syntax) == str(StudyRootQueryRetrieveInformationModelGet)
                for cx in assoc.accepted_contexts
            )
        finally:
            if assoc.is_established:
                assoc.release()
        if not echo_ok:
            return False, "C-ECHO muvaffaqiyatsiz.", 0
        studies = query_mri_studies(host, port, remote_ae, local_ae, days_back=0, timeout=timeout)
        modes = []
        if cmove_ok:
            modes.append("C-MOVE ✅")
        if cget_ok:
            modes.append("C-GET ✅")
        mode_hint = " · ".join(modes) if modes else "Retrieve yo‘q"
        return True, f"✅ MRI ulandi ({host}:{port}, {remote_ae}) · {mode_hint} · Bugun: {len(studies)} ta MRT", len(studies)
    except Exception as exc:
        return False, f"MRI ulanish xatosi: {exc}", 0


class StudyCompletionTracker:
    """Hybrid safe study completion detector to avoid pulling in-progress MRI scans.

    Rules:
    1) Ignore studies with `diagnostic_mr_series < min_series_count` (localizers/scouts/SR excluded).
    2) Reset stability timer whenever series/instance counts or latest series time change.
    3) Confirm study complete when EITHER:
       - stable for `study_settle_seconds` (default 900s = 15 min, covers contrast pauses), OR
       - a strictly newer patient (different `patient_id`, same `study_date`, strictly greater
         `study_time`, and >= 2 real diagnostic MR series) has started AND this study has been
         stable for `fast_finish_seconds` (default 180s = 3 min).
    4) Default `max_auto_repulls = 0` prevents silent double-billing; newly added series on an
       already-sent study are surfaced as `done_with_new_series` in `get_live_snapshot()`.
    """

    def __init__(
        self,
        state_path: Path | str | None = None,
        *,
        min_series_count: int = 4,
        study_settle_seconds: float = 900.0,
        fast_finish_seconds: float = 180.0,
        retry_cooldown_seconds: float = 120.0,
        max_auto_repulls: int = 0,
    ) -> None:
        self.state_path = Path(state_path) if state_path else None
        self.min_series_count = max(1, int(min_series_count))
        self.study_settle_seconds = max(5.0, float(study_settle_seconds))
        self.fast_finish_seconds = max(5.0, float(fast_finish_seconds))
        self.retry_cooldown_seconds = max(10.0, float(retry_cooldown_seconds))
        self.max_auto_repulls = max(0, int(max_auto_repulls))
        self._lock = threading.Lock()
        self._persisted: dict[str, dict[str, Any]] = {}
        self._live: dict[str, dict[str, Any]] = {}
        self._load()

    def _load(self) -> None:
        if not self.state_path or not self.state_path.is_file():
            return
        try:
            data = json.loads(self.state_path.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                self._persisted = data
        except Exception:
            self._persisted = {}

    def _save(self) -> None:
        if not self.state_path:
            return
        try:
            self.state_path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.state_path.with_suffix(".tmp")
            tmp.write_text(json.dumps(self._persisted, ensure_ascii=False, indent=2), encoding="utf-8")
            tmp.replace(self.state_path)
        except Exception:
            pass

    def has_persisted_state(self) -> bool:
        with self._lock:
            return bool(self._persisted)

    def seed_existing(self, studies: list[dict[str, Any]]) -> int:
        added = 0
        with self._lock:
            now_iso = _utc_now_iso()
            for st in studies:
                uid = str(st.get("study_uid") or "").strip()
                if not uid or uid in self._persisted:
                    continue
                self._persisted[uid] = {
                    "status": "seen_before_start",
                    "patient_id": str(st.get("patient_id") or ""),
                    "study_date": str(st.get("study_date") or ""),
                    "updated_at": now_iso,
                }
                added += 1
            if added:
                self._save()
        return added

    @staticmethod
    def _compute_newest_active_by_date(studies: list[dict[str, Any]]) -> dict[str, list[tuple[str, str, str]]]:
        """Collect (study_time, patient_id, study_uid) tuples for active studies per date."""
        active_by_date: dict[str, list[tuple[str, str, str]]] = {}
        for st in studies:
            uid = str(st.get("study_uid") or "").strip()
            if not uid:
                continue
            d, t = _study_sort_key(st)
            if not d:
                continue
            if "diagnostic_mr_series" in st:
                is_active = _parse_int(st.get("diagnostic_mr_series")) >= 2
            else:
                is_active = _parse_int(st.get("num_series")) >= 2
            if is_active:
                pid = str(st.get("patient_id") or "").strip()
                active_by_date.setdefault(d, []).append((t, pid, uid))
        return active_by_date

    @staticmethod
    def _has_newer_patient(
        sd: str,
        st_time: str,
        pid: str,
        uid: str,
        active_by_date: dict[str, list[tuple[str, str, str]]],
    ) -> bool:
        if not sd:
            return False
        pid_norm = str(pid or "").strip()
        for other_t, other_pid, other_uid in active_by_date.get(sd, ()):
            if other_uid == uid:
                continue
            if other_t <= st_time:
                continue
            if pid_norm and other_pid and other_pid == pid_norm:
                continue
            return True
        return False

    def is_candidate_for_series_check(self, st: dict[str, Any]) -> bool:
        uid = str(st.get("study_uid") or "").strip()
        if not uid or _parse_int(st.get("num_series")) < 2:
            return False
        with self._lock:
            prev = self._persisted.get(uid)
            if not prev:
                return True
            p_status = str(prev.get("status") or "")
            if p_status in ("seen_before_start", "pulling"):
                return False
            if p_status == "failed":
                return time.time() >= float(prev.get("retry_after_ts") or 0.0)
            if p_status == "done":
                pulled_diag = _parse_int(prev.get("pulled_diag_series"))
                pulled_ns = _parse_int(prev.get("pulled_num_series"))
                return pulled_diag > 0 and _parse_int(st.get("num_series")) >= pulled_ns + 2
            return True

    def evaluate(
        self,
        studies: list[dict[str, Any]],
        *,
        now_ts: float | None = None,
    ) -> tuple[list[dict[str, Any]], list[str]]:
        now = time.time() if now_ts is None else float(now_ts)
        ready: list[dict[str, Any]] = []
        logs: list[str] = []

        active_by_date = self._compute_newest_active_by_date(studies)

        with self._lock:
            for st in studies:
                uid = str(st.get("study_uid") or "").strip()
                if not uid:
                    continue
                has_diag = "diagnostic_mr_series" in st
                ns = _parse_int(st.get("num_series"))
                ni = _parse_int(st.get("num_instances"))
                diag_ns = _parse_int(st.get("diagnostic_mr_series")) if has_diag else ns
                mr_ns = _parse_int(st.get("mr_series")) if "mr_series" in st else ns
                mr_ni = _parse_int(st.get("mr_instances")) if "mr_instances" in st else ni
                latest_st = str(st.get("latest_series_time") or "").strip()
                pid = str(st.get("patient_id") or uid[-8:])

                prev = self._persisted.get(uid)
                is_repull = False
                prev_repull_count = 0
                if prev:
                    p_status = str(prev.get("status") or "")
                    prev_repull_count = _parse_int(prev.get("repull_count"))
                    if p_status in ("pulling", "seen_before_start"):
                        continue
                    if p_status == "done":
                        prev_diag = _parse_int(prev.get("pulled_diag_series"))
                        if (
                            has_diag
                            and prev_diag > 0
                            and prev_repull_count < self.max_auto_repulls
                            and diag_ns >= prev_diag + 2
                        ):
                            is_repull = True
                        else:
                            continue
                    if p_status == "failed":
                        retry_at = float(prev.get("retry_after_ts") or 0.0)
                        if now < retry_at:
                            continue

                sig = (ns, ni, mr_ns, diag_ns, mr_ni, latest_st)
                if diag_ns < self.min_series_count:
                    live = self._live.get(uid)
                    if ns >= 2 and (live is None or live.get("sig") != sig):
                        logs.append(f"⏳ Skan davom etmoqda: {pid} ({diag_ns}/{self.min_series_count} diagnostik seriya, jami {ns})")
                    self._live[uid] = {"sig": sig, "last_changed": now}
                    continue

                live = self._live.get(uid)
                if live is None or live.get("sig") != sig:
                    self._live[uid] = {"sig": sig, "last_changed": now}
                    if is_repull:
                        prev_diag = _parse_int((prev or {}).get("pulled_diag_series"))
                        logs.append(
                            f"🔄 Qo‘shimcha diagnostik seriyalar aniqlandi: {pid} ({prev_diag} → {diag_ns} seriya)..."
                        )
                    else:
                        logs.append(f"⏳ Skan davom etmoqda: {pid} ({diag_ns} diagnostik / {ns} jami seriya, {mr_ni} fayl)")
                    continue

                stable_s = now - float(live["last_changed"])
                sd, st_time = _study_sort_key(st)
                newer_patient_started = self._has_newer_patient(
                    sd, st_time, str(st.get("patient_id") or ""), uid, active_by_date
                )

                is_done = (stable_s >= self.study_settle_seconds) or (
                    newer_patient_started and stable_s >= self.fast_finish_seconds
                )
                if is_done:
                    reason = (
                        f"keyingi bemor boshlandi ({int(stable_s)}s barqaror)"
                        if newer_patient_started and stable_s < self.study_settle_seconds
                        else f"{int(stable_s)}s davomida yangi seriya yo‘q"
                    )
                    self._persisted[uid] = {
                        "status": "pulling",
                        "patient_id": pid,
                        "study_date": sd,
                        "repull_count": prev_repull_count + (1 if is_repull else 0),
                        "updated_at": _utc_now_iso(),
                    }
                    self._save()
                    logs.append(f"✅ Yakunlandi: {pid} ({diag_ns} diagnostik / {ns} jami seriya, {mr_ni} fayl — {reason})")
                    ready.append(st)

        return ready, logs

    def get_live_snapshot(
        self,
        studies: list[dict[str, Any]],
        *,
        now_ts: float | None = None,
    ) -> dict[str, Any] | None:
        """Return a UI-friendly snapshot of the current active (or newest completed) study."""
        now = time.time() if now_ts is None else float(now_ts)
        sorted_studies = sorted(studies, key=_study_sort_key, reverse=True)
        active_by_date = self._compute_newest_active_by_date(sorted_studies)

        def _build_snap(st: dict[str, Any], status: str, prev: dict[str, Any] | None) -> dict[str, Any]:
            uid = str(st.get("study_uid") or "").strip()
            has_diag = "diagnostic_mr_series" in st
            ns = _parse_int(st.get("num_series"))
            ni = _parse_int(st.get("num_instances"))
            diag_ns = _parse_int(st.get("diagnostic_mr_series")) if has_diag else ns
            mr_ni = _parse_int(st.get("mr_instances")) if "mr_instances" in st else ni
            sd, st_time = _study_sort_key(st)
            pid = str(st.get("patient_id") or uid[-8:])
            live = self._live.get(uid)
            stable_s = max(0, int(now - float(live["last_changed"]))) if live else 0
            newer_active = self._has_newer_patient(
                sd, st_time, str(st.get("patient_id") or ""), uid, active_by_date
            )
            target_s = int(self.fast_finish_seconds if newer_active else self.study_settle_seconds)
            return {
                "study_uid": uid,
                "patient_id": pid,
                "patient_name": str(st.get("patient_name") or ""),
                "study_date": sd,
                "study_time": str(st.get("study_time") or ""),
                "study_desc": str(st.get("study_desc") or ""),
                "num_series": ns,
                "diagnostic_mr_series": diag_ns,
                "mr_instances": mr_ni,
                "stable_seconds": stable_s,
                "target_settle_seconds": target_s,
                "newer_patient_active": newer_active,
                "status": status,
                "pulled_diag_series": _parse_int((prev or {}).get("pulled_diag_series")),
                "raw_study": dict(st),
            }

        fallback_done: dict[str, Any] | None = None
        with self._lock:
            for st in sorted_studies:
                uid = str(st.get("study_uid") or "").strip()
                if not uid:
                    continue
                prev = self._persisted.get(uid)
                p_status = str((prev or {}).get("status") or "")
                if p_status == "seen_before_start":
                    continue
                if p_status == "done":
                    if fallback_done is None:
                        has_diag = "diagnostic_mr_series" in st
                        diag_ns = _parse_int(st.get("diagnostic_mr_series")) if has_diag else _parse_int(st.get("num_series"))
                        prev_diag = _parse_int((prev or {}).get("pulled_diag_series"))
                        st_label = (
                            "done_with_new_series"
                            if has_diag and prev_diag > 0 and diag_ns >= prev_diag + 2
                            else "done"
                        )
                        fallback_done = _build_snap(st, st_label, prev)
                    continue
                if p_status == "pulling":
                    return _build_snap(st, "pulling", prev)
                if p_status == "failed":
                    return _build_snap(st, "failed", prev)
                has_diag = "diagnostic_mr_series" in st
                diag_ns = _parse_int(st.get("diagnostic_mr_series")) if has_diag else _parse_int(st.get("num_series"))
                status = "waiting_settle" if diag_ns >= self.min_series_count else "scanning"
                return _build_snap(st, status, prev)
        return fallback_done

    def mark_pulling(self, study_uid: str, meta: dict[str, Any] | None = None) -> None:
        uid = str(study_uid or "").strip()
        if not uid:
            return
        with self._lock:
            self._persisted[uid] = {
                "status": "pulling",
                "patient_id": str((meta or {}).get("patient_id") or ""),
                "study_date": str((meta or {}).get("study_date") or ""),
                "updated_at": _utc_now_iso(),
            }
            self._save()

    def mark_done(self, study_uid: str, meta: dict[str, Any] | None = None) -> None:
        uid = str(study_uid or "").strip()
        if not uid:
            return
        m = meta or {}
        with self._lock:
            existing = self._persisted.get(uid) or {}
            record: dict[str, Any] = {
                "status": "done",
                "patient_id": str(m.get("patient_id") or existing.get("patient_id") or ""),
                "study_date": str(m.get("study_date") or existing.get("study_date") or ""),
                "repull_count": _parse_int(existing.get("repull_count")),
                "updated_at": _utc_now_iso(),
            }
            if "num_series" in m:
                record["pulled_num_series"] = _parse_int(m.get("num_series"))
            if "num_instances" in m:
                record["pulled_num_instances"] = _parse_int(m.get("num_instances"))
            if "mr_series" in m:
                record["pulled_mr_series"] = _parse_int(m.get("mr_series"))
            if "diagnostic_mr_series" in m:
                record["pulled_diag_series"] = _parse_int(m.get("diagnostic_mr_series"))
            if "mr_instances" in m:
                record["pulled_mr_instances"] = _parse_int(m.get("mr_instances"))
            self._persisted[uid] = record
            self._live.pop(uid, None)
            self._save()

    def mark_failed(self, study_uid: str, reason: str = "") -> None:
        uid = str(study_uid or "").strip()
        if not uid:
            return
        with self._lock:
            self._persisted[uid] = {
                "status": "failed",
                "error": str(reason or "")[:200],
                "retry_after_ts": time.time() + self.retry_cooldown_seconds,
                "updated_at": _utc_now_iso(),
            }
            self._save()


def retrieve_study_cget(
    host: str,
    port: int,
    remote_ae: str,
    local_ae: str,
    study_uid: str,
    dest_root: Path | str,
    *,
    reject_ct: bool = True,
    timeout: int = 300,
    on_log: Callable[[str], None] | None = None,
    on_progress: Callable[[int, str], None] | None = None,
) -> dict[str, Any]:
    """Download an entire MR study directly from the MRI scanner via C-GET."""
    log = on_log or (lambda _m: None)
    prog = on_progress or (lambda _p, _t: None)
    dest_base = Path(dest_root)
    dest_base.mkdir(parents=True, exist_ok=True)
    saved_files = 0
    saved_dir: Path | None = None
    study_meta: dict[str, Any] = {"study_uid": study_uid}
    saved_sops: set[str] = set()

    def _handle_store(event: Any) -> int:
        nonlocal saved_files, saved_dir
        try:
            ds = event.dataset
            ds.file_meta = event.file_meta
            mod = str(getattr(ds, "Modality", "") or "").upper()
            if mod in SILENT_HELPER_MODALITIES:
                return 0x0000
            if reject_ct and mod and mod not in ("MR", "MRI"):
                log(f"⛔ Rad etildi (faqat MRT): Modality={mod}")
                return 0xA700
            sop = str(getattr(ds, "SOPInstanceUID", "") or "")
            if sop and sop in saved_sops:
                return 0x0000
            if sop:
                saved_sops.add(sop)

            pid = _safe_name(getattr(ds, "PatientID", "") or "ANON")
            sdate = _safe_name(getattr(ds, "StudyDate", "") or time.strftime("%Y%m%d"))
            if saved_dir is None:
                uid_tail = _safe_name(str(study_uid)[-10:])
                saved_dir = dest_base / f"{sdate}_{pid}_{uid_tail}"
                saved_dir.mkdir(parents=True, exist_ok=True)
                study_meta.update(
                    {
                        "patient_id": str(getattr(ds, "PatientID", "") or pid),
                        "patient_name": str(getattr(ds, "PatientName", "") or "UNKNOWN"),
                        "study_date": str(getattr(ds, "StudyDate", "") or sdate),
                        "modality": mod or "MR",
                    }
                )
            out_name = f"mr_{saved_files + 1:04d}.dcm"
            ds.save_as(str(saved_dir / out_name), enforce_file_format=True)
            saved_files += 1
            prog(min(30, 5 + saved_files), f"📥 MRI dan olinmoqda ({pid}): {saved_files} ta fayl")
            if saved_files == 1 or saved_files % 10 == 0:
                log(f"📥 MRI dan olinmoqda: {pid} — {saved_files} ta fayl")
            return 0x0000
        except Exception as exc:
            log(f"⚠️ C-GET fayl saqlash xatosi: {exc}")
            return 0xC001

    ae = AE(ae_title=(str(local_ae or "RAD_BRIDGE").strip() or "RAD_BRIDGE")[:16])
    ae.acse_timeout = 15
    ae.dimse_timeout = timeout
    ae.network_timeout = 30
    ae.add_requested_context(StudyRootQueryRetrieveInformationModelGet)

    roles = []
    for sop in MR_GET_SOP_CLASSES:
        ae.add_requested_context(sop, ALL_TRANSFER_SYNTAXES)
        roles.append(build_role(sop, scp_role=True))

    handlers = [(evt.EVT_C_STORE, _handle_store)]
    assoc = ae.associate(
        str(host).strip(),
        int(port),
        ae_title=str(remote_ae).strip()[:16],
        ext_neg=roles,
        evt_handlers=handlers,
    )
    if not assoc.is_established:
        raise ConnectionError(f"C-GET aloqa o‘rnatilmadi: {host}:{port} (AE={remote_ae})")

    try:
        ds_q = Dataset()
        ds_q.QueryRetrieveLevel = "STUDY"
        ds_q.StudyInstanceUID = study_uid
        for status, _ident in assoc.send_c_get(ds_q, StudyRootQueryRetrieveInformationModelGet):
            if status and status.Status not in (0x0000, 0xFF00, 0xFF01):
                if status.Status in (0xB000,):
                    continue
                log(f"ℹ️ C-GET holat kodi: 0x{status.Status:04X}")
    finally:
        if assoc.is_established:
            assoc.release()

    if saved_dir is None or saved_files == 0:
        return {"ok": False, "error": "C-GET da MRT fayllar kelmadi.", "file_count": 0}
    return {
        "ok": True,
        "study_dir": saved_dir,
        "file_count": saved_files,
        "meta": study_meta,
    }


def retrieve_study_cmove(
    host: str,
    port: int,
    remote_ae: str,
    local_ae: str,
    move_dest_ae: str,
    study_uid: str,
    *,
    timeout: int = 300,
    on_log: Callable[[str], None] | None = None,
    on_progress: Callable[[int, str], None] | None = None,
) -> tuple[bool, str]:
    """Ask the MRI scanner to push a study via C-MOVE to our local C-STORE SCP."""
    log = on_log or (lambda _m: None)
    prog = on_progress or (lambda _p, _t: None)
    ae = AE(ae_title=(str(local_ae or "RAD_BRIDGE").strip() or "RAD_BRIDGE")[:16])
    ae.acse_timeout = 15
    ae.dimse_timeout = timeout
    ae.network_timeout = 30
    ae.add_requested_context(StudyRootQueryRetrieveInformationModelMove)

    assoc = ae.associate(str(host).strip(), int(port), ae_title=str(remote_ae).strip()[:16])
    if not assoc.is_established:
        return False, f"C-MOVE aloqa o‘rnatilmadi: {host}:{port}"
    try:
        ds_q = Dataset()
        ds_q.QueryRetrieveLevel = "STUDY"
        ds_q.StudyInstanceUID = study_uid
        final_status = None
        completed = 0
        failed = 0
        remaining = 0
        log(f"📤 C-MOVE so‘rovi yuborildi ({remote_ae} → {move_dest_ae})...")
        prog(5, f"📤 C-MOVE so‘rovi yuborildi ({remote_ae} → {move_dest_ae})...")
        for status, _ident in assoc.send_c_move(
            ds_q,
            str(move_dest_ae).strip()[:16],
            StudyRootQueryRetrieveInformationModelMove,
        ):
            if status:
                final_status = status.Status
                c_val = getattr(status, "NumberOfCompletedSuboperations", None)
                f_val = getattr(status, "NumberOfFailedSuboperations", None)
                r_val = getattr(status, "NumberOfRemainingSuboperations", None)
                if c_val is not None:
                    completed = int(c_val)
                if f_val is not None:
                    failed = int(f_val)
                if r_val is not None:
                    remaining = int(r_val)
                total = max(1, completed + remaining + failed)
                if status.Status in (0xFF00, 0xFF01):
                    pct = int(5 + 25 * (completed / total))
                    prog(min(29, pct), f"📥 MRI dan olinmoqda: {completed}/{total} fayl")
        if final_status in (0x0000, 0xB000):
            if completed == 0:
                return False, f"C-MOVE da 0 ta fayl yuborildi (xato={failed})."
            if final_status == 0xB000 and failed > 0 and failed >= completed:
                return False, f"C-MOVE qisman uzildi ({completed} ta keldi, {failed} ta xato)."
            prog(30, f"📥 MRI dan olindi ({completed} ta fayl) — yakunlanishi kutilmoqda...")
            if failed:
                log(f"⚠️ C-MOVE yakunlandi ({completed} ta yuborildi, {failed} ta xato).")
            else:
                log(f"✅ C-MOVE yakunlandi ({completed} ta fayl yuborildi)")
            return True, f"C-MOVE yakunlandi ({completed} ta fayl yuborildi)."
        if final_status == 0xA801:
            return False, "C-MOVE rad etildi (0xA801): MRI konsolida AE Title ro‘yxatdan o‘tmagan."
        return False, f"C-MOVE holat kodi: {hex(final_status) if final_status is not None else 'None'}"
    finally:
        if assoc.is_established:
            assoc.release()


class MriAutoPuller:
    """Background daemon polling the MRI scanner and auto-pulling completed MR studies."""

    def __init__(
        self,
        get_cfg: Callable[[], dict[str, Any]],
        on_study_ready: Callable[[Path, dict[str, Any]], None],
        on_log: Callable[[str], None] | None = None,
        on_progress: Callable[[int, str], None] | None = None,
        state_path: Path | str | None = None,
        on_cmove_begin: Callable[[str], None] | None = None,
        on_cmove_end: Callable[[str, bool], None] | None = None,
        on_active_study: Callable[[dict[str, Any] | None], None] | None = None,
    ) -> None:
        self._get_cfg = get_cfg
        self._on_study_ready = on_study_ready
        self._log = on_log or (lambda _m: None)
        self._prog = on_progress or (lambda _p, _t: None)
        self._on_cmove_begin = on_cmove_begin
        self._on_cmove_end = on_cmove_end
        self._on_active_study = on_active_study
        self.tracker = StudyCompletionTracker(state_path=state_path)
        self._stop_evt = threading.Event()
        self._thread: threading.Thread | None = None
        self._seeded = False

    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop_evt.clear()
        self._thread = threading.Thread(target=self._run_loop, name="MriAutoPuller", daemon=True)
        self._thread.start()
        self._log("🔄 MRI avto-olish monitori yoqildi (tekshiruv yakunlangach avtomatik yuklaydi).")

    def stop(self) -> None:
        self._stop_evt.set()
        if self._thread is not None and self._thread.is_alive():
            self._thread.join(timeout=3.0)
        self._thread = None

    def is_running(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    def _run_loop(self) -> None:
        last_err_ts = 0.0
        while not self._stop_evt.is_set():
            cfg = self._get_cfg()
            poll_s = max(10.0, float(cfg.get("poll_interval_seconds") or 30.0))
            if not cfg.get("auto_pull_enabled", True):
                self._stop_evt.wait(poll_s)
                continue
            host = str(cfg.get("mri_host") or "").strip()
            port = int(cfg.get("mri_port") or 104)
            remote_ae = str(cfg.get("mri_ae_title") or "").strip()
            local_ae = str(cfg.get("ae_title") or "RAD_BRIDGE").strip()
            if not host or not remote_ae:
                self._stop_evt.wait(poll_s)
                continue

            self.tracker.min_series_count = max(1, int(cfg.get("min_series_count") or 4))
            self.tracker.study_settle_seconds = max(5.0, float(cfg.get("study_settle_seconds") or 900.0))
            self.tracker.fast_finish_seconds = max(15.0, float(cfg.get("fast_finish_seconds") or 180.0))
            self.tracker.max_auto_repulls = max(0, int(cfg.get("max_auto_repulls") or 0))

            try:
                studies = query_mri_studies(host, port, remote_ae, local_ae, days_back=0, timeout=12)
                if not self._seeded:
                    self._seeded = True
                    if not cfg.get("pull_existing_on_start", False) and not self.tracker.has_persisted_state():
                        n_seed = self.tracker.seed_existing(studies)
                        if n_seed:
                            self._log(f"ℹ️ Ishga tushishdan oldingi {n_seed} ta MRT o‘tkazib yuborildi — yangi yakunlanganlar olinadi.")
                        self._stop_evt.wait(poll_s)
                        continue

                newest_uids = {
                    st["study_uid"]
                    for st in studies[:2]
                    if st.get("study_uid") and _parse_int(st.get("num_series")) >= 2
                }
                for st in studies:
                    uid = str(st.get("study_uid") or "").strip()
                    if not uid:
                        continue
                    if self.tracker.is_candidate_for_series_check(st) or uid in newest_uids:
                        try:
                            s_info = query_study_series_summary(host, port, remote_ae, local_ae, uid, timeout=12)
                            st["mr_series"] = s_info["mr_series"]
                            st["diagnostic_mr_series"] = s_info["diagnostic_mr_series"]
                            st["mr_instances"] = s_info["mr_instances"]
                            st["latest_series_time"] = s_info["latest_series_time"]
                        except Exception as s_exc:
                            self._log(f"⚠️ SERIES tekshiruv xatosi ({st.get('patient_id') or uid[-8:]}): {s_exc}")

                ready, logs = self.tracker.evaluate(studies)
                for m in logs:
                    self._log(m)
                if self._on_active_study:
                    self._on_active_study(self.tracker.get_live_snapshot(studies))

                for st in ready:
                    if self._stop_evt.is_set():
                        break
                    uid = st["study_uid"]
                    pid = st.get("patient_id") or uid[-8:]
                    mode = str(cfg.get("retrieve_mode") or "C-GET").strip().upper()
                    if mode == "C-MOVE":
                        self._log(f"📤 Avto C-MOVE boshlandi ({pid})...")
                        self._prog(5, f"📤 Avto C-MOVE boshlandi ({pid})...")
                        ok_mv = False
                        msg_mv = ""
                        if self._on_cmove_begin:
                            self._on_cmove_begin(uid)
                        try:
                            ok_mv, msg_mv = retrieve_study_cmove(
                                host,
                                port,
                                remote_ae,
                                local_ae,
                                local_ae,
                                uid,
                                on_log=self._log,
                                on_progress=self._prog,
                            )
                        finally:
                            if self._on_cmove_end:
                                self._on_cmove_end(uid, ok_mv)
                        if ok_mv:
                            self.tracker.mark_done(uid, st)
                            if self._on_active_study:
                                self._on_active_study(self.tracker.get_live_snapshot(studies))
                        else:
                            self.tracker.mark_failed(uid, msg_mv)
                            self._log(f"❌ C-MOVE xato ({pid}): {msg_mv}")
                    else:
                        res = retrieve_study_cget(
                            host,
                            port,
                            remote_ae,
                            local_ae,
                            uid,
                            Path(cfg.get("incoming_dir") or "./incoming"),
                            reject_ct=bool(cfg.get("reject_ct", True)),
                            on_log=self._log,
                            on_progress=self._prog,
                        )
                        if res.get("ok"):
                            merged_meta = dict(st)
                            merged_meta.update(res.get("meta") or {})
                            self.tracker.mark_done(uid, merged_meta)
                            if self._on_active_study:
                                self._on_active_study(self.tracker.get_live_snapshot(studies))
                            info = {
                                "study_uid": uid,
                                "study_dir": res["study_dir"],
                                "file_count": res["file_count"],
                                "meta": merged_meta,
                            }
                            threading.Thread(
                                target=self._on_study_ready,
                                args=(res["study_dir"], info),
                                daemon=True,
                            ).start()
                        else:
                            err_txt = str(res.get("error") or "Fayl kelmadi")
                            self.tracker.mark_failed(uid, err_txt)
                            self._log(f"⚠️ C-GET bo‘sh ({pid}): {err_txt} (Siemens MRI uchun Usul = C-MOVE tanlang)")
            except Exception as exc:
                now = time.time()
                if now - last_err_ts > 60.0:
                    last_err_ts = now
                    self._log(f"⚠️ MRI monitor xatosi: {exc}")

            self._stop_evt.wait(poll_s)
