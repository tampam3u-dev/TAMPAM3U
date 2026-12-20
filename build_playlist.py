#!/usr/bin/env python3
"""Build tampam3u.m3u and a matching guide (epg.xml.gz) from free US TV sources.

What it does:
  1. Downloads every playlist listed in sources.json
  2. Merges them, removes duplicates, optionally drops dead links
  3. Groups channels (Local, News, Sports, Movies, Kids, Music, Entertainment)
     and gives each a permanent channel number (tvg-chno, remembered in
     channel_numbers.json) so Kodi shows a Plex-like list
  4. Reads the guide (XMLTV) links the source playlists declare, downloads them,
     keeps only entries for channels in the final playlist, and writes one
     combined, compressed guide file

Usage:
    python build_playlist.py              # full build
    python build_playlist.py --no-check   # skip link testing (faster)
    python build_playlist.py --no-epg     # skip the guide
"""
import argparse
import copy
import gzip
import io
import json
import re
import sys
import urllib.request
import zlib
from datetime import date, datetime, timedelta, timezone
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor
from guide_health import parse_time
from loop_schedule import CHANNEL_ID as LOOP_CHANNEL_ID, programmes as loop_programmes

UA = {"User-Agent": "Mozilla/5.0 (TAMPAM3U playlist builder)"}
ATTR_RE = re.compile(r'([\w-]+)="([^"]*)"')
# Heuristic: US call signs like KABC, WXYZ-TV, KTLA 5
CALLSIGN_RE = re.compile(r"\b[KW][A-Z]{2,3}(?:-?(?:TV|DT))?\b")

CATS = {"order": [], "default_group": "Entertainment", "overrides": {}, "rules": []}
# Words that look like US call signs (K***/W***) but are not stations
NOT_CALLSIGNS = {"KIDS", "KING", "KONG", "KUNG", "KORE", "KICK", "KIND", "KOOL", "KIDZ", "KNOW",
                 "WWE", "WILD", "WORK", "WEEK", "WEST", "WINE", "WIRE", "WISH", "WIN", "WAR", "WAY",
                 "WEB", "WOW", "WORLD", "WEAT", "WELL", "WITH", "WILL", "WOOD", "WORD"}
NETWORK_RE = re.compile(r"\b(ABC|NBC|CBS|FOX|CW|PBS|ION|MYNETWORK|MY NETWORK|MYTV|TELEMUNDO|UNIVISION|UNIMAS|IND)\b")


def load_categories(path):
    global CATS
    try:
        CATS = json.load(open(path, encoding="utf-8"))
    except FileNotFoundError:
        sys.exit(f"ERROR: {path} not found. It must sit next to build_playlist.py.")
    for rule in CATS["rules"]:
        parts = []
        for kw in rule["keywords"]:
            kw = kw.lower()
            if kw.endswith("!"):
                parts.append(r"(?<![a-z0-9])" + re.escape(kw[:-1]) + r"(?![a-z0-9])")
            else:
                parts.append(r"(?<![a-z0-9])" + re.escape(kw))
        rule["_re"] = re.compile("|".join(parts)) if parts else None


def fetch_bytes(url, timeout=120):
    req = urllib.request.Request(url, headers=UA)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read()


_BYTES_CACHE = {}


def fetch_bytes_cached(url, timeout=300):
    """Download once per run (the local-station guide is read twice)."""
    if url not in _BYTES_CACHE:
        _BYTES_CACHE[url] = fetch_bytes(url, timeout)
    return _BYTES_CACHE[url]


def fetch(url, timeout=30):
    return fetch_bytes(url, timeout).decode("utf-8", errors="replace")


def split_extinf(line):
    """Split '#EXTINF:-1 attrs...,Name' at the first comma that is not inside quotes."""
    in_q = False
    for i, ch in enumerate(line):
        if ch == '"':
            in_q = not in_q
        elif ch == "," and not in_q:
            return line[:i], line[i + 1:]
    return line, ""


def parse_m3u(text, source, priority):
    """Return (channels, epg_urls) from M3U text."""
    channels, epg_urls, cur = [], [], None
    for raw in text.splitlines():
        line = raw.strip()
        if not line:
            continue
        if line.startswith("#EXTM3U"):
            attrs = dict(ATTR_RE.findall(line))
            for key in ("url-tvg", "x-tvg-url"):
                for u in attrs.get(key, "").split(","):
                    if u.strip():
                        epg_urls.append(u.strip())
            continue
        if line.startswith("#EXTINF"):
            head, name = split_extinf(line)
            cur = {
                "attrs": dict(ATTR_RE.findall(head)),
                "name": name.strip(),
                "opts": [],
                "source": source,
                "priority": priority,
            }
            # Keep per-channel request headers so streams that need them still play
            ua = cur["attrs"].get("http-user-agent")
            if ua:
                cur["opts"].append(f"#EXTVLCOPT:http-user-agent={ua}")
            ref = cur["attrs"].get("http-referrer") or cur["attrs"].get("http-referer")
            if ref:
                cur["opts"].append(f"#EXTVLCOPT:http-referrer={ref}")
        elif line.startswith("#"):
            if cur is not None:
                cur["opts"].append(line)  # e.g. #EXTVLCOPT user-agent lines
        elif cur is not None:
            cur["url"] = line
            channels.append(cur)
            cur = None
    return channels, epg_urls


def load_ppv_sources(path):
    """Opt-in public, redistributable PPV/event M3U feeds.

    Keep purchased event tokens and private links off GitHub: this project
    publishes the resulting M3U and XMLTV as public repository artifacts.
    """
    try:
        with open(path, encoding="utf-8") as stream:
            data = json.load(stream)
    except FileNotFoundError:
        return []
    if not isinstance(data, dict) or not isinstance(data.get("sources", []), list):
        raise ValueError("PPV configuration must contain a sources array")
    selected = []
    for source in data.get("sources", []):
        if not isinstance(source, dict):
            raise ValueError("Each PPV source must be an object")
        if not source.get("enabled", False):
            continue
        if source.get("authorized") is not True or source.get("publicly_redistributable") is not True:
            raise ValueError("Enabled PPV sources must be authorized for public redistribution")
        name, url = source.get("name", ""), source.get("url", "")
        if not isinstance(name, str) or not name.strip() or not isinstance(url, str) or not url.startswith("https://"):
            raise ValueError("Enabled PPV sources require a name and https M3U URL")
        if any(char in url for char in ("?", "#", "@")):
            raise ValueError("Do not publish query tokens, fragments, or embedded credentials in PPV source URLs")
        epg_url = source.get("epg_url", "")
        if epg_url and (not isinstance(epg_url, str) or not epg_url.startswith("https://") or any(c in epg_url for c in ("?", "#", "@"))):
            raise ValueError("PPV EPG URLs must be public HTTPS URLs without credentials")
        selected.append({"name": "PPV: " + name.strip(), "url": url, "epg_url": epg_url})
    return selected


def is_local_station(ch):
    """US station call sign (KABC, WXYZ-TV) on a network affiliate or an iptv-org channel."""
    name = ch["name"]
    for m in CALLSIGN_RE.finditer(name):
        tok = re.sub(r"-(TV|DT)$", "", m.group())
        if tok in NOT_CALLSIGNS:
            continue
        if NETWORK_RE.search(name) or ch["source"].lower().startswith("iptv-org"):
            return True
    return False


def classify(ch):
    name = ch["name"]
    over = CATS["overrides"].get(name.lower())
    if over:
        return over
    if is_local_station(ch):
        return "Local"
    hay = f"{name} {ch['attrs'].get('group-title', '')}".lower()
    for rule in CATS["rules"]:
        if rule["_re"] and rule["_re"].search(hay):
            return rule["group"]
    return CATS["default_group"]


def norm_name(name):
    n = re.sub(r"\b(hd|sd|us|usa|\(.*?\))\b", "", name.lower())
    return re.sub(r"[^a-z0-9]", "", n)


def guide_match_name(name):
    """Conservative name key: remove quality labels, not network or region."""
    name = name.strip().casefold()
    name = re.sub(r"(?:\s*\[[^]]+\])+$", "", name)
    name = re.sub(r"\s*\((?:\d{3,4}p|4k|hd|sd)\)$", "", name)
    return re.sub(r"[^a-z0-9]", "", name)


def sort_name(name):
    """Sort key that ignores leading 'The', 'A', 'An' (so 'The Weather Channel' sorts under W)."""
    n = re.sub(r"^(the|an|a)\s+", "", name.strip().lower())
    return n or name.lower()


def alive(ch, timeout=10):
    """True if the stream URL responds and looks like HLS/video."""
    try:
        req = urllib.request.Request(ch["url"], headers=UA)
        with urllib.request.urlopen(req, timeout=timeout) as r:
            if r.status >= 400:
                return False
            head = r.read(512)
            ctype = (r.headers.get("Content-Type") or "").lower()
            return b"#EXTM3U" in head or "mpegurl" in ctype or "video" in ctype or "octet-stream" in ctype
    except Exception:
        return False


def merge_channels(all_channels, check_links=True, workers=32):
    """Prefer the first *working* stream for a name, not the first dead one.

    Source priorities still decide which playable duplicate wins. A failed
    higher-priority stream must not hide a healthy lower-priority alternative.
    """
    ordered = sorted(all_channels, key=lambda c: c["priority"])
    if check_links:
        with ThreadPoolExecutor(max_workers=workers) as ex:
            working = list(ex.map(alive, ordered))
    else:
        working = [True] * len(ordered)
    seen_url, seen_name, merged = set(), set(), []
    for c, ok in zip(ordered, working):
        if not ok:
            continue
        key = norm_name(c["name"])
        if c["url"] in seen_url or (key and key in seen_name):
            continue
        seen_url.add(c["url"])
        seen_name.add(key)
        merged.append(c)
    return merged


def apply_exclusions(channels, config):
    """Exclude exact IDs, full channel names, or whole category groups.

    IDs are checked against both original and EPG-mapped IDs, so exclusions
    remain effective even when a guide match changes a station's tvg-id.
    """
    ids = set(config.get("channel_ids", []))
    names = {name.strip().casefold() for name in config.get("channel_names", [])}
    groups = {name.strip().casefold() for name in config.get("groups", [])}
    kept, removed = [], []
    for c in channels:
        tid = c["attrs"].get("tvg-id", "")
        original_tid = c.get("original_tvg_id", tid)
        if (tid in ids or original_tid in ids or c["name"].strip().casefold() in names
                or c["group"].strip().casefold() in groups):
            removed.append(c)
        else:
            kept.append(c)
    return kept, removed


def chan_key(c):
    """Stable identity for a channel: its guide id, else its cleaned-up name."""
    tid = c["attrs"].get("tvg-id")
    return tid if tid else "name:" + norm_name(c["name"])


def group_base(group):
    """Each group gets its own block of 1000 numbers, in the order set in categories.json."""
    order = CATS["order"]
    if group in order:
        return (order.index(group) + 1) * 1000
    return (len(order) + 1 + zlib.crc32(group.encode()) % 20) * 1000


def load_numbers(path):
    try:
        return json.load(open(path, encoding="utf-8"))
    except (FileNotFoundError, ValueError):
        return {}


def save_numbers(path, store):
    items = sorted(store.items(), key=lambda kv: kv[1]["chno"])
    with open(path, "w", encoding="utf-8") as f:
        f.write("{\n")
        f.write(",\n".join(f"  {json.dumps(k)}: {json.dumps(v)}" for k, v in items))
        f.write("\n}\n")


def assign_numbers(channels, store, today, retain_days):
    """Give each channel a permanent number (tvg-chno), remembered in `store`.

    Existing channels keep their number. New channels get the next free number
    in their group's block. Channels unseen for `retain_days` are forgotten and
    their numbers freed.
    """
    cutoff = today - timedelta(days=retain_days)
    for k in [k for k, v in store.items() if date.fromisoformat(v["last_seen"]) < cutoff]:
        del store[k]
    used = {v["chno"] for v in store.values()}
    used_keys = set()
    new_count = 0
    for c in channels:
        base_key = chan_key(c)
        # Find the existing number by channel name if this tvg-id is shared.
        # Otherwise changing source order can swap the #2/#3 assignments.
        candidates = [base_key]
        n = 2
        while f"{base_key}#{n}" in store:
            candidates.append(f"{base_key}#{n}")
            n += 1
        key = next((k for k in candidates if k not in used_keys and
                    store.get(k, {}).get("name") == c["name"]), None)
        if key is None:
            key = next((k for k in candidates if k in store and k not in used_keys), None)
        if key is None:
            key = base_key
            n = 2
            while key in used_keys or key in store:
                key = f"{base_key}#{n}"
                n += 1
        used_keys.add(key)
        entry = store.get(key)
        if entry is None:
            num = group_base(c["group"])
            while num in used:
                num += 1
            entry = {"chno": num, "group": c["group"]}
            store[key] = entry
            used.add(num)
            new_count += 1
        entry["name"] = c["name"]
        entry["last_seen"] = today.isoformat()
        c["chno"] = entry["chno"]
    print(f"Channel numbers: {len(channels) - new_count} kept, {new_count} new, {len(store) - len(channels)} reserved for missing channels")


def discover_exact_epg_aliases(epg_urls, wanted_ids, channel_names, explicit_aliases=None, now=None):
    """Find uniquely named channels with real upcoming programmes in source XMLTV.

    Only exact conservative name keys are accepted. Multiple playlist IDs with
    the same name, multiple source guide IDs with the same name, and regional
    variants are deliberately left unmatched. Existing direct/explicit IDs win.
    """
    now = now or datetime.now(timezone.utc)
    end = now + timedelta(hours=48)
    guide_names = {}
    scheduled = set()
    for url in epg_urls:
        try:
            data = fetch_bytes_cached(url, 300)
            if data[:2] == b"\x1f\x8b":
                data = gzip.decompress(data)
            for _, el in ET.iterparse(io.BytesIO(data), events=("end",)):
                if el.tag == "channel":
                    cid = el.get("id")
                    if cid:
                        names = {guide_match_name(child.text or "") for child in el.findall("display-name")}
                        guide_names.setdefault(cid, set()).update(n for n in names if len(n) >= 8)
                elif el.tag == "programme":
                    cid = el.get("channel")
                    if cid:
                        start = parse_time(el.get("start"))
                        stop = parse_time(el.get("stop"))
                        if start is not None and stop is not None and start < stop and start < end and stop > now:
                            scheduled.add(cid)
                if el.tag in ("channel", "programme"):
                    el.clear()
        except Exception as e:
            print(f"WARNING: cannot index EPG names from {url}: {e}", file=sys.stderr)
    key_to_guide = {}
    for cid in scheduled:
        for name in guide_names.get(cid, ()):
            key_to_guide.setdefault(name, set()).add(cid)
    key_to_playlist = {}
    for cid in wanted_ids:
        name = guide_match_name(channel_names.get(cid, ""))
        if len(name) >= 8:
            key_to_playlist.setdefault(name, set()).add(cid)
    mapped = {}
    for name, ids in key_to_playlist.items():
        guides = key_to_guide.get(name, set())
        if len(ids) != 1 or len(guides) != 1:
            continue
        cid, source = next(iter(ids)), next(iter(guides))
        if cid in scheduled or cid in (explicit_aliases or {}) or cid == source:
            continue
        mapped[cid] = source
    print(f"Exact-name upstream XMLTV discovery: mapped {len(mapped)} channel IDs with upcoming schedules")
    return mapped


def build_epg(epg_urls, wanted_ids, out_path, channel_names=None, epg_aliases=None):
    """Download each guide, keep entries for wanted channel ids, write one .xml.gz."""
    root = ET.Element("tv", {"generator-info-name": "TAMPAM3U"})
    seen_channels, seen_progs, prog_channels, on_now = set(), set(), set(), set()
    aliases_by_guide_id = {}
    for channel_id, guide_id in (epg_aliases or {}).items():
        if channel_id in wanted_ids and guide_id != channel_id:
            aliases_by_guide_id.setdefault(guide_id, []).append(channel_id)
    now = datetime.now(timezone.utc)
    for url in epg_urls:
        try:
            data = fetch_bytes_cached(url, 300)
            if data[:2] == b"\x1f\x8b":
                data = gzip.decompress(data)
            kept_ch = kept_pr = dropped_bad_times = 0
            for _, el in ET.iterparse(io.BytesIO(data), events=("end",)):
                if el.tag == "channel":
                    cid = el.get("id")
                    if cid in wanted_ids and cid not in seen_channels:
                        seen_channels.add(cid)
                        root.insert(len(seen_channels) - 1, el)
                        kept_ch += 1
                    else:
                        el.clear()
                elif el.tag == "programme":
                    cid = el.get("channel")
                    targets = ([cid] if cid in wanted_ids else []) + aliases_by_guide_id.get(cid, [])
                    if targets:
                        start, stop = parse_time(el.get("start")), parse_time(el.get("stop"))
                        if start is None or stop is None or stop <= start:
                            dropped_bad_times += 1
                            el.clear()
                            continue
                    for target in targets:
                        key = (target, el.get("start"))
                        if key in seen_progs:
                            continue
                        seen_progs.add(key)
                        prog_channels.add(target)
                        if start <= now < stop:
                            on_now.add(target)
                        programme = copy.deepcopy(el)
                        programme.set("channel", target)
                        root.append(programme)
                        kept_pr += 1
                    el.clear()
            print(f"Guide {url}: kept {kept_ch} channels, {kept_pr} programmes; dropped {dropped_bad_times} invalid time records")
        except Exception as e:
            print(f"WARNING: could not use guide {url}: {e}", file=sys.stderr)
    # WATC provides an official dated weekly grid for The Loop (57.3).
    # Use only for that exact channel when none of the XMLTV feeds covered it.
    if LOOP_CHANNEL_ID in wanted_ids and LOOP_CHANNEL_ID not in prog_channels:
        count = 0
        for programme in loop_programmes(now=now):
            key = (LOOP_CHANNEL_ID, programme.get("start"))
            if key in seen_progs:
                continue
            seen_progs.add(key)
            root.append(programme)
            count += 1
            start = parse_time(programme.get("start"))
            stop = parse_time(programme.get("stop"))
            if start <= now < stop:
                on_now.add(LOOP_CHANNEL_ID)
        if count:
            prog_channels.add(LOOP_CHANNEL_ID)
            print(f"WATC The Loop official weekly schedule: {count} programmes")
    # Source playlists frequently duplicate the very same FAST channel under
    # different tvg-ids. Reuse an existing schedule only if its cleaned name
    # identifies exactly ONE scheduled source. Never guess from a fuzzy name.
    names = channel_names or {}
    scheduled_by_name = {}
    for cid in prog_channels:
        key = guide_match_name(names.get(cid, ""))
        if len(key) >= 8:
            scheduled_by_name.setdefault(key, set()).add(cid)
    programmes_by_channel = {}
    for programme in root.findall("programme"):
        programmes_by_channel.setdefault(programme.get("channel"), []).append(programme)
    copied_channels = 0
    copied_programmes = 0
    for cid in sorted(wanted_ids - prog_channels):
        key = guide_match_name(names.get(cid, ""))
        matching = scheduled_by_name.get(key, set()) if len(key) >= 8 else set()
        if len(matching) != 1:
            continue
        source_id = next(iter(matching))
        for programme in programmes_by_channel[source_id]:
            alias = copy.deepcopy(programme)
            alias.set("channel", cid)
            root.append(alias)
            prog_channels.add(cid)
            seen_progs.add((cid, alias.get("start")))
            if parse_time(alias.get("start")) <= now < parse_time(alias.get("stop")):
                on_now.add(cid)
            copied_programmes += 1
        copied_channels += 1
    print(f"Exact-name guide reuse: filled {copied_channels} channels with "
          f"{copied_programmes} programme entries")
    # XMLTV clients require a <channel> definition for every programme id.
    # Some upstream guides publish programmes without the matching definition.
    for cid in sorted(prog_channels - seen_channels):
        el = ET.Element("channel", {"id": cid})
        ET.SubElement(el, "display-name").text = (channel_names or {}).get(cid, cid)
        root.insert(len(seen_channels), el)
        seen_channels.add(cid)
    with gzip.open(out_path, "wb") as f:
        ET.ElementTree(root).write(f, encoding="utf-8", xml_declaration=True)
    print(f"Guide covers {len(seen_channels)} of {len(wanted_ids)} channels with IDs -> {out_path}")
    print(f"Guide currently has a show in the time slot for {len(on_now)} of {len(wanted_ids)} channel IDs")
    return seen_channels, prog_channels


def write_report(channels, prog_ids, path, sample=15):
    """Write guide_report.md: how many channels per source have real listings."""
    by_src = {}
    for c in channels:
        tid = c["attrs"].get("tvg-id")
        r = by_src.setdefault(c["source"], {"total": 0, "ok": 0, "no_id": [], "no_listings": []})
        r["total"] += 1
        if not tid:
            r["no_id"].append(c["name"])
        elif tid not in prog_ids:
            r["no_listings"].append(f'{c["name"]} ({tid})')
        else:
            r["ok"] += 1
    total = sum(r["total"] for r in by_src.values())
    ok = sum(r["ok"] for r in by_src.values())
    lines = ["# Guide match report", "", f"Generated {date.today()}. {ok} of {total} channels have guide listings.", "",
             "| Source | Channels | With listings | No guide ID | ID but no listings |",
             "|---|---|---|---|---|"]
    for name, r in by_src.items():
        lines.append(f'| {name} | {r["total"]} | {r["ok"]} | {len(r["no_id"])} | {len(r["no_listings"])} |')
    for name, r in by_src.items():
        if r["no_id"] or r["no_listings"]:
            lines += ["", f"## {name}"]
            if r["no_id"]:
                lines.append(f'No guide ID (first {sample}): ' + ", ".join(r["no_id"][:sample]))
            if r["no_listings"]:
                lines.append(f'ID but no listings (first {sample}): ' + ", ".join(r["no_listings"][:sample]))
    duplicate_ids = {}
    for c in channels:
        tid = c["attrs"].get("tvg-id")
        if tid:
            duplicate_ids.setdefault(tid, []).append(c["name"])
    collisions = {tid: names for tid, names in duplicate_ids.items() if len(names) > 1}
    lines += ["", "## Guide ID conflicts", "",
              f"{len(collisions)} XMLTV IDs are assigned to multiple playlist channels."]
    for tid, names in list(collisions.items())[:sample]:
        lines.append(f"- `{tid}`: " + ", ".join(names))
    with open(path, "w", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")
    print(f"Guide report: {ok} of {total} channels have listings -> {path}")


# Call signs inside guide channel ids / display names, e.g. KABC.us, WFTV-DT, "ABC 7 (KABC)"
GUIDE_CALLSIGN_RE = re.compile(r"(?<![A-Z0-9])([KW][A-Z]{2,3})(?:-?(?:TV|DT|HD|LD|CD|LP))?(?![A-Z0-9])")


def station_match_score(channel, sign):
    """Prefer the station's primary feed over unrelated branded subchannels."""
    name = channel["name"].upper().strip()
    call = r"\b" + re.escape(sign) + r"(?:-(?:TV|DT|HD|LD|CD|LP))?\b"
    score = 0
    if re.match(call, name):
        score += 100  # WATC-DT 57.1 rather than a named secondary network
    if re.search(r"\b(?:ABC|NBC|CBS|FOX|CW|PBS)\b", name):
        score += 50   # ABC WSOC-TV rather than WSOC Now
    if re.search(call + r"\s+\d+\.1\b", name):
        score += 20
    if re.search(r"\b(?:NOW|PLUS|MOVIES|RADIO|GOLD)\b", name):
        score -= 30
    return score


def map_callsigns(channels, urls):
    """Give iptv-org local stations a guide id by matching call signs (KAAL, WFTV...)
    against the channels of a US local-stations guide. Returns (mapped, total)."""
    index = {}
    scheduled_ids = set()
    for url in urls:
        try:
            data = fetch_bytes_cached(url, 300)
            if data[:2] == b"\x1f\x8b":
                data = gzip.decompress(data)
            for _, el in ET.iterparse(io.BytesIO(data), events=("end",)):
                if el.tag == "channel":
                    texts = [el.get("id") or ""] + [(d.text or "") for d in el.findall("display-name")]
                    for t in texts:
                        for m in GUIDE_CALLSIGN_RE.finditer(t.upper()):
                            if m.group(1) not in NOT_CALLSIGNS:
                                index.setdefault(m.group(1), []).append(el.get("id"))
                    el.clear()
                elif el.tag == "programme":
                    scheduled_ids.add(el.get("channel"))
                    el.clear()
        except Exception as e:
            print(f"WARNING: could not read local guide {url}: {e}", file=sys.stderr)
    mapped = total = 0
    proposed = {}
    for c in channels:
        if not c["source"].lower().startswith("iptv-org"):
            continue
        signs = []
        for m in CALLSIGN_RE.finditer(c["name"]):
            tok = re.sub(r"-(TV|DT)$", "", m.group())
            if tok not in NOT_CALLSIGNS:
                signs.append(tok)
        if not signs:
            continue
        total += 1
        for tok in signs:
            candidate = next((cid for cid in index.get(tok, []) if cid in scheduled_ids), None)
            if candidate:
                proposed.setdefault(candidate, []).append((c, station_match_score(c, tok)))
                break
    collisions_avoided = 0
    original_ids = {c["attrs"].get("tvg-id") for c in channels}
    for cid, options in proposed.items():
        if cid in original_ids:
            collisions_avoided += len(options)
            continue
        # One schedule must never be assigned to multiple different channels.
        # Prefer a clear primary feed and leave other feeds with their own IDs.
        options.sort(key=lambda x: (-x[1], x[0]["name"].casefold()))
        channel = options[0][0]
        channel["attrs"]["tvg-id"] = cid
        mapped += 1
        collisions_avoided += len(options) - 1
    print(f"Local guide: matched {mapped} of {total} local stations by call sign; "
          f"avoided {collisions_avoided} shared-ID mappings ({len(index)} call signs in guide)")
    return mapped, total


def fav_key(name):
    """Name with (quality) and [tags] removed, lowercased, for matching favorites."""
    n = re.sub(r"\([^)]*\)|\[[^\]]*\]", " ", name.lower())
    return re.sub(r"\s+", " ", n).strip()


def load_favorites(path):
    try:
        return json.load(open(path, encoding="utf-8"))
    except FileNotFoundError:
        return {"channels": [], "keep_category_group": True}


def apply_favorites(channels, fav):
    """Pin favorites to numbers 1, 2, 3... in listed order. Returns names not found."""
    keep = fav.get("keep_category_group", True)
    used, missing, n = set(), [], 0
    for raw in fav.get("channels", []):
        prefix = raw.endswith("*")
        key = fav_key(raw[:-1] if prefix else raw)
        found = [c for c in channels if id(c) not in used and
                 (fav_key(c["name"]).startswith(key) if prefix else fav_key(c["name"]) == key)]
        if prefix:
            found.sort(key=lambda c: sort_name(c["name"]))
        if not found:
            missing.append(raw)
            continue
        for c in found:
            n += 1
            c["chno"] = n
            c["favorite"] = True
            c["out_group"] = f"Favorites;{c['group']}" if keep else "Favorites"
            used.add(id(c))
    return missing


def write_channel_list(channels, path):
    """channel_list.txt: every channel with its number, so you can search and pick favorites."""
    with open(path, "w", encoding="utf-8") as f:
        f.write("number | group | name | source\n")
        for c in sorted(channels, key=lambda c: c["chno"]):
            star = " *FAV*" if c.get("favorite") else ""
            f.write(f'{c["chno"]} | {c["group"]} | {c["name"]}{star} | {c["source"]}\n')
    print(f"Channel list -> {path}")


def write_category_report(channels, path, fav_missing=None, sample=40):
    """Write category_report.md: channels per group and what ended up unsorted."""
    counts = {}
    for c in channels:
        counts[c["group"]] = counts.get(c["group"], 0) + 1
    order = CATS["order"]
    names = sorted(counts, key=lambda g: order.index(g) if g in order else 999)
    lines = ["# Category report", "", f"Generated {date.today()}. {len(channels)} channels.", "",
             "| Group | Channels |", "|---|---|"]
    lines += [f"| {g} | {counts[g]} |" for g in names]
    favs = sum(1 for c in channels if c.get("favorite"))
    if favs or fav_missing:
        lines += ["", f"Favorites pinned: {favs}."]
        if fav_missing:
            lines.append("Favorites not found (check spelling against channel_list.txt): " + ", ".join(fav_missing))
    default = CATS["default_group"]
    left = [c for c in channels if c["group"] == default]
    if left:
        by_cat = {}
        for c in left:
            by_cat.setdefault(c["attrs"].get("group-title", "") or "(none)", []).append(c["name"])
        lines += ["", f"## Still in {default} ({len(left)})", ""]
        for k, names in sorted(by_cat.items(), key=lambda kv: -len(kv[1]))[:12]:
            lines.append(f"### {k} ({len(names)})")
            lines.append(", ".join(names[:25]) + (" ..." if len(names) > 25 else ""))
            lines.append("")
    with open(path, "w", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")
    print(f"Category report -> {path}")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--config", default="sources.json")
    ap.add_argument("--out", default="tampam3u.m3u")
    ap.add_argument("--numbers", default="channel_numbers.json")
    ap.add_argument("--categories", default="categories.json")
    ap.add_argument("--favorites", default="favorites.json")
    ap.add_argument("--excluded", default="excluded_channels.json")
    ap.add_argument("--renumber", action="store_true", help="ignore saved numbers and renumber every channel")
    ap.add_argument("--no-check", action="store_true")
    ap.add_argument("--no-epg", action="store_true")
    ap.add_argument("--workers", type=int, default=32)
    args = ap.parse_args()

    cfg = json.load(open(args.config))
    load_categories(args.categories)
    all_ch, epg_urls = [], []
    for s in cfg["sources"]:
        try:
            chans, guides = parse_m3u(fetch(s["url"]), s["name"], s.get("priority", 99))
            print(f"{s['name']}: {len(chans)} channels, {len(guides)} guide link(s)")
            all_ch.extend(chans)
            epg_urls.extend(guides)
        except Exception as e:
            print(f"WARNING: could not fetch {s['name']}: {e}", file=sys.stderr)
    # Licensed/redistributable event feeds are optional and deliberately separate.
    # All URLs in the resulting GitHub M3U are public, so paid/private tokens
    # must never be supplied here.
    for ppv in load_ppv_sources("ppv_sources.json"):
        try:
            chans, guides = parse_m3u(fetch(ppv["url"]), ppv["name"], 90)
            for ch in chans:
                ch["is_ppv"] = True
            all_ch.extend(chans)
            epg_urls.extend(guides)
            if ppv["epg_url"]:
                epg_urls.append(ppv["epg_url"])
            print(f'{ppv["name"]}: {len(chans)} authorized event streams')
        except Exception as e:
            print(f'WARNING: could not fetch {ppv["name"]}: {e}', file=sys.stderr)
    epg_urls.extend(cfg.get("extra_epg", []))
    epg_urls = list(dict.fromkeys(epg_urls))  # de-duplicate, keep order

    merged = merge_channels(all_ch, check_links=not args.no_check, workers=args.workers)
    print(f"After link check and de-duplication: {len(merged)}")
    # Do not publish a near-empty playlist because one upstream website or
    # internet route temporarily failed. Explicit intentional removals can
    # adjust the threshold in sources.json.
    minimum = cfg.get("minimum_channels", 500)
    if len(merged) < minimum:
        sys.exit(f"ERROR: only {len(merged)} channels survived; minimum is {minimum}. "
                 "Keeping the existing published playlist and guide unchanged.")

    for c in merged:
        c["group"] = "PPV" if c.get("is_ppv") else classify(c)
        c["original_tvg_id"] = c["attrs"].get("tvg-id", "")
    merged.sort(key=lambda c: (c["group"], sort_name(c["name"])))
    store = {} if args.renumber else load_numbers(args.numbers)
    assign_numbers(merged, store, date.today(), cfg.get("retain_days", 90))
    save_numbers(args.numbers, store)

    callsign_urls = cfg.get("callsign_epg", [])
    if callsign_urls and not args.no_epg:
        map_callsigns(merged, callsign_urls)
        epg_urls.extend(u for u in callsign_urls if u not in epg_urls)

    with open(args.excluded, encoding="utf-8") as f:
        exclusions = json.load(f)
    merged, excluded = apply_exclusions(merged, exclusions)
    print(f"Channel exclusions: removed {len(excluded)} channels; {len(merged)} remain")
    fav_missing = apply_favorites(merged, load_favorites(args.favorites))
    if fav_missing:
        print("WARNING: favorites not found: " + ", ".join(fav_missing), file=sys.stderr)
    merged.sort(key=lambda c: c["chno"])
    write_category_report(merged, "category_report.md", fav_missing)
    write_channel_list(merged, "channel_list.txt")

    epg_public = cfg.get("epg_public_url", "")
    with open(args.out, "w", encoding="utf-8") as f:
        f.write(f'#EXTM3U url-tvg="{epg_public}" x-tvg-url="{epg_public}"\n')
        for c in merged:
            a = c["attrs"]
            parts = ["-1"]
            if a.get("tvg-id"):
                parts.append(f'tvg-id="{a["tvg-id"]}"')
            parts.append(f'tvg-name="{c["name"]}"')
            parts.append(f'tvg-chno="{c["chno"]}"')
            if a.get("tvg-logo"):
                parts.append(f'tvg-logo="{a["tvg-logo"]}"')
            parts.append(f'group-title="{c.get("out_group", c["group"])}"')
            f.write(f'#EXTINF:{" ".join(parts)},{c["name"]}\n')
            for o in c["opts"]:
                f.write(o + "\n")
            f.write(c["url"] + "\n")
    print(f"Wrote {len(merged)} channels to {args.out}")

    if not args.no_epg:
        wanted = {c["attrs"]["tvg-id"] for c in merged if c["attrs"].get("tvg-id")}
        names = {c["attrs"]["tvg-id"]: c["name"] for c in merged if c["attrs"].get("tvg-id")}
        aliases = dict(cfg.get("epg_aliases", {}))
        aliases.update(discover_exact_epg_aliases(epg_urls, wanted, names, aliases))
        _, prog_ids = build_epg(epg_urls, wanted, cfg.get("epg_output", "epg.xml.gz"),
                                names, aliases)
        minimum_epg = min(cfg.get("minimum_epg_channels", 400), max(1, len(wanted) // 4))
        if len(prog_ids) < minimum_epg:
            sys.exit(f"ERROR: only {len(prog_ids)} guide IDs have programmes; "
                     f"minimum is {minimum_epg}. Not publishing an empty guide.")
        write_report(merged, prog_ids, "guide_report.md")
        with open("missing_guide_channels.txt", "w", encoding="utf-8") as missing:
            missing.write("group | channel | tvg-id | source\n")
            for ch in sorted(merged, key=lambda ch: (ch["group"], ch["name"].casefold())):
                cid = ch["attrs"].get("tvg-id", "")
                if cid not in prog_ids:
                    missing.write(f'{ch["group"]} | {ch["name"]} | {cid} | {ch["source"]}\n')
        print("Complete missing-channel list -> missing_guide_channels.txt")


if __name__ == "__main__":
    main()
