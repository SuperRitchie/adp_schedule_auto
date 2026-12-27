#!/usr/bin/env python3
"""
Parse an exported UKG/ADP Team Schedule HTML page into clean shift data.

Usage:
    python team_schedule_parser.py "Team Schedule.html" --out-dir parsed_schedule
    python team_schedule_parser.py week1.html week2.html --out-dir parsed_schedule

Outputs:
    shifts.csv          flat table: one row per employee shift
    shifts.json         flat JSON list: one object per employee shift
    employees.json      nested JSON grouped by employee
    calendars/*.ics     one calendar file per employee
    calendar_index.json list of generated employee calendar filenames
    parse_summary.json  counts and warnings
"""

from __future__ import annotations

import argparse
import csv
import json
import re
import unicodedata
from dataclasses import asdict, dataclass
from datetime import date, datetime, time, timedelta, timezone
from pathlib import Path
from typing import Iterable

from bs4 import BeautifulSoup, Tag

MEC_LOCATION = "111 E 2nd Ave, Vancouver, BC V5T 1B4"

DATE_RANGE_RE = re.compile(
    r"(?P<sm>\d{1,2})/(?P<sd>\d{1,2})/(?P<sy>\d{4})\s*-\s*"
    r"(?P<em>\d{1,2})/(?P<ed>\d{1,2})/(?P<ey>\d{4})"
)
SHIFT_RE = re.compile(
    r"(?P<start>\d{1,2}:\d{2}\s*[AP]M)\s*-\s*"
    r"(?P<end>\d{1,2}:\d{2}\s*[AP]M)"
    r"(?:\s*\[(?P<hours>\d+(?:\.\d+)?)\])?",
    re.IGNORECASE,
)
DAY_COL_RE = re.compile(r"^day-(\d)$")
DETAIL_TIME_RE = re.compile(
    r"^\s*(?:(?P<number>\d+)\.\s*)?"
    r"(?P<start>\d{1,2}:\d{2}\s*[AP]M)\s*-\s*"
    r"(?P<end>\d{1,2}:\d{2}\s*[AP]M)"
    r"(?:\s*\[(?P<hours>\d+(?:\.\d+)?)\])?"
    r"(?:\s+(?P<kind>[A-Za-z ]+))?\s*$",
    re.IGNORECASE,
)

SHIFT_TITLE_LIBRARY = (
    "Apparel",
    "Arc'teryx",
    "Bike Mechanic",
    "Bikes",
    "Build",
    "Camp",
    "Cash",
    "Changeroom",
    "Clinic",
    "Climb",
    "Community Events",
    "Cycling Accessories",
    "Field Course Lead",
    "Footwear",
    "Foundation Training",
    "Greeter",
    "Hardgoods",
    "Inventory",
    "Inventory Count",
    "Inventory Specialist",
    "Key Holder",
    "Lunch Cover",
    "Meetings",
    "Misc",
    "MOD",
    "MSD",
    "Packs",
    "PCN",
    "PK",
    "RAC",
    "Rentals",
    "Restock",
    "Retail Events",
    "Retail Floor",
    "Retail Floor SST",
    "Retail Frontline",
    "Retail Inventory",
    "Retail Manager",
    "Retail Supervisor",
    "Retail VM",
    "Run Program",
    "Service Writer",
    "SFS",
    "SFS Picking",
    "Signage",
    "Ski Tech",
    "SLA",
    "Snowsports",
    "Softgoods",
    "Sr Staff Team",
    "SST Admin",
    "Store Delivery",
    "Tech Shop",
    "Tents",
    "Training",
    "VSPRO",
    "Watersports",
    "Break",
)

GENERIC_SHIFT_TITLES = {
    "Inventory",
    "Misc",
    "Retail Floor",
    "Retail Frontline",
    "Sr Staff Team",
    "Tech Shop",
}


def title_key(value: str) -> str:
    return re.sub(r"[^a-z0-9]+", "", unicodedata.normalize("NFKD", value).encode("ascii", "ignore").decode("ascii").lower())


SHIFT_TITLE_BY_KEY = {title_key(title): title for title in SHIFT_TITLE_LIBRARY}


@dataclass(frozen=True)
class ShiftRecord:
    source_file: str
    employee_name: str
    employee_slug: str
    employee_id: str
    primary_job: str
    primary_job_path: str
    date: str
    day_col: str
    start_time: str
    end_time: str
    start_datetime: str
    end_datetime: str
    hours: float | None
    raw_shift_text: str
    shift_title: str
    shift_departments: str
    shift_segments: str
    shift_detail: str
    shift_id: str
    is_transfer: bool


def clean_text(value: str | None) -> str:
    if not value:
        return ""
    return re.sub(r"\s+", " ", value).strip()


def clean_multiline_text(value: str | None) -> str:
    if not value:
        return ""
    text = str(value).replace("\r\n", "\n").replace("\r", "\n")
    lines = [re.sub(r"[ \t]+", " ", line).strip() for line in text.split("\n")]
    lines = [line for line in lines if line]
    return "\n".join(lines)


def match_shift_title(value: str | None) -> str:
    text = clean_text(value)
    if not text:
        return ""
    direct = SHIFT_TITLE_BY_KEY.get(title_key(text))
    if direct:
        return direct
    if "/" in text:
        tail = clean_text(text.split("/")[-1])
        direct = SHIFT_TITLE_BY_KEY.get(title_key(tail))
        if direct:
            return direct
        return tail
    return ""


def format_hours(value: float | None) -> str:
    if value is None:
        return ""
    return f"{value:.2f}".rstrip("0").rstrip(".")


def parse_shift_detail_segments(shift_detail: str) -> list[dict]:
    lines = clean_multiline_text(shift_detail).splitlines()
    segments: list[dict] = []
    index = 0
    while index < len(lines):
        line = lines[index]
        match = DETAIL_TIME_RE.match(line)
        if not match:
            index += 1
            continue

        is_numbered_segment = bool(match.group("number"))
        kind = clean_text(match.group("kind") or "")
        hours_text = match.group("hours")
        next_index = index + 1

        # the first unnumbered time line in a multi-segment popup is the total shift header
        # example: employee name, 11:00 AM - 7:00 PM [8.00], 1. 11:00 AM - ...
        next_match = DETAIL_TIME_RE.match(lines[next_index]) if next_index < len(lines) else None
        if not is_numbered_segment and not kind and next_match and next_match.group("number"):
            index += 1
            continue

        title = "Break" if kind.lower() == "break" else ""
        if next_index < len(lines) and not DETAIL_TIME_RE.match(lines[next_index]):
            next_title = match_shift_title(lines[next_index])
            if next_title:
                title = next_title
                next_index += 1

        # ignore the overall popup header when there is no department/title attached
        if not is_numbered_segment and not kind and not title:
            index += 1
            continue

        segments.append(
            {
                "start": clean_text(match.group("start")).upper(),
                "end": clean_text(match.group("end")).upper(),
                "hours": float(hours_text) if hours_text is not None else None,
                "kind": kind,
                "title": title or clean_text(kind),
            }
        )
        index = next_index
    return segments


def ordered_unique(values: Iterable[str]) -> list[str]:
    seen: set[str] = set()
    output: list[str] = []
    for value in values:
        text = clean_text(value)
        if not text:
            continue
        key = text.lower()
        if key in seen:
            continue
        seen.add(key)
        output.append(text)
    return output


def summarize_shift_titles(titles: Iterable[str], fallback: str = "") -> str:
    useful_titles = [title for title in ordered_unique(titles) if title not in GENERIC_SHIFT_TITLES and title.lower() != "break"]
    if not useful_titles:
        fallback_title = match_shift_title(fallback) or clean_text(fallback)
        return fallback_title or "Work Shift"
    if len(useful_titles) <= 3:
        return " / ".join(useful_titles)
    return " / ".join(useful_titles[:2]) + f" / +{len(useful_titles) - 2} more"


def build_segments_text(segments: list[dict]) -> str:
    lines: list[str] = []
    for segment in segments:
        title = clean_text(segment.get("title") or segment.get("kind") or "")
        if not title:
            continue
        hours = format_hours(segment.get("hours"))
        suffix = f" ({hours}h)" if hours else ""
        lines.append(f"{segment['start']} - {segment['end']} — {title}{suffix}")
    return "\n".join(lines)


def slugify_name(name: str) -> str:
    """Create a readable filename-safe name slug, e.g. 'Kumar, Ritchie' -> 'kumar-ritchie'."""
    normalized = unicodedata.normalize("NFKD", name)
    ascii_text = normalized.encode("ascii", "ignore").decode("ascii")
    ascii_text = ascii_text.lower()
    ascii_text = ascii_text.replace("'", "")
    ascii_text = re.sub(r"[^a-z0-9]+", "-", ascii_text).strip("-")
    return ascii_text or "unknown-employee"


def is_pinned_non_employee_row(employee_name: str) -> bool:
    return clean_text(employee_name).lower() in {"my schedule"}


def parse_employee_id(name_cell: Tag | None) -> str:
    if not name_cell:
        return ""
    employee_div = name_cell.select_one("[automation-id^='location_schedule_employee_cell_']")
    if not employee_div:
        return ""
    automation_id = employee_div.get("automation-id", "")
    return automation_id.replace("location_schedule_employee_cell_", "")


def parse_date_range(soup: BeautifulSoup) -> tuple[date, date]:
    """Find the week start/end from the toolbar, e.g. '6/07/2026 - 6/13/2026'."""
    text = clean_text(soup.get_text(" ", strip=True))
    match = DATE_RANGE_RE.search(text)
    if not match:
        raise ValueError("Could not find schedule date range like '6/07/2026 - 6/13/2026'.")

    start = date(
        int(match.group("sy")),
        int(match.group("sm")),
        int(match.group("sd")),
    )
    end = date(
        int(match.group("ey")),
        int(match.group("em")),
        int(match.group("ed")),
    )
    return start, end


def parse_time_value(value: str) -> time:
    return datetime.strptime(value.upper().replace(" ", ""), "%I:%M%p").time()


def combine_date_time(shift_date: date, start_text: str, end_text: str) -> tuple[datetime, datetime]:
    start_dt = datetime.combine(shift_date, parse_time_value(start_text))
    end_dt = datetime.combine(shift_date, parse_time_value(end_text))
    if end_dt <= start_dt:
        end_dt += timedelta(days=1)
    return start_dt, end_dt


def get_primary_job(row: Tag) -> tuple[str, str]:
    primary_job_cell = row.select_one('[col-id="primaryJob"]')
    if not primary_job_cell:
        return "", ""

    visible = clean_text(primary_job_cell.select_one("span").get_text(" ", strip=True)) if primary_job_cell.select_one("span") else ""
    tooltip = primary_job_cell.select_one("krn-ngx-tooltip")
    path = clean_text(tooltip.get_text(" ", strip=True).replace("<!---->", "")) if tooltip else ""
    return visible or clean_text(primary_job_cell.get_text(" ", strip=True)), path


def parse_shift_entities(
    *,
    source_file: str,
    employee_name: str,
    employee_id: str,
    primary_job: str,
    primary_job_path: str,
    day_col: str,
    shift_date: date,
    cell: Tag,
) -> list[ShiftRecord]:
    records: list[ShiftRecord] = []
    employee_slug = slugify_name(employee_name)

    # Prefer explicit entity wrappers, because a cell could theoretically contain multiple shifts.
    entities = cell.select(".location-schedule-cell__entity")
    if not entities:
        return records

    for index, entity in enumerate(entities):
        title_el = entity.select_one(".location-schedule-cell__title")
        raw = clean_text(title_el.get_text(" ", strip=True)) if title_el else clean_text(entity.get_text(" ", strip=True))
        match = SHIFT_RE.search(raw)
        if not match:
            # Skip non-shift items for now. The summary will still show counts/warnings.
            continue

        start_text = clean_text(match.group("start"))
        end_text = clean_text(match.group("end"))
        hours_text = match.group("hours")
        hours = float(hours_text) if hours_text is not None else None
        start_dt, end_dt = combine_date_time(shift_date, start_text, end_text)

        automation_id = entity.get("automation-id", "")
        shift_id = automation_id.replace("location_schedule_cell_shift_", "") if automation_id else f"{day_col}-{index}"
        shift_detail = clean_multiline_text(
            entity.get("data-adp-shift-detail")
            or entity.get("data-adp-auto-shift-detail")
            or entity.get("data-adp-manual-shift-detail")
            or ""
        )
        segments = parse_shift_detail_segments(shift_detail)
        segment_titles = [segment.get("title", "") for segment in segments]
        shift_title = summarize_shift_titles(segment_titles, fallback=primary_job)
        shift_departments = "; ".join(title for title in ordered_unique(segment_titles) if title and title.lower() != "break")
        shift_segments = build_segments_text(segments)
        shift_box = entity.select_one(".location-schedule-cell__shift")
        shift_classes = shift_box.get("class", []) if shift_box else []
        is_transfer = "location-schedule-cell__transfer-bar" in shift_classes or entity.select_one(".icon-k-transfer") is not None

        records.append(
            ShiftRecord(
                source_file=source_file,
                employee_name=employee_name,
                employee_slug=employee_slug,
                employee_id=employee_id,
                primary_job=primary_job,
                primary_job_path=primary_job_path,
                date=shift_date.isoformat(),
                day_col=day_col,
                start_time=start_text.upper(),
                end_time=end_text.upper(),
                start_datetime=start_dt.isoformat(timespec="minutes"),
                end_datetime=end_dt.isoformat(timespec="minutes"),
                hours=hours,
                raw_shift_text=raw,
                shift_title=shift_title,
                shift_departments=shift_departments,
                shift_segments=shift_segments,
                shift_detail=shift_detail,
                shift_id=shift_id,
                is_transfer=is_transfer,
            )
        )

    return records


def iter_schedule_rows(soup: BeautifulSoup) -> Iterable[Tag]:
    """
    Return only the useful rendered grid rows.

    UKG/ADP's grid uses hidden pinned containers and virtualized rows. The center container
    has the actual rendered team rows. The floating top container usually has 'My Schedule'.
    """
    for selector in (".ag-floating-top-container", ".ag-center-cols-container"):
        # Use select() rather than select_one(). The Playwright capturer may
        # append an extra synthetic .ag-center-cols-container containing rows
        # collected across every scroll position in the virtualized grid.
        for container in soup.select(selector):
            for row in container.select(':scope > div[role="row"]'):
                yield row


def parse_team_schedule_html(path: Path, capture_date: date | None = None) -> tuple[list[ShiftRecord], dict]:
    html = path.read_text(encoding="utf-8", errors="ignore")
    soup = BeautifulSoup(html, "html.parser")
    start_date, end_date = parse_date_range(soup)

    captured_grid = soup.select_one('#adp-schedule-captured-virtual-rows')
    marked_date = captured_grid.get('data-adp-capture-date') if captured_grid else None
    if marked_date and (capture_date is None or marked_date != capture_date.isoformat()):
        raise ValueError("Daily capture requires a matching --capture-date; refusing to replace a full week")
    if capture_date is not None and not start_date <= capture_date <= end_date:
        raise ValueError("Requested capture date is outside the displayed schedule week")

    # Header usually displays the intended total, e.g. Name [122]. Saved HTML may include fewer
    # rendered rows because the web app virtualizes rows while scrolling.
    expected_employee_count = None
    name_header = soup.select_one('.ag-header-cell[col-id="name"]')
    if name_header:
        match = re.search(r"\[(\d+)\]", clean_text(name_header.get_text(" ", strip=True)))
        if match:
            expected_employee_count = int(match.group(1))

    records: list[ShiftRecord] = []
    rendered_employee_names: list[str] = []
    skipped_non_shift_entities = 0
    employees_with_day_cell: set[str] = set()

    for row in iter_schedule_rows(soup):
        name_cell = row.select_one('[col-id="name"]')
        name_el = name_cell.select_one(".location-schedule-employee-cell__name") if name_cell else None
        employee_name = clean_text(name_el.get_text(" ", strip=True)) if name_el else ""
        if not employee_name or is_pinned_non_employee_row(employee_name):
            continue

        rendered_employee_names.append(employee_name)
        employee_id = parse_employee_id(name_cell)
        primary_job, primary_job_path = get_primary_job(row)

        for day_index in range(7):
            if capture_date is not None and start_date + timedelta(days=day_index) != capture_date:
                continue
            day_col = f"day-{day_index}"
            cell = row.select_one(f'[col-id="{day_col}"]')
            if not cell:
                continue
            employees_with_day_cell.add(employee_name)

            entities = cell.select(".location-schedule-cell__entity")
            parsed = parse_shift_entities(
                source_file=path.name,
                employee_name=employee_name,
                employee_id=employee_id,
                primary_job=primary_job,
                primary_job_path=primary_job_path,
                day_col=day_col,
                shift_date=start_date + timedelta(days=day_index),
                cell=cell,
            )
            records.extend(parsed)

            if entities and len(parsed) < len(entities):
                skipped_non_shift_entities += len(entities) - len(parsed)

    unique_rendered_employees = sorted(set(rendered_employee_names), key=str.lower)
    summary = {
        "source_file": path.name,
        "week_start": start_date.isoformat(),
        "week_end": end_date.isoformat(),
        "expected_employee_count_from_header": expected_employee_count,
        "rendered_employee_count_in_saved_html": len(unique_rendered_employees),
        "shift_count": len(records),
        "skipped_non_shift_entities": skipped_non_shift_entities,
        "warning": None,
    }
    if expected_employee_count and len(unique_rendered_employees) < expected_employee_count:
        summary["warning"] = (
            f"Header says {expected_employee_count} employees, but this saved HTML contains "
            f"only {len(unique_rendered_employees)} rendered employees. The schedule grid is probably virtualized; "
            "to capture everyone, scroll through the full grid before saving or use the app's export/print view if available."
        )

    if capture_date is not None:
        summary["capture_date"] = capture_date.isoformat()
        summary["captured_day_employee_count"] = len(employees_with_day_cell)
        if not expected_employee_count or len(employees_with_day_cell) < expected_employee_count:
            summary["warning"] = "Daily capture did not include the target column for every employee"

    return records, summary


def dedupe_records(records: list[ShiftRecord]) -> list[ShiftRecord]:
    by_key: dict[tuple, ShiftRecord] = {}
    for rec in records:
        key = (
            rec.employee_name,
            rec.date,
            rec.start_time,
            rec.end_time,
            rec.shift_id,
        )
        existing = by_key.get(key)
        if existing is None:
            by_key[key] = rec
            continue

        # prefer the copy enriched with a full shift breakdown, then prefer the longer detail text
        existing_detail_len = len(existing.shift_detail or "")
        rec_detail_len = len(rec.shift_detail or "")
        if rec_detail_len > existing_detail_len:
            by_key[key] = rec

    return list(by_key.values())


def merge_shift_history(records: list[ShiftRecord], summaries: list[dict], history_path: Path) -> list[ShiftRecord]:
    # only complete captures may replace previously saved shifts in their declared dates
    if not summaries:
        raise ValueError("Cannot update shift history without captured date ranges")
    ranges = []
    for summary in summaries:
        expected = summary.get("expected_employee_count_from_header")
        rendered = summary.get("rendered_employee_count_in_saved_html", 0)
        if summary.get("warning") or not expected or rendered < expected:
            raise ValueError("Incomplete employee capture; saved shift history was not changed")
        start = date.fromisoformat(summary["week_start"])
        end = date.fromisoformat(summary["week_end"])
        if (end - start).days != 6:
            raise ValueError("Expected a complete seven-day schedule range")
        if summary.get("capture_date"):
            target = date.fromisoformat(summary["capture_date"])
            if not start <= target <= end:
                raise ValueError("Daily capture date is outside the displayed schedule week")
            if summary.get("captured_day_employee_count", 0) < expected:
                raise ValueError("Incomplete daily column; saved shift history was not changed")
            start = end = target
        ranges.append((start, end))

    previous = []
    if history_path.exists():
        payload = json.loads(history_path.read_text(encoding="utf-8"))
        if not isinstance(payload, list):
            raise ValueError("Saved shift history must be a JSON list")
        previous = [ShiftRecord(**item) for item in payload]
    retained = [
        rec for rec in previous
        if not any(start <= date.fromisoformat(rec.date) <= end for start, end in ranges)
    ]
    if any(not any(start <= date.fromisoformat(rec.date) <= end for start, end in ranges) for rec in records):
        raise ValueError("Captured shift falls outside the supplied date ranges")
    merged = dedupe_records(retained + records)
    return sorted(merged, key=lambda rec: (rec.employee_name.lower(), rec.start_datetime, rec.end_datetime, rec.shift_id))


def group_by_employee(records: list[ShiftRecord]) -> list[dict]:
    grouped: dict[str, dict] = {}
    for rec in records:
        group = grouped.setdefault(
            rec.employee_slug,
            {
                "employee_name": rec.employee_name,
                "employee_slug": rec.employee_slug,
                "employee_id": rec.employee_id,
                "primary_job": rec.primary_job,
                "primary_job_path": rec.primary_job_path,
                "shifts": [],
            },
        )
        group["shifts"].append(asdict(rec))

    employees = list(grouped.values())
    employees.sort(key=lambda item: item["employee_name"].lower())
    for employee in employees:
        employee["shifts"].sort(key=lambda rec: (rec["start_datetime"], rec["end_datetime"], rec["shift_id"]))
    return employees



def ics_escape(value: str) -> str:
    return (
        value.replace('\\', '\\\\')
        .replace(';', '\\;')
        .replace(',', '\\,')
        .replace('\n', '\\n')
    )


def ics_datetime(local_iso: str) -> str:
    return datetime.fromisoformat(local_iso).strftime('%Y%m%dT%H%M%S')


def parse_alarm_minutes(value: str) -> list[int]:
    minutes: list[int] = []
    for part in (value or '').split(','):
        part = part.strip()
        if not part:
            continue
        try:
            amount = int(part)
        except ValueError:
            continue
        if amount > 0:
            minutes.append(amount)
    return sorted(set(minutes), reverse=True)


def alarm_trigger(minutes: int) -> str:
    if minutes % 1440 == 0:
        return f'-P{minutes // 1440}D'
    hours, mins = divmod(minutes, 60)
    if hours and mins:
        return f'-PT{hours}H{mins}M'
    if hours:
        return f'-PT{hours}H'
    return f'-PT{mins}M'


def ics_refresh_minutes(value: str) -> int:
    try:
        minutes = int(str(value or '').strip())
    except ValueError:
        minutes = 60
    return max(5, minutes)


def ics_refresh_duration(minutes: int) -> str:
    minutes = max(5, minutes)
    if minutes % 1440 == 0:
        return f'P{minutes // 1440}D'
    hours, mins = divmod(minutes, 60)
    if hours and mins:
        return f'PT{hours}H{mins}M'
    if hours:
        return f'PT{hours}H'
    return f'PT{mins}M'


def breakdown_matches_shift(shift: dict) -> bool:
    # saved history may contain a popup from a different day
    ranges = list(SHIFT_RE.finditer(shift.get("shift_segments") or ""))
    if not ranges:
        return False
    try:
        return (
            parse_time_value(ranges[0]["start"]) == parse_time_value(shift["start_time"])
            and parse_time_value(ranges[-1]["end"]) == parse_time_value(shift["end_time"])
        )
    except (KeyError, ValueError, AttributeError):
        return False


def build_employee_ics(employee: dict, *, tzid: str, location: str, alarm_minutes: list[int], refresh_minutes: int = 60) -> str:
    location = clean_text(location) or MEC_LOCATION
    generated_at = datetime.now(timezone.utc)
    now = generated_at.strftime('%Y%m%dT%H%M%SZ')
    sequence = int(generated_at.timestamp())
    refresh_duration = ics_refresh_duration(refresh_minutes)
    name = employee['employee_name']
    lines = [
        'BEGIN:VCALENDAR',
        'VERSION:2.0',
        'PRODID:-//Ritchie Kumar//ADP Schedule Parser//EN',
        'CALSCALE:GREGORIAN',
        'METHOD:PUBLISH',
        f'X-WR-CALNAME:{ics_escape(name)} Schedule',
        f'NAME:{ics_escape(name)} Schedule',
        f'X-WR-RELCALID:{ics_escape(employee["employee_slug"])}@ritchiek-tech-adp-calendars',
        f'X-WR-TIMEZONE:{ics_escape(tzid)}',
        f'REFRESH-INTERVAL;VALUE=DURATION:{refresh_duration}',
        f'X-PUBLISHED-TTL:{refresh_duration}',
    ]

    for shift in employee['shifts']:
        uid_key = f"{shift.get('employee_slug')}:{shift.get('date')}:{shift.get('start_time')}:{shift.get('end_time')}:{shift.get('shift_id')}"
        summary = clean_text(shift.get('shift_title')) or 'Work Shift'
        if not re.match(r'^MEC(?:\s|$)', summary, re.IGNORECASE):
            summary = f'MEC {summary}'
        description_parts = []
        if breakdown_matches_shift(shift):
            description_parts.extend([
                'Schedule:',
                shift.get('shift_segments', ''),
            ])
        else:
            description_parts.append(f"Time: {shift.get('start_time', '')} - {shift.get('end_time', '')}")
        if shift.get('hours') is not None:
            description_parts.append(f"Total: {format_hours(shift.get('hours'))} hours")

        lines.extend([
            'BEGIN:VEVENT',
            f'UID:{ics_escape(uid_key)}@adp-schedule-parser',
            f'DTSTAMP:{now}',
            f'LAST-MODIFIED:{now}',
            f'SEQUENCE:{sequence}',
            f'DTSTART;TZID={ics_escape(tzid)}:{ics_datetime(shift["start_datetime"])}',
            f'DTEND;TZID={ics_escape(tzid)}:{ics_datetime(shift["end_datetime"])}',
            f'SUMMARY:{ics_escape(summary)}',
            f'DESCRIPTION:{ics_escape(chr(10).join(description_parts))}',
        ])
        if location:
            lines.append(f'LOCATION:{ics_escape(location)}')
        for minutes in alarm_minutes:
            lines.extend([
                'BEGIN:VALARM',
                'ACTION:DISPLAY',
                f'TRIGGER:{alarm_trigger(minutes)}',
                'DESCRIPTION:Work shift reminder',
                'END:VALARM',
            ])
        lines.append('END:VEVENT')

    lines.append('END:VCALENDAR')
    return '\r\n'.join(lines) + '\r\n'


def write_employee_calendars(employees: list[dict], out_dir: Path, *, tzid: str, location: str, alarm_minutes: list[int], refresh_minutes: int = 60) -> list[dict]:
    calendar_dir = out_dir / 'calendars'
    calendar_dir.mkdir(parents=True, exist_ok=True)
    index: list[dict] = []
    for employee in employees:
        filename = f"{employee['employee_slug']}.ics"
        rel_path = f"calendars/{filename}"
        (calendar_dir / filename).write_text(
            build_employee_ics(employee, tzid=tzid, location=location, alarm_minutes=alarm_minutes, refresh_minutes=refresh_minutes),
            encoding='utf-8',
        )
        index.append({
            'employee_name': employee['employee_name'],
            'employee_slug': employee['employee_slug'],
            'employee_id': employee.get('employee_id', ''),
            'shift_count': len(employee.get('shifts', [])),
            'ics_file': rel_path,
        })
    return index


def write_outputs(records: list[ShiftRecord], summaries: list[dict], out_dir: Path, *, tzid: str, location: str, alarm_minutes: list[int], refresh_minutes: int = 60) -> None:
    current_records = records
    records = merge_shift_history(records, summaries, out_dir / "shifts.json")
    previous_index_path = out_dir / "calendar_index.json"
    previous_index = json.loads(previous_index_path.read_text(encoding="utf-8")) if previous_index_path.exists() else []
    if not isinstance(previous_index, list):
        raise ValueError("Saved calendar index must be a JSON list")
    employees = group_by_employee(records)
    known_slugs = {employee["employee_slug"] for employee in employees}
    for employee in previous_index:
        if employee["employee_slug"] not in known_slugs:
            employees.append({**employee, "shifts": []})
            known_slugs.add(employee["employee_slug"])
    employees.sort(key=lambda employee: employee["employee_name"].lower())
    location = clean_text(location) or MEC_LOCATION
    out_dir.mkdir(parents=True, exist_ok=True)
    records_as_dicts = [asdict(rec) for rec in records]

    csv_path = out_dir / "shifts.csv"
    with csv_path.open("w", encoding="utf-8", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=list(records_as_dicts[0].keys()) if records_as_dicts else ["employee_name"])
        writer.writeheader()
        writer.writerows(records_as_dicts)

    (out_dir / "shifts.json").write_text(
        json.dumps(records_as_dicts, indent=2, ensure_ascii=False),
        encoding="utf-8",
    )
    (out_dir / "employees.json").write_text(
        json.dumps(employees, indent=2, ensure_ascii=False),
        encoding="utf-8",
    )
    calendar_index = write_employee_calendars(employees, out_dir, tzid=tzid, location=location, alarm_minutes=alarm_minutes, refresh_minutes=refresh_minutes)
    (out_dir / "calendar_index.json").write_text(
        json.dumps(calendar_index, indent=2, ensure_ascii=False),
        encoding="utf-8",
    )

    combined_summary = {
        "input_files": summaries,
        "total_shift_count": len(current_records),
        "retained_shift_count": len(records) - len(current_records),
        "stored_shift_count": len(records),
        "total_employee_count_with_shifts": len({rec.employee_slug for rec in current_records}),
        "stored_employee_count_with_shifts": len({rec.employee_slug for rec in records}),
        "calendar_time_zone": tzid,
        "calendar_location": location,
        "calendar_alarm_minutes_before_shift": alarm_minutes,
        "calendar_refresh_minutes": refresh_minutes,
        "shifts_with_detail_count": sum(1 for rec in current_records if rec.shift_detail),
        "shifts_missing_detail_count": sum(1 for rec in current_records if not rec.shift_detail),
        "shifts_with_clean_segments_count": sum(1 for rec in current_records if rec.shift_segments),
        "output_files": ["shifts.csv", "shifts.json", "employees.json", "calendar_index.json", "calendars/*.ics", "parse_summary.json"],
    }
    (out_dir / "parse_summary.json").write_text(
        json.dumps(combined_summary, indent=2, ensure_ascii=False),
        encoding="utf-8",
    )


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Parse exported UKG/ADP Team Schedule HTML into shift data.")
    parser.add_argument("html_files", nargs="+", type=Path, help="One or more saved Team Schedule HTML files.")
    parser.add_argument("--out-dir", type=Path, default=Path("parsed_schedule"), help="Output directory.")
    parser.add_argument("--timezone", default="America/Vancouver", help="TZID for generated .ics calendars.")
    parser.add_argument("--calendar-location", default=MEC_LOCATION, help="LOCATION for events; blank values use the MEC store address")
    parser.add_argument("--alarms", default="1440,180,60", help="Comma-separated reminder minutes before shifts, e.g. 1440,180,60. Use empty string for no alarms.")
    parser.add_argument("--refresh-minutes", default="60", help="Requested refresh interval for subscribed calendars. Default: 60 minutes.")
    parser.add_argument("--capture-date", type=date.fromisoformat,
                        help="Replace only this YYYY-MM-DD date while retaining all other saved shifts")
    return parser.parse_args()


def main() -> None:
    args = parse_args()
    all_records: list[ShiftRecord] = []
    summaries: list[dict] = []

    for html_file in args.html_files:
        records, summary = parse_team_schedule_html(html_file, capture_date=args.capture_date)
        all_records.extend(records)
        summaries.append(summary)

    all_records = dedupe_records(all_records)
    all_records.sort(key=lambda rec: (rec.employee_name.lower(), rec.start_datetime, rec.end_datetime, rec.shift_id))
    write_outputs(
        all_records,
        summaries,
        args.out_dir,
        tzid=args.timezone,
        location=args.calendar_location,
        alarm_minutes=parse_alarm_minutes(args.alarms),
        refresh_minutes=ics_refresh_minutes(args.refresh_minutes),
    )

    print(f"Parsed {len(all_records)} shifts for {len({r.employee_slug for r in all_records})} employees with shifts.")
    for summary in summaries:
        print(
            f"- {summary['source_file']}: {summary['week_start']} to {summary['week_end']}, "
            f"{summary['shift_count']} shifts, {summary['rendered_employee_count_in_saved_html']} rendered employees"
        )
        if summary.get("warning"):
            print(f"  WARNING: {summary['warning']}")
    print(f"Wrote outputs to: {args.out_dir}")


if __name__ == "__main__":
    main()
