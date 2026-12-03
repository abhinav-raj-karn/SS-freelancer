"""Monthly salary calculation and report files."""

from __future__ import annotations

import csv
import sqlite3
from pathlib import Path

from ..config import REPORTS_DIR
from ..db import get_setting
from ..utils import dates_in_month, iso, month_range, now_utc
from .attendance import effective_status, recompute_month

STATUS_UNITS = {
    "present": 0.0,
    "holiday": 0.0,
    "half_day": 0.5,
    "absent": 1.0,
}


def working_calendar(connection: sqlite3.Connection, month: str) -> tuple[list[str], list[str]]:
    first, last = month_range(month)
    holidays = connection.execute(
        "SELECT work_date, name, paid FROM holidays WHERE work_date BETWEEN ? AND ?",
        (first.isoformat(), last.isoformat()),
    ).fetchall()
    unpaid = {row["work_date"] for row in holidays if not row["paid"]}
    paid = [row["work_date"] for row in holidays if row["paid"]]
    days = [day.isoformat() for day in dates_in_month(month) if day.weekday() < 6]
    return [day for day in days if day not in unpaid], paid


def build_summary(connection: sqlite3.Connection, month: str) -> dict:
    recompute_month(connection, month)
    working_days, paid_holidays = working_calendar(connection, month)
    grace_days = int(float(get_setting(connection, "grace_days", "3")))
    divisor = len(working_days) or 1

    employees = connection.execute(
        "SELECT id, name, code, monthly_salary FROM employees WHERE active = 1 ORDER BY name"
    ).fetchall()

    rows = []
    for employee in employees:
        daily = connection.execute(
            "SELECT * FROM daily_attendance WHERE employee_id = ? AND work_date LIKE ?",
            (employee["id"], f"{month}-%"),
        ).fetchall()
        statuses = [effective_status(row) for row in daily]
        units = sum(STATUS_UNITS.get(status, 0.0) for status in statuses)
        chargeable = max(0.0, units - grace_days)
        salary = float(employee["monthly_salary"] or 0)
        daily_wage = salary / divisor
        deduction = round(chargeable * daily_wage, 2)
        overtime = connection.execute(
            "SELECT COALESCE(SUM(hours * rate), 0) AS total FROM overtime_entries "
            "WHERE employee_id = ? AND work_date LIKE ?",
            (employee["id"], f"{month}-%"),
        ).fetchone()["total"]
        overtime = round(float(overtime), 2)
        rows.append(
            {
                "employee_id": employee["id"],
                "name": employee["name"],
                "code": employee["code"] or "",
                "monthly_salary": round(salary, 2),
                "present_days": sum(1 for status in statuses if status in ("present", "holiday")),
                "half_days": sum(1 for status in statuses if status == "half_day"),
                "absent_days": sum(1 for status in statuses if status == "absent"),
                "absence_units": round(units, 2),
                "grace_days": grace_days,
                "chargeable_units": round(chargeable, 2),
                "daily_wage": round(daily_wage, 2),
                "deduction": deduction,
                "overtime": overtime,
                "net_salary": round(salary - deduction + overtime, 2),
            }
        )

    totals = {
        "monthly_salary": round(sum(row["monthly_salary"] for row in rows), 2),
        "deduction": round(sum(row["deduction"] for row in rows), 2),
        "overtime": round(sum(row["overtime"] for row in rows), 2),
        "net_salary": round(sum(row["net_salary"] for row in rows), 2),
    }
    return {
        "month": month,
        "working_days": len(working_days),
        "paid_holidays": paid_holidays,
        "grace_days": grace_days,
        "daily_wage_basis": divisor,
        "generated_at": iso(now_utc()),
        "rows": rows,
        "totals": totals,
    }


CSV_COLUMNS = [
    ("name", "Name"),
    ("code", "Code"),
    ("monthly_salary", "Monthly Salary"),
    ("present_days", "Present Days"),
    ("half_days", "Half Days"),
    ("absent_days", "Absent Days"),
    ("absence_units", "Absence Units"),
    ("grace_days", "Grace Days"),
    ("chargeable_units", "Chargeable Units"),
    ("daily_wage", "Daily Wage"),
    ("deduction", "Deduction"),
    ("overtime", "Overtime"),
    ("net_salary", "Net Salary"),
]


def generate_files(data: dict) -> tuple[str, str]:
    """Write CSV and PDF reports. Returns (csv_path, pdf_path)."""
    from reportlab.lib import colors
    from reportlab.lib.pagesizes import A4, landscape
    from reportlab.lib.styles import getSampleStyleSheet
    from reportlab.lib.units import mm
    from reportlab.platypus import Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle

    month = data["month"]
    folder = Path(REPORTS_DIR) / month
    folder.mkdir(parents=True, exist_ok=True)
    slug = data["generated_at"].replace(":", "-").replace("+", "_")
    csv_path = folder / f"attendance-salary-{slug}.csv"
    pdf_path = folder / f"attendance-salary-{slug}.pdf"

    with csv_path.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.writer(handle)
        writer.writerow([label for _, label in CSV_COLUMNS])
        for row in data["rows"]:
            writer.writerow([row[key] for key, _ in CSV_COLUMNS])
        writer.writerow([])
        writer.writerow(["TOTAL", "", data["totals"]["monthly_salary"], "", "", "", "", "", "", "",
                         data["totals"]["deduction"], data["totals"]["overtime"], data["totals"]["net_salary"]])

    styles = getSampleStyleSheet()
    document = SimpleDocTemplate(
        str(pdf_path),
        pagesize=landscape(A4),
        leftMargin=15 * mm,
        rightMargin=15 * mm,
        topMargin=15 * mm,
        bottomMargin=15 * mm,
        title=f"Attendance & Salary Report {month}",
    )
    story = [
        Paragraph(f"Attendance &amp; Salary Report — {month}", styles["Title"]),
        Paragraph(
            f"Working days: {data['working_days']} &nbsp;|&nbsp; Grace days: {data['grace_days']} "
            f"&nbsp;|&nbsp; Paid holidays: {', '.join(data['paid_holidays']) or 'none'}",
            styles["Normal"],
        ),
        Spacer(1, 6 * mm),
    ]
    header = [label for _, label in CSV_COLUMNS]
    body = [[row[key] for key, _ in CSV_COLUMNS] for row in data["rows"]]
    body.append(
        [
            "TOTAL", "", data["totals"]["monthly_salary"], "", "", "", "", "", "", "",
            data["totals"]["deduction"], data["totals"]["overtime"], data["totals"]["net_salary"],
        ]
    )
    table = Table([header] + body, repeatRows=1)
    table.setStyle(
        TableStyle(
            [
                ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#12324a")),
                ("TEXTCOLOR", (0, 0), (-1, 0), colors.white),
                ("FONTNAME", (0, 0), (-1, 0), "Helvetica-Bold"),
                ("FONTSIZE", (0, 0), (-1, -1), 7),
                ("GRID", (0, 0), (-1, -1), 0.4, colors.HexColor("#9aa5ad")),
                ("ROWBACKGROUNDS", (0, 1), (-1, -1), [colors.white, colors.HexColor("#eef3f6")]),
                ("BACKGROUND", (0, -1), (-1, -1), colors.HexColor("#d5e3ec")),
                ("FONTNAME", (0, -1), (-1, -1), "Helvetica-Bold"),
                ("ALIGN", (2, 1), (-1, -1), "RIGHT"),
            ]
        )
    )
    story.append(table)
    story.append(Spacer(1, 4 * mm))
    story.append(Paragraph("Generated by the attendance system. Review before payroll use.", styles["Italic"]))
    document.build(story)
    return str(csv_path), str(pdf_path)
