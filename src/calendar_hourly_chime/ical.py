"""iCal (ICS) の取得・キャッシュ・予定の展開。"""

from __future__ import annotations

import hashlib
import logging
import time as _time
from dataclasses import dataclass, replace
from datetime import date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import icalendar
import recurring_ical_events
import requests

from .config import CACHE_DIR, CalendarSource

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class Event:
    calendar: str
    title: str
    start: datetime
    end: datetime
    all_day: bool
    description: str = ""
    transparent: bool = False  # Google カレンダーの「予定なし」(TRANSP:TRANSPARENT)
    stamp: datetime | None = None  # DTSTAMP (busy_only では時間枠を取得した時刻)

    def is_ongoing(self, t: datetime) -> bool:
        return self.start <= t < self.end


def _cache_path(src: CalendarSource) -> Path:
    # URL が変わったら別キャッシュにする
    h = hashlib.sha256(src.url.encode()).hexdigest()[:12]
    return CACHE_DIR / "calendars" / f"{src.name}-{h}.ics"


def fetch(src: CalendarSource, max_age_minutes: float, timeout: float = 5.0) -> bytes | None:
    """キャッシュが新しければそれを、古ければ取得し直す。取得失敗時は古いキャッシュを返す。"""
    path = _cache_path(src)
    if path.exists() and _time.time() - path.stat().st_mtime < max_age_minutes * 60:
        return path.read_bytes()
    try:
        r = requests.get(src.url, timeout=timeout)
        r.raise_for_status()
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        tmp.write_bytes(r.content)
        tmp.replace(path)
        return r.content
    except requests.RequestException as e:
        # URL (非公開 URL やキー入り) をログに残さないよう、エラーの種類だけ記録する
        err = f"HTTP {e.response.status_code}" if e.response is not None else type(e).__name__
        if path.exists():
            log.warning("カレンダー %s の取得に失敗、キャッシュを使います: %s", src.name, err)
            return path.read_bytes()
        log.error("カレンダー %s の取得に失敗 (キャッシュ無し): %s", src.name, err)
        return None


def _to_datetime(v: date | datetime, tz: ZoneInfo) -> datetime:
    if isinstance(v, datetime):
        return v.replace(tzinfo=tz) if v.tzinfo is None else v.astimezone(tz)
    return datetime.combine(v, datetime.min.time(), tz)


def parse_events(
    calendar_name: str, ics: bytes, start: datetime, end: datetime, tz: ZoneInfo
) -> list[Event]:
    cal = icalendar.Calendar.from_ical(ics)
    events = []
    for comp in recurring_ical_events.of(cal).between(start, end):
        if str(comp.get("STATUS", "")).upper() == "CANCELLED":
            continue
        dtstart = comp.decoded("DTSTART")
        all_day = not isinstance(dtstart, datetime)
        s = _to_datetime(dtstart, tz)
        if "DTEND" in comp:
            e = _to_datetime(comp.decoded("DTEND"), tz)
        elif "DURATION" in comp:
            e = s + comp.decoded("DURATION")
        else:
            e = s + (timedelta(days=1) if all_day else timedelta(0))
        events.append(
            Event(
                calendar=calendar_name,
                title=str(comp.get("SUMMARY", "")).strip(),
                start=s,
                end=e,
                all_day=all_day,
                description=str(comp.get("DESCRIPTION", "")).strip(),
                transparent=str(comp.get("TRANSP", "")).upper() == "TRANSPARENT",
                stamp=_to_datetime(comp.decoded("DTSTAMP"), tz) if "DTSTAMP" in comp else None,
            )
        )
    return events


def as_all_day_if_whole_days(e: Event) -> Event:
    """0:00 に始まり 0:00 に終わる枠を終日予定にする。
    空き時間情報 (busy_only) では終日予定も時間指定の枠として返ってくるため。
    複数日の終日予定は取得範囲 (取得時刻のちょうど N 日前〜M 日後、gas/busy_ics.gs) の端で切られるので、
    その端も 0:00 とみなす。"""

    def is_edge(t: datetime) -> bool:
        if t.time() == datetime.min.time():
            return True
        return e.stamp is not None and t != e.stamp and (t - e.stamp) % timedelta(days=1) == timedelta(0)

    if not e.all_day and e.end > e.start and is_edge(e.start) and is_edge(e.end):
        return replace(e, all_day=True)
    return e


def load_events(
    sources: tuple[CalendarSource, ...],
    start: datetime,
    end: datetime,
    tz: ZoneInfo,
    max_age_minutes: float,
) -> list[Event]:
    events: list[Event] = []
    for src in sources:
        ics = fetch(src, max_age_minutes)
        if ics is None:
            continue
        try:
            parsed = parse_events(src.name, ics, start, end, tz)
            if src.busy_only:
                parsed = [as_all_day_if_whole_days(e) for e in parsed]
            events += parsed
        except Exception:
            log.exception("カレンダー %s の解析に失敗", src.name)
    events.sort(key=lambda e: (e.start, e.calendar, e.title))
    return events
