"""Hämtar ett klasschema, filtrerar till mina lektioner från Skola24 och skriver schema.ics."""
import datetime as dt
import hashlib
import json
import re
import urllib.request
from http.cookiejar import CookieJar
from pathlib import Path
from zoneinfo import ZoneInfo

ROOT = Path(__file__).parent
TZ = ZoneInfo("Europe/Stockholm")
KEEP_DAYS = 120
OPENER = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(CookieJar()))


def api(path, body):
    request = urllib.request.Request(
        "https://web.skola24.se/api/" + path,
        data=json.dumps(body).encode(),
        headers={
            "Content-Type": "application/json",
            "X-Scope": "8a22163c-8662-4535-9050-bc5e1923df48",
            "X-Requested-With": "XMLHttpRequest",
        },
    )
    with OPENER.open(request, timeout=60) as response:
        answer = json.load(response)
    if answer.get("error") or answer.get("validation"):
        raise SystemExit(f"Skola24 svarade med fel på {path}: {answer}")
    return answer["data"]


def mondays(today, count):
    """Första veckan är innevarande vecka, eller nästa om det är helg."""
    monday = today - dt.timedelta(days=today.weekday())
    if today.weekday() >= 5:
        monday += dt.timedelta(days=7)
    return [monday + dt.timedelta(weeks=i) for i in range(count)]


def parse(lesson, monday, config):
    texts = [re.sub(r"#pwv.*?#/pw", "", t or "").strip() for t in lesson["texts"]]
    texts = [t for t in texts if t]
    if not texts:
        return None
    title = texts[0]
    teacher = texts[-2] if len(texts) > 2 else ""
    slot = f"{lesson['dayOfWeekNumber']}|{lesson['timeStart'][:5]}|{title}|{teacher}"
    if (re.search(config["ta_bort"], title, re.IGNORECASE)
            or title in config["inte_mina_amnen"]
            or slot in config["inte_mina_tider"]
            or config["mina_grupper"].get(title, teacher) != teacher):
        return None
    day = monday + dt.timedelta(days=lesson["dayOfWeekNumber"] - 1)
    return {
        "date": day.isoformat(),
        "start": lesson["timeStart"],
        "end": lesson["timeEnd"],
        "title": title,
        "rooms": [texts[-1]] if len(texts) > 1 else [],
        "teachers": texts[1:-1],
    }


def merge(events):
    """Slår ihop parallella grupper med samma ämne och tid."""
    merged = {}
    for event in events:
        key = (event["date"], event["start"], event["end"], event["title"])
        if key not in merged:
            merged[key] = event
            continue
        for field in ("rooms", "teachers"):
            merged[key][field] = sorted(set(merged[key][field] + event[field]))
    return sorted(merged.values(), key=lambda e: (e["date"], e["start"], e["title"]))


def fetch(config, today):
    host = config["host"]
    units = api("services/skola24/get/timetable/viewer/units",
                {"getTimetableViewerUnitsRequest": {"hostName": host}})
    unit = next(u for u in units["getTimetableViewerUnitsResponse"]["units"]
                if u["unitId"] == config["skola"])["unitGuid"]
    classes = api("get/timetable/selection",
                  {"hostName": host, "unitGuid": unit, "filters": {"class": True}})["classes"]
    group = next(c for c in classes if c["groupName"] == config["klass"])["groupGuid"]
    years = api("get/active/school/years",
                {"hostName": host, "checkSchoolYearsFeatures": False})["activeSchoolYears"]

    events = []
    weeks = mondays(today, config["veckor_framat"])
    for monday in weeks:
        year, week, _ = monday.isocalendar()
        school_year = next(
            (y["guid"] for y in years
             if y["from"][:10] <= (monday + dt.timedelta(days=4)).isoformat()
             and monday.isoformat() <= y["to"][:10]), None)
        if school_year is None:  # sommarlov
            continue
        key = api("get/timetable/render/key", None)["key"]
        data = api("render/timetable", {
            "renderKey": key, "host": host, "unitGuid": unit, "schoolYear": school_year,
            "startDate": None, "endDate": None, "scheduleDay": 0, "blackAndWhite": False,
            "width": 1200, "height": 900, "selectionType": 0, "selection": group,
            "showHeader": False, "periodText": "", "week": week, "year": year,
        })
        for lesson in data.get("lessonInfo") or []:  # tom vecka (lov) ger null
            event = parse(lesson, monday, config)
            if event:
                events.append(event)
    return weeks, merge(events)


def escape(text):
    return text.replace("\\", "\\\\").replace(";", "\\;").replace(",", "\\,")


def fold(line):
    """iCalendar: högst 75 byte per rad."""
    parts, current = [], ""
    for char in line:
        if len((current + char).encode()) > 73:
            parts.append(current)
            current = ""
        current += char
    return "\r\n ".join(parts + [current])


def utc(date, time):
    local = dt.datetime.fromisoformat(f"{date}T{time}").replace(tzinfo=TZ)
    return local.astimezone(dt.timezone.utc).strftime("%Y%m%dT%H%M%SZ")


def to_ics(events, stamp):
    lines = ["BEGIN:VCALENDAR", "VERSION:2.0", "PRODID:-//skolschema//SV",
             "X-WR-CALNAME:Skolschema", "X-WR-TIMEZONE:Europe/Stockholm"]
    for e in events:
        uid = hashlib.sha1(f"{e['date']}{e['start']}{e['end']}{e['title']}".encode()).hexdigest()
        lines += ["BEGIN:VEVENT", f"UID:{uid}@skolschema", f"DTSTAMP:{stamp}",
                  f"DTSTART:{utc(e['date'], e['start'])}", f"DTEND:{utc(e['date'], e['end'])}",
                  f"SUMMARY:{escape(e['title'])}",
                  f"LOCATION:{escape(', '.join(e['rooms']))}",
                  f"DESCRIPTION:{escape(', '.join(e['teachers']))}",
                  "END:VEVENT"]
    lines.append("END:VCALENDAR")
    return "\r\n".join(fold(line) for line in lines) + "\r\n"


def main():
    config = json.loads((ROOT / "config.json").read_text(encoding="utf-8"))
    now = dt.datetime.now(TZ)
    weeks, fresh = fetch(config, now.date())

    store = ROOT / "events.json"
    old = json.loads(store.read_text(encoding="utf-8"))["events"] if store.exists() else []
    fetched = {(m + dt.timedelta(days=i)).isoformat() for m in weeks for i in range(7)}
    cutoff = (now.date() - dt.timedelta(days=KEEP_DAYS)).isoformat()
    kept = [e for e in old if e["date"] >= cutoff and e["date"] not in fetched]
    events = sorted(kept + fresh, key=lambda e: (e["date"], e["start"]))

    stamp = now.astimezone(dt.timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    store.write_text(json.dumps({"updated": stamp, "events": events}, ensure_ascii=False, indent=1),
                     encoding="utf-8")
    (ROOT / "schema.ics").write_bytes(to_ics(events, stamp).encode())
    print(f"{len(fresh)} lektioner hämtade, {len(events)} i kalendern.")


if __name__ == "__main__":
    main()
