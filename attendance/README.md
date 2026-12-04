# Attendance & monthly salary reports

A small self-hosted attendance system for a single location.

- **Kiosk web page**: press Check In / Check Out, a 3-second countdown, then 5 photos.
- **Face recognition runs locally** (no cloud face API). Unknown or low-confidence captures go to an admin review queue.
- **Shifts**: morning / afternoon / night, configurable; per-day overrides for shift changes.
- **Rules**: check-in + check-out, late > 4 hours = half day, 3 free absent days per month, deductions from the 4th unit.
- **Monthly report**: draft → review → approve → email PDF + CSV, then a Discord ping with no salary data.
- **Low maintenance**: one FastAPI service, one SQLite file, one Docker Compose stack.

## Quick start

Requirements: Docker + Docker Compose, a webcam, and a machine that stays on.

```bash
cd /home/calm/SS-freelancer/attendance

# 1. Edit configuration
[ -f .env ] || cp .env.example .env
nano .env

# 2. Build and start
docker compose up -d --build

# 3. Open
#    Kiosk: http://localhost:8000
#    Admin: http://localhost:8000/admin   (password from ADMIN_PASSWORD)
```

The first build installs insightface/onnxruntime and can take several minutes. The face
model (~300 MB) downloads automatically into `data/models/` on the first real capture or
enrollment, so the very first enrollment may take a little longer.

> **Change `ADMIN_PASSWORD` and `SESSION_SECRET` before real use.**

> **Face model licence:** InsightFace's `buffalo_l` pretrained model is licensed for
> non-commercial research use only. This app is fine for personal/testing use as shipped.
> For a commercial office, review the current InsightFace model licence and arrange a
> commercially licensed model before relying on face matching. PIN fallback is still available,
> but it requires a photo and admin approval.

## First-time setup

1. **Shifts** → set the real morning/afternoon/night timings. The seeded times are placeholders.
   Tick “crosses midnight” for the night shift.
2. **Employees** → add each person with name, salary, default shift, and optionally a PIN.
   Saving a new employee takes you straight to **Enroll face**.
3. **Enroll face** → capture 5 frames in good light. Only the embedding is stored, not the photos.
4. **Holidays** → add paid/unpaid holidays for the month (can be done later).
5. **Assignments** → only needed when someone works a different shift for a specific day.

## How attendance is computed

- Each check-in/check-out becomes an event with a confidence score and a `work_date`.
- Night shifts that cross midnight are attributed to the previous day (before noon).
- If no check-in exists for a scheduled Mon–Sat working day → **absent** (1 unit).
- If check-in is more than `late_half_day_hours` (default 4) after shift start → **half day** (0.5 unit).
- If check-out is missing after shift end → auto-closed at shift end, flagged `missing_out` for review.
- Low confidence / no face / multiple faces → **review queue** with a snapshot of the attempt.
  Admin identifies the person, assigns the employee, and approves; the snapshot is then deleted.
- **PIN fallback** takes the same photos and goes to the review queue with the claimed employee
  prefilled. It does **not** count as attendance until an admin approves the photo, so a shared
  PIN cannot mark someone present on its own.
- Manual overrides in **Daily** always win over computed values and survive recalculation.

### Salary formula

```
working_days = Mon–Sat in month − unpaid holidays
daily_wage   = monthly_salary / working_days
chargeable   = max(0, total_absence_units − grace_days)
deduction    = chargeable × daily_wage
net_salary   = monthly_salary − deduction + overtime
```

Paid holidays count as present. Half days count as 0.5 toward the grace and deduction.
Overtime is entered separately in **Overtime** and added to the report.

## Monthly workflow

1. Go to **Reports**, choose the month, click **Generate draft**.
2. Review the table. Fix anomalies in **Daily** or **Review**, then regenerate if needed.
3. Click **Approve & send**:
   - PDF + CSV are emailed to `SMTP_TO`.
   - Discord receives only “Attendance report ready for YYYY-MM.”
4. Files stay downloadable from the admin panel.

Nothing is emailed automatically; approval is always manual.

## Notifications configuration

### Email (SMTP)

Set in `.env`:

```env
SMTP_HOST=smtp.gmail.com
SMTP_PORT=587
SMTP_USER=you@gmail.com
SMTP_PASSWORD=your-app-password
SMTP_FROM=you@gmail.com
SMTP_TO=owner@example.com
SMTP_TLS=starttls   # or ssl / none
```

For Gmail, use an App Password, not your normal account password.

### Discord

Create a channel webhook (Channel settings → Integrations → Webhooks), then:

```env
DISCORD_WEBHOOK_URL=https://discord.com/api/webhooks/...
```

The ping never contains salary data.

Restart after changing `.env`:

```bash
docker compose up -d
```

## Camera / kiosk notes

Browsers only allow camera access on **HTTPS or `localhost`**.

- Run the kiosk browser on the same machine as the app: `http://localhost:8000` works.
- If you open the kiosk from another device over plain HTTP, the camera will be blocked.
  Put a reverse proxy with HTTPS in front (Caddy is easy) or run the browser locally.

Fullscreen kiosk example:

```bash
chromium --kiosk --app=http://localhost:8000
```

## Data, backup, and moving to another system

Everything lives in `data/`:

```
data/
├── attendance.db     # employees, embeddings, events, reports metadata
├── models/           # downloaded face model
├── reports/          # generated PDFs and CSVs
├── review/           # temporary snapshots for the review queue
└── backups/          # backups created by the script
```

Backup:

```bash
scripts/backup.sh
```

It uses SQLite's online backup API (safe while the app is running) and archives reports.

Restore (stop the app first):

```bash
docker compose down
scripts/restore.sh data/backups/attendance-backup-YYYYmmdd-HHMMSS.tar.gz
docker compose up -d
```

Move to a new machine: copy the whole project folder including `data/`, then
`docker compose up -d --build`. Enter the same `ADMIN_PASSWORD`/`SESSION_SECRET` in `.env`.

## Local development / testing

```bash
python3 -m venv .venv
. .venv/bin/activate
pip install -r requirements-dev.txt
pytest -q
```

To run the UI without downloading the face model or attaching a webcam:

```bash
FACE_MODE=mock scripts/dev.sh
```

In mock mode, images still produce deterministic embeddings, so enrollment and matching
work for UI testing, but they are not real face recognition.

The pinned requirements are verified on Python 3.11 (the Docker base image); the real
pipeline was tested with insightface 2.1, onnxruntime 1.20.1, and a single-face image.

## Troubleshooting

| Problem | Fix |
|---|---|
| Camera blocked | Open via `localhost` or HTTPS; allow camera permission in the browser. |
| “No face” or low match | Re-enroll in better light; only one face in frame; lower threshold slightly in Settings. |
| Everyone goes to review | Check `FACE_MODE=real` and that the model downloaded to `data/models/`. |
| First capture slow | The model is downloading once; later captures are fast. |
| Email fails | Verify SMTP host/port/TLS and app password; check **Reports** error message. |
| Discord fails | Recreate the webhook URL; check the channel still exists. |
| Night shift date looks wrong | Ensure “crosses midnight” is ticked and `APP_TZ` is correct. |
| Wrong person matched | Raise the confidence threshold and clear the bad event via the review queue/daily override. |

## Privacy and security

- Face embeddings are biometric data. Get written consent from employees and tell them how
  long you keep the data.
- Raw capture frames are processed in memory and **not stored**, except one snapshot for
  each review-queue event. That snapshot is visible only to the admin and is deleted as
  soon as the event is approved or rejected.
- The admin panel is protected by a single password. Keep the machine and `.env` private.
- Use HTTPS if the admin panel is reachable from other devices.
- No liveness/anti-spoofing is included. For a small trusted office this is usually acceptable;
  add liveness later if needed.

## Project layout

```
attendance/
├── app/
│   ├── main.py              # FastAPI app
│   ├── config.py            # env configuration
│   ├── db.py                # SQLite schema/helpers
│   ├── auth.py              # signed admin session
│   ├── face_service.py      # embeddings + matching (insightface / mock)
│   ├── routes/
│   │   ├── kiosk.py         # kiosk page + capture/PIN APIs
│   │   └── admin.py         # admin panel
│   ├── services/
│   │   ├── attendance.py    # shift resolution + daily status
│   │   ├── payroll.py       # salary math + PDF/CSV
│   │   └── reports.py       # draft, email, Discord
│   └── templates/           # Jinja2 + vanilla JS
├── scripts/                 # backup, restore, dev
├── tests/                   # attendance/payroll/face tests
├── data/                    # runtime state (ignored by git)
├── Dockerfile
├── docker-compose.yml
└── requirements.txt
```
