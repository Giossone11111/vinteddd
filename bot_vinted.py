import json
import os
import random
import re
import time
import unicodedata
from datetime import datetime
from curl_cffi import requests

DISCORD_WEBHOOK_URL = os.environ.get("DISCORD_WEBHOOK_URL", "")

# =========================
# FILTRI PLAYSTATION 5
# =========================
PRIX_MIN = 150          # sotto 150€ è quasi sempre truffa/rottame
PRIX_MAX = 450          # sopra 450€ non è un affare
MAX_NOTIFICHE_PER_SCAN = 3   # anti-spam: max 3 messaggi per esecuzione

RECHERCHES = [
    {"label": "PlayStation 5", "search_text": "playstation 5"},
    {"label": "PS5", "search_text": "ps5"},
]

INDICES_PS5 = ["playstation 5", "playstation5", "ps5", "ps 5"]

# Parole che devono essere ASSENTI nel titolo
MOTS_BANNIS = [
    # Accessori e parti
    "controller", "manette", "joystick", "dualsense", "dualshock",
    "cavo", "cavi", "alimentatore", "ventola", "dissipatore", "custodia",
    "cover", "protezione", "pellicola", "supporto", "base", "dock",
    "telecomando", "auricolare", "cuffie", "headset", "microfono",
    "skin", "adesivo", "sticker",
    # Giochi e software
    "gioco", "game", "videogioco", "cd", "dvd", "disco", "digitale", "digital",
    "codice", "account", "abbonamento", "plus", "psn", "gift card",
    # Solo scatola / vuoto
    "solo scatola", "scatola vuota", "box only", "solo box", "manual",
    # Difetti
    "rotto", "rotta", "guasto", "guasta", "non funziona", "non funzionante",
    "difettoso", "difettosa", "da riparare", "per ricambi", "ricambi",
    "blocco", "bloccata", "surriscalda", "rumore", "drift",
    # Console diverse
    "ps4", "playstation 4", "xbox", "nintendo", "switch"
]

FICHIER_MEMOIRE = "seen_items.json"


def normaliser_texte(texte):
    texte = (texte or "").lower()
    texte = unicodedata.normalize("NFD", texte)
    return "".join(c for c in texte if unicodedata.category(c) != "Mn")


def article_valide(titre):
    t = normaliser_texte(titre)

    if not any(ind in t for ind in INDICES_PS5):
        return False

    for mot in MOTS_BANNIS:
        mot_norm = normaliser_texte(mot)
        if re.search(r"\b" + re.escape(mot_norm) + r"\b", t):
            return False

    return True


def charger_annonces_vues():
    if os.path.exists(FICHIER_MEMOIRE):
        try:
            with open(FICHIER_MEMOIRE, "r", encoding="utf-8") as f:
                return set(json.load(f))
        except Exception:
            return set()
    return set()


def sauvegarder_annonces_vues(seen_ids):
    liste_recente = list(seen_ids)[-4000:]
    with open(FICHIER_MEMOIRE, "w", encoding="utf-8") as f:
        json.dump(liste_recente, f)


def creer_session_vinted():
    session = requests.Session(impersonate="chrome124")
    session.get(
        "https://www.vinted.fr/404",
        headers={"Accept-Language": "it-IT,it;q=0.9"},
        timeout=15
    )
    cookies_dict = session.cookies.get_dict()
    if not cookies_dict:
        session.get("https://www.vinted.fr", timeout=15)
        cookies_dict = session.cookies.get_dict()

    cookie_header = "; ".join(f"{k}={v}" for k, v in cookies_dict.items())
    return session, cookie_header


def chercher_articles(session, cookie_header, search_text):
    url = "https://api.vinted.fr/svc-catalogue/items"
    params = [
        ("page", "1"),
        ("per_page", "50"),
        ("search_text", search_text),
        ("currency", "EUR"),
        ("price_from", str(PRIX_MIN)),
        ("price_to", str(PRIX_MAX)),
        ("order", "newest_first"),
    ]

    headers = {
        "Accept": "application/json, text/plain, */*",
        "Accept-Language": "it-IT,it;q=0.9",
        "Locale": "it-IT",
        "Platform": "web",
        "X-Next-App": "marketplace-web",
        "Origin": "https://www.vinted.fr",
        "Referer": "https://www.vinted.fr/",
    }
    if cookie_header:
        headers["Cookie"] = cookie_header

    resp = session.get(url, params=params, headers=headers, timeout=15)

    if resp.status_code == 200:
        data = resp.json()
        return (
            data.get("items")
            or data.get("catalogue_items")
            or (data.get("data", {}).get("items") if isinstance(data.get("data"), dict) else None)
            or []
        )
    else:
        print(f"[!] Errore API ({resp.status_code}) sulla ricerca '{search_text}'")
        return []


def extraire_montant(valeur):
    if isinstance(valeur, dict):
        return valeur.get("amount") or valeur.get("value")
    return valeur


def extraire_attribut_vinted(item, cles_possibles, nom_attribut=None, defaut="Non specificato"):
    for cle in cles_possibles:
        val = item.get(cle)
        if isinstance(val, dict):
            texte = val.get("title") or val.get("label") or val.get("value")
            if texte:
                return texte
        elif isinstance(val, str) and val.strip():
            return val.strip()

    attributs = item.get("attributes")
    if nom_attribut and isinstance(attributs, list):
        for attr in attributs:
            if isinstance(attr, dict) and attr.get("code") == nom_attribut:
                return attr.get("value") or attr.get("title") or defaut
    return defaut


def envoyer_discord(item, label_recherche):
    titre = item.get("title") or "PlayStation 5"
    url_annonce = item.get("url") or item.get("path") or f"https://www.vinted.fr/items/{item.get('id')}"
    if str(url_annonce).startswith("/"):
        url_annonce = f"https://www.vinted.fr{url_annonce}"

    prix = extraire_montant(item.get("price")) or item.get("price_amount")
    try:
        if prix is not None and float(str(prix).replace(",", ".")) > PRIX_MAX:
            return
    except ValueError:
        pass

    prix_affiche = prix or "?"
    prix_total = (
        extraire_montant(item.get("total_item_price"))
        or extraire_montant(item.get("total_price"))
        or extraire_montant(item.get("totalPrice"))
        or item.get("total_price_amount")
    )

    etat = extraire_attribut_vinted(
        item, ["status", "condition", "status_title"], nom_attribut="status", defaut="Non specificato"
    )

    photo_url = None
    if isinstance(item.get("photo"), dict):
        photo_url = item["photo"].get("url") or item["photo"].get("full_size_url")
    elif isinstance(item.get("photos"), list) and item["photos"]:
        first_photo = item["photos"][0]
        if isinstance(first_photo, dict):
            photo_url = first_photo.get("url") or first_photo.get("full_size_url")
    elif item.get("photo_url"):
        photo_url = item.get("photo_url")

    affichage_prix = f"**{prix_affiche} €**"
    if prix_total:
        affichage_prix += f" *(~{prix_total} € con spese)*"

    embed = {
        "title": f"🎮 {titre}",
        "url": url_annonce,
        "color": 0x003791,
        "fields": [
            {"name": "💰 Prezzo", "value": affichage_prix, "inline": True},
            {"name": "✨ Condizione", "value": str(etat), "inline": True},
            {"name": "🔎 Ricerca", "value": f"`{label_recherche}`", "inline": True},
        ],
        "footer": {
            "text": f"Monitor PS5 • Max {PRIX_MAX}€ • Rilevato alle {datetime.now().strftime('%H:%M:%S')}"
        }
    }

    if photo_url:
        embed["image"] = {"url": photo_url}

    requests.post(
        DISCORD_WEBHOOK_URL,
        json={"username": "Vinted PS5 Monitor", "embeds": [embed]},
        timeout=10
    )


def main():
    if not DISCORD_WEBHOOK_URL:
        print("❌ ERRORE: il secret DISCORD_WEBHOOK_URL non è presente su GitHub!")
        return

    seen_ids = charger_annonces_vues()
    premier_lancement = (len(seen_ids) == 0)

    session, cookie_header = creer_session_vinted()
    nouveautes = 0

    for rech in RECHERCHES:
        if nouveautes >= MAX_NOTIFICHE_PER_SCAN:
            print(f"⏸️ Limite di {MAX_NOTIFICHE_PER_SCAN} notifiche raggiunto, mi fermo per evitare spam.")
            break

        items = chercher_articles(session, cookie_header, rech["search_text"])
        print(f"Scansione [{rech['label']}] -> {len(items)} annunci grezzi ricevuti da Vinted")

        for item in reversed(items):
            if nouveautes >= MAX_NOTIFICHE_PER_SCAN:
                break

            item_id = str(item.get("id", ""))
            if not item_id or item_id in seen_ids:
                continue

            titre = item.get("title", "")
            if not article_valide(titre):
                seen_ids.add(item_id)
                continue

            seen_ids.add(item_id)

            if not premier_lancement:
                print(f"✅ PlayStation 5 trovata: {titre} [{rech['label']}]")
                envoyer_discord(item, rech["label"])
                nouveautes += 1
                time.sleep(1.2)

        time.sleep(random.uniform(1.5, 3))

    sauvegarder_annonces_vues(seen_ids)
    print(f"Scansione terminata ({nouveautes} novità inviate su Discord).")


if __name__ == "__main__":
    main()
