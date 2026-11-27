#!/usr/bin/env python3
"""vibe-theta engine: plan, decide, fill, decumulate, settle and stage far-OTM SPX
option trades for two paper portfolios. B sells puts whenever the hard rules pass.
A was gated by a System One gut check until 2026-11-16; the gut check is retired
and A is frozen: it sells no new options but still settles, decumulates and earns
the sleeve yield, as a no-options baseline.

Everything that talks to IBKR or the dashboard is done by
Claude following SKILL.md; this script only does arithmetic on JSON files.
Every command that changes something writes database documents to an
outbox directory plus outbox/manifest.json, which Claude sends to the
dashboard in one ArtifactData batch.

Commands
  init     create state from starting quotes
  plan     read a chain snapshot, pick strikes, size, compute probability space
  decide   decide per portfolio from the hard rules (and which portfolios still sell options)
  fill     paper-fill the plan into each portfolio
  decum    AAPL decumulation (down-day tranches, crash tranches, pace backstop)
  settle   simulate stops through price bars, settle expiries, sweep cash, mark
  stage    print create_order_instruction arguments (test or live)
  report   print a short text summary of state
  calendar is a date an NYSE trading day? (exit 0 yes, 10 no); needs no market data
  health   record a run's outcome (ok or failed) for the dashboard banner
"""
from __future__ import annotations

import argparse
import copy
import json
import math
import os
import sys
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import pricing as px  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent


# ---------------------------------------------------------------- io helpers

def load(path):
    with open(path) as f:
        return json.load(f)


def dump(obj, path):
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w") as f:
        json.dump(obj, f, indent=1, default=str)


def parse_dt(s):
    d = datetime.fromisoformat(s.replace("Z", "+00:00"))
    if d.tzinfo is None:
        d = d.replace(tzinfo=px.ET)
    return d.astimezone(px.ET)


def r2(x):
    return None if x is None else round(float(x), 2)


def r4(x):
    return None if x is None else round(float(x), 4)


class Outbox:
    """Collects dashboard database writes for one command."""

    def __init__(self, directory):
        self.dir = Path(directory)
        self.dir.mkdir(parents=True, exist_ok=True)
        mf = self.dir / "manifest.json"
        self.entries = load(mf) if mf.exists() else []

    def put(self, collection, doc_id, data, if_version=None, op="set"):
        fname = f"{collection.replace('/', '_')}__{doc_id}.json"
        dump(data, self.dir / fname)
        self.entries = [e for e in self.entries
                        if not (e["collection"] == collection and e["doc_id"] == doc_id)]
        e = {"op": op, "collection": collection, "doc_id": doc_id,
             "file_path": str((self.dir / fname).resolve())}
        if if_version:
            e["if_version"] = int(if_version)
        self.entries.append(e)

    def save(self):
        dump(self.entries, self.dir / "manifest.json")


def load_config(path=None):
    cfg = load(ROOT / "config.default.json")
    if path and os.path.exists(path):
        _deep_update(cfg, load(path))
    return cfg


def _deep_update(a, b):
    for k, v in b.items():
        if isinstance(v, dict) and isinstance(a.get(k), dict):
            _deep_update(a[k], v)
        else:
            a[k] = v


def event_id(ts, port, kind, extra=""):
    return f"{ts.strftime('%Y%m%dT%H%M')}-{port}-{kind}{('-' + extra) if extra else ''}"


# ---------------------------------------------------------------- portfolio math

def spx_from(state, spy):
    return spy * state["spx_spy_ratio"]


def option_value(pos, spx, now):
    T = px.years_to(px.expiry_dt(date.fromisoformat(pos["expiry"])), now)
    v = pos["entry_iv"]
    if pos["kind"] == "P":
        return px.bs_put(spx, pos["strike"], T, v)
    return px.bs_call(spx, pos["strike"], T, v)


def nlv(port, quotes, state, now):
    spx = spx_from(state, quotes["spy"])
    opt = sum(option_value(p, spx, now) * 100 * p["qty"]
              for p in port["positions"] if p["status"] == "open")
    aapl = port["aapl"]["shares"] * quotes["aapl"]
    spy = sum(l["shares"] for l in port["spy_lots"]) * quotes["spy"]
    sgov = port["sgov"]["shares"] * quotes["sgov"]
    return {"nlv": port["cash"] + aapl + spy + sgov - opt, "cash": port["cash"],
            "aapl": aapl, "spy": spy, "sgov": sgov, "short_options": -opt}


def margin_req(port, quotes, state, now, cfg, extra_positions=()):
    """Rough portfolio-margin style requirement (additive, no offsets)."""
    m = cfg["margin"]
    spx = spx_from(state, quotes["spy"])
    vals = nlv(port, quotes, state, now)
    total = max(vals["nlv"], 1.0)
    aapl_share = vals["aapl"] / total
    aapl_pct = m["concentrated_pct"] if aapl_share > m["concentration_share"] else m["stock_pct"]
    req = vals["aapl"] * aapl_pct / 100 + vals["spy"] * m["index_etf_pct"] / 100 \
        + vals["sgov"] * m["tbill_pct"] / 100
    stressed = spx * (1 + m["index_stress_pct"] / 100)
    for p in list(port["positions"]) + list(extra_positions):
        if p["status"] != "open":
            continue
        T = px.years_to(px.expiry_dt(date.fromisoformat(p["expiry"])), now)
        v = p["entry_iv"] + m["stress_vol_pts"] / 100
        if p["kind"] == "P":
            stress_val = px.bs_put(stressed, p["strike"], T, v)
        else:
            stress_val = px.bs_call(spx * (1 - m["index_stress_pct"] / 100 * 0.75), p["strike"], T, v)
        req += stress_val * 100 * p["qty"]
    return {"requirement": req, "nlv": vals["nlv"], "excess": vals["nlv"] - req,
            "excess_pct": (vals["nlv"] - req) / total * 100}


def crash_table(port, quotes, state, cfg, extra_positions=(), now=None):
    """Same-day crash with stops failing: option intrinsic + stock moves."""
    spx = spx_from(state, quotes["spy"])
    beta = cfg["crash"]["aapl_beta"]
    base_nlv = nlv(port, quotes, state, now or datetime.now(px.ET))["nlv"]
    rows = []
    open_pos = [p for p in list(port["positions"]) + list(extra_positions) if p["status"] == "open"]
    for pct in cfg["crash"]["scenarios_pct"]:
        f = pct / 100
        s_new = spx * (1 + f)
        opt_loss = sum(max(p["strike"] - s_new, 0) * 100 * p["qty"] for p in open_pos if p["kind"] == "P")
        aapl_loss = port["aapl"]["shares"] * quotes["aapl"] * max(beta * f, -0.95)
        spy_loss = sum(l["shares"] for l in port["spy_lots"]) * quotes["spy"] * f
        sleeve = port["sgov"]["shares"] * quotes["sgov"] + max(port["cash"], 0)
        after = base_nlv - opt_loss + aapl_loss + spy_loss
        m = cfg["margin"]
        aapl_after = port["aapl"]["shares"] * quotes["aapl"] * (1 + max(beta * f, -0.95))
        req_after = aapl_after * m["concentrated_pct"] / 100 \
            + sum(l["shares"] for l in port["spy_lots"]) * quotes["spy"] * (1 + f) * m["index_etf_pct"] / 100
        rows.append({
            "spx_move_pct": pct, "option_loss": r2(opt_loss), "aapl_change": r2(aapl_loss),
            "spy_change": r2(spy_loss), "sleeve": r2(sleeve),
            "sleeve_covers_option_loss": opt_loss <= sleeve,
            "nlv_after": r2(after), "req_after": r2(req_after),
            "forced_liquidation_risk": after < req_after,
        })
    return rows


def new_portfolio(name, uses_gate, cfg, aapl_px, sgov_px, today):
    st = cfg["start"]
    basis = st["aapl_basis"] or aapl_px
    shares_sgov = math.floor(st["sleeve_usd"] / sgov_px)
    return {
        "name": name, "uses_gate": uses_gate, "cash": st["sleeve_usd"] - shares_sgov * sgov_px,
        "aapl": {"shares": st["aapl_shares"], "basis": basis, "start_shares": st["aapl_shares"]},
        "spy_lots": [], "sgov": {"shares": shares_sgov},
        "positions": [],
        "realized": {},          # year -> {"opt_1256": x, "aapl_lt": y, "spy": z, "premium": p}
        "aapl_sales": [],        # [{"date", "shares", "price", "reason"}]
        "counts": {"trades": 0, "stops": 0, "skipped_gate": 0, "skipped_rules": 0},
        "start_date": today.isoformat(),
    }


def book(port, year, key, amount):
    y = port["realized"].setdefault(str(year), {"opt_1256": 0.0, "aapl_lt": 0.0, "spy": 0.0, "premium": 0.0})
    y[key] = round(y.get(key, 0.0) + amount, 2)


# ---------------------------------------------------------------- commands

def cmd_init(a):
    cfg = load_config(a.config)
    q = load(a.quotes)
    now = parse_dt(a.now) if a.now else datetime.now(px.ET)
    state = {
        "version": 1, "created": now.isoformat(), "mode": "paper",
        "spx_spy_ratio": cfg["spx_spy_ratio"], "config": cfg,
        "portfolios": {k: new_portfolio(v["name"], v["uses_gate"], cfg, q["aapl"], q["sgov"], now.date())
                       for k, v in cfg["portfolios"].items()},
        "last_mark": None,
    }
    dump(state, a.state)
    ob = Outbox(a.outbox)
    ob.put("state", "current", state)
    hist = mark_doc(state, q, now)
    ob.put("history", now.date().isoformat(), hist)
    ob.save()
    print(json.dumps({k: r2(v["nlv"]) for k, v in hist["portfolios"].items()}))


def mark_doc(state, quotes, now):
    out = {"date": now.date().isoformat(), "asof": now.isoformat(),
           "quotes": quotes, "spx": r2(spx_from(state, quotes["spy"])), "portfolios": {}}
    for k, p in state["portfolios"].items():
        v = nlv(p, quotes, state, now)
        mr = margin_req(p, quotes, state, now, state["config"])
        out["portfolios"][k] = {kk: r2(vv) for kk, vv in v.items()}
        out["portfolios"][k].update({"margin_excess_pct": r2(mr["excess_pct"]),
                                     "aapl_shares": p["aapl"]["shares"],
                                     "realized": p["realized"]})
    state["last_mark"] = out
    return out


def _snap_spot(snap, state):
    """SPX spot: put-call parity on the snapshot if given, else SPY x ratio."""
    spy = snap["spy"]["last"]
    par = snap.get("parity")
    if par:
        mid = lambda b, a_: (b + a_) / 2
        s_par = mid(par["call_bid"], par["call_ask"]) - mid(par["put_bid"], par["put_ask"]) + par["strike"]
        spy_at = snap["spy"].get("at_quote_time") or spy
        ratio = s_par / spy_at
        if 9.8 < ratio < 10.3:
            return spy * ratio, ratio, "parity"
    return spy * state["spx_spy_ratio"], state["spx_spy_ratio"], "stored ratio"


def cmd_plan(a):
    state = load(a.state)
    cfg = state["config"]
    snap = load(a.snapshot)
    leg_name = snap["leg"]
    leg = cfg["legs"][leg_name]
    now = parse_dt(snap["asof"])
    exp_d = date.fromisoformat(snap["expiry"])
    expiry = px.expiry_dt(exp_d)
    spx, ratio, ratio_src = _snap_spot(snap, state)
    T = px.years_to(expiry, now)
    vdays = px.variance_days(now, expiry)
    kind = leg["kind"]
    hv, hv_src = _realized(a, snap, now)

    # Implied vol per strike, backed out of the strike's own bid/ask mid with this
    # engine's spot and clock. IBKR's IV figure uses its own spot/time convention and
    # under-prices these puts by 0.2-0.4% of spot when fed back into our model, which
    # made every downstream number (marks, stops, margin, crash table) too rosy.
    chain = []
    for r in snap["chain"]:
        r = dict(r)
        r["iv_ibkr"] = r.get("iv")
        bid, ask = r.get("bid"), r.get("ask")
        mid = (bid + ask) / 2 if bid is not None and ask and ask > 0 else None
        fit = px.implied_vol_put(spx, r["strike"], T, mid) if kind == "P" and mid else None
        r["iv"] = fit if fit else (r.get("iv") if r.get("iv") and r["iv"] > 0 else None)
        r["iv_source"] = "mid" if fit else ("ibkr" if r["iv"] else None)
        chain.append(r)
    # Clean bids: a put can't bid more than any put closer to the money. A stray quote
    # that breaks this (7105 bidding 0.10 between 7100 and 7115 at 0.05) is not a
    # price anyone would fill, so selection and fills use the cleaned bid.
    if kind == "P":
        floor_ = None
        for r in sorted(chain, key=lambda r: -r["strike"]):
            raw = r.get("bid")
            if raw is not None:
                floor_ = raw if floor_ is None else min(floor_, raw)
            r["bid_raw"] = raw
            r["bid"] = floor_ if raw is not None else raw
    pts = [(r["strike"], r["iv"]) for r in chain if r["iv"]]
    nearest = min((abs(k / spx - 1) for k, _ in pts), default=1)
    if nearest > 0.005 and snap["spy"].get("iv"):
        # the chain stops short of spot: anchor at-the-money vol with the index's
        # own implied vol so the density chart isn't flattened by OTM skew
        pts.append((spx, snap["spy"]["iv"]))
    smile = px.Smile(spx, pts)
    stop_mult = leg["stop_mult"]
    tick = cfg["costs"]["tick"]
    comm = cfg["costs"]["commission_per_contract"]
    bump = cfg["stops"]["vol_bump_pts_per_pct"]
    sd_hist = px.hist_scale(hv, vdays)

    rows = []
    for r in sorted(chain, key=lambda r: r["strike"]):
        K = r["strike"]
        iv = r.get("iv") if r.get("iv") and r["iv"] > 0 else smile.iv(K)
        otm = (spx - K) / spx * 100 if kind == "P" else (K - spx) / spx * 100
        bid = r.get("bid") or 0.0
        g = px.put_greeks(spx, K, T, iv) if kind == "P" else None
        row = {"strike": K, "otm_pct": r2(otm), "bid": bid, "bid_raw": r.get("bid_raw", bid), "ask": r.get("ask"),
               "iv": r4(iv), "iv_ibkr": r.get("iv_ibkr"), "iv_source": r.get("iv_source") or "smile",
               "contract_id_ex": r.get("contract_id_ex"),
               "model": r4(px.bs_put(spx, K, T, iv) if kind == "P" else px.bs_call(spx, K, T, iv)),
               "p_itm_rn": px.p_itm_rn(spx, K, T, iv, kind),
               "p_itm_hist": px.p_below_hist(spx, K, hv, vdays) if kind == "P"
               else 1 - px.p_below_hist(spx, K, hv, vdays)}
        if g:
            row.update({k: r4(v) for k, v in g.items()})
        if bid > 0 and kind == "P":
            stop_px = max(bid * stop_mult, leg.get("stop_min", 0), bid + 2 * tick)
            # Sticky strike floor: as SPX falls the strike moves toward the money, where
            # today's smile is lower, but a put's own vol does not fall in a selloff.
            # (This used to slide along the smile, which cut the strike's vol from 0.67
            # to 0.43 on the way down and put the stop twice as far away as it is.)
            s_star = px.stop_spx_level(K, T, lambda S, K=K, iv=iv: max(smile.iv(K, S), iv), stop_px, spx, bump)
            row["stop_price"] = r2(stop_px)
            row["stop_spx"] = r2(s_star)
            row["stop_drop_pct"] = r2((s_star - spx) / spx * 100)
            row["p_touch_rn"] = px.p_touch(spx, s_star, smile.iv(s_star) * math.sqrt(T))
            # fat-tail touch: 2 x t-tail beyond the stop level (reflection principle)
            row["p_touch_hist"] = min(1.0, 2 * px.p_below_hist(spx, s_star, hv, vdays))
            pt = row["p_touch_hist"]
            row["ev_hist"] = r2((1 - pt) * bid * 100 - pt * (stop_px - bid) * 100 - comm - pt * comm)
        rows.append(row)
    for row in rows:
        for k in ("p_itm_rn", "p_itm_hist", "p_touch_rn", "p_touch_hist"):
            if k in row:
                row[k] = float(f"{row[k]:.3g}")

    # strike choice: furthest OTM meeting target premium, else min premium
    cands = [r for r in rows if r["otm_pct"] >= leg["min_otm_pct"] and r["bid"] and r["contract_id_ex"]]
    chosen, why = None, None
    for floor_, label in ((leg["target_bid"], "target premium"), (leg["min_bid"], "minimum premium")):
        ok = [r for r in cands if r["bid"] >= floor_ - 1e-9]
        if ok:
            chosen = max(ok, key=lambda r: r["otm_pct"])
            why = f"furthest strike at least {leg['min_otm_pct']}% OTM with bid >= ${floor_:.2f} ({label})"
            break
    rules = []
    extend = None
    if chosen and chosen["strike"] == min(r["strike"] for r in rows) and kind == "P" and not a.final:
        # the best strike may lie further out than the chain we were given
        extend = {"min_strike": int(chosen["strike"] * 0.90 // 25 * 25),
                  "max_strike": int(chosen["strike"] - 1),
                  "how": "get_option_data with this range, snapshot those puts (every 25 points), "
                         "append them to snapshot.json and re-run plan. If IBKR lists no lower "
                         "strikes, re-run plan with --final."}
    if not leg["enabled"]:
        rules.append("leg disabled in config")
    if chosen is None:
        rules.append(f"no strike {leg['min_otm_pct']}%+ OTM bids at least ${leg['min_bid']:.2f}")
    if T <= 0:
        rules.append("expiry already passed")

    # refine: ask for 5-point strikes around the chosen one if the grid was coarse
    strikes = sorted(r["strike"] for r in rows)
    refine = []
    if chosen and len(strikes) > 1:
        step = min(b - a_ for a_, b in zip(strikes, strikes[1:]))
        if step > 5:
            # the best strike lies between the pick and the next sampled strike below it
            k0 = chosen["strike"]
            sub = 5 if step <= 25 else 10
            refine = [k for k in range(int(k0 - step + sub), int(k0), sub) if k not in strikes]

    # density curves for the chart
    lo, hi = spx * 0.90, spx * 1.03
    grid = [lo + (hi - lo) * i / 160 for i in range(161)]
    dens_rn = px.rn_density(spx, smile, T, grid) if T > 0 else [0] * len(grid)
    dens_h = [px.pdf_hist(spx, x, hv, vdays) for x in grid]

    # sizing and risk per portfolio
    quotes = {"spy": snap["spy"]["last"], "aapl": snap["aapl"]["last"], "sgov": snap["sgov"]["last"]}
    state["spx_spy_ratio"] = ratio
    sizing = {}
    if chosen:
        notional = spx * 100
        today = now.date().isoformat()
        for k, p in state["portfolios"].items():
            v = nlv(p, quotes, state, now)
            # A put that settles at today's close stops being risk before this one starts
            # mattering, so it doesn't use up room for a later expiry (the 3 PM overnight
            # leg used to be blocked by the morning 0DTE and last night's put).
            live = [q for q in p["positions"] if q["status"] == "open"
                    and not (exp_d.isoformat() > today and q["expiry"] == today)]
            p_s = dict(p, positions=live)
            open_notional = sum(spx * 100 * q["qty"] for q in live)
            leg_open = sum(spx * 100 * q["qty"] for q in live if q["leg"] == leg_name)
            room = min(cfg["sizing"]["max_total_notional_x"] * v["nlv"] - open_notional,
                       leg.get("max_notional_x", 99) * v["nlv"] - leg_open)
            qty = max(int(room // notional), 0)
            trial = []
            while qty > 0:
                trial = [{"status": "open", "kind": kind, "strike": chosen["strike"], "qty": qty,
                          "expiry": exp_d.isoformat(), "entry_iv": chosen["iv"]}]
                mr = margin_req(p_s, quotes, state, now, cfg, trial)
                if mr["excess_pct"] >= cfg["sizing"]["min_margin_excess_pct"]:
                    break
                qty -= 1
            mr = margin_req(p_s, quotes, state, now, cfg, trial if qty else ())
            sizing[k] = {"qty": qty, "nlv": r2(v["nlv"]),
                         "leverage_x": r2((open_notional + qty * notional) / v["nlv"]),
                         "margin_excess_pct_after": r2(mr["excess_pct"]),
                         "crash": crash_table(p, quotes, state, cfg, trial if qty else (), now)}
            if qty == 0:
                sizing[k]["note"] = "no room under leverage cap and margin buffer"

    brief = make_brief(snap, spx, chosen, leg_name, now, rows)
    plan = {
        "plan_id": f"{now.date().isoformat()}-{leg_name}", "asof": now.isoformat(), "leg": leg_name,
        "kind": kind, "expiry": exp_d.isoformat(), "hours_left": r2(T * px.HOURS_PER_YEAR),
        "variance_days": r4(vdays), "spx": r2(spx), "spy": snap["spy"]["last"], "ratio": r4(ratio),
        "ratio_source": ratio_src, "hv30": r4(hv), "hv_source": hv_src,
        "hv_ibkr": snap["spy"].get("hv30"), "atm_iv": r4(smile.iv(spx)),
        "quote_status": snap.get("quote_status", "unknown"),
        "smile": {"k": [r4(x) for x in smile.k], "v": [r4(x) for x in smile.v]},
        "rows": rows, "chosen": chosen, "choice_rule": why, "hard_rules_failed": rules,
        "refine_strikes": refine, "extend": extend, "sizing": sizing,
        "density": {"x": [r2(x) for x in grid], "rn": [float(f"{d:.4g}") for d in dens_rn],
                    "hist": [float(f"{d:.4g}") for d in dens_h]},
        "brief": brief, "gate": None, "decisions": {}, "fills": {}, "approval": None,
    }
    dump(plan, a.out)
    dump(state, a.state)
    if a.outbox:
        ob = Outbox(a.outbox)
        ob.put("plans", plan["plan_id"], plan)
        ob.save()
    summary = {"plan_id": plan["plan_id"], "spx": plan["spx"], "chosen": chosen and {
        k: chosen[k] for k in ("strike", "otm_pct", "bid", "iv", "p_itm_rn", "p_itm_hist",
                               "stop_price", "p_touch_hist", "ev_hist")},
        "qty": {k: v["qty"] for k, v in sizing.items()}, "rules_failed": rules, "refine": refine,
        "extend": extend}
    print(json.dumps(summary, indent=1))
    if extend:
        sys.exit(3)


def _realized(a, snap, now):
    """Realized vol from SPY's daily closes (IBKR price history), not IBKR's
    historical_vol field, which read 13.7% on Nov 16 2026 when the last 21 sessions
    had actually run at 22%."""
    path = getattr(a, "daily_bars", None)
    if path and os.path.exists(path):
        b = load(path)
        closes = [c for t, c in zip(b["time"], b["close"]) if parse_dt(t).astimezone(px.ET).date() < now.date()]
        hv = px.realized_vol(closes, snap["spy"].get("last"))
        if hv:
            return hv, f"SPY daily closes, last 21 sessions plus today ({len(closes)} closes)"
    if snap["spy"].get("hv30"):
        return snap["spy"]["hv30"], "IBKR historical_vol field (known to understate; pass --daily-bars)"
    return 0.15, "default 15% (no data)"


def _words_move(pct):
    a_ = abs(pct)
    if a_ < 0.25:
        return "about flat"
    size = "slightly" if a_ < 0.6 else "moderately" if a_ < 1.2 else "sharply" if a_ < 2.5 else "violently"
    return f"{size} {'up' if pct > 0 else 'down'} ({pct:+.1f}%)"


def _words_level(x, cuts, labels):
    for c, l in zip(cuts, labels):
        if x < c:
            return l
    return labels[-1]


def make_brief(snap, spx, chosen, leg_name, now, rows):
    s = snap["spy"]
    lines = []
    if s.get("prior_close"):
        if s.get("open"):
            lines.append(f"The S&P 500 opened {_words_move((s['open'] / s['prior_close'] - 1) * 100)} versus yesterday's close")
        lines.append(f"and is now {_words_move((s['last'] / s['prior_close'] - 1) * 100)} on the day.")
    if s.get("iv"):
        lvl = _words_level(s["iv"], [0.12, 0.17, 0.24, 0.35], ["very calm", "calm", "normal", "elevated", "panicky"])
        lines.append(f"Index implied volatility is {lvl} ({s['iv'] * 100:.0f}%).")
    if s.get("iv_pctile_52w") is not None:
        lines.append(f"That is {_words_level(s['iv_pctile_52w'], [0.2, 0.5, 0.8, 0.95], ['near the bottom of', 'in the lower half of', 'in the upper half of', 'near the top of', 'at the very top of'])} its one-year range.")
    if s.get("hv30"):
        lines.append(f"Realized volatility over the last month was {_words_level(s['hv30'], [0.10, 0.15, 0.22, 0.32], ['very calm', 'calm', 'normal', 'choppy', 'turbulent'])}.")
    when = "this afternoon to hold overnight" if leg_name.startswith("1dte") else "this morning, expiring today"
    if chosen:
        lines.append(f"The planned trade sells a put about {chosen['otm_pct']:.1f}% below the index {when}.")
    return " ".join(lines)


def _answer(item, qid):
    ans = item.get("answers", {}).get(qid, {})
    return ans.get("noul", ans.get("yes", ans.get("p")))


def _require_full_chain(plan):
    if plan.get("extend"):
        sys.exit("plan needs a wider chain first: " + json.dumps(plan["extend"]))


def portfolio_rules():
    """Which portfolios still sell options comes from the repo config, not the stored state."""
    return load_config(ROOT / "config.local.json")["portfolios"]


def cmd_decide(a):
    """Per-portfolio trade decisions from the hard rules alone. There is no gut check
    (retired 2026-11-16 after it was fed week-old headlines); a portfolio whose repo
    config says `sells_options: false` takes no new options."""
    plan = load(a.plan)
    _require_full_chain(plan)
    state = load(a.state)
    rules = portfolio_rules()
    plan["gate"] = {"retired": True, "pass": True,
                    "note": "no gut check: retired 2026-11-16; decisions use the hard rules only"}
    for k, p in state["portfolios"].items():
        pr = rules.get(k, {})
        if pr.get("sells_options") is False:
            d = {"trade": False, "frozen": True,
                 "reason": f"frozen: no new options since {pr.get('frozen_since', 'the gut check was retired')}"}
        elif plan["hard_rules_failed"]:
            d = {"trade": False, "reason": "; ".join(plan["hard_rules_failed"])}
        elif plan["sizing"].get(k, {}).get("qty", 0) == 0:
            d = {"trade": False, "reason": plan["sizing"].get(k, {}).get("note", "size 0")}
        else:
            d = {"trade": True, "reason": "rules pass"}
        plan["decisions"][k] = d
    dump(plan, a.plan)
    if a.outbox:
        ob = Outbox(a.outbox)
        ob.put("plans", plan["plan_id"], plan)
        ob.save()
    want = load_config(ROOT / "config.local.json").get("approvals", {}).get("stage_ibkr", "off")
    passed = not plan["hard_rules_failed"]
    nxt = (f"plan passed: stage_ibkr={want}. Run `stage --mode {want}`, create the IBKR instruction, "
           "then `link --instruction-id ... --ibkr-url ...`") if passed and want != "off" else \
          ("plan passed: run `link --dashboard ...` (no IBKR staging)" if passed else
           "plan did not pass: run `link` with no links; notification without click-through")
    print(json.dumps({"decisions": plan["decisions"], "approval_next": nxt}, indent=1))


def cmd_fill(a):
    plan = load(a.plan)
    _require_full_chain(plan)
    state = load(a.state)
    cfg = state["config"]
    ob = Outbox(a.outbox)
    now = parse_dt(plan["asof"])
    comm = cfg["costs"]["commission_per_contract"]
    c = plan["chosen"]
    leg = cfg["legs"][plan["leg"]]
    names = portfolio_rules()
    for k, p in state["portfolios"].items():
        p["name"] = names.get(k, {}).get("name", p["name"])
        p["uses_gate"] = False
        d = plan["decisions"].get(k, {})
        if not d.get("trade"):
            if d.get("frozen"):
                p["counts"]["frozen"] = p["counts"].get("frozen", 0) + 1
            else:
                key = "skipped_gate" if ("gut check" in d.get("reason", "") or "headline veto" in d.get("reason", "")) else "skipped_rules"
                p["counts"][key] = p["counts"].get(key, 0) + 1
            continue
        qty = plan["sizing"][k]["qty"]
        price = c["bid"]
        stop_px = c.get("stop_price") or round(max(price * leg["stop_mult"], leg.get("stop_min", 0)), 2)
        pos = {"id": f"{plan['plan_id']}-{k}", "plan_id": plan["plan_id"], "leg": plan["leg"],
               "kind": plan["kind"], "strike": c["strike"], "expiry": plan["expiry"], "qty": qty,
               "entry_price": price, "entry_time": plan["asof"], "entry_iv": c["iv"],
               "spx_entry": plan["spx"], "stop": stop_px,
               "limit": round(stop_px + leg["limit_ticks"] * cfg["costs"]["tick"], 2),
               "stop_state": "armed", "checked_until": plan["asof"], "status": "open",
               "smile": plan.get("smile"), "contract_id_ex": c.get("contract_id_ex")}
        p["positions"].append(pos)
        p["cash"] += qty * 100 * price - qty * comm
        book(p, now.year, "opt_1256", qty * 100 * price - qty * comm)
        book(p, now.year, "premium", qty * 100 * price)
        p["counts"]["trades"] += 1
        plan["fills"][k] = {"qty": qty, "price": price, "stop": pos["stop"], "limit": pos["limit"]}
        ob.put("events", event_id(now, k, "open", plan["leg"]),
               {"ts": now.isoformat(), "portfolio": k, "type": "open", "leg": plan["leg"],
                "strike": c["strike"], "qty": qty, "price": price,
                "cash_flow": r2(qty * 100 * price - qty * comm)})
    dump(state, a.state)
    dump(plan, a.plan)
    ob.put("plans", plan["plan_id"], plan)
    ob.put("state", "current", state, if_version=a.state_version)
    ob.save()
    print(json.dumps(plan["fills"], indent=1))


def cmd_decum(a):
    """AAPL decumulation for both portfolios (identical rules, not gated)."""
    state = load(a.state)
    cfg = state["config"]
    d = cfg["decum"]
    snap = load(a.snapshot)
    now = parse_dt(snap["asof"])
    ob = Outbox(a.outbox)
    aapl, aapl_prev = snap["aapl"]["last"], snap["aapl"].get("prior_close")
    spy, spy_prev = snap["spy"]["last"], snap["spy"].get("prior_close")
    aapl_chg = (aapl / aapl_prev - 1) * 100 if aapl_prev else 0.0
    spx_chg = (spy / spy_prev - 1) * 100 if spy_prev else 0.0
    out = {}
    for k, p in state["portfolios"].items():
        sh = p["aapl"]["shares"]
        if sh <= 0:
            out[k] = "no AAPL left"
            continue
        stopped_today = any(q.get("stopped_at", "").startswith(now.date().isoformat()) for q in p["positions"])
        reason, n = None, 0
        if spx_chg <= d["crash_spx_pct"] or stopped_today:
            reason, n = "crash day", d["crash_tranche"]
        elif aapl_chg <= d["down_day_pct"]:
            reason, n = f"AAPL down {aapl_chg:.1f}%", d["tranche"]
        elif aapl < p["aapl"]["basis"]:
            reason, n = "AAPL below stepped-up basis", d["tranche"]
        else:
            start = date.fromisoformat(p["start_date"])
            years = max((now.date() - start).days / 365.25, 0)
            sold = p["aapl"]["start_shares"] - sh
            if sold < d["min_per_year"] * years - d["tranche"]:
                reason, n = "pace backstop", d["tranche"]
        if not reason:
            out[k] = f"hold (AAPL {aapl_chg:+.1f}%)"
            continue
        if any(s["date"] == now.date().isoformat() for s in p["aapl_sales"]):
            out[k] = "already sold today"
            continue
        n = min(n, sh)
        proceeds = n * aapl
        gain = n * (aapl - p["aapl"]["basis"])
        p["aapl"]["shares"] -= n
        p["cash"] += proceeds
        book(p, now.year, "aapl_lt", gain)
        p["aapl_sales"].append({"date": now.date().isoformat(), "shares": n, "price": aapl, "reason": reason})
        ob.put("events", event_id(now, k, "aapl-sale"),
               {"ts": now.isoformat(), "portfolio": k, "type": "aapl_sale", "shares": n, "price": aapl,
                "reason": reason, "realized_lt": r2(gain), "cash_flow": r2(proceeds)})
        out[k] = f"sold {n} @ {aapl:.2f} ({reason}), LT {'gain' if gain >= 0 else 'loss'} {gain:,.0f}"
    dump(state, a.state)
    ob.put("state", "current", state, if_version=a.state_version)
    ob.save()
    print(json.dumps(out, indent=1))


def _bars(files):
    """Merge IBKR columnar bar files into [(t_end, open, high, low, close)] in ET."""
    seen = {}
    for f in files:
        b = load(f)
        step = timedelta(seconds=b.get("chart_step", 300))
        for i, t in enumerate(b["time"]):
            t0 = parse_dt(t)
            seen[t0] = (t0, t0 + step, b["open"][i], b["high"][i], b["low"][i], b["close"][i])
    return [seen[k] for k in sorted(seen)]


def _smile_iv(pos, K, S):
    sm = pos.get("smile")
    if not sm or not sm.get("k"):
        return pos["entry_iv"]
    k = math.log(K / S)
    ks, vs = sm["k"], sm["v"]
    if k <= ks[0]:
        return vs[0]
    if k >= ks[-1]:
        return vs[-1]
    for i in range(1, len(ks)):
        if k <= ks[i]:
            w = (k - ks[i - 1]) / (ks[i] - ks[i - 1])
            return vs[i - 1] * (1 - w) + vs[i] * w
    return vs[-1]


def _settle_spx(pos, bars, ratio, spx_close, now):
    """SPX at the expiry date's close. Today's close for a same-day expiry; for an
    expiry settled late (a missed close run), the last bar on the expiry date."""
    exp_d = date.fromisoformat(pos["expiry"])
    if exp_d == now.date():
        return spx_close
    day = [b for b in bars if b[0].date() == exp_d]
    if not day:
        sys.exit(f"{pos['id']} expired {exp_d} but no bars cover that day: fetch a longer bar period")
    return day[-1][5] * ratio


def _stop_from_option_bars(pos, obars, upto):
    """Stops from the option's own traded prices (IBKR price history for the
    contract). This is the primary method; the model below is only a fallback."""
    start = parse_dt(pos["checked_until"])
    exp = px.expiry_dt(date.fromisoformat(pos["expiry"]))
    for t0, t1, o, h, l, c in obars:
        if t1 <= start or t0 >= min(upto, exp):
            continue
        if pos["stop_state"] == "armed":
            if t0 >= start and o >= pos["stop"]:
                # the option opened the bar beyond the stop: a true gap
                if o <= pos["limit"]:
                    return {"t": t0, "price": round(o, 2), "how": "stop-limit filled at open (option prices)"}
                pos["stop_state"] = "gapped"
                pos["gapped_at"] = t0.isoformat()
            elif h >= pos["stop"]:
                return {"t": t1, "price": pos["limit"], "how": "stop-limit filled intrabar (option prices)"}
            else:
                continue
        if pos["stop_state"] == "gapped" and l <= pos["limit"]:
            return {"t": t1, "price": pos["limit"], "how": "resting limit filled after gap (option prices)"}
    return None


def _simulate_stop(pos, bars, ratio, bump, upto):
    """FALLBACK ONLY, for when IBKR has no price history for the contract.
    Walk SPY bars after checked_until and model the option; returns (event or None).

    Time runs in trading-variance units, so the hours the market is closed don't
    eat the option's remaining life, and the strike's volatility never falls
    below where it was at entry on a down move (sticky strike, plus the bump)."""
    K, kind = pos["strike"], pos["kind"]
    start = parse_dt(pos["checked_until"])
    exp = px.expiry_dt(date.fromisoformat(pos["expiry"]))
    for t0, t1, o, h, l, c in bars:
        if t1 <= start or t0 >= min(upto, exp):
            continue
        entry_t = parse_dt(pos.get("entry_time") or pos["checked_until"])
        v_entry = px.variance_days(entry_t, exp)
        T = px.years_to(exp, entry_t) * px.variance_days(t1, exp) / v_entry if t1 < exp else 0.0

        def value(level):
            spx_l = level * ratio
            mv = (pos["spx_entry"] - spx_l) if kind == "P" else (spx_l - pos["spx_entry"])
            base = max(_smile_iv(pos, K, spx_l), pos["entry_iv"]) if mv > 0 else _smile_iv(pos, K, spx_l)
            v = base + bump * max(0.0, mv / pos["spx_entry"] * 100) / 100
            return px.bs_put(spx_l, K, T, v) if kind == "P" else px.bs_call(spx_l, K, T, v)

        # a bar that began before entry has no gap from the trader's point of view
        v_open = value(pos["spx_entry"] / ratio) if t0 < start else value(o)
        v_worst = value(l if kind == "P" else h)
        v_best = value(h if kind == "P" else l)
        if pos["stop_state"] == "armed":
            if v_open >= pos["stop"]:
                # the bar opened beyond the stop: a true gap
                if v_open <= pos["limit"]:
                    return {"t": t0, "price": round(v_open, 2), "how": "stop-limit filled at open"}
                pos["stop_state"] = "gapped"
                pos["gapped_at"] = t0.isoformat()
            elif v_worst >= pos["stop"]:
                # price moved through the stop inside the bar: treat as continuous,
                # the limit order fills on the way through (conservatively at the limit)
                return {"t": t1, "price": pos["limit"], "how": "stop-limit filled intrabar"}
            else:
                continue
        if pos["stop_state"] == "gapped" and v_best <= pos["limit"]:
            return {"t": t1, "price": pos["limit"], "how": "resting limit filled after gap"}
    return None


def cmd_settle(a):
    state = load(a.state)
    cfg = state["config"]
    now = parse_dt(a.now) if a.now else datetime.now(px.ET)
    q = load(a.quotes)          # {"spy":..., "aapl":..., "sgov":..., "spy_close": optional}
    if a.ratio:
        state["spx_spy_ratio"] = a.ratio
    ratio = state["spx_spy_ratio"]
    bars = _bars(a.bars or [])
    opt_dir = Path(a.option_bars) if a.option_bars else None
    bump = cfg["stops"]["vol_bump_pts_per_pct"]
    comm = cfg["costs"]["commission_per_contract"]
    ob = Outbox(a.outbox)
    log = {}
    # SPY's regular-session close (the bar ending at 16:00), not its last print at
    # ~16:21, which can include after-hours trades.
    rth_close = [b for b in bars if b[1].astimezone(px.ET) == px.expiry_dt(now.date())]
    spy_close = rth_close[-1][5] if rth_close else (q.get("spy_close") or q["spy"])
    spx_close = spy_close * ratio
    for k, p in state["portfolios"].items():
        log[k] = []
        for pos in p["positions"]:
            if pos["status"] != "open":
                continue
            of = opt_dir / f"{pos['id']}.json" if opt_dir else None
            obars = _bars([of]) if of and of.exists() else []
            if obars:
                ev = _stop_from_option_bars(pos, obars, now)
                pos["stop_source"] = "option prices"
            else:
                ev = _simulate_stop(pos, bars, ratio, bump, now)
                pos["stop_source"] = "model (no option price history)"
                log[k].append(f"note: {pos['id']} stop checked with the model, no option bars given")
            if ev:
                cost = pos["qty"] * 100 * ev["price"] + pos["qty"] * comm
                p["cash"] -= cost
                book(p, ev["t"].year, "opt_1256", -cost)
                pos.update({"status": "stopped", "exit_price": ev["price"], "stopped_at": ev["t"].isoformat(),
                            "pnl": r2(pos["qty"] * 100 * pos["entry_price"] - pos["qty"] * comm - cost)})
                p["counts"]["stops"] += 1
                ob.put("events", event_id(ev["t"], k, "stop", pos["leg"]),
                       {"ts": ev["t"].isoformat(), "portfolio": k, "type": "stop", "leg": pos["leg"],
                        "strike": pos["strike"], "qty": pos["qty"], "price": ev["price"], "how": ev["how"],
                        "pnl": pos["pnl"], "cash_flow": r2(-cost)})
                log[k].append(f"STOP {pos['leg']} {pos['strike']} @ {ev['price']} ({ev['how']})")
                continue
            last_bar_end = max((b[1] for b in (obars or bars)), default=None)
            if last_bar_end:
                pos["checked_until"] = max(parse_dt(pos["checked_until"]), min(last_bar_end, now)).isoformat()
            exp = px.expiry_dt(date.fromisoformat(pos["expiry"]))
            if now >= exp:
                settle_px = _settle_spx(pos, bars, ratio, spx_close, now)
                intrinsic = max(pos["strike"] - settle_px, 0) if pos["kind"] == "P" else max(settle_px - pos["strike"], 0)
                cost = pos["qty"] * 100 * intrinsic
                p["cash"] -= cost
                book(p, now.year, "opt_1256", -cost)
                pos.update({"status": "expired" if intrinsic == 0 else "assigned_cash",
                            "exit_price": round(intrinsic, 2), "settle_spx": r2(settle_px),
                            "pnl": r2(pos["qty"] * 100 * pos["entry_price"] - pos["qty"] * comm - cost)})
                ob.put("events", event_id(now, k, "expire", pos["leg"]),
                       {"ts": now.isoformat(), "portfolio": k, "type": "expire", "leg": pos["leg"],
                        "strike": pos["strike"], "qty": pos["qty"], "settle_spx": r2(settle_px),
                        "intrinsic": r2(intrinsic), "pnl": pos["pnl"], "cash_flow": r2(-cost)})
                log[k].append(f"{'expired worthless' if intrinsic == 0 else 'SETTLED ITM'} {pos['leg']} {pos['strike']} pnl {pos['pnl']}")
        # keep only open + last 30 closed positions in state
        closed = [x for x in p["positions"] if x["status"] != "open"]
        p["positions"] = [x for x in p["positions"] if x["status"] == "open"] + closed[-30:]
        log[k] += sweep(p, q, state, cfg, now, ob, k)
    hist = mark_doc(state, q, now)
    dump(state, a.state)
    ob.put("history", now.date().isoformat(), hist)
    ob.put("state", "current", state, if_version=a.state_version)
    ob.save()
    print(json.dumps({"log": log, "nlv": {k: v["nlv"] for k, v in hist["portfolios"].items()}}, indent=1))


def sweep(p, q, state, cfg, now, ob, k):
    """Cash to sleeve then SPY; negative cash from sleeve, then SPY, then AAPL (forced)."""
    msgs = []
    target = cfg["sleeve"]["target_usd"]
    sgov_val = p["sgov"]["shares"] * q["sgov"]
    if p["cash"] > 0:
        need = max(target - sgov_val, 0)
        buy = min(need, p["cash"])
        n = math.floor(buy / q["sgov"])
        if n > 0:
            p["sgov"]["shares"] += n
            p["cash"] -= n * q["sgov"]
            msgs.append(f"sleeve +{n} SGOV")
        n = math.floor(p["cash"] / q["spy"]) if p["cash"] > q["spy"] else 0
        if n > 0:
            p["spy_lots"].append({"date": now.date().isoformat(), "shares": n, "price": q["spy"]})
            p["cash"] -= n * q["spy"]
            msgs.append(f"bought {n} SPY")
    if p["cash"] < 0:
        n = min(math.ceil(-p["cash"] / q["sgov"]), p["sgov"]["shares"])
        p["sgov"]["shares"] -= n
        p["cash"] += n * q["sgov"]
        if n:
            msgs.append(f"paid {n} SGOV from sleeve")
    if p["cash"] < 0:
        while p["cash"] < 0 and p["spy_lots"]:
            lot = p["spy_lots"][-1]
            take = min(lot["shares"], math.ceil(-p["cash"] / q["spy"]))
            lot["shares"] -= take
            p["cash"] += take * q["spy"]
            book(p, now.year, "spy", take * (q["spy"] - lot["price"]))
            if lot["shares"] == 0:
                p["spy_lots"].pop()
            msgs.append(f"sold {take} SPY to cover")
    mr = margin_req(p, q, state, now, cfg)
    if p["cash"] < 0 or mr["excess"] < 0:
        # Selling stock only frees its margin rate (30% when concentrated), not its full
        # value, so sell in small steps until both cash and margin are whole again.
        n = 0
        while (p["cash"] < 0 or margin_req(p, q, state, now, cfg)["excess"] < 0) and p["aapl"]["shares"] > 0:
            step = min(10, p["aapl"]["shares"])
            p["aapl"]["shares"] -= step
            p["cash"] += step * q["aapl"]
            n += step
        book(p, now.year, "aapl_lt", n * (q["aapl"] - p["aapl"]["basis"]))
        p["aapl_sales"].append({"date": now.date().isoformat(), "shares": n, "price": q["aapl"],
                                "reason": "FORCED (margin)"})
        ob.put("events", event_id(now, k, "forced"),
               {"ts": now.isoformat(), "portfolio": k, "type": "forced_sale", "shares": n, "price": q["aapl"]})
        msgs.append(f"FORCED: sold {n} AAPL for margin")
    return msgs


def cmd_stage(a):
    """Arguments for create_order_instruction. test mode is never marketable."""
    plan = load(a.plan)
    c = plan["chosen"]
    if not c:
        print(json.dumps({"error": "no chosen strike"}))
        return
    if a.mode == "test":
        # Harmless by construction: BUY one put at the minimum tick. If someone
        # submits it by mistake, the worst case is owning one far-OTM put (~$6).
        side, qty, limit = "BUY", 1, 0.05
    else:
        side, qty, limit = "SELL", plan["sizing"][a.portfolio]["qty"], c["bid"]
    args = {"contract_id_ex": c["contract_id_ex"], "side": side, "order_type": "LIMIT",
            "limit_price": limit, "quantity": qty, "time_in_force": "DAY"}
    out = {"instruction": args, "mode": a.mode,
           "stop_to_attach": {"type": "STP LMT", "side": "BUY", "stop": c.get("stop_price"),
                              "limit": r2((c.get("stop_price") or 0) + 3 * 0.05)},
           "alert_spx_level": c.get("stop_spx")}
    print(json.dumps(out, indent=1))


def cmd_report(a):
    state = load(a.state)
    m = state.get("last_mark") or {}
    for k, p in state["portfolios"].items():
        mk = m.get("portfolios", {}).get(k, {})
        print(f"{k} {p['name']}: NLV {mk.get('nlv')}  AAPL {p['aapl']['shares']}  trades {p['counts']}")
        for y, r in p["realized"].items():
            print(f"   {y}: {r}")


def cmd_link(a):
    """Record the approval links (or their absence) on the plan."""
    plan = load(a.plan)
    passed = bool(plan.get("gate", {}) and plan["gate"].get("pass")) and not plan["hard_rules_failed"]
    want = load_config(ROOT / "config.local.json").get("approvals", {}).get("stage_ibkr", "off")
    staging = a.staging or want
    if passed and want != "off" and not a.instruction_id:
        sys.exit(f"config says stage_ibkr={want}: run `stage --mode {want}`, call "
                 "create_order_instruction with its instruction block, then re-run link "
                 "with --instruction-id and --ibkr-url from the result.")
    if passed and staging != want:
        sys.exit(f"--staging {staging} does not match config stage_ibkr={want}")
    plan["approval"] = {
        "status": "pending" if passed else "no-click-through",
        "gate_pass": passed, "dashboard": a.dashboard if passed else None,
        "ibkr_url": a.ibkr_url if passed else None, "instruction_id": a.instruction_id,
        "staging": staging if passed else "none", "created": datetime.now(px.ET).isoformat(),
    }
    dump(plan, a.plan)
    ob = Outbox(a.outbox)
    ob.put("plans", plan["plan_id"], plan)
    ob.save()
    print(json.dumps(plan["approval"], indent=1))


# ---------------------------------------------------------------- calendar and health

def _easter(y):
    a, b, c = y % 19, y // 100, y % 100
    d, e = b // 4, b % 4
    f = (b + 8) // 25
    g = (b - f + 1) // 3
    h = (19 * a + b - d - g + 15) % 30
    i, k = c // 4, c % 4
    l = (32 + 2 * e + 2 * i - h - k) % 7
    m = (a + 11 * h + 22 * l) // 451
    month = (h + l - 7 * m + 114) // 31
    return date(y, month, (h + l - 7 * m + 114) % 31 + 1)


def _nth_weekday(y, month, weekday, n):
    """n-th (1-based) weekday of a month; n = -1 for the last one."""
    if n > 0:
        d = date(y, month, 1)
        d += timedelta(days=(weekday - d.weekday()) % 7)
        return d + timedelta(weeks=n - 1)
    d = date(y + (month == 12), month % 12 + 1, 1) - timedelta(days=1)
    return d - timedelta(days=(d.weekday() - weekday) % 7)


def _observed(d):
    if d.weekday() == 5:
        return d - timedelta(days=1)
    if d.weekday() == 6:
        return d + timedelta(days=1)
    return d


def nyse_holidays(y):
    """Regular NYSE full-day closures for year y (rules, not a fetched list).
    Unscheduled closures (national days of mourning, storms) are not known here."""
    h = {
        _nth_weekday(y, 1, 0, 3): "Martin Luther King Jr. Day",
        _nth_weekday(y, 2, 0, 3): "Washington's Birthday",
        _easter(y) - timedelta(days=2): "Good Friday",
        _nth_weekday(y, 5, 0, -1): "Memorial Day",
        _observed(date(y, 7, 4)): "Independence Day",
        _nth_weekday(y, 9, 0, 1): "Labor Day",
        _nth_weekday(y, 11, 3, 4): "Thanksgiving Day",
        _observed(date(y, 12, 25)): "Christmas Day",
    }
    ny = date(y, 1, 1)
    if ny.weekday() != 5:  # a Saturday New Year's Day is not made up on Dec 31
        h[_observed(ny)] = "New Year's Day"
    if y >= 2022:
        h[_observed(date(y, 6, 19))] = "Juneteenth"
    return h


def trading_day(d):
    if d.weekday() >= 5:
        return False, "weekend"
    name = nyse_holidays(d.year).get(d)
    return (False, name) if name else (True, "regular session")


def prev_trading_day(d):
    d -= timedelta(days=1)
    while not trading_day(d)[0]:
        d -= timedelta(days=1)
    return d


def cmd_calendar(a):
    d = date.fromisoformat(a.date) if a.date else datetime.now(px.ET).date()
    ok, why = trading_day(d)
    out = {"date": d.isoformat(), "trading_day": ok, "reason": why,
           "prev_trading_day": prev_trading_day(d).isoformat()}
    if ok:
        early = px.is_early_close(d)
        out.update(early_close=early, close=px.close_time(d).strftime("%H:%M"),
                   run_afternoon=not early)
        if early:
            out["reason"] = "early close (1:00 PM ET): skip the afternoon run"
    print(json.dumps(out))
    sys.exit(0 if ok else 10)


def cmd_health(a):
    """One doc per run plus health/current, which drives the dashboard banner.
    A failure also goes on the event tape."""
    now = parse_dt(a.now) if a.now else datetime.now(px.ET)
    doc = {"run": a.run, "status": a.status, "reason": a.reason or None,
           "at": now.isoformat(), "date": now.date().isoformat()}
    ob = Outbox(a.outbox)
    ob.put("health", f"{now.date().isoformat()}-{a.run}", doc)
    ob.put("health", "current", doc)
    if a.status == "failed":
        ob.put("events", event_id(now, "desk", "run-failed", a.run),
               {"ts": now.isoformat(), "portfolio": "–", "type": "run_failed",
                "run": a.run, "reason": a.reason or "unknown"})
    ob.save()
    print(json.dumps(doc, indent=1))


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sp = ap.add_subparsers(dest="cmd", required=True)
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--state", default="state.json")
    common.add_argument("--outbox", default="outbox")
    common.add_argument("--state-version", dest="state_version")

    s = sp.add_parser("init", parents=[common]); s.add_argument("--quotes", required=True)
    s.add_argument("--config"); s.add_argument("--now"); s.set_defaults(f=cmd_init)
    s = sp.add_parser("plan", parents=[common]); s.add_argument("--snapshot", required=True)
    s.add_argument("--out", default="plan.json")
    s.add_argument("--final", action="store_true", help="accept the chain as fetched (IBKR lists nothing further OTM)")
    s.add_argument("--daily-bars", dest="daily_bars", default="spy_daily.json",
                   help="IBKR SPY daily price history (THREE_MONTHS) for realized vol")
    s.set_defaults(f=cmd_plan)
    s = sp.add_parser("decide", parents=[common]); s.add_argument("--plan", default="plan.json")
    s.set_defaults(f=cmd_decide)
    s = sp.add_parser("fill", parents=[common]); s.add_argument("--plan", default="plan.json"); s.set_defaults(f=cmd_fill)
    s = sp.add_parser("decum", parents=[common]); s.add_argument("--snapshot", required=True); s.set_defaults(f=cmd_decum)
    s = sp.add_parser("settle", parents=[common]); s.add_argument("--quotes", required=True)
    s.add_argument("--bars", nargs="*"); s.add_argument("--now"); s.add_argument("--ratio", type=float)
    s.add_argument("--option-bars", dest="option_bars",
                   help="folder of IBKR price-history files, one per open position, named <position id>.json")
    s.set_defaults(f=cmd_settle)
    s = sp.add_parser("stage", parents=[common]); s.add_argument("--plan", default="plan.json")
    s.add_argument("--mode", choices=["test", "live"], default="test"); s.add_argument("--portfolio", default="B")
    s.set_defaults(f=cmd_stage)
    s = sp.add_parser("report", parents=[common]); s.set_defaults(f=cmd_report)
    s = sp.add_parser("link", parents=[common]); s.add_argument("--plan", default="plan.json")
    s.add_argument("--dashboard"); s.add_argument("--ibkr-url", dest="ibkr_url")
    s.add_argument("--instruction-id", dest="instruction_id"); s.add_argument("--staging")
    s.set_defaults(f=cmd_link)
    s = sp.add_parser("calendar"); s.add_argument("--date", help="YYYY-MM-DD, default today in New York")
    s.set_defaults(f=cmd_calendar)
    s = sp.add_parser("health", parents=[common])
    s.add_argument("--run", required=True, choices=["morning", "afternoon", "close"])
    s.add_argument("--status", required=True, choices=["ok", "failed"])
    s.add_argument("--reason", default=""); s.add_argument("--now")
    s.set_defaults(f=cmd_health)
    a = ap.parse_args()
    a.f(a)


if __name__ == "__main__":
    main()
