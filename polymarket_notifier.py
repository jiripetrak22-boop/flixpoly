#!/usr/bin/env python3
"""
Polymarket → Telegram: notifikace o nové aktivitě profilu (obchody, redeem, …).

Používá veřejné Data API v2 (bez klíče): GET https://data-api.polymarket.com/v2/activity

  python polymarket_notifier.py 0x44b0...0822            # jeden průchod (pro cron / GitHub)
  python polymarket_notifier.py 0xAAA 0xBBB --loop 30    # běží pořád, kontrola každých 30 s
  python polymarket_notifier.py 0x44b0... --dry-run      # nic neposílá, jen vypíše

Adresy lze dát i do env POLYMARKET_WALLETS (oddělené čárkou), volitelně s vlastním
jménem: POLYMARKET_WALLETS="0xAAA…=Petr,0xBBB…=Karel"
Env: TELEGRAM_BOT_TOKEN, TELEGRAM_CHAT_ID.
"""
from __future__ import annotations

import argparse
import datetime as dt
import html
import json
import os
import sys
import time
from pathlib import Path
from zoneinfo import ZoneInfo

import requests

API = os.environ.get("POLYMARKET_API", "https://data-api.polymarket.com")
TZ = ZoneInfo(os.environ.get("NOTIFY_TZ", "Europe/Prague"))
KEEP_KEYS = 1000  # kolik posledních záznamů si pamatovat


def row_key(r: dict) -> str:
    # jedna transakce může mít víc řádků (víc fillů / outcomů)
    return "|".join(str(r.get(k, "")) for k in ("transaction_hash", "token_id", "type", "side", "size"))


def fetch_activity(wallet: str, limit: int = 100) -> list[dict]:
    for attempt in range(3):
        r = requests.get(
            f"{API}/v2/activity",
            params={"user": wallet, "limit": limit, "sort_direction": "DESC"},
            headers={"User-Agent": "polymarket-telegram-notifier/1.0"},
            timeout=30,
        )
        if r.status_code == 429:
            time.sleep(10 * (attempt + 1))
            continue
        r.raise_for_status()
        return r.json().get("data") or []
    raise RuntimeError("Polymarket API: 429 i po opakování")


def fmt_num(x, digits=2) -> str:
    try:
        return f"{float(x):,.{digits}f}".replace(",", " ")
    except (TypeError, ValueError):
        return str(x)


def format_row(r: dict, label: str) -> str:
    e = html.escape
    typ = r.get("type", "")
    side = r.get("side", "")
    when = dt.datetime.fromtimestamp(int(r.get("timestamp", 0)), TZ).strftime("%d.%m. %H:%M:%S")
    if typ == "TRADE":
        icon = "🟢 KOUPIL" if side == "BUY" else "🔴 PRODAL"
        head = (
            f"{icon} {fmt_num(r.get('size'), 1)} × <b>{e(r.get('outcome', ''))}</b> "
            f"@ {fmt_num(float(r.get('price') or 0) * 100, 1)} ¢ (${fmt_num(r.get('usdc_size'))})"
        )
    elif typ == "REDEEM":
        head = f"💰 REDEEM ${fmt_num(r.get('usdc_size'))}"
    else:
        head = f"🔹 {e(typ)} ${fmt_num(r.get('usdc_size'))}"

    lines = [f"👤 <b>{e(label)}</b> · {when}", head]
    title = r.get("title") or r.get("slug") or ""
    if title:
        ev, slug = r.get("event_slug"), r.get("slug")
        if ev and slug:
            url = f"https://polymarket.com/event/{ev}/{slug}"
        elif ev or slug:
            url = f"https://polymarket.com/event/{ev or slug}"
        else:
            url = ""
        lines.append(f'<a href="{e(url, quote=True)}">{e(title)}</a>' if url else e(title))
    if r.get("transaction_hash"):
        lines.append(f'<a href="https://polygonscan.com/tx/{e(r["transaction_hash"], quote=True)}">tx</a>')
    return "\n".join(lines)


def send_telegram(text: str, dry_run: bool) -> None:
    if dry_run:
        print("---- [DRY RUN] ----\n" + text + "\n")
        return
    token, chat = os.environ.get("TELEGRAM_BOT_TOKEN"), os.environ.get("TELEGRAM_CHAT_ID")
    if not token or not chat:
        sys.exit("Chybí TELEGRAM_BOT_TOKEN / TELEGRAM_CHAT_ID")
    for _ in range(3):
        r = requests.post(
            f"https://api.telegram.org/bot{token}/sendMessage",
            data={"chat_id": chat, "text": text, "parse_mode": "HTML", "disable_web_page_preview": "true"},
            timeout=20,
        )
        if r.status_code == 429:
            time.sleep(r.json().get("parameters", {}).get("retry_after", 5) + 1)
            continue
        if not r.ok:
            print(f"Telegram chyba {r.status_code}: {r.text}", file=sys.stderr)
        return


def check_wallet(entry: str, state: dict, args) -> int:
    # položka může být "0xadresa" nebo "0xadresa=Vlastní jméno"
    wallet, _, custom_name = entry.partition("=")
    wallet = wallet.strip().lower()
    custom_name = custom_name.strip()
    st = state.setdefault(wallet, {})
    rows = fetch_activity(wallet, args.limit)
    seen = set(st.get("seen", []))
    first_run = "seen" not in st
    new = [r for r in rows if row_key(r) not in seen]
    if args.types:
        allowed = {t.strip().upper() for t in args.types.split(",")}
        new = [r for r in new if r.get("type") in allowed]
    if args.min_usd:
        new = [r for r in new if float(r.get("usdc_size") or 0) >= args.min_usd]

    label = custom_name or st.get("label") or (rows[0].get("pseudonym") if rows else None) or wallet[:10]
    st["label"] = label

    if first_run and not args.notify_first:
        print(f"[{label}] první běh: uloženo {len(rows)} záznamů, nic neposílám")
    else:
        to_send = sorted(new, key=lambda r: r.get("timestamp", 0))  # od nejstaršího
        if len(to_send) > args.max_messages:
            skipped = len(to_send) - args.max_messages
            to_send = to_send[-args.max_messages:]
            send_telegram(f"👤 <b>{html.escape(label)}</b>: {skipped} starších aktivit přeskočeno", args.dry_run)
        for r in to_send:
            send_telegram(format_row(r, label), args.dry_run)
        print(f"[{label}] {len(rows)} záznamů, nových: {len(to_send)}")

    keys = [row_key(r) for r in rows] + [k for k in st.get("seen", []) if k not in {row_key(r) for r in rows}]
    st["seen"] = keys[:KEEP_KEYS]
    return len(new)


def main() -> None:
    ap = argparse.ArgumentParser(description="Polymarket aktivita → Telegram")
    ap.add_argument("wallets", nargs="*", help="adresy peněženek (proxy wallet z URL profilu)")
    ap.add_argument("--state", default="polymarket_state.json")
    ap.add_argument("--loop", type=int, metavar="SEKUNDY", help="běžet pořád, kontrola každých N sekund")
    ap.add_argument("--limit", type=int, default=100, help="kolik posledních aktivit stahovat (max 1000)")
    ap.add_argument("--types", help="jen tyto typy, např. TRADE,REDEEM")
    ap.add_argument("--min-usd", type=float, default=0, help="ignorovat aktivity menší než X USD")
    ap.add_argument("--max-messages", type=int, default=15, help="max zpráv na jeden průchod")
    ap.add_argument("--notify-first", action="store_true", help="poslat i aktivitu z prvního běhu")
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()

    wallets = args.wallets or [w.strip() for w in os.environ.get("POLYMARKET_WALLETS", "").split(",") if w.strip()]
    if not wallets:
        sys.exit("Zadej aspoň jednu adresu peněženky (argument nebo POLYMARKET_WALLETS).")

    state_path = Path(args.state)
    state = json.loads(state_path.read_text()) if state_path.exists() else {}

    while True:
        for w in wallets:
            try:
                check_wallet(w, state, args)
            except Exception as ex:  # noqa: BLE001
                print(f"[{w}] chyba: {ex}", file=sys.stderr)
        state_path.write_text(json.dumps(state, indent=1))
        args.notify_first = False
        if not args.loop:
            break
        time.sleep(args.loop)


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        print("\nUkončeno.")
