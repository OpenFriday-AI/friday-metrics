#!/usr/bin/env python3
"""
Friday Metrics & Trajectory Dashboard (Streamlit + DuckDB)
Phase 1: Reads local RunLedger outputs (`metrics.json` and `trajectory.jsonl`).
"""

import json
import os
from pathlib import Path
from typing import Any, Dict, List, Optional

import duckdb
import pandas as pd
import plotly.express as px
import plotly.graph_objects as go
import streamlit as st

HERE = Path(__file__).resolve().parent


def _read_dotenv_var(key: str) -> Optional[str]:
    env_path = HERE / ".env"
    if not env_path.is_file():
        return None
    for raw_line in env_path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        if k.strip() == key:
            val = v.strip().strip('"').strip("'")
            return val or None
    return None


def _resolve_openfriday_runs_dir() -> Path:
    env_dir = os.environ.get("OPENFRIDAY_DIR") or _read_dotenv_var("OPENFRIDAY_DIR")
    candidates: List[Path] = []
    if env_dir:
        candidates.append(Path(env_dir).expanduser())
    candidates.extend([
        HERE.parent / "OpenFriday",
        Path.home() / "OpenFriday",
        HERE.parent / "Jarvis",
    ])
    for cand in candidates:
        if cand.is_dir():
            return cand.resolve() / "logs" / "daily_20_runs"
    return HERE.parent / "OpenFriday" / "logs" / "daily_20_runs"


_ENV_DIRS = (os.environ.get("FRIDAY_METRICS_DIRS") or _read_dotenv_var("FRIDAY_METRICS_DIRS") or "").strip()
DEFAULT_RUNS_DIRS = (
    [Path(p).expanduser() for p in _ENV_DIRS.split(os.pathsep) if p.strip()]
    if _ENV_DIRS
    else [
        _resolve_openfriday_runs_dir(),
        Path.home() / ".friday" / "runs",
    ]
)

st.set_page_config(
    page_title="Friday Metrics & Trajectory Dashboard",
    page_icon="📊",
    layout="wide",
    initial_sidebar_state="expanded",
)

PALETTE = {
    "primary": "#2563eb",
    "cyan": "#0891b2",
    "violet": "#7c3aed",
    "emerald": "#059669",
    "amber": "#d97706",
    "rose": "#e11d48",
    "slate": "#64748b",
}


def apply_theme(is_light: bool) -> Dict[str, str]:
    if is_light:
        theme = {
            "bg": "#f8fafc",
            "sidebar": "#ffffff",
            "card": "#ffffff",
            "card_alt": "#f1f5f9",
            "border": "#e2e8f0",
            "text": "#0f172a",
            "muted": "#64748b",
            "grid": "rgba(15, 23, 42, 0.08)",
            "plotly_template": "plotly_white",
            "shadow": "0 1px 3px rgba(15, 23, 42, 0.06)",
        }
    else:
        theme = {
            "bg": "#0b0f17",
            "sidebar": "#101622",
            "card": "#131b2b",
            "card_alt": "#192338",
            "border": "#243047",
            "text": "#e6edf7",
            "muted": "#94a3b8",
            "grid": "rgba(255, 255, 255, 0.08)",
            "plotly_template": "plotly_dark",
            "shadow": "0 1px 3px rgba(0, 0, 0, 0.35)",
        }

    st.markdown(
        f"""
        <style>
          header[data-testid="stHeader"] {{
            background-color: {theme["bg"]};
            border-bottom: 1px solid {theme["border"]};
          }}
          .stApp {{
            background-color: {theme["bg"]};
            color: {theme["text"]};
          }}
          section[data-testid="stSidebar"] {{
            background-color: {theme["sidebar"]};
            border-right: 1px solid {theme["border"]};
          }}
          section[data-testid="stSidebar"] label,
          section[data-testid="stSidebar"] p,
          section[data-testid="stSidebar"] h2,
          section[data-testid="stSidebar"] h3,
          section[data-testid="stSidebar"] span {{
            color: {theme["text"]};
          }}
          section[data-testid="stSidebar"] textarea,
          section[data-testid="stSidebar"] input,
          section[data-testid="stSidebar"] [data-baseweb="select"] > div,
          section[data-testid="stSidebar"] button[kind="secondary"] {{
            background-color: {theme["card_alt"]} !important;
            color: {theme["text"]} !important;
            border-color: {theme["border"]} !important;
          }}
          code {{
            background-color: {theme["card_alt"]} !important;
            color: {theme["text"]} !important;
            padding: 2px 6px;
            border-radius: 5px;
            border: 1px solid {theme["border"]};
          }}
          .block-container {{
            padding-top: 3.4rem;
            padding-bottom: 2.5rem;
            max-width: 1440px;
          }}
          .hero-wrap {{
            display: flex;
            flex-wrap: wrap;
            justify-content: space-between;
            align-items: center;
            gap: 12px;
            margin-bottom: 1.1rem;
            padding-bottom: 0.9rem;
            border-bottom: 1px solid {theme["border"]};
          }}
          .hero-title {{
            font-size: 1.65rem;
            font-weight: 700;
            letter-spacing: -0.02em;
            margin: 0;
            color: {theme["text"]};
          }}
          .hero-sub {{
            font-size: 0.88rem;
            color: {theme["muted"]};
            margin-top: 2px;
          }}
          .kpi-card {{
            background: {theme["card"]};
            border: 1px solid {theme["border"]};
            border-radius: 12px;
            padding: 14px 16px;
            box-shadow: {theme["shadow"]};
            height: 100%;
          }}
          .kpi-label {{
            font-size: 0.72rem;
            font-weight: 600;
            text-transform: uppercase;
            letter-spacing: 0.05em;
            color: {theme["muted"]};
          }}
          .kpi-value {{
            font-size: 1.55rem;
            font-weight: 700;
            margin-top: 4px;
            color: {theme["text"]};
            line-height: 1.2;
          }}
          .kpi-sub {{
            font-size: 0.78rem;
            color: {theme["muted"]};
            margin-top: 4px;
          }}
          .pill {{
            display: inline-block;
            padding: 3px 10px;
            border-radius: 999px;
            font-size: 0.75rem;
            font-weight: 600;
            background: {theme["card_alt"]};
            border: 1px solid {theme["border"]};
            color: {theme["text"]};
            margin-right: 6px;
            margin-bottom: 6px;
          }}
          div[data-testid="stVerticalBlockBorderWrapper"] {{
            background: {theme["card"]};
            border-color: {theme["border"]};
            border-radius: 12px;
            box-shadow: {theme["shadow"]};
          }}
          button[data-baseweb="tab"] {{
            font-weight: 600;
          }}
        </style>
        """,
        unsafe_allow_html=True,
    )
    return theme


def _safe_load_json(path: Path) -> Optional[Dict[str, Any]]:
    try:
        with path.open("r", encoding="utf-8") as fh:
            data = json.load(fh)
        return data if isinstance(data, dict) else None
    except Exception:
        return None


@st.cache_data(ttl=15)
def load_runs(runs_dirs_str: tuple[str, ...]) -> pd.DataFrame:
    rows: List[Dict[str, Any]] = []
    seen = set()
    for d_str in runs_dirs_str:
        base = Path(d_str).expanduser()
        if not base.exists():
            continue
        for metrics_file in sorted(base.rglob("metrics.json")):
            resolved = metrics_file.resolve()
            if resolved in seen:
                continue
            seen.add(resolved)
            data = _safe_load_json(resolved)
            if not data:
                continue

            run_dir = resolved.parent
            traj_file = run_dir / "trajectory.jsonl"
            rel_parts = resolved.relative_to(base.resolve()).parts
            session_id = rel_parts[0] if len(rel_parts) >= 3 else "default"

            prov = data.get("provenance") or {}
            task = data.get("task") or {}
            tok = data.get("tokens") or {}
            tools = data.get("tools") or {}

            rows.append({
                "session_id": session_id,
                "task_name": run_dir.name,
                "run_id": task.get("run_id") or run_dir.name,
                "metrics_path": str(resolved),
                "has_trajectory": traj_file.is_file(),
                "trajectory_path": str(traj_file.resolve()) if traj_file.is_file() else None,
                "model_id": prov.get("model_id") or "unknown",
                "adapter_id": prov.get("adapter_id") or "base",
                "loop_depth": int(prov.get("loop_depth") or 1),
                "quantization": prov.get("quantization") or "none",
                "loop_cd": str(prov.get("loop_cd") or "off"),
                "prompt_hash": str(prov.get("prompt_hash") or "-"),
                "config_label": (
                    f"{prov.get('model_id') or 'unknown'} | "
                    f"{prov.get('adapter_id') or 'base'} | "
                    f"T={int(prov.get('loop_depth') or 1)} | "
                    f"{prov.get('quantization') or 'none'}"
                ),
                "category": task.get("category") or "other",
                "completed": bool(task.get("completed", False)),
                "verified_pass": bool(task.get("verified_pass", False)),
                "failure_reason": task.get("failure_reason") or "none",
                "rounds": int(task.get("rounds") or 0),
                "wall_clock_sec": float(task.get("wall_clock_sec") or 0.0),
                "tokens_input": int(tok.get("input") or 0),
                "tokens_cache": int(tok.get("cache") or 0),
                "tokens_reasoning": int(tok.get("reasoning") or 0),
                "tokens_output": int(tok.get("output") or 0),
                "tokens_total": int(tok.get("total") or 0),
                "ttft_sec": float(tok.get("ttft_sec") or 0.0),
                "tokens_per_sec": float(tok.get("tokens_per_sec") or 0.0),
                "tools_cu": int(tools.get("computer_use") or 0),
                "tools_coding": int(tools.get("coding_terminal") or 0),
                "tools_other": int(tools.get("other_tools") or 0),
                "tool_errors": int(tools.get("tool_errors") or 0),
                "tool_retries": int(tools.get("tool_retries") or 0),
                "schema_parse_errors": int(tools.get("schema_parse_errors") or 0),
                "num_turns": _count_trajectory_turns(traj_file) if traj_file.is_file() else 0,
            })
    return pd.DataFrame(rows)


def _count_trajectory_turns(traj_path: Path) -> int:
    turns = 0
    try:
        with traj_path.open("r", encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                entry = json.loads(line)
                if isinstance(entry, dict):
                    turns += len(entry.get("messages") or [])
    except Exception:
        return 0
    return turns


def load_trajectory_entries(traj_path: str) -> List[Dict[str, Any]]:
    entries: List[Dict[str, Any]] = []
    p = Path(traj_path)
    if not p.is_file():
        return entries
    with p.open("r", encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if line:
                entries.append(json.loads(line))
    return entries


def _render_kpi_card(col: Any, label: str, value: str, sub: str, accent: str) -> None:
    col.markdown(
        f"""
        <div class="kpi-card" style="border-top: 3px solid {accent};">
          <div class="kpi-label">{label}</div>
          <div class="kpi-value">{value}</div>
          <div class="kpi-sub">{sub}</div>
        </div>
        """,
        unsafe_allow_html=True,
    )


def _style_figure(fig: go.Figure, theme: Dict[str, str], height: int = 360, bottom_margin: int = 60) -> go.Figure:
    fig.update_layout(
        template=theme["plotly_template"],
        paper_bgcolor="rgba(0,0,0,0)",
        plot_bgcolor="rgba(0,0,0,0)",
        font=dict(color=theme["text"], size=12),
        title=dict(font=dict(size=15, color=theme["text"])),
        legend=dict(font=dict(color=theme["text"], size=12)),
        height=height,
        margin=dict(t=56, b=bottom_margin, l=45, r=20),
        dragmode=False,
        xaxis=dict(
            showgrid=False,
            linecolor=theme["border"],
            tickfont=dict(color=theme["muted"]),
            title_font=dict(color=theme["text"]),
            fixedrange=True,
        ),
        yaxis=dict(
            gridcolor=theme["grid"],
            zeroline=False,
            tickfont=dict(color=theme["muted"]),
            title_font=dict(color=theme["text"]),
            fixedrange=True,
        ),
    )
    return fig


def main() -> None:
    with st.sidebar:
        st.subheader("Appearance")
        theme_mode = st.segmented_control("Theme", ["Light", "Dark"], default="Light")
        is_light = theme_mode != "Dark"
        theme = apply_theme(is_light)

        st.divider()
        st.subheader("Data Sources & Filters")
        custom_dirs = st.text_area(
            "Runs Directories (one per line)",
            value="\n".join(str(p) for p in DEFAULT_RUNS_DIRS),
            height=90,
        )
        if st.button("Refresh Data", width="stretch"):
            load_runs.clear()
            st.rerun()

        dirs_tuple = tuple(line.strip() for line in custom_dirs.splitlines() if line.strip())
        df = load_runs(dirs_tuple)

        if df.empty:
            st.warning("No `metrics.json` files found in the configured directories.")
            st.stop()

        sessions = sorted(df["session_id"].unique().tolist(), reverse=True)
        sel_sessions = st.multiselect("Sessions", sessions, default=sessions)

        configs = sorted(df["config_label"].unique().tolist())
        sel_configs = st.multiselect("Model / Adapter / Depth", configs, default=configs)

        categories = sorted(df["category"].unique().tolist())
        sel_cats = st.multiselect("Categories", categories, default=categories)

        status_filter = st.radio("Outcome", ["All", "Verified Pass", "Failed"], horizontal=True)

    filt = df[
        df["session_id"].isin(sel_sessions)
        & df["config_label"].isin(sel_configs)
        & df["category"].isin(sel_cats)
    ].copy()
    if status_filter == "Verified Pass":
        filt = filt[filt["verified_pass"]]
    elif status_filter == "Failed":
        filt = filt[~filt["verified_pass"]]

    st.markdown(
        f"""
        <div class="hero-wrap">
          <div>
            <div class="hero-title">Friday Metrics &amp; Trajectory Dashboard</div>
            <div class="hero-sub">Phase 1 Local Analytics &middot; DuckDB + Streamlit over <code>metrics.json</code> &amp; <code>trajectory.jsonl</code></div>
          </div>
          <div>
            <span class="pill">{len(filt)} runs shown</span>
            <span class="pill">{int(filt['has_trajectory'].sum())} saved chats</span>
          </div>
        </div>
        """,
        unsafe_allow_html=True,
    )

    if filt.empty:
        st.info("No runs match the current filters.")
        st.stop()

    total = len(filt)
    passed = int(filt["verified_pass"].sum())
    pass_pct = (passed / total * 100.0) if total else 0.0

    def _cat_kpi(cat: str) -> tuple[str, str]:
        sub = filt[filt["category"] == cat]
        if sub.empty:
            return "—", "0 tasks"
        ok = int(sub["verified_pass"].sum())
        return f"{(ok / len(sub) * 100.0):.1f}%", f"{ok}/{len(sub)} tasks"

    cu_val, cu_sub = _cat_kpi("computer_use")
    co_val, co_sub = _cat_kpi("coding")
    ot_val, ot_sub = _cat_kpi("other")

    comp_df = filt[filt["verified_pass"]]
    med_tok = int(comp_df["tokens_total"].median()) if not comp_df.empty else 0
    avg_pass_tok = int(comp_df["tokens_total"].mean()) if not comp_df.empty else 0
    p90_tok = int(comp_df["tokens_total"].quantile(0.9)) if not comp_df.empty else 0

    med_rounds = float(filt["rounds"].median())
    avg_rounds = float(filt["rounds"].mean())
    p90_rounds = float(filt["rounds"].quantile(0.9))
    total_retries = int(filt["tool_retries"].sum())
    total_tool_errs = int(filt["tool_errors"].sum())

    med_lat = float(filt["wall_clock_sec"].median())
    avg_lat = float(filt["wall_clock_sec"].mean())
    p90_lat = float(filt["wall_clock_sec"].quantile(0.9))
    med_ttft = float(filt["ttft_sec"].median())
    avg_ttft = float(filt["ttft_sec"].mean())
    med_tps = float(filt["tokens_per_sec"].median())

    total_saved_traj = int(filt["has_trajectory"].sum())
    clean_sft_traj = int((filt["has_trajectory"] & filt["verified_pass"]).sum())
    sft_pct_str = f"{(clean_sft_traj / total_saved_traj * 100.0):.1f}% clean verified" if total_saved_traj else "0 saved trajectories"

    k1, k2, k3, k4 = st.columns(4)
    _render_kpi_card(k1, "Overall Pass", f"{pass_pct:.1f}%", f"{passed}/{total} verified", PALETTE["emerald"])
    _render_kpi_card(k2, "Computer Use", cu_val, cu_sub, PALETTE["violet"])
    _render_kpi_card(k3, "Coding", co_val, co_sub, PALETTE["primary"])
    _render_kpi_card(k4, "Other", ot_val, ot_sub, PALETTE["cyan"])

    st.write("")
    k5, k6, k7, k8 = st.columns(4)
    _render_kpi_card(
        k5,
        "Tokens / Pass (Med · Avg)",
        f"{med_tok:,} · {avg_pass_tok:,}",
        f"p90: {p90_tok:,}",
        PALETTE["amber"],
    )
    _render_kpi_card(
        k6,
        "Rounds (Med · Avg)",
        f"{med_rounds:.1f} · {avg_rounds:.1f}",
        f"p90: {p90_rounds:.1f} · {total_retries} retries / {total_tool_errs} errs",
        PALETTE["primary"],
    )
    _render_kpi_card(
        k7,
        "Latency (Med · Avg)",
        f"{med_lat:.1f}s · {avg_lat:.1f}s",
        f"p90: {p90_lat:.1f}s · TTFT {med_ttft:.2f}/{avg_ttft:.2f}s · {med_tps:.1f} tok/s",
        PALETTE["slate"],
    )
    _render_kpi_card(
        k8,
        "SFT-Ready Traces",
        f"{clean_sft_traj}/{total_saved_traj}",
        sft_pct_str,
        PALETTE["emerald"],
    )

    st.write("")
    k9, k10, k11, k12 = st.columns(4)
    sum_total_tok = int(filt["tokens_total"].sum())
    sum_in_tok = int(filt["tokens_input"].sum())
    sum_cache_tok = int(filt["tokens_cache"].sum())
    sum_out_tok = int(filt["tokens_output"].sum())
    sum_reason_tok = int(filt["tokens_reasoning"].sum())
    sum_wall_s = float(filt["wall_clock_sec"].sum())
    sum_rounds = int(filt["rounds"].sum())
    avg_tok = int(sum_total_tok / total) if total else 0
    cache_hit_pct = (sum_cache_tok / (sum_in_tok + sum_cache_tok) * 100.0) if (sum_in_tok + sum_cache_tok) else 0.0
    mins, secs = divmod(int(sum_wall_s), 60)
    runtime_str = f"{mins}m {secs}s" if mins else f"{sum_wall_s:.1f}s"

    _render_kpi_card(k9, "Total Tokens (All)", f"{sum_total_tok:,}", f"avg: {avg_tok:,} / task", PALETTE["primary"])
    _render_kpi_card(k10, "Total Input & Cache", f"{sum_in_tok:,}", f"cache: {sum_cache_tok:,} ({cache_hit_pct:.1f}%)", PALETTE["cyan"])
    _render_kpi_card(k11, "Total Output & Reason", f"{sum_out_tok:,}", f"reasoning: {sum_reason_tok:,}", PALETTE["emerald"])
    _render_kpi_card(k12, "Total Runtime & Rounds", runtime_str, f"{sum_rounds:,} total rounds", PALETTE["slate"])

    st.write("")
    tab_overview, tab_compare, tab_chats, tab_v2 = st.tabs([
        "Overview & Breakdowns",
        "Before / After Comparison",
        "Runs & Chat History",
        "Friday Mode & Schema v2",
    ])

    plot_cfg = {"displayModeBar": False}

    with tab_overview:
        c1, c2 = st.columns(2)
        with c1:
            with st.container(border=True):
                cat_agg = duckdb.sql("""
                    SELECT category,
                           COUNT(*) AS total,
                           SUM(CASE WHEN verified_pass THEN 1 ELSE 0 END) AS passed,
                           ROUND(100.0 * SUM(CASE WHEN verified_pass THEN 1 ELSE 0 END) / COUNT(*), 1) AS pass_pct
                    FROM filt
                    GROUP BY category
                    ORDER BY category
                """).df()
                fig_cat = px.bar(
                    cat_agg,
                    x="category",
                    y="pass_pct",
                    text="pass_pct",
                    color="category",
                    color_discrete_map={
                        "computer_use": PALETTE["violet"],
                        "coding": PALETTE["primary"],
                        "other": PALETTE["cyan"],
                    },
                    title="Completion Rate (%) by Category",
                    labels={"pass_pct": "Pass %", "category": "Category"},
                )
                fig_cat.update_traces(texttemplate="%{text}%", textposition="outside", cliponaxis=False)
                _style_figure(fig_cat, theme, height=350, bottom_margin=50)
                fig_cat.update_layout(yaxis_range=[0, 118], showlegend=False)
                st.plotly_chart(fig_cat, width="stretch", config=plot_cfg)

        with c2:
            with st.container(border=True):
                if not comp_df.empty:
                    tok_gen_only = st.checkbox(
                        "Generated only (Reasoning & Output)",
                        value=False,
                        key="tok_gen_only",
                    )
                    tok_types = ["Reasoning", "Output"] if tok_gen_only else ["Input", "Cache", "Reasoning", "Output"]
                    col_map = {
                        "Input": "tokens_input",
                        "Cache": "tokens_cache",
                        "Reasoning": "tokens_reasoning",
                        "Output": "tokens_output",
                    }
                    tok_meds = pd.DataFrame({
                        "Token Type": tok_types,
                        "Median Tokens": [float(comp_df[col_map[t]].median()) for t in tok_types],
                        "Average Tokens": [float(comp_df[col_map[t]].mean()) for t in tok_types],
                        "p90 Tokens": [float(comp_df[col_map[t]].quantile(0.9)) for t in tok_types],
                    })
                    fig_tok = go.Figure(data=[
                        go.Bar(
                            name="Median",
                            x=tok_meds["Token Type"],
                            y=tok_meds["Median Tokens"],
                            text=[f"{int(round(v)):,}" for v in tok_meds["Median Tokens"]],
                            textposition="outside",
                            cliponaxis=False,
                            marker=dict(color=PALETTE["primary"], line=dict(width=0)),
                        ),
                        go.Bar(
                            name="Average",
                            x=tok_meds["Token Type"],
                            y=tok_meds["Average Tokens"],
                            text=[f"{int(round(v)):,}" for v in tok_meds["Average Tokens"]],
                            textposition="outside",
                            cliponaxis=False,
                            marker=dict(color=PALETTE["violet"], line=dict(width=0)),
                        ),
                        go.Bar(
                            name="p90",
                            x=tok_meds["Token Type"],
                            y=tok_meds["p90 Tokens"],
                            text=[f"{int(round(v)):,}" for v in tok_meds["p90 Tokens"]],
                            textposition="outside",
                            cliponaxis=False,
                            marker=dict(color=PALETTE["cyan"], line=dict(width=0)),
                        ),
                    ])
                    max_tok = max(1.0, float(tok_meds[["Median Tokens", "Average Tokens", "p90 Tokens"]].max().max()))
                    _style_figure(fig_tok, theme, height=350, bottom_margin=50)
                    fig_tok.update_layout(
                        barmode="group",
                        title="Token Breakdown (Completed: Median, Avg & p90)",
                        yaxis_range=[0, max_tok * 1.22],
                    )
                    st.plotly_chart(fig_tok, width="stretch", config=plot_cfg)
                else:
                    st.info("No completed tasks in current filter for token breakdown.")

        with st.container(border=True):
            tok_cat_hdr, tok_cat_ctrl, tok_cat_gen_col = st.columns([1.8, 1.8, 1.2])
            with tok_cat_hdr:
                st.subheader("Token Breakdown by Category")
            with tok_cat_ctrl:
                cat_tok_stat = st.radio(
                    "Aggregation",
                    options=["Median", "Average", "p90", "Total"],
                    horizontal=True,
                    key="cat_tok_stat",
                    label_visibility="collapsed",
                )
            with tok_cat_gen_col:
                cat_gen_only = st.checkbox(
                    "Generated only",
                    value=False,
                    key="cat_gen_only",
                )
            cat_tok_rows = []
            for cat_name, grp in filt.groupby("category"):
                if cat_tok_stat == "Median":
                    v_in = float(grp["tokens_input"].median())
                    v_ca = float(grp["tokens_cache"].median())
                    v_re = float(grp["tokens_reasoning"].median())
                    v_ou = float(grp["tokens_output"].median())
                elif cat_tok_stat == "Average":
                    v_in = float(grp["tokens_input"].mean())
                    v_ca = float(grp["tokens_cache"].mean())
                    v_re = float(grp["tokens_reasoning"].mean())
                    v_ou = float(grp["tokens_output"].mean())
                elif cat_tok_stat == "p90":
                    v_in = float(grp["tokens_input"].quantile(0.9))
                    v_ca = float(grp["tokens_cache"].quantile(0.9))
                    v_re = float(grp["tokens_reasoning"].quantile(0.9))
                    v_ou = float(grp["tokens_output"].quantile(0.9))
                else:
                    v_in = float(grp["tokens_input"].sum())
                    v_ca = float(grp["tokens_cache"].sum())
                    v_re = float(grp["tokens_reasoning"].sum())
                    v_ou = float(grp["tokens_output"].sum())
                cat_tok_rows.append({
                    "Category": cat_name,
                    "Runs": int(len(grp)),
                    "Input": v_in,
                    "Cache": v_ca,
                    "Reasoning": v_re,
                    "Output": v_ou,
                    "Med Total": int(round(float(grp["tokens_total"].median()))),
                    "Avg Total": int(round(float(grp["tokens_total"].mean()))),
                    "p90 Total": int(round(float(grp["tokens_total"].quantile(0.9)))),
                    "Sum Total": int(grp["tokens_total"].sum()),
                    "Sum Reason": int(grp["tokens_reasoning"].sum()),
                })
            cat_tok_df = pd.DataFrame(cat_tok_rows).sort_values("Category")
            ct_left, ct_right = st.columns([1.25, 1])
            with ct_left:
                cat_series = [
                    ("Reasoning", PALETTE["violet"]),
                    ("Output", PALETTE["emerald"]),
                ] if cat_gen_only else [
                    ("Input", PALETTE["primary"]),
                    ("Cache", PALETTE["cyan"]),
                    ("Reasoning", PALETTE["violet"]),
                    ("Output", PALETTE["emerald"]),
                ]
                active_cols = [name for name, _ in cat_series]
                max_cat_tok = max(1.0, float(cat_tok_df[active_cols].max().max()))
                fig_cat_tok = go.Figure(data=[
                    go.Bar(
                        name=col_name,
                        x=cat_tok_df["Category"],
                        y=cat_tok_df[col_name],
                        text=[f"{int(round(v)):,}" for v in cat_tok_df[col_name]],
                        textposition="outside",
                        cliponaxis=False,
                        marker=dict(color=color_hex, line=dict(width=0)),
                    )
                    for col_name, color_hex in cat_series
                ])
                _style_figure(fig_cat_tok, theme, height=340, bottom_margin=50)
                fig_cat_tok.update_layout(
                    barmode="group",
                    title=f"Tokens by Category ({cat_tok_stat})",
                    yaxis_range=[0, max_cat_tok * 1.22],
                )
                st.plotly_chart(fig_cat_tok, width="stretch", config=plot_cfg)
            with ct_right:
                st.dataframe(
                    cat_tok_df[[
                        "Category", "Runs", "Med Total", "Avg Total", "p90 Total", "Sum Reason", "Sum Total"
                    ]],
                    width="stretch",
                    hide_index=True,
                )

        c3, c4 = st.columns(2)
        with c3:
            with st.container(border=True):
                tool_totals = pd.DataFrame({
                    "Tool Bucket": ["Computer Use", "Coding / Terminal", "Other Tools", "Tool Errors", "Tool Retries", "Parse Errors"],
                    "Count": [
                        int(filt["tools_cu"].sum()),
                        int(filt["tools_coding"].sum()),
                        int(filt["tools_other"].sum()),
                        int(filt["tool_errors"].sum()),
                        int(filt["tool_retries"].sum()),
                        int(filt["schema_parse_errors"].sum()),
                    ],
                })
                max_tool = max(1, int(tool_totals["Count"].max()))
                fig_tools = px.bar(
                    tool_totals,
                    x="Tool Bucket",
                    y="Count",
                    text="Count",
                    color="Tool Bucket",
                    color_discrete_sequence=[
                        PALETTE["violet"], PALETTE["primary"], PALETTE["cyan"],
                        PALETTE["amber"], PALETTE["rose"], PALETTE["slate"],
                    ],
                    title="Tool Calls, Retries & Parse Errors",
                )
                fig_tools.update_traces(textposition="outside", cliponaxis=False)
                _style_figure(fig_tools, theme, height=370, bottom_margin=80)
                fig_tools.update_layout(yaxis_range=[0, max_tool * 1.22], showlegend=False)
                st.plotly_chart(fig_tools, width="stretch", config=plot_cfg)

        with c4:
            with st.container(border=True):
                fail_df = filt[filt["failure_reason"] != "none"]
                if not fail_df.empty:
                    canonical_reasons = [
                        "schema_parse_error",
                        "tool_execution_error",
                        "verifier_rejected",
                        "max_rounds_or_token_cap",
                        "loop_stuck",
                        "other_error",
                    ]
                    counts_map = fail_df.groupby("failure_reason").size().to_dict()
                    all_reasons = canonical_reasons + [r for r in counts_map if r not in canonical_reasons]
                    fail_agg = pd.DataFrame({
                        "failure_reason": all_reasons,
                        "count": [int(counts_map.get(r, 0)) for r in all_reasons],
                    })
                    max_fail = max(1, int(fail_agg["count"].max()))
                    fig_fail = px.bar(
                        fail_agg,
                        x="failure_reason",
                        y="count",
                        text="count",
                        color="failure_reason",
                        color_discrete_sequence=[
                            PALETTE["rose"], PALETTE["amber"], PALETTE["violet"],
                            PALETTE["primary"], PALETTE["cyan"], PALETTE["slate"],
                        ],
                        title="Failure & Stop Reason Breakdown",
                        labels={"failure_reason": "Failure Reason", "count": "Count"},
                    )
                    fig_fail.update_traces(textposition="outside", cliponaxis=False)
                    _style_figure(fig_fail, theme, height=370, bottom_margin=95)
                    fig_fail.update_layout(showlegend=False, yaxis_range=[0, max_fail * 1.22])
                    st.plotly_chart(fig_fail, width="stretch", config=plot_cfg)
                else:
                    st.success("Zero failures in the current filtered set.")

        c5, c6 = st.columns(2)
        with c5:
            with st.container(border=True):
                pass_sub = filt[filt["verified_pass"]]
                fail_sub = filt[~filt["verified_pass"]]
                rounds_df = pd.DataFrame({
                    "Outcome": ["Pass", "Fail"],
                    "Median Rounds": [
                        float(pass_sub["rounds"].median()) if not pass_sub.empty else 0.0,
                        float(fail_sub["rounds"].median()) if not fail_sub.empty else 0.0,
                    ],
                    "Average Rounds": [
                        float(pass_sub["rounds"].mean()) if not pass_sub.empty else 0.0,
                        float(fail_sub["rounds"].mean()) if not fail_sub.empty else 0.0,
                    ],
                    "p90 Rounds": [
                        float(pass_sub["rounds"].quantile(0.9)) if not pass_sub.empty else 0.0,
                        float(fail_sub["rounds"].quantile(0.9)) if not fail_sub.empty else 0.0,
                    ],
                })
                max_rnd = max(1.0, float(rounds_df[["Median Rounds", "Average Rounds", "p90 Rounds"]].max().max()))
                fig_rnd = go.Figure(data=[
                    go.Bar(
                        name="Median",
                        x=rounds_df["Outcome"],
                        y=rounds_df["Median Rounds"],
                        text=[f"{v:.1f}" for v in rounds_df["Median Rounds"]],
                        textposition="outside",
                        marker_color=PALETTE["emerald"],
                    ),
                    go.Bar(
                        name="Average",
                        x=rounds_df["Outcome"],
                        y=rounds_df["Average Rounds"],
                        text=[f"{v:.1f}" for v in rounds_df["Average Rounds"]],
                        textposition="outside",
                        marker_color=PALETTE["primary"],
                    ),
                    go.Bar(
                        name="p90",
                        x=rounds_df["Outcome"],
                        y=rounds_df["p90 Rounds"],
                        text=[f"{v:.1f}" for v in rounds_df["p90 Rounds"]],
                        textposition="outside",
                        marker_color=PALETTE["amber"],
                    ),
                ])
                _style_figure(fig_rnd, theme, height=350, bottom_margin=50)
                fig_rnd.update_layout(
                    barmode="group",
                    title="Rounds per Task (Pass vs Fail)",
                    yaxis_range=[0, max_rnd * 1.24],
                )
                st.plotly_chart(fig_rnd, width="stretch", config=plot_cfg)
                retry_runs = filt[filt["tool_retries"] > 0]
                if retry_runs.empty:
                    st.caption("Retry recovery rate: N/A (0 runs with tool retries)")
                else:
                    rec_ok = int(retry_runs["verified_pass"].sum())
                    rec_pct = rec_ok / len(retry_runs) * 100.0
                    st.caption(f"Retry recovery rate: {rec_pct:.1f}% ({rec_ok}/{len(retry_runs)} retried runs passed)")

        with c6:
            with st.container(border=True):
                lat_rows = []
                for cat_name, grp in filt.groupby("category"):
                    lat_rows.append({
                        "category": cat_name,
                        "med_wall": float(grp["wall_clock_sec"].median()),
                        "avg_wall": float(grp["wall_clock_sec"].mean()),
                        "p90_wall": float(grp["wall_clock_sec"].quantile(0.9)),
                        "med_ttft": float(grp["ttft_sec"].median()),
                        "med_tps": float(grp["tokens_per_sec"].median()),
                    })
                lat_df = pd.DataFrame(lat_rows).sort_values("category")
                max_lat = max(
                    1.0,
                    float(lat_df[["med_wall", "avg_wall", "p90_wall", "med_ttft"]].max().max()),
                )
                fig_lat = go.Figure(data=[
                    go.Bar(name="Med Wall (s)", x=lat_df["category"], y=lat_df["med_wall"], marker_color=PALETTE["primary"]),
                    go.Bar(name="Avg Wall (s)", x=lat_df["category"], y=lat_df["avg_wall"], marker_color=PALETTE["emerald"]),
                    go.Bar(name="p90 Wall (s)", x=lat_df["category"], y=lat_df["p90_wall"], marker_color=PALETTE["cyan"]),
                    go.Bar(name="Med TTFT (s)", x=lat_df["category"], y=lat_df["med_ttft"], marker_color=PALETTE["violet"]),
                ])
                _style_figure(fig_lat, theme, height=350, bottom_margin=50)
                fig_lat.update_layout(
                    barmode="group",
                    title="Latency, TTFT & Throughput by Category",
                    yaxis_range=[0, max_lat * 1.28],
                )
                for r in lat_df.itertuples():
                    top_y = max(r.med_wall, r.avg_wall, r.p90_wall, r.med_ttft)
                    fig_lat.add_annotation(
                        x=r.category,
                        y=top_y + max_lat * 0.08,
                        text=f"{r.med_tps:.1f} tok/s",
                        showarrow=False,
                        font=dict(color=theme["muted"], size=11),
                    )
                st.plotly_chart(fig_lat, width="stretch", config=plot_cfg)

        with st.container(border=True):
            st.subheader("Training-Readiness Breakdown (Saved Trajectories)")
            traj_only = filt[filt["has_trajectory"]]
            if traj_only.empty:
                st.info("No saved `trajectory.jsonl` files in the current filter.")
            else:
                pos_traj = traj_only[traj_only["verified_pass"]]
                neg_traj = traj_only[~traj_only["verified_pass"]]
                m1, m2, m3 = st.columns(3)
                m1.metric(
                    "Clean Positive SFT Traces",
                    f"{len(pos_traj)} / {len(traj_only)}",
                    f"{(len(pos_traj) / len(traj_only) * 100.0):.1f}% of saved",
                )
                m2.metric(
                    "Hard / Failure Traces",
                    f"{len(neg_traj)} / {len(traj_only)}",
                    f"{(len(neg_traj) / len(traj_only) * 100.0):.1f}% of saved",
                )
                pos_turns = float(pos_traj["num_turns"].median()) if not pos_traj.empty else 0.0
                neg_turns = float(neg_traj["num_turns"].median()) if not neg_traj.empty else 0.0
                m3.metric("Med Turns (Clean / Hard)", f"{pos_turns:.1f} / {neg_turns:.1f}")

                tr_table = duckdb.sql("""
                    SELECT
                        category,
                        COUNT(*) AS saved_trajectories,
                        SUM(CASE WHEN verified_pass THEN 1 ELSE 0 END) AS clean_sft_traces,
                        SUM(CASE WHEN NOT verified_pass THEN 1 ELSE 0 END) AS hard_failure_traces,
                        ROUND(MEDIAN(num_turns), 1) AS med_turns,
                        ROUND(QUANTILE_CONT(num_turns, 0.9), 1) AS p90_turns,
                        MAX(num_turns) AS max_turns
                    FROM traj_only
                    GROUP BY category
                    ORDER BY category
                """).df()
                st.dataframe(tr_table, width="stretch", hide_index=True)

    with tab_compare:
        with st.container(border=True):
            comp_table = duckdb.sql("""
                SELECT
                    model_id,
                    adapter_id,
                    loop_depth,
                    quantization,
                    loop_cd,
                    prompt_hash,
                    COUNT(*) AS total_runs,
                    SUM(CASE WHEN verified_pass THEN 1 ELSE 0 END) AS passed,
                    ROUND(100.0 * SUM(CASE WHEN verified_pass THEN 1 ELSE 0 END) / COUNT(*), 1) AS overall_pct,
                    ROUND(100.0 * SUM(CASE WHEN category = 'computer_use' AND verified_pass THEN 1 ELSE 0 END) /
                          NULLIF(SUM(CASE WHEN category = 'computer_use' THEN 1 ELSE 0 END), 0), 1) AS cu_pct,
                    ROUND(100.0 * SUM(CASE WHEN category = 'coding' AND verified_pass THEN 1 ELSE 0 END) /
                          NULLIF(SUM(CASE WHEN category = 'coding' THEN 1 ELSE 0 END), 0), 1) AS coding_pct,
                    ROUND(100.0 * SUM(CASE WHEN category = 'other' AND verified_pass THEN 1 ELSE 0 END) /
                          NULLIF(SUM(CASE WHEN category = 'other' THEN 1 ELSE 0 END), 0), 1) AS other_pct,
                    SUM(tokens_total) AS sum_total_tok,
                    SUM(tokens_output) AS sum_out_tok,
                    MEDIAN(tokens_total) FILTER (WHERE verified_pass) AS med_total_tok,
                    ROUND(AVG(tokens_total) FILTER (WHERE verified_pass), 0) AS avg_total_tok,
                    QUANTILE_CONT(tokens_total, 0.9) FILTER (WHERE verified_pass) AS p90_total_tok,
                    MEDIAN(tokens_output) FILTER (WHERE verified_pass) AS med_out_tok,
                    ROUND(AVG(tokens_output) FILTER (WHERE verified_pass), 0) AS avg_out_tok,
                    MEDIAN(tokens_reasoning) FILTER (WHERE verified_pass) AS med_reason_tok,
                    ROUND(MEDIAN(rounds), 1) AS med_rounds,
                    ROUND(AVG(rounds), 1) AS avg_rounds,
                    ROUND(QUANTILE_CONT(rounds, 0.9), 1) AS p90_rounds,
                    SUM(tools_cu) AS cu_calls,
                    SUM(tools_coding) AS code_calls,
                    SUM(tools_other) AS other_calls,
                    SUM(tool_errors) AS tool_errors,
                    SUM(tool_retries) AS tool_retries,
                    SUM(schema_parse_errors) AS schema_parse_errors,
                    ROUND(SUM(wall_clock_sec), 1) AS total_runtime_s,
                    ROUND(MEDIAN(wall_clock_sec), 2) AS med_latency_s,
                    ROUND(AVG(wall_clock_sec), 2) AS avg_latency_s,
                    ROUND(QUANTILE_CONT(wall_clock_sec, 0.9), 2) AS p90_latency_s,
                    ROUND(MEDIAN(ttft_sec), 2) AS med_ttft_s,
                    ROUND(AVG(ttft_sec), 2) AS avg_ttft_s,
                    ROUND(MEDIAN(tokens_per_sec), 1) AS med_tok_s,
                    ROUND(AVG(tokens_per_sec), 1) AS avg_tok_s
                FROM filt
                GROUP BY model_id, adapter_id, loop_depth, quantization, loop_cd, prompt_hash
                ORDER BY model_id, adapter_id, loop_depth, prompt_hash
            """).df()
            st.dataframe(comp_table, width="stretch", hide_index=True)

        if len(comp_table) >= 2:
            with st.container(border=True):
                st.subheader("Config Delta (Candidate vs Baseline)")
                labels = [
                    f"{r.model_id} | {r.adapter_id} | T={r.loop_depth} | {r.quantization} | cd={r.loop_cd} | {r.prompt_hash}"
                    for r in comp_table.itertuples()
                ]
                b_col, c_col = st.columns(2)
                base_idx = b_col.selectbox("Baseline", range(len(labels)), format_func=lambda i: labels[i], index=0)
                cand_idx = c_col.selectbox("Candidate", range(len(labels)), format_func=lambda i: labels[i], index=1)
                b_row = comp_table.iloc[base_idx]
                c_row = comp_table.iloc[cand_idx]

                d1, d2, d3, d4 = st.columns(4)
                d1.metric("Δ Overall Pass %", f"{c_row['overall_pct']}%", f"{c_row['overall_pct'] - b_row['overall_pct']:+.1f}%")
                b_tok = b_row["med_total_tok"] or 0
                c_tok = c_row["med_total_tok"] or 0
                d2.metric("Δ Med Total Tokens", f"{int(c_tok):,}", f"{int(c_tok - b_tok):+,}")
                d3.metric("Δ Med Latency (s)", f"{c_row['med_latency_s']}s", f"{c_row['med_latency_s'] - b_row['med_latency_s']:+.2f}s")
                d4.metric("Δ Med tok/s", f"{c_row['med_tok_s']}", f"{c_row['med_tok_s'] - b_row['med_tok_s']:+.1f}")

                d5, d6, d7 = st.columns(3)
                b_rnd = float(b_row["med_rounds"] or 0.0)
                c_rnd = float(c_row["med_rounds"] or 0.0)
                d5.metric("Δ Rounds", f"{c_rnd:.1f}", f"{c_rnd - b_rnd:+.1f}")
                b_ttft = float(b_row["med_ttft_s"] or 0.0)
                c_ttft = float(c_row["med_ttft_s"] or 0.0)
                d6.metric("Δ TTFT (s)", f"{c_ttft:.2f}s", f"{c_ttft - b_ttft:+.2f}s")
                b_parse = int(b_row["schema_parse_errors"] or 0)
                c_parse = int(c_row["schema_parse_errors"] or 0)
                d7.metric("Δ Parse Errors", f"{c_parse}", f"{c_parse - b_parse:+d}")

    with tab_chats:
        with st.container(border=True):
            display_cols = [
                "session_id", "task_name", "category", "verified_pass", "failure_reason",
                "config_label", "prompt_hash", "rounds", "num_turns", "tokens_total", "wall_clock_sec", "has_trajectory",
            ]
            st.dataframe(filt[display_cols], width="stretch", hide_index=True)

        traj_runs = filt[filt["has_trajectory"]].copy()
        if traj_runs.empty:
            st.info("No saved `trajectory.jsonl` files in the filtered runs. Run with `--save-chats all` or `verified_only`.")
        else:
            with st.container(border=True):
                tr_filter = st.radio(
                    "Training-Readiness Filter",
                    ["All", "Clean Positive (SFT-Ready)", "Failures / Hard Traces"],
                    horizontal=True,
                )
                if tr_filter == "Clean Positive (SFT-Ready)":
                    traj_runs = traj_runs[traj_runs["verified_pass"]].copy()
                elif tr_filter == "Failures / Hard Traces":
                    traj_runs = traj_runs[~traj_runs["verified_pass"]].copy()

                if traj_runs.empty:
                    st.info(f"No trajectories match '{tr_filter}' in the current filter.")
                else:
                    options = [
                        f"{r.session_id} / {r.task_name} ({'PASS' if r.verified_pass else r.failure_reason})"
                        for r in traj_runs.itertuples()
                    ]
                    sel_idx = st.selectbox("Inspect Chat Trajectory", range(len(options)), format_func=lambda i: options[i])
                    chosen = traj_runs.iloc[sel_idx]
                    entries = load_trajectory_entries(chosen["trajectory_path"])
                    st.markdown(
                        f"""
                        <div style="margin-bottom: 12px;">
                          <span class="pill">model_id: {chosen['model_id']}</span>
                          <span class="pill">adapter_id: {chosen['adapter_id']}</span>
                          <span class="pill">T={chosen['loop_depth']}</span>
                          <span class="pill">quantization: {chosen['quantization']}</span>
                          <span class="pill">prompt_hash: {chosen['prompt_hash']}</span>
                          <span class="pill">verified_pass: {chosen['verified_pass']}</span>
                          <span class="pill">failure_reason: {chosen['failure_reason']}</span>
                          <span class="pill">num_turns: {chosen['num_turns']}</span>
                        </div>
                        """,
                        unsafe_allow_html=True,
                    )
                    for entry_idx, entry in enumerate(entries):
                        msgs = entry.get("messages") or []
                        for msg in msgs:
                            role = str(msg.get("role") or "user").lower()
                            content = msg.get("content")
                            text = content if isinstance(content, str) else json.dumps(content, indent=2, ensure_ascii=False)
                            chat_role = role if role in ("user", "assistant") else "assistant" if role == "tool" else "user"
                            with st.chat_message(chat_role):
                                st.markdown(f"**`{role.upper()}`** *(entry {entry_idx + 1})*")
                                if len(text) > 1200 or role == "system":
                                    with st.expander(f"View {role} message ({len(text)} chars)", expanded=(role != "system")):
                                        st.code(text, language="text")
                                else:
                                    st.markdown(f"```text\n{text}\n```")

    with tab_v2:
        st.subheader("Friday Mode (Detached Live Mode) & Knowledge-Delegation Telemetry (Schema v2)")
        db_candidate = Path(os.environ.get("TELEMETRY_DB_PATH", str(HERE / "data" / "telemetry.db")))
        if not db_candidate.is_file():
            st.info(
                f"No SQLite telemetry database found at `{db_candidate}`. "
                "Start the FastAPI ingestion server (`uvicorn server:app`) and opt in from OpenFriday v0.3+ to populate Schema v2 telemetry."
            )
        else:
            from server import TelemetryStore

            v2_store = TelemetryStore(db_candidate)
            col_f1, col_f2 = st.columns(2)
            with col_f1:
                mode_opt = st.selectbox("UI Mode", ["All", "friday_mode", "docked"], key="v2_mode_filter")
            with col_f2:
                prof_opt = st.selectbox("Tool Profile", ["All", "core", "legacy"], key="v2_prof_filter")

            v2 = v2_store.get_v2_metrics(
                mode=None if mode_opt == "All" else mode_opt,
                tool_profile=None if prof_opt == "All" else prof_opt,
            )
            lat = v2["latency_ms"]
            qa = v2["quality_and_agency"]
            health = v2["runtime_health"]

            def _fmt_ms(stats: Dict[str, Any]) -> str:
                return f"{stats['p50']:.1f} ms" if stats.get("p50") is not None else "—"

            def _fmt_sub_ms(stats: Dict[str, Any]) -> str:
                if stats.get("count", 0) == 0:
                    return "no samples"
                return f"p95: {stats['p95']:.1f} ms | p99: {stats['p99']:.1f} ms (n={stats['count']})"

            def _fmt_pct(val: Optional[float]) -> str:
                return f"{val * 100.0:.1f}%" if val is not None else "—"

            # Row 1: Friday Mode Latency KPIs
            l1, l2, l3, l4 = st.columns(4)
            _render_kpi_card(
                l1,
                "Barge-In Cancel (p50)",
                _fmt_ms(lat["barge_in_cancel_ms"]),
                _fmt_sub_ms(lat["barge_in_cancel_ms"]),
                PALETTE["primary"],
            )
            _render_kpi_card(
                l2,
                "EOS -> First Audio (p50)",
                _fmt_ms(lat["end_of_speech_to_first_audio_ms"]),
                _fmt_sub_ms(lat["end_of_speech_to_first_audio_ms"]),
                PALETTE["cyan"],
            )
            _render_kpi_card(
                l3,
                "Action -> Verified (p50)",
                _fmt_ms(lat["action_to_verified_state_ms"]),
                _fmt_sub_ms(lat["action_to_verified_state_ms"]),
                PALETTE["violet"],
            )
            _render_kpi_card(
                l4,
                "Prefill Latency (p50)",
                _fmt_ms(lat["prefill_ms"]),
                _fmt_sub_ms(lat["prefill_ms"]),
                PALETTE["emerald"],
            )

            st.write("")
            # Row 2: Knowledge Delegation & GUI Grounding / Recovery KPIs
            q1, q2, q3, q4 = st.columns(4)
            _render_kpi_card(
                q1,
                "Knowledge Delegation Rate",
                _fmt_pct(qa["knowledge_delegation_rate"].get("mean")),
                f"offline abstention: {_fmt_pct(qa.get('offline_abstention_rate'))} ({qa['abstention_count_total']} total)",
                PALETTE["cyan"],
            )
            _render_kpi_card(
                q2,
                "GUI Grounding Accuracy",
                _fmt_pct(qa["gui_grounding_accuracy"].get("mean")),
                f"stale-frame rejections: {qa['stale_frame_rejections_total']}",
                PALETTE["violet"],
            )
            _render_kpi_card(
                q3,
                "Recovery Success Rate",
                _fmt_pct(qa["recovery_success_rate"].get("mean")),
                f"barge-in events: {qa['barge_in_count_total']}",
                PALETTE["emerald"],
            )
            _render_kpi_card(
                q4,
                "Queue / Dropped Frames",
                f"{health['dropped_frames_total']} dropped",
                f"queue p95: {health['queue_depth'].get('p95') or 0:.1f} | samples: {v2['v2_sample_count']}/{v2['sample_count']}",
                PALETTE["slate"],
            )

            # Latency Percentiles Bar Chart
            lat_rows = []
            for metric_key, label in [
                ("barge_in_cancel_ms", "Barge-In Cancel"),
                ("end_of_speech_to_first_audio_ms", "EOS -> First Audio"),
                ("action_to_verified_state_ms", "Action -> Verified"),
                ("prefill_ms", "Prefill"),
                ("capture_to_event_ms", "Capture -> Event"),
                ("event_to_inference_ms", "Event -> Inference"),
            ]:
                s = lat[metric_key]
                if s["count"] > 0:
                    lat_rows.extend([
                        {"Metric": label, "Percentile": "p50", "ms": s["p50"]},
                        {"Metric": label, "Percentile": "p95", "ms": s["p95"]},
                        {"Metric": label, "Percentile": "p99", "ms": s["p99"]},
                    ])
            if lat_rows:
                fig_lat = px.bar(
                    pd.DataFrame(lat_rows),
                    x="Metric",
                    y="ms",
                    color="Percentile",
                    barmode="group",
                    title="Friday Mode Latency Percentiles (ms)",
                    color_discrete_map={
                        "p50": PALETTE["emerald"],
                        "p95": PALETTE["primary"],
                        "p99": PALETTE["violet"],
                    },
                )
                st.plotly_chart(_style_figure(fig_lat, theme, height=340), use_container_width=True, config=plot_cfg)


if __name__ == "__main__":
    main()
