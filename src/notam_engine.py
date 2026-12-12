"""
D.I.V.E.R.T. — Modular NOTAM & SNOWTAM Engine (Baltic + Poland Verified Edition)
================================================================================
Interfaccia modulare tra il programma principale (app.py) e i soli feed NOTAM/SNOWTAM
ufficiali, live e operativamente affidabili.

Provider registrati per prefisso ICAO (PREFIX_PROVIDERS):
  - EE* (Estonia):  JSON ufficiale live da https://aim.eans.ee/web/notampib/area24.json (1 fetch condiviso)
  - EV* (Lettonia): pagina ufficiale live da https://ais.lgs.lv/notam/displayfile/All%20valid?refresh=1 (1 fetch condiviso)
  - EP* (Polonia):  API ufficiale FAA https://notams.aim.faa.gov/notamSearch/search (session warmup + curl_cffi/curl)
  - EY* (Lituania): verifica manuale (ans.lt protetto da Cloudflare anti-bot; nessuna sorgente non affidabile usata)

Ordine di risoluzione per ogni aeroporto:
  1. ICAO_PROVIDERS[icao]          -> override esatto per singolo aeroporto
  2. PREFIX_PROVIDERS[icao[:2]]    -> provider nazionale/FIR (EE, EV, EP, EY, ...)
  3. _default_unavailable_provider -> fallback sicuro ("Verifica manuale / EAD")

Per cambiare teatro operativo (es. Italia LI*) basta sostituire questo file `notam_engine.py`
insieme al file Excel, senza modificare `app.py` né `weather_engine.py`.
"""
import io
import sys
import os
import re
import json
import time
import shutil
import tempfile
import subprocess
import html as html_lib
import threading
import datetime
import warnings
from urllib.parse import urlencode
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import Dict, List, Optional, Any, Callable, Tuple

import requests
from urllib3.exceptions import InsecureRequestWarning

try:
    from curl_cffi import requests as _cffi_requests  # type: ignore
except Exception:
    _cffi_requests = None


# ==============================================================================
# LOGGING & MULTI-TRANSPORT RESILIENT HTTP HELPERS (WAF-FRIENDLY + TLS STRICT)
# ==============================================================================
_BROWSER_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,application/json,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9,lt;q=0.8",
    "Cache-Control": "no-cache",
}


def _notam_log(tag: str, msg: str) -> None:
    ts = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%d %H:%M:%SZ")
    print(f"[{ts}] [{tag}] {msg}", flush=True)


def _find_curl_bin() -> Optional[str]:
    for cand in ("curl.exe", "curl"):
        p = shutil.which(cand)
        if p:
            return p
    return None


def _curl_cli_request(
    url: str,
    method: str = "GET",
    post_data: Optional[str] = None,
    headers_dict: Optional[Dict[str, str]] = None,
    warmup_url: Optional[str] = None,
    timeout: int = 14,
) -> bytes:
    """
    Esegue una richiesta tramite il binario `curl` di sistema (Windows Schannel / Linux HTTP2)
    con cookie-jar temporaneo per gestire session warmup contro WAF che bloccano `requests`.
    """
    curl_bin = _find_curl_bin()
    if not curl_bin:
        raise RuntimeError("curl CLI non trovato nel sistema")

    hdrs = dict(_BROWSER_HEADERS)
    if headers_dict:
        hdrs.update(headers_dict)

    cookie_fd, cookie_path = tempfile.mkstemp(prefix="divert_ck_", suffix=".txt")
    os.close(cookie_fd)
    try:
        base_flags = [
            curl_bin,
            "-sS",
            "-L",
            "--max-time", str(timeout),
            "-b", cookie_path,
            "-c", cookie_path,
        ]

        if warmup_url:
            warm_cmd = list(base_flags) + [
                "-H", f"User-Agent: {hdrs['User-Agent']}",
                "-H", f"Accept-Language: {hdrs['Accept-Language']}",
                "-o", os.devnull,
                warmup_url,
            ]
            subprocess.run(warm_cmd, capture_output=True, timeout=timeout + 2, check=False)

        cmd = list(base_flags) + ["-w", "\n__HTTP_STATUS__:%{http_code}"]
        for k, v in hdrs.items():
            cmd.extend(["-H", f"{k}: {v}"])
        if method.upper() == "POST":
            cmd.extend(["-X", "POST"])
            if post_data is not None:
                cmd.extend(["--data-raw", str(post_data)])
        cmd.append(url)

        proc = subprocess.run(cmd, capture_output=True, timeout=timeout + 3)
        if proc.returncode != 0:
            err_msg = proc.stderr.decode("utf-8", errors="ignore").strip()
            raise RuntimeError(f"curl exit {proc.returncode}: {err_msg[:200]}")

        marker = b"\n__HTTP_STATUS__:"
        out = proc.stdout
        idx = out.rfind(marker)
        if idx == -1:
            raise RuntimeError("curl output senza status code")
        body = out[:idx]
        status_str = out[idx + len(marker):].decode("ascii", errors="ignore").strip()
        status_code = int(status_str) if status_str.isdigit() else 0
        if status_code >= 400 or status_code == 0:
            raise RuntimeError(f"curl HTTP {status_code} per {url}")
        return body
    finally:
        try:
            os.remove(cookie_path)
        except OSError:
            pass


def _cffi_request(
    url: str,
    method: str = "GET",
    post_data: Optional[Any] = None,
    headers_dict: Optional[Dict[str, str]] = None,
    warmup_url: Optional[str] = None,
    timeout: int = 14,
) -> bytes:
    """Usa curl_cffi con impersonazione TLS/HTTP2 nativa di Chrome (preservando gli header Chrome)."""
    if _cffi_requests is None:
        raise RuntimeError("curl_cffi non installato")
    extra_hdrs = dict(headers_dict) if headers_dict else {}
    sess = _cffi_requests.Session(impersonate="chrome")
    if warmup_url:
        try:
            sess.get(warmup_url, timeout=timeout)
        except Exception:
            pass
    if method.upper() == "POST":
        r = sess.post(url, data=post_data, headers=extra_hdrs, timeout=timeout)
    else:
        r = sess.get(url, headers=extra_hdrs, timeout=timeout)
    r.raise_for_status()
    return r.content


def _requests_session_request(
    url: str,
    method: str = "GET",
    post_data: Optional[Any] = None,
    headers_dict: Optional[Dict[str, str]] = None,
    warmup_url: Optional[str] = None,
    timeout: int = 12,
) -> bytes:
    """Richiesta standard tramite requests.Session con verifica TLS stretta e fallback su SSLError."""
    hdrs = dict(_BROWSER_HEADERS)
    if headers_dict:
        hdrs.update(headers_dict)

    sess = requests.Session()
    if warmup_url:
        try:
            sess.get(warmup_url, headers={"User-Agent": hdrs["User-Agent"], "Accept-Language": hdrs["Accept-Language"]}, timeout=timeout, verify=True)
        except Exception:
            pass

    try:
        if method.upper() == "POST":
            r = sess.post(url, data=post_data, headers=hdrs, timeout=timeout, verify=True)
        else:
            r = sess.get(url, headers=hdrs, timeout=timeout, verify=True)
        r.raise_for_status()
        return r.content
    except requests.exceptions.SSLError as ssl_err:
        _notam_log("NOTAM_TLS", f"WARN: Verifica certificato SSL fallita su {url} ({ssl_err}) -> fallback TLS")
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", InsecureRequestWarning)
            if method.upper() == "POST":
                r = sess.post(url, data=post_data, headers=hdrs, timeout=timeout, verify=False)
            else:
                r = sess.get(url, headers=hdrs, timeout=timeout, verify=False)
            r.raise_for_status()
            return r.content


def http_fetch_bytes(
    url: str,
    method: str = "GET",
    post_data: Optional[Any] = None,
    headers_dict: Optional[Dict[str, str]] = None,
    warmup_url: Optional[str] = None,
    browser_stealth: bool = False,
    timeout: int = 14,
) -> bytes:
    """
    Scarica contenuti binari con trasporto adattivo:
      - Se browser_stealth=True (siti dietro WAF come notams.aim.faa.gov):
        prova in ordine: 1) curl_cffi Chrome -> 2) curl CLI HTTP/2 + cookie-jar -> 3) requests.Session
      - Altrimenti (API aperte come eans.ee, ais.lgs.lv):
        prova requests.Session e solo in caso di 403 riprova con curl_cffi / curl CLI.
    """
    errors: List[str] = []

    if browser_stealth:
        if _cffi_requests is not None:
            try:
                return _cffi_request(url, method=method, post_data=post_data, headers_dict=headers_dict, warmup_url=warmup_url, timeout=timeout)
            except Exception as e:
                errors.append(f"curl_cffi: {e}")
        try:
            return _curl_cli_request(url, method=method, post_data=post_data, headers_dict=headers_dict, warmup_url=warmup_url, timeout=timeout)
        except Exception as e:
            errors.append(f"curl_cli: {e}")
        try:
            return _requests_session_request(url, method=method, post_data=post_data, headers_dict=headers_dict, warmup_url=warmup_url, timeout=timeout)
        except Exception as e:
            errors.append(f"requests: {e}")
        raise RuntimeError(" | ".join(errors))

    # Modalità standard (veloce per API senza WAF)
    try:
        return _requests_session_request(url, method=method, post_data=post_data, headers_dict=headers_dict, warmup_url=warmup_url, timeout=timeout)
    except Exception as e:
        errors.append(f"requests: {e}")
        if "403" in str(e):
            if _cffi_requests is not None:
                try:
                    return _cffi_request(url, method=method, post_data=post_data, headers_dict=headers_dict, warmup_url=warmup_url, timeout=timeout)
                except Exception as e2:
                    errors.append(f"curl_cffi: {e2}")
            try:
                return _curl_cli_request(url, method=method, post_data=post_data, headers_dict=headers_dict, warmup_url=warmup_url, timeout=timeout)
            except Exception as e3:
                errors.append(f"curl_cli: {e3}")
        raise RuntimeError(" | ".join(errors))


def http_fetch_text(
    url: str,
    method: str = "GET",
    post_data: Optional[Any] = None,
    headers_dict: Optional[Dict[str, str]] = None,
    warmup_url: Optional[str] = None,
    browser_stealth: bool = False,
    timeout: int = 14,
) -> str:
    raw = http_fetch_bytes(
        url,
        method=method,
        post_data=post_data,
        headers_dict=headers_dict,
        warmup_url=warmup_url,
        browser_stealth=browser_stealth,
        timeout=timeout,
    )
    return raw.decode("utf-8", errors="ignore").strip()


# ==============================================================================
# SHARED SHORT-TTL FEED CACHE (1 FETCH PER NAZIONE A CICLO)
# ==============================================================================
_SHARED_FEED_LOCK = threading.Lock()
_SHARED_FEED_INFLIGHT: Dict[str, threading.Lock] = {}
_SHARED_FEED_CACHE: Dict[str, Tuple[float, str]] = {}
_SHARED_FEED_TTL_SEC = 25.0


def _fetch_shared_feed(
    url: str,
    headers_dict: Optional[Dict[str, str]] = None,
    browser_stealth: bool = False,
    timeout: int = 14,
) -> str:
    now = time.monotonic()
    with _SHARED_FEED_LOCK:
        cached = _SHARED_FEED_CACHE.get(url)
        if cached and (now - cached[0]) < _SHARED_FEED_TTL_SEC:
            return cached[1]
        url_lock = _SHARED_FEED_INFLIGHT.setdefault(url, threading.Lock())

    with url_lock:
        now2 = time.monotonic()
        with _SHARED_FEED_LOCK:
            cached2 = _SHARED_FEED_CACHE.get(url)
            if cached2 and (now2 - cached2[0]) < _SHARED_FEED_TTL_SEC:
                return cached2[1]
        text = http_fetch_text(url, method="GET", headers_dict=headers_dict, browser_stealth=browser_stealth, timeout=timeout)
        with _SHARED_FEED_LOCK:
            _SHARED_FEED_CACHE[url] = (time.monotonic(), text)
        return text


def _html_to_clean_text(raw_html: str) -> str:
    if not raw_html:
        return ""
    txt = re.sub(r"(?is)<(script|style|noscript|svg)[^>]*>.*?</\1>", "\n", raw_html)
    txt = re.sub(r"(?i)<br\s*/?>", "\n", txt)
    txt = re.sub(r"(?i)</?(p|div|tr|li|ul|ol|table|thead|tbody|td|th|pre|section|article|header|footer|h[1-6]|hr)[^>]*>", "\n", txt)
    txt = re.sub(r"<[^>]+>", " ", txt)
    txt = html_lib.unescape(txt)
    txt = txt.replace("\r\n", "\n").replace("\r", "\n").replace("\xa0", " ")
    lines = [re.sub(r"[ \t]+", " ", ln).strip() for ln in txt.split("\n")]
    return "\n".join(ln for ln in lines if ln)


# ==============================================================================
# DATE, SNOWTAM (GRF + CLASSIC) & NOTAM PARSERS
# ==============================================================================
def _parse_any_notam_dt_utc(s: Any, ref_utc: datetime.datetime) -> Optional[datetime.datetime]:
    if s is None or s == "":
        return None

    # Supporto timestamp numerici Unix (secondi o millisecondi)
    if isinstance(s, (int, float)) and not isinstance(s, bool):
        ts = float(s)
        if ts > 1e11:
            ts /= 1000.0
        if 946684800.0 <= ts <= 4102444800.0:  # 2000..2100
            return datetime.datetime.fromtimestamp(ts, tz=datetime.timezone.utc)
        return None

    # Supporto oggetti data strutturati (es. {"date": "2026-12-01", "time": "10:00"} o {"year": 2026, ...})
    if isinstance(s, dict):
        if _ci_get(s, "perm", "isPerm", "permanent") is True:
            return ref_utc + datetime.timedelta(days=365)
        nested_val = _ci_get(s, "value", "utc", "iso", "timestamp", "datetime", "dateTime", "text", "raw")
        if nested_val is not None:
            return _parse_any_notam_dt_utc(nested_val, ref_utc)
        d_part = _ci_get(s, "date")
        t_part = _ci_get(s, "time")
        if d_part is not None:
            comb = f"{str(d_part).strip()} {str(t_part).strip()}" if t_part else f"{str(d_part).strip()} 00:00"
            return _parse_any_notam_dt_utc(comb, ref_utc)
        y_v = _ci_get(s, "year", "y")
        mo_v = _ci_get(s, "month", "mon", "m")
        d_v = _ci_get(s, "day", "d")
        if y_v is not None and mo_v is not None and d_v is not None:
            try:
                y_i = int(y_v)
                if y_i < 100:
                    y_i += 2000
                h_i = int(_ci_get(s, "hour", "hh", "h") or 0)
                mi_i = int(_ci_get(s, "minute", "min", "mi") or 0)
                return datetime.datetime(y_i, int(mo_v), int(d_v), h_i, mi_i, tzinfo=datetime.timezone.utc)
            except (ValueError, TypeError):
                return None
        return None

    val = str(s).strip().upper().replace("EST", "").replace("UTC", "").strip()
    if not val:
        return None
    if val in ("PERM", "UFN", "PERMANENT"):
        return ref_utc + datetime.timedelta(days=365)

    # 10 cifre ICAO: YYMMDDHHMM
    m10 = re.match(r"^(\d{2})(\d{2})(\d{2})(\d{2})(\d{2})$", val)
    if m10:
        try:
            return datetime.datetime(
                2000 + int(m10.group(1)),
                int(m10.group(2)),
                int(m10.group(3)),
                int(m10.group(4)),
                int(m10.group(5)),
                tzinfo=datetime.timezone.utc,
            )
        except ValueError:
            return None

    # 12 cifre: YYYYMMDDHHMM
    m12 = re.match(r"^(\d{4})(\d{2})(\d{2})(\d{2})(\d{2})$", val)
    if m12:
        try:
            return datetime.datetime(
                int(m12.group(1)),
                int(m12.group(2)),
                int(m12.group(3)),
                int(m12.group(4)),
                int(m12.group(5)),
                tzinfo=datetime.timezone.utc,
            )
        except ValueError:
            return None

    # ISO-8601 / YYYY-MM-DD HH:MM(:SS)(.fff)(Z|+00:00)
    m_ymd = re.match(
        r"^(\d{4})[/\-\.](\d{2})[/\-\.](\d{2})(?:[T\s]+(\d{2}):?(\d{2})(?::\d{2}(?:\.\d+)?)?)?(?:Z|[+-]\d{2}:?\d{2})?$",
        val,
    )
    if m_ymd:
        try:
            return datetime.datetime(
                int(m_ymd.group(1)),
                int(m_ymd.group(2)),
                int(m_ymd.group(3)),
                int(m_ymd.group(4) or 0),
                int(m_ymd.group(5) or 0),
                tzinfo=datetime.timezone.utc,
            )
        except ValueError:
            return None

    # Europeo DD.MM.YYYY HH:MM
    m_eu = re.match(r"^(\d{2})\.(\d{2})\.(\d{4})\s+(\d{2}):?(\d{2})$", val)
    if m_eu:
        try:
            return datetime.datetime(
                int(m_eu.group(3)),
                int(m_eu.group(2)),
                int(m_eu.group(1)),
                int(m_eu.group(4)),
                int(m_eu.group(5)),
                tzinfo=datetime.timezone.utc,
            )
        except ValueError:
            return None

    # US MM/DD/YYYY HHMM
    m_us = re.match(r"^(\d{2})/(\d{2})/(\d{4})\s+(\d{2}):?(\d{2})$", val)
    if m_us:
        try:
            return datetime.datetime(
                int(m_us.group(3)),
                int(m_us.group(1)),
                int(m_us.group(2)),
                int(m_us.group(4)),
                int(m_us.group(5)),
                tzinfo=datetime.timezone.utc,
            )
        except ValueError:
            return None

    # Epoch come stringa numerica
    if re.match(r"^\d{10,13}$", val):
        return _parse_any_notam_dt_utc(int(val), ref_utc)

    return None


def _resolve_mmddhhmm_utc(mm: int, dd: int, hh: int, mi: int, ref_utc: datetime.datetime) -> Optional[datetime.datetime]:
    best_dt = None
    best_diff = None
    for y in (ref_utc.year - 1, ref_utc.year, ref_utc.year + 1):
        try:
            cand = datetime.datetime(y, mm, dd, hh, mi, tzinfo=datetime.timezone.utc)
            diff = abs((cand - ref_utc).total_seconds())
            if best_diff is None or diff < best_diff:
                best_diff = diff
                best_dt = cand
        except ValueError:
            continue
    return best_dt


def _extract_bc_validity(upper_text: str, ref_utc: datetime.datetime) -> Tuple[Optional[datetime.datetime], Optional[datetime.datetime], bool]:
    is_perm = False
    valid_from: Optional[datetime.datetime] = None
    valid_to: Optional[datetime.datetime] = None

    _dt_pat = r"(?:\d{4}[/\-\.]\d{2}[/\-\.]\d{2}[T\s]+\d{2}:?\d{2}(?::\d{2}(?:\.\d+)?)?(?:Z|[+-]\d{2}:?\d{2})?|\d{12}|\d{10})"
    mb = re.search(rf"\bB\)\s*({_dt_pat})", upper_text)
    mc = re.search(rf"\bC\)\s*(PERM|UFN|{_dt_pat})(?:\s*EST)?", upper_text)

    if mb:
        valid_from = _parse_any_notam_dt_utc(mb.group(1), ref_utc)
    if mc:
        if mc.group(1) in ("PERM", "UFN"):
            is_perm = True
            valid_to = ref_utc + datetime.timedelta(days=365)
        else:
            valid_to = _parse_any_notam_dt_utc(mc.group(1), ref_utc)

    return valid_from, valid_to, is_perm


def parse_snowtam_entries(raw_text: str, ref_utc: datetime.datetime) -> List[Dict[str, Any]]:
    """
    Analizza TUTTI gli SNOWTAM attivi (critici e non critici, formato GRF moderno e classico).
    Criteri di criticità (blocco aeroporto -> ROSSO):
      - ICE / WET ICE
      - COMPACTED SNOW
      - STANDING WATER
      - Profondità contaminante > 3 mm (gruppo GRF d1/d2/d3 oppure XXMM)
    Scarta solo i bollettini già scaduti (valid_to <= ref_utc).
    """
    if not raw_text:
        return []

    entries: List[Dict[str, Any]] = []
    norm_upper = re.sub(r"\s+", " ", raw_text.strip().upper())
    blocks = re.split(r"(?=\bSW[A-Z]{2}\d{4}\b|\bSNOWTAM\s+\d{4}\b|\b[A-Z]\d{4}/\d{2}\b)", norm_upper)

    merged_blocks: List[str] = []
    for blk in blocks:
        blk = blk.strip()
        if not blk:
            continue
        if merged_blocks and re.match(r"^SW[A-Z]{2}\d{4}\b", merged_blocks[-1]) and "SNOWTAM" not in merged_blocks[-1] and blk.startswith("SNOWTAM"):
            merged_blocks[-1] = merged_blocks[-1] + " " + blk
        else:
            merged_blocks.append(blk)

    grf_depth_re = re.compile(
        r"\b(?:NR|[0-6])/(?:NR|[0-6])/(?:NR|[0-6])\s+(?:NR|\d{1,3})/(?:NR|\d{1,3})/(?:NR|\d{1,3})\s+(NR|\d{1,3})/(NR|\d{1,3})/(NR|\d{1,3})\b"
    )

    for blk in merged_blocks:
        reasons: List[str] = []
        if re.search(r"\b(WET\s+)?ICE\b", blk):
            reasons.append("ICE rilevato")
        if re.search(r"\bCOMPACTED\s+SNOW\b", blk):
            reasons.append("COMPACTED SNOW rilevato")
        if re.search(r"\bSTANDING\s+WATER\b", blk):
            reasons.append("STANDING WATER rilevato")

        max_grf_mm = 0
        for gm in grf_depth_re.finditer(blk):
            for d_tok in gm.groups():
                if d_tok and d_tok.isdigit():
                    d_val = int(d_tok)
                    if d_val > max_grf_mm:
                        max_grf_mm = d_val
        if max_grf_mm > 3:
            reasons.append(f"Contaminante > 3mm ({max_grf_mm}mm)")

        for dm in re.finditer(r"\b(\d{1,3})\s*MM\b", blk):
            depth_mm = int(dm.group(1))
            if depth_mm > 3:
                reasons.append(f"Contaminante > 3mm ({depth_mm}mm)")

        valid_from, valid_to, _ = _extract_bc_validity(blk, ref_utc)

        if not valid_from:
            dt_cands: List[datetime.datetime] = []
            for mt in re.finditer(r"\b[A-Z]{4}\s+(\d{2})(\d{2})(\d{2})(\d{2})\b", blk):
                mm, dd, hh, mi = int(mt.group(1)), int(mt.group(2)), int(mt.group(3)), int(mt.group(4))
                if 1 <= mm <= 12 and 1 <= dd <= 31 and 0 <= hh <= 23 and 0 <= mi <= 59:
                    cand = _resolve_mmddhhmm_utc(mm, dd, hh, mi, ref_utc)
                    if cand:
                        dt_cands.append(cand)
            if not dt_cands:
                mt = re.search(r"\b(\d{2})(\d{2})(\d{2})(\d{2})\b", blk)
                if mt:
                    mm, dd, hh, mi = int(mt.group(1)), int(mt.group(2)), int(mt.group(3)), int(mt.group(4))
                    if 1 <= mm <= 12 and 1 <= dd <= 31 and 0 <= hh <= 23 and 0 <= mi <= 59:
                        cand = _resolve_mmddhhmm_utc(mm, dd, hh, mi, ref_utc)
                        if cand:
                            dt_cands.append(cand)
            if dt_cands:
                valid_from = max(dt_cands)
                valid_to = valid_from + datetime.timedelta(hours=8)

        if not valid_from:
            valid_from = ref_utc - datetime.timedelta(hours=1)
        if not valid_to:
            valid_to = valid_from + datetime.timedelta(hours=8)

        if valid_to <= ref_utc:
            continue

        dedup_reasons = list(dict.fromkeys(reasons))
        entries.append({
            "is_critical": bool(dedup_reasons),
            "reasons": dedup_reasons,
            "valid_from": valid_from,
            "valid_to": valid_to,
            "valid_str": f"{valid_from.strftime('%d/%m %H:%MZ')} -> {valid_to.strftime('%d/%m %H:%MZ')}",
            "raw": blk[:600],
        })

    return entries


def parse_snowtam_text(raw_text: str, ref_utc: datetime.datetime) -> List[Dict[str, Any]]:
    """Restituisce solo gli SNOWTAM attivi con contaminazione critica."""
    return [e for e in parse_snowtam_entries(raw_text, ref_utc) if e["is_critical"]]


def parse_notam_text(raw_text: str, ref_utc: datetime.datetime) -> Optional[Dict[str, Any]]:
    if not raw_text:
        return None
    clean = re.sub(r"\s+", " ", raw_text.strip())
    if not clean:
        return None
    upper = clean.upper()

    m_id = re.search(r"\b([A-Z]\d{4}/\d{2})\b", upper)
    if m_id:
        notam_id = m_id.group(1)
    else:
        m_sw = re.search(r"\b(SNOWTAM\s+\d{4}|SW[A-Z]{2}\d{4})\b", upper)
        notam_id = m_sw.group(1) if m_sw else "NOTAM"

    valid_from, valid_to, is_perm = _extract_bc_validity(upper, ref_utc)

    me = re.search(r"\bE\)\s*(.+?)(?=\s+[FG]\)|$)", clean, flags=re.IGNORECASE)
    body_e = me.group(1).strip() if me else clean
    md = re.search(r"\bD\)\s*(.+?)(?=\s+E\))", clean, flags=re.IGNORECASE)
    if md and me:
        sched = md.group(1).strip()
        if sched:
            body_e = f"[{sched}] {body_e}"

    if valid_from and valid_to:
        if is_perm:
            valid_str = f"{valid_from.strftime('%d/%m %H:%MZ')} -> PERM"
        else:
            valid_str = f"{valid_from.strftime('%d/%m %H:%MZ')} -> {valid_to.strftime('%d/%m %H:%MZ')}"
    else:
        valid_str = "N.D."

    return {
        "id": notam_id,
        "text": body_e[:500],
        "valid_from": valid_from,
        "valid_to": valid_to,
        "valid_str": valid_str,
        "raw": clean[:600],
    }


def is_snowtam_message(raw_text: str) -> bool:
    u = (raw_text or "").upper()
    if re.search(r"\bSNOWTAM\b|\bSW[A-Z]{2}\d{4}\b", u):
        return True
    if re.search(
        r"\b(?:COMPACTED\s+SNOW|STANDING\s+WATER|WET\s+ICE|SLUSH|RUNWAY\s+CONDITION|RWYCC|RCR)\b",
        u,
    ):
        return True
    if re.search(r"\b[0-6]/[0-6]/[0-6]\s+(?:NR|\d{1,3})/(?:NR|\d{1,3})/(?:NR|\d{1,3})\b", u):
        return True
    if re.search(r"\bRWY\b", u) and re.search(r"\bICE\b", u):
        return True
    return False


def _filter_cancelled_and_replaced_notams(raw_notams: List[str]) -> List[str]:
    """
    Esclude automaticamente:
      - i messaggi di cancellazione pura (NOTAMC)
      - i vecchi NOTAM il cui ID viene cancellato (NOTAMC <ID>) o sostituito (NOTAMR <ID>)
    """
    superseded_ids = set()
    for txt in raw_notams:
        up = txt.upper()
        m_ref = re.search(r"\bNOTAM[RC]\s+([A-Z]\d{4}/\d{2})\b", up)
        if m_ref:
            superseded_ids.add(m_ref.group(1))

    active: List[str] = []
    for txt in raw_notams:
        up = txt.upper()
        if re.search(r"\bNOTAMC\b", up):
            continue
        m_own = re.search(r"\b([A-Z]\d{4}/\d{2})\b", up)
        if m_own and m_own.group(1) in superseded_ids:
            continue
        active.append(txt)
    return _dedupe_preserve_order(active)


# ==============================================================================
# STANDARDIZED ENTRY BUILDER
# ==============================================================================
def make_empty_notam_entry(
    status: str = "UNAVAILABLE",
    source: str = "None",
    note: str = "Verifica manuale / EAD",
    error: Optional[str] = None,
) -> Dict[str, Any]:
    return {
        "raw_notams": [],
        "raw_snowtams": [],
        "status": status,   # "OK" | "OFFLINE" | "UNAVAILABLE"
        "source": source,
        "note": note,
        "error": error,
    }


def _dedupe_preserve_order(items: List[str]) -> List[str]:
    seen = set()
    out: List[str] = []
    for it in items:
        key = re.sub(r"\s+", " ", it.strip().upper())
        if key and key not in seen:
            seen.add(key)
            out.append(it.strip())
    return out


# ==============================================================================
# PROVIDER 1: LITUANIA (EY*) — ans.lt (Cloudflare bypass via Patchright/Playwright + XLSX)
# ==============================================================================
LITHUANIA_BASE_URL = "https://ans.lt/notams"
LITHUANIA_EXPORT_URL = (
    "https://ans.lt/notams/export"
    "?item=Item&format=xlsx&query=&msg_id=&a_icao_code=&series=&datetime="
)

_LT_FEED_LOCK = threading.Lock()
_LT_FEED_CACHE: Optional[Tuple[float, bytes]] = None
_LT_CF_COOKIE_CACHE: Dict[str, Any] = {
    "cookies": None,
    "user_agent": _BROWSER_HEADERS["User-Agent"],
    "updated_at": 0.0,
}
_LT_PROFILE_DIR = os.path.join(tempfile.gettempdir(), "divert_ans_lt_profile")


def _is_valid_xlsx_bytes(data: bytes) -> bool:
    return bool(data) and data[:2] == b"PK" and len(data) > 200


def _lt_fetch_xlsx_with_cached_cookies(timeout: int = 12) -> Optional[bytes]:
    """Fast-path: prova a scaricare l'.xlsx con curl_cffi riusando i cookie Cloudflare in cache."""
    cookies = _LT_CF_COOKIE_CACHE.get("cookies")
    ua = _LT_CF_COOKIE_CACHE.get("user_agent") or _BROWSER_HEADERS["User-Agent"]
    if not cookies or _cffi_requests is None:
        return None

    try:
        sess = _cffi_requests.Session(impersonate="chrome")
        for c in cookies:
            name = c.get("name")
            value = c.get("value")
            domain = c.get("domain") or "ans.lt"
            if name and value:
                sess.cookies.set(name, value, domain=domain)

        r = sess.get(
            LITHUANIA_EXPORT_URL,
            headers={
                "User-Agent": ua,
                "Referer": LITHUANIA_BASE_URL,
                "Accept": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet,*/*",
            },
            timeout=timeout,
        )
        if r.status_code == 200 and _is_valid_xlsx_bytes(r.content):
            return r.content
    except Exception:
        pass
    return None


def _lt_solve_cf_and_download_xlsx(timeout_sec: int = 20) -> bytes:
    """
    Apre ans.lt/notams tramite Patchright (preferito) o Playwright con profilo persistente,
    attende il superamento della challenge Cloudflare e scarica l'.xlsx completo.
    """
    sync_playwright_fn = None
    engine_name = ""
    try:
        from patchright.sync_api import sync_playwright as _pw_sync  # type: ignore
        sync_playwright_fn = _pw_sync
        engine_name = "patchright"
    except Exception:
        try:
            from playwright.sync_api import sync_playwright as _pw_sync  # type: ignore
            sync_playwright_fn = _pw_sync
            engine_name = "playwright"
        except Exception as e:
            raise RuntimeError(
                "Né patchright né playwright installati (pip install patchright openpyxl && patchright install chromium)"
            ) from e

    os.makedirs(_LT_PROFILE_DIR, exist_ok=True)
    # Su Windows/macOS o Linux con X11 usa headless=False (passa Cloudflare molto più spesso)
    use_headless = sys.platform.startswith("linux") and not os.environ.get("DISPLAY")

    with sync_playwright_fn() as p:
        launch_kwargs: Dict[str, Any] = {
            "user_data_dir": _LT_PROFILE_DIR,
            "headless": use_headless,
            "accept_downloads": True,
            "args": ["--disable-blink-features=AutomationControlled",
            "--no-sandbox",
            "--disable-dev-shm-usage",
                    ],
        }
        if engine_name == "patchright":
            launch_kwargs["channel"] = "chrome"

        try:
            context = p.chromium.launch_persistent_context(**launch_kwargs)
        except Exception:
            # Fallback al Chromium bundled se Chrome di sistema non è presente
            launch_kwargs.pop("channel", None)
            context = p.chromium.launch_persistent_context(**launch_kwargs)

        try:
            page = context.pages[0] if context.pages else context.new_page()
            page.goto(LITHUANIA_BASE_URL, wait_until="domcontentloaded", timeout=15000)

            deadline = time.monotonic() + timeout_sec
            cf_passed = False
            while time.monotonic() < deadline:
                try:
                    title = (page.title() or "").lower()
                    body_txt = page.inner_text("body") if page.locator("body").count() else ""
                except Exception:
                    title, body_txt = "", ""

                still_cf = (
                    "just a moment" in title
                    or "attention required" in title
                    or "checking your browser" in body_txt.lower()
                )
                has_notam_dom = (
                    "eyvl" in body_txt.lower()
                    or "eyvi" in body_txt.lower()
                    or "notam" in body_txt.lower()
                    or page.locator("a[href*='/notams/export']").count() > 0
                )
                if not still_cf and has_notam_dom:
                    cf_passed = True
                    break
                page.wait_for_timeout(600)

            if not cf_passed:
                raise RuntimeError("Cloudflare challenge non superata entro il timeout su ans.lt")

            # Salva cookie e User-Agent per i cicli successivi
            try:
                _LT_CF_COOKIE_CACHE["cookies"] = context.cookies()
                _LT_CF_COOKIE_CACHE["user_agent"] = page.evaluate("() => navigator.userAgent")
                _LT_CF_COOKIE_CACHE["updated_at"] = time.monotonic()
            except Exception:
                pass

            # Tentativo 1: richiesta HTTP diretta dentro il contesto autenticato del browser
            resp = context.request.get(
                LITHUANIA_EXPORT_URL,
                headers={"Referer": LITHUANIA_BASE_URL},
                timeout=15000,
            )
            if resp.ok:
                raw_bytes = resp.body()
                if _is_valid_xlsx_bytes(raw_bytes):
                    return raw_bytes

            # Tentativo 2: intercetta il download nativo del browser
            with page.expect_download(timeout=15000) as dl_info:
                page.evaluate(f"() => {{ window.location.href = {json.dumps(LITHUANIA_EXPORT_URL)}; }}")
            download = dl_info.value
            dl_path = download.path()
            if dl_path and os.path.exists(dl_path):
                with open(dl_path, "rb") as fh:
                    raw_bytes = fh.read()
                if _is_valid_xlsx_bytes(raw_bytes):
                    return raw_bytes

            raise RuntimeError("ans.lt/notams/export non ha restituito un file .xlsx valido")
        finally:
            context.close()


def _fetch_lithuania_shared_xlsx() -> bytes:
    global _LT_FEED_CACHE
    now = time.monotonic()
    with _LT_FEED_LOCK:
        if _LT_FEED_CACHE and (now - _LT_FEED_CACHE[0]) < _SHARED_FEED_TTL_SEC:
            return _LT_FEED_CACHE[1]

        xlsx_bytes = _lt_fetch_xlsx_with_cached_cookies()
        if not xlsx_bytes:
            xlsx_bytes = _lt_solve_cf_and_download_xlsx(timeout_sec=20)
            _notam_log("NOTAM", f"ans.lt .xlsx scaricato via browser ({len(xlsx_bytes)} bytes)")
        else:
            _notam_log("NOTAM", f"ans.lt .xlsx scaricato via cookie cache ({len(xlsx_bytes)} bytes)")

        _LT_FEED_CACHE = (time.monotonic(), xlsx_bytes)
        return xlsx_bytes


def _parse_ans_lt_xlsx(xlsx_bytes: bytes, icao: str) -> Tuple[List[str], List[str]]:
    try:
        import openpyxl  # type: ignore
    except Exception as e:
        raise RuntimeError("Modulo 'openpyxl' non installato (pip install openpyxl)") from e

    ref_utc = datetime.datetime.now(datetime.timezone.utc)
    ic_up = icao.upper()
    notams: List[str] = []
    snowtams: List[str] = []

    wb = openpyxl.load_workbook(io.BytesIO(xlsx_bytes), read_only=True, data_only=True)
    try:
        ws = wb.active
        rows_iter = ws.iter_rows(values_only=True)

        headers: List[str] = []
        for row in rows_iter:
            if row and any(c is not None and str(c).strip() != "" for c in row):
                headers = [
                    re.sub(r"\s+", " ", str(c or "").strip()).lower()
                    for c in row
                ]
                break

        if not headers:
            return [], []

        for row in rows_iter:
            if not row or not any(c is not None and str(c).strip() != "" for c in row):
                continue

            row_map: Dict[str, Any] = {}
            all_cells: List[str] = []
            for idx, val in enumerate(row):
                if val is None:
                    continue
                s_val = str(val).strip()
                if not s_val:
                    continue
                all_cells.append(s_val)
                if idx < len(headers) and headers[idx]:
                    row_map[headers[idx]] = val

            # Cerca se una cella contiene già il messaggio NOTAM/SNOWTAM completo
            raw_full = None
            for cell_txt in all_cells:
                up = cell_txt.upper()
                if (
                    re.search(r"\bA\)\s*[A-Z]{4}\b", up) and re.search(r"\bE\)\s*", up)
                ) or re.search(r"\b(?:SNOWTAM\s+\d{4}|SW[A-Z]{2}\d{4})\b", up):
                    raw_full = re.sub(r"\s+", " ", cell_txt)
                    break

            if not raw_full:
                # Ricostruzione da colonne separate dell'export ans.lt
                item_txt = _ci_get(
                    row_map, "item", "text", "message", "notam", "description",
                    "item e", "item_e", "e)", "e", "content", "body",
                )
                msg_id = _ci_get(
                    row_map, "id", "msg_id", "msg id", "notam id", "notam", "number",
                )
                series = _ci_get(row_map, "series", "ser")
                loc = _ci_get(
                    row_map, "icao", "a_icao_code", "icao code", "location",
                    "aerodrome", "item a", "a)", "a", "fir",
                )
                b_raw = _ci_get(row_map, "valid from", "from", "start", "item b", "b)", "b", "datetime")
                c_raw = _ci_get(row_map, "valid to", "to", "end", "until", "item c", "c)", "c")
                d_raw = _ci_get(row_map, "schedule", "item d", "d)", "d")

                if not item_txt:
                    # Fallback: prendi la cella testuale più lunga della riga
                    item_txt = max(all_cells, key=len, default="")

                if not item_txt:
                    continue

                nid_str = str(msg_id).strip().upper() if msg_id else "NOTAM"
                if series and nid_str.isdigit():
                    nid_str = f"{str(series).strip().upper()}{nid_str.zfill(4)}"

                b_str = _format_dt_to_icao_bc(b_raw, ref_utc, allow_perm=False)
                c_str = _format_dt_to_icao_bc(c_raw, ref_utc, allow_perm=True)

                parts = [nid_str]
                if loc:
                    parts.append(f"A) {str(loc).strip().upper()}")
                if b_str:
                    parts.append(f"B) {b_str}")
                if c_str:
                    parts.append(f"C) {c_str}")
                if d_raw:
                    parts.append(f"D) {re.sub(r'\s+', ' ', str(d_raw).strip())}")
                parts.append(f"E) {re.sub(r'\s+', ' ', str(item_txt).strip())}")
                raw_full = " ".join(parts)

            up_full = raw_full.upper()
            belongs = False
            m_a = re.search(r"\bA\)\s*([A-Z0-9\s]{4,24}?)(?:\s+[BCDE]\)|\s*$)", up_full)
            if m_a and re.search(rf"\b{ic_up}\b", m_a.group(1)):
                belongs = True
            elif re.search(rf"\b(?:SNOWTAM\s+\d{{4}}|SW[A-Z]{{2}}\d{{4}})\s+{ic_up}\b", up_full):
                belongs = True
            elif re.search(rf"\b{ic_up}\b", str(_ci_get(row_map, "icao", "a_icao_code", "icao code", "location", "aerodrome", "a)") or "").upper()):
                belongs = True

            if belongs:
                if is_snowtam_message(raw_full):
                    snowtams.append(raw_full)
                else:
                    notams.append(raw_full)
    finally:
        wb.close()

    return _filter_cancelled_and_replaced_notams(notams), _dedupe_preserve_order(snowtams)


def _fetch_lithuania_notams(icao: str) -> Dict[str, Any]:
    ic_up = icao.upper()
    xlsx_bytes = _fetch_lithuania_shared_xlsx()
    notams, snowtams = _parse_ans_lt_xlsx(xlsx_bytes, ic_up)

    note = f"{len(snowtams)} SNOWTAM / {len(notams)} NOTAM (ans.lt)" if snowtams else f"Nessun SNOWTAM ({len(notams)} NOTAM, ans.lt)"
    _notam_log("NOTAM", f"{ic_up} [ans.lt]: notam={len(notams)}, snowtam={len(snowtams)}")
    return {
        "raw_notams": notams,
        "raw_snowtams": snowtams,
        "status": "OK",
        "source": "ans.lt",
        "note": note,
        "error": None,
    }

# ==============================================================================
# PROVIDER 2: ESTONIA (EE*) — JSON DIRETTO aim.eans.ee
# URL: https://aim.eans.ee/web/notampib/area24.json
# ==============================================================================
ESTONIA_AREA24_URL = "https://aim.eans.ee/web/notampib/area24.json"


def _ci_get(d: Dict[str, Any], *keys: str) -> Any:
    lower_map = {str(k).lower(): v for k, v in d.items()}
    for k in keys:
        kl = k.lower()
        if kl in lower_map and lower_map[kl] not in (None, ""):
            return lower_map[kl]
    return None


_EE_SCHEMA_LOGGED = False


def _format_json_notam_id(nid: Any, item: Dict[str, Any], is_snow_flag: bool) -> str:
    """
    Formatta in modo pulito l'ID NOTAM anche quando nel JSON è un dizionario annidato
    (es. {'series': 'A', 'number': 3456, 'year': 2026} -> 'A3456/26').
    """
    if isinstance(nid, dict):
        ser = str(_ci_get(nid, "series", "ser", "letter") or "").strip().upper()
        num = _ci_get(nid, "number", "num", "no", "id", "code")
        yr = _ci_get(nid, "year", "yr")
        if ser and num is not None:
            num_s = str(num).strip()
            if num_s.isdigit():
                num_s = num_s.zfill(4)
            yr_s = f"/{str(yr).strip()[-2:]}" if yr is not None and str(yr).strip() else ""
            return f"{ser}{num_s}{yr_s}"
        # Fallback se il dict ha un campo testo/id interno
        inner = _ci_get(nid, "text", "value", "full", "notamId", "code")
        if inner is not None:
            return str(inner).strip().upper()

    if nid is not None and not isinstance(nid, (dict, list)):
        nid_s = str(nid).strip().upper()
        series = _ci_get(item, "series")
        year = _ci_get(item, "year")
        if series and not isinstance(series, (dict, list)) and nid_s.isdigit():
            yr_s = f"/{str(year).strip()[-2:]}" if year is not None and str(year).strip() else ""
            return f"{str(series).strip().upper()}{nid_s.zfill(4)}{yr_s}"
        if nid_s:
            return nid_s

    # Ultimo tentativo: series + number + year a livello root dell'oggetto
    ser = _ci_get(item, "series")
    num = _ci_get(item, "number", "no", "num")
    yr = _ci_get(item, "year", "yr")
    if ser and num is not None and not isinstance(ser, (dict, list)):
        num_s = str(num).strip()
        if num_s.isdigit():
            num_s = num_s.zfill(4)
        yr_s = f"/{str(yr).strip()[-2:]}" if yr is not None and str(yr).strip() else ""
        return f"{str(ser).strip().upper()}{num_s}{yr_s}"

    return "SNOWTAM" if is_snow_flag else "NOTAM"


def _format_dt_to_icao_bc(val: Any, ref_utc: datetime.datetime, allow_perm: bool = False) -> Optional[str]:
    """Converte qualunque valore data/validità (stringa ISO, YYMMDDHHMM, epoch, dict) in formato canonico YYMMDDHHMM o PERM."""
    if val is None or val == "":
        return None
    if isinstance(val, str):
        u = val.strip().upper()
        if allow_perm and u in ("PERM", "UFN", "PERMANENT"):
            return "PERM"
    if isinstance(val, dict):
        if allow_perm and (_ci_get(val, "perm", "isPerm", "permanent") is True):
            return "PERM"
    dt = _parse_any_notam_dt_utc(val, ref_utc)
    if dt is not None:
        return dt.strftime("%y%m%d%H%M")
    return None


def _extract_json_validity_bcd(item: Dict[str, Any], ref_utc: datetime.datetime) -> Tuple[Optional[str], Optional[str], Optional[str]]:
    """
    Estrae validità B), C) ed eventuale D) (schedule) sia da chiavi piatte sia da sotto-oggetti
    (es. validity / valid / period / time / effective / dates / header / qline).
    """
    start_keys = (
        "itemB", "item_b", "b", "validFrom", "valid_from", "startDate", "startTime",
        "startValidity", "start_validity", "validityStart", "validity_start",
        "beginTime", "beginDate", "begin", "beg", "start", "from", "fromTime",
        "effectiveStart", "effectiveFrom", "effective", "dateFrom", "timeFrom", "wef",
    )
    end_keys = (
        "itemC", "item_c", "c", "validTo", "valid_to", "endDate", "endTime",
        "endValidity", "end_validity", "validityEnd", "validity_end",
        "end", "to", "toTime", "until", "expires", "expiry", "expire",
        "effectiveEnd", "effectiveTo", "dateTo", "timeTo", "til",
    )
    sched_keys = ("itemD", "item_d", "d", "schedule", "timeSchedule", "sched")

    raw_b = _ci_get(item, *start_keys)
    raw_c = _ci_get(item, *end_keys)
    raw_d = _ci_get(item, *sched_keys)
    is_perm_flag = _ci_get(item, "perm", "isPerm", "permanent", "isPermanent") is True

    # Cerca anche in eventuali contenitori annidati (es. item["validity"], item["time"], item["period"], ...)
    nested_containers = (
        "validity", "valid", "period", "time", "times", "dates", "duration",
        "effective", "validityPeriod", "validPeriod", "scheduleInfo", "header",
    )
    for cname in nested_containers:
        sub = _ci_get(item, cname)
        if isinstance(sub, dict):
            if raw_b is None:
                raw_b = _ci_get(sub, *start_keys)
            if raw_c is None:
                raw_c = _ci_get(sub, *end_keys)
            if raw_d is None:
                raw_d = _ci_get(sub, *sched_keys)
            if not is_perm_flag and _ci_get(sub, "perm", "isPerm", "permanent", "isPermanent") is True:
                is_perm_flag = True

    b_str = _format_dt_to_icao_bc(raw_b, ref_utc, allow_perm=False)
    c_str = "PERM" if is_perm_flag else _format_dt_to_icao_bc(raw_c, ref_utc, allow_perm=True)
    d_str = None
    if raw_d is not None and not isinstance(raw_d, (dict, list)):
        ds = re.sub(r"\s+", " ", str(raw_d).strip())
        if ds:
            d_str = ds
    return b_str, c_str, d_str


def _reconstruct_eans_snowtam_to_raw(item: Dict[str, Any], fallback_icao: str = "") -> Tuple[Optional[str], List[str]]:
    """
    Converte un record di `dynamicData.snowtams` di aim.eans.ee (area24.json),
    es. {"id": "...", "number": 185, "aerodrome": "EEKA", "runway": [{"time": "...", "designator": "14", "thirds": [...]}]},
    in una stringa SNOWTAM GRF ICAO canonica compatibile con `parse_snowtam_entries`.
    """
    ref_utc = datetime.datetime.now(datetime.timezone.utc)

    icaos_found: List[str] = []
    loc_val = _ci_get(
        item,
        "aerodrome", "itemA", "item_a", "a", "icao", "icaoId", "icao_id",
        "location", "locations", "ad", "station",
    )
    if isinstance(loc_val, list):
        for x in loc_val:
            for code in re.findall(r"\b[A-Z]{4}\b", str(x).upper()):
                if code not in icaos_found:
                    icaos_found.append(code)
    elif loc_val is not None:
        for code in re.findall(r"\b[A-Z]{4}\b", str(loc_val).upper()):
            if code not in icaos_found:
                icaos_found.append(code)

    if fallback_icao and fallback_icao.upper() not in icaos_found:
        icaos_found.append(fallback_icao.upper())

    raw_candidate = _ci_get(
        item,
        "raw", "rawText", "raw_text", "icaoMessage", "icao_message",
        "fullText", "full_text", "message", "snowtamText", "content",
    )
    if isinstance(raw_candidate, str) and raw_candidate.strip():
        raw_str = re.sub(r"\s+", " ", raw_candidate.strip())
        for m in re.finditer(r"\b(?:A\)|SNOWTAM\s+\d{4}|SW[A-Z]{2}\d{4})\s+([A-Z]{4})\b", raw_str.upper()):
            if m.group(1) not in icaos_found:
                icaos_found.append(m.group(1))
        return raw_str, icaos_found

    ad_code = icaos_found[0] if icaos_found else ""

    num_val = _ci_get(item, "number", "snowtamNumber", "notamNumber", "no", "num")
    if num_val is not None and not isinstance(num_val, (dict, list)):
        num_s = str(num_val).strip().upper()
        if re.match(r"^(?:SNOWTAM\s+\d+|SW[A-Z]{2}\d+)", num_s):
            header = num_s
        elif num_s.isdigit():
            header = f"SNOWTAM {num_s.zfill(4)}"
        else:
            header = f"SNOWTAM {num_s}" if num_s else "SNOWTAM 0000"
    else:
        header = "SNOWTAM 0000"

    runways_val = _ci_get(item, "runway", "runways", "rwy", "rwys")
    if isinstance(runways_val, dict):
        runway_list = [runways_val]
    elif isinstance(runways_val, list):
        runway_list = [r for r in runways_val if isinstance(r, dict)]
    else:
        runway_list = []

    if not runway_list and not _ci_get(item, "text", "plainLanguage", "remarks", "comment", "comments"):
        return None, icaos_found

    parts: List[str] = [header]
    root_time_val = _ci_get(item, "time", "observationTime", "dateTime", "timestamp", "issued", "createdAt")

    for rwy in runway_list:
        t_val = _ci_get(rwy, "time", "observationTime", "dateTime", "timestamp", "issued", "validFrom") or root_time_val
        dt = _parse_any_notam_dt_utc(t_val, ref_utc)
        mmddhhmm = dt.strftime("%m%d%H%M") if dt else ref_utc.strftime("%m%d%H%M")

        rwy_parts: List[str] = []
        if ad_code:
            rwy_parts.append(ad_code)
        rwy_parts.append(mmddhhmm)

        desig = _ci_get(rwy, "designator", "runway", "rwy", "name", "id")
        if desig is not None and str(desig).strip():
            rwy_parts.append(str(desig).strip().upper())

        thirds_raw = _ci_get(rwy, "thirds", "sections", "parts", "conditions")
        if isinstance(thirds_raw, list) and thirds_raw:
            thirds_norm = [th if isinstance(th, dict) else {} for th in thirds_raw[:3]]
            while len(thirds_norm) < 3:
                thirds_norm.append({})

            codes: List[str] = []
            covs: List[str] = []
            deps: List[str] = []
            conds: List[str] = []

            for th in thirds_norm:
                c_v = _ci_get(th, "code", "rwycc", "conditionCode")
                c_s = str(c_v).strip().upper() if c_v is not None and str(c_v).strip() != "" else "NR"
                codes.append(c_s)

                cov_v = _ci_get(th, "coverage", "cov", "percent")
                if cov_v is not None and str(cov_v).strip() != "":
                    cov_s = str(cov_v).strip().upper().rstrip("%").strip() or "NR"
                else:
                    cov_s = "NR"
                covs.append(cov_s)

                dep_v = _ci_get(th, "depth", "dep", "thickness")
                if dep_v is not None and str(dep_v).strip() != "":
                    dep_s = re.sub(r"\s*MM$", "", str(dep_v).strip().upper()).strip()
                    if re.match(r"^\d+\.\d+$", dep_s):
                        dep_s = str(int(round(float(dep_s))))
                    if not dep_s:
                        dep_s = "NR"
                else:
                    dep_s = "NR"
                deps.append(dep_s)

                cond_v = _ci_get(th, "condition", "contaminant", "description", "desc", "state")
                if cond_v is not None and str(cond_v).strip() != "":
                    cond_s = re.sub(r"\s+", " ", str(cond_v).strip().upper().replace("_", " "))
                else:
                    cond_s = "NR"
                conds.append(cond_s)

            rwy_parts.extend([
                "/".join(codes),
                "/".join(covs),
                "/".join(deps),
                "/".join(conds),
            ])

        if _ci_get(rwy, "driftingSnow", "drifting_snow") is True:
            rwy_parts.append("DRIFTING SNOW")
        if _ci_get(rwy, "looseSand", "loose_sand") is True:
            rwy_parts.append("LOOSE SAND")
        if _ci_get(rwy, "chemicalTreatment", "chemical_treatment") is True:
            rwy_parts.append("CHEMICALLY TREATED")
        if _ci_get(rwy, "adjacentSnowbanks", "adjacent_snowbanks") is True:
            rwy_parts.append("ADJACENT SNOWBANKS")

        cw = _ci_get(rwy, "clearedWidth", "cleared_width")
        if cw is not None and str(cw).strip():
            rwy_parts.append(f"CLEARED WIDTH {str(cw).strip().upper()}")
        cl = _ci_get(rwy, "clearedLength", "cleared_length")
        if cl is not None and str(cl).strip():
            rwy_parts.append(f"CLEARED LENGTH {str(cl).strip().upper()}")

        rw_rem = _ci_get(rwy, "remarks", "remark", "comment", "comments", "text", "plainLanguage")
        if isinstance(rw_rem, str) and rw_rem.strip():
            rwy_parts.append(re.sub(r"\s+", " ", rw_rem.strip().upper()))

        parts.append(" ".join(rwy_parts))

    for extra_k in ("taxiway", "apron", "situationalAwareness", "remarks", "remark", "comment", "comments", "text", "plainLanguage"):
        extra_v = _ci_get(item, extra_k)
        if isinstance(extra_v, str) and extra_v.strip():
            parts.append(re.sub(r"\s+", " ", extra_v.strip().upper()))

    return " ".join(parts), icaos_found


def _reconstruct_item_to_raw(item: Dict[str, Any], fallback_icao: str = "") -> Tuple[Optional[str], List[str], bool]:
    global _EE_SCHEMA_LOGGED
    ref_utc = datetime.datetime.now(datetime.timezone.utc)

    # Supporto nativo per oggetti SNOWTAM EANS con chiave `runway` / `runways`
    if _ci_get(item, "runway", "runways") is not None:
        raw_sw, icaos_sw = _reconstruct_eans_snowtam_to_raw(item, fallback_icao=fallback_icao)
        return raw_sw, icaos_sw, True

    icaos_found: List[str] = []
    loc_val = _ci_get(
        item,
        "itemA", "item_a", "a", "icao", "icaoId", "icao_id", "location",
        "aerodrome", "ad", "station", "affectedFir", "locations",
    )
    if isinstance(loc_val, list):
        for x in loc_val:
            for code in re.findall(r"\b[A-Z]{4}\b", str(x).upper()):
                if code not in icaos_found:
                    icaos_found.append(code)
    elif loc_val is not None:
        for code in re.findall(r"\b[A-Z]{4}\b", str(loc_val).upper()):
            if code not in icaos_found:
                icaos_found.append(code)

    if fallback_icao and fallback_icao not in icaos_found:
        icaos_found.append(fallback_icao)

    type_val = str(_ci_get(item, "type", "messageType", "msgType", "kind", "series", "category") or "").upper()
    is_snow_flag = bool(_ci_get(item, "snowtam", "isSnowtam", "is_snowtam")) or ("SNOWTAM" in type_val)

    raw_candidate = _ci_get(
        item,
        "raw", "rawText", "raw_text", "icaoMessage", "icao_message",
        "fullText", "full_text", "message", "notam", "snowtamText",
        "traditionalMessage", "originalMessage", "content",
    )
    if isinstance(raw_candidate, str) and raw_candidate.strip():
        raw_str = re.sub(r"\s+", " ", raw_candidate.strip())
    else:
        nid = _ci_get(item, "notamId", "notam_id", "notamNumber", "id", "number", "code")
        nid_s = _format_json_notam_id(nid, item, is_snow_flag)

        item_b, item_c, item_d = _extract_json_validity_bcd(item, ref_utc)
        item_e = _ci_get(item, "itemE", "item_e", "e", "text", "body", "description", "plainText")
        if isinstance(item_e, dict):
            item_e = _ci_get(item_e, "text", "value", "en", "body", "raw")

        if not item_e and not is_snow_flag:
            return None, icaos_found, is_snow_flag

        if not is_snow_flag and (not item_b or not item_c) and not _EE_SCHEMA_LOGGED:
            _EE_SCHEMA_LOGGED = True
            _notam_log("NOTAM_DEBUG", f"aim.eans.ee chiavi record senza B/C: {list(item.keys())[:20]}")

        parts = [nid_s]
        if icaos_found:
            parts.append(f"A) {' '.join(icaos_found)}")
        if item_b:
            parts.append(f"B) {item_b}")
        if item_c:
            parts.append(f"C) {item_c}")
        if item_d:
            parts.append(f"D) {item_d}")
        if item_e:
            clean_e = re.sub(r"\s+", " ", str(item_e).strip())
            parts.append(f"E) {clean_e}")
        raw_str = " ".join(parts)

    up_raw = raw_str.upper()
    m_a = re.search(r"\bA\)\s*([A-Z0-9\s]{4,24}?)(?:\s+[BCDE]\)|\s*$)", up_raw)
    if m_a:
        for code in re.findall(r"\b[A-Z]{4}\b", m_a.group(1)):
            if code not in icaos_found:
                icaos_found.append(code)
    m_sw = re.search(r"\bSNOWTAM\s+\d{4}\s+([A-Z]{4})\b", up_raw)
    if m_sw and m_sw.group(1) not in icaos_found:
        icaos_found.append(m_sw.group(1))
    m_sw2 = re.search(r"\bSW[A-Z]{2}\d{4}\s+([A-Z]{4})\b", up_raw)
    if m_sw2 and m_sw2.group(1) not in icaos_found:
        icaos_found.append(m_sw2.group(1))

    if not is_snow_flag and is_snowtam_message(raw_str):
        is_snow_flag = True

    return raw_str, icaos_found, is_snow_flag


def _walk_estonia_json(node: Any, out_list: List[Tuple[str, List[str], bool]], ctx_icao: str = "", ctx_snow: bool = False) -> None:
    if isinstance(node, list):
        for el in node:
            if isinstance(el, str) and el.strip():
                txt = re.sub(r"\s+", " ", el.strip())
                up = txt.upper()
                icaos = []
                if ctx_icao:
                    icaos.append(ctx_icao)
                for m in re.finditer(r"\b(?:A\)|SNOWTAM\s+\d{4}|SW[A-Z]{2}\d{4})\s+([A-Z]{4})\b", up):
                    if m.group(1) not in icaos:
                        icaos.append(m.group(1))
                out_list.append((txt, icaos, ctx_snow or is_snowtam_message(txt)))
            else:
                _walk_estonia_json(el, out_list, ctx_icao=ctx_icao, ctx_snow=ctx_snow)
        return

    if isinstance(node, dict):
        if node.get("type") == "Feature" and isinstance(node.get("properties"), dict):
            _walk_estonia_json(node["properties"], out_list, ctx_icao=ctx_icao, ctx_snow=ctx_snow)
            return

        record_keys = {str(k).lower() for k in node.keys()}
        notam_signals = {
            "raw", "rawtext", "icaomessage", "message", "text", "iteme", "item_e", "e",
            "notamid", "notamnumber", "body", "description", "snowtamtext",
            "runway", "runways",
        }
        has_nested_collections = any(
            isinstance(v, (list, dict)) and str(k).lower() in (
                "notams", "snowtams", "items", "data", "features", "aerodromes",
                "airports", "pib", "bulletins", "enroute", "warnings", "messages", "list",
            )
            for k, v in node.items()
        )

        if (record_keys & notam_signals) and not has_nested_collections:
            raw_s, icaos, is_snow = _reconstruct_item_to_raw(node, fallback_icao=ctx_icao)
            if raw_s:
                out_list.append((raw_s, icaos, is_snow or ctx_snow))
            return

        for k, v in node.items():
            ks = str(k).strip()
            k_up = ks.upper()
            next_icao = k_up if re.match(r"^[A-Z]{4}$", k_up) and k_up.startswith("EE") else ctx_icao
            next_snow = ctx_snow or ("SNOWTAM" in k_up)
            if isinstance(v, (dict, list)):
                _walk_estonia_json(v, out_list, ctx_icao=next_icao, ctx_snow=next_snow)


def _fetch_estonia_notams(icao: str) -> Dict[str, Any]:
    ic_up = icao.upper()
    raw_json_text = _fetch_shared_feed(
        ESTONIA_AREA24_URL,
        headers_dict={"Accept": "application/json"},
        timeout=12,
    )
    payload = json.loads(raw_json_text)

    extracted: List[Tuple[str, List[str], bool]] = []
    if isinstance(payload, dict) and isinstance(payload.get("dynamicData"), dict):
        dyn = payload["dynamicData"]
        for sw_item in (dyn.get("snowtams") or []):
            if isinstance(sw_item, str) and sw_item.strip():
                txt = re.sub(r"\s+", " ", sw_item.strip())
                icaos = list(dict.fromkeys(re.findall(r"\b(?:A\)|SNOWTAM\s+\d{4}|SW[A-Z]{2}\d{4})\s+([A-Z]{4})\b", txt.upper())))
                extracted.append((txt, icaos, True))
            elif isinstance(sw_item, dict):
                raw_sw, icaos_sw = _reconstruct_eans_snowtam_to_raw(sw_item)
                if raw_sw:
                    extracted.append((raw_sw, icaos_sw, True))
        for n_item in (dyn.get("notams") or []):
            if isinstance(n_item, str) and n_item.strip():
                txt = re.sub(r"\s+", " ", n_item.strip())
                icaos = list(dict.fromkeys(re.findall(r"\bA\)\s*([A-Z]{4})\b", txt.upper())))
                extracted.append((txt, icaos, is_snowtam_message(txt)))
            elif isinstance(n_item, dict):
                raw_n, icaos_n, is_snow = _reconstruct_item_to_raw(n_item)
                if raw_n:
                    extracted.append((raw_n, icaos_n, is_snow))
    else:
        _walk_estonia_json(payload, extracted)

    notams: List[str] = []
    snowtams: List[str] = []
    for raw_txt, icaos_list, is_snow in extracted:
        if ic_up in icaos_list:
            if is_snow:
                snowtams.append(raw_txt)
            else:
                notams.append(raw_txt)

    notams = _filter_cancelled_and_replaced_notams(notams)
    snowtams = _dedupe_preserve_order(snowtams)

    note = f"{len(snowtams)} SNOWTAM / {len(notams)} NOTAM (eans.ee)" if snowtams else f"Nessun SNOWTAM ({len(notams)} NOTAM, eans.ee)"
    _notam_log("NOTAM", f"{ic_up} [aim.eans.ee]: notam={len(notams)}, snowtam={len(snowtams)}")
    return {
        "raw_notams": notams,
        "raw_snowtams": snowtams,
        "status": "OK",
        "source": "aim.eans.ee",
        "note": note,
        "error": None,
    }


# ==============================================================================
# PROVIDER 3: LETTONIA (EV*) — SCRAPER HTML/TESTO ais.lgs.lv
# URL: https://ais.lgs.lv/notam/displayfile/All%20valid?refresh=1
# ==============================================================================
LATVIA_ALL_VALID_URL = "https://ais.lgs.lv/notam/displayfile/All%20valid?refresh=1"


def _extract_latvia_messages(raw_page: str, icao: str) -> Tuple[List[str], List[str]]:
    text = _html_to_clean_text(raw_page)
    if not text:
        return [], []

    ic_up = icao.upper()
    notams: List[str] = []
    snowtams: List[str] = []

    text = re.sub(r"(?m)^\s*[\*\-•]\s*", "", text)
    blocks = re.split(r"(?m)(?=^(?:SNOWTAM\s+\d{4}\b|SW[A-Z]{2}\d{4}\b|[A-Z]\d{4}/\d{2}\b))", text)

    for blk in blocks:
        flat = re.sub(r"\s+", " ", blk.strip())
        if not flat:
            continue
        up = flat.upper()

        if up.startswith("SNOWTAM ") or re.match(r"^SW[A-Z]{2}\d{4}\b", up):
            m_sw = re.match(r"^(?:SW[A-Z]{2}\d{4}\s+|SNOWTAM\s+\d{4}\.?\s+)([A-Z]{4})\b", up)
            if (m_sw and m_sw.group(1) == ic_up) or re.search(rf"\b{ic_up}\s+\d{{8}}\b", up):
                snowtams.append(flat)
            continue

        m_n = re.match(r"^([A-Z]\d{4}/\d{2})\.?\s+(.*)$", up)
        if not m_n:
            continue

        rest = m_n.group(2)
        m_loc_direct = re.match(r"^(?:NOTAM[NRC]\s+)?([A-Z]{4})\b", rest)
        m_loc_a = re.search(r"\bA\)\s*([A-Z0-9\s]{4,24}?)\s+B\)", up)

        belongs = False
        if m_loc_direct and m_loc_direct.group(1) == ic_up:
            belongs = True
        elif m_loc_a and re.search(rf"\b{ic_up}\b", m_loc_a.group(1)):
            belongs = True

        if belongs:
            if is_snowtam_message(flat):
                snowtams.append(flat)
            else:
                notams.append(flat)

    return _filter_cancelled_and_replaced_notams(notams), _dedupe_preserve_order(snowtams)


def _fetch_latvia_notams(icao: str) -> Dict[str, Any]:
    ic_up = icao.upper()
    raw_page = _fetch_shared_feed(LATVIA_ALL_VALID_URL, timeout=14)
    notams, snowtams = _extract_latvia_messages(raw_page, ic_up)

    note = f"{len(snowtams)} SNOWTAM / {len(notams)} NOTAM (ais.lgs.lv)" if snowtams else f"Nessun SNOWTAM ({len(notams)} NOTAM, ais.lgs.lv)"
    _notam_log("NOTAM", f"{ic_up} [ais.lgs.lv]: notam={len(notams)}, snowtam={len(snowtams)}")
    return {
        "raw_notams": notams,
        "raw_snowtams": snowtams,
        "status": "OK",
        "source": "ais.lgs.lv",
        "note": note,
        "error": None,
    }


# ==============================================================================
# PROVIDER 4: POLONIA (EP*) — API FAA notams.aim.faa.gov (CON SESSION WARMUP & STEALTH)
# ==============================================================================
FAA_NOTAM_WARMUP_URL = "https://notams.aim.faa.gov/notamSearch/nsapp.html"
FAA_NOTAM_SEARCH_URL = "https://notams.aim.faa.gov/notamSearch/search"


def _fetch_poland_faa_notams(icao: str) -> Dict[str, Any]:
    ic_up = icao.upper()
    headers = {
        "Content-Type": "application/x-www-form-urlencoded; charset=UTF-8",
        "Accept": "application/json, text/plain, */*",
        "X-Requested-With": "XMLHttpRequest",
        "Origin": "https://notams.aim.faa.gov",
        "Referer": FAA_NOTAM_WARMUP_URL,
        "Sec-Fetch-Dest": "empty",
        "Sec-Fetch-Mode": "cors",
        "Sec-Fetch-Site": "same-origin",
    }

    notams: List[str] = []
    snowtams: List[str] = []
    offset = 0
    max_pages = 2

    for _ in range(max_pages):
        form_body = urlencode({
            "searchType": "0",
            "designatorsForLocation": ic_up,
            "offset": str(offset),
            "notamsOnly": "false",
        })
        raw_resp = http_fetch_text(
            FAA_NOTAM_SEARCH_URL,
            method="POST",
            post_data=form_body,
            headers_dict=headers,
            warmup_url=FAA_NOTAM_WARMUP_URL,
            browser_stealth=True,
            timeout=14,
        )
        data = json.loads(raw_resp)
        items = data.get("notamList") if isinstance(data, dict) else []
        if not isinstance(items, list):
            items = []

        for item in items:
            if not isinstance(item, dict):
                continue
            if item.get("cancelledOrExpired") is True:
                continue
            st = str(item.get("status") or "").strip().lower()
            if st in ("cancelled", "expired"):
                continue

            msg = str(
                item.get("icaoMessage")
                or item.get("traditionalMessage")
                or item.get("traditionalMessageFrom4thWord")
                or ""
            ).strip()
            if not msg:
                continue
            msg_flat = re.sub(r"\s+", " ", msg)
            is_snow = bool(item.get("snowtam")) or is_snowtam_message(msg_flat)
            if is_snow:
                snowtams.append(msg_flat)
            else:
                notams.append(msg_flat)

        total_cnt = int(data.get("totalNotamCount") or 0) if isinstance(data, dict) else 0
        offset += len(items)
        if not items or offset >= total_cnt:
            break

    notams = _filter_cancelled_and_replaced_notams(notams)
    snowtams = _dedupe_preserve_order(snowtams)

    note = f"{len(snowtams)} SNOWTAM / {len(notams)} NOTAM (FAA)" if snowtams else f"Nessun SNOWTAM ({len(notams)} NOTAM, FAA)"
    _notam_log("NOTAM", f"{ic_up} [notams.aim.faa.gov]: notam={len(notams)}, snowtam={len(snowtams)}")
    return {
        "raw_notams": notams,
        "raw_snowtams": snowtams,
        "status": "OK",
        "source": "notams.aim.faa.gov",
        "note": note,
        "error": None,
    }


# ==============================================================================
# PLUGGABLE REGIONAL PROVIDER REGISTRY
# ==============================================================================
def _default_unavailable_provider(icao: str) -> Dict[str, Any]:
    return make_empty_notam_entry(
        status="UNAVAILABLE",
        source="Manual",
        note="Verifica manuale / EAD",
    )


ICAO_PROVIDERS: Dict[str, Callable[[str], Dict[str, Any]]] = {}

PREFIX_PROVIDERS: Dict[str, Callable[[str], Dict[str, Any]]] = {
    "EY": _fetch_lithuania_notams,    # Lituania -> ans.lt (.xlsx via Patchright/Playwright + cookie cache)
    "EE": _fetch_estonia_notams,      # Estonia  -> aim.eans.ee area24.json
    "EV": _fetch_latvia_notams,       # Lettonia -> ais.lgs.lv All valid
    "EP": _fetch_poland_faa_notams,   # Polonia  -> notams.aim.faa.gov (session warmup + stealth)
}


def resolve_provider_for_icao(icao: str) -> Callable[[str], Dict[str, Any]]:
    ic = (icao or "").strip().upper()
    if ic in ICAO_PROVIDERS:
        return ICAO_PROVIDERS[ic]
    if len(ic) >= 2 and ic[:2] in PREFIX_PROVIDERS:
        return PREFIX_PROVIDERS[ic[:2]]
    return _default_unavailable_provider


# ==============================================================================
# PUBLIC INTERFACE USED BY app.py
# ==============================================================================
def fetch_live_notams_and_snowtams(icaos: List[str]) -> Dict[str, Dict[str, Any]]:
    results: Dict[str, Dict[str, Any]] = {
        ic: make_empty_notam_entry() for ic in icaos
    }
    if not icaos:
        return results

    def _run_one(ic: str) -> None:
        provider = resolve_provider_for_icao(ic)
        try:
            res = provider(ic)
            if isinstance(res, dict):
                results[ic] = {
                    "raw_notams": list(res.get("raw_notams") or []),
                    "raw_snowtams": list(res.get("raw_snowtams") or []),
                    "status": str(res.get("status") or "UNAVAILABLE"),
                    "source": str(res.get("source") or "None"),
                    "note": str(res.get("note") or "N.D."),
                    "error": res.get("error"),
                }
        except Exception as e:
            _notam_log("NOTAM_ERR", f"{ic}: errore provider ({type(e).__name__}: {e})")
            results[ic] = make_empty_notam_entry(
                status="OFFLINE",
                source="Error",
                note="Feed NOTAM non disp.",
                error=str(e),
            )

    max_w = max(1, min(6, len(icaos)))
    with ThreadPoolExecutor(max_workers=max_w) as pool:
        futs = [pool.submit(_run_one, ic) for ic in icaos]
        try:
            for fut in as_completed(futs, timeout=35):
                try:
                    fut.result()
                except Exception:
                    pass
        except Exception as e:
            _notam_log("NOTAM_ERR", f"Timeout globale download NOTAM: {e}")

    return results


def merge_notam_cache_entry(
    prev_entry: Optional[Dict[str, Any]],
    new_entry: Optional[Dict[str, Any]],
) -> Dict[str, Any]:
    """
    Fail-safe operativo: se un feed NOTAM/SNOWTAM va OFFLINE o non è disponibile,
    NON riutilizza mai dati vecchi marcandoli come OK (evita falsi verdi su pista contaminata).
    Restituisce direttamente lo stato corrente (OK solo se appena scaricato, altrimenti N.D.).
    """
    if not new_entry:
        return make_empty_notam_entry(status="OFFLINE", source="Error", note="Feed NOTAM non disp.")
    return dict(new_entry)


def evaluate_airport_notams(
    icao: str,
    raw_entry: Optional[Dict[str, Any]],
    ref_utc: datetime.datetime,
) -> Dict[str, Any]:
    entry = raw_entry or make_empty_notam_entry()
    feed_status = entry.get("status", "UNAVAILABLE")
    raw_notams = list(entry.get("raw_notams") or [])
    raw_snowtams = list(entry.get("raw_snowtams") or [])

    all_snowtam_entries: List[Dict[str, Any]] = []
    seen_snow_raw = set()
    for s_txt in raw_snowtams:
        for ent in parse_snowtam_entries(s_txt, ref_utc):
            rk = ent["raw"]
            if rk not in seen_snow_raw:
                seen_snow_raw.add(rk)
                all_snowtam_entries.append(ent)
    for n_txt in raw_notams:
        if is_snowtam_message(n_txt):
            for ent in parse_snowtam_entries(n_txt, ref_utc):
                rk = ent["raw"]
                if rk not in seen_snow_raw:
                    seen_snow_raw.add(rk)
                    all_snowtam_entries.append(ent)

    all_snowtam_entries.sort(key=lambda x: x["valid_from"], reverse=True)
    snowtam_alerts: List[Dict[str, Any]] = [e for e in all_snowtam_entries if e["is_critical"]]

    if snowtam_alerts:
        snowtam_ui_state = "CRITICO"
    elif all_snowtam_entries:
        snowtam_ui_state = "OK"
    elif feed_status == "OK":
        snowtam_ui_state = "N.A."
    else:
        snowtam_ui_state = "N.D."

    parsed_notams: List[Dict[str, Any]] = []
    for n_txt in raw_notams:
        p = parse_notam_text(n_txt, ref_utc)
        if not p:
            continue
        if p["valid_to"] is not None and p["valid_to"] <= ref_utc:
            continue
        parsed_notams.append({
            "id": p["id"],
            "text": p["text"],
            "valid_str": p["valid_str"],
            "raw": p["raw"],
            "valid_from": p["valid_from"],
            "valid_to": p["valid_to"],
        })

    notam_ui_state = "OK" if feed_status == "OK" else "N.D."

    return {
        "icao": icao,
        "feed_status": feed_status,
        "source": entry.get("source", "None"),
        "error": entry.get("error"),
        "snowtam_ui_state": snowtam_ui_state,
        "snowtam_note": entry.get("note", "Verifica manuale / EAD"),
        "snowtam_alerts": snowtam_alerts,
        "snowtams": all_snowtam_entries,
        "notam_ui_state": notam_ui_state,
        "notam_count": len(parsed_notams),
        "notams": parsed_notams,
        "notam_alerts": [],
    }


def get_slot_blocking_reasons(
    notam_eval: Optional[Dict[str, Any]],
    slot_start: datetime.datetime,
    slot_end: datetime.datetime,
) -> Dict[str, Any]:
    if not notam_eval:
        return {"blocked": False, "snowtam_blocked": False, "notam_blocked": False, "reasons": []}

    snow_reasons: List[str] = []
    for s in notam_eval.get("snowtam_alerts") or []:
        if s["valid_from"] < slot_end and s["valid_to"] > slot_start:
            snow_reasons.extend(s["reasons"])

    notam_reasons: List[str] = []
    for na in notam_eval.get("notam_alerts") or []:
        vf = na.get("valid_from")
        vt = na.get("valid_to")
        if (vf is None or vf < slot_end) and (vt is None or vt > slot_start):
            notam_reasons.extend(na.get("reasons") or [])

    reasons: List[str] = []
    if snow_reasons:
        reasons.append("SNOWTAM INAGIBILE: " + ", ".join(dict.fromkeys(snow_reasons)))
    if notam_reasons:
        reasons.append("NOTAM CRITICO: " + ", ".join(dict.fromkeys(notam_reasons)))

    return {
        "blocked": bool(reasons),
        "snowtam_blocked": bool(snow_reasons),
        "notam_blocked": bool(notam_reasons),
        "reasons": reasons,
    }


def serialize_notam_eval_for_ui(notam_eval: Dict[str, Any]) -> Dict[str, Any]:
    clean_snow_alerts = []
    for s in notam_eval.get("snowtam_alerts") or []:
        clean_snow_alerts.append({
            "reasons": list(s.get("reasons") or []),
            "valid_str": s.get("valid_str", "N.D."),
            "raw": s.get("raw", ""),
        })

    clean_snowtams = []
    for s in notam_eval.get("snowtams") or []:
        clean_snowtams.append({
            "is_critical": bool(s.get("is_critical", False)),
            "reasons": list(s.get("reasons") or []),
            "valid_str": s.get("valid_str", "N.D."),
            "raw": s.get("raw", ""),
        })

    clean_notams = []
    for n in notam_eval.get("notams") or []:
        clean_notams.append({
            "id": n.get("id", "NOTAM"),
            "text": n.get("text", ""),
            "valid_str": n.get("valid_str", "N.D."),
            "raw": n.get("raw", ""),
        })

    return {
        "snowtam_ui_state": notam_eval.get("snowtam_ui_state", "N.D."),
        "snowtam_note": notam_eval.get("snowtam_note", "Verifica manuale / EAD"),
        "snowtam_alerts": clean_snow_alerts,
        "snowtams": clean_snowtams,
        "notam_ui_state": notam_eval.get("notam_ui_state", "N.D."),
        "notam_count": len(clean_notams),
        "notam_source": notam_eval.get("source", "None"),
        "notams": clean_notams,
    }
