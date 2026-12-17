import json
import os
import random
import re
import time
import unicodedata
from datetime import datetime
from curl_cffi import requests

DISCORD_WEBHOOK_URL = os.environ.get("DISCORD_WEBHOOK_URL", "")

PRIX_MIN = 2
PRIX_MAX = 8                           # Maximum 8 €
BRAND_IDS = ["12"]                     # 12 = Zara
SIZE_IDS = ["207", "208", "209"]       # S, M, L Homme
STATUS_IDS = ["6", "1", "2", "3"]      # Neuf avec/sans étiquette, Très bon état, Bon état

# Couleurs : 1 = Noir, 27 = Bleu marine, 9 = Bleu (beaucoup classent le marine en "Bleu", on filtre le bleu clair par texte)
COLOR_IDS = ["1", "27", "9"]

# Sous-catégories Homme Sweats & Pulls (79=Sweats/Pulls, 1814=Pulls col zippé, 267=Sweats, 1812=Cols roulés, 1815=Pulls hiver)
TOUS_PULLS_IDS = "79,180,267,1811,1812,1814,1815"

# Plan de recherche élargi :
# 1) Toute la sous-catégorie officielle "Pulls à col zippé" (1814) SANS mot-clé (attrape même "Pull Zara M")
# 2) Recherches courtes et souples dans toutes les langues sur l'ensemble des pulls/sweats
RECHERCHES = [
    {"label": "Rayon Cols Zippés", "search_text": "", "catalog_ids": "1814", "exiger_mot_zip": False},
    {"label": "zip", "search_text": "zip", "catalog_ids": TOUS_PULLS_IDS, "exiger_mot_zip": True},
    {"label": "zippé", "search_text": "zippé", "catalog_ids": TOUS_PULLS_IDS, "exiger_mot_zip": True},
    {"label": "quarter / half zip", "search_text": "quarter zip", "catalog_ids": TOUS_PULLS_IDS, "exiger_mot_zip": True},
    {"label": "camionneur", "search_text": "camionneur", "catalog_ids": TOUS_PULLS_IDS, "exiger_mot_zip": True},
    {"label": "NL (rits)", "search_text": "rits", "catalog_ids": TOUS_PULLS_IDS, "exiger_mot_zip": True},
    {"label": "ES (cremallera)", "search_text": "cremallera", "catalog_ids": TOUS_PULLS_IDS, "exiger_mot_zip": True},
]

# Un simple mot évoquant un zip ou col camionneur suffit désormais (beaucoup plus souple !)
INDICES_ZIP = [
    "zip", "zippe", "zipper", "camionneur", "1/4",
    "rits", "ritsje", "ritskraag",          # Néerlandais
    "cremallera",                           # Espagnol
    "cerniera",                             # Italien
    "fecho",                                # Portugais
    "reissverschluss", "troyer"             # Allemand
]

# Liste noire : bloque vestes, gilets full-zip, capuches, femmes/enfants, défauts ET toutes les couleurs hors Noir/Marine
MOTS_BANNIS = [
    # Manteaux, vestes & gilets ouverts (zip intégral)
    "parka", "manteau", "doudoune", "blouson", "veste", "bomber", "trench", "anorak",
    "coupe-vent", "coupe vent", "matelasse", "matelassee", "fourrure",
    "cardigan", "gilet", "vest", "sans manche", "sans manches", "full zip", "full-zip", "zip integral",
    "jacket", "coat", "puffer", "windbreaker", "jas", "winterjas", "zomerjas", "bodywarmer",
    "chaqueta", "abrigo", "cazadora", "chaleco", "rebeca", "giacca", "giubbotto", "cappotto",
    # Capuches et hors-catégorie
    "capuche", "hoodie", "hooded", "capuchon", "capucha", "cappuccio",
    "chemise", "surchemise", "overhemd", "camisa", "camicia",
    "pantalon", "jean", "broek", "jogging", "short", "robe", "jupe", "polo",
    # Femme & Enfant
    "femme", "woman", "women", "fille", "girl", "dames", "vrouw", "meisje", "mujer", "chica", "donna",
    "kids", "kid", "enfant", "enfants", "junior", "garcon", "bebe",
    "kinderen", "kind", "jongen", "jongens", "nino", "ninos", "bambino",
    "crop", "cropped",
    # Défauts
    "trou", "troue", "tache", "tachee", "dechire", "abime",
    "hole", "stain", "vlek", "gat", "mancha", "roto", "macchia", "buco",
    # Couleurs exclues (on ne garde QUE Noir et Bleu Marine)
    "blanc", "blanche", "white", "wit", "blanco", "bianco", "ecru", "creme", "ivoire",
    "beige", "camel", "sable", "taupe", "marron", "brun", "brown", "bruin", "marron",
    "gris", "grise", "grey", "gray", "grijs", "grigio", "anthracite",
    "bleu ciel", "bleu clair", "bleu roi", "bleu electrique", "turquoise", "cyan", "azur",
    "light blue", "sky blue", "royal blue", "lichtblauw", "helderblauw", "azul claro", "celeste", "azzurro",
    "rouge", "red", "rood", "rojo", "rosso", "bordeaux",
    "rose", "pink", "roze", "rosa",
    "jaune", "yellow", "geel", "amarillo", "giallo",
    "orange", "oranje", "naranja", "arancione",
    "vert", "green", "groen", "verde", "kaki", "khaki",
    "violet", "purple", "paars", "lila", "morado", "viola",
    "fluo", "multicolore", "multicolor", "raye", "rayures"
]

FICHIER_MEMOIRE = "seen_items.json"

def normaliser_texte(texte):
    texte = (texte or "").lower()
    texte = unicodedata.normalize("NFD", texte)
    return "".join(c for c in texte if unicodedata.category(c) != "Mn")

def article_valide(titre, exiger_mot_zip=True):
    t = normaliser_texte(titre)

    # 1. Bloquer tailles enfants en âge ou en centimètres (NL/FR/ES/IT)
    if re.search(r"\b\d{1,2}\s*(ans|jaar|jaren|anos|anni|years|yrs)\b", t):
        return False
    if re.search(r"\b(116|122|128|134|140|146|152|158|164|170)\s*(cm)?\b", t):
        return False

    # 2. Bloquer les mots interdits (vestes, gilets, capuches, autres couleurs...)
    for mot in MOTS_BANNIS:
        mot_norm = normaliser_texte(mot)
        if re.search(r"\b" + re.escape(mot_norm) + r"\b", t):
            return False

    # 3. Si on cherche hors du rayon "Pulls à col zippé", vérifier qu'il y a bien une mention de zip
    if exiger_mot_zip:
        if not any(ind in t for ind in INDICES_ZIP):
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
        headers={"Accept-Language": "fr-FR,fr;q=0.9"},
        timeout=15
    )
    cookies_dict = session.cookies.get_dict()
    if not cookies_dict:
        session.get("https://www.vinted.fr", timeout=15)
        cookies_dict = session.cookies.get_dict()

    cookie_header = "; ".join(f"{k}={v}" for k, v in cookies_dict.items())
    return session, cookie_header

def chercher_articles(session, cookie_header, search_text, catalog_ids):
    # On interroge d'abord la nouvelle passerelle, avec repli automatique si besoin
    url = "https://api.vinted.fr/svc-catalogue/items"
    params = [
        ("page", "1"),
        ("per_page", "50"),
        ("search_text", search_text),
        ("currency", "EUR"),
        ("price_from", str(PRIX_MIN)),
        ("price_to", str(PRIX_MAX)),
        ("order", "newest_first"),
        ("catalog_ids", catalog_ids),
        ("color_ids", ",".join(COLOR_IDS)),
        ("attribute_ids[brand]", ",".join(BRAND_IDS)),
        ("attribute_ids[size]", ",".join(SIZE_IDS)),
        ("attribute_ids[status]", ",".join(STATUS_IDS)),
        ("attribute_ids[color]", ",".join(COLOR_IDS)),
    ]
    # Doublon format tableau pour compatibilité totale entre endpoints Vinted
    for b in BRAND_IDS:
        params.append(("brand_ids[]", b))
    for s in SIZE_IDS:
        params.append(("size_ids[]", s))
    for st in STATUS_IDS:
        params.append(("status_ids[]", st))
    for c in COLOR_IDS:
        params.append(("color_ids[]", c))

    headers = {
        "Accept": "application/json, text/plain, */*",
        "Accept-Language": "fr-FR,fr;q=0.9",
        "Locale": "fr-FR",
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
        items = (
            data.get("items")
            or data.get("catalogue_items")
            or (data.get("data", {}).get("items") if isinstance(data.get("data"), dict) else None)
            or []
        )
        return items
    else:
        print(f"[!] Erreur API ({resp.status_code}) sur '{search_text or 'cat_1814'}'")
        return []

def extraire_montant(valeur):
    if isinstance(valeur, dict):
        return valeur.get("amount") or valeur.get("value")
    return valeur

def extraire_attribut_vinted(item, cles_possibles, nom_attribut=None, defaut="Non précisé"):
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

def couleur_autorisee(couleur_extraite):
    """Sécurité supplémentaire si Vinted retourne l'attribut couleur de l'annonce."""
    if not couleur_extraite or "Noir / Bleu marine" in couleur_extraite:
        return True
    c = normaliser_texte(couleur_extraite)
    couleurs_ok = ["noir", "black", "zwart", "negro", "nero", "marine", "navy", "bleu", "blue", "blauw", "azul", "blu"]
    couleurs_ko = ["ciel", "clair", "turquoise", "electrique", "roi", "blanc", "gris", "beige", "vert", "rouge", "rose", "jaune", "marron"]
    if any(ko in c for ko in couleurs_ko):
        return False
    return any(ok in c for ok in couleurs_ok)

def envoyer_discord(item, label_recherche):
    titre = item.get("title") or "Quarter-zip Zara"
    url_annonce = item.get("url") or item.get("path") or f"https://www.vinted.fr/items/{item.get('id')}"
    if str(url_annonce).startswith("/"):
        url_annonce = f"https://www.vinted.fr{url_annonce}"

    prix = extraire_montant(item.get("price")) or item.get("price_amount")
    try:
        if prix is not None and float(str(prix).replace(",", ".")) > PRIX_MAX:
            return
    except ValueError:
        pass

    couleur = extraire_attribut_vinted(
        item, ["color", "color1"], nom_attribut="color", defaut="Noir / Bleu marine"
    )
    if not couleur_autorisee(couleur):
        return

    prix_affiche = prix or "?"
    prix_total = (
        extraire_montant(item.get("total_item_price"))
        or extraire_montant(item.get("total_price"))
        or extraire_montant(item.get("totalPrice"))
        or item.get("total_price_amount")
    )

    taille = extraire_attribut_vinted(
        item, ["size_title", "size", "item_box_size"], nom_attribut="size", defaut="S / M / L"
    )
    etat = extraire_attribut_vinted(
        item, ["status", "condition", "status_title"], nom_attribut="status", defaut="Bon / Très bon état"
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
        affichage_prix += f" *(~{prix_total} € avec frais)*"

    embed = {
        "title": f"👕 {titre}",
        "url": url_annonce,
        "color": 0x111827,  # Couleur sombre Noir/Marine
        "fields": [
            {"name": "💰 Prix", "value": affichage_prix, "inline": True},
            {"name": "📏 Taille", "value": str(taille), "inline": True},
            {"name": "✨ État", "value": str(etat), "inline": True},
            {"name": "🎨 Couleur", "value": str(couleur), "inline": True},
            {"name": "🔎 Canal", "value": f"`{label_recherche}`", "inline": True},
        ],
        "footer": {
            "text": f"Zara Noir & Marine (Max {PRIX_MAX}€) • Détecté à {datetime.now().strftime('%H:%M:%S')}"
        }
    }

    if photo_url:
        embed["image"] = {"url": photo_url}

    requests.post(
        DISCORD_WEBHOOK_URL,
        json={"username": "Vinted Zara Cloud", "embeds": [embed]},
        timeout=10
    )

def main():
    if not DISCORD_WEBHOOK_URL:
        print("❌ ERREUR : Le secret DISCORD_WEBHOOK_URL est introuvable dans GitHub !")
        return

    seen_ids = charger_annonces_vues()
    premier_lancement = (len(seen_ids) == 0)

    session, cookie_header = creer_session_vinted()
    nouveautes = 0

    for rech in RECHERCHES:
        items = chercher_articles(session, cookie_header, rech["search_text"], rech["catalog_ids"])
        print(f"Scan [{rech['label']}] -> {len(items)} articles bruts reçus de Vinted")

        for item in reversed(items):
            item_id = str(item.get("id", ""))
            if not item_id or item_id in seen_ids:
                continue

            titre = item.get("title", "")
            # Important : on vérifie d'abord la validité avant d'envoyer
            if not article_valide(titre, exiger_mot_zip=rech["exiger_mot_zip"]):
                seen_ids.add(item_id)
                continue

            seen_ids.add(item_id)

            if not premier_lancement:
                print(f"✅ Quarter-zip Noir/Marine trouvé : {titre} [{rech['label']}]")
                envoyer_discord(item, rech["label"])
                nouveautes += 1
                time.sleep(1.2)

        time.sleep(random.uniform(1.5, 3))

    sauvegarder_annonces_vues(seen_ids)
    print(f"Scan terminé ({nouveautes} nouveauté(s) envoyée(s) sur Discord).")

if __name__ == "__main__":
    main()
