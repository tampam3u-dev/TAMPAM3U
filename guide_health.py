#!/usr/bin/env python3
"""Audit Kodi XMLTV time-slot coverage and invalid programme timestamps."""
import argparse
import gzip
import re
import xml.etree.ElementTree as ET
from collections import defaultdict
from datetime import datetime, timedelta, timezone

ID_RE = re.compile(r'tvg-id="([^"]+)"')

def parse_time(value):
    value = (value or '').strip()
    for fmt in ('%Y%m%d%H%M%S %z', '%Y%m%d%H%M %z', '%Y%m%d%H%M%S', '%Y%m%d%H%M'):
        try:
            dt = datetime.strptime(value, fmt)
            return (dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)).astimezone(timezone.utc)
        except ValueError:
            pass
    return None

def read_channels(path):
    result = {}
    with open(path, encoding='utf-8-sig') as f:
        for line in f:
            if line.startswith('#EXTINF:'):
                match = ID_RE.search(line)
                if match:
                    result[match.group(1)] = line.rstrip().rsplit(',', 1)[-1]
    return result

def audit(m3u, epg, now=None, hours=24):
    now = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    end = now + timedelta(hours=hours)
    channels = read_channels(m3u)
    intervals = defaultdict(list)
    problems = defaultdict(int)
    listed = set()
    with (gzip.open(epg, 'rb') if epg.endswith('.gz') else open(epg, 'rb')) as f:
        for _, el in ET.iterparse(f, events=('end',)):
            if el.tag != 'programme':
                continue
            cid = el.get('channel')
            if cid not in channels:
                problems['unmatched_programmes'] += 1
                el.clear()
                continue
            start, stop = parse_time(el.get('start')), parse_time(el.get('stop'))
            if start is None or stop is None or stop <= start:
                problems['invalid_timestamps'] += 1
                el.clear()
                continue
            listed.add(cid)
            if not (el.findtext('title') or '').strip():
                problems['missing_titles'] += 1
            if start < end and stop > now:
                intervals[cid].append((max(start, now), min(stop, end)))
            el.clear()
    stats = defaultdict(int)
    details = []
    for cid, name in channels.items():
        if cid not in listed:
            stats['no_listings'] += 1
        spans = sorted(intervals[cid])
        if not spans:
            stats['no_upcoming'] += 1
            details.append((hours * 60, name, cid, 'no upcoming listings'))
            continue
        if spans[0][0] > now:
            stats['not_now'] += 1
        cursor, missing, gaps = now, 0, 0
        for start, stop in spans:
            if start > cursor:
                missing += (start - cursor).total_seconds() / 60
                gaps += 1
            cursor = max(cursor, stop)
        if cursor < end:
            missing += (end - cursor).total_seconds() / 60
            gaps += 1
        if gaps:
            stats['channels_with_gaps'] += 1
            details.append((round(missing), name, cid, f'{gaps} gaps'))
        else:
            stats['full_window'] += 1
    return channels, stats, problems, sorted(details, reverse=True)

def report(channels, stats, problems, details, hours=24):
    lines = ['# Kodi TV Guide Time-Slot Health', '',
        f'Window: next {hours} hours. Channels: {len(channels)}.', '',
        '| Metric | Count |', '|---|---:|',
        f'| No program listings at all | {stats["no_listings"]} |',
        f'| No programs in next {hours} hours | {stats["no_upcoming"]} |',
        f'| No program currently airing (among channels with upcoming listings) | {stats["not_now"]} |',
        f'| Channels with uncovered time slots | {stats["channels_with_gaps"]} |',
        f'| Completely covered next {hours} hours | {stats["full_window"]} |',
        f'| Invalid timestamps | {problems["invalid_timestamps"]} |',
        f'| Missing program titles | {problems["missing_titles"]} |',
        f'| Program IDs not present in playlist | {problems["unmatched_programmes"]} |',
        '', '## Largest missing time slots', '',
        '| Channel | Guide ID | Missing minutes | Details |', '|---|---|---:|---|']
    for minutes, name, cid, note in details[:60]:
        lines.append(f'| {name.replace("|", "/")} | `{cid}` | {minutes} | {note} |')
    lines += ['', 'Only verified source programmes are published; missing titles are never invented.', '']
    return '\n'.join(lines)

def main():
    p = argparse.ArgumentParser()
    p.add_argument('--m3u', default='tampam3u.m3u')
    p.add_argument('--epg', default='epg.xml.gz')
    p.add_argument('--out', default='guide_health_report.md')
    p.add_argument('--hours', type=int, default=24)
    args = p.parse_args()
    if args.hours <= 0:
        p.error('--hours must be positive')
    channels, stats, problems, details = audit(args.m3u, args.epg, hours=args.hours)
    with open(args.out, 'w', encoding='utf-8') as f:
        f.write(report(channels, stats, problems, details, args.hours))
    print(f'Guide health: {len(channels)} channels; {stats["full_window"]} fully covered; '
          f'{stats["no_upcoming"]} without upcoming listings; {stats["channels_with_gaps"]} with gaps')
    if problems['invalid_timestamps']:
        print(f'WARNING: {problems["invalid_timestamps"]} malformed programme timestamps found in upstream EPG data; see guide_health_report.md')

if __name__ == '__main__':
    main()
