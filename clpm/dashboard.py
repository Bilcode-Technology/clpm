"""Dashboard & integrasi sistem (Fase 4).

Tab: Overview, Tren SP/PV/OP, Peringkat Loop, Histori Temuan, Status & Evaluasi.
Seluruh angka berasal dari Store (bukan data contoh). Menampilkan status mode
simulasi secara jelas apabila tidak terhubung ke DCS/Historian live.
"""
from __future__ import annotations

from datetime import datetime, timedelta
from typing import Optional

import plotly.graph_objects as go
from dash import Dash, Input, Output, State, dcc, html
from plotly.subplots import make_subplots

from .config import Settings
from .models import LoopConfig
from .store import Store
from .validator import build_report

CARD = "#0f1f3d"
LINE = "#1d3159"
TEXT = "#e6edf7"
MUTED = "#8fa3c4"
RED, AMBER, GREEN, BLUE, PURPLE, ORANGE = (
    "#ef4a5a", "#f5a623", "#3fbf6f", "#3b82f6", "#a78bfa", "#fb923c")
SEV_COLOR = {"Alarm": RED, "Warning": AMBER, "Normal": GREEN}
KIND_LABEL = {
    "deviation": "Deviasi tinggi",
    "oscillation": "Osilasi",
    "saturation": "Output saturasi",
    "mode": "Mode Manual",
    "invalid": "Data tidak valid",
}
KIND_COLOR = {
    "deviation": RED,
    "oscillation": AMBER,
    "saturation": BLUE,
    "mode": PURPLE,
    "invalid": ORANGE,
}
NOBG = "rgba(0,0,0,0)"
RANGES = {
    "5 menit": 300,
    "15 menit": 900,
    "1 jam": 3600,
    "6 jam": 21600,
    "24 jam": 86400,
}


def _card(children, **style):
    base = {"background": CARD, "border": f"1px solid {LINE}",
            "borderRadius": 8, "padding": 14}
    base.update(style)
    return html.Div(children, style=base)


def _title(text, mt=0):
    return html.Div(text, style={"fontWeight": 600, "fontSize": 15,
                                 "margin": f"{mt}px 0 10px"})


def _badge(text, color):
    fg = "#fff" if color == RED else "#0a1428"
    return html.Span(text, style={"background": color, "color": fg,
                                  "padding": "3px 10px", "borderRadius": 4,
                                  "fontSize": 12, "fontWeight": 600})


def _table(headers, rows, empty="Belum ada data."):
    th = {"textAlign": "left", "color": MUTED, "fontWeight": 500,
          "fontSize": 12, "padding": "6px 4px", "whiteSpace": "nowrap"}
    head = html.Tr([html.Th(h, style=th) for h in headers])
    if not rows:
        return html.Div(empty, style={"color": MUTED, "fontSize": 13, "padding": 8})
    return html.Table(
        [html.Thead(head), html.Tbody(rows)],
        style={"width": "100%", "borderCollapse": "collapse"},
    )


def _kpi(label, value, sub, color):
    return _card([
        html.Div(style={"width": 6, "alignSelf": "stretch", "background": color,
                        "borderRadius": 3}),
        html.Div([
            html.Div(label, style={"fontSize": 12, "color": MUTED}),
            html.Div(value, style={"fontSize": 26, "fontWeight": 700}),
            html.Div(sub, style={"fontSize": 11, "color": MUTED}),
        ]),
    ], display="flex", gap=12, alignItems="stretch")


def _fmt_ts(value) -> str:
    if not value:
        return "-"
    if isinstance(value, datetime):
        return value.strftime("%d/%m %H:%M:%S")
    try:
        return datetime.fromisoformat(str(value)).strftime("%d/%m %H:%M:%S")
    except ValueError:
        return str(value)


def _explain_loop(status_row: dict) -> str:
    detail = status_row.get("detail") or {}
    worst_kind = status_row.get("worst_kind")
    d = detail.get(worst_kind, {}) if worst_kind else {}
    if not d or not d.get("triggered"):
        return "Semua parameter dalam batas normal"
    parts = [
        f"{k}={v}"
        for k, v in d.items()
        if k not in ("badness", "triggered", "severity", "note", "tag")
    ]
    return ", ".join(parts[:4]) if parts else KIND_LABEL.get(worst_kind, str(worst_kind))


def _problem_distribution_figure(findings: list[dict]) -> go.Figure:
    counts: dict[str, int] = {}
    for f in findings:
        counts[f["kind"]] = counts.get(f["kind"], 0) + 1
    labels = [KIND_LABEL.get(k, k) for k in counts]
    values = list(counts.values())
    colors = [KIND_COLOR.get(k, MUTED) for k in counts]
    fig = go.Figure()
    if values:
        fig.add_trace(go.Pie(
            labels=labels,
            values=values,
            hole=0.62,
            sort=False,
            marker=dict(colors=colors, line=dict(color=CARD, width=2)),
        ))
        fig.update_layout(
            annotations=[dict(text=f"<b>{sum(values)}</b><br>Temuan",
                              showarrow=False, font=dict(size=14, color=TEXT))],
        )
    else:
        fig.update_layout(
            annotations=[dict(text="Tidak ada temuan aktif",
                              showarrow=False, font=dict(size=12, color=MUTED))],
        )
    fig.update_layout(
        height=230, margin=dict(l=8, r=8, t=8, b=8),
        paper_bgcolor=NOBG, plot_bgcolor=NOBG,
        font=dict(color=MUTED, size=11),
        legend=dict(orientation="h", y=-0.1),
    )
    return fig


def _area_performance_figure(status: list[dict], loops_by_tag: dict[str, LoopConfig]) -> go.Figure:
    by_area: dict[str, list[float]] = {}
    for s in status:
        loop = loops_by_tag.get(s["tag"])
        area = loop.area if loop else "Lainnya"
        by_area.setdefault(area, []).append(float(s["pi"]))
    areas = sorted(by_area.keys())
    avgs = [round(sum(by_area[a]) / len(by_area[a]), 1) for a in areas]
    colors = [RED if v < 60 else (AMBER if v < 80 else GREEN) for v in avgs]
    fig = go.Figure()
    if areas:
        fig.add_trace(go.Bar(
            x=avgs, y=areas, orientation="h",
            marker_color=colors, text=[f"{v:.1f}" for v in avgs],
            textposition="auto",
        ))
    fig.update_layout(
        height=230, margin=dict(l=70, r=18, t=12, b=24),
        paper_bgcolor=NOBG, plot_bgcolor=NOBG,
        font=dict(color=MUTED, size=11),
        xaxis=dict(range=[0, 100], gridcolor=LINE, title="Avg PI"),
        yaxis=dict(gridcolor=LINE),
    )
    return fig


def _trend_figure(store: Store, loop: LoopConfig, seconds: int,
                  now: Optional[datetime] = None) -> go.Figure:
    end = now or datetime.now()
    start = end - timedelta(seconds=seconds)
    samples = store.samples_between(loop.tag, start, end)
    findings = [
        f for f in store.list_findings(limit=50, tag=loop.tag)
        if f["start_ts"] and str(f["start_ts"]) >= start.strftime("%Y-%m-%dT%H:%M:%S")
    ]

    fig = make_subplots(specs=[[{"secondary_y": True}]])
    if samples:
        x = [s.ts for s in samples]
        sp = [s.sp if s.quality == "Good" else None for s in samples]
        pv = [s.pv if s.quality == "Good" else None for s in samples]
        op = [s.op if s.quality == "Good" else None for s in samples]
        fig.add_trace(go.Scatter(
            x=x, y=sp, name="SP",
            line=dict(color="#dfe8f5", width=1.1, dash="dash"),
            connectgaps=False,
        ))
        fig.add_trace(go.Scatter(
            x=x, y=pv, name="PV",
            line=dict(color=BLUE, width=1.6),
            connectgaps=False,
        ))
        fig.add_trace(go.Scatter(
            x=x, y=op, name=f"OP ({loop.op_unit or '%'})",
            line=dict(color=ORANGE, width=1.3),
            connectgaps=False,
        ), secondary_y=True)

    for f in findings[:12]:
        color = SEV_COLOR.get(f["severity"], MUTED)
        try:
            fx = datetime.fromisoformat(str(f["start_ts"]))
        except ValueError:
            continue
        fig.add_vline(
            x=fx, line_width=1, line_dash="dot", line_color=color,
            annotation_text=KIND_LABEL.get(f["kind"], f["kind"]),
            annotation_font_color=color, annotation_font_size=9,
        )

    fig.update_layout(
        height=420, margin=dict(l=48, r=52, t=30, b=30),
        paper_bgcolor=NOBG, plot_bgcolor=NOBG,
        font=dict(color=MUTED, size=11), hovermode="x unified",
        legend=dict(orientation="h", x=0.5, xanchor="center", y=1.12),
        uirevision=f"{loop.tag}:{seconds}",
    )
    fig.update_xaxes(tickformat="%H:%M:%S", gridcolor=LINE)
    fig.update_yaxes(gridcolor=LINE, title_text=loop.unit or "PV", secondary_y=False,
                     range=[loop.pv_min, loop.pv_max])
    fig.update_yaxes(range=[loop.op_min, loop.op_max], showgrid=False,
                     title_text=f"OP ({loop.op_unit or '%'})", secondary_y=True)
    return fig


def create_app(settings: Settings, loops: list[LoopConfig], store: Store,
               pipeline=None) -> Dash:
    loops_by_tag = {l.tag: l for l in loops}
    enabled_loops = [l for l in loops if l.enabled]
    tags = [l.tag for l in loops]
    is_sim = settings.acquisition.source.lower() != "opcua"

    def header():
        mode_badge = _badge(
            "SIMULATION MODE" if is_sim else "LIVE READ-ONLY (OPC UA)",
            AMBER if is_sim else GREEN,
        )
        return html.Div([
            html.Div([
                html.Div([
                    html.Span("Control Loop Performance Monitoring",
                              style={"fontSize": 20, "fontWeight": 700, "marginRight": 12}),
                    mode_badge,
                ], style={"display": "flex", "alignItems": "center"}),
                html.Div("DCS/Historian strictly read-only - deteksi deviasi, osilasi, "
                         "saturasi, mode Auto/Manual, data invalid",
                         style={"fontSize": 12, "color": MUTED, "marginTop": 2}),
            ]),
            html.Div([
                html.Div([html.B(settings.plant)]),
                html.Div(id="clock", style={"fontSize": 13, "color": MUTED}),
            ], style={"textAlign": "right"}),
        ], style={"display": "flex", "justifyContent": "space-between",
                  "alignItems": "center", "padding": "12px 22px",
                  "background": "#0c1a36", "borderBottom": f"1px solid {LINE}"})

    def overview():
        return html.Div([
            html.Div(id="kpi-row",
                     style={"display": "grid", "gridTemplateColumns": "repeat(5,1fr)",
                            "gap": 14, "marginBottom": 14}),
            html.Div(id="overview-body"),
        ])

    def trend_tab():
        return _card([
            html.Div([
                _title("Tren SP / PV / OP"),
                dcc.Dropdown(
                    id="trend-loop",
                    options=[{"label": f"{l.tag} - {l.name} ({l.unit or '-'})", "value": l.tag}
                             for l in loops],
                    value=tags[0] if tags else None, clearable=False,
                    style={"width": 360, "color": "#111"},
                ),
                dcc.RadioItems(
                    id="trend-range",
                    options=[{"label": k, "value": v} for k, v in RANGES.items()],
                    value=900, inline=True, labelStyle={"marginRight": 14, "fontSize": 13},
                ),
            ], style={"display": "flex", "gap": 18, "alignItems": "center",
                      "flexWrap": "wrap", "marginBottom": 8}),
            dcc.Graph(id="trend-graph", config={"displayModeBar": True}),
            html.Div(id="trend-findings", style={"marginTop": 8}),
        ])

    def ranking_tab():
        return _card([
            _title("Peringkat Kondisi Loop (Performance Index terendah dulu)"),
            html.Div(
                "Catatan: PI = 100 * (1 - sum(w_i * badness_i)) bersifat provisional dan "
                "dapat dikalibrasi oleh engineer sebelum validasi plant.",
                style={"fontSize": 12, "color": MUTED, "marginBottom": 10},
            ),
            html.Div(id="ranking-table"),
        ])

    def history_tab():
        return _card([
            html.Div([
                _title("Histori Temuan & Acknowledgement"),
                html.Div([
                    dcc.Dropdown(
                        id="history-tag",
                        options=[{"label": "Semua loop", "value": ""}] +
                                [{"label": f"{l.tag} - {l.name}", "value": l.tag} for l in loops],
                        value="", clearable=False, style={"width": 220, "color": "#111"},
                    ),
                    dcc.Dropdown(
                        id="history-kind",
                        options=[{"label": "Semua jenis", "value": ""}] +
                                [{"label": v, "value": k} for k, v in KIND_LABEL.items()],
                        value="", clearable=False, style={"width": 190, "color": "#111"},
                    ),
                    dcc.Dropdown(
                        id="history-status",
                        options=[
                            {"label": "Semua status", "value": ""},
                            {"label": "Open", "value": "Open"},
                            {"label": "Closed", "value": "Closed"},
                        ],
                        value="", clearable=False, style={"width": 150, "color": "#111"},
                    ),
                ], style={"display": "flex", "gap": 10, "flexWrap": "wrap"}),
            ], style={"display": "flex", "gap": 18, "alignItems": "center",
                      "justifyContent": "space-between", "flexWrap": "wrap", "marginBottom": 10}),
            html.Div([
                dcc.Input(id="ack-id", type="number", placeholder="ID Temuan",
                          style={"width": 110, "padding": 6, "background": "#132646",
                                 "color": TEXT, "border": f"1px solid {LINE}", "borderRadius": 4}),
                dcc.Input(id="ack-by", type="text", placeholder="Nama Engineer",
                          value="Control Engineer",
                          style={"width": 160, "padding": 6, "background": "#132646",
                                 "color": TEXT, "border": f"1px solid {LINE}", "borderRadius": 4}),
                dcc.Input(id="ack-note", type="text", placeholder="Catatan tindakan / verifikasi",
                          style={"width": 280, "padding": 6, "background": "#132646",
                                 "color": TEXT, "border": f"1px solid {LINE}", "borderRadius": 4}),
                html.Button("Acknowledge", id="ack-btn", n_clicks=0,
                            style={"padding": "6px 14px", "background": BLUE, "color": "#fff",
                                   "border": "none", "borderRadius": 4, "cursor": "pointer"}),
                html.Span(id="ack-msg", style={"fontSize": 12, "color": GREEN}),
            ], style={"display": "flex", "gap": 8, "alignItems": "center",
                      "flexWrap": "wrap", "marginBottom": 10}),
            html.Div(id="history-table"),
        ])

    def status_tab():
        return html.Div([
            html.Div(id="acq-status", style={"marginBottom": 14}),
            html.Div(id="pilot-kpi-card", style={"marginBottom": 14}),
            html.Div(id="quality-table", style={"marginBottom": 14}),
            _card([_title("Riwayat Transisi Mode Auto/Manual"),
                   html.Div(id="mode-trans-table")], marginBottom=14),
            _card([_title("Log Notifikasi"), html.Div(id="notif-table")]),
        ])

    app = Dash(__name__)
    app.title = "CLPM - Control Loop Performance Monitoring"
    app.index_string = """<!DOCTYPE html>
<html><head>{%metas%}<title>{%title%}</title>{%favicon%}{%css%}
<style>
body{margin:0;background:#0a1428;color:#e6edf7;font-family:'Segoe UI',system-ui,sans-serif}
td{padding:6px 4px;border-top:1px solid #1d3159;font-size:13px}
.Select-control{background:#132646;color:#e6edf7;border:1px solid #1d3159}
.Select-menu-outer{background:#132646;color:#e6edf7}
.Select-value-label,.Select-placeholder{color:#e6edf7 !important}
</style></head><body>{%app_entry%}<footer>{%config%}{%scripts%}{%renderer%}</footer></body></html>"""

    app.layout = html.Div([
        header(),
        dcc.Interval(id="tick", interval=2000, n_intervals=0),
        html.Div([
            dcc.Tabs(id="tabs", value="overview", children=[
                dcc.Tab(label="Overview", value="overview", children=[overview()]),
                dcc.Tab(label="Tren SP/PV/OP", value="trend", children=[trend_tab()]),
                dcc.Tab(label="Peringkat Loop", value="ranking", children=[ranking_tab()]),
                dcc.Tab(label="Histori Temuan", value="history", children=[history_tab()]),
                dcc.Tab(label="Status & Evaluasi", value="status", children=[status_tab()]),
            ], colors={"border": LINE, "primary": BLUE, "background": CARD}),
        ], style={"padding": 16}),
    ])

    # ----------------------------------------------------------------- clock
    @app.callback(Output("clock", "children"), Input("tick", "n_intervals"))
    def _clock(_n):
        return datetime.now().strftime("%A, %d %b %Y  %H:%M:%S")

    # -------------------------------------------------------------- overview
    @app.callback(
        Output("kpi-row", "children"),
        Output("overview-body", "children"),
        Input("tick", "n_intervals"),
    )
    def _overview(_n):
        status = store.all_status()
        n_loops = len(enabled_loops)
        pi_values = [s["pi"] for s in status]
        avg_pi_txt = f"{sum(pi_values) / len(pi_values):.1f} / 100" if pi_values else "N/A"
        poor = sum(1 for s in status if s["pi"] < 60)
        alarms = sum(1 for s in status if s["status"] == "Alarm")
        active_alarm = store.active_finding_count("Alarm")

        auto_vals = [
            s["detail"].get("mode", {}).get("auto_availability_pct")
            for s in status if s.get("detail")
        ]
        auto_vals = [v for v in auto_vals if v is not None]
        auto_txt = f"{sum(auto_vals) / len(auto_vals):.1f}%" if auto_vals else "N/A"

        kpis = [
            _kpi("Total Loop Dipantau", str(n_loops),
                 "simulasi" if is_sim else "OPC UA read-only", GREEN),
            _kpi("Loop Performa Buruk", str(poor), "PI < 60", RED),
            _kpi("Loop Alarm", str(alarms), f"{active_alarm} temuan Alarm aktif", AMBER),
            _kpi("Ketersediaan Mode Auto", auto_txt, "dari data mode valid", BLUE),
            _kpi("Rata-rata PI", avg_pi_txt, "formula provisional", PURPLE),
        ]

        status_sorted = sorted(status, key=lambda s: s["pi"])
        rows = []
        for i, s in enumerate(status_sorted, 1):
            loop = loops_by_tag.get(s["tag"])
            color = SEV_COLOR.get(s["status"], MUTED)
            rows.append(html.Tr([
                html.Td(i),
                html.Td([html.B(s["tag"]), " ",
                         html.Span(loop.name if loop else "", style={"color": MUTED})]),
                html.Td(loop.area if loop else "-"),
                html.Td(KIND_LABEL.get(s["worst_kind"], s["worst_kind"] or "-")),
                html.Td(html.B(f"{s['pi']:.1f}", style={"color": color, "fontSize": 15})),
                html.Td(_badge(s["status"], color)),
                html.Td(_fmt_ts(s["ts"])),
            ]))
        ranking = _table(
            ["#", "Tag / Loop", "Area", "Masalah Utama", "PI", "Status", "Update"],
            rows, "Menunggu analisis pertama...",
        )

        open_findings = store.list_findings(limit=200, status="Open")
        recent_findings = store.list_findings(limit=8)
        frows = []
        for f in recent_findings:
            color = SEV_COLOR.get(f["severity"], MUTED)
            frows.append(html.Tr([
                html.Td(_badge(f["severity"], color)),
                html.Td([html.B(f["tag"]), " ",
                         html.Span(KIND_LABEL.get(f["kind"], f["kind"]),
                                   style={"color": MUTED})]),
                html.Td(f["status"]),
                html.Td(_fmt_ts(f["start_ts"])),
            ]))
        recent = _table(["Severity", "Tag / Jenis", "Status", "Mulai"], frows)

        charts_row = html.Div([
            _card([
                _title("Distribusi Jenis Masalah (Temuan Aktif)"),
                dcc.Graph(
                    figure=_problem_distribution_figure(open_findings),
                    config={"displayModeBar": False},
                ),
            ]),
            _card([
                _title("Performa Loop per Area"),
                dcc.Graph(
                    figure=_area_performance_figure(status, loops_by_tag),
                    config={"displayModeBar": False},
                ),
            ]),
        ], style={"display": "grid", "gridTemplateColumns": "1fr 1fr",
                  "gap": 14, "marginBottom": 14})

        tables_row = html.Div([
            _card([_title("Peringkat Loop"), ranking]),
            _card([_title("Temuan Terbaru"), recent]),
        ], style={"display": "grid", "gridTemplateColumns": "1.6fr 1fr", "gap": 14})

        body = html.Div([charts_row, tables_row])
        return kpis, body

    # ----------------------------------------------------------------- trend
    @app.callback(
        Output("trend-graph", "figure"),
        Output("trend-findings", "children"),
        Input("trend-loop", "value"),
        Input("trend-range", "value"),
        Input("tick", "n_intervals"),
    )
    def _trend(tag, seconds, _n):
        if not tag or tag not in loops_by_tag:
            return go.Figure(), ""
        loop = loops_by_tag[tag]
        seconds = int(seconds or 900)
        fig = _trend_figure(store, loop, seconds)
        since = (datetime.now() - timedelta(seconds=seconds)).strftime("%Y-%m-%dT%H:%M:%S")
        found = [f for f in store.list_findings(limit=50, tag=tag)
                 if str(f["start_ts"]) >= since]
        if found:
            items = [
                html.Span([
                    _badge(f["severity"], SEV_COLOR.get(f["severity"], MUTED)),
                    f" {KIND_LABEL.get(f['kind'], f['kind'])} ({_fmt_ts(f['start_ts'])})",
                ], style={"marginRight": 14, "fontSize": 12})
                for f in found[:10]
            ]
            info = html.Div([html.Span("Temuan di rentang ini: ", style={"color": MUTED}),
                             *items], style={"display": "flex", "flexWrap": "wrap", "gap": 6})
        else:
            info = html.Div("Tidak ada temuan pada rentang ini.",
                            style={"color": MUTED, "fontSize": 12})
        return fig, info

    # --------------------------------------------------------------- ranking
    @app.callback(Output("ranking-table", "children"), Input("tick", "n_intervals"))
    def _ranking(_n):
        status = sorted(store.all_status(), key=lambda s: s["pi"])
        rows = []
        for i, s in enumerate(status, 1):
            loop = loops_by_tag.get(s["tag"])
            color = SEV_COLOR.get(s["status"], MUTED)
            d = s["detail"]
            rows.append(html.Tr([
                html.Td(i),
                html.Td(html.B(s["tag"])),
                html.Td(loop.name if loop else "-"),
                html.Td(loop.area if loop else "-"),
                html.Td(html.B(f"{s['pi']:.1f}", style={"color": color})),
                html.Td(KIND_LABEL.get(s["worst_kind"], s["worst_kind"] or "-")),
                html.Td(_explain_loop(s), style={"color": MUTED, "fontSize": 12}),
                html.Td(f"{d.get('deviation', {}).get('badness', 0):.2f}"),
                html.Td(f"{d.get('oscillation', {}).get('badness', 0):.2f}"),
                html.Td(f"{d.get('saturation', {}).get('badness', 0):.2f}"),
                html.Td(f"{d.get('mode', {}).get('badness', 0):.2f}"),
                html.Td(f"{d.get('invalid', {}).get('badness', 0):.2f}"),
                html.Td(_badge(s["status"], color)),
            ]))
        return _table(
            ["#", "Tag", "Nama", "Area", "PI", "Masalah Utama", "Penjelasan / Metrik",
             "Dev", "Osc", "Sat", "Mode", "Invalid", "Status"],
            rows, "Menunggu analisis pertama...",
        )

    # --------------------------------------------------------------- history
    @app.callback(
        Output("ack-msg", "children"),
        Input("ack-btn", "n_clicks"),
        State("ack-id", "value"),
        State("ack-by", "value"),
        State("ack-note", "value"),
        prevent_initial_call=True,
    )
    def _ack_finding(_n_clicks, finding_id, by, note):
        if not finding_id:
            return "Masukkan ID temuan."
        store.acknowledge_finding(int(finding_id), by or "Operator", note or "")
        return f"Temuan #{int(finding_id)} di-acknowledge."

    @app.callback(
        Output("history-table", "children"),
        Input("history-tag", "value"),
        Input("history-kind", "value"),
        Input("history-status", "value"),
        Input("tick", "n_intervals"),
        Input("ack-msg", "children"),
    )
    def _history(tag, kind, status_filter, _n, _ack):
        findings = store.list_findings(
            limit=300,
            tag=tag or None,
            kind=kind or None,
            status=status_filter or None,
        )
        rows = []
        for f in findings:
            color = SEV_COLOR.get(f["severity"], MUTED)
            loop = loops_by_tag.get(f["tag"])
            loop_name = f.get("loop_name") or (loop.name if loop else "-")
            metrics = f.get("metrics") or {}
            detail = ", ".join(
                f"{k}={v}" for k, v in metrics.items() if k not in ("note", "tag")
            )
            refs = []
            if f.get("sp_ref") is not None:
                refs.append(f"SP={f['sp_ref']:.1f}")
            if f.get("pv_ref") is not None:
                refs.append(f"PV={f['pv_ref']:.1f}")
            if f.get("op_ref") is not None:
                refs.append(f"OP={f['op_ref']:.1f}")
            ref_txt = " | ".join(refs) if refs else "-"
            ack_txt = (
                f"Ack ({f.get('acknowledged_by') or '-'})"
                if f.get("acknowledged")
                else "Belum"
            )
            rows.append(html.Tr([
                html.Td(f["id"]),
                html.Td(_fmt_ts(f["start_ts"])),
                html.Td(html.B(f["tag"])),
                html.Td(loop_name),
                html.Td(KIND_LABEL.get(f["kind"], f["kind"])),
                html.Td(_badge(f["severity"], color)),
                html.Td(f["status"]),
                html.Td(ack_txt),
                html.Td(_fmt_ts(f["end_ts"])),
                html.Td(ref_txt, style={"fontSize": 12}),
                html.Td(detail, style={"color": MUTED, "fontSize": 12}),
            ]))
        return _table(
            ["ID", "Mulai", "Tag", "Nama Loop", "Jenis", "Severity",
             "Status", "Ack", "Selesai", "SP/PV/OP", "Metrik"],
            rows,
        )

    # ---------------------------------------------------------------- status
    @app.callback(
        Output("acq-status", "children"),
        Output("pilot-kpi-card", "children"),
        Output("quality-table", "children"),
        Output("mode-trans-table", "children"),
        Output("notif-table", "children"),
        Input("tick", "n_intervals"),
    )
    def _status(_n):
        if pipeline is not None:
            ps = pipeline.status()
            col = ps["collector"]
            eng = ps["engine"]
            acq = _card([
                _title("Status Akuisisi & Engine"),
                html.Div([
                    html.Div([
                        html.Div([html.B("Collector: "),
                                  _badge("OK" if col["ok"] else "GAGAL",
                                         GREEN if col["ok"] else RED)]),
                        html.Div(f"Mode: {settings.acquisition.source} ({col['source']})",
                                 style={"color": MUTED, "fontSize": 12}),
                        html.Div(f"Sampel valid tersimpan: {col['count']} | "
                                 f"Event kualitas ditolak: {col.get('rejected', 0)} | "
                                 f"Terakhir: {_fmt_ts(col['last_ts'])}",
                                 style={"color": MUTED, "fontSize": 12}),
                    ]),
                    html.Div([
                        html.Div([html.B("Engine: "),
                                  _badge("OK" if eng["ok"] else "GAGAL",
                                         GREEN if eng["ok"] else RED)]),
                        html.Div(f"Siklus analisis: {eng['cycles']} | "
                                 f"Terakhir: {_fmt_ts(eng['last_run'])}",
                                 style={"color": MUTED, "fontSize": 12}),
                    ]),
                ], style={"display": "flex", "gap": 40, "flexWrap": "wrap"}),
            ])
        else:
            acq = _card("Pipeline tidak aktif.")

        report = build_report(store, loops, hours=1, simulated=is_sim)
        rk = report["kpi"]
        pilot_kpi = _card([
            _title("Ringkasan KPI Pilot (1 Jam Terakhir)"),
            html.Div([
                html.Div([html.Div("Data Availability", style={"color": MUTED, "fontSize": 12}),
                          html.B(f"{rk['avg_data_availability_pct']}%")]),
                html.Div([html.Div("Auto Availability", style={"color": MUTED, "fontSize": 12}),
                          html.B(f"{rk['auto_mode_availability_pct']}%"
                                 if rk["auto_mode_availability_pct"] is not None else "N/A")]),
                html.Div([html.Div("System Availability", style={"color": MUTED, "fontSize": 12}),
                          html.B(f"{rk['system_availability_pct']}%"
                                 if rk["system_availability_pct"] is not None else "N/A")]),
                html.Div([html.Div("Avg Detection Latency", style={"color": MUTED, "fontSize": 12}),
                          html.B(f"{rk['avg_detection_latency_s']}s"
                                 if rk["avg_detection_latency_s"] is not None else "N/A")]),
                html.Div([html.Div("False Positive Rate", style={"color": MUTED, "fontSize": 12}),
                          html.B(f"{rk['false_positive_rate']}"
                                 if rk["false_positive_rate"] is not None else "N/A")]),
            ], style={"display": "flex", "gap": 32, "flexWrap": "wrap"}),
        ])

        rows = []
        for loop in loops:
            st = store.sample_stats(loop.tag, 3600)
            color = GREEN if st["bad_pct"] < 5 else (AMBER if st["bad_pct"] < 20 else RED)
            rows.append(html.Tr([
                html.Td(html.B(loop.tag)),
                html.Td(loop.name),
                html.Td(loop.area),
                html.Td(st["count"]),
                html.Td(f"{st['bad_pct']:.1f}%", style={"color": color}),
                html.Td(_fmt_ts(st["last_ts"])),
            ]))
        quality = _card([
            _title("Kualitas Data (1 jam terakhir)"),
            _table(["Tag", "Nama", "Area", "Sampel", "Invalid %", "Terakhir"], rows),
        ])

        trans = store.list_mode_transitions(limit=30)
        trows = [
            html.Tr([
                html.Td(_fmt_ts(t["ts"])),
                html.Td(html.B(t["tag"])),
                html.Td(t["from_mode"]),
                html.Td(t["to_mode"]),
                html.Td(f"{t['gap_seconds']:.1f}s"),
            ])
            for t in trans
        ]
        trans_tbl = _table(["Waktu", "Tag", "Dari", "Ke", "Jeda"], trows,
                           "Belum ada transisi mode tercatat.")

        notifs = store.list_notifications(limit=50)
        nrows = []
        for n in notifs:
            color = SEV_COLOR.get(n["severity"], MUTED)
            nrows.append(html.Tr([
                html.Td(_fmt_ts(n["ts"])),
                html.Td(html.B(n["tag"])),
                html.Td(KIND_LABEL.get(n["kind"], n["kind"])),
                html.Td(_badge(n["severity"], color)),
                html.Td(n["channel"]),
                html.Td(n["status"]),
            ]))
        notif = _table(["Waktu", "Tag", "Jenis", "Severity", "Kanal", "Status"], nrows,
                       "Belum ada notifikasi terkirim.")

        return acq, pilot_kpi, quality, trans_tbl, notif

    return app
