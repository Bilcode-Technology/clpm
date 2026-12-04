# Control Loop Performance Monitoring (CLPM)

Aplikasi pemantauan performa loop kontrol industri (DCS/OPC UA) untuk PT Semen Tonasa. Menampilkan data real-time, indeks performa loop, alarm, dan rekomendasi perbaikan tuning PID melalui dashboard berbasis web.

## Fitur

- Koneksi real-time ke OPC UA Server (`opcua`/`simulator`)
- Dashboard interaktif (Dash + Plotly): KPI, tabel performa loop, distribusi masalah, alarm & event
- Analisis degradasi loop: deviasi, osilasi, output saturasi, respons lambat
- Simulasi data untuk pengujian tanpa hardware
- Simpan hasil analisis ke database lokal

## Struktur Project

```
IOT/
├── run.py                 # Entry point aplikasi (simulator + dashboard)
├── dashboard_loop.py      # Dashboard standalone (port 8051)
├── requirements.txt       # Dependensi Python
├── clpm/                  # Paket inti aplikasi
│   ├── __init__.py
│   ├── analyzer.py        # Analisis performa loop
│   ├── config.py          # Konfigurasi & pengaturan
│   ├── dashboard.py       # Aplikasi dashboard Flask/Dash
│   ├── notifications.py   # Notifikasi alarm
│   ├── pipeline.py        # Alur pengolahan data
│   └── store.py           # Akses database
├── config/                # Konfigurasi lokal (tidak di-push)
├── data/                  # Data yang dihasilkan (tidak di-push)
├── tests/                 # Uji coba
├── .gitignore             # File yang diabaikan Git
└── README.md              # Dokumentasi ini
```

## Persyaratan

- Python 3.9+
- `pip install -r requirements.txt`

Dependensi utama:
- `numpy`
- `dash`
- `plotly`
- `asyncua`

## Instalasi

```bash
# Clone repository
git clone <url-repo>
cd IOT

# Buat virtual environment (opsional tapi disarankan)
python -m venv .venv
source .venv/bin/activate   # Linux/macOS
# .venv\Scripts\activate    # Windows

# Install dependensi
pip install -r requirements.txt
```

## Cara Menjalankan

### 1. Simulator + Dashboard (default)
```bash
python run.py
```
Buka browser di: `http://127.0.0.1:8050`

### 2. Data live dari OPC UA (read-only)
```bash
python run.py --source opcua
```

### 3. Uji headless (tanpa dashboard)
```bash
python run.py --duration 30 --no-dashboard
```

### 4. Dashboard standalone (port 8051)
```bash
python dashboard_loop.py
```
Buka browser di: `http://127.0.0.1:8051`

### Opsi CLI `run.py`

| Opsi | Keterangan |
|------|------------|
| `--source` | `simulator` (default) atau `opcua` |
| `--loops-file` | Path JSON konfigurasi tag & ambang batas loop |
| `--host` | Host dashboard (default dari `SETTINGS`) |
| `--port` | Port dashboard |
| `--duration` | Jalankan X detik lalu berhenti (uji headless) |
| `--no-dashboard` | Nonaktifkan dashboard web |

## Contoh Output

```
[CLPM] source=simulator db=clpm.db
[CLPM] collector=running samples=120 engine=ok cycles=10 findings=5
  - TI-1025   High Deviation   high    open
  - PI-3401   Oscillating      medium  open
```

## Catatan

- Folder `config/`, `data/`, dan `.venv/` tidak di-push ke Git (lihat `.gitignore`).
- File `.env` berisi rahasia lokal, jangan commit ke repository.
- Dashboard standalone (`dashboard_loop.py`) menggunakan port `8051` agar tidak bentrok dengan dashboard OPC UA di port `8050`.

## Lisensi

Internal project — PT Semen Tonasa.
