import re
import math
import datetime
from concurrent.futures import ThreadPoolExecutor, as_completed
import requests
from typing import Dict, List, Optional, Tuple, Any

import ctypes
from ctypes import wintypes
import sys

# ==============================================================================
# RVR CONVERSION TABLE (ICAO Doc 9365 / EASA AIR-OPS CAT.OP.MPA.110)
# ==============================================================================
RVR_CONVERSION_FACTORS = {
    "HIALS": {"DAY": 1.5, "NIGHT": 2.0},
    "IALS":  {"DAY": 1.0, "NIGHT": 1.5},
    "ALS_OUT": {"DAY": 1.0, "NIGHT": 1.0},
}


def convert_vis_to_rvr(vis_meters: int, has_hials: bool, als_out: bool, is_night: bool) -> int:
    if vis_meters is None:
        return 0
    if als_out:
        cat = "ALS_OUT"
    elif has_hials:
        cat = "HIALS"
    else:
        cat = "IALS"
    period = "NIGHT" if is_night else "DAY"
    factor = RVR_CONVERSION_FACTORS[cat][period]
    return int(round(vis_meters * factor))


STATION_COORDS_CACHE: Dict[str, Tuple[float, float]] = {}


def is_night_utc(
    icao: str,
    dt_utc: datetime.datetime,
    lat: Optional[float] = None,
    lon: Optional[float] = None,
) -> bool:
    if lat is None or lon is None:
        cached = STATION_COORDS_CACHE.get(icao.upper())
        if cached is not None:
            lat, lon = cached
        else:
            # Fallback neutro solo se nessuna coordinata è stata scaricata all'avvio
            lat, lon = 45.0, 10.0
    doy = dt_utc.timetuple().tm_yday
    hour_utc = dt_utc.hour + dt_utc.minute / 60.0

    gamma = 2.0 * math.pi / 365.0 * (doy - 1 + (hour_utc - 12.0) / 24.0)
    eqtime = 229.18 * (
        0.000075
        + 0.001868 * math.cos(gamma)
        - 0.032077 * math.sin(gamma)
        - 0.014615 * math.cos(2 * gamma)
        - 0.040849 * math.sin(2 * gamma)
    )
    decl = (
        0.006918
        - 0.399912 * math.cos(gamma)
        + 0.070257 * math.sin(gamma)
        - 0.006758 * math.cos(2 * gamma)
        + 0.000907 * math.sin(2 * gamma)
        - 0.002697 * math.cos(3 * gamma)
        + 0.00148 * math.sin(3 * gamma)
    )
    true_solar_time = (hour_utc * 60.0 + eqtime + 4.0 * lon) % 1440.0
    ha_deg = (true_solar_time / 4.0) - 180.0
    ha = math.radians(ha_deg)
    lat_rad = math.radians(lat)

    cos_zenith = math.sin(lat_rad) * math.sin(decl) + math.cos(lat_rad) * math.cos(decl) * math.cos(ha)
    cos_zenith = max(-1.0, min(1.0, cos_zenith))
    solar_elev_deg = 90.0 - math.degrees(math.acos(cos_zenith))
    return solar_elev_deg < -6.0


# ==============================================================================
# CROSSWIND CALCULATION (TRUE WIND vs MAGNETIC RUNWAY + VAR MAG)
# ==============================================================================
def parse_mag_var(var_str: str) -> float:
    if not var_str:
        return 0.0
    m = re.match(r"^(\d+(?:\.\d+)?)([EW])$", str(var_str).strip().upper())
    if not m:
        return 0.0
    val = float(m.group(1))
    return val if m.group(2) == "E" else -val


def _angle_in_cw_arc(angle_deg: float, start_deg: float, end_deg: float) -> bool:
    """Restituisce True se angle_deg cade nell'arco orario da start_deg a end_deg (estremi inclusi)."""
    a = angle_deg % 360.0
    s = start_deg % 360.0
    e = end_deg % 360.0
    span = (e - s) % 360.0
    if span == 0.0:
        return True
    pos = (a - s) % 360.0
    return pos <= span + 1e-6


def compute_wind_components(
    wind_dir_true: Optional[int],
    wind_spd_kt: Optional[int],
    wind_gust_kt: Optional[int],
    rwy_str: Optional[str],
    var_mag_str: str,
    wind_raw: Optional[str] = None,
    circling_rwys: Optional[List[Any]] = None,
) -> Dict[str, Any]:
    if wind_spd_kt is None:
        return {
            "crosswind_kt": None,
            "crosswind_gust_kt": None,
            "headwind_kt": None,
            "max_headwind_kt": None,
            "max_tailwind_kt": None,
            "is_variable_dir": False,
            "note": "N/A",
        }

    rwy_clean = str(rwy_str).strip() if rwy_str is not None else ""
    m = re.match(r"^(\d{2})", rwy_clean) if rwy_clean and rwy_clean.upper() != "CIRCLING" else None

    if not m:
        if circling_rwys:
            rwy_comps: List[Dict[str, Any]] = []
            rwy_labels: List[str] = []
            seen_keys = set()
            for item in circling_rwys:
                if isinstance(item, (tuple, list)) and len(item) >= 2:
                    r_item, v_item = item[0], item[1]
                else:
                    r_item, v_item = item, var_mag_str
                rc = str(r_item or "").strip()
                mr = re.match(r"^(\d{2})", rc)
                if not mr:
                    continue
                vc = str(v_item or var_mag_str or "0E").strip()
                k = (int(mr.group(1)) * 10, vc.upper())
                if k in seen_keys:
                    continue
                seen_keys.add(k)
                rwy_labels.append(rc)
                comp = compute_wind_components(
                    wind_dir_true=wind_dir_true,
                    wind_spd_kt=wind_spd_kt,
                    wind_gust_kt=wind_gust_kt,
                    rwy_str=rc,
                    var_mag_str=vc,
                    wind_raw=wind_raw,
                    circling_rwys=None,
                )
                if comp.get("crosswind_gust_kt") is not None:
                    rwy_comps.append(comp)

            if rwy_comps:
                max_xw = max(c["crosswind_kt"] for c in rwy_comps if c.get("crosswind_kt") is not None)
                max_xw_g = max(c["crosswind_gust_kt"] for c in rwy_comps if c.get("crosswind_gust_kt") is not None)
                max_hw = max(c["max_headwind_kt"] for c in rwy_comps if c.get("max_headwind_kt") is not None)
                max_tw = max(c["max_tailwind_kt"] for c in rwy_comps if c.get("max_tailwind_kt") is not None)
                hw_steady_cands = [c["headwind_kt"] for c in rwy_comps if c.get("headwind_kt") is not None]
                worst_steady_hw = min(hw_steady_cands, key=lambda v: (-abs(v), v)) if hw_steady_cands else None
                is_var = any(c.get("is_variable_dir", False) for c in rwy_comps)
                note = (
                    "VRB/UNK (worst-case tutte le direzioni)"
                    if wind_dir_true is None
                    else f"CIRCLING (max su RWY {', '.join(rwy_labels)})"
                )
                return {
                    "crosswind_kt": round(max_xw, 1),
                    "crosswind_gust_kt": round(max_xw_g, 1),
                    "headwind_kt": round(worst_steady_hw, 1) if worst_steady_hw is not None else None,
                    "max_headwind_kt": round(max_hw, 1),
                    "max_tailwind_kt": round(max_tw, 1),
                    "is_variable_dir": is_var,
                    "note": note,
                }

        return {
            "crosswind_kt": None,
            "crosswind_gust_kt": None,
            "headwind_kt": None,
            "max_headwind_kt": None,
            "max_tailwind_kt": None,
            "is_variable_dir": False,
            "note": "N/A",
        }

    rwy_mag = int(m.group(1)) * 10
    var_east = parse_mag_var(var_mag_str)
    rwy_true = (rwy_mag + var_east) % 360.0
    eff_spd = float(max(wind_spd_kt, wind_gust_kt)) if wind_gust_kt is not None else float(wind_spd_kt)

    # Vento completamente variabile (VRB) o sensore direzione guasto (///):
    # caso peggiore in OGNI direzione (100% traverso, 100% tailwind, 100% headwind, raffiche comprese)
    if wind_dir_true is None:
        return {
            "crosswind_kt": round(float(wind_spd_kt), 1),
            "crosswind_gust_kt": round(eff_spd, 1),
            "headwind_kt": round(-eff_spd, 1),
            "max_headwind_kt": round(eff_spd, 1),
            "max_tailwind_kt": round(eff_spd, 1),
            "is_variable_dir": True,
            "rwy_true": round(rwy_true, 1),
            "note": "VRB/UNK (worst-case tutte le direzioni)",
        }

    # Eventuale variabilità direzionale dddVddd (es. 20015G25KT 160V240)
    cand_dirs: List[float] = [float(wind_dir_true)]
    var_range_note = ""
    if wind_raw:
        mv = re.search(r"\b(\d{3})V(\d{3})\b", str(wind_raw).upper())
        if mv:
            d1 = float(int(mv.group(1)) % 360)
            d2 = float(int(mv.group(2)) % 360)
            cand_dirs.extend([d1, d2])
            for card in (rwy_true, (rwy_true + 90.0) % 360.0, (rwy_true + 180.0) % 360.0, (rwy_true + 270.0) % 360.0):
                if _angle_in_cw_arc(card, d1, d2):
                    cand_dirs.append(card)
            var_range_note = f" [{mv.group(1)}V{mv.group(2)}]"

    xwind_steady_list = []
    xwind_gust_list = []
    hw_list = []
    tw_list = []
    for d in cand_dirs:
        ang = math.radians((d - rwy_true + 540.0) % 360.0 - 180.0)
        sin_a = abs(math.sin(ang))
        cos_a = math.cos(ang)
        xwind_steady_list.append(wind_spd_kt * sin_a)
        xwind_gust_list.append(eff_spd * sin_a)
        hw_val = eff_spd * cos_a
        if hw_val >= 0.0:
            hw_list.append(hw_val)
        else:
            tw_list.append(-hw_val)

    base_ang = math.radians((wind_dir_true - rwy_true + 540.0) % 360.0 - 180.0)
    hwind_steady = wind_spd_kt * math.cos(base_ang)
    max_hw = max(hw_list) if hw_list else 0.0
    max_tw = max(tw_list) if tw_list else 0.0

    return {
        "crosswind_kt": round(max(xwind_steady_list), 1),
        "crosswind_gust_kt": round(max(xwind_gust_list), 1),
        "headwind_kt": round(hwind_steady, 1),
        "max_headwind_kt": round(max_hw, 1),
        "max_tailwind_kt": round(max_tw, 1),
        "is_variable_dir": bool(var_range_note),
        "rwy_true": round(rwy_true, 1),
        "note": f"RWY {rwy_mag:03d}°M ({int(round(rwy_true)):03d}°T){var_range_note}",
    }

# ==============================================================================
# METAR & TAF PARSER
# ==============================================================================
def parse_cloud_ceiling_ft(tokens: List[str]) -> Tuple[Optional[int], str]:
    if any(t in ("CAVOK", "SKC", "NCD", "NSC", "CLR") for t in tokens):
        return 99999, "CAVOK/NSC (Unlimited)"

    ceilings = []
    details = []
    sensor_unknown = False
    for t in tokens:
        m = re.match(r"^(BKN|OVC)(\d{3})(CB|TCU|///)?$", t)
        if m:
            ft = int(m.group(2)) * 100
            ceilings.append(ft)
            details.append(f"{m.group(1)}{m.group(2)}{m.group(3) or ''}")
            continue
        mu = re.match(r"^(BKN|OVC)///$", t)
        if mu:
            ceilings.append(0)
            details.append(f"{t} (0 ft)")
            continue
        mv = re.match(r"^VV(\d{3}|///)$", t)
        if mv:
            if mv.group(1) == "///":
                ceilings.append(0)
                details.append("VV/// (0 ft)")
            else:
                ft = int(mv.group(1)) * 100
                ceilings.append(ft)
                details.append(f"VV{mv.group(1)}")
            continue
        if re.match(r"^/{6}$", t):
            sensor_unknown = True

    if ceilings:
        min_c = min(ceilings)
        return min_c, f"{min_c} ft ({', '.join(details)})"
    if sensor_unknown:
        return None, "////// (Sensore nubi N/D)"
    return 99999, "No BKN/OVC/VV (>20,000 ft)"


def parse_visibility_and_rvr(tokens: List[str], rwy_filter: Optional[str] = None) -> Dict[str, Any]:
    if "CAVOK" in tokens:
        return {
            "prev_vis_m": 10000,
            "min_vis_m": 10000,
            "effective_vis_m": 10000,
            "vis_note": "CAVOK (10 km+)",
            "rvr_by_rwy": {},
            "min_rvr_m": None,
            "rvr_note": None,
        }

    prev_vis = None
    dir_vis_list = []
    var_vis_list = []
    rvr_by_rwy: Dict[str, int] = {}
    rvr_notes = []

    for t in tokens:
        if re.match(r"^(\d{5,6}Z|\d{4}/\d{4}|(VRB|\d{3})\d{2,3}(G\d{2,3})?KT|Q\d{4}|A\d{4}|M?\d{2}/M?\d{2})$", t):
            continue

        mr = re.match(r"^R(\d{2}[LCR]?)/([MP]?)(\d{4})(?:V([MP]?)(\d{4}))?[UDN]?$", t)
        if mr:
            rwy_id = mr.group(1)
            prefix1 = mr.group(2)
            val1 = int(mr.group(3))
            if prefix1 == "M":
                val1 = max(0, val1 - 1)
            val2 = int(mr.group(5)) if mr.group(5) else val1
            worst_rvr = min(val1, val2)
            rvr_by_rwy[rwy_id] = min(rvr_by_rwy.get(rwy_id, 999999), worst_rvr)
            rvr_notes.append(t)
            continue

        mv = re.match(r"^(\d{4})V(\d{4})$", t)
        if mv:
            v1, v2 = int(mv.group(1)), int(mv.group(2))
            var_vis_list.append(min(v1, v2))
            continue

        md = re.match(r"^(\d{4})(N|NE|E|SE|S|SW|W|NW|NDV)$", t)
        if md:
            val = int(md.group(1))
            if md.group(2) == "NDV" and prev_vis is None:
                prev_vis = 10000 if val == 9999 else val
            else:
                dir_vis_list.append(10000 if val == 9999 else val)
            continue

        if re.match(r"^\d{4}$", t):
            val = int(t)
            if val <= 9999 and prev_vis is None:
                prev_vis = 10000 if val == 9999 else val
                continue

        msm = re.match(r"^(P|M)?(\d+)(?:/(\d+))?SM$", t)
        if msm:
            num = float(msm.group(2))
            den = float(msm.group(3)) if msm.group(3) else 1.0
            meters = int(round((num / den) * 1609.34))
            if prev_vis is None:
                prev_vis = meters

    candidates = []
    note_parts = []
    if prev_vis is not None:
        candidates.append(prev_vis)
        note_parts.append(f"Prev: {prev_vis}m")
    if dir_vis_list:
        min_d = min(dir_vis_list)
        candidates.append(min_d)
        note_parts.append(f"MinDir: {min_d}m")
    if var_vis_list:
        min_v = min(var_vis_list)
        candidates.append(min_v)
        note_parts.append(f"VarMin: {min_v}m")

    effective_vis = min(candidates) if candidates else None

    selected_rvr = None
    if rvr_by_rwy:
        if rwy_filter and rwy_filter in rvr_by_rwy:
            selected_rvr = rvr_by_rwy[rwy_filter]
        else:
            selected_rvr = min(rvr_by_rwy.values())

    return {
        "prev_vis_m": prev_vis,
        "min_vis_m": min(dir_vis_list) if dir_vis_list else None,
        "effective_vis_m": effective_vis,
        "vis_note": " | ".join(note_parts) if note_parts else "N/A",
        "rvr_by_rwy": rvr_by_rwy,
        "min_rvr_m": selected_rvr,
        "rvr_note": ", ".join(rvr_notes) if rvr_notes else None,
    }


def parse_wind(tokens: List[str]) -> Tuple[Optional[int], Optional[int], Optional[int], str]:
    for idx, t in enumerate(tokens):
        m = re.match(r"^(VRB|///|\d{3})(\d{2,3})(?:G(\d{2,3}))?(KT|MPS)$", t)
        if m:
            wdir = None if m.group(1) in ("VRB", "///") else int(m.group(1))
            spd = int(m.group(2))
            gst = int(m.group(3)) if m.group(3) else None
            if m.group(4) == "MPS":
                spd = int(round(spd * 1.94384))
                if gst:
                    gst = int(round(gst * 1.94384))
            raw_str = t
            if wdir is not None and idx + 1 < len(tokens) and re.match(r"^\d{3}V\d{3}$", tokens[idx + 1]):
                raw_str = f"{t} {tokens[idx + 1]}"
            return wdir, spd, gst, raw_str
    return None, None, None, "N/A"


def resolve_ddhh_to_utc(day_int: int, hour_int: int, minute_int: int, ref_utc: datetime.datetime) -> datetime.datetime:
    extra_days = 0
    if hour_int == 24:
        hour_int = 0
        extra_days = 1

    year, month = ref_utc.year, ref_utc.month
    best_dt = None
    best_diff = None
    for delta_m in (-1, 0, 1):
        m = month + delta_m
        y = year
        if m < 1:
            m = 12
            y -= 1
        elif m > 12:
            m = 1
            y += 1
        try:
            cand = datetime.datetime(y, m, day_int, hour_int, minute_int, tzinfo=datetime.timezone.utc) + datetime.timedelta(days=extra_days)
            diff = abs((cand - ref_utc).total_seconds())
            if best_diff is None or diff < best_diff:
                best_diff = diff
                best_dt = cand
        except ValueError:
            continue
    return best_dt or ref_utc



SIG_WX_CODES = ("FZ", "TS", "SN", "PL", "GR", "GS")
_WX_TOKEN_RE = re.compile(
    r"^(?:[+-]|VC)?(?:MI|PR|BC|DR|BL|SH|TS|FZ)?(?:DZ|RA|SN|SG|IC|PL|GR|GS|UP|BR|FG|FU|VA|DU|SA|HZ|PY|PO|SQ|FC|SS|DS)*$"
)


def parse_sig_wx_tokens(tokens: List[str]) -> List[str]:
    """
    Extracts significant weather phenomena tokens containing FZ, TS, SN, PL, GR, or GS.
    Excludes non-weather tokens (ICAO, dates, wind, clouds, QNH, RVR, recent weather RE...).
    """
    found = []
    for t in tokens:
        if not t or len(t) < 2 or len(t) > 9:
            continue
        if t.startswith("RE") or t in ("NOSIG", "CAVOK", "BECMG", "TEMPO", "PROB30", "PROB40", "NSW", "NSC", "NCD", "SKC", "CLR", "AUTO", "COR", "AMD", "METAR", "SPECI", "TAF"):
            continue
        if any(ch.isdigit() for ch in t):
            continue
        if any(code in t for code in SIG_WX_CODES):
            if _WX_TOKEN_RE.match(t) and t not in ("+", "-", "VC"):
                if t not in found:
                    found.append(t)
    return found


def parse_metar_raw(raw_metar: str, ref_utc: datetime.datetime) -> Optional[Dict[str, Any]]:
    if not raw_metar:
        return None
    clean = normalize_metar_raw(raw_metar)
    if not clean:
        return None
    # Scarta subito pagine HTML di errore (es. 404/502) o testi non METAR
    if "<" in clean or ">" in clean or "<!DOCTYPE" in clean:
        return None
    main_part = clean.split(" RMK ")[0]
    tokens = main_part.split(" ")

    # METAR NIL -> nessun dato valido disponibile
    if "NIL" in tokens or len(tokens) < 3:
        return None

    obs_time_utc = None
    for t in tokens[:6]:
        m = re.match(r"^(\d{2})(\d{2})(\d{2})Z$", t)
        if m:
            obs_time_utc = resolve_ddhh_to_utc(int(m.group(1)), int(m.group(2)), int(m.group(3)), ref_utc)
            break

    # Un METAR valido DEVE contenere il gruppo orario DDHHMMZ (non inventare ref_utc su testo invalido)
    if obs_time_utc is None:
        return None

    trend_idx = None
    for i, t in enumerate(tokens):
        if t in ("BECMG", "TEMPO", "NOSIG"):
            trend_idx = i
            break

    base_tokens = tokens[:trend_idx] if trend_idx else tokens
    trend_tokens = tokens[trend_idx:] if trend_idx else []

    ceil_ft, ceil_note = parse_cloud_ceiling_ft(base_tokens)
    vis_info = parse_visibility_and_rvr(base_tokens)
    wdir, wspd, wgst, wraw = parse_wind(base_tokens)

    trend_ceil = None
    trend_vis = None
    trend_rvr = None
    trend_winds: List[Tuple[Optional[int], Optional[int], Optional[int], str]] = []
    trend_sig_wx: List[str] = []

    if trend_tokens and trend_tokens[0] in ("BECMG", "TEMPO"):
        # Suddivide eventuali blocchi multipli (es. BECMG ... TEMPO ...)
        trend_groups: List[List[str]] = []
        cur_grp: List[str] = []
        for tk in trend_tokens:
            if tk in ("BECMG", "TEMPO", "NOSIG"):
                if cur_grp:
                    trend_groups.append(cur_grp)
                cur_grp = [tk] if tk in ("BECMG", "TEMPO") else []
            elif cur_grp:
                cur_grp.append(tk)
        if cur_grp:
            trend_groups.append(cur_grp)

        for grp in trend_groups:
            body_tks = grp[1:]
            if not body_tks:
                continue
            tc, _ = parse_cloud_ceiling_ft(body_tks)
            tv = parse_visibility_and_rvr(body_tks)
            tw = parse_wind(body_tks)
            if tc is not None and tc < 99999:
                trend_ceil = min(trend_ceil, tc) if trend_ceil is not None else tc
            if tv["effective_vis_m"] is not None:
                trend_vis = min(trend_vis, tv["effective_vis_m"]) if trend_vis is not None else tv["effective_vis_m"]
            if tv["min_rvr_m"] is not None:
                trend_rvr = min(trend_rvr, tv["min_rvr_m"]) if trend_rvr is not None else tv["min_rvr_m"]
            if tw[3] != "N/A":
                trend_winds.append(tw)
            for swx in parse_sig_wx_tokens(body_tks):
                if swx not in trend_sig_wx:
                    trend_sig_wx.append(swx)

    sig_wx = parse_sig_wx_tokens(base_tokens)

    age_min = int(round((ref_utc - obs_time_utc).total_seconds() / 60.0))

    return {
        "raw": clean,
        "obs_time_utc": obs_time_utc,
        "obs_time_str": obs_time_utc.strftime("%d/%m/%Y %H:%MZ"),
        "age_min": age_min,
        "is_stale": age_min > 90,
        "ceil_ft": ceil_ft,
        "ceil_note": ceil_note,
        "vis_info": vis_info,
        "wind": (wdir, wspd, wgst, wraw),
        "trend_winds": trend_winds,
        "sig_wx": sig_wx,
        "trend_sig_wx": trend_sig_wx,
        "trend_ceil_ft": trend_ceil,
        "trend_vis_m": trend_vis,
        "trend_rvr_m": trend_rvr,
        "trend_raw": " ".join(trend_tokens) if trend_tokens else None,
    }


def normalize_taf_raw(raw_taf: Optional[str]) -> Optional[str]:
    """Normalizza spazi, a-capo e rimuove prefissi 'TAF' duplicati (es. 'TAF TAF EYSA' -> 'TAF EYSA')."""
    if not raw_taf:
        return None
    clean = re.sub(r"\s+", " ", raw_taf.strip().upper())
    clean = re.sub(r"^(?:TAF\s+)+", "TAF ", clean)
    return clean if clean else None


def normalize_metar_raw(raw_metar: Optional[str]) -> Optional[str]:
    """Normalizza spazi e prefissi 'METAR'/'SPECI' duplicati."""
    if not raw_metar:
        return None
    clean = re.sub(r"\s+", " ", raw_metar.strip().upper())
    clean = re.sub(r"^(?:(METAR|SPECI)\s+)+", r"\1 ", clean)
    return clean if clean else None


def _extract_metar_sort_key(raw_metar: Optional[str], ref_utc: datetime.datetime) -> Optional[Tuple[datetime.datetime, int]]:
    norm = normalize_metar_raw(raw_metar)
    if not norm:
        return None
    tokens = norm.split(" RMK ")[0].split(" ")
    if "NIL" in tokens:
        return None
    obs_dt = None
    for t in tokens[:6]:
        m = re.match(r"^(\d{2})(\d{2})(\d{2})Z$", t)
        if m:
            obs_dt = resolve_ddhh_to_utc(int(m.group(1)), int(m.group(2)), int(m.group(3)), ref_utc)
            break
    if obs_dt is None:
        return None
    prio = 0
    if "COR" in tokens[:6]:
        prio += 2
    if "SPECI" in tokens[:4]:
        prio += 1
    return (obs_dt, prio)


def _extract_taf_sort_key(raw_taf: Optional[str], ref_utc: datetime.datetime) -> Optional[Tuple[datetime.datetime, datetime.datetime, int, int]]:
    norm = normalize_taf_raw(raw_taf)
    if not norm:
        return None
    tokens = norm.split(" ")
    if "NIL" in tokens:
        return None
    is_cnl = 1 if "CNL" in tokens else 0
    issue_dt = None
    valid_from = None
    valid_to = None
    for t in tokens[:8]:
        mi = re.match(r"^(\d{2})(\d{2})(\d{2})Z$", t)
        if mi and issue_dt is None:
            issue_dt = resolve_ddhh_to_utc(int(mi.group(1)), int(mi.group(2)), int(mi.group(3)), ref_utc)
        mv = re.match(r"^(\d{2})(\d{2})/(\d{2})(\d{2})$", t)
        if mv and valid_from is None:
            valid_from = resolve_ddhh_to_utc(int(mv.group(1)), int(mv.group(2)), 0, ref_utc)
            valid_to = resolve_ddhh_to_utc(int(mv.group(3)), int(mv.group(4)), 0, valid_from + datetime.timedelta(hours=12))
            break
    if valid_from is None or valid_to is None:
        return None
    if issue_dt is None:
        issue_dt = valid_from
    prio = 0
    if "AMD" in tokens[:6]:
        prio += 2
    if "COR" in tokens[:6]:
        prio += 1
    # Ordina prima per issue_time_utc, poi per valid_to_utc, poi AMD/COR, poi CNL
    return (issue_dt, valid_to, prio, is_cnl)


def pick_newer_metar(existing_raw: Optional[str], candidate_raw: Optional[str], ref_utc: datetime.datetime) -> Tuple[Optional[str], bool]:
    """
    Confronta due METAR e restituisce (vincente, candidate_ha_vinto).
    Non sostituisce mai un METAR più recente con uno più vecchio o vuoto.
    """
    cand = normalize_metar_raw(candidate_raw)
    curr = normalize_metar_raw(existing_raw)
    if not cand:
        return curr, False
    if not curr:
        return cand, True
    k_curr = _extract_metar_sort_key(curr, ref_utc)
    k_cand = _extract_metar_sort_key(cand, ref_utc)
    if k_cand is None:
        return curr, False
    if k_curr is None:
        return cand, True
    if k_cand >= k_curr:
        return cand, True
    return curr, False


def pick_newer_taf(existing_raw: Optional[str], candidate_raw: Optional[str], ref_utc: datetime.datetime) -> Tuple[Optional[str], bool]:
    """
    Confronta due TAF e restituisce (vincente, candidate_ha_vinto).
    Non sostituisce mai un TAF più recente (o ancora valido) con uno più vecchio o vuoto.
    """
    cand = normalize_taf_raw(candidate_raw)
    curr = normalize_taf_raw(existing_raw)
    if not cand:
        return curr, False
    if not curr:
        return cand, True
    k_curr = _extract_taf_sort_key(curr, ref_utc)
    k_cand = _extract_taf_sort_key(cand, ref_utc)
    if k_cand is None:
        return curr, False
    if k_curr is None:
        return cand, True
    # Se il TAF in cache è scaduto mentre il candidato è ancora valido, preferisci quello valido
    curr_expired = k_curr[1] <= ref_utc
    cand_expired = k_cand[1] <= ref_utc
    if curr_expired and not cand_expired:
        return cand, True
    if not curr_expired and cand_expired:
        return curr, False
    if k_cand >= k_curr:
        return cand, True
    return curr, False


def parse_taf_raw(raw_taf: str, ref_utc: datetime.datetime) -> Optional[Dict[str, Any]]:
    clean = normalize_taf_raw(raw_taf)
    if not clean:
        return None
    tokens = clean.split(" ")

    # TAF cancellato (CNL) o NIL -> scarta invece di valutare come CAVOK
    if "CNL" in tokens or "NIL" in tokens:
        return None

    issue_time_utc = None
    valid_from_utc = None
    valid_to_utc = None
    start_idx = 0

    for i, t in enumerate(tokens[:8]):
        mi = re.match(r"^(\d{2})(\d{2})(\d{2})Z$", t)
        if mi:
            issue_time_utc = resolve_ddhh_to_utc(int(mi.group(1)), int(mi.group(2)), int(mi.group(3)), ref_utc)
        mv = re.match(r"^(\d{2})(\d{2})/(\d{2})(\d{2})$", t)
        if mv:
            valid_from_utc = resolve_ddhh_to_utc(int(mv.group(1)), int(mv.group(2)), 0, ref_utc)
            valid_to_utc = resolve_ddhh_to_utc(int(mv.group(3)), int(mv.group(4)), 0, valid_from_utc + datetime.timedelta(hours=12))
            start_idx = i + 1
            break

    if not valid_from_utc or not valid_to_utc:
        return None

    segments = []
    curr_type = "BASE"
    curr_start = valid_from_utc
    curr_end = valid_to_utc
    curr_tokens: List[str] = []

    i = start_idx
    while i < len(tokens):
        t = tokens[i]
        if re.match(r"^T[XN]M?\d{2}/\d{4}Z$", t):
            i += 1
            continue

        mfm = re.match(r"^FM(\d{2})(\d{2})(\d{2})$", t)
        if mfm:
            segments.append({"type": curr_type, "start": curr_start, "end": curr_end, "tokens": curr_tokens})
            fm_dt = resolve_ddhh_to_utc(int(mfm.group(1)), int(mfm.group(2)), int(mfm.group(3)), valid_from_utc)
            curr_type = "FM"
            curr_start = fm_dt
            curr_end = valid_to_utc
            curr_tokens = []
            i += 1
            continue

        if t in ("PROB30", "PROB40"):
            segments.append({"type": curr_type, "start": curr_start, "end": curr_end, "tokens": curr_tokens})
            p_type = t
            if i + 1 < len(tokens) and tokens[i + 1] == "TEMPO":
                p_type = f"{t} TEMPO"
                i += 1
            if i + 1 < len(tokens) and re.match(r"^\d{4}/\d{4}$", tokens[i + 1]):
                mw = re.match(r"^(\d{2})(\d{2})/(\d{2})(\d{2})$", tokens[i + 1])
                curr_start = resolve_ddhh_to_utc(int(mw.group(1)), int(mw.group(2)), 0, valid_from_utc)
                curr_end = resolve_ddhh_to_utc(int(mw.group(3)), int(mw.group(4)), 0, curr_start + datetime.timedelta(hours=6))
                i += 2
            else:
                curr_start = valid_from_utc
                curr_end = valid_to_utc
                i += 1
            curr_type = p_type
            curr_tokens = []
            continue

        if t in ("BECMG", "TEMPO"):
            segments.append({"type": curr_type, "start": curr_start, "end": curr_end, "tokens": curr_tokens})
            curr_type = t
            if i + 1 < len(tokens) and re.match(r"^\d{4}/\d{4}$", tokens[i + 1]):
                mw = re.match(r"^(\d{2})(\d{2})/(\d{2})(\d{2})$", tokens[i + 1])
                curr_start = resolve_ddhh_to_utc(int(mw.group(1)), int(mw.group(2)), 0, valid_from_utc)
                curr_end = resolve_ddhh_to_utc(int(mw.group(3)), int(mw.group(4)), 0, curr_start + datetime.timedelta(hours=6))
                i += 2
            else:
                curr_start = valid_from_utc
                curr_end = valid_to_utc
                i += 1
            curr_tokens = []
            continue

        curr_tokens.append(t)
        i += 1

    segments.append({"type": curr_type, "start": curr_start, "end": curr_end, "tokens": curr_tokens})

    _cloud_tok_re = re.compile(r"^(?:FEW|SCT|BKN|OVC)(?:\d{3}|///)(?:CB|TCU|///)?$|^VV(?:\d{3}|///)$|^/{6}$")
    parsed_segments = []
    for seg in segments:
        ceil_ft, ceil_note = parse_cloud_ceiling_ft(seg["tokens"])
        vis_info = parse_visibility_and_rvr(seg["tokens"])
        wdir, wspd, wgst, wraw = parse_wind(seg["tokens"])
        seg_sig_wx = parse_sig_wx_tokens(seg["tokens"])
        has_cloud_info = (
            any(x in seg["tokens"] for x in ("CAVOK", "SKC", "NSC", "CLR", "NCD"))
            or any(_cloud_tok_re.match(x) for x in seg["tokens"])
        )
        # In BASE o FM senza gruppi nubi espliciti, il cielo è illimitato (99999);
        # in BECMG/TEMPO senza gruppi nubi, ceil_ft resta None (eredita il ceiling precedente).
        if has_cloud_info:
            seg_ceil = ceil_ft
        elif seg["type"] in ("BASE", "FM"):
            seg_ceil = 99999
        else:
            seg_ceil = None
        parsed_segments.append({
            "type": seg["type"],
            "start": seg["start"],
            "end": seg["end"],
            "ceil_ft": seg_ceil,
            "has_cloud_info": has_cloud_info,
            "ceil_note": ceil_note,
            "vis_info": vis_info,
            "wind": (wdir, wspd, wgst, wraw),
            "sig_wx": seg_sig_wx,
            "has_nsw": "NSW" in seg["tokens"] or "CAVOK" in seg["tokens"],
            "raw": " ".join(seg["tokens"]),
        })

    return {
        "raw": clean,
        "issue_time_utc": issue_time_utc,
        "issue_time_str": issue_time_utc.strftime("%d/%m/%Y %H:%MZ") if issue_time_utc else "N/A",
        "valid_from_utc": valid_from_utc,
        "valid_to_utc": valid_to_utc,
        "valid_str": f"{valid_from_utc.strftime('%d/%H:%MZ')} -> {valid_to_utc.strftime('%d/%H:%MZ')}",
        "segments": parsed_segments,
    }


def get_taf_conditions_at_hour(taf_data: Optional[Dict[str, Any]], hour_start: datetime.datetime, hour_end: datetime.datetime) -> Optional[Dict[str, Any]]:
    if not taf_data:
        return None
    if hour_end <= taf_data["valid_from_utc"] or hour_start >= taf_data["valid_to_utc"]:
        return None

    segs = taf_data["segments"]
    base = segs[0]
    prev_ceil = base["ceil_ft"]
    prev_vis = base["vis_info"]["effective_vis_m"] if base["vis_info"]["effective_vis_m"] is not None else 10000
    prev_rvr_map = dict(base["vis_info"]["rvr_by_rwy"])
    prev_wind = base["wind"]
    prev_sig_wx = list(base.get("sig_wx", []))
    active_notes = [f"BASE({base['raw']})"]
    active_fm_idx = 0

    for idx, seg in enumerate(segs[1:], start=1):
        if seg["type"] == "FM" and seg["start"] <= hour_start:
            active_fm_idx = idx
            prev_ceil = seg["ceil_ft"]
            if seg["vis_info"]["effective_vis_m"] is not None:
                prev_vis = seg["vis_info"]["effective_vis_m"]
            prev_rvr_map = dict(seg["vis_info"]["rvr_by_rwy"])
            if seg["wind"][3] != "N/A":
                prev_wind = seg["wind"]
            prev_sig_wx = list(seg.get("sig_wx", []))
            active_notes = [f"FM {seg['start'].strftime('%H:%MZ')}({seg['raw']})"]

        elif seg["type"] == "BECMG" and seg["end"] <= hour_start and idx > active_fm_idx:
            if seg.get("has_cloud_info"):
                prev_ceil = seg["ceil_ft"]
            if seg["vis_info"]["effective_vis_m"] is not None:
                prev_vis = seg["vis_info"]["effective_vis_m"]
            if seg["vis_info"]["rvr_by_rwy"]:
                prev_rvr_map.update(seg["vis_info"]["rvr_by_rwy"])
            if seg["wind"][3] != "N/A":
                prev_wind = seg["wind"]
            if seg.get("has_nsw"):
                prev_sig_wx = []
            elif seg.get("sig_wx"):
                prev_sig_wx = list(seg.get("sig_wx", []))
            active_notes.append(f"BECMG_DONE({seg['raw']})")

    worst_ceil = prev_ceil
    worst_vis = prev_vis
    worst_rvr_map = dict(prev_rvr_map)
    worst_wind = prev_wind
    active_winds: List[Tuple[Optional[int], Optional[int], Optional[int], str]] = []
    if prev_wind[3] != "N/A":
        active_winds.append(prev_wind)
    active_sig_wx = list(prev_sig_wx)

    def _merge_ceil(c_a: Optional[int], c_b: Optional[int]) -> Optional[int]:
        if c_a is None or c_b is None:
            return None
        return min(c_a, c_b)

    for idx, seg in enumerate(segs[1:], start=1):
        # Un FM già attivo annulla tutti i gruppi TEMPO/BECMG/PROB precedenti
        if idx < active_fm_idx:
            continue

        if seg["type"] == "FM":
            if hour_start < seg["start"] < hour_end:
                if seg.get("has_cloud_info") or seg["ceil_ft"] is not None:
                    worst_ceil = _merge_ceil(worst_ceil, seg["ceil_ft"])
                if seg["vis_info"]["effective_vis_m"] is not None:
                    worst_vis = min(worst_vis, seg["vis_info"]["effective_vis_m"])
                for r, val in seg["vis_info"]["rvr_by_rwy"].items():
                    worst_rvr_map[r] = min(worst_rvr_map.get(r, 999999), val)
                if seg["wind"][3] != "N/A":
                    if seg["wind"] not in active_winds:
                        active_winds.append(seg["wind"])
                    cur_spd = worst_wind[2] or worst_wind[1] or 0
                    new_spd = seg["wind"][2] or seg["wind"][1] or 0
                    if new_spd > cur_spd:
                        worst_wind = seg["wind"]
                for wx_t in seg.get("sig_wx", []):
                    if wx_t not in active_sig_wx:
                        active_sig_wx.append(wx_t)
                active_notes.append(f"FM_MID({seg['raw']})")
            continue

        if seg["start"] < hour_end and seg["end"] > hour_start:
            for wx_t in seg.get("sig_wx", []):
                if wx_t not in active_sig_wx:
                    active_sig_wx.append(wx_t)
            if seg.get("has_cloud_info"):
                worst_ceil = _merge_ceil(worst_ceil, seg["ceil_ft"])
            if seg["vis_info"]["effective_vis_m"] is not None:
                worst_vis = min(worst_vis, seg["vis_info"]["effective_vis_m"])
            for r, val in seg["vis_info"]["rvr_by_rwy"].items():
                worst_rvr_map[r] = min(worst_rvr_map.get(r, 999999), val)
            if seg["wind"][3] != "N/A":
                if seg["wind"] not in active_winds:
                    active_winds.append(seg["wind"])
                cur_spd = worst_wind[2] or worst_wind[1] or 0
                new_spd = seg["wind"][2] or seg["wind"][1] or 0
                if new_spd > cur_spd:
                    worst_wind = seg["wind"]
            active_notes.append(f"{seg['type']}({seg['raw']})")

    return {
        "ceil_ft": worst_ceil,
        "effective_vis_m": worst_vis,
        "rvr_by_rwy": worst_rvr_map,
        "min_rvr_m": min(worst_rvr_map.values()) if worst_rvr_map else None,
        "wind": worst_wind,
        "winds": active_winds if active_winds else [worst_wind],
        "sig_wx": active_sig_wx,
        "notes": " + ".join(active_notes),
    }


# ==============================================================================
# FAST NON-BLOCKING LIVE FETCHERS (TLS VERIFICATION + FALLBACK + LOGGING)
# ==============================================================================
import warnings
from urllib3.exceptions import InsecureRequestWarning


def _tls_log(msg: str) -> None:
    ts = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%d %H:%M:%SZ")
    print(f"[{ts}] [TLS] {msg}", flush=True)


def _wininet_request(
    url: str,
    method: str = "GET",
    post_data: Optional[str] = None,
    headers_dict: Optional[Dict[str, str]] = None,
    ignore_cert_errors: bool = False,
) -> str:
    """
    Esegue una richiesta HTTP/HTTPS su Windows tramite wininet.dll in memoria.
    Verifica i certificati TLS per default; ignora errori cert solo in fallback esplicito.
    """
    wininet = ctypes.WinDLL("wininet.dll", use_last_error=True)

    HINTERNET = ctypes.c_void_p
    DWORD = wintypes.DWORD
    LPCWSTR = wintypes.LPCWSTR
    LPVOID = wintypes.LPVOID
    BOOL = wintypes.BOOL

    wininet.InternetOpenW.argtypes = [LPCWSTR, DWORD, LPCWSTR, LPCWSTR, DWORD]
    wininet.InternetOpenW.restype = HINTERNET

    wininet.InternetOpenUrlW.argtypes = [HINTERNET, LPCWSTR, LPCWSTR, DWORD, DWORD, ctypes.c_size_t]
    wininet.InternetOpenUrlW.restype = HINTERNET

    wininet.InternetReadFile.argtypes = [HINTERNET, LPVOID, DWORD, ctypes.POINTER(DWORD)]
    wininet.InternetReadFile.restype = BOOL

    wininet.InternetCloseHandle.argtypes = [HINTERNET]
    wininet.InternetCloseHandle.restype = BOOL

    wininet.HttpQueryInfoW.argtypes = [HINTERNET, DWORD, LPVOID, ctypes.POINTER(DWORD), ctypes.POINTER(DWORD)]
    wininet.HttpQueryInfoW.restype = BOOL

    HTTP_QUERY_STATUS_CODE = 19
    HTTP_QUERY_FLAG_NUMBER = 0x20000000

    def _check_wininet_http_status(handle) -> None:
        status_val = DWORD(0)
        buf_len = DWORD(ctypes.sizeof(status_val))
        idx_val = DWORD(0)
        if wininet.HttpQueryInfoW(
            handle,
            HTTP_QUERY_STATUS_CODE | HTTP_QUERY_FLAG_NUMBER,
            ctypes.byref(status_val),
            ctypes.byref(buf_len),
            ctypes.byref(idx_val),
        ):
            if status_val.value >= 400:
                raise RuntimeError(f"WinINet HTTP {status_val.value} error for {url}")

    INTERNET_OPEN_TYPE_PRECONFIG = 0
    INTERNET_FLAG_RELOAD = 0x80000000
    INTERNET_FLAG_NO_CACHE_WRITE = 0x04000000
    INTERNET_FLAG_SECURE = 0x00800000
    INTERNET_FLAG_IGNORE_CERT_CN_INVALID = 0x00001000
    INTERNET_FLAG_IGNORE_CERT_DATE_INVALID = 0x00002000

    flags = INTERNET_FLAG_RELOAD | INTERNET_FLAG_NO_CACHE_WRITE
    if ignore_cert_errors:
        flags |= INTERNET_FLAG_IGNORE_CERT_CN_INVALID | INTERNET_FLAG_IGNORE_CERT_DATE_INVALID
    if url.lower().startswith("https"):
        flags |= INTERNET_FLAG_SECURE

    ua = (headers_dict or {}).get(
        "User-Agent",
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
    )

    header_lines = []
    for k, v in (headers_dict or {}).items():
        if k.lower() != "user-agent":
            header_lines.append(f"{k}: {v}")
    hdr_str = ("\r\n".join(header_lines) + "\r\n") if header_lines else None

    h_inet = wininet.InternetOpenW(ua, INTERNET_OPEN_TYPE_PRECONFIG, None, None, 0)
    if not h_inet:
        raise RuntimeError(f"InternetOpenW failed: {ctypes.get_last_error()}")

    try:
        if method.upper() == "POST" and post_data is not None:
            from urllib.parse import urlparse

            parsed = urlparse(url)
            host = parsed.hostname
            if not host:
                raise ValueError(f"Host non valido nell'URL: {url}")
            port = parsed.port or (443 if parsed.scheme.lower() == "https" else 80)
            path = parsed.path or "/"
            if parsed.query:
                path = f"{path}?{parsed.query}"

            INTERNET_SERVICE_HTTP = 3
            HTTP_ADDREQ_FLAG_ADD = 0x20000000
            HTTP_ADDREQ_FLAG_REPLACE = 0x80000000

            wininet.InternetConnectW.argtypes = [
                HINTERNET, LPCWSTR, wintypes.INTERNET_PORT if hasattr(wintypes, "INTERNET_PORT") else wintypes.WORD,
                LPCWSTR, LPCWSTR, DWORD, DWORD, ctypes.c_size_t
            ]
            wininet.InternetConnectW.restype = HINTERNET

            wininet.HttpOpenRequestW.argtypes = [
                HINTERNET, LPCWSTR, LPCWSTR, LPCWSTR, LPCWSTR,
                ctypes.POINTER(LPCWSTR), DWORD, ctypes.c_size_t
            ]
            wininet.HttpOpenRequestW.restype = HINTERNET

            wininet.HttpAddRequestHeadersW.argtypes = [HINTERNET, LPCWSTR, DWORD, DWORD]
            wininet.HttpAddRequestHeadersW.restype = BOOL

            wininet.HttpSendRequestW.argtypes = [HINTERNET, LPCWSTR, DWORD, LPVOID, DWORD]
            wininet.HttpSendRequestW.restype = BOOL

            h_conn = wininet.InternetConnectW(h_inet, host, port, None, None, INTERNET_SERVICE_HTTP, 0, 0)
            if not h_conn:
                raise RuntimeError(f"InternetConnectW failed: {ctypes.get_last_error()}")

            try:
                h_req = wininet.HttpOpenRequestW(h_conn, "POST", path, None, None, None, flags, 0)
                if not h_req:
                    raise RuntimeError(f"HttpOpenRequestW failed: {ctypes.get_last_error()}")

                try:
                    if hdr_str:
                        wininet.HttpAddRequestHeadersW(
                            h_req,
                            hdr_str,
                            0xFFFFFFFF,
                            HTTP_ADDREQ_FLAG_ADD | HTTP_ADDREQ_FLAG_REPLACE,
                        )

                    body_bytes = post_data.encode("utf-8")
                    body_buf = ctypes.create_string_buffer(body_bytes, len(body_bytes)) if body_bytes else None
                    body_ptr = ctypes.cast(body_buf, LPVOID) if body_buf else None
                    body_len = len(body_bytes)

                    sent = wininet.HttpSendRequestW(h_req, None, 0, body_ptr, body_len)
                    if not sent:
                        raise RuntimeError(f"HttpSendRequestW failed: {ctypes.get_last_error()}")

                    _check_wininet_http_status(h_req)

                    chunks = []
                    buf_size = 8192
                    buf = ctypes.create_string_buffer(buf_size)
                    bytes_read = DWORD(0)
                    while True:
                        ok = wininet.InternetReadFile(h_req, buf, buf_size, ctypes.byref(bytes_read))
                        if not ok:
                            raise RuntimeError(f"InternetReadFile failed: {ctypes.get_last_error()}")
                        if bytes_read.value == 0:
                            break
                        chunks.append(buf.raw[: bytes_read.value])
                    return b"".join(chunks).decode("utf-8", errors="ignore")
                finally:
                    wininet.InternetCloseHandle(h_req)
            finally:
                wininet.InternetCloseHandle(h_conn)

        h_url = wininet.InternetOpenUrlW(h_inet, url, hdr_str, 0xFFFFFFFF if hdr_str else 0, flags, 0)
        if not h_url:
            raise RuntimeError(f"InternetOpenUrlW failed: {ctypes.get_last_error()}")

        try:
            _check_wininet_http_status(h_url)
            chunks = []
            buf_size = 8192
            buf = ctypes.create_string_buffer(buf_size)
            bytes_read = DWORD(0)

            while True:
                ok = wininet.InternetReadFile(h_url, buf, buf_size, ctypes.byref(bytes_read))
                if not ok:
                    raise RuntimeError(f"InternetReadFile failed: {ctypes.get_last_error()}")
                if bytes_read.value == 0:
                    break
                chunks.append(buf.raw[: bytes_read.value])

            return b"".join(chunks).decode("utf-8", errors="ignore")
        finally:
            wininet.InternetCloseHandle(h_url)
    finally:
        wininet.InternetCloseHandle(h_inet)


def _fetch_text_resilient(
    url: str,
    method: str = "GET",
    post_data: Optional[str] = None,
    headers_dict: Optional[Dict[str, str]] = None,
    timeout: int = 8,
) -> str:
    """
    Scarica contenuti HTTP/HTTPS con verifica stretta dei certificati TLS attiva di default.
    Solo in caso di errore certificato SSL/TLS esegue un fallback con verify=False registrando un log.
    """
    errors = []

    if sys.platform.startswith("win"):
        try:
            out = _wininet_request(url, method=method, post_data=post_data, headers_dict=headers_dict, ignore_cert_errors=False)
            if out and out.strip():
                return out.strip()
        except Exception as e:
            err_s = str(e)
            if any(code in err_s for code in ("12037", "12038", "12044", "12045", "12057", "12175")):
                _tls_log(f"WARN: Errore certificato WinINet su {url} ({err_s}) -> attivo fallback TLS")
                try:
                    out = _wininet_request(url, method=method, post_data=post_data, headers_dict=headers_dict, ignore_cert_errors=True)
                    if out and out.strip():
                        return out.strip()
                except Exception as e2:
                    errors.append(f"wininet_fallback: {e2}")
            else:
                errors.append(f"wininet: {e}")

    # 1) Tentativo primario con verifica completa del certificato TLS (verify=True)
    try:
        if method.upper() == "POST":
            r = requests.post(url, data=post_data, headers=headers_dict, timeout=timeout, verify=True)
        else:
            r = requests.get(url, headers=headers_dict, timeout=timeout, verify=True)
        r.raise_for_status()
        return r.text.strip()
    except requests.exceptions.SSLError as ssl_err:
        # 2) Fallback controllato solo su errore SSL/TLS + log esplicito
        _tls_log(f"WARN: Verifica certificato SSL fallita per {url} ({ssl_err}) -> attivo fallback senza verifica TLS")
        try:
            with warnings.catch_warnings():
                warnings.simplefilter("ignore", InsecureRequestWarning)
                if method.upper() == "POST":
                    r = requests.post(url, data=post_data, headers=headers_dict, timeout=timeout, verify=False)
                else:
                    r = requests.get(url, headers=headers_dict, timeout=timeout, verify=False)
                r.raise_for_status()
                return r.text.strip()
        except Exception as e2:
            errors.append(f"requests_ssl_fallback: {e2}")
            raise RuntimeError(" | ".join(errors))
    except Exception as e:
        errors.append(f"requests: {e}")
        raise RuntimeError(" | ".join(errors))


def fetch_live_metar_taf(icaos: List[str]) -> Dict[str, Dict[str, Optional[str]]]:
    results: Dict[str, Dict[str, Optional[str]]] = {
        icao: {"metar": None, "taf": None, "source": "None", "error": None} for icao in icaos
    }
    if not icaos:
        return results

    ref_utc = datetime.datetime.now(datetime.timezone.utc)
    icao_set = set(icaos)
    ids_param = ",".join(icaos)
    headers = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"}

    _metar_hdr_re = re.compile(r"^(?:(?:METAR|SPECI)\s+)*(?:COR\s+)?([A-Z]{4})\b")
    _taf_hdr_re = re.compile(r"^(?:TAF\s+)*(?:(?:AMD|COR)\s+)*([A-Z]{4})\b")

    def _get_metars():
        txt = _fetch_text_resilient(
            f"https://aviationweather.gov/api/data/metar?ids={ids_param}&format=raw",
            headers_dict=headers,
            timeout=12,
        )
        if txt:
            for line in txt.replace("\r\n", "\n").splitlines():
                norm_line = normalize_metar_raw(line)
                if not norm_line:
                    continue
                m = _metar_hdr_re.match(norm_line)
                if m and m.group(1) in icao_set:
                    icao = m.group(1)
                    winner, changed = pick_newer_metar(results[icao]["metar"], norm_line, ref_utc)
                    if changed:
                        results[icao]["metar"] = winner
                        results[icao]["source"] = "aviationweather.gov"
                        results[icao]["error"] = None

    def _get_tafs():
        txt = _fetch_text_resilient(
            f"https://aviationweather.gov/api/data/taf?ids={ids_param}&format=raw",
            headers_dict=headers,
            timeout=12,
        )
        if txt:
            norm_txt = txt.replace("\r\n", "\n").replace("\r", "\n")
            # Riunisce eventuali intestazioni WMO 'TAF\nTAF EYSA' o 'TAF\nEYSA' sulla stessa riga prima dello split
            norm_txt = re.sub(r"(?m)^\s*TAF\s*\n\s*(?=(?:TAF\b|AMD\b|COR\b|[A-Z]{4}\b))", "TAF ", norm_txt)
            # Splitta ogni nuovo bollettino TAF anche se preceduto da spazi
            split_pat = r"\n(?=\s*(?:TAF\b|(?:" + "|".join(icaos) + r")\s+\d{6}Z\b))"
            blocks = re.split(split_pat, norm_txt)
            for blk in blocks:
                flat = normalize_taf_raw(blk)
                if not flat:
                    continue
                m = _taf_hdr_re.match(flat)
                if m and m.group(1) in icao_set:
                    icao = m.group(1)
                    winner, changed = pick_newer_taf(results[icao]["taf"], flat, ref_utc)
                    if changed:
                        results[icao]["taf"] = winner

    with ThreadPoolExecutor(max_workers=2) as pool:
        futs = [pool.submit(_get_metars), pool.submit(_get_tafs)]
        try:
            for fut in as_completed(futs, timeout=16):
                try:
                    fut.result()
                except Exception as e:
                    for icao in icaos:
                        prev = results[icao]["error"] or ""
                        results[icao]["error"] = (prev + f" {e}").strip()
        except Exception as e:
            for icao in icaos:
                prev = results[icao]["error"] or ""
                results[icao]["error"] = (prev + f" pool_timeout: {e}").strip()

    missing_icaos = [i for i in icaos if not results[i]["metar"] or not results[i]["taf"]]
    if missing_icaos:
        def _tgftp_one(icao: str):
            if not results[icao]["metar"]:
                try:
                    txt_m = _fetch_text_resilient(
                        f"https://tgftp.nws.noaa.gov/data/observations/metar/stations/{icao}.TXT",
                        headers_dict=headers,
                        timeout=6,
                    )
                    if txt_m and "<" not in txt_m and ">" not in txt_m:
                        lines = [l.strip() for l in txt_m.replace("\r\n", "\n").splitlines() if l.strip()]
                        if lines:
                            cand_m = normalize_metar_raw(lines[-1])
                            m_hdr = _metar_hdr_re.match(cand_m or "")
                            if cand_m and m_hdr and m_hdr.group(1) == icao and re.search(r"\b\d{6}Z\b", cand_m):
                                winner, changed = pick_newer_metar(results[icao]["metar"], cand_m, ref_utc)
                                if changed:
                                    results[icao]["metar"] = winner
                                    results[icao]["source"] = "tgftp.nws.noaa.gov"
                                    results[icao]["error"] = None
                except Exception as e:
                    if not results[icao]["error"]:
                        results[icao]["error"] = str(e)
            if not results[icao]["taf"]:
                try:
                    txt_t = _fetch_text_resilient(
                        f"https://tgftp.nws.noaa.gov/data/forecasts/taf/stations/{icao}.TXT",
                        headers_dict=headers,
                        timeout=6,
                    )
                    if txt_t and "<" not in txt_t and ">" not in txt_t:
                        lines = [l.strip() for l in txt_t.replace("\r\n", "\n").splitlines() if l.strip()]
                        if len(lines) >= 2:
                            # La riga 0 su tgftp è il timestamp YYYY/MM/DD HH:MM; le righe successive possono avere 'TAF' duplicato
                            body_lines = lines[1:] if re.match(r"^\d{4}/\d{2}/\d{2}\s+\d{2}:\d{2}", lines[0]) else lines
                            cand_t = normalize_taf_raw(" ".join(body_lines))
                            t_hdr = _taf_hdr_re.match(cand_t or "")
                            if cand_t and t_hdr and t_hdr.group(1) == icao and re.search(r"\b\d{4}/\d{4}\b", cand_t):
                                winner, changed = pick_newer_taf(results[icao]["taf"], cand_t, ref_utc)
                                if changed:
                                    results[icao]["taf"] = winner
                except Exception:
                    pass

        with ThreadPoolExecutor(max_workers=6) as pool:
            futs = [pool.submit(_tgftp_one, i) for i in missing_icaos]
            try:
                for fut in as_completed(futs, timeout=10):
                    try:
                        fut.result()
                    except Exception:
                        pass
            except Exception:
                pass

    return results

def _format_station_name(raw_name: str) -> str:
    """Pulisce e formatta il nome aeroporto scaricato da aviationweather.gov."""
    s = re.sub(r"\s+", " ", (raw_name or "").strip())
    if not s:
        return ""
    if s.isupper() and len(s) > 4:
        # Converte nomi tutto-maiuscolo (es. 'MALBORK AB') preservando sigle comuni
        acronyms = {"AB", "AFB", "RAF", "NAS", "INTL", "AP", "AF", "AD"}
        words = []
        for w in s.split(" "):
            words.append(w if w in acronyms else w.capitalize())
        s = " ".join(words)
    return s[:64]


def fetch_station_metadata(icaos: List[str]) -> Dict[str, Dict[str, Any]]:
    """
    Scarica una sola volta (all'avvio del server) latitudine, longitudine e nome aeroporto
    per qualsiasi elenco di codici ICAO tramite le API ufficiali di aviationweather.gov
    (stationinfo + airport in parallelo per coprire anche basi militari/non-METAR).
    """
    import json

    meta: Dict[str, Dict[str, Any]] = {
        ic: {"name": "", "lat": None, "lon": None, "source": "None"} for ic in icaos
    }
    if not icaos:
        return meta

    icao_set = set(icaos)
    ids_param = ",".join(icaos)
    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
        "Accept": "application/json",
    }

    stationinfo_rows: List[Dict[str, Any]] = []
    airport_rows: List[Dict[str, Any]] = []

    def _fetch_endpoint(url: str) -> List[Dict[str, Any]]:
        txt = _fetch_text_resilient(url, headers_dict=headers, timeout=6)
        if not txt:
            return []
        data = json.loads(txt)
        return data if isinstance(data, list) else []

    with ThreadPoolExecutor(max_workers=2) as pool:
        fut_si = pool.submit(
            _fetch_endpoint,
            f"https://aviationweather.gov/api/data/stationinfo?ids={ids_param}&format=json",
        )
        fut_ap = pool.submit(
            _fetch_endpoint,
            f"https://aviationweather.gov/api/data/airport?ids={ids_param}&format=json",
        )
        try:
            stationinfo_rows = fut_si.result(timeout=8)
        except Exception as e:
            _tls_log(f"WARN: stationinfo non disponibile: {type(e).__name__}: {e}")
        try:
            airport_rows = fut_ap.result(timeout=8)
        except Exception as e:
            _tls_log(f"WARN: airport info non disponibile: {type(e).__name__}: {e}")

    def _ingest_rows(rows: List[Dict[str, Any]], src_label: str) -> None:
        for item in rows:
            if not isinstance(item, dict):
                continue
            ic = str(item.get("icaoId") or item.get("id") or item.get("icao") or "").strip().upper()
            if ic not in icao_set:
                continue
            entry = meta[ic]
            # Nome: preferisce il primo nome non vuoto trovato (stationinfo 'site' ha priorità)
            if not entry["name"]:
                raw_n = str(item.get("site") or item.get("name") or "").strip()
                fmt_n = _format_station_name(raw_n)
                if fmt_n:
                    entry["name"] = fmt_n
            # Coordinate: valida range lat/lon
            if entry["lat"] is None or entry["lon"] is None:
                try:
                    lat_v = float(item.get("lat"))
                    lon_v = float(item.get("lon"))
                    if -90.0 <= lat_v <= 90.0 and -180.0 <= lon_v <= 180.0:
                        entry["lat"] = round(lat_v, 5)
                        entry["lon"] = round(lon_v, 5)
                        entry["source"] = src_label
                except (TypeError, ValueError):
                    pass

    # Prima stationinfo (nomi solitamente più puliti), poi airport per completare eventuali mancanti
    _ingest_rows(stationinfo_rows, "stationinfo")
    _ingest_rows(airport_rows, "airport")

    # Calcola centroide degli aeroporti trovati come fallback locale per eventuali basi non censite
    found_coords = [(v["lat"], v["lon"]) for v in meta.values() if v["lat"] is not None and v["lon"] is not None]
    if found_coords:
        avg_lat = round(sum(c[0] for c in found_coords) / len(found_coords), 5)
        avg_lon = round(sum(c[1] for c in found_coords) / len(found_coords), 5)
        for ic, entry in meta.items():
            if entry["lat"] is None or entry["lon"] is None:
                entry["lat"] = avg_lat
                entry["lon"] = avg_lon
                entry["source"] = "centroid_fallback"

    # Aggiorna cache globale coordinate in RAM
    for ic, entry in meta.items():
        if entry["lat"] is not None and entry["lon"] is not None:
            STATION_COORDS_CACHE[ic] = (entry["lat"], entry["lon"])

    return meta

