# Attendance (v2, attendance-only)

Local attendance system for a small office (kiosk + admin panel). It does **not** handle salary/payroll.

## What it does

- **Kiosk**: button press, 3-second countdown, 5 webcam photos, local face match.
- **Check in / check out** for morning/afternoon/night shifts (configurable).
- **PIN fallback (safeguarded)**: if face match fails, employee enters PIN and the kiosk captures photos; the attempt goes to admin review and **does not count until approved**. A photo is required.
- **Attendance rules**: Mon–Sat working days, holidays, late check-in can be marked half-day, missing checkout auto-closes at shift end (flagged for review/manual fix).
- **Overtime (timed + approved)**: admin records start/end time; entry is pending until approved. Approved minutes are shown in profile/export. Late checkout alone never creates overtime.
- **Employee profile**: calendar view (present/half day/absent/holiday/pending) + month summary.
- **Export**: monthly attendance CSV export (no money).

## Run (local)

```bash
cd /home/calm/SS-freelancer/attendance-v2
python3.11 -m venv venv
venv/bin/pip install -r requirements.txt
cp .env.example .env   # edit secrets
FACE_MODE=real venv/bin/python -m uvicorn app.main:app --host 0.0.0.0 --port 8000
```

Open kiosk: `http://localhost:8000` (webcam works on localhost/HTTPS).  
Admin: `http://localhost:8000/admin`.

## Tests

```bash
venv/bin/python -m pytest -q
```

## Notes

- Face model `insightface buffalo_l` is for non-commercial research use; use a properly licensed model for commercial use.
- Data lives in `./data/` (SQLite DB, models, review snapshots). Back it up.
