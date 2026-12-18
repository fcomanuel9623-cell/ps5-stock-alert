#!/usr/bin/env python3
"""PS5 stock monitor. Only alerts when a disc-edition product is explicitly in stock and <= max price."""
import json, os, re, sys, time
from pathlib import Path
from datetime import datetime, timezone
from urllib.parse import urlparse
import requests
from bs4 import BeautifulSoup

ROOT = Path(__file__).resolve().parents[1]
CONFIG = json.loads((ROOT / "config.json").read_text(encoding="utf-8"))
STATE_PATH = ROOT / "data" / "stock_state.json"
MAX_PRICE = float(CONFIG.get("max_price", 749))
TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
CHAT_ID = os.environ.get("TELEGRAM_CHAT_ID", "").strip()
HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/131.0 Safari/537.36",
    "Accept-Language": "es-ES,es;q=0.9,en;q=0.8",
}

def money(v):
    return f"{v:,.2f} €".replace(",", "X").replace(".", ",").replace("X", ".")

def price_value(raw):
    if raw is None: return None
    if isinstance(raw, (int, float)):
        n = float(raw)
        return round(n, 2) if 20 <= n <= 3000 else None
    s = str(raw).replace("\xa0", " ").strip()
    s = re.sub(r"[^0-9,.]", "", s)
    if not s: return None
    if "," in s and "." in s:
        s = s.replace(".", "").replace(",", ".")
    elif "," in s:
        s = s.replace(",", ".")
    elif "." in s:
        tail = s.rsplit(".", 1)[-1]
        if len(tail) == 3:
            s = s.replace(".", "")
    try:
        n = float(s)
        return round(n, 2) if 20 <= n <= 3000 else None
    except ValueError: return None

def walk_json(obj):
    if isinstance(obj, dict):
        yield obj
        for v in obj.values(): yield from walk_json(v)
    elif isinstance(obj, list):
        for v in obj: yield from walk_json(v)

def inspect_product(product):
    url = product["url"]
    try:
        r = requests.get(url, headers=HEADERS, timeout=22)
        r.raise_for_status()
    except Exception as e:
        print(f"ERROR {product['name']} {type(e).__name__}: {e}")
        return None
    soup = BeautifulSoup(r.text, "html.parser")
    prices, availability = [], []
    for tag in soup.find_all("script", type="application/ld+json"):
        try: data = json.loads(tag.string or tag.get_text() or "{}")
        except Exception: continue
        for node in walk_json(data):
            offers = node.get("offers")
            for offer in offers if isinstance(offers, list) else ([offers] if isinstance(offers, dict) else []):
                p = price_value(offer.get("price") or offer.get("lowPrice"))
                if p is not None: prices.append(p)
                av = str(offer.get("availability", "")).lower()
                if av: availability.append(av)
    for selector in ['meta[property="product:price:amount"]','meta[itemprop="price"]']:
        el = soup.select_one(selector)
        if el:
            p = price_value(el.get("content"))
            if p is not None: prices.append(p)
    # Product-specific page text, not the whole site's unrelated navigation.
    body = soup.get_text(" ", strip=True).lower()
    title = (soup.title.get_text(" ", strip=True) if soup.title else product["name"]).lower()
    # Strong negative signals always override vague positive words.
    negative = any(x in body for x in ["actualmente no disponible", "sin stock", "agotado", "no disponible", "temporalmente agotado", "out of stock"])
    positive_schema = any("instock" in a or "limitedavailability" in a for a in availability)
    negative_schema = any("outofstock" in a or "soldout" in a or "discontinued" in a for a in availability)
    positive_text = any(x in body for x in ["añadir al carrito", "añadir a la cesta", "comprar ahora", "disponible para envío", "en stock"])
    in_stock = (positive_schema or positive_text) and not negative and not negative_schema
    # Prefer JSON-LD/meta prices; do not guess from arbitrary page numbers.
    price = min(prices) if prices else None
    if price is None:
        for selector in product.get("price_selectors", []):
            el = soup.select_one(selector)
            if el:
                price = price_value(el.get("content") or el.get_text(" ", strip=True))
                if price is not None: break
    return {"name": product["name"], "store": product["store"], "url": url, "price": price, "in_stock": in_stock, "checked": datetime.now(timezone.utc).isoformat()}

def send(text):
    if not TOKEN or not CHAT_ID:
        raise RuntimeError("Falta TELEGRAM_BOT_TOKEN o TELEGRAM_CHAT_ID")
    resp = requests.post(f"https://api.telegram.org/bot{TOKEN}/sendMessage",
        json={"chat_id": CHAT_ID, "text": text, "disable_web_page_preview": True}, timeout=20)
    resp.raise_for_status()
    if not resp.json().get("ok"): raise RuntimeError("Telegram no confirmó el envío")

def main():
    if not TOKEN or not CHAT_ID:
        sys.exit("Faltan secretos de Telegram.")
    try: state = json.loads(STATE_PATH.read_text(encoding="utf-8"))
    except Exception: state = {}
    seen = state.setdefault("seen", {})
    if not state.get("startup_notified"):
        send("✅ PS5 Stock Alert España ya está activo.\nVigilaré PS5 nuevas con lector y packs hasta 749 €, con comprobaciones programadas cada 5 minutos.\nTe escribiré aquí cuando detecte disponibilidad.")
        state["startup_notified"] = True
    results, alerts = [], []
    for p in CONFIG["products"]:
        item = inspect_product(p)
        if not item:
            continue
        results.append(item)
        key = p["id"]
        qualifying = item["in_stock"] and item["price"] is not None and item["price"] <= MAX_PRICE
        print(f"{'STOCK' if item['in_stock'] else 'NO STOCK'} | {p['store']} | {p['name']} | {item['price']}")
        if qualifying:
            signature = f"{item['price']:.2f}"
            if seen.get(key) != signature:
                alerts.append(f"🎮 PS5 CON LECTOR DISPONIBLE\n{p['name']}\nTienda: {p['store']}\nPrecio: {money(item['price'])}\n{p['url']}")
                seen[key] = signature
        elif not item["in_stock"]:
            seen.pop(key, None)
        time.sleep(1.2)
    if alerts:
        send("\n\n".join(alerts))
    (ROOT / "data").mkdir(exist_ok=True)
    STATE_PATH.write_text(json.dumps({"seen": seen, "last_check": datetime.now(timezone.utc).isoformat(), "last_results": results}, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"Comprobados: {len(results)} | avisos enviados: {len(alerts)}")

if __name__ == "__main__":
    main()
