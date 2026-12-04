"""CLPM - Control Loop Performance Monitoring.

Paket ini memisahkan tanggung jawab sesuai fase kurikulum:
- config.py        : Fase 1 - scope, daftar control loop pilot, ambang batas
- feasibility.py   : Fase 1 - pemeriksaan akses & kualitas data
- models.py        : struktur data inti
- store.py         : Fase 2 - penyimpanan (SQLite time-series)
- sources.py       : Fase 2 - akuisisi read-only (simulator & OPC UA)
- pipeline.py      : Fase 2 - collector + engine
- detectors.py     : Fase 3 - algoritma deteksi
- analyzer.py      : Fase 3 - lifecycle temuan + Performance Index
- notifications.py : Fase 4 - notifikasi (dedup + cooldown)
- dashboard.py     : Fase 4 - dashboard
- validator.py     : Fase 5/6 - validasi pilot, false positive, KPI
"""

__version__ = "1.0.0"
