"""WATC The Loop (57.3) official November 2026 weekly schedule.

Source: https://watc.tv/wp-content/uploads/2026/11/The-Loop-Program-Schedule.pdf
Broadcast from Atlanta, GA; times interpreted in America/New_York. The
broadcaster publishes show names, not per-episode titles. Refresh this table
when WATC updates the PDF; do not fabricate movie or episode information.
"""
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo
import xml.etree.ElementTree as ET

CHANNEL_ID = "TheLoop.us@SD"
ZONE = ZoneInfo("America/New_York")


def slots_for_day(weekday):
    """48 half-hour blocks from the published weekly grid (Mon=0, Sun=6)."""
    if 0 <= weekday <= 4:
        cycle = (["Ozzie and Harriet"] * 2 +
                 ["The Jack Benny Show", "The Mickey Rooney Show", "Sherlock Holmes",
                  "Count of Monte Cristo", "The Adventures of Robin Hood", "Annie Oakley"] +
                 ["Bonanza"] * 2 + ["The Cisco Kid", "Frontier Doctor",
                  "Dangerous Assignment", "Public Defender", "I Married Joan", "My Little Margie"])
        return cycle * 3
    if weekday == 6:
        cycle = (["Colonel March"] * 2 + ["Scarlet Pimpernel"] * 2 +
                 ["The Cisco Kid"] * 2 + ["Gabby Hayes"] * 2 +
                 ["Kit Carson"] * 2 + ["Stories of the Century"] * 2 +
                 ["Roy Rogers"] * 2 + ["Bonanza"] * 2)
        return cycle * 3
    if weekday == 5:
        cycle = (["The Lucy Show"] * 2 + ["My Hero"] * 2 +
                 ["Life with Elizabeth", "Petticoat Junction"] +
                 ["Beverly Hillbillies"] * 2 + ["Dusty's Trail"] * 2 +
                 ["Make Room for Daddy"] * 2 + ["Password", "What's My Line?"] +
                 ["You Bet Your Life"] * 2)
        special = (["The Lucy Show"] * 2 + ["My Hero"] * 2 +
                   ["Life with Elizabeth", "Petticoat Junction"] +
                   ["Beverly Hillbillies"] * 2 + ["Dusty's Trail"] * 2 +
                   ["Scaly Adventures"] * 2 +
                   ["iShine KNECT", "Dragonfly TV", "Biz Kids", "Science Now"])
        return cycle + special + cycle
    raise ValueError("weekday must be 0..6")


def programmes(now=None, days=9):
    """Produce current and upcoming XMLTV from WATC's 48-slot/day grid."""
    now = (now or datetime.now(timezone.utc)).astimezone(ZONE)
    start_date = now.date() - timedelta(days=1)
    for offset in range(days):
        day = start_date + timedelta(days=offset)
        slots = slots_for_day(day.weekday())
        if len(slots) != 48 or any(not title for title in slots):
            raise ValueError("Incomplete WATC weekly schedule")
        i = 0
        while i < 48:
            j = i + 1
            while j < 48 and slots[j] == slots[i]:
                j += 1
            start = datetime(day.year, day.month, day.day, i // 2, (i % 2) * 30, tzinfo=ZONE)
            if j == 48:
                next_date = day + timedelta(days=1)
                end = datetime(next_date.year, next_date.month, next_date.day, tzinfo=ZONE)
            else:
                end = datetime(day.year, day.month, day.day, j // 2, (j % 2) * 30, tzinfo=ZONE)
            el = ET.Element("programme", {"channel": CHANNEL_ID,
                            "start": start.strftime("%Y%m%d%H%M%S %z"),
                            "stop": end.strftime("%Y%m%d%H%M%S %z")})
            ET.SubElement(el, "title").text = slots[i]
            yield el
            i = j
