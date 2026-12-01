import html
import streamlit as st
import app as core

st.set_page_config(
    page_title="D.I.V.E.R.T. by Woody",
    layout="wide",
    initial_sidebar_state="collapsed",
)

# Stile dark cockpit coerente con il tuo index.html
st.markdown(
    """
    <style>
      .stApp { background-color: #0b111e; color: #e6edf7; }
      .block-container { padding-top: 1.2rem; padding-bottom: 1.5rem; max-width: 100%; }
      .alert-pri0 {
        background: #450a0a; border: 2px solid #ef4444; color: #fecaca;
        padding: 10px 14px; border-radius: 8px; font-weight: 800; margin-bottom: 10px;
        text-align: center; letter-spacing: 0.5px;
      }
      .cockpit-tbl { width: 100%; border-collapse: collapse; font-size: 0.78rem; background: #131c2e; border-radius: 8px; overflow: hidden; }
      .cockpit-tbl th { text-align: left; color: #8b9bb4; padding: 6px 8px; border-bottom: 1px solid #26344e; font-size: 0.72rem; text-transform: uppercase; }
      .cockpit-tbl td { padding: 5px 8px; border-bottom: 1px solid rgba(38,52,78,0.45); white-space: nowrap; vertical-align: middle; }
      .pri0-row { background: rgba(14,165,233,0.14); border-left: 4px solid #38bdf8; }
      .divider-row td { background: #0b111e; color: #8b9bb4; font-weight: 800; font-size: 0.7rem; padding: 6px 8px; letter-spacing: 0.7px; }
      .icao-tag { font-weight: 900; padding: 2px 7px; border-radius: 4px; display: inline-block; }
      .st-ok { background: rgba(5,150,105,0.28); color: #6ee7b7; border: 1px solid #10b981; }
      .st-yellow { background: rgba(217,119,6,0.28); color: #fde68a; border: 1px solid #f59e0b; }
      .st-dest-ok { background: rgba(14,165,233,0.25); color: #7dd3fc; border: 1px solid #0ea5e9; }
      .st-dest-warn { background: rgba(168,85,247,0.25); color: #e9d5ff; border: 1px solid #a855f7; }
      .st-nok { background: rgba(220,38,38,0.28); color: #fca5a5; border: 1px solid #ef4444; }
      .bar24 { display: grid; grid-template-columns: repeat(24, minmax(18px, 1fr)); gap: 2px; min-width: 440px; }
      .cell { height: 22px; border-radius: 3px; font-size: 0.68rem; font-weight: 800; display: flex; align-items: center; justify-content: center; color: #fff; cursor: help; }
      .cell-big { height: 34px; font-size: 0.78rem; }
      .c-OK { background: #059669; }
      .c-DEST_OK { background: #0284c7; }
      .c-DEST_WARN { background: #7c3aed; }
      .c-YELLOW { background: #d97706; }
      .c-NOT_OK { background: #dc2626; }
      .c-NO_DATA { background: #334155; color: #cbd5e1; }
      .sigwx { background: rgba(245,158,11,0.22); border: 1px solid #f59e0b; color: #fde68a; padding: 1px 6px; border-radius: 4px; font-size: 0.7rem; font-weight: 700; margin-right: 4px; }
      .sigwx-now { background: rgba(239,68,68,0.26); border: 1px solid #f87171; color: #fecaca; }
      .raw-box { background: #0e1626; border: 1px solid #26344e; border-radius: 7px; padding: 10px 12px; font-family: monospace; font-size: 0.78rem; color: #cbd5e1; margin: 8px 0 12px; }
      .badge-chip { background: #1e293b; border: 1px solid #334155; color: #e2e8f0; padding: 3px 8px; border-radius: 5px; font-size: 0.75rem; font-weight: 700; margin-right: 6px; display: inline-block; }
    </style>
    """,
    unsafe_allow_html=True,
)


def _status_cls(status: str, is_pri_zero: bool) -> str:
    if is_pri_zero:
        if status == "OK":
            return "st-dest-ok"
        if status == "YELLOW":
            return "st-dest-warn"
        return "st-nok"
    if status == "OK":
        return "st-ok"
    if status == "YELLOW":
        return "st-yellow"
    return "st-nok"


def _cell_cls(status: str, is_pri_zero: bool) -> str:
    if is_pri_zero:
        if status == "OK":
            return "DEST_OK"
        if status == "YELLOW":
            return "DEST_WARN"
    return status


def _render_bar24(slots: list, is_pri_zero: bool, big: bool = False) -> str:
    extra = " cell-big" if big else ""
    cells = []
    for s in slots:
        cls = _cell_cls(s["status"], is_pri_zero)
        tip = (
            f"{s['day_label']} {s['hour_label']}Z | {s.get('cond_label', s['status'])}\n"
            f"Ceil: {s.get('ceil_str', 'N.A.')} | Vis: {s.get('vis_str', 'N.A.')}\n"
            f"Wind: {s.get('wind_tot', 'N/D')} | {s.get('hw_tw', 'N/D')} | XW: {s.get('xw', 'N/D')}\n"
            f"{s.get('cond_reason', '')}"
        )
        cells.append(
            f'<div class="cell c-{cls}{extra}" title="{html.escape(tip)}">{s["hour_label"][:2]}</div>'
        )
    return f'<div class="bar24">{"".join(cells)}</div>'


@st.fragment(run_every=30)
def render_dashboard():
    force_dl = st.session_state.pop("force_download", False)
    data = core.build_full_assessment(force_download=force_dl)

    if data.get("pri_zero_not_ok"):
        st.markdown(
            f'<div class="alert-pri0">⚠️ ALLERTA DESTINAZIONE ({data.get("pri_zero_icao")}): NON ATTERRABILE ORA</div>',
            unsafe_allow_html=True,
        )

    # TOP BAR
    c1, c2, c3, c4 = st.columns([2.5, 2.5, 1.3, 2.7])
    with c1:
        st.markdown("### D.I.V.E.R.T. `by Woody`")
    with c2:
        st.caption(
            f"Auto-check: **5m** (prossimo in {data['next_refresh_in_sec']}s) • Fetch: **{data['last_internet_fetch_utc']}**"
        )
    with c3:
        if st.button("🔄 Forza Download", use_container_width=True):
            st.session_state["force_download"] = True
            st.rerun()
    with c4:
        rec_st = data["recommended_alt_status"]
        rec_txt = data["best_alternate_now"]
        if rec_st == "GREEN":
            st.success(f"**RECOMMENDED ALT:** {rec_txt}")
        elif rec_st == "YELLOW":
            st.warning(f"**RECOMMENDED ALT (SMA 15):** {rec_txt}")
        else:
            st.error("**RECOMMENDED ALT:** NESSUNO")

    airports = data.get("airports", [])
    if not airports:
        st.error(f"Nessun aeroporto caricato da `{data.get('excel_path')}`.")
        return

    # COCKPIT TABLE
    rows_html = []
    for apt in airports:
        tr_cls = "pri0-row" if apt["is_pri_zero"] else ""
        icao_cls = _status_cls(apt["current_status"], apt["is_pri_zero"])
        metar_str = (
            f"{apt['metar']['obs_time_str'][11:]} ({apt['metar']['age_min']}m)"
            if apt["metar"]
            else "N.A."
        )
        taf_str = (
            apt["taf"]["issue_time_str"][11:]
            if apt["taf"] and apt["taf"].get("issue_time_str") != "N/A"
            else "N.A."
        )
        snow_str = apt["snowtam_ui_state"]
        sig_html = "—"
        if apt["sig_wx_events"]:
            sig_html = "".join(
                f'<span class="sigwx {"sigwx-now" if ev["when"] == "ORA" else ""}">{html.escape(ev["wx"])} ({ev["when"]})</span>'
                for ev in apt["sig_wx_events"]
            )
        flags = []
        if apt["als_out"]:
            flags.append("ALS")
        if apt["disabled_procs"]:
            flags.append("ATC")
        pri_lbl = apt["priority_label"] + (f" [{','.join(flags)}]" if flags else "")

        rows_html.append(
            f'<tr class="{tr_cls}">'
            f"<td><strong>{html.escape(pri_lbl)}</strong></td>"
            f'<td><span class="icao-tag {icao_cls}">{apt["icao"]}</span></td>'
            f"<td>{html.escape(metar_str)}</td>"
            f"<td>{html.escape(taf_str)}</td>"
            f"<td><code>{html.escape(apt['cur_ceiling_str'])}</code></td>"
            f"<td><code>{html.escape(apt['cur_vis_str'])}</code></td>"
            f"<td>{html.escape(snow_str)}</td>"
            f"<td>{sig_html}</td>"
            f"<td>{_render_bar24(apt['apt_slots'], apt['is_pri_zero'])}</td>"
            f"</tr>"
        )
        if apt["is_pri_zero"]:
            rows_html.append(
                '<tr class="divider-row"><td colspan="9">ALTERNATI (IN ORDINE DI PRIORITÀ) — 🟢 SMA 30 (1 Alt) | 🟡 SMA 15 (2 Alt) | 🔴 Non Agibile</td></tr>'
            )

    table_html = (
        '<div style="overflow-x:auto; margin-bottom:14px;">'
        '<table class="cockpit-tbl"><thead><tr>'
        "<th>PRI</th><th>ICAO</th><th>METAR</th><th>TAF</th><th>CEILING ORA</th>"
        "<th>VISIBILITÀ ORA</th><th>SNOWTAM</th><th>SIG WX</th><th>PROFILO 24H (Z)</th>"
        f'</tr></thead><tbody>{"".join(rows_html)}</tbody></table></div>'
    )
    st.markdown(table_html, unsafe_allow_html=True)

    # SELETTORE AEROPORTO PER DETTAGLIO
    icaos = [a["icao"] for a in airports]
    selected_icao = st.radio(
        "Seleziona aeroporto per i dettagli:",
        icaos,
        horizontal=True,
        key="selected_icao",
    )
    apt = next(a for a in airports if a["icao"] == selected_icao)

    # HEADER DETTAGLIO + CONTROLLI
    d1, d2 = st.columns([3.5, 1.5])
    with d1:
        tdf_txt = f'<span class="badge-chip">TDF: {apt["tdf"]}</span>' if apt["tdf"] is not None else ""
        st.markdown(
            f'<span class="icao-tag {_status_cls(apt["current_status"], apt["is_pri_zero"])}">{apt["icao"]}</span> '
            f'<span class="badge-chip">{apt["until_badge"]}</span>'
            f"{tdf_txt}"
            f'<span class="badge-chip">VAR: {apt["var_mag"]}</span>'
            f'<span class="badge-chip">{apt["day_night_label"]}</span>'
            f'<span class="badge-chip">{apt["cur_tot_wind_str"]} | {apt["cur_xwind_str"]} | {apt["cur_rwy_wind_str"]}</span>',
            unsafe_allow_html=True,
        )
    with d2:
        als_lbl = "⚠️ ALS OUT: ATTIVO" if apt["als_out"] else "Simula ALS OUT"
        if st.button(als_lbl, key=f"als_{apt['icao']}", use_container_width=True):
            with core.STATE_LOCK:
                core.SHARED_ALS_BY_AIRPORT[apt["icao"]] = not core.SHARED_ALS_BY_AIRPORT.get(apt["icao"], False)
            st.rerun()

    # RAW METAR / TAF / SNOWTAM
    raw_met