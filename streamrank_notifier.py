#!/usr/bin/env python3
"""
StreamRank → Telegram: denní Top 10 (výchozí Netflix US filmy).

Používá veřejné API https://streamrank.io/v1/charts (bez klíče: Netflix US,
10 req/min a 200 req/měsíc na IP). Proto skript šetří dotazy:

  python streamrank_notifier.py           # zeptá se jen pokud dnešní žebříček ještě nemá
  python streamrank_notifier.py --force   # zeptá se vždy (večerní kontrola finální verze)

Pošle zprávu jen když se pořadí oproti poslední poslané verzi změnilo.

Env: TELEGRAM_BOT_TOKEN, TELEGRAM_CHAT_ID, volitelně STREAMRANK_API_KEY.
"""
from __future__ import annotations

import argparse
import datetime as dt
import html
import json
import os
import sys
from pathlib import Path

import requests

BASE = os.environ.get("STREAMRANK_BASE", "https://streamrank.io/v1")
SITE = os.environ.get("STREAMRANK_SITE", "https://streamrank.io")


class QuotaError(Exception):
    pass


def fetch_chart_html(provider: str, country: str, ctype: str) -> dict:
    """Záloha bez limitu: přečte žebříček přímo z webové stránky."""
    import re
    from bs4 import BeautifulSoup

    url = f"{SITE}/{provider}/{country.lower()}/{ctype}s"
    r = requests.get(url, headers={"User-Agent": "Mozilla/5.0", "Accept-Language": "en"}, timeout=30)
    r.raise_for_status()
    soup = BeautifulSoup(r.text, "html.parser")
    rankings, seen = [], set()
    for a in soup.select('a[href*="/title/"]'):
        slug = a["href"].rstrip("/").split("/title/")[-1]
        if slug in seen:
            continue
        seen.add(slug)
        img = a.find("img")
        name = re.sub(r"\s+", " ", a.get_text(" ")).strip() or (img.get("alt", "") if img else "") or slug
        rankings.append({"rank": len(rankings) + 1, "title": {"id": slug, "slug": slug, "name": name}})
        if len(rankings) == 10:
            break
    m = re.search(r"Updated ([A-Z][a-z]{2} \d{1,2}, \d{1,2}:\d{2} [AP]M UTC)", soup.get_text(" "))
    return {"date": None, "updated_at": m.group(1) if m else None, "rankings": rankings, "source": "html"}


def fetch_chart(provider: str, country: str, ctype: str) -> dict:
    headers = {"Accept": "application/json", "User-Agent": "streamrank-telegram-notifier/1.0"}
    if key := os.environ.get("STREAMRANK_API_KEY"):
        headers["Authorization"] = f"Bearer {key}"
    r = requests.get(
        f"{BASE}/charts",
        params={"provider": provider, "country": country.upper(), "type": ctype},
        headers=headers,
        timeout=30,
    )
    if r.status_code == 429:
        raise QuotaError(r.text[:200])
    r.raise_for_status()
    data = r.json().get("data", {})
    if "rankings" not in data and data.get("charts"):  # odpověď bez type
        data = next(c for c in data["charts"] if c.get("type") == ctype)
    return data


def format_message(d: dict, provider: str, country: str, ctype: str) -> str:
    e = html.escape
    label = {"movie": "filmy", "tv": "seriály"}.get(ctype, ctype)
    lines = [f"🎬 <b>{e(provider.capitalize())} Top 10 – {label} ({country.upper()})</b>", f"📅 {e(d.get('date', '?'))}", ""]
    for r in d.get("rankings", []):
        t = r.get("title", {})
        name = e(t.get("name", "?"))
        slug = t.get("slug")
        name = f'<a href="{SITE}/title/{e(slug, quote=True)}">{name}</a>' if slug else name
        if r.get("is_new") or r.get("previous_rank") is None:
            move = "🆕"
        elif (ch := r.get("rank_change") or 0) > 0:
            move = f"🔺{ch}"
        elif ch < 0:
            move = f"🔻{-ch}"
        else:
            move = "▪️"
        days = r.get("days_in_top_10")
        tail = f" · {days} d" if days else ""
        lines.append(f"{r.get('rank')}. {name} {move}{tail}")
    lines += ["", f'Zdroj: <a href="{SITE}/{provider}/{country.lower()}/{ctype}s">StreamRank</a>']
    return "\n".join(lines)


def send_telegram(text: str, dry_run: bool) -> None:
    if dry_run:
        print(text)
        return
    token, chat = os.environ.get("TELEGRAM_BOT_TOKEN"), os.environ.get("TELEGRAM_CHAT_ID")
    if not token or not chat:
        sys.exit("Chybí TELEGRAM_BOT_TOKEN / TELEGRAM_CHAT_ID")
    r = requests.post(
        f"https://api.telegram.org/bot{token}/sendMessage",
        data={"chat_id": chat, "text": text, "parse_mode": "HTML", "disable_web_page_preview": "true"},
        timeout=20,
    )
    if not r.ok:
        sys.exit(f"Telegram chyba {r.status_code}: {r.text}")


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--provider", default="netflix")
    ap.add_argument("--country", default="US")
    ap.add_argument("--type", default="movie", choices=["movie", "tv"])
    ap.add_argument("--state", default="streamrank_state.json")
    ap.add_argument("--force", action="store_true", help="dotázat se i když dnešní žebříček už mám")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--source", default="api", choices=["api", "html"], help="api (výchozí, při limitu přepne na web) nebo html")
    ap.add_argument("--window", help="jen v tomto čase, např. 11:30-12:45")
    ap.add_argument("--days", help="jen v tyto dny, např. thu,fri,sat,sun")
    ap.add_argument("--tz", default="Europe/Prague", help="časové pásmo pro --window/--days")
    a = ap.parse_args()

    if a.window or a.days:
        from zoneinfo import ZoneInfo
        now = dt.datetime.now(ZoneInfo(a.tz))
        if a.days:
            names = ["mon", "tue", "wed", "thu", "fri", "sat", "sun"]
            if names[now.weekday()] not in a.days.lower().replace(" ", "").split(","):
                print(f"Dnes ({names[now.weekday()]}) se neptám.")
                return
        if a.window:
            start, end = (dt.time.fromisoformat(x.strip()) for x in a.window.split("-"))
            if not (start <= now.time().replace(second=0, microsecond=0) <= end):
                print(f"Mimo okno {a.window} ({now:%H:%M} {a.tz}), neptám se.")
                return

    state_path = Path(a.state)
    state = json.loads(state_path.read_text()) if state_path.exists() else {}
    key = f"{a.provider}:{a.country}:{a.type}"
    prev = state.get(key, {})
    today = dt.datetime.now(dt.timezone.utc).date().isoformat()

    if prev.get("date") == today and not a.force:
        print(f"Dnešní žebříček ({today}) už mám, nedotazuji se.")
        return

    source = a.source
    if source == "api" and state.get("quota_month") == today[:7]:
        source = "html"  # limit API je tento měsíc vyčerpaný
    if source == "api":
        try:
            d = fetch_chart(a.provider, a.country, a.type)
        except QuotaError as ex:
            print(f"API limit vyčerpán ({ex}), přepínám na web")
            state["quota_month"] = today[:7]
            source = "html"
    if source == "html":
        d = fetch_chart_html(a.provider, a.country, a.type)

    # signatura podle slugu/jména, ať se API a web dají porovnat
    def ident(r):
        t = r.get("title", {})
        return t.get("slug") or t.get("name")

    sig = [ident(r) for r in d.get("rankings", [])]
    if d.get("source") == "html":  # posuny dopočítáme z minulého žebříčku
        old = prev.get("sig") or []
        for r in d["rankings"]:
            p = old.index(ident(r)) + 1 if ident(r) in old else None
            r.update(previous_rank=p, rank_change=(p - r["rank"]) if p else None, is_new=p is None)
    if d.get("date") is None:  # web neříká datum: nový obsah = dnešek
        d["date"] = today if sig != prev.get("sig") else prev.get("date")
    print(f"[{source}] žebříček {d.get('date')} (uložen {d.get('updated_at')}), {len(sig)} titulů")

    if sig and (sig != prev.get("sig") or d.get("date") != prev.get("date")):
        msg = format_message(d, a.provider, a.country, a.type)
        if prev.get("date") == d.get("date"):
            msg = msg.replace("📅", "🔄 aktualizace · 📅", 1)
        send_telegram(msg, a.dry_run)
        print("Odesláno.")
    else:
        print("Beze změny, nic neposílám.")

    state[key] = {"date": d.get("date"), "sig": sig, "updated_at": d.get("updated_at")}
    state_path.write_text(json.dumps(state, ensure_ascii=False, indent=1))


if __name__ == "__main__":
    main()
