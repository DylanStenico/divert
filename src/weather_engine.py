import re
import math
import datetime
from concurrent.futures import ThreadPoolExecutor, as_completed
import requests
from typing import Dict, List, Optional, Tuple, Any

import sys
import ctypes
if sys.platform.startswith("win"):
    from ctypes import wintypes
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


def is_night_utc(icao: str, dt_utc: datetime.datetime) -> bool:
    AIRPORT_COORDS = {
        "EYPA": (55.9732, 21.0939),
        "EYKA": (54.9639, 24.0848),
        "EYVI": (54.6341, 25.2858),
        "EYSA": (55.8939, 23.3950),
        "EETN": (59.4133, 24.8328),
        "EEEI": (59.2603, 24.2006),
        "EVGA": (56.6786, 23.2358),
        "EVRA": (56.9236, 23.9711),
        "EPMB": (54.0267, 19.1342),
        "EPMM": (52.1956, 21.6558),
    }
    lat, lon = AIRPORT_COORDS.get(icao, (55.5, 24.0))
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


def compute_wind_components(
    wind_dir_true: Optional[int],
    wind_spd_kt: Optional[int],
    wind_gust_kt: Optional[int],
    rwy_str: Optional[str],
    var_mag_str: str
) -> Dict[str, Any]:
    if not rwy_str or rwy_str == "CIRCLING" or wind_spd_kt is None:
        return {"crosswind_kt": None, "crosswind_gust_kt": None, "headwind_kt": None, "note": "N/A"}

    m = re.match(r"^(\d{2})", str(rwy_str).strip())
    if not m:
        return {"crosswind_kt": None, "crosswind_gust_kt": None, "headwind_kt": None, "note": "N/A"}

    rwy_mag = int(m.group(1)) * 10
    var_east = parse_mag_var(var_mag_str)
    rwy_true = (rwy_mag + var_east) % 360

    if wind_dir_true is None:
        eff_spd = wind_gust_kt if wind_gust_kt else wind_spd_kt
        return {
            "crosswind_kt": wind_spd_kt,
            "crosswind_gust_kt": eff_spd,
            "headwind_kt": 0,
            "rwy_true": round(rwy_true, 1),
            "note": "VRB (worst-case 90°)"
        }

    angle_rad = math.radians((wind_dir_true - rwy_true + 540) % 360 - 180)
    xwind = abs(wind_spd_kt * math.sin(angle_rad))
    hwind = wind_spd_kt * math.cos(angle_rad)
    xwind_gust = abs(wind_gust_kt * math.sin(angle_rad)) if wind_gust_kt else xwind

    return {
        "crosswind_kt": round(xwind, 1),
        "crosswind_gust_kt": round(xwind_gust, 1),
        "headwind_kt": round(hwind, 1),
        "rwy_true": round(rwy_true, 1),
        "note": f"RWY {rwy_mag:03d}°M ({int(round(rwy_true)):03d}°T)"
    }


# ==============================================================================
# METAR & TAF PARSER
# ==============================================================================
def parse_cloud_ceiling_ft(tokens: List[str]) -> Tuple[int, str]:
    if any(t in ("CAVOK", "SKC", "NCD", "NSC", "CLR") for t in tokens):
        return 99999, "CAVOK/NSC (Unlimited)"

    ceilings = []
    details = []
    for t in tokens:
        m = re.match(r"^(BKN|OVC)(\d{3})(CB|TCU)?$", t)
        if m:
            ft = int(m.group(2)) * 100
            ceilings.append(ft)
            details.append(f"{m.group(1)}{m.group(2)}{m.group(3) or ''}")
        mv = re.match(r"^VV(\d{3}|///)$", t)
        if mv:
            if mv.group(1) == "///":
                ceilings.append(0)
                details.append("VV/// (0 ft)")
            else:
                ft = int(mv.group(1)) * 100
                ceilings.append(ft)
                details.append(f"VV{mv.group(1)}")

    if ceilings:
        min_c = min(ceilings)
        return min_c, f"{min_c} ft ({', '.join(details)})"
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
    for t in tokens:
        m = re.match(r"^(VRB|\d{3})(\d{2,3})(?:G(\d{2,3}))?(KT|MPS)$", t)
        if m:
            wdir = None if m.group(1) == "VRB" else int(m.group(1))
            spd = int(m.group(2))
            gst = int(m.group(3)) if m.group(3) else None
            if m.group(4) == "MPS":
                spd = int(round(spd * 1.94384))
                if gst:
                    gst = int(round(gst * 1.94384))
            return wdir, spd, gst, t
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
    clean = re.sub(r"\s+", " ", raw_metar.strip().upper())
    main_part = clean.split(" RMK ")[0]
    tokens = main_part.split(" ")

    obs_time_utc = None
    for t in tokens[:4]:
        m = re.match(r"^(\d{2})(\d{2})(\d{2})Z$", t)
        if m:
            obs_time_utc = resolve_ddhh_to_utc(int(m.group(1)), int(m.group(2)), int(m.group(3)), ref_utc)
            break

    if obs_time_utc is None:
        obs_time_utc = ref_utc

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
    if trend_tokens and trend_tokens[0] in ("BECMG", "TEMPO"):
        tc, _ = parse_cloud_ceiling_ft(trend_tokens[1:])
        tv = parse_visibility_and_rvr(trend_tokens[1:])
        if tc < 99999:
            trend_ceil = tc
        if tv["effective_vis_m"] is not None:
            trend_vis = tv["effective_vis_m"]
        if tv["min_rvr_m"] is not None:
            trend_rvr = tv["min_rvr_m"]

    sig_wx = parse_sig_wx_tokens(base_tokens)
    trend_sig_wx = parse_sig_wx_tokens(trend_tokens[1:]) if (trend_tokens and trend_tokens[0] in ("BECMG", "TEMPO")) else []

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
        "sig_wx": sig_wx,
        "trend_sig_wx": trend_sig_wx,
        "trend_ceil_ft": trend_ceil,
        "trend_vis_m": trend_vis,
        "trend_rvr_m": trend_rvr,
        "trend_raw": " ".join(trend_tokens) if trend_tokens else None,
    }


def parse_taf_raw(raw_taf: str, ref_utc: datetime.datetime) -> Optional[Dict[str, Any]]:
    if not raw_taf:
        return None
    clean = re.sub(r"\s+", " ", raw_taf.strip().upper())
    tokens = clean.split(" ")

    issue_time_utc = None
    valid_from_utc = None
    valid_to_utc = None
    start_idx = 0

    for i, t in enumerate(tokens[:6]):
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

    parsed_segments = []
    for seg in segments:
        ceil_ft, ceil_note = parse_cloud_ceiling_ft(seg["tokens"])
        vis_info = parse_visibility_and_rvr(seg["tokens"])
        wdir, wspd, wgst, wraw = parse_wind(seg["tokens"])
        seg_sig_wx = parse_sig_wx_tokens(seg["tokens"])
        parsed_segments.append({
            "type": seg["type"],
            "start": seg["start"],
            "end": seg["end"],
            "ceil_ft": ceil_ft if ceil_note != "No BKN/OVC/VV (>20,000 ft)" or any(x in seg["tokens"] for x in ("CAVOK", "SKC", "NSC", "CLR", "NCD")) else None,
            "ceil_note": ceil_note,
            "vis_info": vis_info,
            "wind": (wdir, wspd, wgst, wraw),
            "sig_wx": seg_sig_wx,
            "has_nsw": "NSW" in seg["tokens"] or "CAVOK" in seg["tokens"],
            "raw": " ".join(seg["tokens"]),
        })

    return {
        "raw": clean,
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
    prev_ceil = base["ceil_ft"] if base["ceil_ft"] is not None else 99999
    prev_vis = base["vis_info"]["effective_vis_m"] if base["vis_info"]["effective_vis_m"] is not None else 10000
    prev_rvr_map = dict(base["vis_info"]["rvr_by_rwy"])
    prev_wind = base["wind"]
    prev_sig_wx = list(base.get("sig_wx", []))
    active_notes = [f"BASE({base['raw']})"]

    for seg in segs[1:]:
        if seg["type"] == "FM" and seg["start"] <= hour_start:
            if seg["ceil_ft"] is not None:
                prev_ceil = seg["ceil_ft"]
            if seg["vis_info"]["effective_vis_m"] is not None:
                prev_vis = seg["vis_info"]["effective_vis_m"]
            prev_rvr_map = dict(seg["vis_info"]["rvr_by_rwy"])
            if seg["wind"][3] != "N/A":
                prev_wind = seg["wind"]
            prev_sig_wx = list(seg.get("sig_wx", []))
            active_notes = [f"FM {seg['start'].strftime('%H:%MZ')}({seg['raw']})"]

        elif seg["type"] == "BECMG" and seg["end"] <= hour_start:
            if seg["ceil_ft"] is not None:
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
    active_sig_wx = list(prev_sig_wx)

    for seg in segs[1:]:
        if seg["type"] == "FM":
            if hour_start < seg["start"] < hour_end:
                if seg["ceil_ft"] is not None:
                    worst_ceil = min(worst_ceil, seg["ceil_ft"])
                if seg["vis_info"]["effective_vis_m"] is not None:
                    worst_vis = min(worst_vis, seg["vis_info"]["effective_vis_m"])
                for r, val in seg["vis_info"]["rvr_by_rwy"].items():
                    worst_rvr_map[r] = min(worst_rvr_map.get(r, 999999), val)
                for wx_t in seg.get("sig_wx", []):
                    if wx_t not in active_sig_wx:
                        active_sig_wx.append(wx_t)
                active_notes.append(f"FM_MID({seg['raw']})")
            continue

        if seg["start"] < hour_end and seg["end"] > hour_start:
            for wx_t in seg.get("sig_wx", []):
                if wx_t not in active_sig_wx:
                    active_sig_wx.append(wx_t)
            if seg["ceil_ft"] is not None:
                worst_ceil = min(worst_ceil, seg["ceil_ft"])
            if seg["vis_info"]["effective_vis_m"] is not None:
                worst_vis = min(worst_vis, seg["vis_info"]["effective_vis_m"])
            for r, val in seg["vis_info"]["rvr_by_rwy"].items():
                worst_rvr_map[r] = min(worst_rvr_map.get(r, 999999), val)
            if seg["wind"][3] != "N/A":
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
        "sig_wx": active_sig_wx,
        "notes": " + ".join(active_notes),
    }


# ==============================================================================
# SNOWTAM PARSER
# ==============================================================================
def parse_snowtam_text(raw_text: str, ref_utc: datetime.datetime) -> List[Dict[str, Any]]:
    if not raw_text:
        return []

    alerts = []
    blocks = re.split(r"(?=[A-Z]\d{4}/\d{2}|SNOWTAM)", raw_text.upper())
    for blk in blocks:
        blk = blk.strip()
        if not blk:
            continue

        reasons = []
        if re.search(r"(WET\s+)?ICE", blk):
            reasons.append("ICE rilevato")
        if re.search(r"COMPACTED\s+SNOW", blk):
            reasons.append("COMPACTED SNOW rilevato")
        if re.search(r"STANDING\s+WATER", blk):
            reasons.append("STANDING WATER rilevato")

        for dm in re.finditer(r"(\d{1,3})\s*MM", blk):
            depth_mm = int(dm.group(1))
            if depth_mm > 3:
                reasons.append(f"Contaminante > 3mm ({depth_mm}mm)")

        if not reasons:
            continue

        valid_from = None
        valid_to = None
        mb = re.search(r"B\)\s*(\d{10})", blk)
        mc = re.search(r"C\)\s*(\d{10}|PERM)", blk)
        if mb:
            s = mb.group(1)
            valid_from = datetime.datetime(2000 + int(s[0:2]), int(s[2:4]), int(s[4:6]), int(s[6:8]), int(s[8:10]), tzinfo=datetime.timezone.utc)
        if mc:
            if mc.group(1) == "PERM":
                valid_to = ref_utc + datetime.timedelta(days=365)
            else:
                s = mc.group(1)
                valid_to = datetime.datetime(2000 + int(s[0:2]), int(s[2:4]), int(s[4:6]), int(s[6:8]), int(s[8:10]), tzinfo=datetime.timezone.utc)

        if not valid_from:
            mt = re.search(r"(\d{2})(\d{2})(\d{2})(\d{2})", blk)
            if mt:
                try:
                    valid_from = datetime.datetime(ref_utc.year, int(mt.group(1)), int(mt.group(2)), int(mt.group(3)), int(mt.group(4)), tzinfo=datetime.timezone.utc)
                    valid_to = valid_from + datetime.timedelta(hours=8)
                except ValueError:
                    pass

        if not valid_from:
            valid_from = ref_utc - datetime.timedelta(hours=1)
        if not valid_to:
            valid_to = valid_from + datetime.timedelta(hours=8)

        alerts.append({
            "reasons": list(dict.fromkeys(reasons)),
            "valid_from": valid_from,
            "valid_to": valid_to,
            "valid_str": f"{valid_from.strftime('%d/%m %H:%MZ')} -> {valid_to.strftime('%d/%m %H:%MZ')}",
            "raw": blk[:400],
        })

    return alerts


# ==============================================================================
# FAST NON-BLOCKING LIVE FETCHERS (CONCURRENT + SHORT TIMEOUTS)
# ==============================================================================
def _wininet_request(
    url: str,
    method: str = "GET",
    post_data: Optional[str] = None,
    headers_dict: Optional[Dict[str, str]] = None,
) -> str:
    """
    Esegue una richiesta HTTP/HTTPS su Windows tramite wininet.dll in memoria,
    ereditando automaticamente configurazione proxy/PAC e autenticazione Windows.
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

    INTERNET_OPEN_TYPE_PRECONFIG = 0
    INTERNET_FLAG_RELOAD = 0x80000000
    INTERNET_FLAG_NO_CACHE_WRITE = 0x04000000
    INTERNET_FLAG_SECURE = 0x00800000
    INTERNET_FLAG_IGNORE_CERT_CN_INVALID = 0x00001000
    INTERNET_FLAG_IGNORE_CERT_DATE_INVALID = 0x00002000

    flags = (
        INTERNET_FLAG_RELOAD
        | INTERNET_FLAG_NO_CACHE_WRITE
        | INTERNET_FLAG_IGNORE_CERT_CN_INVALID
        | INTERNET_FLAG_IGNORE_CERT_DATE_INVALID
    )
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
            # Supporto POST nativo tramite InternetConnectW + HttpOpenRequestW + HttpSendRequestW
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
    errors = []

    if sys.platform.startswith("win"):
        try:
            out = _wininet_request(url, method=method, post_data=post_data, headers_dict=headers_dict)
            if out and out.strip():
                return out.strip()
        except Exception as e:
            errors.append(f"wininet: {e}")

    try:
        if method.upper() == "POST":
            r = requests.post(url, data=post_data, headers=headers_dict, timeout=timeout)
        else:
            r = requests.get(url, headers=headers_dict, timeout=timeout)
        r.raise_for_status()
        return r.text.strip()
    except Exception as e:
        errors.append(f"requests: {e}")
        raise RuntimeError(" | ".join(errors))


# ==============================================================================
# FAST NON-BLOCKING LIVE FETCHERS (CONCURRENT + SHORT TIMEOUTS)
# ==============================================================================
def fetch_live_metar_taf(icaos: List[str]) -> Dict[str, Dict[str, Optional[str]]]:
    results: Dict[str, Dict[str, Optional[str]]] = {
        icao: {"metar": None, "taf": None, "source": "None", "error": None} for icao in icaos
    }
    if not icaos:
        return results

    ids_param = ",".join(icaos)
    headers = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"}

    def _get_metars():
        txt = _fetch_text_resilient(
            f"https://aviationweather.gov/api/data/metar?ids={ids_param}&format=raw",
            headers_dict=headers,
            timeout=8,
        )
        if txt:
            for line in txt.splitlines():
                line = line.strip()
                for icao in icaos:
                    if line.startswith(icao + " ") or line.startswith("METAR " + icao + " ") or line.startswith("SPECI " + icao + " "):
                        results[icao]["metar"] = line
                        results[icao]["source"] = "aviationweather.gov"
                        results[icao]["error"] = None

    def _get_tafs():
        txt = _fetch_text_resilient(
            f"https://aviationweather.gov/api/data/taf?ids={ids_param}&format=raw",
            headers_dict=headers,
            timeout=8,
        )
        if txt:
            blocks = re.split(r"\n(?=TAF\s+|(?:" + "|".join(icaos) + r")\s+)", txt)
            for blk in blocks:
                flat = re.sub(r"\s+", " ", blk.strip())
                for icao in icaos:
                    if re.search(rf" {icao} ", flat[:15]):
                        results[icao]["taf"] = flat

    with ThreadPoolExecutor(max_workers=2) as pool:
        futs = [pool.submit(_get_metars), pool.submit(_get_tafs)]
        for fut in as_completed(futs, timeout=12):
            try:
                fut.result()
            except Exception as e:
                for icao in icaos:
                    prev = results[icao]["error"] or ""
                    results[icao]["error"] = (prev + f" {e}").strip()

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
                    lines = [l.strip() for l in txt_m.splitlines() if l.strip()]
                    if lines:
                        results[icao]["metar"] = lines[-1]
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
                    lines = [l.strip() for l in txt_t.splitlines() if l.strip()]
                    if len(lines) >= 2:
                        results[icao]["taf"] = " ".join(lines[1:])
                except Exception:
                    pass

        with ThreadPoolExecutor(max_workers=6) as pool:
            futs = [pool.submit(_tgftp_one, i) for i in missing_icaos]
            for fut in as_completed(futs, timeout=10):
                try:
                    fut.result()
                except Exception:
                    pass

    return results


_AUTOROUTER_TOKEN_CACHE: Dict[str, Any] = {"token": None, "expires_at": 0.0}


def _load_autorouter_creds() -> Tuple[Optional[str], Optional[str]]:
    import os, json
    user = os.environ.get("AUTOROUTER_USER", "").strip()
    pwd = os.environ.get("AUTOROUTER_PASS", "").strip()
    if user and pwd:
        return user, pwd
    for cfg_name in ("autorouter_config.json",):
        if os.path.exists(cfg_name):
            try:
                with open(cfg_name, "r", encoding="utf-8") as cf:
                    d = json.load(cf)
                u = str(d.get("username") or d.get("email") or "").strip()
                p = str(d.get("password") or "").strip()
                if u and p:
                    return u, p
            except Exception:
                pass
    return None, None


def _get_autorouter_token() -> Optional[str]:
    import time, json
    from urllib.parse import urlencode

    now = time.monotonic()
    if _AUTOROUTER_TOKEN_CACHE["token"] and now < _AUTOROUTER_TOKEN_CACHE["expires_at"] - 60:
        return _AUTOROUTER_TOKEN_CACHE["token"]

    user, pwd = _load_autorouter_creds()
    if not user or not pwd:
        return None

    body = urlencode({
        "grant_type": "client_credentials",
        "client_id": user,
        "client_secret": pwd,
    })
    raw = _fetch_text_resilient(
        "https://api.autorouter.aero/v1.0/oauth2/token",
        method="POST",
        post_data=body,
        headers_dict={
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
            "Content-Type": "application/x-www-form-urlencoded",
            "Accept": "application/json",
        },
        timeout=8,
    )
    data = json.loads(raw)
    tok = data.get("access_token")
    exp = int(data.get("expires_in", 3600))
    if tok:
        _AUTOROUTER_TOKEN_CACHE["token"] = tok
        _AUTOROUTER_TOKEN_CACHE["expires_at"] = now + exp
    return tok


def fetch_live_snowtams(icaos: List[str]) -> Dict[str, Dict[str, Any]]:
    out: Dict[str, Dict[str, Any]] = {
        icao: {"raw_snowtams": [], "status": "UNAVAILABLE", "note": "Verifica manuale / EAD"} for icao in icaos
    }
    if not icaos:
        return out

    import json
    from urllib.parse import quote

    SNOW_KEYWORDS = ("SNOWTAM", "QMR", "COMPACTED SNOW", "STANDING WATER", "WET ICE", "ICE", "SLUSH", "RUNWAY CONDITION", "RCR")

    def _is_snow_msg(msg: str) -> bool:
        u = msg.upper()
        return any(k in u for k in SNOW_KEYWORDS)

    # Obtain Autorouter OAuth2 token once for all airports (if configured)
    token = None
    try:
        token = _get_autorouter_token()
    except Exception as e:
        print(f"[SNOWTAM_ERR] Autorouter OAuth2 login fallito: {type(e).__name__}: {e}", flush=True)

    if not token:
        print("[SNOWTAM_INFO] Credenziali Autorouter non configurate (crea 'autorouter_config.json' con email/password gratuiti di autorouter.aero per abilitare gli SNOWTAM EAD live).", flush=True)
        for icao in icaos:
            out[icao]["status"] = "OFFLINE"
            out[icao]["note"] = "Configura autorouter_config.json o usa Override"
        return out

    def _query_one(icao: str):
        try:
            itemas_q = quote(f'["{icao}"]')
            url_ar = f"https://api.autorouter.aero/v1.0/notam?itemas={itemas_q}&offset=0&limit=50"
            raw_ar = _fetch_text_resilient(
                url_ar,
                method="GET",
                headers_dict={
                    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
                    "Accept": "application/json",
                    "Authorization": f"Bearer {token}",
                },
                timeout=8,
            )
            data_ar = json.loads(raw_ar)
            rows = data_ar.get("rows", []) if isinstance(data_ar, dict) else (data_ar if isinstance(data_ar, list) else [])
            snowtams = []
            for item in rows:
                if isinstance(item, dict):
                    parts = [
                        str(item.get("series", "") or ""),
                        str(item.get("number", "") or ""),
                        str(item.get("iteme", "") or ""),
                        str(item.get("raw", "") or ""),
                    ]
                    msg = " ".join(p for p in parts if p).upper()
                else:
                    msg = str(item).upper()
                if _is_snow_msg(msg):
                    snowtams.append(msg)
            out[icao]["raw_snowtams"] = snowtams
            out[icao]["status"] = "OK"
            out[icao]["note"] = f"{len(snowtams)} SNOWTAM/Contam (EAD)" if snowtams else "Nessun SNOWTAM (EAD)"
            print(f"[SNOWTAM] {icao}: AUTOROUTER_EAD OK (tot_notam={len(rows)}, snow={len(snowtams)})", flush=True)
        except Exception as e:
            out[icao]["status"] = "OFFLINE"
            out[icao]["note"] = "Feed EAD non disp. (usa Override)"
            print(f"[SNOWTAM_ERR] {icao}: AUTOROUTER: {type(e).__name__}: {str(e)[:140]}", flush=True)

    with ThreadPoolExecutor(max_workers=6) as pool:
        futs = [pool.submit(_query_one, i) for i in icaos]
        for fut in as_completed(futs, timeout=16):
            try:
                fut.result()
            except Exception as e:
                print(f"[SNOWTAM_ERR] Thread timeout/err: {e}", flush=True)

    return out
