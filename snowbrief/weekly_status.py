#!/usr/bin/env python3
"""Bill's Monday snow status, sent every week through March 2027 (S809).

Bill, 12-21: "send a revised update every Monday morning through March" and "Track the
cold weather blocking and inform me if there is any change." Buddy, 12-22: "Set them up",
which replaces his 11-03 decision that quiet weeks stay silent, for this window only.

No model writes any of this. The numbers come from NOAA's daily NAO and AO index files
and the National Weather Service climate report for Philadelphia; the season estimate is
read from the baseline Bill last saw. A feed that is missing or old is named in the email
as unavailable, never filled in. If neither the NAO nor the climate report can be read,
build() returns None and the caller fails the run, so the 11:00 catch-up tries again.
"""
import csv
import html
import io
import json
import re
import urllib.request
from collections import defaultdict
from datetime import date, datetime, timedelta

FIRST, LAST = date(2026, 12, 28), date(2027, 3, 31)
CPC = "https://ftp.cpc.ncep.noaa.gov/cwlinks/norm.daily."
FEEDS = {"nao": CPC + "nao.cdas.z500.19500101_current.csv", "nao_ens": CPC + "nao.gefs.z500.120days.csv",
         "ao_ens": CPC + "ao.gefs.z1000.120days.csv",
         "climate": "https://forecast.weather.gov/product.php?site=PHI&product=CLI&issuedby=PHL&format=TXT"}
SOURCES = ("Sources: NOAA Climate Prediction Center daily NAO and AO indexes and their ensemble forecasts "
           "(cpc.ncep.noaa.gov); National Weather Service climate report for Philadelphia (weather.gov/phi).")
NEGATIVE, DAYS = -0.5, 3      # an index counts as negative at -0.5 or lower; a forecast needs 3 such days
UNAVAILABLE = {"state": None, "block": "Cold weather blocking\n- NOAA's blocking index could not be read this morning, "
                                       "so there is no blocking update this week."}
RANK = {"none": 0, "early": 1, "forecast": 2, "now": 3}


def due(today, days_since_send=None):
    """Owed: inside the window and nothing sent since this week's Monday. A restart later in the week
    stays silent; a Monday run that slipped to Tuesday because the box was off still sends."""
    return FIRST <= today <= LAST and (days_since_send is None or days_since_send > today.weekday())


def fetch(url):
    request = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0 (compatible; weekly-status)"})
    with urllib.request.urlopen(request, timeout=30) as r:
        return r.read(8_000_000).decode("utf-8", "replace")


def day(d):
    return f"{d:%B} {d.day}"


def latest(text, today):
    """(date, value) of the newest daily index, or ValueError if it is over four days old."""
    row = [r for r in csv.reader(io.StringIO(text)) if len(r) == 4 and r[0].isdigit() and r[3].strip()][-1]
    when, value = date(int(row[0]), int(row[1]), int(row[2])), float(row[3])
    if not timedelta(0) <= today - when <= timedelta(days=4) or not abs(value) < 10:
        raise ValueError("index is old or out of range")
    return when, value


def ensemble(text, today):
    """[(day, average over members)] from today on, from the newest forecast run only."""
    rows = list(csv.reader(io.StringIO(text)))[1:]
    newest = max(r[2] for r in rows if len(r) == 5)
    if not timedelta(0) <= today - date.fromisoformat(newest) <= timedelta(days=4):
        raise ValueError("forecast run is old")
    by_day = defaultdict(dict)         # day -> {member: value}: a repeated row cannot count twice
    for r in rows:
        if len(r) == 5 and r[2] == newest and r[3].strip() and date.fromisoformat(r[4]) >= today:
            by_day[date.fromisoformat(r[4])][r[1]] = float(r[3])
    if any(not abs(x) < 10 for v in by_day.values() for x in v.values()):
        raise ValueError("forecast is out of range")
    means = [(d, sum(v.values()) / len(v)) for d, v in sorted(by_day.items()) if len(v) >= 20]
    if len(means) < 10 or (means[-1][0] - means[0][0]).days != len(means) - 1:
        raise ValueError("forecast is incomplete")
    return means


def negative_from(means):
    """First day of the first run of DAYS or more days at or below NEGATIVE, else None."""
    run = []
    for d, m in means:
        if run and (d - run[-1]).days != 1:
            run = []
        run = run + [d] if m <= NEGATIVE else []
        if len(run) == DAYS:
            return run[0]
    return None


def snow_to_date(text, today):
    """(report date, fallen, normal) from the climate report's SNOWFALL section."""
    text = html.unescape(re.sub(r"<[^>]+>", "\n", text)).upper()
    m = re.search(r"CLIMATE SUMMARY FOR ([A-Z]+ \d{1,2} \d{4})", text)
    when = datetime.strptime(m[1].title(), "%B %d %Y").date()
    if not timedelta(0) <= today - when <= timedelta(days=4):
        raise ValueError("climate report is old")
    section = text[text.index("SNOWFALL (IN)"):]
    m = re.search(r"SINCE JUL 1\s+(T|\d+\.\d)R?\s+(T|\d+\.\d)\s", section[:900])
    return when, m[1], m[2]


def inches(value):
    return "a trace" if value == "T" else f"{value} inches"


def season(baseline):
    """The estimate Bill last saw, or a sentence that claims no number."""
    m = re.search(r"Central estimate:.*?~\s*(\d+)\s*[-\u2013]\s*(\d+)", baseline)
    if not m:
        return "Our season estimate has not changed since the last update."
    out = f"Our season estimate for Philadelphia is still {m[1]} to {m[2]} inches"
    line = baseline[m.start():].split("\n", 1)[0]
    snow = re.search(r"(\d+)\s*[-\u2013]\s*(\d+) snow events", line)
    ice = re.search(r"(\d+)\s*[-\u2013]\s*(\d+) ice/mix events", line)
    if snow and ice:
        out += f", from {snow[1]} to {snow[2]} snow events plus {ice[1]} to {ice[2]} ice or mixed events"
    return out + "."


def blocking(feeds, today):
    """(level, lines). level is None when the NAO itself cannot be read."""
    def read(key, fn):
        try:
            return fn(feeds[key], today)
        except Exception:
            return None
    nao, nao_ens = read("nao", latest), read("nao_ens", ensemble)
    ao_ens = read("ao_ens", ensemble)
    if not nao or not nao_ens:
        return None, ["- NOAA's blocking index could not be read this morning, so there is no blocking update this week."]
    nao_day, ao_day = negative_from(nao_ens), negative_from(ao_ens) if ao_ens else None
    if nao[1] <= NEGATIVE:
        level, first = "now", f"Blocking is in place (reading of {day(nao[0])}). This is the setup that can bring cold air and snow."
    elif nao_day:
        level, first = "forecast", f"There is no blocking now, but NOAA's models favor it from about {day(nao_day)}."
    elif ao_day:
        level, first = "early", ("There is no blocking now. One early sign: the wider Arctic index (AO) is forecast "
                                 f"to turn negative around {day(ao_day)}.")
    else:
        level, first = "none", f"There is no blocking now, and none shows in NOAA's forecast through {day(nao_ens[-1][0])}."
    values = [m for _, m in nao_ens]
    return level, ["- " + first,
                   f"- The index that tracks it (the NAO) was {nao[1]:+.1f} on {day(nao[0])}. NOAA's model average runs "
                   f"from {min(values):+.1f} to {max(values):+.1f} through {day(nao_ens[-1][0])}. Blocking needs it negative."]


def compare(level, previous):
    """(sentence, changed) against what Bill was last told."""
    before = (previous or {}).get("level")
    if level is None or before not in RANK:
        return "", False
    if level == before:
        return f"- That is the same as our {day(date.fromisoformat(previous['date']))} update.", False
    word = "stronger" if RANK[level] > RANK[before] else "weaker"
    return f"- This is a change since {day(date.fromisoformat(previous['date']))}: the signal for blocking is {word}.", True


def build(baseline, state_path, today, node, get=fetch):
    """{'subject','body','block','state'} or None when nothing trustworthy could be read."""
    feeds = {}
    for key, url in FEEDS.items():
        try:
            feeds[key] = get(url)
        except Exception as e:
            print(f"[weekly] {key} feed unavailable ({type(e).__name__})")
    level, lines = blocking(feeds, today)
    try:
        when, fallen, normal = snow_to_date(feeds["climate"], today)
        snow = (f"- At the Philadelphia airport: {inches(fallen)} through {day(when)}. "
                f"Normal by then is {inches(normal)}.")
    except Exception as e:
        print(f"[weekly] climate report unreadable ({type(e).__name__})")
        snow = None
    if level is None and snow is None:
        return None
    try:
        previous = json.loads(state_path.read_text())
        date.fromisoformat(previous["date"])
        previous = previous if isinstance(previous["level"], str) else None
    except Exception:
        previous = None
    sentence, changed = compare(level, previous)
    if sentence:
        lines.insert(1, sentence)
    block = "\n".join(["Cold weather blocking"] + lines + ["", "Snow so far"] +
                      [snow or "- The National Weather Service climate report could not be read this morning."])
    opening = ("The season forecast is the same this week, but the blocking outlook changed." if changed
               else "No change to the season forecast this week.")
    body = "\n".join(["Hi Bill,", "", opening, "", block, "- " + season(baseline), "", SOURCES, "", "Thanks,", node, ""])
    subject = f"Weekly snow update for {day(today)}: " + ("blocking outlook changed" if changed else "no change to the season forecast")
    state = {"date": today.isoformat(), "level": level} if level else previous
    return {"subject": subject, "body": body, "block": block, "state": state}


def add_block(email_body, status, node):
    """Put the status above the sign-off of a full update written by the panel."""
    head, sep, tail = email_body.rstrip().rpartition("\n\n")
    if sep and tail.strip().endswith(node) and len(tail) < 80:
        return f"{head}\n\n{status['block']}\n\n{SOURCES}\n\n{tail}\n"
    return f"{email_body.rstrip()}\n\n{status['block']}\n\n{SOURCES}\n"


def save(status, state_path):
    if status["state"]:
        state_path.write_text(json.dumps(status["state"]) + "\n")
