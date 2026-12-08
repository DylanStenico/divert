import os
import re
import sys
import gzip
import hmac
import uuid
import math
import time
import queue
import json
import logging
from logging.handlers import RotatingFileHandler
import threading
import datetime
from concurrent.futures import ThreadPoolExecutor
from typing import Dict, List, Any, Optional, Tuple
import openpyxl
from flask import Flask, render_template, request, jsonify, Response, stream_with_context, send_from_directory


def resource_path(relative_path: str) -> str:
    base_path = getattr(sys, "_MEIPASS", os.path.abspath("."))
    return os.path.join(base_path, relative_path)


from weather_engine import (
    is_night_utc,
    compute_wind_components,
    parse_metar_raw,
    parse_taf_raw,
    get_taf_conditions_at_hour,
    fetch_live_metar_taf,
    fetch_station_metadata,
    pick_newer_metar,
    pick_newer_taf,
)

from notam_engine import (
    fetch_live_notams_and_snowtams,
    merge_notam_cache_entry,
    evaluate_airport_notams,
    get_slot_blocking_reasons,
    serialize_notam_eval_for_ui,
    make_empty_notam_entry,
)

app = Flask(
    __name__,
    template_folder=resource_path("templates"),
)

# Look for LUT ALT DESIG. v1.1.xlsx first (next to .exe / cwd, then bundled), fallback to v1.0
def _resolve_excel_path() -> str:
    env_p = os.environ.get("ALT_EXCEL_PATH")
    if env_p and os.path.exists(env_p):
        return env_p
    for fname in ("LUT ALT DESIG. v1.1.xlsx", "LUT ALT DESIG. v1.0.xlsx"):
        if os.path.exists(fname):
            return fname
        rp = resource_path(fname)
        if os.path.exists(rp):
            return rp
    return "LUT ALT DESIG. v1.1.xlsx"



def log_verbose(tag: str, msg: str) -> None:
    ts = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%d %H:%M:%SZ")
    print(f"[{ts}] [{tag}] {msg}", flush=True)


# ==============================================================================
# AUDIT LOG FILE (chi modifica qualunque cosa, da quale IP e quando)
# ==============================================================================
AUDIT_LOG_PATH = os.environ.get("AUDIT_LOG_PATH", "audit.log").strip() or "audit.log"
AUDIT_LOCK = threading.Lock()
_audit_logger = logging.getLogger("divert.audit")
_audit_logger.setLevel(logging.INFO)
_audit_logger.propagate = False
if not _audit_logger.handlers:
    _fh = RotatingFileHandler(AUDIT_LOG_PATH, maxBytes=2 * 1024 * 1024, backupCount=3, encoding="utf-8")
    _fh.setFormatter(logging.Formatter("%(message)s"))
    _audit_logger.addHandler(_fh)


def get_client_ip() -> str:
    """Estrae l'IP reale del client anche dietro reverse proxy (es. Render.com)."""
    try:
        xff = request.headers.get("X-Forwarded-For", "").strip()
        if xff:
            first_ip = xff.split(",")[0].strip()
            if first_ip:
                return first_ip[:64]
        xri = request.headers.get("X-Real-IP", "").strip()
        if xri:
            return xri[:64]
        return (request.remote_addr or "unknown")[:64]
    except RuntimeError:
        return "server-internal"


def get_client_ua() -> str:
    try:
        ua = request.headers.get("User-Agent", "unknown").strip()
        ua = re.sub(r"[\r\n|]+", " ", ua)
        return ua[:120]
    except RuntimeError:
        return "server-internal"


def audit_event(action: str, details: str = "") -> None:
    ts = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%d %H:%M:%SZ")
    ip = get_client_ip()
    ua = get_client_ua()
    line = f"{ts} | IP={ip} | ACTION={action}"
    if details:
        line += f" | {details}"
    line += f" | UA={ua}"
    with AUDIT_LOCK:
        _audit_logger.info(line)
    print(f"[AUDIT] {line}", flush=True)


# ==============================================================================
# SECURITY & RATE LIMIT CONFIG (OPERATIONAL_PIN letto da Environment Variable)
# ==============================================================================
MAX_SSE_CLIENTS = 8
FORCE_REFRESH_COOLDOWN_SEC = 30
FORCE_REFRESH_LOCK = threading.Lock()
LAST_FORCE_REFRESH_MONO: float = 0.0
STATUS_RATE_WINDOW_SEC = 10.0
STATUS_RATE_MAX_PER_TAB = 3       # Max 3 chiamate /api/status ogni 10s per singola scheda (con cid)
STATUS_RATE_MAX_LEGACY_IP = 4     # Max 4 chiamate /api/status ogni 10s per IP per vecchie tab senza cid
STATUS_RATE_MAX_NAT_IP = 24       # Tetto globale per IP condiviso NAT (fino a 8 PC contemporanei in sala)
STATUS_RATE_LOCK = threading.Lock()
_STATUS_REQ_TIMESTAMPS: Dict[str, List[float]] = {}
_ICAO_RE = re.compile(r"^[A-Z0-9]{4}$")


def check_status_rate_limit(ip: str, cid: str = "") -> Tuple[bool, int]:
    """
    Rate limit NAT-friendly per /api/status:
    - Se presente cid valido (tab aggiornata): max 3 req/10s per scheda + tetto globale 24 req/10s per IP NAT.
    - Se cid assente (vecchia tab non ricaricata): max 4 req/10s per IP.
    """
    now_mono = time.monotonic()
    has_cid = bool(cid and _CID_RE.match(cid))
    with STATUS_RATE_LOCK:
        if len(_STATUS_REQ_TIMESTAMPS) > 300:
            stale_keys = [k for k, ts_list in _STATUS_REQ_TIMESTAMPS.items() if not ts_list or (now_mono - ts_list[-1]) > 60.0]
            for k in stale_keys:
                _STATUS_REQ_TIMESTAMPS.pop(k, None)

        if has_cid:
            tab_key = f"tab:{ip}:{cid}"
            nat_key = f"nat:{ip}"
            tab_ts = [t for t in _STATUS_REQ_TIMESTAMPS.get(tab_key, []) if (now_mono - t) < STATUS_RATE_WINDOW_SEC]
            nat_ts = [t for t in _STATUS_REQ_TIMESTAMPS.get(nat_key, []) if (now_mono - t) < STATUS_RATE_WINDOW_SEC]
            if len(tab_ts) >= STATUS_RATE_MAX_PER_TAB:
                retry_sec = max(1, int(math.ceil(STATUS_RATE_WINDOW_SEC - (now_mono - tab_ts[0]))))
                _STATUS_REQ_TIMESTAMPS[tab_key] = tab_ts
                return False, retry_sec
            if len(nat_ts) >= STATUS_RATE_MAX_NAT_IP:
                retry_sec = max(1, int(math.ceil(STATUS_RATE_WINDOW_SEC - (now_mono - nat_ts[0]))))
                _STATUS_REQ_TIMESTAMPS[nat_key] = nat_ts
                return False, retry_sec
            tab_ts.append(now_mono)
            nat_ts.append(now_mono)
            _STATUS_REQ_TIMESTAMPS[tab_key] = tab_ts
            _STATUS_REQ_TIMESTAMPS[nat_key] = nat_ts
            return True, 0
        else:
            leg_key = f"legacy:{ip}"
            leg_ts = [t for t in _STATUS_REQ_TIMESTAMPS.get(leg_key, []) if (now_mono - t) < STATUS_RATE_WINDOW_SEC]
            if len(leg_ts) >= STATUS_RATE_MAX_LEGACY_IP:
                retry_sec = max(1, int(math.ceil(STATUS_RATE_WINDOW_SEC - (now_mono - leg_ts[0]))))
                _STATUS_REQ_TIMESTAMPS[leg_key] = leg_ts
                return False, retry_sec
            leg_ts.append(now_mono)
            _STATUS_REQ_TIMESTAMPS[leg_key] = leg_ts
            return True, 0


def get_configured_pin() -> str:
    return os.environ.get("OPERATIONAL_PIN", "").strip()


def verify_operational_pin(provided_pin: str, action_ctx: str) -> Tuple[bool, int, str]:
    expected_pin = get_configured_pin()
    if not expected_pin:
        audit_event("AUTH_NOT_CONFIGURED", f"CTX={action_ctx}")
        return False, 503, "PIN operativo non configurato sul server (impostare OPERATIONAL_PIN)."
    if not provided_pin or not hmac.compare_digest(provided_pin, expected_pin):
        audit_event("AUTH_FAILED", f"CTX={action_ctx}")
        return False, 401, "PIN operativo non valido."
    return True, 200, "OK"


EXCEL_PATH = _resolve_excel_path()
log_verbose("INIT", f"Excel selezionato: {os.path.basename(EXCEL_PATH)} (esiste={os.path.exists(EXCEL_PATH)})")
log_verbose("INIT", f"Audit log attivo su: {os.path.abspath(AUDIT_LOG_PATH)}")
if get_configured_pin():
    log_verbose("INIT", "OPERATIONAL_PIN: configurato correttamente da variabile d'ambiente.")
else:
    log_verbose("INIT_WARN", "OPERATIONAL_PIN NON configurato! Le modifiche (ALS OUT / ATC) saranno bloccate finché non imposti OPERATIONAL_PIN.")
audit_event("SERVER_START", f"EXCEL={os.path.basename(EXCEL_PATH)} PIN_SET={bool(get_configured_pin())}")
HORIZON_HOURS = 24
DEFAULT_MAX_XWIND_KT = 25.0
MAX_TOTAL_WIND_DAY_KT = 35.0
MAX_TOTAL_WIND_NIGHT_KT = 25.0
MAX_HEADWIND_KT = 40.0
MAX_TAILWIND_KT = 20.0
REFRESH_INTERVAL_SEC = 300  # 5 minuti
MAX_DATA_AGE_SEC = 390      # 6m 30s (5m + 90s margine: oltre questo limite i dati sono considerati SCADUTI)
RETRY_ON_FAILURE_SEC = 30   # Ritenta ogni 30s se il feed meteo upstream fallisce
FETCH_LOCK_TIMEOUT_SEC = 45 # Timeout di sicurezza per sbloccare fetch_in_progress in caso di socket bloccato
SERVER_BOOT_ID = uuid.uuid4().hex[:10]


class LiveDataCache:
    """Thread-safe in-memory cache for METAR/TAF (weather_engine) and NOTAM/SNOWTAM (notam_engine)."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.last_fetch_utc: Optional[datetime.datetime] = None
        self.last_fetch_mono: float = 0.0
        self.last_attempt_mono: float = 0.0
        self.last_fetch_error: Optional[str] = None
        self.consecutive_fetch_failures: int = 0
        self.airports_with_wx: int = 0
        self.live_wx: Dict[str, Dict[str, Optional[str]]] = {}
        self.live_notams: Dict[str, Dict[str, Any]] = {}
        self.fetch_in_progress: bool = False
        self.fetch_started_mono: float = 0.0
        self._fetch_done_event = threading.Event()
        self._fetch_done_event.set()

    def reset_after_fork(self) -> None:
        self._lock = threading.Lock()
        self.fetch_in_progress = False
        self.fetch_started_mono = 0.0
        self.last_attempt_mono = 0.0
        self._fetch_done_event = threading.Event()
        self._fetch_done_event.set()

    def refresh_now(self, icaos: List[str], force: bool = False) -> bool:
        wait_event = None
        with self._lock:
            now_mono = time.monotonic()
            if self.fetch_in_progress:
                if self.fetch_started_mono > 0 and (now_mono - self.fetch_started_mono) > FETCH_LOCK_TIMEOUT_SEC:
                    log_verbose("FETCH_WARN", "fetch_in_progress bloccato oltre 45s -> reset automatico.")
                    self.fetch_in_progress = False
                    self.fetch_started_mono = 0.0
                    self._fetch_done_event.set()
                else:
                    if force:
                        wait_event = self._fetch_done_event
                    else:
                        return False
            if wait_event is None:
                if not force:
                    if self.last_fetch_utc is not None and (now_mono - self.last_fetch_mono) < REFRESH_INTERVAL_SEC:
                        return False
                    if self.last_attempt_mono > 0 and (now_mono - self.last_attempt_mono) < RETRY_ON_FAILURE_SEC:
                        return False
                self.fetch_in_progress = True
                self.fetch_started_mono = now_mono
                self.last_attempt_mono = now_mono
                self._fetch_done_event.clear()

        if wait_event is not None:
            # Update NOW premuto mentre il poller stava già scaricando: attendi la fine del download in corso
            log_verbose("FETCH", "Update NOW in attesa del download già in corso...")
            wait_event.wait(timeout=20.0)
            return False

        log_verbose("FETCH", f"Avvio download METAR/TAF + NOTAM/SNOWTAM per {len(icaos)} aeroporti: {icaos}")
        try:
            with ThreadPoolExecutor(max_workers=2) as fetch_pool:
                fut_wx = fetch_pool.submit(fetch_live_metar_taf, icaos)
                fut_notam = fetch_pool.submit(fetch_live_notams_and_snowtams, icaos)
                wx = fut_wx.result()
                try:
                    notam_data = fut_notam.result()
                except Exception as ne:
                    log_verbose("NOTAM_WARN", f"Errore notam_engine: {type(ne).__name__}: {ne}")
                    notam_data = {ic: make_empty_notam_entry(status="OFFLINE", source="Error", note="Feed NOTAM non disp.", error=str(ne)) for ic in icaos}

            m_ok = sum(1 for v in wx.values() if v.get("metar"))
            t_ok = sum(1 for v in wx.values() if v.get("taf"))
            wx_any = sum(1 for v in wx.values() if v.get("metar") or v.get("taf"))
            n_ok = sum(1 for v in notam_data.values() if v.get("status") == "OK")
            log_verbose("FETCH", f"Download completato: METAR={m_ok}/{len(icaos)}, TAF={t_ok}/{len(icaos)}, NOTAM_FEED_OK={n_ok}/{len(icaos)}")
            for ic in icaos:
                if wx[ic].get("error"):
                    log_verbose("FETCH_WARN", f"{ic}: {wx[ic]['error']}")

            now_utc = datetime.datetime.now(datetime.timezone.utc)
            if wx_any > 0:
                with self._lock:
                    merged_wx: Dict[str, Dict[str, Optional[str]]] = {}
                    merged_notams: Dict[str, Dict[str, Any]] = {}
                    for ic in icaos:
                        prev_entry = self.live_wx.get(ic, {"metar": None, "taf": None, "source": "None", "error": None})
                        new_entry = wx.get(ic, {"metar": None, "taf": None, "source": "None", "error": None})

                        prev_m = prev_entry.get("metar")
                        cand_m = new_entry.get("metar")
                        best_m, m_changed = pick_newer_metar(prev_m, cand_m, now_utc)
                        if prev_m and not m_changed and cand_m and cand_m != prev_m:
                            log_verbose("FETCH_GUARD", f"{ic}: ignorato METAR più vecchio, mantenuto in cache quello più recente.")
                        elif prev_m and not cand_m:
                            log_verbose("FETCH_GUARD", f"{ic}: METAR assente in questo fetch, mantenuto temporaneamente quello in cache.")

                        prev_t = prev_entry.get("taf")
                        cand_t = new_entry.get("taf")
                        best_t, t_changed = pick_newer_taf(prev_t, cand_t, now_utc)
                        if prev_t and not t_changed and cand_t and cand_t != prev_t:
                            log_verbose("FETCH_GUARD", f"{ic}: ignorato TAF più vecchio, mantenuto in cache quello più recente.")
                        elif prev_t and not cand_t:
                            log_verbose("FETCH_GUARD", f"{ic}: TAF assente in questo fetch, mantenuto temporaneamente quello in cache.")

                        merged_wx[ic] = {
                            "metar": best_m,
                            "taf": best_t,
                            "source": new_entry.get("source") if (m_changed or t_changed) else prev_entry.get("source", new_entry.get("source")),
                            "error": None if (best_m or best_t) else new_entry.get("error"),
                        }
                        merged_notams[ic] = merge_notam_cache_entry(self.live_notams.get(ic), notam_data.get(ic))

                    self.live_wx = merged_wx
                    self.live_notams = merged_notams
                    self.last_fetch_utc = now_utc
                    self.last_fetch_mono = time.monotonic()
                    self.last_fetch_error = None
                    self.consecutive_fetch_failures = 0
                    self.airports_with_wx = sum(1 for v in merged_wx.values() if v.get("metar") or v.get("taf"))
                return True
            else:
                # INTEGRITA': NON aggiornare last_fetch_utc/mono se 0 aeroporti hanno ricevuto dati!
                err_msg = "Feed meteo NOAA/AviationWeather non raggiungibile (0 dati ricevuti)"
                log_verbose("FETCH_ERROR", err_msg)
                with self._lock:
                    if not self.live_wx:
                        self.live_wx = wx
                    if not self.live_notams:
                        self.live_notams = notam_data
                    self.last_fetch_error = err_msg
                    self.consecutive_fetch_failures += 1
                    self.airports_with_wx = 0
                return False
        except Exception as e:
            err_msg = f"Errore download meteo upstream: {type(e).__name__}: {e}"
            log_verbose("FETCH_ERROR", err_msg)
            with self._lock:
                if not self.live_wx:
                    self.live_wx = {i: {"metar": None, "taf": None, "source": "Offline", "error": "Download fallito"} for i in icaos}
                if not self.live_notams:
                    self.live_notams = {i: make_empty_notam_entry(status="OFFLINE", source="Offline", note="Feed non disp.") for i in icaos}
                self.last_fetch_error = err_msg
                self.consecutive_fetch_failures += 1
            return False
        finally:
            with self._lock:
                self.fetch_in_progress = False
                self.fetch_started_mono = 0.0
                self._fetch_done_event.set()

    def is_expired(self) -> bool:
        with self._lock:
            now_mono = time.monotonic()
            if self.last_fetch_utc is None:
                if self.last_attempt_mono > 0 and (now_mono - self.last_attempt_mono) < RETRY_ON_FAILURE_SEC:
                    return False
                return True
            if (now_mono - self.last_fetch_mono) >= REFRESH_INTERVAL_SEC:
                if self.last_attempt_mono > 0 and (now_mono - self.last_attempt_mono) < RETRY_ON_FAILURE_SEC:
                    return False
                return True
            return False

    def get_integrity_summary(self) -> Dict[str, Any]:
        with self._lock:
            last_dt = self.last_fetch_utc
            age_sec = int(time.monotonic() - self.last_fetch_mono) if last_dt else None
            if self.fetch_in_progress and self.fetch_started_mono > 0 and (time.monotonic() - self.fetch_started_mono) > FETCH_LOCK_TIMEOUT_SEC:
                self.fetch_in_progress = False
                self.fetch_started_mono = 0.0
            in_prog = self.fetch_in_progress
            last_err = self.last_fetch_error
            failures = self.consecutive_fetch_failures
            wx_cnt = self.airports_with_wx

        if last_dt is None:
            if in_prog or (last_err is None and failures == 0):
                data_fresh = True
                int_status = "INITIALIZING"
                int_msg = "Download iniziale dati meteo in corso..."
            else:
                data_fresh = False
                int_status = "UPSTREAM_ERROR"
                int_msg = last_err or "Nessun dato meteo scaricato dai feed ufficiali."
        elif age_sec is not None and age_sec > MAX_DATA_AGE_SEC:
            data_fresh = False
            int_status = "STALE_UPSTREAM"
            mins = age_sec // 60
            secs = age_sec % 60
            detail = f" ({last_err})" if last_err else ""
            int_msg = f"Dati meteo non aggiornati da {mins}m {secs:02d}s (limite 5 min superato){detail}"
        else:
            data_fresh = True
            int_status = "OK"
            int_msg = "OK"

        next_ref = max(10, REFRESH_INTERVAL_SEC - age_sec) if age_sec is not None else 10

        return {
            "last_fetch_utc": last_dt.strftime("%d/%m/%Y %H:%M:%SZ") if last_dt else "Mai scaricato",
            "cache_age_sec": age_sec,
            "max_data_age_sec": MAX_DATA_AGE_SEC,
            "next_refresh_in_sec": next_ref,
            "fetch_in_progress": in_prog,
            "data_fresh": data_fresh,
            "integrity_status": int_status,
            "integrity_message": int_msg,
            "last_fetch_error": last_err,
            "consecutive_fetch_failures": failures,
            "airports_with_wx": wx_cnt,
        }

    def snapshot(self, icaos: List[str]) -> Dict[str, Any]:
        with self._lock:
            wx_copy = {
                k: dict(self.live_wx.get(k, {"metar": None, "taf": None, "source": "None", "error": None}))
                for k in icaos
            }
            notam_copy = {
                k: {
                    "raw_notams": list(self.live_notams.get(k, {}).get("raw_notams", [])),
                    "raw_snowtams": list(self.live_notams.get(k, {}).get("raw_snowtams", [])),
                    "status": self.live_notams.get(k, {}).get("status", "UNAVAILABLE"),
                    "source": self.live_notams.get(k, {}).get("source", "None"),
                    "note": self.live_notams.get(k, {}).get("note", "Verifica manuale / EAD"),
                    "error": self.live_notams.get(k, {}).get("error"),
                }
                for k in icaos
            }
        summary = self.get_integrity_summary()
        return {
            "live_wx": wx_copy,
            "live_notams": notam_copy,
            **summary,
        }
CACHE = LiveDataCache()

# ==============================================================================
# SHARED IN-MEMORY STATE (SYNCED ACROSS ALL CONNECTED BROWSERS VIA SSE)
# ==============================================================================
STATE_LOCK = threading.Lock()
SHARED_ALS_BY_AIRPORT: Dict[str, bool] = {}
SHARED_DISABLED_PROCS: Dict[str, set] = {}
STATE_VERSION: int = 1

SSE_LOCK = threading.Lock()
SSE_SUBSCRIBERS: Dict[str, queue.Queue] = {}
_CID_RE = re.compile(r"^[A-Za-z0-9_-]{4,48}$")

ASSESSMENT_CACHE_LOCK = threading.Lock()
_ASSESSMENT_CACHE_KEY: Optional[Tuple[int, int]] = None
_ASSESSMENT_CACHE_DATA: Optional[Dict[str, Any]] = None


def make_proc_key(proc: Dict[str, Any]) -> str:
    return f"{proc.get('rwy', '')}|{proc.get('approach', '')}"


def _build_sse_state_payload(ver: Optional[int] = None) -> str:
    """Costruisce payload JSON SSE completo con stato di integrità/freschezza (evita sblocchi falsi)."""
    summary = CACHE.get_integrity_summary()
    if ver is None:
        with STATE_LOCK:
            ver = STATE_VERSION
    return json.dumps({
        "version": ver,
        "server_boot_id": SERVER_BOOT_ID,
        "cache_age_sec": summary["cache_age_sec"],
        "max_data_age_sec": summary["max_data_age_sec"],
        "data_fresh": summary["data_fresh"],
        "integrity_status": summary["integrity_status"],
        "integrity_message": summary["integrity_message"],
        "last_fetch_utc": summary["last_fetch_utc"],
        "fetch_in_progress": summary["fetch_in_progress"],
    })


def broadcast_state_change() -> int:
    """Increments global state version and notifies all connected browsers via SSE."""
    global STATE_VERSION
    with STATE_LOCK:
        STATE_VERSION += 1
        ver = STATE_VERSION
    payload = _build_sse_state_payload(ver)
    with SSE_LOCK:
        dead_cids = []
        for cid, q in SSE_SUBSCRIBERS.items():
            try:
                q.put_nowait(payload)
            except queue.Full:
                dead_cids.append(cid)
        for cid in dead_cids:
            SSE_SUBSCRIBERS.pop(cid, None)
    return ver


def get_shared_state_snapshot() -> Tuple[Dict[str, bool], Dict[str, set], int]:
    with STATE_LOCK:
        als_copy = dict(SHARED_ALS_BY_AIRPORT)
        dis_copy = {k: set(v) for k, v in SHARED_DISABLED_PROCS.items()}
        ver = STATE_VERSION
    return als_copy, dis_copy, ver


_bg_thread: Optional[threading.Thread] = None
_bg_pid: Optional[int] = None
_bg_lock = threading.Lock()


def _background_poller() -> None:
    while True:
        try:
            if CACHE.is_expired():
                airports, _ = load_airports_from_excel(EXCEL_PATH)
                icaos = [a["icao"] for a in airports]
                if icaos:
                    if CACHE.refresh_now(icaos, force=False):
                        broadcast_state_change()
        except Exception as e:
            log_verbose("POLLER_ERR", f"Errore nel thread poller: {e}")
        time.sleep(15)


def ensure_background_poller() -> None:
    global _bg_thread, _bg_pid
    cur_pid = os.getpid()
    with _bg_lock:
        if _bg_thread is None or _bg_pid != cur_pid or not _bg_thread.is_alive():
            _bg_pid = cur_pid
            _bg_thread = threading.Thread(target=_background_poller, daemon=True, name=f"wx-5min-poller-{cur_pid}")
            _bg_thread.start()
            log_verbose("POLLER", f"Thread aggiornamento automatico 5m avviato (pid={cur_pid}).")


def _reset_state_after_fork() -> None:
    """Garantisce stato pulito e nessun lock/flag bloccato dopo il fork() di Gunicorn."""
    global _bg_thread, _bg_pid, _bg_lock, STATE_LOCK, SSE_LOCK, ASSESSMENT_CACHE_LOCK, FORCE_REFRESH_LOCK, STATUS_RATE_LOCK, EXCEL_CACHE_LOCK, AUDIT_LOCK
    _bg_thread = None
    _bg_pid = None
    _bg_lock = threading.Lock()
    STATE_LOCK = threading.Lock()
    SSE_LOCK = threading.Lock()
    ASSESSMENT_CACHE_LOCK = threading.Lock()
    FORCE_REFRESH_LOCK = threading.Lock()
    STATUS_RATE_LOCK = threading.Lock()
    EXCEL_CACHE_LOCK = threading.Lock()
    AUDIT_LOCK = threading.Lock()
    CACHE.reset_after_fork()


if hasattr(os, "register_at_fork"):
    os.register_at_fork(after_in_child=_reset_state_after_fork)


def _parse_int_opt(val: Any) -> Optional[int]:
    if val is None:
        return None
    s = str(val).strip().upper()
    if not s or s in ("N.A.", "N/A", "N/D", "NONE", "-"):
        return None
    try:
        return int(round(float(s.replace(",", "."))))
    except (ValueError, TypeError):
        return None


def _parse_vis_meters_opt(val: Any) -> Optional[int]:
    """
    Parses visibility/RVR values from Excel.
    In LUT ALT DESIG. v1.1.xlsx, values are in kilometers (e.g. 0.55 -> 550m, 1.7 -> 1700m, 3 -> 3000m).
    If a value <= 50, convert km -> m (* 1000). Otherwise treat as already in meters.
    """
    if val is None:
        return None
    s = str(val).strip().upper()
    if not s or s in ("N.A.", "N/A", "N/D", "NONE", "-"):
        return None
    try:
        num = float(s.replace(",", "."))
        if num <= 50.0:
            return int(round(num * 1000.0))
        return int(round(num))
    except (ValueError, TypeError):
        return None


EXCEL_CACHE_LOCK = threading.Lock()
_EXCEL_CACHE: Optional[Tuple[List[Dict[str, Any]], Optional[Dict[str, Any]]]] = None


def _read_airports_from_excel_disk(filepath: str = EXCEL_PATH) -> Tuple[List[Dict[str, Any]], Optional[Dict[str, Any]]]:
    """
    Reads first sheet of LUT ALT DESIG. v1.1.xlsx starting from Row 4:
      Col B (2): PRI
      Col C (3): TDF
      Col D (4): ICAO
      Col E (5): RWY
      Col F (6): IAP (Procedure)
      Col G (7): Landing Min Ceiling (ft)
      Col H (8): Landing Min VIS/RVR (km -> m)
      Col I (9): R or V (applies to H, J, P, Q, S, T)
      Col J (10): Landing Min VIS/RVR ALS OUT (km -> m)
      Col L (12): VAR MAG
      Col O (15): SMA 30 Min Ceiling (ft)
      Col P (16): SMA 30 Min VIS/RVR (km -> m)
      Col Q (17): SMA 30 Min VIS/RVR ALS OUT (km -> m)
      Col R (18): SMA 15 Min Ceiling (ft)
      Col S (19): SMA 15 Min VIS/RVR (km -> m)
      Col T (20): SMA 15 Min VIS/RVR ALS OUT (km -> m)
      Cells W4:Z4 (cols 23..26, row 4): SMA 15 applicability on PRI 0 base:
        W4: Ceiling (ft), X4: RVR/VIS (km -> m), Y4: RVR/VIS ALS OUT (km -> m), Z4: R or V
    """
    wb = openpyxl.load_workbook(filepath, data_only=True)
    ws = wb[wb.sheetnames[0]]

    # Read W4:Z4 for PRI 0 SMA 15 applicability
    w4_ceil = _parse_int_opt(ws.cell(4, 23).value)
    x4_vis = _parse_vis_meters_opt(ws.cell(4, 24).value)
    y4_vis_als = _parse_vis_meters_opt(ws.cell(4, 25).value)
    z4_type = str(ws.cell(4, 26).value or "V").strip().upper()
    pri0_sma15_req = None
    if w4_ceil is not None and x4_vis is not None:
        pri0_sma15_req = {
            "ceil_ft": w4_ceil,
            "vis_m": x4_vis,
            "vis_als_out_m": y4_vis_als if y4_vis_als is not None else x4_vis,
            "req_type": z4_type if z4_type in ("R", "V") else "V",
        }

    airports_map: Dict[str, Dict[str, Any]] = {}

    for r in range(4, ws.max_row + 1):
        pri_raw = ws.cell(r, 2).value
        tdf_raw = ws.cell(r, 3).value
        icao = ws.cell(r, 4).value
        rwy = ws.cell(r, 5).value
        approach = ws.cell(r, 6).value

        if not icao or not isinstance(icao, str) or len(icao.strip()) != 4 or not icao.strip().isalpha():
            continue

        icao = icao.strip().upper()
        pri_num = _parse_int_opt(pri_raw)
        if pri_num is None:
            pri_num = 999

        tdf_val = _parse_int_opt(tdf_raw)
        var_mag = str(ws.cell(r, 12).value or "0E").strip()
        req_type = str(ws.cell(r, 9).value or "V").strip().upper()
        if req_type not in ("R", "V"):
            req_type = "V"

        land_ceil = _parse_int_opt(ws.cell(r, 7).value) or 0
        land_vis = _parse_vis_meters_opt(ws.cell(r, 8).value) or 0
        land_vis_als = _parse_vis_meters_opt(ws.cell(r, 10).value)
        if land_vis_als is None:
            land_vis_als = land_vis

        sma30_ceil = _parse_int_opt(ws.cell(r, 15).value)
        sma30_vis = _parse_vis_meters_opt(ws.cell(r, 16).value)
        sma30_vis_als = _parse_vis_meters_opt(ws.cell(r, 17).value)

        sma15_ceil = _parse_int_opt(ws.cell(r, 18).value)
        sma15_vis = _parse_vis_meters_opt(ws.cell(r, 19).value)
        sma15_vis_als = _parse_vis_meters_opt(ws.cell(r, 20).value)

        if icao not in airports_map:
            airports_map[icao] = {
                "icao": icao,
                "priority": pri_num,
                "priority_label": str(pri_num) if pri_num != 999 else "N/D",
                "tdf": tdf_val,
                "var_mag": var_mag,
                "procedures": [],
            }
        elif airports_map[icao]["tdf"] is None and tdf_val is not None:
            airports_map[icao]["tdf"] = tdf_val

        rwy_clean = str(rwy).strip() if rwy is not None else ""
        proc = {
            "row_excel": r,
            "rwy": rwy_clean or "CIRCLING",
            "approach": str(approach).strip() if approach else "N/A",
            "req_type": req_type,
            "var_mag": var_mag,
            # Landing minima (used for PRI 0)
            "min_ceil_ft": land_ceil,
            "min_vis_m": land_vis,
            "min_vis_als_out_m": land_vis_als,
            # SMA 30 minima (used for PRI > 0 GREEN)
            "sma30_ceil_ft": sma30_ceil,
            "sma30_vis_m": sma30_vis,
            "sma30_vis_als_out_m": sma30_vis_als if sma30_vis_als is not None else sma30_vis,
            # SMA 15 minima (used for PRI > 0 YELLOW)
            "sma15_ceil_ft": sma15_ceil,
            "sma15_vis_m": sma15_vis,
            "sma15_vis_als_out_m": sma15_vis_als if sma15_vis_als is not None else sma15_vis,
        }
        airports_map[icao]["procedures"].append(proc)

    sorted_airports = sorted(airports_map.values(), key=lambda x: (x["priority"], x["icao"]))
    if not sorted_airports:
        row4_preview = [ws.cell(4, c).value for c in range(1, 10)]
        log_verbose("EXCEL_WARN", f"ATTENZIONE: 0 aeroporti letti da '{filepath}' (foglio '{ws.title}')! Riga 4 A-I = {row4_preview}")
    else:
        log_verbose("EXCEL", f"Letti {len(sorted_airports)} aeroporti da '{os.path.basename(filepath)}' (foglio '{ws.title}'): {[a['icao'] for a in sorted_airports]}")
    return sorted_airports, pri0_sma15_req




def load_airports_from_excel(filepath: str = EXCEL_PATH) -> Tuple[List[Dict[str, Any]], Optional[Dict[str, Any]]]:
    """
    Carica il file Excel una sola volta in RAM all'avvio e scarica una tantum
    nome aeroporto e coordinate (lat/lon) da aviationweather.gov per tutti gli ICAO presenti.
    """
    global _EXCEL_CACHE
    if _EXCEL_CACHE is not None:
        return _EXCEL_CACHE
    with EXCEL_CACHE_LOCK:
        if _EXCEL_CACHE is None:
            airports_list, pri0_req = _read_airports_from_excel_disk(filepath)
            icaos = [a["icao"] for a in airports_list]
            if icaos:
                try:
                    meta_map = fetch_station_metadata(icaos)
                    n_names = 0
                    n_exact = 0
                    for apt in airports_list:
                        m = meta_map.get(apt["icao"], {})
                        apt["name"] = m.get("name") or ""
                        apt["lat"] = m.get("lat")
                        apt["lon"] = m.get("lon")
                        apt["coords_source"] = m.get("source") or "None"
                        if apt["name"]:
                            n_names += 1
                        if apt["coords_source"] in ("stationinfo", "airport"):
                            n_exact += 1
                    log_verbose(
                        "STATION_INFO",
                        f"Metadati scaricati all'avvio: nomi={n_names}/{len(icaos)}, coordinate_esatte={n_exact}/{len(icaos)}",
                    )
                except Exception as e:
                    log_verbose("STATION_INFO_WARN", f"Impossibile scaricare metadati stazioni all'avvio: {e}")
                    for apt in airports_list:
                        apt.setdefault("name", "")
                        apt.setdefault("lat", None)
                        apt.setdefault("lon", None)
                        apt.setdefault("coords_source", "None")
            _EXCEL_CACHE = (airports_list, pri0_req)
        return _EXCEL_CACHE
def compute_until_badge(slots_list: List[Dict[str, Any]], slot_bounds: List[tuple]) -> str:
    if not slots_list:
        return "N.A."
    first_status = slots_list[0]["status"]
    until_dt = slot_bounds[0][1]
    for idx, s in enumerate(slots_list):
        if s["status"] == first_status:
            until_dt = slot_bounds[idx][1]
        else:
            break
    return f"UNTIL {until_dt.strftime('%H:%MZ')} ({until_dt.strftime('%d/%m')})"


def _check_vis_ceil_threshold(
    src_name: str,
    ceil_ft: Optional[int],
    eff_vis_m: Optional[int],
    rvr_by_rwy: Dict[str, int],
    min_rvr_m: Optional[int],
    rwy_str: Optional[str],
    req_ceil: int,
    req_vis: int,
    req_type: str,
) -> Dict[str, Any]:
    """
    Checks ceiling and visibility/RVR against a single threshold (no CMV conversion):
    - If req_type == 'V': compare eff_vis_m >= req_vis.
    - If req_type == 'R':
        * If RVR is reported -> compare reported RVR >= req_vis (RVR priority).
        * If RVR is NOT reported -> compare eff_vis_m >= max(800, req_vis).
    """
    reasons = []
    if ceil_ft is None or eff_vis_m is None:
        return {
            "ok": False,
            "reasons": [f"{src_name}: dati incompleti"],
            "avail_vis_or_rvr": None,
            "vis_metric_kind": "N/D",
            "effective_req_vis": req_vis,
        }

    ceil_ok = ceil_ft >= req_ceil
    if not ceil_ok:
        reasons.append(f"{src_name} Ceiling {ceil_ft}ft < {req_ceil}ft")

    if req_type == "V":
        avail_val = eff_vis_m
        metric_kind = "VIS"
        effective_req = req_vis
    else:
        rwy_clean = rwy_str.strip().upper() if (rwy_str and rwy_str.strip().upper() != "CIRCLING") else None
        reported_rvr = None
        if rwy_clean and rvr_by_rwy and rwy_clean in rvr_by_rwy:
            reported_rvr = rvr_by_rwy[rwy_clean]

        if reported_rvr is not None:
            avail_val = reported_rvr
            metric_kind = "RVR"
            effective_req = req_vis
        else:
            avail_val = eff_vis_m
            if req_vis < 800:
                metric_kind = "VIS (min 800m)"
                effective_req = 800
            else:
                metric_kind = "VIS"
                effective_req = req_vis

    vis_ok = avail_val >= effective_req
    if not vis_ok:
        reasons.append(f"{src_name} {metric_kind} {avail_val}m < {effective_req}m")

    return {
        "ok": ceil_ok and vis_ok,
        "reasons": reasons,
        "avail_vis_or_rvr": avail_val,
        "vis_metric_kind": metric_kind,
        "effective_req_vis": effective_req,
    }


def _fmt_kt(val: Optional[float]) -> str:
    if val is None:
        return "N/D"
    r = round(float(val), 1)
    return f"{int(r)}" if abs(r - round(r)) < 1e-6 else f"{r:.1f}"


def _calc_op_wind_kt(wspd: Optional[int], wgst: Optional[int]) -> Optional[float]:
    """
    Calcola il vento totale operativo in nodi:
      vento teso + (vento gust - vento teso) / 2
    Se non ci sono raffiche (o gust <= teso), restituisce il vento teso.
    """
    if wspd is None and wgst is None:
        return None
    if wspd is None:
        return float(wgst)
    if wgst is not None and wgst > wspd:
        return float(wspd) + (float(wgst) - float(wspd)) / 2.0
    return float(wspd)


def _check_wind(
    src_name: str,
    wind_tuple: tuple,
    rwy_str: Optional[str],
    var_mag: str,
    is_night: bool,
    max_xwind_kt: float = DEFAULT_MAX_XWIND_KT,
    circling_rwys: Optional[List[Any]] = None,
) -> Dict[str, Any]:
    max_total_wind = MAX_TOTAL_WIND_NIGHT_KT if is_night else MAX_TOTAL_WIND_DAY_KT
    wdir, wspd, wgst, wraw = wind_tuple
    wind_comp = compute_wind_components(
        wdir, wspd, wgst, rwy_str, var_mag, wind_raw=wraw, circling_rwys=circling_rwys
    )
    op_wind_kt = _calc_op_wind_kt(wspd, wgst)

    max_hw = wind_comp.get("max_headwind_kt")
    max_tw = wind_comp.get("max_tailwind_kt")
    if max_hw is not None or max_tw is not None:
        hw_val = max_hw or 0.0
        tw_val = max_tw or 0.0
        aligned_max = max(hw_val, tw_val)
        hwind_eff = -tw_val if tw_val >= hw_val else hw_val
        rwy_wind_str = f"HW/TW: {round(aligned_max, 1)}kt"
    else:
        hwind_eff = None
        rwy_wind_str = "HW/TW: N/D"

    reasons = []
    wind_ok = True
    # 1) Max 25 kt al traverso (raffiche comprese; per VRB//// 100% al traverso; per dddVddd caso peggiore nel settore)
    if wind_comp["crosswind_gust_kt"] is not None and wind_comp["crosswind_gust_kt"] > max_xwind_kt:
        wind_ok = False
        reasons.append(f"{src_name} XW {wind_comp['crosswind_gust_kt']}kt > {max_xwind_kt:.0f}kt")

    # 2) Max 25 kt totali operativi di notte / 35 kt totali operativi di giorno
    if op_wind_kt is not None and op_wind_kt > max_total_wind:
        wind_ok = False
        period_lbl = "NIGHT" if is_night else "DAY"
        reasons.append(f"{src_name} WIND OP {_fmt_kt(op_wind_kt)}kt > {max_total_wind:.0f}kt ({period_lbl})")

    # 3) Max 40 kt in faccia (HW) / max 20 kt in coda (TW), raffiche comprese (per VRB//// 100% allineato)
    if max_hw is not None and max_hw > MAX_HEADWIND_KT:
        wind_ok = False
        reasons.append(f"{src_name} HW {max_hw:.1f}kt > {MAX_HEADWIND_KT:.0f}kt")
    if max_tw is not None and max_tw > MAX_TAILWIND_KT:
        wind_ok = False
        reasons.append(f"{src_name} TW {max_tw:.1f}kt > {MAX_TAILWIND_KT:.0f}kt")

    return {
        "ok": wind_ok,
        "reasons": reasons,
        "wind_comp": wind_comp,
        "total_wind_kt": round(op_wind_kt, 1) if op_wind_kt is not None else None,
        "hwind_eff": hwind_eff,
        "rwy_wind_str": rwy_wind_str,
    }


def _check_winds(
    src_name: str,
    wind_tuples: List[tuple],
    rwy_str: Optional[str],
    var_mag: str,
    is_night: bool,
    max_xwind_kt: float = DEFAULT_MAX_XWIND_KT,
    circling_rwys: Optional[List[Any]] = None,
) -> Dict[str, Any]:
    """
    Valuta tutti i venti attivi nella fascia oraria (es. base + TEMPO/BECMG) sulla singola pista.
    Se almeno uno viola uno dei limiti vento, ok=False (box procedura ROSSO).
    """
    valid_tuples = [w for w in wind_tuples if w and len(w) == 4 and w[3] != "N/A"]
    if not valid_tuples:
        return _check_wind(
            src_name, (None, None, None, "N/A"), rwy_str, var_mag, is_night, max_xwind_kt, circling_rwys=circling_rwys
        )

    evals = [
        _check_wind(src_name, wt, rwy_str, var_mag, is_night, max_xwind_kt, circling_rwys=circling_rwys)
        for wt in valid_tuples
    ]
    all_ok = all(e["ok"] for e in evals)

    combined_reasons: List[str] = []
    for e in evals:
        for r in e["reasons"]:
            if r not in combined_reasons:
                combined_reasons.append(r)

    # Worst-case values for display
    op_vals = [e["total_wind_kt"] for e in evals if e["total_wind_kt"] is not None]
    worst_op_wind = max(op_vals) if op_vals else None

    xw_evals = [e for e in evals if e["wind_comp"].get("crosswind_gust_kt") is not None]
    best_wc = max(xw_evals, key=lambda e: e["wind_comp"]["crosswind_gust_kt"])["wind_comp"] if xw_evals else evals[0]["wind_comp"]

    hw_evals = [e for e in evals if e["hwind_eff"] is not None]
    if hw_evals:
        worst_hw_e = max(hw_evals, key=lambda e: abs(e["hwind_eff"]))
        rwy_wind_str = worst_hw_e["rwy_wind_str"]
    else:
        rwy_wind_str = "HW/TW: N/D"

    return {
        "ok": all_ok,
        "reasons": combined_reasons,
        "wind_comp": best_wc,
        "total_wind_kt": worst_op_wind,
        "rwy_wind_str": rwy_wind_str,
    }


def _extract_metar_worst(metar_data: Dict[str, Any]) -> Tuple[Optional[int], Optional[int], Dict[str, int], Optional[int], List[tuple]]:
    m_ceil = metar_data["ceil_ft"]
    if metar_data.get("trend_ceil_ft") is not None:
        m_ceil = min(m_ceil, metar_data["trend_ceil_ft"]) if m_ceil is not None else metar_data["trend_ceil_ft"]
    m_vis = metar_data["vis_info"]["effective_vis_m"]
    if metar_data.get("trend_vis_m") is not None:
        m_vis = min(m_vis, metar_data["trend_vis_m"]) if m_vis is not None else metar_data["trend_vis_m"]
    m_rvr_map = dict(metar_data["vis_info"]["rvr_by_rwy"])
    m_min_rvr = metar_data["vis_info"]["min_rvr_m"]
    if metar_data.get("trend_rvr_m") is not None:
        m_min_rvr = min(m_min_rvr, metar_data["trend_rvr_m"]) if m_min_rvr is not None else metar_data["trend_rvr_m"]
    winds: List[tuple] = []
    base_w = metar_data.get("wind")
    if base_w and base_w[3] != "N/A":
        winds.append(base_w)
    for tw in metar_data.get("trend_winds") or []:
        if tw and tw[3] != "N/A" and tw not in winds:
            winds.append(tw)
    return m_ceil, m_vis, m_rvr_map, m_min_rvr, winds


def evaluate_pri0_sma15_at_slot(
    pri0_sma15_req: Optional[Dict[str, Any]],
    slot_start: datetime.datetime,
    slot_end: datetime.datetime,
    metar_data: Optional[Dict[str, Any]],
    taf_data: Optional[Dict[str, Any]],
    als_out: bool,
    metar_covers_slot: bool,
) -> bool:
    """Evaluates whether W4:Z4 SMA 15 criteria are met at PRI 0 base for [slot_start, slot_end)."""
    if not pri0_sma15_req:
        return True
    req_ceil = pri0_sma15_req["ceil_ft"]
    req_vis = pri0_sma15_req["vis_als_out_m"] if als_out else pri0_sma15_req["vis_m"]
    req_type = pri0_sma15_req["req_type"]

    taf_cond = get_taf_conditions_at_hour(taf_data, slot_start, slot_end)
    has_metar = metar_covers_slot and (metar_data is not None)
    has_taf = taf_cond is not None
    if not has_metar and not has_taf:
        return False

    if has_metar:
        m_ceil, m_vis, m_rvr_map, m_min_rvr, _ = _extract_metar_worst(metar_data)
        res_m = _check_vis_ceil_threshold("METAR", m_ceil, m_vis, m_rvr_map, m_min_rvr, None, req_ceil, req_vis, req_type)
        if not res_m["ok"]:
            return False

    if has_taf:
        res_t = _check_vis_ceil_threshold(
            "TAF",
            taf_cond["ceil_ft"],
            taf_cond["effective_vis_m"],
            taf_cond["rvr_by_rwy"],
            taf_cond["min_rvr_m"],
            None,
            req_ceil,
            req_vis,
            req_type,
        )
        if not res_t["ok"]:
            return False

    return True


def evaluate_procedure_at_slot(
    proc: Dict[str, Any],
    icao: str,
    is_pri_zero: bool,
    slot_start: datetime.datetime,
    slot_end: datetime.datetime,
    metar_data: Optional[Dict[str, Any]],
    taf_data: Optional[Dict[str, Any]],
    notam_eval: Optional[Dict[str, Any]],
    als_out: bool = False,
    max_xwind_kt: float = DEFAULT_MAX_XWIND_KT,
    metar_covers_slot: bool = False,
    lat: Optional[float] = None,
    lon: Optional[float] = None,
    circling_rwys: Optional[List[Any]] = None,
) -> Dict[str, Any]:
    """
    Returns slot status:
      - For PRI 0: 'OK' (GREEN, meets landing minima G/H/I/J + wind + NOTAM/SNOWTAM) or 'NOT_OK' (RED) or 'NO_DATA'.
      - For PRI > 0:
          * 'OK' (GREEN): meets SMA 30 (I/O/P/Q) + wind + NOTAM/SNOWTAM
          * 'YELLOW' (GIALLO): fails SMA 30, but meets SMA 15 (I/R/S/T) + wind + NOTAM/SNOWTAM
          * 'NOT_OK' (RED): fails SMA 15 (or blocked by wind/NOTAM/SNOWTAM)
          * 'NO_DATA' (GREY): no METAR/TAF data
    """
    req_type = proc["req_type"]
    is_night = is_night_utc(icao, slot_start + datetime.timedelta(minutes=30), lat=lat, lon=lon)
    notam_blk = get_slot_blocking_reasons(notam_eval, slot_start, slot_end)

    taf_cond = get_taf_conditions_at_hour(taf_data, slot_start, slot_end)
    has_metar = metar_covers_slot and (metar_data is not None)
    has_taf = taf_cond is not None

    if is_pri_zero:
        req_ceil_g = proc["min_ceil_ft"]
        req_vis_g = proc["min_vis_als_out_m"] if als_out else proc["min_vis_m"]
        req_ceil_y = None
        req_vis_y = None
    else:
        req_ceil_g = proc["sma30_ceil_ft"] if proc["sma30_ceil_ft"] is not None else proc["min_ceil_ft"]
        req_vis_g = (proc["sma30_vis_als_out_m"] if als_out else proc["sma30_vis_m"])
        if req_vis_g is None:
            req_vis_g = proc["min_vis_als_out_m"] if als_out else proc["min_vis_m"]

        req_ceil_y = proc["sma15_ceil_ft"] if proc["sma15_ceil_ft"] is not None else req_ceil_g
        req_vis_y = (proc["sma15_vis_als_out_m"] if als_out else proc["sma15_vis_m"])
        if req_vis_y is None:
            req_vis_y = req_vis_g

    if not has_metar and not has_taf:
        return {
            "status": "NO_DATA",
            "ok": False,
            "is_green": False,
            "is_yellow": False,
            "reasons": ["Nessun dato METAR/TAF per questa fascia oraria"],
            "snowtam_blocked": bool(notam_blk["snowtam_blocked"]),
            "notam_blocked": bool(notam_blk["notam_blocked"]),
            "is_night": is_night,
            "req_ceil_green": req_ceil_g,
            "req_vis_green": req_vis_g,
            "req_ceil_yellow": req_ceil_y,
            "req_vis_yellow": req_vis_y,
            "req_type": req_type,
        }

    def eval_source(src_name: str, ceil_ft: Optional[int], eff_vis_m: Optional[int], rvr_map: Dict[str, int], min_rvr: Optional[int], wind_tuples: List[tuple]) -> Dict[str, Any]:
        w_res = _check_winds(
            src_name, wind_tuples, proc["rwy"], proc["var_mag"], is_night, max_xwind_kt, circling_rwys=circling_rwys
        )
        g_res = _check_vis_ceil_threshold(src_name, ceil_ft, eff_vis_m, rvr_map, min_rvr, proc["rwy"], req_ceil_g, req_vis_g, req_type)
        green_ok = w_res["ok"] and g_res["ok"]

        if is_pri_zero:
            yellow_ok = False
            y_reasons = []
        else:
            y_res = _check_vis_ceil_threshold(src_name, ceil_ft, eff_vis_m, rvr_map, min_rvr, proc["rwy"], req_ceil_y, req_vis_y, req_type)
            yellow_ok = w_res["ok"] and y_res["ok"]
            y_reasons = y_res["reasons"]

        return {
            "green_ok": green_ok,
            "yellow_ok": yellow_ok,
            "ceil_ft": ceil_ft,
            "avail_vis_or_rvr": g_res["avail_vis_or_rvr"],
            "vis_metric_kind": g_res["vis_metric_kind"],
            "wind_comp": w_res["wind_comp"],
            "total_wind_kt": w_res["total_wind_kt"],
            "rwy_wind_str": w_res["rwy_wind_str"],
            "green_reasons": g_res["reasons"] + w_res["reasons"],
            "yellow_reasons": y_reasons + w_res["reasons"],
        }

    metar_eval = None
    taf_eval = None
    if has_metar:
        m_ceil, m_vis, m_rvr_map, m_min_rvr, m_winds = _extract_metar_worst(metar_data)
        metar_eval = eval_source("METAR", m_ceil, m_vis, m_rvr_map, m_min_rvr, m_winds)
    if has_taf:
        t_winds = taf_cond.get("winds") or ([taf_cond["wind"]] if taf_cond.get("wind") else [])
        taf_eval = eval_source("TAF", taf_cond["ceil_ft"], taf_cond["effective_vis_m"], taf_cond["rvr_by_rwy"], taf_cond["min_rvr_m"], t_winds)

    not_blocked_by_notam = not notam_blk["blocked"]
    all_green = not_blocked_by_notam and (metar_eval["green_ok"] if has_metar else True) and (taf_eval["green_ok"] if has_taf else True)
    all_yellow = (not is_pri_zero) and not_blocked_by_notam and (metar_eval["yellow_ok"] if has_metar else True) and (taf_eval["yellow_ok"] if has_taf else True)

    reasons = []
    if notam_blk["reasons"]:
        reasons.extend(notam_blk["reasons"])

    if all_green:
        status = "OK"
    elif all_yellow:
        status = "YELLOW"
        if metar_eval and not metar_eval["green_ok"]:
            reasons.extend(metar_eval["green_reasons"])
        if taf_eval and not taf_eval["green_ok"]:
            reasons.extend(taf_eval["green_reasons"])
    else:
        status = "NOT_OK"
        if is_pri_zero:
            if metar_eval and not metar_eval["green_ok"]:
                reasons.extend(metar_eval["green_reasons"])
            if taf_eval and not taf_eval["green_ok"]:
                reasons.extend(taf_eval["green_reasons"])
        else:
            if metar_eval and not metar_eval["yellow_ok"]:
                reasons.extend(metar_eval["yellow_reasons"])
            if taf_eval and not taf_eval["yellow_ok"]:
                reasons.extend(taf_eval["yellow_reasons"])

    return {
        "status": status,
        "ok": status == "OK",
        "is_green": status == "OK",
        "is_yellow": status == "YELLOW",
        "reasons": reasons,
        "snowtam_blocked": bool(notam_blk["snowtam_blocked"]),
        "notam_blocked": bool(notam_blk["notam_blocked"]),
        "metar_eval": metar_eval,
        "taf_eval": taf_eval,
        "coverage": "METAR + TAF" if (has_metar and has_taf) else ("TAF" if has_taf else "METAR"),
        "is_night": is_night,
        "req_ceil_green": req_ceil_g,
        "req_vis_green": req_vis_g,
        "req_ceil_yellow": req_ceil_y,
        "req_vis_yellow": req_vis_y,
        "req_type": req_type,
    }



def _format_ceil_short(ceil_ft: Optional[int]) -> str:
    if ceil_ft is None:
        return "N.A."
    return "CAVOK/NSC" if ceil_ft >= 99999 else f"{ceil_ft}ft"


def _get_slot_wx_summary_str(
    metar_data: Optional[Dict[str, Any]],
    taf_cond: Optional[Dict[str, Any]],
    metar_covers: bool,
) -> Tuple[str, List[str]]:
    """
    Returns (formatted_ceil_vis_str, sig_wx_list) for a given hour slot,
    taking worst-case across active METAR (if covering slot) and TAF.
    """
    ceils = []
    vis_cands = []  # (numeric_m, label)
    sig_wx_list: List[str] = []

    if metar_covers and metar_data and not metar_data.get("is_stale"):
        m_ceil, m_vis, _, m_min_rvr, _ = _extract_metar_worst(metar_data)
        if m_ceil is not None:
            ceils.append(m_ceil)
        if m_vis is not None:
            vis_cands.append((m_vis, f"VIS {m_vis}m"))
        elif m_min_rvr is not None:
            vis_cands.append((m_min_rvr, f"RVR {m_min_rvr}m"))
        for w in (metar_data.get("sig_wx") or []) + (metar_data.get("trend_sig_wx") or []):
            if w not in sig_wx_list:
                sig_wx_list.append(w)

    if taf_cond:
        if taf_cond.get("ceil_ft") is not None:
            ceils.append(taf_cond["ceil_ft"])
        t_rvr = taf_cond.get("min_rvr_m")
        t_vis = taf_cond.get("effective_vis_m")
        if t_rvr is not None:
            vis_cands.append((t_rvr, f"RVR {t_rvr}m"))
        elif t_vis is not None:
            vis_cands.append((t_vis, f"VIS {t_vis}m"))
        for w in taf_cond.get("sig_wx") or []:
            if w not in sig_wx_list:
                sig_wx_list.append(w)

    ceil_str = _format_ceil_short(min(ceils)) if ceils else "N.A."
    vis_str = min(vis_cands, key=lambda x: x[0])[1] if vis_cands else "N.A."
    return f"Ceil {ceil_str}, {vis_str}", sig_wx_list


def _collect_airport_sig_wx(
    metar_data: Optional[Dict[str, Any]],
    taf_data: Optional[Dict[str, Any]],
    timeline_start: datetime.datetime,
    timeline_end: datetime.datetime,
) -> List[Dict[str, str]]:
    """
    Collects all significant weather phenomena (FZ, TS, SN, PL, GR, GS) for an airport
    with their timing ('ORA' if from active METAR, or 'HH-HHZ' if from TAF).
    """
    events: List[Dict[str, str]] = []
    seen = set()

    if metar_data and not metar_data.get("is_stale"):
        m_wx = metar_data.get("sig_wx") or []
        if m_wx:
            lbl = ", ".join(m_wx)
            key = (lbl, "ORA")
            if key not in seen:
                seen.add(key)
                events.append({"wx": lbl, "when": "ORA", "source": "METAR"})
        t_wx = metar_data.get("trend_sig_wx") or []
        if t_wx:
            lbl = ", ".join(t_wx)
            key = (lbl, "TREND")
            if key not in seen:
                seen.add(key)
                events.append({"wx": lbl, "when": "TREND", "source": "METAR"})

    if taf_data:
        for seg in taf_data.get("segments", []):
            s_wx = seg.get("sig_wx") or []
            if not s_wx:
                continue
            s_start = seg["start"]
            s_end = seg["end"]
            if s_end <= timeline_start or s_start >= timeline_end:
                continue
            when_str = f"{s_start.strftime('%H')}-{s_end.strftime('%H')}Z"
            lbl = ", ".join(s_wx)
            key = (lbl, when_str)
            if key not in seen:
                seen.add(key)
                events.append({"wx": lbl, "when": when_str, "source": "TAF"})

    return events


def build_full_assessment(force_download: bool = False) -> Dict[str, Any]:
    global _ASSESSMENT_CACHE_KEY, _ASSESSMENT_CACHE_DATA
    ensure_background_poller()
    now_utc = datetime.datetime.now(datetime.timezone.utc)

    airports, pri0_sma15_req = load_airports_from_excel(EXCEL_PATH)
    icaos = [a["icao"] for a in airports]

    if force_download or CACHE.is_expired():
        if CACHE.refresh_now(icaos, force=force_download):
            broadcast_state_change()

    snap = CACHE.snapshot(icaos)
    als_by_airport, disabled_procs_map, state_version = get_shared_state_snapshot()

    minute_bucket = int(now_utc.timestamp() // 60)
    cache_key = (state_version, minute_bucket)
    with ASSESSMENT_CACHE_LOCK:
        if _ASSESSMENT_CACHE_KEY == cache_key and _ASSESSMENT_CACHE_DATA is not None:
            cached = dict(_ASSESSMENT_CACHE_DATA)
            cached["generated_at_utc"] = now_utc.strftime("%d/%m/%Y %H:%M:%SZ")
            cached["server_utc_epoch_ms"] = int(now_utc.timestamp() * 1000)
            cached["server_boot_id"] = SERVER_BOOT_ID
            cached["last_internet_fetch_utc"] = snap["last_fetch_utc"]
            cached["cache_age_sec"] = snap["cache_age_sec"]
            cached["max_data_age_sec"] = snap["max_data_age_sec"]
            cached["next_refresh_in_sec"] = snap["next_refresh_in_sec"]
            cached["fetch_in_progress"] = snap["fetch_in_progress"]
            cached["data_fresh"] = snap["data_fresh"] if len(airports) > 0 else False
            cached["integrity_status"] = snap["integrity_status"] if len(airports) > 0 else "NO_AIRPORTS"
            cached["integrity_message"] = snap["integrity_message"] if len(airports) > 0 else "Nessun aeroporto configurato nel file Excel."
            cached["consecutive_fetch_failures"] = snap["consecutive_fetch_failures"]
            cached["airports_with_wx"] = snap["airports_with_wx"]
            return cached

    timeline_start = now_utc.replace(minute=0, second=0, microsecond=0)
    slots = [
        (timeline_start + datetime.timedelta(hours=h), timeline_start + datetime.timedelta(hours=h + 1))
        for h in range(HORIZON_HOURS)
    ]
    live_wx = snap["live_wx"]
    live_notams = snap["live_notams"]

    evaluated_airports = []

    for apt in airports:
        icao = apt["icao"]
        is_pri_zero = apt["priority"] == 0
        als_out = bool(als_by_airport.get(icao, False))

        raw_metar = live_wx[icao]["metar"]
        raw_taf = live_wx[icao]["taf"]

        metar_data = parse_metar_raw(raw_metar, now_utc)
        parsed_taf_full = parse_taf_raw(raw_taf, now_utc)
        taf_data = parsed_taf_full

        if taf_data:
            taf_expired = (now_utc >= taf_data["valid_to_utc"]) or (taf_data["valid_to_utc"] <= timeline_start)
            taf_data["is_stale"] = taf_expired
            if taf_expired:
                taf_data = None

        notam_eval = evaluate_airport_notams(icao, live_notams.get(icao), now_utc)
        notam_ui = serialize_notam_eval_for_ui(notam_eval)

        is_night_now = is_night_utc(icao, now_utc, lat=apt.get("lat"), lon=apt.get("lon"))
        day_night_label = "NIGHT" if is_night_now else "DAY"

        metar_valid_until = None
        if metar_data and not metar_data.get("is_stale"):
            metar_valid_until = max(
                timeline_start + datetime.timedelta(hours=1),
                metar_data["obs_time_utc"] + datetime.timedelta(hours=1),
            )

        disabled_set = disabled_procs_map.get(icao, set())

        airport_rwys: List[Tuple[str, str]] = []
        seen_rwy_keys = set()
        for p in apt["procedures"]:
            pr = str(p.get("rwy") or "").strip()
            pv = str(p.get("var_mag") or apt.get("var_mag") or "0E").strip()
            if re.match(r"^\d{2}", pr):
                key = (int(pr[:2]) * 10, pv.upper())
                if key not in seen_rwy_keys:
                    seen_rwy_keys.add(key)
                    airport_rwys.append((pr, pv))

        proc_results = []
        for proc in apt["procedures"]:
            pkey = make_proc_key(proc)
            is_atc_disabled = pkey in disabled_set
            slot_evals = []
            for s_start, s_end in slots:
                metar_covers = (metar_valid_until is not None) and (s_start < metar_valid_until) and (s_end > timeline_start)
                ev = evaluate_procedure_at_slot(
                    proc=proc,
                    icao=icao,
                    is_pri_zero=is_pri_zero,
                    slot_start=s_start,
                    slot_end=s_end,
                    metar_data=metar_data,
                    taf_data=taf_data,
                    notam_eval=notam_eval,
                    als_out=als_out,
                    max_xwind_kt=DEFAULT_MAX_XWIND_KT,
                    metar_covers_slot=metar_covers,
                    lat=apt.get("lat"),
                    lon=apt.get("lon"),
                    circling_rwys=airport_rwys,
                )
                ev["hour_label"] = s_start.strftime("%H:%M")
                ev["day_label"] = s_start.strftime("%d/%m")
                ev["slot_iso"] = s_start.isoformat()
                slot_evals.append(ev)

            proc_until_badge = compute_until_badge(slot_evals, slots)

            proc_results.append({
                **proc,
                "proc_key": pkey,
                "atc_disabled": is_atc_disabled,
                "als_out": als_out,
                "slots": slot_evals,
                "current_status": "ATC_OFF" if is_atc_disabled else (slot_evals[0]["status"] if slot_evals else "NO_DATA"),
                "until_badge": "ATC OFF" if is_atc_disabled else proc_until_badge,
            })

        active_procs = [p for p in proc_results if not p["atc_disabled"]]

        # Collect significant weather phenomena (FZ, TS, SN, PL, GR, GS) for this airport
        sig_wx_events = _collect_airport_sig_wx(metar_data, taf_data, timeline_start, slots[-1][1])

        # Airport-level hourly squares
        apt_slots = []
        for h_idx, (s_start, s_end) in enumerate(slots):
            metar_covers = (metar_valid_until is not None) and (s_start < metar_valid_until) and (s_end > timeline_start)
            taf_cond_h = get_taf_conditions_at_hour(taf_data, s_start, s_end)
            wx_paren_str, slot_sig_wx = _get_slot_wx_summary_str(metar_data, taf_cond_h, metar_covers)

            # Extract structured Ceiling, Visibility, and Wind for this slot
            ceils_h = []
            vis_h = []
            if metar_covers and metar_data and not metar_data.get("is_stale"):
                mc_h, mv_h, _, mrvr_h, _ = _extract_metar_worst(metar_data)
                if mc_h is not None:
                    ceils_h.append(mc_h)
                if mv_h is not None:
                    vis_h.append((mv_h, f"VIS {mv_h} m"))
                elif mrvr_h is not None:
                    vis_h.append((mrvr_h, f"RVR {mrvr_h} m"))
            if taf_cond_h:
                if taf_cond_h.get("ceil_ft") is not None:
                    ceils_h.append(taf_cond_h["ceil_ft"])
                trvr_h = taf_cond_h.get("min_rvr_m")
                tvis_h = taf_cond_h.get("effective_vis_m")
                if trvr_h is not None:
                    vis_h.append((trvr_h, f"RVR {trvr_h} m"))
                elif tvis_h is not None:
                    vis_h.append((tvis_h, f"VIS {tvis_h} m"))

            slot_ceil_str = _format_ceil_short(min(ceils_h)) if ceils_h else "N.A."
            slot_vis_str = min(vis_h, key=lambda x: x[0])[1] if vis_h else "N.A."

            green_procs = [p for p in active_procs if p["slots"][h_idx]["status"] == "OK"]
            yellow_procs = [p for p in active_procs if p["slots"][h_idx]["status"] == "YELLOW"]
            any_data = any(p["slots"][h_idx]["status"] != "NO_DATA" for p in active_procs)
            snowtam_blk = any(p["slots"][h_idx].get("snowtam_blocked") for p in active_procs)

            # Reference procedure for wind components in this slot (prefer best available, else first active)
            ref_proc_h = (green_procs[0] if green_procs else (yellow_procs[0] if yellow_procs else (active_procs[0] if active_procs else (proc_results[0] if proc_results else None))))
            slot_wind_tot = "N/D"
            slot_hw_tw = "N/D"
            slot_xw = "N/D"
            slot_cov = "N.A."
            if ref_proc_h:
                ps_ref = ref_proc_h["slots"][h_idx]
                slot_cov = ps_ref.get("coverage") or "N.A."
                # Pick worst-case wind between METAR and TAF if both present
                ev_cands = [e for e in (ps_ref.get("metar_eval"), ps_ref.get("taf_eval")) if e]
                if ev_cands:
                    best_w_ev = max(ev_cands, key=lambda e: e.get("total_wind_kt") or -1)
                    if best_w_ev.get("total_wind_kt") is not None:
                        slot_wind_tot = f"{_fmt_kt(best_w_ev['total_wind_kt'])} kt"
                    raw_hw = best_w_ev.get("rwy_wind_str") or "HW/TW: N/D"
                    slot_hw_tw = raw_hw.replace("HW/TW: ", "")
                    wc_h = best_w_ev.get("wind_comp") or {}
                    if wc_h.get("crosswind_gust_kt") is not None:
                        slot_xw = f"{wc_h['crosswind_gust_kt']} kt"

            if not active_procs:
                status = "NOT_OK"
                cond_label = "NON AGIBILE"
                cond_reason = "Tutte le procedure disattivate da ATC"
            elif not any_data:
                status = "NO_DATA"
                cond_label = "NO DATA"
                cond_reason = "Nessun dato METAR/TAF per questa fascia oraria"
            elif is_pri_zero:
                if green_procs:
                    sma15_ok = evaluate_pri0_sma15_at_slot(
                        pri0_sma15_req, s_start, s_end, metar_data, taf_data, als_out, metar_covers
                    )
                    bp = green_procs[0]
                    if sma15_ok:
                        status = "OK"
                        cond_label = "LAND + SMA 15 OK"
                        cond_reason = f"Atterrabile (es. RWY {bp['rwy']} {bp['approach']}) e SMA 15 soddisfatto"
                    else:
                        status = "YELLOW"
                        cond_label = "SOLO LAND (NO SMA 15)"
                        cond_reason = f"Atterrabile (es. RWY {bp['rwy']} {bp['approach']}), ma SMA 15 (W4:Z4) non soddisfatto"
                else:
                    status = "NOT_OK"
                    cond_label = "NON AGIBILE"
                    sample_reasons = active_procs[0]["slots"][h_idx]["reasons"] if active_procs else []
                    cond_reason = "; ".join(sample_reasons[:2]) if sample_reasons else "Sotto minime di atterraggio"
            else:
                if green_procs:
                    status = "OK"
                    bp = green_procs[0]
                    cond_label = "SMA 30 OK"
                    cond_reason = f"Soddisfa SMA 30 (es. RWY {bp['rwy']} {bp['approach']})"
                elif yellow_procs:
                    status = "YELLOW"
                    bp = yellow_procs[0]
                    cond_label = "SMA 15 OK"
                    cond_reason = f"Soddisfa SMA 15 (es. RWY {bp['rwy']} {bp['approach']}), sotto SMA 30"
                else:
                    status = "NOT_OK"
                    cond_label = "NON AGIBILE"
                    sample_reasons = active_procs[0]["slots"][h_idx]["reasons"] if active_procs else []
                    cond_reason = "; ".join(sample_reasons[:2]) if sample_reasons else "Sotto minime SMA 15"

            apt_slots.append({
                "hour_label": s_start.strftime("%H:%M"),
                "day_label": s_start.strftime("%d/%m"),
                "status": status,
                "ok": status == "OK",
                "is_yellow": status == "YELLOW",
                "ok_count": len(green_procs),
                "yellow_count": len(yellow_procs),
                "total_procs": len(active_procs),
                "snowtam_blocked": snowtam_blk,
                "sig_wx": slot_sig_wx,
                "coverage": slot_cov,
                "ceil_str": slot_ceil_str,
                "vis_str": slot_vis_str,
                "wind_tot": slot_wind_tot,
                "hw_tw": slot_hw_tw,
                "xw": slot_xw,
                "cond_label": cond_label,
                "cond_reason": cond_reason,
                "summary": f"{cond_label} ({wx_paren_str})",
            })

        apt_until_badge = compute_until_badge(apt_slots, slots)
        apt_current_status = apt_slots[0]["status"] if apt_slots else "NO_DATA"

        # Resume Ceiling Ora & Visibilita Ora: worst-case coerente con il primo quadratino orario (METAR + TREND + TAF)
        taf0 = get_taf_conditions_at_hour(taf_data, slots[0][0], slots[0][1]) if taf_data else None
        ceil_candidates: List[int] = []
        ceil_sensor_nd = False
        vis_candidates = []

        if metar_data and not metar_data.get("is_stale"):
            m_ceil_w, m_vis_w, _, m_rvr_w, _ = _extract_metar_worst(metar_data)
            if m_ceil_w is not None:
                ceil_candidates.append(m_ceil_w)
            else:
                ceil_sensor_nd = True
            if m_vis_w is not None:
                vis_candidates.append((m_vis_w, f"VIS {m_vis_w} m"))
            elif m_rvr_w is not None:
                vis_candidates.append((m_rvr_w, f"RVR {m_rvr_w} m"))


        if ceil_candidates:
            worst_ceil = min(ceil_candidates)
            cur_ceiling_str = "CAVOK / NSC" if worst_ceil >= 99999 else f"{worst_ceil} ft"
        elif ceil_sensor_nd:
            cur_ceiling_str = "N.D."
        else:
            cur_ceiling_str = "N.A."

        cur_vis_str = min(vis_candidates, key=lambda x: x[0])[1] if vis_candidates else "N.A."

        # Airport current wind summary
        cur_xwind_str = "XW: N/D"
        cur_rwy_wind_str = "HW/TW: N/D"
        cur_tot_wind_str = "WIND: N/D"
        wind_ref_procs = active_procs if active_procs else proc_results
        if wind_ref_procs and wind_ref_procs[0]["slots"]:
            s0 = wind_ref_procs[0]["slots"][0]
            src_ev = s0.get("metar_eval") or s0.get("taf_eval")
            if src_ev:
                wc = src_ev.get("wind_comp") or {}
                if wc.get("crosswind_gust_kt") is not None:
                    cur_xwind_str = f"XW: {wc['crosswind_gust_kt']}kt"
                cur_rwy_wind_str = src_ev.get("rwy_wind_str") or "HW/TW: N/D"
                if src_ev.get("total_wind_kt") is not None:
                    cur_tot_wind_str = f"WIND: {_fmt_kt(src_ev['total_wind_kt'])}kt"

        evaluated_airports.append({
            "icao": icao,
            "name": apt.get("name", ""),
            "priority": apt["priority"],
            "priority_label": apt["priority_label"],
            "tdf": apt["tdf"],
            "is_pri_zero": is_pri_zero,
            "var_mag": apt["var_mag"],
            "day_night_label": day_night_label,
            "cur_xwind_str": cur_xwind_str,
            "cur_rwy_wind_str": cur_rwy_wind_str,
            "cur_tot_wind_str": cur_tot_wind_str,
            "als_out": als_out,
            "metar": metar_data,
            "taf": parsed_taf_full,
            "fetch_source": live_wx[icao]["source"],
            "fetch_error": live_wx[icao]["error"],
            **notam_ui,
            "sig_wx_events": sig_wx_events,
            "current_status": apt_current_status,
            "currently_ok": apt_current_status == "OK",
            "until_badge": apt_until_badge,
            "cur_ceiling_str": cur_ceiling_str,
            "cur_vis_str": cur_vis_str,
            "apt_slots": apt_slots,
            "procedures": proc_results,
            "disabled_procs": sorted(list(disabled_set)),
        })

    # RECOMMENDED ALT selection among PRI > 0:
    # 1) Prefer first GREEN alternate (SMA 30) in priority order.
    # 2) Otherwise, need AT LEAST TWO YELLOW alternates (SMA 15) simultaneously -> pick first 2, TDF = max(tdf1, tdf2).
    # 3) If only 0 or 1 YELLOW (and 0 GREEN) -> NESSUNO.
    green_alts = [a for a in evaluated_airports if not a["is_pri_zero"] and a["current_status"] == "OK"]
    yellow_alts = [a for a in evaluated_airports if not a["is_pri_zero"] and a["current_status"] == "YELLOW"]

    recommended_alt_text = "NESSUNO"
    recommended_alt_status = "NONE"  # 'GREEN' | 'YELLOW' | 'NONE'
    recommended_tdf = None

    if green_alts:
        best_g = green_alts[0]
        recommended_tdf = best_g["tdf"]
        tdf_part = f" | TDF {recommended_tdf}" if recommended_tdf is not None else ""
        recommended_alt_text = f"{best_g['icao']}{tdf_part}"
        recommended_alt_status = "GREEN"
    elif len(yellow_alts) >= 2:
        y1, y2 = yellow_alts[0], yellow_alts[1]
        tdfs = [t for t in (y1["tdf"], y2["tdf"]) if t is not None]
        recommended_tdf = max(tdfs) if tdfs else None
        tdf_part = f" | TDF {recommended_tdf}" if recommended_tdf is not None else ""
        recommended_alt_text = f"{y1['icao']} + {y2['icao']}{tdf_part}"
        recommended_alt_status = "YELLOW"

    # Full-screen red alert ONLY if PRI 0 cannot land right now (i.e. status is NOT_OK / NO_DATA, NOT when GREEN or YELLOW)
    pri_zero_apt = next((a for a in evaluated_airports if a["is_pri_zero"]), None)
    pri_zero_not_ok = bool(pri_zero_apt and pri_zero_apt["current_status"] not in ("OK", "YELLOW"))

    result_obj = {
        "generated_at_utc": now_utc.strftime("%d/%m/%Y %H:%M:%SZ"),
        "server_utc_epoch_ms": int(now_utc.timestamp() * 1000),
        "server_boot_id": SERVER_BOOT_ID,
        "last_internet_fetch_utc": snap["last_fetch_utc"],
        "cache_age_sec": snap["cache_age_sec"],
        "max_data_age_sec": snap["max_data_age_sec"],
        "next_refresh_in_sec": snap["next_refresh_in_sec"],
        "fetch_in_progress": snap["fetch_in_progress"],
        "data_fresh": snap["data_fresh"] if len(evaluated_airports) > 0 else False,
        "integrity_status": snap["integrity_status"] if len(evaluated_airports) > 0 else "NO_AIRPORTS",
        "integrity_message": snap["integrity_message"] if len(evaluated_airports) > 0 else "Nessun aeroporto configurato nel file Excel.",
        "consecutive_fetch_failures": snap["consecutive_fetch_failures"],
        "airports_with_wx": snap["airports_with_wx"],
        "refresh_interval_sec": REFRESH_INTERVAL_SEC,
        "timeline_hours": [{"hour": s[0].strftime("%H:%M"), "day": s[0].strftime("%d/%m")} for s in slots],
        "max_xwind_kt": DEFAULT_MAX_XWIND_KT,
        "horizon_hours": HORIZON_HOURS,
        "best_alternate_now": recommended_alt_text,
        "recommended_alt_status": recommended_alt_status,
        "recommended_tdf": recommended_tdf,
        "pri_zero_icao": pri_zero_apt["icao"] if pri_zero_apt else None,
        "pri_zero_not_ok": pri_zero_not_ok,
        "pri0_sma15_req": pri0_sma15_req,
        "state_version": state_version,
        "airports": evaluated_airports,
    }
    with ASSESSMENT_CACHE_LOCK:
        _ASSESSMENT_CACHE_KEY = cache_key
        _ASSESSMENT_CACHE_DATA = result_obj
    return result_obj


@app.after_request
def add_security_headers_and_gzip(response):
    """Hardening HTTP headers + compressione Gzip automatica per risposte JSON/HTML."""
    response.headers["X-Frame-Options"] = "DENY"
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["Referrer-Policy"] = "no-referrer"
    response.headers["Permissions-Policy"] = "geolocation=(), microphone=(), camera=()"
    if (request.path == "/" or request.path.startswith("/api/")) and response.mimetype != "text/event-stream":
        response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"

    # Comprimi in Gzip risposte JSON/HTML >= 1KB (riduce /api/status da ~970KB a ~35KB)
    try:
        accept_enc = request.headers.get("Accept-Encoding", "").lower()
        if (
            response.status_code == 200
            and not getattr(response, "direct_passthrough", False)
            and response.mimetype in ("application/json", "text/html", "text/css", "application/javascript")
            and "gzip" in accept_enc
            and "Content-Encoding" not in response.headers
            and hasattr(response, "get_data")
        ):
            raw_data = response.get_data()
            if raw_data and len(raw_data) >= 1024:
                gz_data = gzip.compress(raw_data, compresslevel=6)
                response.set_data(gz_data)
                response.headers["Content-Encoding"] = "gzip"
                response.headers["Vary"] = "Accept-Encoding"
                response.headers["Content-Length"] = str(len(gz_data))
    except Exception:
        pass
    return response


@app.route("/")
def index():
    ensure_background_poller()
    return render_template("index.html")

@app.route("/favicon-woody.svg")
@app.route("/favicon.ico")
def favicon():
    templates_dir = os.path.join(os.path.dirname(os.path.abspath(__file__)), "templates")
    return send_from_directory(
        templates_dir,
        "favicon-woody.svg",
        mimetype="image/svg+xml"
    )

@app.route("/api/heartbeat", methods=["GET"])
def api_heartbeat():
    """Controllo bilaterale leggero di liveness server + integrità/freschezza dati meteo."""
    ensure_background_poller()
    now_utc = datetime.datetime.now(datetime.timezone.utc)
    airports, _ = load_airports_from_excel(EXCEL_PATH)
    summary = CACHE.get_integrity_summary()
    with STATE_LOCK:
        ver = STATE_VERSION
    has_apts = len(airports) > 0
    return jsonify({
        "ok": True,
        "server_boot_id": SERVER_BOOT_ID,
        "server_utc": now_utc.strftime("%d/%m/%Y %H:%M:%SZ"),
        "server_utc_epoch_ms": int(now_utc.timestamp() * 1000),
        "state_version": ver,
        "airports_loaded": len(airports),
        "data_fresh": summary["data_fresh"] if has_apts else False,
        "integrity_status": summary["integrity_status"] if has_apts else "NO_AIRPORTS",
        "integrity_message": summary["integrity_message"] if has_apts else "Nessun aeroporto configurato nel file Excel.",
        "last_fetch_utc": summary["last_fetch_utc"],
        "cache_age_sec": summary["cache_age_sec"],
        "max_data_age_sec": summary["max_data_age_sec"],
        "next_refresh_in_sec": summary["next_refresh_in_sec"],
        "fetch_in_progress": summary["fetch_in_progress"],
        "consecutive_fetch_failures": summary["consecutive_fetch_failures"],
        "airports_with_wx": summary["airports_with_wx"],
    })


@app.route("/api/events")
def api_events():
    """Server-Sent Events endpoint (max 8 client contemporanei, deduplica per tab cid, ping JSON ogni 10s)."""
    ensure_background_poller()
    raw_cid = (request.args.get("cid") or "").strip()
    cid = raw_cid if _CID_RE.match(raw_cid) else f"anon-{uuid.uuid4().hex[:12]}"

    with SSE_LOCK:
        old_q = SSE_SUBSCRIBERS.pop(cid, None)
        if old_q is not None:
            try:
                old_q.put_nowait(None)
            except queue.Full:
                pass
        if len(SSE_SUBSCRIBERS) >= MAX_SSE_CLIENTS:
            audit_event("SSE_REJECTED", f"ACTIVE={len(SSE_SUBSCRIBERS)}/{MAX_SSE_CLIENTS}")
            return jsonify({"error": f"Limite massimo di {MAX_SSE_CLIENTS} client contemporanei raggiunto."}), 429
        q: queue.Queue = queue.Queue(maxsize=20)
        SSE_SUBSCRIBERS[cid] = q
        active_now = len(SSE_SUBSCRIBERS)

    log_verbose("SSE", f"Client connesso ({active_now}/{MAX_SSE_CLIENTS}) cid={cid[:12]} IP={get_client_ip()}")

    def event_stream():
        try:
            yield f"data: {_build_sse_state_payload()}\n\n"
            while True:
                try:
                    msg = q.get(timeout=10)
                    if msg is None:
                        break
                    yield f"data: {msg}\n\n"
                except queue.Empty:
                    yield f"event: ping\ndata: {_build_sse_state_payload()}\n\n"
        finally:
            with SSE_LOCK:
                if SSE_SUBSCRIBERS.get(cid) is q:
                    SSE_SUBSCRIBERS.pop(cid, None)
                rem_now = len(SSE_SUBSCRIBERS)
            log_verbose("SSE", f"Client disconnesso ({rem_now}/{MAX_SSE_CLIENTS}) cid={cid[:12]}")

    return Response(
        stream_with_context(event_stream()),
        mimetype="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "X-Accel-Buffering": "no",
            "Connection": "keep-alive",
        },
    )


@app.route("/api/status", methods=["GET", "POST"])
def api_status():
    global LAST_FORCE_REFRESH_MONO
    if request.method == "POST":
        payload = request.get_json(silent=True) or {}
        force_download = bool(payload.get("force_download", False))
        client_cid = str(payload.get("cid") or request.headers.get("X-Client-Id") or "").strip()
    else:
        force_download = request.args.get("force_download", "false").lower() == "true"
        client_cid = str(request.args.get("cid") or request.headers.get("X-Client-Id") or "").strip()

    if not force_download:
        allowed, retry_after = check_status_rate_limit(get_client_ip(), client_cid)
        if not allowed:
            return jsonify({
                "error": f"Troppe richieste /api/status ravvicinate: ricarica la pagina (Ctrl+F5) o attendi {retry_after}s.",
                "retry_after_sec": retry_after,
            }), 429

    if force_download:
        with FORCE_REFRESH_LOCK:
            now_mono = time.monotonic()
            elapsed = now_mono - LAST_FORCE_REFRESH_MONO
            if LAST_FORCE_REFRESH_MONO > 0 and elapsed < FORCE_REFRESH_COOLDOWN_SEC:
                rem = int(math.ceil(FORCE_REFRESH_COOLDOWN_SEC - elapsed))
                audit_event("UPDATE_NOW_RATE_LIMITED", f"RETRY_AFTER={rem}s")
                return jsonify({
                    "error": f"Update NOW già eseguito di recente: attendi {rem}s.",
                    "retry_after_sec": rem,
                }), 429
            LAST_FORCE_REFRESH_MONO = now_mono
        audit_event("UPDATE_NOW", "Download manuale forzato dall'utente")

    try:
        data = build_full_assessment(force_download=force_download)
        return jsonify(data)
    except Exception as e:
        import traceback
        log_verbose("API_ERROR", f"Errore in /api/status: {e}\n{traceback.format_exc()}")
        return jsonify({"error": "Errore interno elaborazione dati", "airports": []}), 500


@app.route("/api/toggle_als", methods=["POST"])
def api_toggle_als():
    payload = request.get_json(silent=True) or {}
    icao = str(payload.get("icao", "")).strip().upper()
    pin = str(payload.get("pin") or request.headers.get("X-Operational-Pin") or "").strip()

    if not _ICAO_RE.match(icao):
        return jsonify({"error": "Codice ICAO non valido."}), 400

    ok, status_code, msg = verify_operational_pin(pin, f"TOGGLE_ALS:{icao}")
    if not ok:
        return jsonify({"error": msg, "auth_required": True}), status_code

    with STATE_LOCK:
        new_val = not SHARED_ALS_BY_AIRPORT.get(icao, False)
        SHARED_ALS_BY_AIRPORT[icao] = new_val
    audit_event("ALS_OUT_TOGGLE", f"ICAO={icao} | ALS_OUT={'ON' if new_val else 'OFF'}")
    broadcast_state_change()
    return jsonify(build_full_assessment(force_download=False))


@app.route("/api/toggle_proc", methods=["POST"])
def api_toggle_proc():
    payload = request.get_json(silent=True) or {}
    icao = str(payload.get("icao", "")).strip().upper()
    proc_key = str(payload.get("proc_key", "")).strip()
    pin = str(payload.get("pin") or request.headers.get("X-Operational-Pin") or "").strip()

    if not _ICAO_RE.match(icao) or not proc_key or len(proc_key) > 64 or "|" not in proc_key:
        return jsonify({"error": "Parametri procedura non validi."}), 400

    ok, status_code, msg = verify_operational_pin(pin, f"TOGGLE_PROC:{icao}:{proc_key}")
    if not ok:
        return jsonify({"error": msg, "auth_required": True}), status_code

    with STATE_LOCK:
        s = SHARED_DISABLED_PROCS.setdefault(icao, set())
        if proc_key in s:
            s.remove(proc_key)
            new_state = "ENABLED"
            if not s:
                SHARED_DISABLED_PROCS.pop(icao, None)
        else:
            s.add(proc_key)
            new_state = "DISABLED_ATC"
    audit_event("PROC_ATC_TOGGLE", f"ICAO={icao} | PROC={proc_key} | STATE={new_state}")
    broadcast_state_change()
    return jsonify(build_full_assessment(force_download=False))


if __name__ == "__main__":
    ensure_background_poller()
    app.run(host="0.0.0.0", port=5000, debug=False, threaded=True)
