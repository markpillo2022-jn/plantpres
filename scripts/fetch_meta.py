#!/usr/bin/env python3
"""Pull fresh Plant Press numbers from the Meta Marketing API and write data.json.

The access token comes ONLY from the META_ACCESS_TOKEN environment variable
(a GitHub Actions secret). It is never written to disk or printed.
"""
import calendar, json, os, sys, urllib.parse, urllib.request, urllib.error
from datetime import datetime, date, timezone
from zoneinfo import ZoneInfo

API = os.environ.get("META_API_VERSION", "v24.0")
TOKEN = os.environ.get("META_ACCESS_TOKEN", "").strip()
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

# Meta can report the same step under several action types; take the first one present.
STEPS = {
    "link_click": ["link_click"],
    "lpv": ["landing_page_view", "omni_landing_page_view"],
    "lead": ["lead", "offsite_conversion.fb_pixel_lead", "onsite_web_lead"],
    "view_content": ["omni_view_content", "offsite_conversion.fb_pixel_view_content", "view_content"],
    "add_to_cart": ["omni_add_to_cart", "offsite_conversion.fb_pixel_add_to_cart", "add_to_cart"],
    "checkout": ["omni_initiated_checkout", "offsite_conversion.fb_pixel_initiate_checkout", "initiate_checkout"],
    "purchase": ["omni_purchase", "offsite_conversion.fb_pixel_purchase", "purchase"],
}


class MetaError(Exception):
    pass


def get(path, params, soft=False):
    params = dict(params)
    url = f"https://graph.facebook.com/{API}/{path}?" + urllib.parse.urlencode(params)
    rows = []
    while url:
        req = urllib.request.Request(url, headers={"Authorization": f"Bearer {TOKEN}"})
        try:
            with urllib.request.urlopen(req, timeout=60) as r:
                body = json.load(r)
        except urllib.error.HTTPError as e:
            msg = e.read().decode("utf-8", "replace")
            try:
                msg = json.loads(msg)["error"]["message"]
            except Exception:
                pass
            if soft:
                raise MetaError(f"{e.code} {msg}")
            sys.exit(f"Meta API error on {path}: {e.code} {msg}")
        rows += body.get("data", [])
        url = body.get("paging", {}).get("next")
    return rows


def pick(items, names):
    found = {i["action_type"]: float(i["value"]) for i in (items or [])}
    for n in names:
        if n in found:
            return found[n]
    return 0.0


def summarize(row):
    out = {"spend": round(float(row.get("spend", 0)), 2)}
    for k, names in STEPS.items():
        out[k] = int(round(pick(row.get("actions"), names)))
    out["purchase_value"] = round(pick(row.get("action_values"), STEPS["purchase"]), 2)
    return out


def insights(obj, since, until, **extra):
    return get(f"{obj}/insights", {
        "fields": "spend,actions,action_values",
        "time_range": json.dumps({"since": since, "until": until}),
        "use_unified_attribution_setting": "true",
        **extra,
    })


PIXEL_EVENTS = {"Lead": "signups", "AddToCart": "add_to_cart", "InitiateCheckout": "checkout",
                "AddPaymentInfo": "payment_info", "Purchase": "purchase"}


def store_activity(cfg, tz, today):
    """Every event the pixel recorded since the campaign started, whatever brought the shopper.
    Summed from hourly buckets so the days follow the account time zone."""
    px = cfg.get("pixel")
    if not px:
        return None
    since = date.fromisoformat(px["since"])
    totals = {v: 0 for v in PIXEL_EVENTS.values()}
    days = {}
    d = since
    while d <= today:  # one day per call keeps each request small
        start = datetime(d.year, d.month, d.day, tzinfo=tz)
        end = min(datetime.fromordinal(d.toordinal() + 1).replace(tzinfo=tz), datetime.now(tz))
        rows = get(f"{px['id']}/stats", {
            "aggregation": "event",
            "start_time": str(int(start.timestamp())),
            "end_time": str(int(end.timestamp())),
        }, soft=True)
        day = {v: 0 for v in PIXEL_EVENTS.values()}
        for bucket in rows:
            for item in bucket.get("data", []):
                key = PIXEL_EVENTS.get(item.get("value"))
                if key:
                    day[key] += int(item.get("count", 0))
        for k, v in day.items():
            totals[k] += v
        days[d.isoformat()] = day
        d = date.fromordinal(d.toordinal() + 1)
    return {"since": px["since"], "until": today.isoformat(), "totals": totals,
            "days": [{"date": k, **v} for k, v in sorted(days.items())],
            "checked_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")}


def main():
    if not TOKEN:
        sys.exit("META_ACCESS_TOKEN is not set. Add it under Settings > Secrets and variables > Actions.")
    cfg = json.load(open(os.path.join(ROOT, "config.json")))
    tz = ZoneInfo(cfg["timezone"])
    today = datetime.now(tz).date()
    y, m = map(int, cfg["month"].split("-"))
    month_start = date(y, m, 1)
    month_end = date(y, m, calendar.monthrange(y, m)[1])
    until = min(today, month_end).isoformat()
    act = f"act_{cfg['ad_account_id']}"

    daily = get(f"{act}/insights", {
        "level": "account", "fields": "spend", "time_increment": "1",
        "time_range": json.dumps({"since": month_start.isoformat(), "until": until}),
    })
    by_day = {r["date_start"]: round(float(r.get("spend", 0)), 2) for r in daily}
    days = []
    d = month_start
    while d <= min(today, month_end):
        days.append({"date": d.isoformat(), "spend": by_day.get(d.isoformat(), 0.0)})
        d = date.fromordinal(d.toordinal() + 1)

    camp = get(f"{act}/insights", {
        "level": "campaign", "fields": "campaign_id,spend",
        "time_range": json.dumps({"since": month_start.isoformat(), "until": until}),
    })
    bfcm = sum(float(r["spend"]) for r in camp if r["campaign_id"] in cfg["bfcm_campaign_ids"])

    phases = {}
    for key, p in cfg["phases"].items():
        if date.fromisoformat(p["since"]) > today:
            phases[key] = {"started": False, **summarize({})}
            continue
        pu = min(date.fromisoformat(p["until"]), today).isoformat()
        rows = insights(p["campaign_id"], p["since"], pu)
        ph = summarize(rows[0] if rows else {})
        ph["started"] = True
        if key == "p3":
            per = {r["date_start"]: summarize(r) for r in insights(p["campaign_id"], p["since"], pu, time_increment="1")}
            ph["days"] = [{"date": k, **v} for k, v in sorted(per.items())]
        phases[key] = ph

    adsets = [{
        "id": r["id"], "name": r["name"],
        "status": r.get("effective_status") or r.get("status"),
        "daily_budget": round(int(r.get("daily_budget") or 0) / 100, 2),
    } for r in get(f"{cfg['phases']['p3']['campaign_id']}/adsets",
                   {"fields": "id,name,status,effective_status,daily_budget", "limit": "50"})]

    old = {}
    try:
        old = json.load(open(os.path.join(ROOT, "data.json")))
    except Exception:
        pass
    try:
        store = store_activity(cfg, tz, today)
    except MetaError as e:
        print(f"Pixel stats not refreshed this time ({e}); keeping the last numbers.")
        store = old.get("store_activity")

    now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    data = {
        "updated_at": now,
        "source": "Meta Marketing API",
        "config": {k: cfg[k] for k in ("timezone", "month", "month_budget", "sale_daily_budget", "sale_start", "sale_end")},
        "daily": days,
        "bfcm_spend": round(bfcm, 2),
        "phases": phases,
        "adsets": adsets,
        "adsets_checked_at": now,
        "adset_notes": cfg.get("adset_notes", {}),
        "budget_change_note": cfg.get("budget_change_note", ""),
        "store_activity": store,
    }
    with open(os.path.join(ROOT, "data.json"), "w") as f:
        json.dump(data, f, indent=1)
    total = sum(x["spend"] for x in days)
    print(f"OK: month spend ${total:,.2f}, BFCM ${bfcm:,.2f}, through {until}")


if __name__ == "__main__":
    main()
