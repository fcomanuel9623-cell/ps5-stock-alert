#!/usr/bin/env python3
"""Parallel PS5 disc-edition stock monitor with independent Spanish stock aggregators."""
import json, os, re, sys
from pathlib import Path
from datetime import datetime, timezone
from concurrent.futures import ThreadPoolExecutor, as_completed
import requests
from bs4 import BeautifulSoup, Tag

ROOT = Path(__file__).resolve().parents[1]
CONFIG = json.loads((ROOT / "config.json").read_text(encoding="utf-8"))
STATE_PATH = ROOT / "data" / "stock_state.json"
MAX_PRICE = float(CONFIG.get("max_price", 749))
TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
CHAT_ID = os.environ.get("TELEGRAM_CHAT_ID", "").strip()
HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,*/*;q=0.8",
    "Accept-Language": "es-ES,es;q=0.9,en;q=0.8",
    "Cache-Control": "no-cache",
    "Pragma": "no-cache",
}
POSITIVE = ("en stock", "con stock", "disponible", "hay stock", "añadir al carrito", "añadir a la cesta", "comprar ahora", "disponible online", "disponible para envío")
NEGATIVE = ("agotada", "agotado", "sin stock", "no disponible", "out of stock", "sold out")

def money(v):
    return f"{v:,.2f} €".replace(",", "X").replace(".", ",").replace("X", ".")

def price_value(raw):
    if raw is None: return None
    if isinstance(raw, (int, float)):
        n = float(raw)
        return round(n, 2) if 20 <= n <= 3000 else None
    s = re.sub(r"[^0-9,.]", "", str(raw).replace("\xa0", " ").strip())
    if not s: return None
    if "," in s and "." in s: s = s.replace(".", "").replace(",", ".")
    elif "," in s: s = s.replace(",", ".")
    elif "." in s and len(s.rsplit(".", 1)[-1]) == 3: s = s.replace(".", "")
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

def fetch(url):
    """Try the retailer directly; on anti-bot 403, retry through a text-rendering reader."""
    try:
        r = requests.get(url, headers=HEADERS, timeout=(7, 14))
        r.raise_for_status()
        r.ps5_source = "direct"
        return r
    except requests.HTTPError as e:
        code = e.response.status_code if e.response is not None else "unknown"
        print(f"DIRECT HTTP ERROR | {code} | {url}")
        if code != 403:
            raise
        reader_url = "https://r.jina.ai/" + url
        try:
            r = requests.get(reader_url, headers={"User-Agent": "Mozilla/5.0", "X-Return-Format": "html"}, timeout=(10, 25))
            r.raise_for_status()
            r.ps5_source = "reader-fallback"
            print(f"FALLBACK READER OK | HTTP {r.status_code} | {url}")
            return r
        except Exception as fallback_error:
            print(f"FALLBACK ERROR | {type(fallback_error).__name__} | {fallback_error} | {url}")
            raise

def inspect_product(p):
    try:
        r = fetch(p["url"])
        soup = BeautifulSoup(r.text, "html.parser")
        from urllib.parse import urlparse, urljoin
        expected_path = urlparse(p["url"]).path.rstrip("/").lower()
        final_path = urlparse(getattr(r, "url", p["url"])).path.rstrip("/").lower()
        canonical = soup.find("link", rel=lambda v: v and "canonical" in str(v).lower())
        og_url = soup.find("meta", property="og:url")
        page_identity_paths = [final_path]
        for candidate in (canonical.get("href") if canonical else None,
                          og_url.get("content") if og_url else None):
            if candidate:
                page_identity_paths.append(urlparse(urljoin(p["url"], candidate)).path.rstrip("/").lower())
        identity_confirmed = expected_path in page_identity_paths
        matched_products = 0
        prices, availability = [], []

        # Highest-confidence source: offers inside the exact configured Product.
        for tag in soup.find_all("script", type="application/ld+json"):
            try:
                data = json.loads(tag.string or tag.get_text() or "{}")
            except Exception:
                continue
            for node in walk_json(data):
                node_type = node.get("@type", [])
                node_types = node_type if isinstance(node_type, list) else [node_type]
                if not any(str(t).lower() == "product" for t in node_types):
                    continue
                raw_url = node.get("url") or node.get("@id") or ""
                if isinstance(raw_url, dict):
                    raw_url = raw_url.get("@id", "")
                if not raw_url:
                    continue
                actual_path = urlparse(urljoin(p["url"], str(raw_url))).path.rstrip("/").lower()
                if actual_path != expected_path:
                    continue
                matched_products += 1
                offers = node.get("offers")
                offers = offers if isinstance(offers, list) else ([offers] if isinstance(offers, dict) else [])
                for offer in offers:
                    if not isinstance(offer, dict):
                        continue
                    value = price_value(offer.get("price") or offer.get("lowPrice"))
                    if value is not None:
                        prices.append(value)
                    av = str(offer.get("availability", "")).lower()
                    if av:
                        availability.append(av)

        # Many Spanish retailers omit Product JSON-LD. On the exact product URL,
        # use only the store's configured price selectors (never a page-wide regex).
        if not prices and identity_confirmed and getattr(r, "ps5_source", "direct") == "direct":
            for selector in p.get("price_selectors", []):
                for element in soup.select(selector):
                    raw = element.get("content") or element.get("value") or element.get_text(" ", strip=True)
                    value = price_value(raw)
                    if value is not None:
                        prices.append(value)
            # Generic semantic price metadata is still scoped to this exact page.
            if not prices:
                for selector in ("meta[itemprop='price']", "meta[property='product:price:amount']"):
                    element = soup.select_one(selector)
                    if element:
                        value = price_value(element.get("content"))
                        if value is not None:
                            prices.append(value)

        negative_structured = any(
            any(x in av for x in ("outofstock", "soldout", "discontinued"))
            for av in availability
        )
        positive_structured = any(
            any(x in av for x in ("instock", "limitedavailability"))
            for av in availability
        )
        if negative_structured:
            availability_status = "OUT_OF_STOCK"
        elif positive_structured and matched_products:
            availability_status = "IN_STOCK"
        else:
            # Fallback only on the exact retailer page: a clearly labelled,
            # enabled purchase button is positive evidence. Disabled purchase
            # buttons are negative evidence. Reader-rendered pages stay UNKNOWN.
            availability_status = "UNKNOWN"
            if identity_confirmed and getattr(r, "ps5_source", "direct") == "direct":
                purchase_words = ("añadir al carrito", "añadir a la cesta", "comprar ahora", "comprar")
                buttons = soup.find_all(["button", "a", "input"])
                enabled_purchase = []
                disabled_purchase = []
                for element in buttons:
                    label = " ".join([
                        element.get_text(" ", strip=True),
                        str(element.get("aria-label", "")),
                        str(element.get("value", ""))
                    ]).lower()
                    if any(word in label for word in purchase_words):
                        disabled = element.has_attr("disabled") or str(element.get("aria-disabled", "")).lower() == "true"
                        (disabled_purchase if disabled else enabled_purchase).append(label)
                if enabled_purchase:
                    availability_status = "IN_STOCK"
                elif disabled_purchase:
                    availability_status = "OUT_OF_STOCK"

        price = min(prices) if prices else None
        source_status = "direct" if getattr(r, "ps5_source", "direct") == "direct" else "reader-fallback"
        price_status = "READ" if price is not None else "NO_PRICE_DATA"
        print(
            f"PRODUCT DATA | {p['store']} | exact_product_matches={matched_products} "
            f"| price={price if price is not None else 'UNKNOWN'} "
            f"| availability={availability_status} | source={source_status}"
        )
        return {
            "name": p["name"], "store": p["store"], "url": p["url"],
            "price": price, "in_stock": availability_status == "IN_STOCK",
            "availability_status": availability_status,
            "price_status": price_status, "status": source_status
        }
    except Exception as e:
        print(f"PRODUCT ERROR | {p['store']} | {type(e).__name__}: {e} | {p['url']}")
        return {
            "name": p["name"], "store": p["store"], "url": p["url"],
            "price": None, "in_stock": False, "availability_status": "UNKNOWN",
            "price_status": "NO_PRICE_DATA", "status": f"error: {type(e).__name__}"
        }

def aggregator_rows(source):
    """Read only the PS5-with-disc section; never mix Digital or Pro inventory."""
    try:
        r = fetch(source["url"])
        soup = BeautifulSoup(r.text, "html.parser")
        heading = None
        for h in soup.find_all(["h1", "h2", "h3", "h4"]):
            if "ps5 con lector" in h.get_text(" ", strip=True).lower():
                heading = h
                break
        if heading is None:
            raise ValueError("No se encontró la sección PS5 con lector")
        candidates = []
        for tag in heading.next_elements:
            if isinstance(tag, Tag) and tag.name in ["h1", "h2", "h3", "h4"] and tag is not heading:
                break
            if not isinstance(tag, Tag) or tag.name not in ("tr", "li"):
                continue
            row = tag.get_text(" ", strip=True)
            low = row.lower()
            if not row: continue
            store = next((s for s in source.get("stores", []) if s.lower() in low), None)
            if not store: continue
            if any(x in low for x in NEGATIVE): continue
            if not any(x in low for x in POSITIVE): continue
            price_match = re.search(r"(?:\d{1,3}(?:\.\d{3})*|\d+)[,.]\d{2}\s*€|\d{2,4}\s*€", row)
            price = price_value(price_match.group(0)) if price_match else None
            if price is not None and price <= MAX_PRICE:
                candidates.append({"store": store, "price": price, "source": source["name"], "row": row})
        return candidates, "ok"
    except Exception as e:
        print(f"AGGREGATOR ERROR {source['name']} {type(e).__name__}: {e}")
        return [], f"error: {type(e).__name__}"

def send(message):
    if not TOKEN or not CHAT_ID: raise RuntimeError("Faltan secretos de Telegram")
    r = requests.post(f"https://api.telegram.org/bot{TOKEN}/sendMessage",
        json={"chat_id": CHAT_ID, "text": message, "disable_web_page_preview": True}, timeout=15)
    r.raise_for_status()
    if not r.json().get("ok"): raise RuntimeError("Telegram no confirmó el envío")

def main():
    if not TOKEN or not CHAT_ID: sys.exit("Faltan secretos de Telegram.")
    try: state = json.loads(STATE_PATH.read_text(encoding="utf-8"))
    except Exception: state = {}
    seen = state.setdefault("seen", {})
    if not state.get("startup_notified"):
        send("✅ PS5 Stock Alert España ya está activo.\nVigilo PS5 nuevas con lector y packs hasta 749 €. Comprobaciones automáticas aproximadamente cada minuto.\nTe avisaré aquí si detecto stock.")
        state["startup_notified"] = True

    products = CONFIG.get("products", [])
    sources = CONFIG.get("aggregators", [])
    jobs = {}
    with ThreadPoolExecutor(max_workers=min(16, len(products) + len(sources) or 1)) as pool:
        for p in products: jobs[pool.submit(inspect_product, p)] = ("product", p)
        for s in sources: jobs[pool.submit(aggregator_rows, s)] = ("aggregator", s)
        product_results, signals, source_status = [], [], {}
        for future in as_completed(jobs):
            kind, meta = jobs[future]
            try: result = future.result()
            except Exception as e: result = None
            if kind == "product" and result is not None:
                product_results.append(result)
                print(f"{result.get('availability_status', 'UNKNOWN')} | {result['store']} | price={result['price'] if result['price'] is not None else 'UNKNOWN'} | {result['status']}")
            elif kind == "aggregator":
                rows, status = result if result else ([], "error")
                source_status[meta["name"]] = status
                signals.extend(rows)

    alerts = []
    # Direct retailer confirmation has priority.
    by_store = {}
    for item in product_results:
        by_store.setdefault(item["store"].lower(), []).append(item)
        if item["in_stock"] and item["price"] is not None and item["price"] <= MAX_PRICE:
            key = "direct:" + item["store"].lower() + ":" + item["url"]
            signature = f"{item['price']:.2f}"
            if seen.get(key) != signature:
                alerts.append(f"🟢 STOCK CONFIRMADO EN TIENDA\n{item['name']}\n{item['store']} · {money(item['price'])}\n{item['url']}")
                seen[key] = signature
        elif not item["in_stock"]:
            seen.pop("direct:" + item["store"].lower() + ":" + item["url"], None)

    # Aggregators are discovery-only. Their data can be stale or refer to third-party
    # listings, so they must NEVER trigger a purchase alert. Only retailer-page confirmation
    # above can send a stock notification.
    for signal in signals:
        print(f"AGGREGATOR LEAD ONLY | {signal['source']} | {signal['store']} | price={money(signal['price'])} | NOT AN AVAILABILITY CONFIRMATION")
    for old_key in list(seen):
        if old_key.startswith("signal:"):
            seen.pop(old_key, None)

    if alerts: send("\n\n".join(alerts))
    (ROOT / "data").mkdir(exist_ok=True)
    state.update({"seen": seen, "last_check": datetime.now(timezone.utc).isoformat(),
                  "last_results": product_results, "aggregator_status": source_status,
                  "aggregator_signals": signals})
    STATE_PATH.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"Tiendas consultadas: {len(product_results)} | fuentes externas: {len(sources)} | señales: {len(signals)} | avisos: {len(alerts)}")

if __name__ == "__main__":
    main()
