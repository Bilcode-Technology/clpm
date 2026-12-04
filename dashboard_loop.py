"""Control Loop Performance Monitoring: panel atas = data real-time OPC UA, panel lain = DATA CONTOH.

Jalankan : python dashboard_loop.py
Buka     : http://172.18.11.169:8051
"""
import threading
import time
from collections import deque
from datetime import datetime, timedelta

import numpy as np
import plotly.graph_objects as go
from asyncua.sync import Client
from dash import Dash, Input, Output, dcc, html
from plotly.subplots import make_subplots

CARD, LINE, TEXT, MUTED = "#0f1f3d", "#1d3159", "#e6edf7", "#8fa3c4"
RED, AMBER, GREEN, BLUE, PURPLE, ORANGE = "#ef4a5a", "#f5a623", "#3fbf6f", "#3b82f6", "#a78bfa", "#fb923c"
STATUS = {"Alarm": RED, "Warning": AMBER, "Normal": GREEN}
NOBG = "rgba(0,0,0,0)"

# ---------- Data contoh (nanti diganti data asli dari OPC UA) ----------
KPI = [  # judul, nilai, keterangan, warna
    ("Total Loops Monitored", "152", "DCS / Historian", GREEN),
    ("Poor Performance Loops", "18", "(11.8%)  ▲ 3 vs last week", RED),
    ("Loops in Alarm", "6", "(3.9%)  ▼ 2 vs last week", AMBER),
    ("Auto Mode Availability", "92.4%", "▲ 1.2% vs last week", BLUE),
    ("Average Loop Performance Index", "78.6 / 100", "▲ 4.3 vs last week", PURPLE),
]
LOOP = [  # tag, nama, area, masalah, performance index, status
    ("TI-1025", "Kiln Inlet Temperature", "Kiln", "Deviasi tinggi", 42, "Alarm"),
    ("PI-3401", "Calciner Pressure", "Calciner", "Osilasi", 48, "Warning"),
    ("FI-2103", "Coal Mill Feed Flow", "Raw Mill", "Output saturasi", 55, "Warning"),
    ("TI-2208", "Cooler Inlet Temp", "Cooler", "Respons lambat", 61, "Warning"),
    ("PV-1187", "Kiln Hood Pressure", "Kiln", "Deviasi tinggi", 63, "Warning"),
    ("FC-3205", "Fuel Flow", "Kiln", "Osilasi", 67, "Normal"),
    ("LI-4120", "Raw Mill Level", "Raw Mill", "Output saturasi", 69, "Normal"),
    ("PT-5010", "ID Fan Discharge Press", "Fan", "Respons lambat", 72, "Normal"),
    ("TT-6601", "Preheater Temp", "Preheater", "Deviasi tinggi", 75, "Normal"),
    ("FI-3307", "AF Flow", "Kiln", "Osilasi", 76, "Normal"),
]
MASALAH = [("Deviasi tinggi", 7, RED), ("Osilasi", 5, AMBER), ("Output saturasi", 4, BLUE), ("Respons lambat", 2, PURPLE)]
AREA = [("Kiln", 68), ("Calciner", 72), ("Raw Mill", 76), ("Coal Mill", 80), ("Cooler", 83), ("Preheater", 87)]
ALERT = [  # tag, keterangan, area, jam, warna
    ("TI-1025", "Deviasi tinggi – PV tidak mencapai SP", "Kiln", "09:12", RED),
    ("PI-3401", "Osilasi – fluktuasi tekanan", "Calciner", "08:47", AMBER),
    ("FI-2103", "Output saturasi – OP 100%", "Raw Mill", "07:55", AMBER),
    ("TI-2208", "Respons lambat – waktu settling > 300s", "Cooler", "06:32", AMBER),
    ("PV-1187", "Deviasi tinggi – PV di bawah SP", "Kiln", "05:50", RED),
    ("FI-3205", "Masuk mode Manual", "Kiln", "04:21", BLUE),
    ("PT-5010", "Alarm high", "Fan", "03:15", RED),
    ("LI-4120", "Output saturasi – OP 0%", "Raw Mill", "02:37", AMBER),
]
CONTOH = [  # judul, tag, nama, label, warna, satuan, rentang sumbu, metrik, rekomendasi
    ("Contoh 1 – Deviasi Tinggi", "TI-1025", "Kiln Inlet Temperature", "High Deviation", RED, "°C", [900, 1300],
     [("Deviasi rata-rata", "-58.2 °C"), ("Waktu di luar batas", "62%"), ("Performance Index", "42 / 100")],
     "Cek tuning PID, kondisi sensor, dan respons aktuator bahan bakar."),
    ("Contoh 2 – Osilasi", "PI-3401", "Calciner Pressure", "Oscillating", AMBER, "kPa", [100, 200],
     [("Amplitudo osilasi", "±18.5 kPa"), ("Frekuensi", "0.12 Hz"), ("Performance Index", "48 / 100")],
     "Periksa tuning PID dan kemungkinan interaksi antar loop."),
    ("Contoh 3 – Output Saturasi", "FI-2103", "Coal Mill Feed Flow", "Output Saturation", AMBER, "t/h", [0, 400],
     [("OP di batas", "87% (100%)"), ("Durasi", "2h 45m"), ("Performance Index", "55 / 100")],
     "Cek kapasitas valve/aktuator dan kemungkinan perlunya retuning."),
    ("Contoh 4 – Respons Lambat", "TI-2208", "Cooler Inlet Temp", "Slow Response", PURPLE, "°C", [100, 300],
     [("Settling time", "> 320 s"), ("Error steady state", "12.7 °C"), ("Performance Index", "61 / 100")],
     "Periksa tuning PID, respon instrumen, dan kemungkinan masalah pada final control element."),
]
SIDE = ["Overview", "Loop Performance", "Trend Analysis", "Alarm & Event", "Report", "Settings"]

# ---------- Koneksi OPC UA (data real-time) ----------
URL = "opc.tcp://172.16.2.221:57888/opcExpert"
LIVE = {  # nama tampilan: NodeId
    "Kiln feed": "ns=3;s=ABB.AfwOpcDaSurrogate.1->DASBOARD_40:TONASA4_Kiln_Feed",
    "Kiln feed1 (tph)": "ns=3;s=ABB.AfwOpcDaSurrogate.1->DASBOARD_40:TONASA4_KilnFeed1",
    "Kiln feed2 (tph)": "ns=3;s=ABB.AfwOpcDaSurrogate.1->DASBOARD_40:TONASA4_KilnFeed2",
}
riwayat = deque(maxlen=600)  # isi: (waktu, {nama: nilai}); 600 titik = 10 menit
status = {"ok": False, "pesan": "Menghubungkan...", "galat": {}}
lock = threading.Lock()


def poller():
    """Thread latar: baca OPC UA tiap detik, sambung ulang otomatis kalau putus."""
    while True:
        client = None
        try:
            client = Client(URL, timeout=5)
            client.connect()
            nodes = {n: client.get_node(i) for n, i in LIVE.items()}
            status.update(ok=True, pesan="Terhubung")
            while True:
                nilai, galat = {}, {}
                for n, node in nodes.items():
                    try:
                        nilai[n] = node.read_value()
                    except Exception as e:
                        nilai[n], galat[n] = None, str(e)
                if len(galat) == len(nodes):  # semua gagal: anggap koneksi putus
                    raise RuntimeError(next(iter(galat.values())))
                status["galat"] = galat
                with lock:
                    riwayat.append((datetime.now(), nilai))
                time.sleep(1)
        except Exception as e:
            status.update(ok=False, pesan=f"Gagal: {e}")
        finally:
            if client is not None:
                try:
                    client.disconnect()
                except Exception:
                    pass
        time.sleep(5)  # jeda sebelum mencoba sambung lagi


def fmt(v):
    if v is None:
        return "-"
    return f"{v:.2f}" if isinstance(v, float) else str(v)


N = 240
T0 = datetime.now().replace(hour=8, minute=0, second=0, microsecond=0)
X = [T0 + timedelta(minutes=2 * k) for k in range(N)]


def serie(i):
    """Data SP / PV / OP acak untuk keempat contoh grafik."""
    r = np.random.default_rng(i)
    t = np.linspace(0, 1, N)

    def ns(s, k=12):  # noise halus
        return np.convolve(r.normal(0, s, N + k - 1), np.ones(k) / k, mode="valid")

    if i == 0:  # deviasi tinggi: PV rata-rata di bawah SP
        sp = np.full(N, 1200.0)
        pv = 1142 + 35 * np.sin(6 * t) + ns(40)
        op = 62 + 9 * np.sin(6 * t + 1) + ns(8)
    elif i == 1:  # osilasi
        sp = np.full(N, 150.0)
        pv = 150 + 18.5 * np.sin(2 * np.pi * 24 * t) + ns(6, 3)
        op = 50 + 28 * np.sin(2 * np.pi * 24 * t + 2) + ns(5, 3)
    elif i == 2:  # output saturasi: OP menempel di 100%
        sp = np.full(N, 300.0)
        pv = 265 + ns(50)
        op = 110 + ns(30)
    else:  # respons lambat: PV mengejar SP dengan lambat
        sp = np.where(t < 0.3, 150.0, np.where(t < 0.65, 230.0, 190.0))
        pv = np.empty(N)
        pv[0] = 150.0
        for k in range(1, N):
            pv[k] = pv[k - 1] + (sp[k] - pv[k - 1]) / 30
        pv = pv + ns(3)
        op = 40 + (sp - 150) * 0.4 + ns(2)
    return sp, pv, np.clip(op, 0, 100)


def tren(i):
    sp, pv, op = serie(i)
    fig = make_subplots(specs=[[{"secondary_y": True}]])
    fig.add_trace(go.Scatter(x=X, y=sp, name="SP", line=dict(color="#dfe8f5", width=1.2, dash="dash")))
    fig.add_trace(go.Scatter(x=X, y=pv, name="PV", line=dict(color=BLUE, width=1.6)))
    fig.add_trace(go.Scatter(x=X, y=op, name="OP", line=dict(color=ORANGE, width=1.4)), secondary_y=True)
    fig.update_layout(
        height=230, margin=dict(l=48, r=44, t=30, b=28), paper_bgcolor=NOBG, plot_bgcolor=NOBG,
        font=dict(color=MUTED, size=11), hovermode="x unified",
        legend=dict(orientation="h", x=0.5, xanchor="center", y=1.2),
    )
    fig.update_xaxes(tickformat="%H:%M", gridcolor=LINE)
    fig.update_yaxes(range=CONTOH[i][6], gridcolor=LINE, title_text=CONTOH[i][5], secondary_y=False)
    fig.update_yaxes(range=[0, 100], showgrid=False, title_text="OP %", secondary_y=True)
    return fig


def spark(warna, seed):
    y = np.cumsum(np.random.default_rng(seed).normal(0, 1, 14))
    fig = go.Figure(go.Scatter(y=y, mode="lines", line=dict(color=warna, width=1.5)))
    fig.update_layout(margin=dict(l=0, r=0, t=0, b=0), paper_bgcolor=NOBG, plot_bgcolor=NOBG,
                      xaxis_visible=False, yaxis_visible=False)
    return dcc.Graph(figure=fig, config={"staticPlot": True}, style={"width": 90, "height": 28})


def donat():
    fig = go.Figure(go.Pie(
        labels=[m[0] for m in MASALAH], values=[m[1] for m in MASALAH], hole=0.66, sort=False, textinfo="none",
        marker=dict(colors=[m[2] for m in MASALAH], line=dict(color=CARD, width=2)),
    ))
    fig.update_layout(showlegend=False, margin=dict(l=0, r=0, t=0, b=0), paper_bgcolor=NOBG,
                      annotations=[dict(text="<b>18</b><br>Loop", showarrow=False, font=dict(size=16, color=TEXT))])
    return dcc.Graph(figure=fig, config={"displayModeBar": False}, style={"width": 160, "height": 160, "flex": "none"})


# ---------- Komponen tampilan ----------
def kartu(children, **extra):
    return html.Div(children, style={"background": CARD, "border": f"1px solid {LINE}", "borderRadius": 8,
                                     "padding": 14, **extra})


def judul(t, mt=0):
    return html.Div(t, style={"fontWeight": 600, "fontSize": 15, "margin": f"{mt}px 0 10px"})


def kpi(nama, nilai, sub, w):
    ikon = html.Div(style={"width": 44, "height": 44, "borderRadius": 10, "background": w, "flex": "none"})
    teks = html.Div([
        html.Div(nama, style={"fontSize": 13}),
        html.Div(nilai, style={"fontSize": 30, "fontWeight": 700, "lineHeight": "1.2"}),
        html.Div(sub, style={"fontSize": 12, "color": MUTED}),
    ])
    return kartu([ikon, teks], display="flex", gap=12, alignItems="center")


def tabel():
    th = {"textAlign": "left", "color": MUTED, "fontWeight": 500, "fontSize": 12, "padding": "6px 4px"}
    kop = html.Tr([html.Th(h, style=th) for h in
                   ["No", "Tag / Loop Name", "Area", "Issue", "Performance Index", "Trend (7d)", "Status"]])
    isi = []
    for no, (tag, nama, area, masalah, pi, st) in enumerate(LOOP, 1):
        w = STATUS[st]
        lencana = html.Span(st, style={"background": w, "color": "#fff" if st == "Alarm" else "#0a1428",
                                       "padding": "3px 12px", "borderRadius": 4, "fontSize": 12, "fontWeight": 600})
        isi.append(html.Tr([
            html.Td(no),
            html.Td([html.B(tag), "  ", html.Span(nama, style={"color": MUTED})]),
            html.Td(area),
            html.Td(masalah),
            html.Td(html.B(pi, style={"color": w, "fontSize": 15})),
            html.Td(spark(w, no)),
            html.Td(lencana),
        ]))
    return kartu([judul("Top 10 Loop dengan Performa Terburuk"), html.Table([html.Thead(kop), html.Tbody(isi)])])


def panel_masalah():
    total = sum(m[1] for m in MASALAH)
    legenda = html.Div([
        html.Div([
            html.Span(style={"width": 10, "height": 10, "background": c, "borderRadius": 2, "display": "inline-block"}),
            n,
            html.Span(f"{v} ({v / total:.1%})", style={"color": MUTED, "marginLeft": "auto"}),
        ], style={"display": "flex", "gap": 8, "alignItems": "center", "fontSize": 13, "margin": "7px 0"})
        for n, v, c in MASALAH
    ], style={"flex": 1})
    bars = [html.Div([
        html.Div(n, style={"width": 70, "fontSize": 13}),
        html.Div(html.Div(style={"width": f"{v}%", "height": "100%", "borderRadius": 5,
                                 "background": "linear-gradient(90deg,#2faa5c,#7bdc6a)"}),
                 style={"flex": 1, "height": 10, "borderRadius": 5, "background": "#1a2b4d"}),
        html.Div(f"{v}%", style={"width": 40, "textAlign": "right", "fontSize": 13, "color": MUTED}),
    ], style={"display": "flex", "alignItems": "center", "gap": 10, "margin": "8px 0"}) for n, v in AREA]
    return kartu([
        judul("Distribusi Jenis Masalah"),
        html.Div([donat(), legenda], style={"display": "flex", "alignItems": "center", "gap": 14}),
        judul("Performa Loop per Area", 16),
        *bars,
    ])


def panel_alert():
    item = [html.Div([
        html.Div("!", style={"width": 22, "height": 22, "lineHeight": "22px", "borderRadius": "50%", "background": w,
                             "color": "#fff", "textAlign": "center", "fontWeight": 700, "fontSize": 13, "flex": "none"}),
        html.Div([html.Div([html.B(tag), "  ", teks], style={"fontSize": 13}),
                  html.Div(f"{jam}  |  {area}", style={"fontSize": 12, "color": MUTED})]),
    ], style={"display": "flex", "gap": 10, "padding": "8px 0", "borderTop": f"1px solid {LINE}"})
        for tag, teks, area, jam, w in ALERT]
    return kartu([judul("Recent Alerts & Events"), *item])


def contoh(i):
    judul_, tag, nama, label, w, _satuan, _rentang, metrik, rek = CONTOH[i]
    return kartu([
        html.Div([
            html.B(judul_),
            html.Span(label, style={"border": f"1px solid {w}", "color": w, "borderRadius": 5,
                                    "padding": "2px 10px", "fontSize": 12}),
        ], style={"display": "flex", "justifyContent": "space-between", "alignItems": "center"}),
        html.Div([html.B(tag), "  ", html.Span(nama, style={"color": MUTED})], style={"margin": "6px 0"}),
        dcc.Graph(figure=tren(i), config={"displayModeBar": False}),
        html.Div([html.Div([html.Div(k, style={"fontSize": 11, "color": MUTED}), html.B(v)]) for k, v in metrik],
                 style={"display": "flex", "justifyContent": "space-between", "margin": "8px 0"}),
        html.Div([html.B("Rekomendasi"), html.Div(rek, style={"fontSize": 12})],
                 style={"border": f"1px solid {w}", "borderRadius": 6, "padding": "8px 10px"}),
    ])


def panel_live():
    return kartu([
        html.Div([
            judul("Data Real-time (OPC UA)"),
            html.Div(id="live-status", style={"fontSize": 13}),
        ], style={"display": "flex", "justifyContent": "space-between"}),
        html.Div(id="live-nilai", style={"display": "flex", "gap": 48, "flexWrap": "wrap", "marginBottom": 10}),
        dcc.Graph(id="live-grafik", config={"displayModeBar": False}),
        html.Div("Panel di bawah ini masih DATA CONTOH, belum terhubung ke OPC UA.",
                 style={"fontSize": 12, "color": AMBER}),
        dcc.Interval(id="tick", interval=1000),
    ])


def menu(t, aktif):
    return html.Div(t, style={"padding": "12px 18px", "fontSize": 14, "color": TEXT if aktif else MUTED,
                              "background": "#1d5bd6" if aktif else "transparent"})


def make_header():
    return html.Div([
        html.Div([
            html.Div("Control Loop Performance Monitoring", style={"fontSize": 22, "fontWeight": 700}),
            html.Div("From Data to Insight  |  Better Control  |  Higher Reliability",
                     style={"fontSize": 13, "color": MUTED}),
        ]),
        html.Div([
            html.Div([html.B("PT Semen Tonasa"), html.Div("Plant 4/5  |  Process Control",
                                                         style={"fontSize": 12, "color": MUTED})]),
            html.Div(jam_sekarang(), id="jam", style={"fontSize": 13}),
            html.Div([html.Span("● ", style={"color": GREEN}), "System Online"], style={"fontSize": 13}),
        ], style={"display": "flex", "gap": 28, "alignItems": "center"}),
    ], style={"display": "flex", "justifyContent": "space-between", "alignItems": "center",
              "padding": "12px 22px", "background": "#0c1a36", "borderBottom": f"1px solid {LINE}"})

app = Dash(__name__)
app.title = "Control Loop Performance Monitoring"
app.index_string = """<!DOCTYPE html>
<html><head>{%metas%}<title>{%title%}</title>{%favicon%}{%css%}
<style>body{margin:0;background:#0a1428;color:#e6edf7;font-family:'Segoe UI',system-ui,sans-serif}
table{border-collapse:collapse;width:100%}td{padding:6px 4px;border-top:1px solid #1d3159;font-size:13px}</style>
</head><body>{%app_entry%}<footer>{%config%}{%scripts%}{%renderer%}</footer></body></html>"""

app.layout = html.Div([
    header,
    html.Div([
        html.Div([menu(t, t == "Overview") for t in SIDE],
                 style={"width": 175, "flex": "none", "background": "#0c1a36", "minHeight": "100vh", "paddingTop": 8}),
        html.Div([
            panel_live(),
            html.Div([kpi(*k) for k in KPI], style={"display": "grid", "gridTemplateColumns": "repeat(5, 1fr)", "gap": 14}),
            html.Div([tabel(), panel_masalah(), panel_alert()],
                     style={"display": "grid", "gridTemplateColumns": "2.1fr 1.25fr 1fr", "gap": 14}),
            html.Div([contoh(i) for i in range(4)],
                     style={"display": "grid", "gridTemplateColumns": "repeat(4, 1fr)", "gap": 14}),
        ], style={"flex": 1, "minWidth": 0, "padding": 16, "display": "grid", "gap": 14}),
    ], style={"display": "flex"}),
])

@app.callback(
    Output("live-status", "children"),
    Output("live-status", "style"),
    Output("live-nilai", "children"),
    Output("live-grafik", "figure"),
    Input("tick", "n_intervals"),
)
def live(_n):
    with lock:
        snap = list(riwayat)
    terakhir = snap[-1][1] if snap else {}
    fig = make_subplots(rows=len(LIVE), cols=1, shared_xaxes=True, subplot_titles=list(LIVE))
    angka = []
    for i, nama in enumerate(LIVE, 1):
        fig.add_trace(go.Scatter(x=[t for t, _ in snap], y=[v[nama] for _, v in snap], mode="lines",
                                 line=dict(color=BLUE, width=1.6)), row=i, col=1)
        isi = [
            html.Div(nama, style={"fontSize": 13, "color": MUTED}),
            html.Div(fmt(terakhir.get(nama)), style={"fontSize": 34, "fontWeight": 700}),
        ]
        galat = status["galat"].get(nama)
        if galat:
            isi.append(html.Div(galat[:70], style={"fontSize": 11, "color": RED}))
        angka.append(html.Div(isi))
    fig.update_layout(height=190 * len(LIVE), showlegend=False, paper_bgcolor=NOBG, plot_bgcolor=NOBG,
                      font=dict(color=MUTED, size=11), margin=dict(l=48, r=10, t=28, b=28), uirevision="tetap")
    fig.update_xaxes(tickformat="%H:%M:%S", gridcolor=LINE)
    fig.update_yaxes(gridcolor=LINE)
    fig.update_annotations(font=dict(color=MUTED, size=12))
    gaya = {"fontSize": 13, "color": GREEN if status["ok"] else RED}
    return f"● {status['pesan']}", gaya, angka, fig


if __name__ == "__main__":
    threading.Thread(target=poller, daemon=True).start()
    app.run(host="0.0.0.0",debug=False, port=8051)  # port 8051 agar tidak bentrok dengan dashboard OPC UA di port 8050
