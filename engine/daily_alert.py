"""Daily shortage alert agent.

Observes the latest procurement plan (results.json), decides what needs attention *today*
(new stockouts in the next days, orders due, overdue orders, data age) and acts by
writing an alert and delivering it. No AI model and no Dify credits are used.

Usage:
  python engine/daily_alert.py RESULTS_JSON_PATH_OR_URL [--date YYYY-MM-DD] [--days 7] [--out DIR] [--site URL]

Outputs in --out: alert.md (GitHub issue body), alert.html (email), alert.txt (Telegram), alert.json.
Optional delivery (only when the environment variables are set):
  Email:    SMTP_USER, SMTP_PASSWORD, ALERT_EMAIL_TO [, SMTP_HOST=smtp.gmail.com, SMTP_PORT=465]
  Telegram: TELEGRAM_BOT_TOKEN, TELEGRAM_CHAT_ID
"""
from __future__ import annotations

import argparse
import datetime as dt
import html
import json
import os
import smtplib
import sys
import urllib.parse
import urllib.request
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText

CRIT_RANK = {"Critical": 0, "High": 1, "Medium": 2, "Low": 3}
IST = dt.timezone(dt.timedelta(hours=5, minutes=30))


def load_results(src: str) -> dict:
    if src.startswith("http"):
        with urllib.request.urlopen(src, timeout=60) as r:
            return json.load(r)
    with open(src) as f:
        return json.load(f)


def inr(v: float) -> str:
    v = float(v or 0)
    if v >= 1e7:
        return f"₹{v / 1e7:.2f} Cr"
    if v >= 1e5:
        return f"₹{v / 1e5:.2f} L"
    return f"₹{v:,.0f}"


def d(s):
    return dt.date.fromisoformat(s) if s else None


def build_alert(R: dict, today: dt.date, days: int = 7) -> dict:
    """Pure decision logic: what needs attention on `today`."""
    plan = R["plan"]
    plan_date = d(R["kpis"]["plan_date"])
    horizon = today + dt.timedelta(days=days)
    names = {r["Item_ID"]: r["Item_Name"] for r in plan}
    depot_names = {r["Depot_ID"]: r["Depot_Name"] for r in plan}
    crit = {(r["Item_ID"], r["Depot_ID"]): r["Criticality"] for r in plan}

    def line(r, date_field):
        return {"item": r["Item_ID"], "name": r["Item_Name"], "depot": r["Depot_ID"], "depot_name": r["Depot_Name"],
                "criticality": r["Criticality"], "date": r[date_field], "stock": r["Current_Stock"],
                "order_qty": r["recommended_order_qty"], "order_value": r["recommended_order_value_inr"]}

    # projected stockouts (if nothing has been received since the plan date)
    upcoming = [line(r, "projected_stockout_date") for r in plan
                if r["projected_stockout_date"] and today <= d(r["projected_stockout_date"]) <= horizon]
    upcoming.sort(key=lambda x: (CRIT_RANK.get(x["criticality"], 9), x["date"]))
    out_by_today = [r for r in plan if r["projected_stockout_date"] and d(r["projected_stockout_date"]) < today]
    out_crit = sorted([line(r, "projected_stockout_date") for r in out_by_today if r["Criticality"] == "Critical"],
                      key=lambda x: (x["date"], x["item"]))

    # planned purchase orders
    due, overdue = [], []
    for s in R["series"]:
        for o in s["orders"]:
            od = d(o["order_date"])
            row = {"item": s["item"], "name": names.get(s["item"], ""), "depot": s["depot"],
                   "depot_name": depot_names.get(s["depot"], ""), "criticality": crit.get((s["item"], s["depot"]), ""),
                   "order_date": o["order_date"], "arrival_date": o["arrival_date"], "qty": o["qty"], "value": o["value_inr"]}
            if today <= od <= horizon:
                due.append(row)
            elif od < today:
                overdue.append(row)
    due.sort(key=lambda x: (x["order_date"], CRIT_RANK.get(x["criticality"], 9)))
    overdue.sort(key=lambda x: (CRIT_RANK.get(x["criticality"], 9), x["order_date"]))

    level = "red" if any(u["criticality"] == "Critical" for u in upcoming) or out_crit else \
        ("amber" if upcoming or due else "green")
    return {
        "date": today.isoformat(), "days": days, "plan_date": plan_date.isoformat(),
        "data_age_days": (today - plan_date).days, "level": level,
        "upcoming_stockouts": upcoming,
        "out_of_stock_by_today": {"count": len(out_by_today), "critical": out_crit},
        "orders_due": {"count": len(due), "value": round(sum(x["value"] for x in due), 2), "rows": due},
        "orders_overdue": {"count": len(overdue), "value": round(sum(x["value"] for x in overdue), 2),
                           "critical_count": sum(1 for x in overdue if x["criticality"] == "Critical"),
                           "rows": overdue},
    }


ICON = {"red": "🔴", "amber": "🟠", "green": "🟢"}


def headline(a: dict) -> str:
    n_up, n_crit = len(a["upcoming_stockouts"]), sum(u["criticality"] == "Critical" for u in a["upcoming_stockouts"])
    return (f"{ICON[a['level']]} Depot shortage alert {a['date']}: {n_up} stockout(s) in next {a['days']} days"
            f"{f' ({n_crit} critical)' if n_crit else ''}, {a['orders_due']['count']} order(s) due")


def to_markdown(a: dict, site: str = "") -> str:
    L = [f"## {headline(a)}", ""]
    if a["data_age_days"] > 0:
        L.append(f"> Based on the plan dated **{a['plan_date']}** (data is {a['data_age_days']} days old). "
                 "Projections assume nothing has been received since then. Upload newer data to refresh.")
        L.append("")
    L.append(f"### 1. New stockouts expected in the next {a['days']} days: {len(a['upcoming_stockouts'])}")
    if a["upcoming_stockouts"]:
        L += ["| Item | Depot | Criticality | Runs out | Recommended order |", "|---|---|---|---|---|"]
        for u in a["upcoming_stockouts"]:
            L.append(f"| {u['item']} {u['name']} | {u['depot']} {u['depot_name']} | "
                     f"{'**Critical**' if u['criticality'] == 'Critical' else u['criticality']} | {u['date']} | "
                     f"{u['order_qty']} units ({inr(u['order_value'])}) |")
    else:
        L.append("None.")
    L += ["", f"### 2. Purchase orders due {a['date']} to {(d(a['date']) + dt.timedelta(days=a['days'])).isoformat()}: "
              f"{a['orders_due']['count']} ({inr(a['orders_due']['value'])})"]
    if a["orders_due"]["rows"]:
        L += ["| Order by | Item | Depot | Criticality | Qty | Value | Arrives |", "|---|---|---|---|---|---|---|"]
        for o in a["orders_due"]["rows"][:25]:
            L.append(f"| {o['order_date']} | {o['item']} {o['name']} | {o['depot']} | {o['criticality']} | "
                     f"{o['qty']} | {inr(o['value'])} | {o['arrival_date']} |")
        if a["orders_due"]["count"] > 25:
            L.append(f"| … | {a['orders_due']['count'] - 25} more | | | | | |")
    else:
        L.append("None.")
    ob = a["out_of_stock_by_today"]
    L += ["", f"### 3. Lines out of stock by today if nothing was received: {ob['count']} "
              f"({len(ob['critical'])} critical)"]
    if ob["critical"]:
        L.append("Critical: " + ", ".join(f"{c['item']} @ {c['depot']}" for c in ob["critical"][:20])
                 + (f" … +{len(ob['critical']) - 20}" if len(ob["critical"]) > 20 else ""))
    ov = a["orders_overdue"]
    L += ["", f"### 4. Planned orders past their order-by date: {ov['count']} ({inr(ov['value'])}, "
              f"{ov['critical_count']} critical)",
          "Confirm these purchase orders were actually raised."]
    if site:
        L += ["", f"[Open dashboard]({site}) · [Ask the assistant](https://udify.app/chat/MzsSVaVzmViut1jN)"]
    L += ["", "_Generated automatically by the daily shortage alert agent (no AI credits used)._"]
    return "\n".join(L)


def to_text(a: dict, site: str = "") -> str:
    L = [headline(a)]
    if a["data_age_days"] > 0:
        L.append(f"(plan dated {a['plan_date']}, {a['data_age_days']} days old)")
    for u in a["upcoming_stockouts"][:10]:
        L.append(f"• {u['item']} {u['name']} @ {u['depot']} runs out {u['date']} [{u['criticality']}]")
    if len(a["upcoming_stockouts"]) > 10:
        L.append(f"• … +{len(a['upcoming_stockouts']) - 10} more")
    L.append(f"Orders due: {a['orders_due']['count']} ({inr(a['orders_due']['value'])})")
    L.append(f"Out of stock by today: {a['out_of_stock_by_today']['count']} "
             f"({len(a['out_of_stock_by_today']['critical'])} critical)")
    L.append(f"Overdue planned orders: {a['orders_overdue']['count']} ({inr(a['orders_overdue']['value'])})")
    if site:
        L.append(site)
    return "\n".join(L)


def to_html(a: dict, site: str = "") -> str:
    rows = "".join(
        f"<tr><td>{html.escape(u['item'])} {html.escape(u['name'])}</td><td>{html.escape(u['depot'])}</td>"
        f"<td>{'<b>Critical</b>' if u['criticality'] == 'Critical' else html.escape(u['criticality'])}</td>"
        f"<td>{u['date']}</td><td>{u['order_qty']} ({inr(u['order_value'])})</td></tr>" for u in a["upcoming_stockouts"])
    age = (f"<p style='color:#666'>Plan dated {a['plan_date']} ({a['data_age_days']} days old); projections assume "
           f"nothing received since.</p>" if a["data_age_days"] > 0 else "")
    return f"""<div style="font-family:Segoe UI,Arial,sans-serif;font-size:14px">
<h2 style="font-size:18px">{html.escape(headline(a))}</h2>{age}
<h3>New stockouts in the next {a['days']} days: {len(a['upcoming_stockouts'])}</h3>
<table border="1" cellpadding="5" style="border-collapse:collapse">
<tr><th>Item</th><th>Depot</th><th>Criticality</th><th>Runs out</th><th>Recommended order</th></tr>{rows or '<tr><td colspan=5>None</td></tr>'}</table>
<p><b>Orders due this week:</b> {a['orders_due']['count']} ({inr(a['orders_due']['value'])})<br>
<b>Out of stock by today:</b> {a['out_of_stock_by_today']['count']} ({len(a['out_of_stock_by_today']['critical'])} critical)<br>
<b>Overdue planned orders:</b> {a['orders_overdue']['count']} ({inr(a['orders_overdue']['value'])})</p>
{f'<p><a href="{site}">Open dashboard</a></p>' if site else ''}</div>"""


def send_email(a: dict, site: str) -> str:
    user, pw, to = os.environ.get("SMTP_USER"), os.environ.get("SMTP_PASSWORD"), os.environ.get("ALERT_EMAIL_TO")
    if not (user and pw and to):
        return "email: skipped (SMTP_USER / SMTP_PASSWORD / ALERT_EMAIL_TO not set)"
    msg = MIMEMultipart("alternative")
    msg["Subject"], msg["From"], msg["To"] = headline(a), user, to
    msg.attach(MIMEText(to_text(a, site), "plain", "utf-8"))
    msg.attach(MIMEText(to_html(a, site), "html", "utf-8"))
    host, port = os.environ.get("SMTP_HOST", "smtp.gmail.com"), int(os.environ.get("SMTP_PORT", "465"))
    with smtplib.SMTP_SSL(host, port, timeout=30) as s:
        s.login(user, pw)
        s.sendmail(user, [x.strip() for x in to.split(",")], msg.as_string())
    return f"email: sent to {to}"


def send_telegram(a: dict, site: str) -> str:
    tok, chat = os.environ.get("TELEGRAM_BOT_TOKEN"), os.environ.get("TELEGRAM_CHAT_ID")
    if not (tok and chat):
        return "telegram: skipped (TELEGRAM_BOT_TOKEN / TELEGRAM_CHAT_ID not set)"
    data = urllib.parse.urlencode({"chat_id": chat, "text": to_text(a, site)[:4000],
                                   "disable_web_page_preview": "true"}).encode()
    with urllib.request.urlopen(f"https://api.telegram.org/bot{tok}/sendMessage", data=data, timeout=30) as r:
        ok = json.load(r).get("ok")
    return f"telegram: {'sent' if ok else 'failed'}"


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("results")
    ap.add_argument("--date", default=dt.datetime.now(IST).date().isoformat())
    ap.add_argument("--days", type=int, default=7)
    ap.add_argument("--out", default="alert_out")
    ap.add_argument("--site", default="")
    ap.add_argument("--deliver", action="store_true", help="send email/Telegram if configured")
    args = ap.parse_args()

    a = build_alert(load_results(args.results), dt.date.fromisoformat(args.date), args.days)
    os.makedirs(args.out, exist_ok=True)
    with open(os.path.join(args.out, "alert.json"), "w") as f:
        json.dump(a, f, ensure_ascii=False, indent=1)
    for name, content in [("alert.md", to_markdown(a, args.site)), ("alert.txt", to_text(a, args.site)),
                          ("alert.html", to_html(a, args.site)), ("title.txt", headline(a))]:
        with open(os.path.join(args.out, name), "w", encoding="utf-8") as f:
            f.write(content)
    print(headline(a))
    if args.deliver:
        for fn in (send_email, send_telegram):
            try:
                print(fn(a, args.site))
            except Exception as e:  # delivery problems must not fail the whole job
                print(f"{fn.__name__}: FAILED {e}", file=sys.stderr)


if __name__ == "__main__":
    main()
