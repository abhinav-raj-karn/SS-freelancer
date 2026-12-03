"""Report sending (email + Discord ping) and draft/report persistence."""

from __future__ import annotations

import json
import smtplib
import urllib.request
from email.message import EmailMessage
from pathlib import Path

from ..config import (
    DISCORD_WEBHOOK_URL,
    SMTP_FROM,
    SMTP_HOST,
    SMTP_PASSWORD,
    SMTP_PORT,
    SMTP_TLS,
    SMTP_TO,
    SMTP_USER,
)
from ..db import audit
from ..utils import iso, now_utc
from .payroll import build_summary, generate_files


def draft_or_refresh(connection, month: str) -> dict:
    summary = build_summary(connection, month)
    csv_path, pdf_path = generate_files(summary)
    summary_text = json.dumps(summary)
    existing = connection.execute(
        "SELECT id, status FROM salary_reports WHERE month = ? ORDER BY id DESC LIMIT 1",
        (month,),
    ).fetchone()
    if existing and existing["status"] != "sent":
        connection.execute(
            "UPDATE salary_reports SET summary = ?, csv_path = ?, pdf_path = ? WHERE id = ?",
            (summary_text, csv_path, pdf_path, existing["id"]),
        )
        report_id = existing["id"]
    else:
        cursor = connection.execute(
            "INSERT INTO salary_reports(month, status, summary, pdf_path, csv_path, created_at) "
            "VALUES (?, 'draft', ?, ?, ?, ?)",
            (month, summary_text, pdf_path, csv_path, iso(now_utc())),
        )
        report_id = cursor.lastrowid
    audit(connection, "report_draft", f"month={month} id={report_id}")
    return {"report_id": report_id, "csv_path": csv_path, "pdf_path": pdf_path, "summary": summary}


def send_email(month: str, pdf_path: str, csv_path: str) -> None:
    if not SMTP_HOST or not SMTP_TO:
        raise RuntimeError("SMTP is not configured (need SMTP_HOST and SMTP_TO)")
    message = EmailMessage()
    message["Subject"] = f"Attendance report ready: {month}"
    message["From"] = SMTP_FROM
    message["To"] = SMTP_TO
    message.set_content(
        f"The attendance and salary report for {month} is attached.\n\n"
        "This message was sent by the attendance system after manual approval."
    )
    for path in (pdf_path, csv_path):
        file_path = Path(path)
        content_type = "application/pdf" if file_path.suffix == ".pdf" else "text/csv"
        maintype, subtype = content_type.split("/")
        message.add_attachment(
            file_path.read_bytes(),
            maintype=maintype,
            subtype=subtype,
            filename=file_path.name,
        )

    if SMTP_TLS == "ssl":
        server = smtplib.SMTP_SSL(SMTP_HOST, SMTP_PORT, timeout=20)
    else:
        server = smtplib.SMTP(SMTP_HOST, SMTP_PORT, timeout=20)
    try:
        if SMTP_TLS == "starttls":
            server.starttls()
        if SMTP_USER:
            server.login(SMTP_USER, SMTP_PASSWORD)
        server.send_message(message)
    finally:
        server.quit()


def ping_discord(month: str) -> None:
    if not DISCORD_WEBHOOK_URL:
        raise RuntimeError("Discord webhook is not configured")
    payload = json.dumps(
        {"content": f"Attendance report ready for {month}. Check your email for the files."}
    ).encode("utf-8")
    request = urllib.request.Request(
        DISCORD_WEBHOOK_URL,
        data=payload,
        headers={"Content-Type": "application/json", "User-Agent": "attendance-report/1.0"},
    )
    with urllib.request.urlopen(request, timeout=20) as response:
        if response.status >= 300:
            raise RuntimeError(f"Discord webhook failed with status {response.status}")


def approve_and_send(connection, report_id: int) -> dict:
    report = connection.execute(
        "SELECT * FROM salary_reports WHERE id = ?", (report_id,)
    ).fetchone()
    if report is None:
        raise RuntimeError("Report not found")
    summary = json.loads(report["summary"])
    csv_path, pdf_path = generate_files(summary)
    send_email(report["month"], pdf_path, csv_path)
    warnings = []
    try:
        ping_discord(report["month"])
    except Exception as exc:  # email already sent; do not force a full resend
        warnings.append(f"Email sent, but Discord ping failed: {exc}")
    connection.execute(
        "UPDATE salary_reports SET status = 'sent', approved_at = ?, pdf_path = ?, csv_path = ? "
        "WHERE id = ?",
        (iso(now_utc()), pdf_path, csv_path, report_id),
    )
    audit(connection, "report_sent", f"month={report['month']} id={report_id}")
    return {"month": report["month"], "report_id": report_id, "warnings": warnings}
