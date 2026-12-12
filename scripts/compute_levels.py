#!/usr/bin/env python3
"""Compute CLC gamma levels from CBOE's free delayed SPX chain and write
levels.csv in BookMap/Cloud-Levels format (ES + MES rows).

Sources (all free, no key):
  - Primary gamma levels: ZeroGEX published ES levels (15-min delayed):
    https://zerogex.io/es-gamma-levels
  - Cross-check / fallback chain: CBOE delayed SPX options chain:
    https://cdn.cboe.com/api/global/delayed_quotes/options/_SPX.json (~15m delayed)
  - ES futures quote + daily history: Yahoo Finance chart API (free)
When ZeroGEX is available, its published call wall / put wall / gamma flip are
used and labelled "(ZeroGEX)" in the CSV. The CBOE calculation is still run as
an independent cross-check; if ZeroGEX cannot be fetched, CBOE-calculated
levels are used and labelled "(CBOE calc)".
Method (validated 2026-10-02 against published GEX levels):
  - 0-1 DTE window; per-strike $B gamma = OI * gamma * spot^2 / 1e9
  - Call wall = max call-side gamma at strikes >= spot
  - Put wall  = max put-side gamma at strikes <= spot
  - Flip = midpoint of the adjacent strike pair whose net gamma straddles
    zero, nearest to spot
  - Net regime = sign of total net gamma (calls minus puts)
"""
import csv
import json
import re
import sys
import urllib.request
from collections import defaultdict
from datetime import date, datetime, timezone
from zoneinfo import ZoneInfo

UA = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) Chrome/126.0"}
SYMBOLS = ("ES", "MES")
COLORS = {
    "call_wall": ("#FFFFFF", "#C62828"),
    "flip": ("#000000", "#FFD740"),
    "spot": ("#FFFFFF", "#616161"),
    "put_wall": ("#FFFFFF", "#2E7D32"),
    "structural": ("#FFFFFF", "#1565C0"),
}


def fetch_json(url):
    req = urllib.request.Request(url, headers=UA)
    with urllib.request.urlopen(req, timeout=40) as r:
        return json.load(r)


def fetch_text(url):
    req = urllib.request.Request(url, headers=UA)
    with urllib.request.urlopen(req, timeout=30) as r:
        return r.read().decode("utf-8", "replace")


def fetch_zerogex_es():
    """Published ES dealer-positioning levels from ZeroGEX (free, ~15m delayed).

    The page embeds structured levels, e.g. (escaped in the RSC payload):
    "gammaFlip":null,"callWall":7264.5,"putWall":7062.75,...,"netGexAtSpot":-4.1e10
    flip is null when no zero-gamma crossing sits near spot. Older formats
    (meta description / share text) are kept as fallbacks.
    Returns dict with call_wall / put_wall / flip / net_gex_b, or None.
    """
    html = fetch_text("https://zerogex.io/es-gamma-levels")
    m = re.search(
        r'gammaFlip\\?":(null|[\d.]+),\\?"callWall\\?":([\d.]+),'
        r'\\?"putWall\\?":([\d.]+)(?:,\\?"maxPain\\?":[\d.]+)?'
        r'(?:,\\?"netGexAtSpot\\?":(-?[\d.eE+-]+))?',
        html)
    if m:
        net_b = float(m.group(4)) / 1e9 if m.group(4) else None
        if net_b is None:
            nm = re.search(r'netGexAtSpot\\?":(-?[\d.eE+-]+)', html)
            net_b = float(nm.group(1)) / 1e9 if nm else 0.0
        return {
            "net_gex_b": net_b,
            "flip": None if m.group(1) == "null" else float(m.group(1)),
            "call_wall": float(m.group(2)),
            "put_wall": float(m.group(3)),
        }
    m = re.search(
        r"Call Wall ([\d,]+) \| Put Wall ([\d,]+) \| Gamma Flip "
        r"([\d,]+|\u2014|-) \| Net GEX (-?\$[\d.]+B)",
        html)
    if m:
        def num(x):
            return float(x.replace(",", ""))
        return {
            "net_gex_b": float(m.group(4).replace("$", "").rstrip("B")),
            "flip": num(m.group(3)) if m.group(3)[0].isdigit() else None,
            "call_wall": num(m.group(1)),
            "put_wall": num(m.group(2)),
        }
    m = re.search(
        r"ES net GEX\s+([^\s]+B)\s+.+?gamma flip\s+([\d,]+)\s+.+?"
        r"call wall\s+([\d,]+)\s+.+?put wall\s+([\d,]+)",
        html, re.S)
    if not m:
        return None
    net_raw = m.group(1).replace("\u2212", "-").replace("$", "").rstrip("B")
    def num(s):
        return float(s.replace(",", ""))
    return {
        "net_gex_b": float(net_raw),
        "flip": num(m.group(2)),
        "call_wall": num(m.group(3)),
        "put_wall": num(m.group(4)),
    }


def parse_opt(sym):
    # root(4) + YYMMDD(6) + C/P + strike(8 digits / 1000), e.g. SPXW261001C03200000
    exp = date(2000 + int(sym[4:6]), int(sym[6:8]), int(sym[8:10]))
    return exp, sym[10], int(sym[11:]) / 1000.0


def yahoo_es():
    """ES futures quote + daily bars from Yahoo Finance (free, no key)."""
    url = "https://query1.finance.yahoo.com/v8/finance/chart/ES=F?range=5d&interval=1d"
    req = urllib.request.Request(url, headers=UA)
    with urllib.request.urlopen(req, timeout=30) as r:
        data = json.load(r)
    res = data["chart"]["result"][0]
    meta = res["meta"]
    spot = meta.get("regularMarketPrice")
    quote = res["indicators"]["quote"][0]
    bars = []
    for i, ts in enumerate(res["timestamp"]):
        d = datetime.fromtimestamp(ts, ZoneInfo("America/New_York")).date().isoformat()
        bars.append((d, quote["high"][i], quote["low"][i], quote["close"][i]))
    return spot, bars


def main():
    et_today = datetime.now(ZoneInfo("America/New_York")).date()

    # --- ES futures spot + prior-day HLC from Yahoo (free) ---
    spot = None
    pdh = pdl = pdc = None
    try:
        spot, bars = yahoo_es()
        done = [b for b in bars if b[0] < et_today.isoformat() and b[1]]
        if done:
            _, pdh, pdl, pdc = done[-1]
    except Exception as e:
        print(f"Yahoo ES fetch failed: {e}", file=sys.stderr)

    # --- Primary source first: ZeroGEX published ES levels ---
    zg = None
    try:
        zg = fetch_zerogex_es()
    except Exception as e:
        print(f"ZeroGEX fetch failed: {e}", file=sys.stderr)

    # --- SPX chain from CBOE: cross-check / fallback only. A CBOE failure
    # (e.g. its bot wall returning 403 since Nov 2026) must not block the
    # ZeroGEX primary levels. ---
    calc_cw = calc_pw = calc_flip = None
    calc_net = None
    try:
        raw = fetch_json("https://cdn.cboe.com/api/global/delayed_quotes/options/_SPX.json")
    except Exception as e:
        print(f"CBOE chain fetch failed: {e} - cross-check skipped", file=sys.stderr)
        raw = None
    if raw is None:
        if not zg:
            print("no ZeroGEX and no CBOE - keeping previous levels.csv", file=sys.stderr)
            return 0
        opts = []
    else:
        opts = raw["data"]["options"]
    # SPX spot (from the chain itself) is used for strike selection;
    # ES spot (Yahoo) only for the ES/SPX translation ratio and reference row.
    spx_spot = None
    if raw is not None:
        try:
            spx_spot = float(raw["data"].get("close"))
        except Exception:
            spx_spot = None
        if spx_spot is None and not zg:
            print("no SPX spot - keeping previous levels.csv", file=sys.stderr)
            return 0
    if spot is None and spx_spot is not None:
        spot = spx_spot  # Yahoo failed: fall back to SPX close, no translation

    call_gex = defaultdict(float)
    put_gex = defaultdict(float)
    for o in opts:
        try:
            exp, typ, strike = parse_opt(o["option"])
        except Exception:
            continue
        dte = (exp - et_today).days
        if dte < 0 or dte > 1:  # 0-1 DTE: the gamma that matters intraday
            continue
        g = (o.get("open_interest") or 0) * (o.get("gamma") or 0)
        if typ == "C":
            call_gex[strike] += g
        else:
            put_gex[strike] += g

    strikes = sorted(set(call_gex) | set(put_gex))
    if not strikes and not zg:
        print("no strikes parsed - keeping previous levels.csv", file=sys.stderr)
        return 0
    if strikes and spx_spot and spot:
        norm = spx_spot ** 2 / 1e9  # $B per 1% move
        net = {k: (call_gex[k] - put_gex[k]) * norm for k in strikes}

        cw = max([k for k in strikes if k >= spx_spot], key=lambda k: call_gex[k] * norm)
        pw = max([k for k in strikes if k <= spx_spot], key=lambda k: put_gex[k] * norm)

        flip = None
        for a, b in zip(strikes, strikes[1:]):
            if net[a] == 0 or net[a] * net[b] < 0:
                mid = (a + b) / 2
                if flip is None or abs(mid - spx_spot) < abs(flip - spx_spot):
                    flip = mid

        net_total = sum(net.values())
        regime = "positive-gamma (dampening)" if net_total > 0 else "negative-gamma (amplifying)"

        # SPX levels -> ES levels: ES futures trade at a premium/discount to SPX.
        # Translate via the live ES/SPX ratio so walls land on his ES chart.
        adj = spot / spx_spot

        def es_level(x):
            return round(x * adj * 4) / 4  # ES tick = 0.25

        calc_cw, calc_pw = es_level(cw), es_level(pw)
        calc_flip = es_level(flip) if flip else None

        calc_net = net_total

    if zg:
        source = "ZeroGEX"
        cw_v, pw_v = zg["call_wall"], zg["put_wall"]
        flip_v = zg["flip"]
        regime = ("positive-gamma (dampening)" if zg["net_gex_b"] > 0
                  else "negative-gamma (amplifying)")
        net_total = zg["net_gex_b"]
        if calc_cw is not None:
            chk = (f"cross-check vs CBOE calc: dCW={cw_v - calc_cw:+.2f} "
                   f"dPW={pw_v - calc_pw:+.2f} "
                   + (f"dFlip={(flip_v - calc_flip):+.2f}"
                      if calc_flip and flip_v else "no flip to compare"))
        else:
            chk = "CBOE cross-check unavailable - ZeroGEX primary used"
    else:
        source = "CBOE calc"
        cw_v, pw_v, flip_v = calc_cw, calc_pw, calc_flip
        net_total = calc_net
        regime = ("positive-gamma (dampening)" if net_total > 0
                  else "negative-gamma (amplifying)")
        chk = "ZeroGEX unavailable - CBOE calc used"

    levels = [
        (cw_v, f"Call Wall {cw_v:.2f} ({source})", "call_wall"),
        (flip_v, f"Gamma Flip {flip_v:.2f} ({source})", "flip") if flip_v else None,
        (round(spot * 4) / 4, f"ES spot {spot:.2f}", "spot"),
        (pw_v, f"Put Wall {pw_v:.2f} ({source})", "put_wall"),
    ]
    if pdh and pdl:
        levels.append((round(pdh * 4) / 4, f"Prior Day High {pdh:.2f}", "structural"))
        levels.append((round(pdl * 4) / 4, f"Prior Day Low {pdl:.2f}", "structural"))
    levels = [lv for lv in levels if lv]

    header = ("Automap Command,Symbol,Price Level,Note,Foreground Color,"
              "Background Color,Diameter,Text Alignment,Draw Note Price Horizontal Line")
    with open("levels.csv", "w", newline="") as f:
        f.write(header + "\n")
        for sym in SYMBOLS:
            for price, note, kind in levels:
                fg, bg = COLORS[kind]
                f.write(f",{sym},{price:.2f},{note},{fg},{bg},1,center,TRUE\n")

    stamp = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M")
    print(f"[{stamp}Z] src={source} spot={spot:.2f} call_wall={cw_v:.2f} "
          f"put_wall={pw_v:.2f} flip={flip_v} net={net_total:+.2f}B {regime} "
          f"pdh={pdh} pdl={pdl} | {chk}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
