#!/usr/bin/env python3
"""
vinted_watcher.py
------------------
Bot di SOLA NOTIFICA per Vinted, con dashboard web locale e più ricerche in
parallelo (es. PlayStation / Nintendo / Xbox). Non effettua login sul tuo
account Vinted, non legge carte o saldo, non compra nulla in automatico:
mostra gli annunci, tu apri il link e compri tu, nel tuo account, a mano.

Novità in questa versione:
  - Al click su un annuncio si apre un dettaglio con TUTTE le foto (se presenti),
    titolo e descrizione. Se sono in un'altra lingua vengono tradotti in italiano.
  - La descrizione aiuta a smascherare scam tipo "vendo solo le foto della console".

Requisiti:
    pip install requests beautifulsoup4 lxml flask --break-system-packages

Uso:
    1. Esegui una volta: crea un config.json di default accanto allo script,
       con 3 ricerche già pronte (PlayStation, Nintendo, Xbox).
    2. Apri config.json e personalizza "searches" (parole chiave, prezzi) e
       "poll_seconds".
    3. Rilancia: python3 vinted_watcher2.py
    4. Apri nel browser: http://127.0.0.1:8787

NOTA IMPORTANTE (onestà tecnica):
    - L'endpoint JSON /api/v2/catalog/items non esiste più (Vinted l'ha
      dismesso): questo script legge la pagina HTML /catalog?search_text=...
      e ne ricava gli annunci con un parser "tollerante". Se una categoria
      trova 0 annunci, salva la pagina ricevuta in catalog_debug_<nome>.html.
    - poll_seconds basso (10-15s) per ogni ricerca è aggressivo verso
      l'anti-bot di Vinted (Datadome): con 3 ricerche in parallelo il
      traffico totale verso Vinted triplica. Le partenze sono scaglionate
      per non mandare le 3 richieste nello stesso istante, ma se vedi
      errori ripetuti nello status della dashboard, alza poll_seconds.
    - NIENTE login/carta/saldo/acquisto automatico: la dashboard ti porta
      fino al link dell'annuncio: l'acquisto lo fai tu, loggato nel tuo
      account, nel tuo browser.
"""

import json
import logging
import random
import re
import threading
import time
from pathlib import Path
from typing import Optional, Tuple

import requests
from bs4 import BeautifulSoup
from flask import Flask, jsonify, render_template_string

# ---------------------------------------------------------------------------
# CONFIGURAZIONE DI DEFAULT (viene scritta in config.json al primo avvio)
# ---------------------------------------------------------------------------
DEFAULT_CONFIG = {
    "domain": "vinted.it",          # vinted.it, vinted.fr, vinted.de, ...
    "order": "newest_first",
    "poll_seconds": 15,             # default per ogni ricerca, sovrascrivibile per singola ricerca
    "web_port": 8787,
    "searches": [
        # Telefoni
        {"name": "Samsung", "search_text": "samsung", "group": "Telefoni", "price_from": None, "price_to": None},
        {"name": "iPhone", "search_text": "iphone", "group": "Telefoni", "price_from": None, "price_to": None},
        # Console
        {"name": "PlayStation", "search_text": "playstation", "group": "Console", "price_from": None, "price_to": None},
        {"name": "Nintendo", "search_text": "nintendo switch", "group": "Console", "price_from": None, "price_to": None},
        {"name": "Xbox", "search_text": "xbox", "group": "Console", "price_from": None, "price_to": None},
    ],
}

CATEGORY_COLORS = {
    "Samsung": "#4fc3f7",
    "iPhone": "#a0a0a8",
    "PlayStation": "#5aa6ff",
    "Nintendo": "#ff6b6b",
    "Xbox": "#3ddc84",
}
DEFAULT_COLOR = "#b68bff"

# Ordine sezioni in dashboard
GROUP_ORDER = ["Telefoni", "Console"]
GROUP_FALLBACK = {
    "Samsung": "Telefoni",
    "iPhone": "Telefoni",
    "PlayStation": "Console",
    "Nintendo": "Console",
    "Xbox": "Console",
}

CONFIG_PATH = Path(__file__).with_name("config.json")
MAX_ITEMS_KEPT = 200
DETAILS_CACHE_TTL = 600  # secondi

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
)
log = logging.getLogger("vinted-watcher")
logging.getLogger("werkzeug").setLevel(logging.WARNING)


def load_config() -> dict:
    cfg = dict(DEFAULT_CONFIG)
    if CONFIG_PATH.exists():
        with open(CONFIG_PATH, "r", encoding="utf-8") as f:
            loaded = json.load(f)
        cfg.update(loaded)
    else:
        with open(CONFIG_PATH, "w", encoding="utf-8") as f:
            json.dump(cfg, f, indent=2, ensure_ascii=False)
        log.warning(
            "Nessun config.json trovato: ne ho creato uno con 3 ricerche di "
            "default (PlayStation/Nintendo/Xbox) in %s. Modificalo e rilancia.",
            CONFIG_PATH,
        )
    if not cfg.get("searches"):
        cfg["searches"] = DEFAULT_CONFIG["searches"]
    return cfg


PRICE_RE = re.compile(r"(\d{1,4}(?:[.,]\d{1,2})?)\s*€")

# Cache traduzioni: testo originale -> (tradotto, era_già_italiano)
_TRANSLATE_LOCK = threading.Lock()
_TRANSLATE_CACHE: dict = {}


def translate_to_italian(text: str) -> Tuple[str, bool]:
    """Traduce in italiano via endpoint pubblico Google Translate (no key).
    Ritorna (testo_tradotto, era_già_italiano_o_fallito).
    """
    if not text or not text.strip():
        return text or "", True
    text = text.strip()
    with _TRANSLATE_LOCK:
        if text in _TRANSLATE_CACHE:
            return _TRANSLATE_CACHE[text]
    try:
        url = "https://translate.googleapis.com/translate_a/single"
        params = {
            "client": "gtx",
            "sl": "auto",
            "tl": "it",
            "dt": "t",
            "q": text[:4500],  # limite pratico
        }
        r = requests.get(url, params=params, timeout=12)
        r.raise_for_status()
        data = r.json()
        translated = "".join(part[0] for part in data[0] if part and part[0])
        # se la traduzione è quasi identica consideriamo già italiano
        same = translated.strip().lower() == text.strip().lower()
        result = (translated.strip(), same)
    except Exception as exc:
        log.debug("Traduzione fallita: %s", exc)
        result = (text, True)
    with _TRANSLATE_LOCK:
        _TRANSLATE_CACHE[text] = result
        # limita cache
        if len(_TRANSLATE_CACHE) > 2000:
            # rimuovi un po' di voci a caso / vecchie
            for k in list(_TRANSLATE_CACHE.keys())[:400]:
                _TRANSLATE_CACHE.pop(k, None)
    return result


def title_for_display(original: str) -> dict:
    """Ritorna title + title_it (se diversa) per la griglia e il dettaglio."""
    if not original:
        return {"title": original or "", "title_it": None}
    translated, same = translate_to_italian(original)
    return {
        "title": original,
        "title_it": None if same else translated,
    }


class VintedClient:
    """Client minimale per la ricerca pubblica di Vinted. Sola lettura, niente login."""

    def __init__(self, domain: str):
        self.domain = domain
        self.base = f"https://{domain}"
        self.session = requests.Session()
        self.session.headers.update(
            {
                "User-Agent": (
                    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                    "AppleWebKit/537.36 (KHTML, like Gecko) "
                    "Chrome/124.0.0.0 Safari/537.36"
                ),
                "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
                "Accept-Language": "it-IT,it;q=0.9,en;q=0.8",
            }
        )
        self._prime_session()

    def _prime_session(self) -> None:
        resp = self.session.get(self.base, timeout=15)
        resp.raise_for_status()

    def _fetch_catalog_html(self, search_cfg: dict, order: str) -> str:
        params = {
            "search_text": search_cfg["search_text"],
            "order": order,
        }
        if search_cfg.get("price_from"):
            params["price_from"] = search_cfg["price_from"]
        if search_cfg.get("price_to"):
            params["price_to"] = search_cfg["price_to"]
        if search_cfg.get("brand_ids"):
            params["brand_ids[]"] = [str(x) for x in search_cfg["brand_ids"]]
        if search_cfg.get("size_ids"):
            params["size_ids[]"] = [str(x) for x in search_cfg["size_ids"]]
        if search_cfg.get("catalog_ids"):
            params["catalog_ids[]"] = [str(x) for x in search_cfg["catalog_ids"]]

        url = f"{self.base}/catalog"
        resp = self.session.get(url, params=params, timeout=20)
        if resp.status_code in (401, 403):
            log.info("[%s] Sessione scaduta o bloccata, rinnovo i cookie e riprovo...", search_cfg.get("name"))
            self._prime_session()
            resp = self.session.get(url, params=params, timeout=20)
        resp.raise_for_status()
        return resp.text

    def search(self, search_cfg: dict, order: str) -> list:
        html = self._fetch_catalog_html(search_cfg, order)
        items = parse_catalog_html(html, self.domain)
        if not items:
            safe_name = re.sub(r"[^a-zA-Z0-9_-]", "_", search_cfg.get("name", "ricerca"))
            debug_path = Path(__file__).with_name(f"catalog_debug_{safe_name}.html")
            with open(debug_path, "w", encoding="utf-8") as f:
                f.write(html)
            log.warning(
                "[%s] 0 annunci trovati. Ho salvato l'HTML ricevuto in %s.",
                search_cfg.get("name"), debug_path,
            )
        return items

    def fetch_item_details(self, item_id: str) -> dict:
        """Scarica la pagina annuncio e ne estrae titolo, descrizione, foto multiple."""
        url = f"{self.base}/items/{item_id}"
        resp = self.session.get(url, timeout=20)
        if resp.status_code in (401, 403):
            self._prime_session()
            resp = self.session.get(url, timeout=20)
        resp.raise_for_status()
        return parse_item_html(resp.text, self.domain, item_id)


def parse_catalog_html(html: str, domain: str) -> list:
    """Estrae gli annunci dalla pagina HTML del catalogo Vinted (euristica tollerante)."""
    soup = BeautifulSoup(html, "lxml")
    found = {}

    for a in soup.find_all("a", href=True):
        m = re.search(r"/items/(\d+)", a["href"])
        if not m:
            continue
        item_id = m.group(1)
        if item_id in found:
            continue

        price_text = None
        img_url = None
        node = a
        for _ in range(6):
            if node is None:
                break
            if price_text is None:
                pm = PRICE_RE.search(node.get_text(" ", strip=True))
                if pm:
                    price_text = pm.group(1)
            if img_url is None:
                img = node.find("img")
                if img is not None:
                    img_url = img.get("src") or img.get("data-src") or img.get("data-original")
            if price_text and img_url:
                break
            node = node.parent

        title = a.get("title") or a.get("aria-label")
        if not title:
            img = a.find("img")
            if img is not None:
                title = img.get("alt")
        if not title:
            title = a.get_text(" ", strip=True)
        title = (title or f"Annuncio {item_id}")[:150]

        amount = price_text.replace(",", ".") if price_text else None

        found[item_id] = {
            "id": item_id,
            "title": title,
            "url": f"https://www.{domain}/items/{item_id}",
            "photo": {"url": img_url} if img_url else {},
            "price": {"amount": amount, "currency_code": "EUR"} if amount else {},
        }

    return list(found.values())


def parse_item_html(html: str, domain: str, item_id: str) -> dict:
    """Estrae titolo, descrizione e lista foto dalla pagina dettaglio annuncio."""
    soup = BeautifulSoup(html, "lxml")

    title = None
    description = None
    price_amount = None
    currency = "EUR"
    brand = None
    photos = []

    # 1) JSON-LD (più stabile)
    for script in soup.find_all("script", type="application/ld+json"):
        try:
            data = json.loads(script.string or "")
            if not isinstance(data, dict):
                continue
            if data.get("@type") in ("Product", "product") or "name" in data:
                title = title or data.get("name")
                description = description or data.get("description")
                if data.get("image"):
                    img = data["image"]
                    if isinstance(img, list):
                        photos.extend(img)
                    elif isinstance(img, str):
                        photos.append(img)
                offers = data.get("offers") or {}
                if isinstance(offers, dict):
                    if offers.get("price") is not None:
                        price_amount = str(offers["price"])
                    currency = offers.get("priceCurrency") or currency
                brand_obj = data.get("brand")
                if isinstance(brand_obj, dict):
                    brand = brand_obj.get("name")
                elif isinstance(brand_obj, str):
                    brand = brand_obj
        except Exception:
            continue

    # 2) Fallback HTML
    if not title:
        h1 = soup.find("h1")
        if h1:
            title = h1.get_text(" ", strip=True)

    if not description:
        for sel in ['[itemprop="description"]', '[data-testid*="description"]']:
            el = soup.select_one(sel)
            if el:
                txt = el.get_text("\n", strip=True)
                # evita il blocco generico di protezione acquirente
                if txt and "politica di rimborso" not in txt.lower() and len(txt) > 15:
                    description = txt
                    break

    # 3) Tutte le foto in qualità f800/f1600 (mantenendo la firma ?s=... obbligatoria)
    #    Le immagini Vinted senza il parametro s= non caricano.
    candidates = []

    # da JSON-LD
    for p in photos:
        if isinstance(p, str) and "vinted.net" in p:
            candidates.append(p)

    # dall'HTML: cattura URL completi inclusa query string
    for m in re.finditer(
        r'https://images\d*\.vinted\.net/t/[^\s"\'<>\\]+',
        html,
    ):
        u = m.group(0)
        # taglia eventuali caratteri di escape / JSON rimasti attaccati
        for stop in ["\\u", "\\n", "\\r", ")", "]", "}", "'", '"']:
            if stop in u:
                u = u[: u.index(stop)]
        u = u.rstrip("\\")
        if "/f800/" in u or "/f1600/" in u or "/original/" in u:
            candidates.append(u)

    # deduplica per path base (senza query), preferendo URL con firma e qualità alta
    by_base = {}
    for u in candidates:
        base = u.split("?")[0]
        # preferisci f1600 > f800, e URL con ?s= rispetto a quelli senza
        score = 0
        if "/f1600/" in u or "/original/" in u:
            score += 20
        elif "/f800/" in u:
            score += 10
        if "?s=" in u:
            score += 5
        prev = by_base.get(base)
        if prev is None or score > prev[0]:
            by_base[base] = (score, u)

    photo_list = [pair[1] for pair in sorted(by_base.values(), key=lambda x: -x[0])]

    return {
        "id": item_id,
        "title": (title or f"Annuncio {item_id}")[:200],
        "description": (description or "").strip(),
        "brand": brand,
        "price": {"amount": price_amount, "currency_code": currency} if price_amount else {},
        "photos": photo_list,
        "url": f"https://www.{domain}/items/{item_id}",
    }


# ---------------------------------------------------------------------------
# STATO CONDIVISO TRA I THREAD DI RICERCA (uno per categoria) E IL SERVER WEB
# ---------------------------------------------------------------------------
CATEGORIES_LOCK = threading.Lock()
CATEGORIES_DATA: dict = {}  # nome -> {"items": [...], "meta": {...}, "color": "#..."}

DETAILS_LOCK = threading.Lock()
DETAILS_CACHE: dict = {}  # item_id -> {"ts": float, "data": dict}

# client condiviso per i dettagli (creato lazy)
_detail_client = None  # type: Optional[VintedClient]
_detail_client_lock = threading.Lock()
_detail_domain = "vinted.it"


def get_detail_client(domain: str) -> VintedClient:
    global _detail_client, _detail_domain
    with _detail_client_lock:
        if _detail_client is None or _detail_domain != domain:
            _detail_client = VintedClient(domain)
            _detail_domain = domain
        return _detail_client


app = Flask(__name__)


@app.route("/")
def index():
    return render_template_string(PAGE_TEMPLATE)


@app.route("/api/items")
def api_items():
    with CATEGORIES_LOCK:
        return jsonify({"categories": CATEGORIES_DATA})


@app.route("/api/item/<item_id>")
def api_item_detail(item_id: str):
    """Restituisce dettagli (foto multiple, descrizione, traduzione)."""
    item_id = re.sub(r"[^0-9]", "", item_id)
    if not item_id:
        return jsonify({"error": "id non valido"}), 400

    now = time.time()
    with DETAILS_LOCK:
        cached = DETAILS_CACHE.get(item_id)
        if cached and (now - cached["ts"]) < DETAILS_CACHE_TTL:
            return jsonify(cached["data"])

    # recupera domain dalla prima categoria disponibile
    domain = _detail_domain
    with CATEGORIES_LOCK:
        for cat in CATEGORIES_DATA.values():
            if cat.get("meta", {}).get("domain"):
                domain = cat["meta"]["domain"]
                break

    try:
        client = get_detail_client(domain)
        raw = client.fetch_item_details(item_id)
    except Exception as exc:
        log.error("Dettaglio %s fallito: %s", item_id, exc)
        return jsonify({"error": str(exc)[:200]}), 502

    # traduzione
    title_orig = raw.get("title") or ""
    desc_orig = raw.get("description") or ""

    title_it, title_same = translate_to_italian(title_orig)
    desc_it, desc_same = translate_to_italian(desc_orig)

    result = {
        "id": item_id,
        "url": raw.get("url"),
        "title": title_orig,
        "title_it": title_it if not title_same else None,
        "description": desc_orig,
        "description_it": desc_it if not desc_same else None,
        "brand": raw.get("brand"),
        "price": raw.get("price") or {},
        "photos": raw.get("photos") or [],
        "translated": (not title_same) or (not desc_same),
    }

    with DETAILS_LOCK:
        DETAILS_CACHE[item_id] = {"ts": now, "data": result}
        # limita dimensione cache
        if len(DETAILS_CACHE) > 300:
            oldest = sorted(DETAILS_CACHE.items(), key=lambda x: x[1]["ts"])[:80]
            for k, _ in oldest:
                DETAILS_CACHE.pop(k, None)

    return jsonify(result)


def watcher_loop(name: str, search_cfg: dict, domain: str, order: str, poll_seconds: int, start_offset: float) -> None:
    color = CATEGORY_COLORS.get(name, DEFAULT_COLOR)
    group = search_cfg.get("group") or GROUP_FALLBACK.get(name, "Altro")
    with CATEGORIES_LOCK:
        CATEGORIES_DATA[name] = {
            "items": [],
            "color": color,
            "group": group,
            "meta": {
                "search_text": search_cfg["search_text"],
                "domain": domain,
                "poll_seconds": poll_seconds,
                "group": group,
                "last_update": None,
                "last_error": None,
            },
        }

    time.sleep(start_offset)  # scagliona le ricerche cosi' non partono tutte insieme

    if poll_seconds < 10:
        log.warning(
            "[%s] poll_seconds=%s è aggressivo: con più ricerche in parallelo il rischio di "
            "errori 403 aumenta. Se li vedi spesso, alza poll_seconds nel config.json.",
            name, poll_seconds,
        )

    client = None
    first_seen_map: dict = {}
    consecutive_errors = 0

    log.info("[%s] Avviato. Cerco '%s' su %s ogni %ss.", name, search_cfg["search_text"], domain, poll_seconds)

    while True:
        try:
            if client is None:
                client = VintedClient(domain)
            items = client.search(search_cfg, order)
            consecutive_errors = 0
        except Exception as exc:
            client = None
            consecutive_errors += 1
            log.error("[%s] Errore nella ricerca (%d di fila): %s", name, consecutive_errors, exc)
            with CATEGORIES_LOCK:
                CATEGORIES_DATA[name]["meta"]["last_error"] = str(exc)[:300]
            time.sleep(min(poll_seconds * (2 ** min(consecutive_errors, 4)), 300))
            continue

        now = time.time()
        for it in items:
            first_seen_map.setdefault(str(it.get("id")), now)

        enriched = []
        for it in items:
            iid = str(it.get("id"))
            fseen = first_seen_map[iid]
            # traduce il titolo per la griglia principale (usa cache, non richiama se già visto)
            tinfo = title_for_display(it.get("title") or "")
            enriched.append({
                **it,
                "title": tinfo["title"],
                "title_it": tinfo["title_it"],
                "first_seen_ts": fseen,
                "is_new": (now - fseen) < 120,
            })
        enriched.sort(key=lambda x: x["first_seen_ts"], reverse=True)

        with CATEGORIES_LOCK:
            CATEGORIES_DATA[name]["items"] = enriched[:MAX_ITEMS_KEPT]
            CATEGORIES_DATA[name]["meta"]["last_update"] = now
            CATEGORIES_DATA[name]["meta"]["last_error"] = None

        time.sleep(poll_seconds + random.uniform(0, 2))


PAGE_TEMPLATE = """
<!DOCTYPE html>
<html lang="it">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Vinted Watcher</title>
<link rel="preconnect" href="https://fonts.googleapis.com">
<link href="https://fonts.googleapis.com/css2?family=Space+Grotesk:wght@500;700&family=Inter:wght@400;500;600;700&display=swap" rel="stylesheet">
<style>
  :root {
    --bg: #0a0b10;
    --bg-grad: radial-gradient(1200px 600px at 10% -10%, #1c2a4a33, transparent),
               radial-gradient(900px 500px at 110% 10%, #3f1c4a33, transparent);
    --card: #14161f; --card-hover: #181b27;
    --text: #f1f3f9; --muted: #8188a0;
    --accent: #37e59a; --accent2: #5aa6ff;
    --accent-grad: linear-gradient(135deg, #37e59a, #5aa6ff);
    --border: #22242f; --radius: 16px;
  }
  * { box-sizing: border-box; }
  body {
    margin: 0; min-height: 100vh; background: var(--bg) var(--bg-grad);
    color: var(--text); font-family: "Inter", -apple-system, Segoe UI, sans-serif;
  }
  header {
    position: sticky; top: 0; z-index: 5; padding: 18px 28px 0;
    backdrop-filter: blur(14px); background: rgba(10,11,16,0.75); border-bottom: 1px solid var(--border);
  }
  .top-row { display: flex; align-items: center; justify-content: space-between; flex-wrap: wrap; gap: 14px; padding-bottom: 14px; }
  .brand { display: flex; align-items: center; gap: 10px; }
  .brand .dot { width: 10px; height: 10px; border-radius: 50%; background: var(--accent-grad); box-shadow: 0 0 12px #37e59a99; animation: pulse 2s infinite; }
  @keyframes pulse { 0%,100% { opacity: 1; } 50% { opacity: .4; } }
  h1 { font-family: "Space Grotesk", sans-serif; font-size: 20px; margin: 0; letter-spacing: .2px; }
  .sub { color: var(--muted); font-size: 13px; margin-top: 2px; }
  .stats { display: flex; gap: 10px; flex-wrap: wrap; }
  .pill { font-size: 12px; font-weight: 600; padding: 6px 12px; border-radius: 999px; border: 1px solid var(--border); background: #ffffff0a; color: var(--muted); }
  .pill b { color: var(--text); }
  .pill.err { color: #ff8585; border-color: #ff85854d; background: #ff85851a; }
  .toolbar { display: flex; gap: 10px; flex-wrap: wrap; align-items: center; padding-bottom: 14px; }
  .tabs { display: flex; gap: 8px; flex-wrap: wrap; }
  .tab {
    border: 1px solid var(--border); background: #ffffff08; color: var(--muted);
    padding: 8px 14px; border-radius: 10px; font-size: 13px; font-weight: 600; cursor: pointer;
    display: flex; align-items: center; gap: 7px; transition: background .15s ease, color .15s ease, border-color .15s ease;
  }
  .tab .swatch { width: 8px; height: 8px; border-radius: 50%; }
  .tab:hover { background: #ffffff14; color: var(--text); }
  .tab.active { color: var(--text); border-color: #ffffff33; background: #ffffff16; }
  .spacer { flex: 1; }
  select, input[type=text] {
    background: #ffffff0a; border: 1px solid var(--border); color: var(--text);
    border-radius: 10px; padding: 8px 12px; font-size: 13px; font-family: inherit;
  }
  input[type=text] { min-width: 180px; }
  select:focus, input:focus { outline: 1px solid #5aa6ff88; }
  main { padding: 22px 28px 60px; max-width: 1400px; margin: 0 auto; }
  .grid { display: grid; gap: 16px; grid-template-columns: repeat(auto-fill, minmax(230px, 1fr)); }
  .card {
    background: var(--card); border: 1px solid var(--border); border-radius: var(--radius);
    overflow: hidden; display: flex; flex-direction: column; position: relative;
    transition: transform .18s ease, box-shadow .18s ease, border-color .18s ease;
    animation: rise .35s ease both; cursor: pointer;
  }
  @keyframes rise { from { opacity: 0; transform: translateY(8px); } to { opacity: 1; transform: translateY(0); } }
  .card:hover { transform: translateY(-4px); background: var(--card-hover); box-shadow: 0 14px 30px -14px #000a; border-color: #35384a; }
  .card.is-new { box-shadow: 0 0 0 1px #37e59a55, 0 0 24px -8px #37e59a66; }
  .badge { position: absolute; top: 10px; left: 10px; z-index: 2; background: var(--accent-grad); color: #04231a; font-size: 10px; font-weight: 700; letter-spacing: .04em; padding: 4px 9px; border-radius: 999px; }
  .cat-chip { position: absolute; top: 10px; right: 10px; z-index: 2; font-size: 10px; font-weight: 700; padding: 4px 9px; border-radius: 999px; background: #00000066; backdrop-filter: blur(4px); }
  .thumb-wrap { position: relative; width: 100%; aspect-ratio: 1 / 1; background: #0b0d13; overflow: hidden; }
  .thumb { width: 100%; height: 100%; object-fit: cover; display: block; transition: transform .25s ease; }
  .card:hover .thumb { transform: scale(1.04); }
  .body { padding: 12px 13px 13px; display: flex; flex-direction: column; gap: 8px; flex: 1; }
  .title { font-size: 13px; line-height: 1.35; min-height: 2.6em; color: #d7daea; }
  .price { font-family: "Space Grotesk", sans-serif; font-size: 19px; font-weight: 700; background: var(--accent-grad); -webkit-background-clip: text; background-clip: text; color: transparent; }
  .btn-row { margin-top: auto; display: flex; gap: 8px; }
  a.btn, button.btn {
    flex: 1; text-align: center; text-decoration: none; font-size: 13px; font-weight: 600;
    padding: 9px 10px; border-radius: 10px; color: #0a0d14; background: var(--accent-grad);
    border: none; cursor: pointer; font-family: inherit; transition: filter .15s ease, transform .15s ease;
  }
  a.btn:hover, button.btn:hover { filter: brightness(1.1); transform: translateY(-1px); }
  a.btn.ghost { background: transparent; color: var(--text); border: 1px solid var(--border); }
  .empty { grid-column: 1 / -1; color: var(--muted); padding: 80px 20px; text-align: center; font-size: 14px; }
  .skeleton { background: linear-gradient(100deg, #161822 30%, #1d2130 50%, #161822 70%); background-size: 200% 100%; animation: shimmer 1.3s infinite; }
  @keyframes shimmer { to { background-position: -200% 0; } }

  /* MODAL DETTAGLIO */
  .modal-overlay {
    position: fixed; inset: 0; z-index: 100; background: #000000bb;
    display: none; align-items: center; justify-content: center; padding: 20px;
    backdrop-filter: blur(6px);
  }
  .modal-overlay.open { display: flex; }
  .modal {
    background: #12141c; border: 1px solid var(--border); border-radius: 20px;
    max-width: 920px; width: 100%; max-height: 92vh; overflow: auto;
    display: flex; flex-direction: column; position: relative;
    box-shadow: 0 30px 80px -20px #000c;
  }
  .modal-close {
    position: absolute; top: 14px; right: 14px; z-index: 5;
    width: 36px; height: 36px; border-radius: 50%; border: 1px solid var(--border);
    background: #ffffff12; color: var(--text); font-size: 20px; cursor: pointer;
    display: flex; align-items: center; justify-content: center;
  }
  .modal-close:hover { background: #ffffff22; }
  .modal-gallery {
    display: flex; gap: 10px; overflow-x: auto; padding: 20px 20px 10px;
    scroll-snap-type: x mandatory; -webkit-overflow-scrolling: touch;
  }
  .modal-gallery img {
    height: 280px; width: auto; max-width: 90vw; object-fit: contain;
    border-radius: 12px; background: #0b0d13; scroll-snap-align: center;
    border: 1px solid var(--border);
  }
  .modal-thumbs {
    display: flex; gap: 8px; padding: 0 20px 16px; overflow-x: auto;
  }
  .modal-thumbs img {
    width: 56px; height: 56px; object-fit: cover; border-radius: 8px;
    cursor: pointer; border: 2px solid transparent; opacity: .7;
  }
  .modal-thumbs img.active, .modal-thumbs img:hover { border-color: var(--accent); opacity: 1; }
  .modal-body { padding: 8px 24px 28px; }
  .modal-title { font-family: "Space Grotesk", sans-serif; font-size: 22px; margin: 0 0 6px; }
  .modal-price { font-family: "Space Grotesk", sans-serif; font-size: 26px; font-weight: 700;
    background: var(--accent-grad); -webkit-background-clip: text; background-clip: text; color: transparent; margin-bottom: 12px; }
  .modal-meta { color: var(--muted); font-size: 13px; margin-bottom: 16px; }
  .modal-desc {
    background: #ffffff08; border: 1px solid var(--border); border-radius: 12px;
    padding: 14px 16px; font-size: 14px; line-height: 1.5; white-space: pre-wrap;
    max-height: 220px; overflow-y: auto; color: #d0d4e4;
  }
  .modal-desc.empty { color: var(--muted); font-style: italic; }
  .translated-badge {
    display: inline-block; font-size: 11px; font-weight: 600; padding: 3px 8px;
    border-radius: 999px; background: #5aa6ff33; color: #8ec5ff; margin-left: 8px;
  }
  .modal-actions { display: flex; gap: 10px; margin-top: 18px; flex-wrap: wrap; }
  .modal-actions a.btn { flex: 1; min-width: 140px; }
  .loading-detail { padding: 60px; text-align: center; color: var(--muted); }
  .warn-scam {
    margin-top: 12px; padding: 10px 14px; border-radius: 10px;
    background: #ff85851a; border: 1px solid #ff85854d; color: #ffb0b0; font-size: 13px;
  }
</style>
</head>
<body>
<header>
  <div class="top-row">
    <div class="brand">
      <span class="dot"></span>
      <div>
        <h1>Vinted Watcher</h1>
        <div class="sub" id="subtitle">—</div>
      </div>
    </div>
    <div class="stats" id="stats"><span class="pill">in avvio…</span></div>
  </div>
  <div class="toolbar">
    <div class="tabs" id="tabs"></div>
    <div class="spacer"></div>
    <input type="text" id="filterText" placeholder="Filtra per parola...">
    <select id="sortSelect">
      <option value="recent">Più recenti</option>
      <option value="price_asc">Prezzo: crescente</option>
      <option value="price_desc">Prezzo: decrescente</option>
    </select>
  </div>
  <div style="padding:0 0 12px; font-size:12px; color:var(--muted);">
    API Vinted limitata: le ricerche si aggiornano scaglionate (~3s di distanza, ordine del config: Samsung → iPhone → PlayStation → Nintendo → Xbox) per evitare blocchi anti-bot.
  </div>
</header>
<main>
  <div class="grid" id="grid"><div class="empty">Caricamento…</div></div>
</main>

<!-- MODAL DETTAGLIO -->
<div class="modal-overlay" id="modalOverlay">
  <div class="modal" id="modal">
    <button class="modal-close" id="modalClose" title="Chiudi">×</button>
    <div id="modalContent"><div class="loading-detail">Carico dettagli…</div></div>
  </div>
</div>

<script>
let activeTab = 'Tutti';
let lastData = {categories: {}};

function timeAgo(ts) {
  if (!ts) return '';
  const s = Math.max(0, Math.round(Date.now()/1000 - ts));
  if (s < 60) return s + 's fa';
  return Math.round(s/60) + 'min fa';
}

function groupOf(name, cat) {
  return (cat && (cat.group || (cat.meta && cat.meta.group))) || 'Altro';
}

function cardHtml(it, showCatChip) {
  const price = (it.price && it.price.amount) ? `${it.price.amount} ${it.price.currency_code || ''}` : '—';
  const photo = (it.photo && it.photo.url) ? it.photo.url : '';
  const newBadge = it.is_new ? '<div class="badge">NUOVO</div>' : '';
  const catChip = showCatChip ? `<div class="cat-chip" style="color:${it._color}">${it._cat}</div>` : '';
  const displayTitle = (it.title_it || it.title || '').replace(/</g,'&lt;');
  return `
    <div class="card ${it.is_new ? 'is-new' : ''}" data-id="${it.id}" data-url="${it.url || ''}">
      ${newBadge}${catChip}
      <div class="thumb-wrap">
        ${photo ? `<img class="thumb" src="${photo}" loading="lazy" alt="">` : '<div class="thumb skeleton"></div>'}
      </div>
      <div class="body">
        <div class="title">${displayTitle}</div>
        <div class="price">${price}</div>
        <div class="btn-row">
          <button class="btn open-detail" type="button">Dettagli + foto</button>
          <a class="btn ghost" href="${it.url}" target="_blank" rel="noopener" onclick="event.stopPropagation()">Vinted ↗</a>
        </div>
      </div>
    </div>`;
}

function render() {
  const cats = lastData.categories || {};
  const names = Object.keys(cats);

  // raggruppa per sezione
  const groups = {};
  for (const name of names) {
    const g = groupOf(name, cats[name]);
    if (!groups[g]) groups[g] = [];
    groups[g].push(name);
  }
  const groupNames = ['Telefoni', 'Console'].filter(g => groups[g] && groups[g].length);
  for (const g of Object.keys(groups)) {
    if (!groupNames.includes(g)) groupNames.push(g);
  }

  // tabs: Tutti | Telefoni | Console | poi le singole categorie
  const tabsEl = document.getElementById('tabs');
  const allTotal = names.reduce((n, k) => n + (cats[k].items ? cats[k].items.length : 0), 0);
  let tabsHtml = `<div class="tab ${activeTab === 'Tutti' ? 'active' : ''}" data-tab="Tutti">Tutti <b>${allTotal}</b></div>`;
  for (const g of groupNames) {
    const total = groups[g].reduce((n, k) => n + (cats[k].items ? cats[k].items.length : 0), 0);
    tabsHtml += `<div class="tab ${activeTab === g ? 'active' : ''}" data-tab="${g}" style="border-color:#ffffff22;">${g} <b>${total}</b></div>`;
  }
  for (const name of names) {
    const c = cats[name];
    tabsHtml += `<div class="tab ${activeTab === name ? 'active' : ''}" data-tab="${name}">
      <span class="swatch" style="background:${c.color}"></span>${name} <b>${(c.items||[]).length}</b></div>`;
  }
  tabsEl.innerHTML = tabsHtml;
  tabsEl.querySelectorAll('.tab').forEach(el => {
    el.addEventListener('click', () => { activeTab = el.dataset.tab; render(); });
  });

  // seleziona items in base alla tab
  const statsEl = document.getElementById('stats');
  let meta, items;
  const isGroupTab = groupNames.includes(activeTab);
  const isAll = activeTab === 'Tutti';

  if (isAll) {
    items = names.flatMap(n => (cats[n].items || []).map(it => ({
      ...it, _cat: n, _color: cats[n].color, _group: groupOf(n, cats[n])
    })));
    const anyErr = names.map(n => cats[n].meta.last_error).find(e => e);
    const lastUpd = Math.max(0, ...names.map(n => cats[n].meta.last_update || 0));
    meta = { last_error: anyErr, last_update: lastUpd || null };
  } else if (isGroupTab) {
    const gNames = groups[activeTab] || [];
    items = gNames.flatMap(n => (cats[n].items || []).map(it => ({
      ...it, _cat: n, _color: cats[n].color, _group: activeTab
    })));
    const anyErr = gNames.map(n => cats[n].meta.last_error).find(e => e);
    const lastUpd = Math.max(0, ...gNames.map(n => cats[n].meta.last_update || 0));
    meta = { last_error: anyErr, last_update: lastUpd || null };
  } else {
    const c = cats[activeTab] || {items: [], meta: {}};
    items = (c.items || []).map(it => ({...it, _cat: activeTab, _color: c.color, _group: groupOf(activeTab, c)}));
    meta = c.meta || {};
  }

  const newCount = items.filter(it => it.is_new).length;
  let pills = `<span class="pill"><b>${items.length}</b>&nbsp;annunci</span>`;
  if (newCount > 0) pills += `<span class="pill"><b>${newCount}</b>&nbsp;nuovi</span>`;
  if (meta.last_error) pills += `<span class="pill err">errore: ${String(meta.last_error).slice(0,60)}</span>`;
  else if (meta.last_update) pills += `<span class="pill">aggiornato ${timeAgo(meta.last_update)}</span>`;
  statsEl.innerHTML = pills;
  document.getElementById('subtitle').textContent =
    names.map(n => `${n}: "${cats[n].meta.search_text}"`).join(' · ');

  // filtro testo
  const q = document.getElementById('filterText').value.trim().toLowerCase();
  if (q) items = items.filter(it =>
    (it.title || '').toLowerCase().includes(q) ||
    (it.title_it || '').toLowerCase().includes(q)
  );

  // ordinamento
  const sortMode = document.getElementById('sortSelect').value;
  const priceOf = it => parseFloat(it.price && it.price.amount) || 0;
  if (sortMode === 'price_asc') items = [...items].sort((a,b) => priceOf(a) - priceOf(b));
  else if (sortMode === 'price_desc') items = [...items].sort((a,b) => priceOf(b) - priceOf(a));
  else items = [...items].sort((a,b) => b.first_seen_ts - a.first_seen_ts);

  const grid = document.getElementById('grid');
  if (!items.length) {
    grid.innerHTML = '<div class="empty">Nessun annuncio trovato ancora…</div>';
    return;
  }

  // se "Tutti": due sezioni distinte Telefoni / Console
  if (isAll) {
    let html = '';
    for (const g of groupNames) {
      const sectionItems = items.filter(it => it._group === g);
      if (!sectionItems.length) continue;
      html += `<div style="grid-column:1/-1; margin:8px 0 4px; padding:8px 4px; font-family:'Space Grotesk',sans-serif; font-size:15px; font-weight:700; color:var(--text); border-bottom:1px solid var(--border);">
        ${g} <span style="color:var(--muted); font-weight:500; font-size:13px;">(${sectionItems.length})</span>
      </div>`;
      html += sectionItems.map(it => cardHtml(it, true)).join('');
    }
    grid.innerHTML = html || '<div class="empty">Nessun annuncio trovato ancora…</div>';
  } else {
    const showChip = isGroupTab;
    grid.innerHTML = items.map(it => cardHtml(it, showChip)).join('');
  }

  // bind click
  grid.querySelectorAll('.card').forEach(card => {
    card.addEventListener('click', (e) => {
      if (e.target.closest('a')) return;
      openDetail(card.dataset.id, card.dataset.url);
    });
  });
}

async function openDetail(itemId, fallbackUrl) {
  const overlay = document.getElementById('modalOverlay');
  const content = document.getElementById('modalContent');
  overlay.classList.add('open');
  content.innerHTML = '<div class="loading-detail">Carico foto e descrizione…</div>';

  try {
    const res = await fetch(`/api/item/${itemId}`, {cache: 'no-store'});
    const data = await res.json();
    if (data.error) throw new Error(data.error);

    const photos = (data.photos && data.photos.length) ? data.photos : [];
    const mainPhoto = photos[0] || '';
    const titleShow = data.title_it || data.title || 'Annuncio';
    const descShow = data.description_it || data.description || '';
    const translated = data.translated;
    const price = (data.price && data.price.amount) ? `${data.price.amount} ${data.price.currency_code || 'EUR'}` : '—';
    const brand = data.brand ? ` · ${data.brand}` : '';

    // avviso scam grezzo se descrizione sospetta
    const low = (descShow || '').toLowerCase();
    const scamHints = ['solo foto', 'vendo foto', 'foto della', 'non spedisco', 'solo immagini', 'non ho più', 'già venduto'];
    const maybeScam = scamHints.some(h => low.includes(h));

    let galleryHtml = '';
    if (photos.length) {
      galleryHtml = `
        <div class="modal-gallery" id="gallery">
          ${photos.map(p => `<img src="${p}" alt="" loading="lazy">`).join('')}
        </div>
        ${photos.length > 1 ? `
        <div class="modal-thumbs" id="thumbs">
          ${photos.map((p,i) => `<img src="${p}" data-idx="${i}" class="${i===0?'active':''}" alt="">`).join('')}
        </div>` : ''}`;
    } else {
      galleryHtml = '<div class="loading-detail">Nessuna foto extra trovata</div>';
    }

    content.innerHTML = `
      ${galleryHtml}
      <div class="modal-body">
        <h2 class="modal-title">${escapeHtml(titleShow)}
          ${translated ? '<span class="translated-badge">tradotto</span>' : ''}
        </h2>
        <div class="modal-price">${price}</div>
        <div class="modal-meta">${escapeHtml(brand)}${data.title_it && data.title && data.title_it !== data.title ? '<br><small style="color:var(--muted)">Originale: ' + escapeHtml(data.title) + '</small>' : ''}</div>
        <div class="modal-desc ${descShow ? '' : 'empty'}">${descShow ? escapeHtml(descShow) : 'Nessuna descrizione fornita dal venditore.'}</div>
        ${maybeScam ? '<div class="warn-scam">⚠ Descrizione sospetta: potrebbe essere uno scam (es. vendita di sole foto). Controlla bene prima di comprare.</div>' : ''}
        <div class="modal-actions">
          <a class="btn" href="${data.url || fallbackUrl}" target="_blank" rel="noopener">Apri su Vinted →</a>
          <button class="btn ghost" type="button" onclick="closeModal()">Chiudi</button>
        </div>
      </div>
    `;

    // thumbs click
    const thumbs = content.querySelectorAll('#thumbs img');
    const gallery = content.querySelector('#gallery');
    thumbs.forEach(th => {
      th.addEventListener('click', () => {
        thumbs.forEach(t => t.classList.remove('active'));
        th.classList.add('active');
        const imgs = gallery.querySelectorAll('img');
        const idx = parseInt(th.dataset.idx, 10);
        if (imgs[idx]) imgs[idx].scrollIntoView({behavior:'smooth', inline:'center', block:'nearest'});
      });
    });
  } catch (err) {
    content.innerHTML = `
      <div class="modal-body">
        <p class="loading-detail">Impossibile caricare i dettagli: ${escapeHtml(String(err.message || err))}</p>
        <div class="modal-actions">
          <a class="btn" href="${fallbackUrl}" target="_blank" rel="noopener">Apri comunque su Vinted →</a>
          <button class="btn ghost" type="button" onclick="closeModal()">Chiudi</button>
        </div>
      </div>`;
  }
}

function escapeHtml(s) {
  return String(s).replace(/&/g,'&amp;').replace(/</g,'&lt;').replace(/>/g,'&gt;').replace(/"/g,'&quot;');
}

function closeModal() {
  document.getElementById('modalOverlay').classList.remove('open');
}

document.getElementById('modalClose').addEventListener('click', closeModal);
document.getElementById('modalOverlay').addEventListener('click', (e) => {
  if (e.target === e.currentTarget) closeModal();
});
document.addEventListener('keydown', (e) => {
  if (e.key === 'Escape') closeModal();
});

async function tick() {
  try {
    const res = await fetch('/api/items', {cache: 'no-store'});
    lastData = await res.json();
    render();
  } catch (e) {
    document.getElementById('stats').innerHTML = '<span class="pill err">dashboard non raggiunge il server…</span>';
  }
}

document.getElementById('filterText').addEventListener('input', render);
document.getElementById('sortSelect').addEventListener('change', render);

tick();
setInterval(tick, 4000);
</script>
</body>
</html>
"""


def main() -> None:
    cfg = load_config()
    domain = cfg["domain"]
    order = cfg.get("order", "newest_first")
    default_poll = cfg.get("poll_seconds", 15)

    global _detail_domain
    _detail_domain = domain

    for i, search_cfg in enumerate(cfg["searches"]):
        name = search_cfg.get("name", f"Ricerca {i+1}")
        poll_seconds = max(5, int(search_cfg.get("poll_seconds", default_poll)))
        start_offset = i * 3.0  # scaglionamento: 3s di distanza tra una ricerca e l'altra
        th = threading.Thread(
            target=watcher_loop,
            args=(name, search_cfg, domain, order, poll_seconds, start_offset),
            daemon=True,
        )
        th.start()

    port = cfg.get("web_port", 8787)
    log.info("Dashboard disponibile su http://127.0.0.1:%s", port)
    app.run(host="127.0.0.1", port=port, debug=False, use_reloader=False)


if __name__ == "__main__":
    main()
