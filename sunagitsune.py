"""
Relais sunagitsunedt.com -> Discord, lancé régulièrement par GitHub Actions.

Le site est une appli JavaScript : on l'ouvre donc dans un vrai navigateur (Playwright),
on lit les sections suivies, puis on envoie sur Discord ce qui n'a pas encore été posté.
Les éléments déjà postés sont mémorisés dans state.json.
"""

import hashlib
import re
from datetime import datetime
from zoneinfo import ZoneInfo
import json
import os
import sys
import time
from pathlib import Path

import requests
from playwright.sync_api import sync_playwright

# ======================= RÉGLAGES =======================
SITE = "https://sunagitsunedt.com"
BOT_NAME = "NT Mouss"

POST_TELEGRAM = True      # posts du canal Telegram CTDT Breaking News (dans le salon des news)
TELEGRAM_CHANNEL = "CTDTBreakingNews"
TELEGRAM_URL = ""  # (laisser vide)
# Tri des messages Telegram : True = posté, False = ignoré
TG_ANNONCES = True        # annonces officielles : bannières, events, maintenance… ("[Upcoming] … From 24 Dec 16:00 JST")
TG_LEAKS = True           # leaks en images (captures avec peu ou pas de texte)
TG_AVIS = False           # avis / remarques de l'admin sans annonce ("tomorrow would be a great chance…", notes)
TG_TRANSFERES = False     # messages transférés depuis d'autres canaux (manga, pubs…)
TG_PUBS = False           # pubs : ventes de comptes, WhatsApp, numéros de téléphone, prix…
POST_NEWS = True          # actus du jeu (page News)
POST_EVENTS = True        # events (page Events)
POST_NEW_UNITS = True     # nouveaux persos (page Units)
POST_REWORKS = True       # persos retravaillés / ajustés (filtre "Reworked" de la page Units)
POST_COMING_SOON = True   # persos à venir ("Coming Soon" de la page Units)
BATCH_SIZE = 10           # au-delà de 10 reworks d'un coup : un seul message récapitulatif (les nouveaux persos restent un par un)
POST_RATE_UP = True       # actus de recrutement : ajouter la photo des persos en rate up (page de l'annonce)
LANGUE = "FR"             # langue des images et des titres postés : "FR" ou "EN"
POST_UNIT_SHEET = True    # pour les persos : capture de leur fiche (page UnitDetails) au lieu de la petite carte

# Catégories d'actus à ignorer, par ex. {"Shop", "Maintenance"}
SKIP_NEWS_CATEGORIES: set[str] = set()
# ========================================================

WEBHOOK = os.environ.get("DISCORD_WEBHOOK_URL", "")
# Salon "bannières en cours" (un webhook à part) : le bot y poste les bannières et supprime celles qui sont finies
WEBHOOK_BANNIERES = os.environ.get("DISCORD_WEBHOOK_BANNIERES", "")
BANNIERES_PAYANTES = False  # False : les bannières payantes ne sont pas affichées dans le salon des bannières
BANNIERE_ESSAIS = 24  # bannière postée sans joueurs en vedette : on réessaie à chaque passage (24 x 30 min = 12 h)
TEST_MODE = os.environ.get("TEST_MODE", "").lower() == "true"
STATE_FILE = Path(__file__).with_name("state.json")
KEEP_IDS = 1000
MAX_NEW_PER_RUN = 40
MAX_NEW = {"reworks": 150, "units": 60}  # au-delà, on suppose un changement du site et on ne poste pas
COLORS = {
    "Transfers": 0xF1C40F, "Events": 0x3498DB, "Important": 0xE74C3C,
    "Shop": 0x9B59B6, "Maintenance": 0x95A5A6, "Update": 0x2ECC71,
}

# ---------- Lecture du site (JavaScript exécuté dans la page) ----------

NEWS_JS = r"""
() => [...document.querySelectorAll('main h3')].map((h3, idx) => {
  const box = h3.closest('button, [role=button], li, article') || h3.parentElement.parentElement;
  box.setAttribute('data-relay-news', String(idx));
  const text = box.innerText || '';
  const date = (text.match(/\d{2}\.\d{2}\.\d{2}(?!\d)/) || [''])[0];
  const period = (text.match(/\d{4}\/\d{2}\/\d{2} \d{2}:\d{2} JST(?:\s*～\s*\d{4}\/\d{2}\/\d{2} \d{2}:\d{2} JST)?/) || [''])[0];
  const prev = h3.previousElementSibling;
  const category = prev ? prev.innerText.trim() : '';
  const subs = [...box.querySelectorAll('button, [role=button]')]
      .filter(b => b !== box && !b.querySelector('h3'))
      .map(b => b.innerText.trim()).filter(Boolean);
  const img = [...box.querySelectorAll('img')].find(i => i.src && i.src.startsWith('http'));
  const hasBanner = [...box.querySelectorAll('img')].some(i => i.getBoundingClientRect().width > 250);
  return {idx, title: h3.innerText.trim(), category, date, period, subs, hasBanner,
          image: hasBanner && img ? img.src : null};
})
"""

UNITS_JS = r"""
() => {
  const WEEKDAY = /^\s*(\d{1,2})\s*\n?\s*(Mon|Tue|Wed|Thu|Fri|Sat|Sun)/i;
  const clean = s => (s || '').trim();
  // Persos "Coming Soon" (cartes sans lien, avec une image nommée)
  const coming = [];
  const csH2 = [...document.querySelectorAll('main h2')].find(h => /^coming soon/i.test(clean(h.innerText)));
  if (csH2) {
    let sec = csH2;
    for (let i = 0; i < 6 && sec && !sec.querySelector('img[alt]:not([alt=""])'); i++) sec = sec.parentElement;
    if (sec) sec.setAttribute('data-relay-soon-block', '1');
    if (sec) for (const img of sec.querySelectorAll('img[alt]:not([alt=""])')) {
      let card = img;
      for (let i = 0; i < 5 && card && !card.querySelector('p'); i++) card = card.parentElement;
      const ps = card ? [...card.querySelectorAll('p')].map(p => clean(p.textContent)).filter(Boolean) : [];
      if (card) card.setAttribute('data-relay-soon', String(coming.length));
      const name = clean(img.alt);
      const title = ps.find(p => p !== name) || '';
      coming.push({idx: coming.length, id: 'soon|' + name + '|' + title, name, title, url: null,
                   image: img.src && img.src.startsWith('http') ? img.src : null, date: '', tag: 'Coming Soon'});
    }
  }
  // Liste des persos, groupés par jour (en-tête "24 / Thu / New" ou "Rework")
  const list = [];
  for (const a of document.querySelectorAll('main a[href*="UnitDetails"]')) {
    let group = a, header = null;
    for (let i = 0; i < 5 && group; i++) {
      group = group.parentElement;
      const first = group && group.firstElementChild;
      if (first && !first.contains(a) && WEEKDAY.test(first.innerText || '')) { header = first; break; }
    }
    let month = '';
    for (let el = group; el && !month; el = el.parentElement) {
      const h2 = el.querySelector(':scope > * h2, :scope > h2');
      if (h2 && /\d{4}/.test(h2.innerText)) month = clean(h2.innerText);
    }
    const hl = header ? header.innerText.split('\n').map(clean).filter(Boolean) : [];
    const day = hl[0] || '';
    const tag = hl.find(t => /^(new|rework)/i.test(t)) || '';
    const gkey = header ? (day + ' ' + month).trim() : '';
    if (header) group.setAttribute('data-relay-day', gkey);
    let lines = [...a.querySelectorAll('p')].map(p => clean(p.textContent)).filter(Boolean);
    if (!lines.length) lines = (a.innerText || '').split('\n').map(clean).filter(s => s.length > 3);
    if (!lines.length) lines = [...a.querySelectorAll('img[alt]')].map(i => clean(i.alt)).filter(Boolean);
    lines = lines.filter((l, i) => l !== lines[i - 1]);
    const img = [...a.querySelectorAll('img')].find(i => i.src && i.src.startsWith('http'));
    const uid = (a.href.match(/id=([^&]+)/) || [, a.href])[1];
    list.push({uid, name: lines[0] || clean(a.getAttribute('aria-label') || a.title || ''),
               title: lines[1] || '', url: a.href, image: img ? img.src : null,
               date: [day, month].filter(Boolean).join(' '), tag, gkey});
  }
  return {coming, list};
}
"""

EVENTS_JS = r"""
() => [...document.querySelectorAll('main h3')].map((h3, idx) => {
  const clean = s => (s || '').trim();
  let card = h3.closest('a');
  if (!card) {
    card = h3;
    for (let i = 0; i < 5 && card.parentElement; i++) {
      card = card.parentElement;
      if (card.querySelector('img') || /[AP]M/.test(card.innerText)) { if (card.querySelector('img')) break; }
    }
  }
  const text = card.innerText || '';
  const dates = text.match(/[A-Z][a-z]{2} \d{1,2}, \d{1,2}:\d{2} ?[AP]M/g) || [];
  let section = '';
  for (let el = card; el && !section; el = el.parentElement) {
    const h2 = el.querySelector('h2');
    if (h2) section = clean(h2.innerText);
  }
  const prev = h3.previousElementSibling;
  const category = clean(prev && prev.tagName === 'P' ? prev.innerText : '') || 'Event';
  const img = [...card.querySelectorAll('img')].find(i => i.src && i.src.startsWith('http'));
  const url = card.tagName === 'A' ? card.href : null;
  return {idx, id: url || ('ev|' + clean(h3.innerText) + '|' + (dates[0] || '')),
          title: clean(h3.innerText), category, start: dates[0] || '', end: dates[1] || '',
          section, url, image: img ? img.src : null};
})
"""


# ---------- Construction des messages Discord ----------

def news_id(n):
    raw = f"{n['date']}|{n['category'].upper()}|{n['title']}|{n['period']}"
    return hashlib.sha1(raw.encode()).hexdigest()[:16]


def news_embed(n):
    desc = []
    if n["period"]:
        desc.append(f"🗓️ {n['period']}")
    for s in n["subs"][:8]:
        desc.append(f"• {s}")
    e = {
        "author": {"name": f"📰 {n.get('category_show') or n['category'].title() or 'News'}"},
        "title": n["title"][:256],
        "url": f"{SITE}/News",
        "description": "\n".join(desc)[:4000],
        "color": COLORS.get(n.get("category_en", n["category"]).title(), 0x5865F2),
        "footer": {"text": f"sunagitsunedt.com · {n['date']}"},
    }
    if n.get("image"):
        e["image"] = {"url": n["image"]}
    return e


UNIT_STYLE = {
    "units":   ("🆕 Nouveau perso", 0x2ECC71),
    "reworks": ("🔧 Perso retravaillé (rework)", 0x1ABC9C),
    "coming":  ("🔜 Bientôt disponible", 0xE67E22),
}


def unit_embed(u, kind):
    label, color = UNIT_STYLE[kind]
    desc = u["title"] + (f"\n🗓️ Sortie : {fr_month_date(u['date'])}" if u.get("date") else "")
    e = {
        "author": {"name": label},
        "title": (u["name"] or "Perso")[:256],
        "description": desc[:4000],
        "color": color,
        "footer": {"text": "sunagitsunedt.com"},
    }
    if u.get("url"):
        e["url"] = u["url"]
    if u.get("image") and kind == "coming":  # en liste compacte, l'image des persos n'est que le fond
        e["image"] = {"url": u["image"]}
    return e


def event_embed(ev):
    desc = []
    if ev["start"]:
        desc.append(f"▶️ Début : {fr_event_date(ev['start'])}")
    if ev["end"]:
        desc.append(f"⏹️ Fin : {fr_event_date(ev['end'])}")
    if ev["section"]:
        desc.append(f"📌 {ev['section']}")
    e = {
        "author": {"name": f"🏆 {ev.get('category_show') or ev['category'].title()}"},
        "title": ev["title"][:256],
        "url": ev["url"] or f"{SITE}/Events",
        "description": "\n".join(desc),
        "color": 0x3498DB,
        "footer": {"text": "sunagitsunedt.com · heures de Paris"},
    }
    if ev.get("image"):
        e["image"] = {"url": ev["image"]}
    return e


def build_message(embed, pngs=None, thumb=None):
    """Prépare la carte Discord + la liste des fichiers images à joindre."""
    if isinstance(pngs, bytes):
        pngs = [pngs]
    pngs = [p for p in (pngs or []) if p][:9]
    embeds = [dict(embed)]
    names = []
    if pngs:
        embeds[0].pop("thumbnail", None)
        names = [f"image{k}.jpg" if p[:2] == b"\xff\xd8" else f"image{k}.png" for k, p in enumerate(pngs)]
        embeds[0]["image"] = {"url": f"attachment://{names[0]}"}
        for k in range(1, len(pngs)):  # images supplémentaires sous la carte principale
            embeds.append({"color": embed.get("color", 0x5865F2), "image": {"url": f"attachment://{names[k]}"}})
    uploads = list(zip(names, pngs))
    if thumb:
        embeds[0]["thumbnail"] = {"url": "attachment://vignette.png"}
        uploads.append(("vignette.png", thumb))
    return {"embeds": embeds, "allowed_mentions": {"parse": []}}, uploads


def multipart(payload, uploads):
    files = {"payload_json": (None, json.dumps(payload), "application/json")}
    for k, (name, p) in enumerate(uploads):
        files[f"files[{k}]"] = (name, p, "image/jpeg" if name.endswith(".jpg") else "image/png")
    return files


def post_one(embed, pngs=None, thumb=None, webhook=None):
    """Envoie une carte sur Discord. pngs = une capture ou une liste de captures (max 10).
    thumb = petite image affichée en haut à droite de la carte."""
    payload, uploads = build_message(embed, pngs, thumb)
    payload["username"] = BOT_NAME
    for _ in range(5):
        if uploads:
            r = requests.post((webhook or WEBHOOK) + "?wait=true", timeout=90, files=multipart(payload, uploads))
        else:
            r = requests.post((webhook or WEBHOOK) + "?wait=true", json=payload, timeout=30)
        if r.status_code == 429:
            time.sleep(float(r.json().get("retry_after", 2)) + 0.5)
            continue
        if r.status_code >= 400:
            print(f"  Erreur Discord {r.status_code} : {r.text[:300]}")
            return False
        time.sleep(1)
        try:
            return r.json().get("id") or True  # identifiant du message posté
        except ValueError:
            return True
    return False


def edit_message(webhook, message_id, embed, pngs=None) -> bool:
    """Remplace le contenu d'un message déjà posté (même place dans le salon). True si réussi."""
    payload, uploads = build_message(embed, pngs)
    payload["attachments"] = [{"id": k, "filename": name} for k, (name, _) in enumerate(uploads)]
    for _ in range(5):
        r = requests.patch(f"{webhook}/messages/{message_id}", timeout=90, files=multipart(payload, uploads))
        if r.status_code == 429:
            time.sleep(float(r.json().get("retry_after", 2)) + 0.5)
            continue
        if r.status_code >= 400:
            print(f"  Modification impossible {r.status_code} : {r.text[:200]}")
            return False
        time.sleep(1)
        return True
    return False


def get_message(webhook, message_id):
    """Relit un message posté par ce webhook. Renvoie le message, 'gone' s'il a été supprimé, None si erreur."""
    for _ in range(3):
        try:
            r = requests.get(f"{webhook}/messages/{message_id}", timeout=30)
        except requests.RequestException:
            return None
        if r.status_code == 429:
            time.sleep(float(r.json().get("retry_after", 2)) + 0.5)
            continue
        if r.status_code == 404:
            return "gone"
        if r.status_code >= 400:
            return None
        try:
            return r.json()
        except ValueError:
            return None
    return None


def delete_message(webhook, message_id) -> bool:
    """Supprime un message posté par ce webhook. True si supprimé (ou déjà disparu)."""
    for _ in range(5):
        r = requests.delete(f"{webhook}/messages/{message_id}", timeout=30)
        if r.status_code == 429:
            time.sleep(float(r.json().get("retry_after", 2)) + 0.5)
            continue
        if r.status_code in (200, 204, 404):  # 404 : déjà supprimé à la main
            time.sleep(1)
            return True
        print(f"  Suppression impossible {r.status_code} : {r.text[:200]}")
        return False
    return False


HERO_JS = r"""
() => {
  const h1 = document.querySelector('main h1');
  if (!h1) return null;
  const name = h1.textContent.trim();
  let hero = h1;
  while (hero.parentElement && hero.parentElement.tagName !== 'MAIN') {
    hero = hero.parentElement;
    const hasCard = [...hero.querySelectorAll('img[alt]')].some(i => i.alt.trim() === name);
    if (hasCard && /overall power|puissance totale/i.test(hero.innerText)) break;
  }
  hero.setAttribute('data-relay-hero', '1');
  const t = hero.innerText.replace(/\s+/g, ' ');
  const power = (t.match(/(?:overall power|puissance totale).*?(\d{1,3}(?:,\d{3})+|\d{1,3}(?:[\s\u202f\u00a0]\d{3})+)/i) || [])[1] || '';
  const rank = (t.match(/(?:global rank|rang global)\s*#\s*(\d+)\s*\/\s*(\d[\d,\s\u202f\u00a0]*\d)/i) || []);
  const top = (t.match(/top\s*\d+\s*%/i) || [''])[0];
  return {name, power, rank: rank[1] ? `#${rank[1]} / ${rank[2]}` : '', top};
}
"""


SECTIONS_JS = r"""
() => {
  const txt = el => (el.innerText || '').trim();
  const found = {};
  // Attaques : le panneau de l'onglet "Equipped" (liste des techniques avec leur puissance)
  const tab = [...document.querySelectorAll('main button, main [role=button], main [role=tab]')].find(b => /^(equipped|équipé)/i.test(txt(b)));
  if (tab) {
    let el = tab;
    while (el.parentElement && el.parentElement.tagName !== 'MAIN') {
      el = el.parentElement;
      const skills = [...el.querySelectorAll('button, [role=button]')].filter(b => /(\bMM\b|PUISS)/.test(txt(b)) && b !== tab);
      if (skills.length >= 2) { el.setAttribute('data-relay-skills', '1'); found.skills = true; break; }
    }
  }
  // Kit : colonne avec "Stat Buffs" + "Gameplay Effects"
  const h2 = [...document.querySelectorAll('main h2')].find(h => /gameplay effects|effets en match/i.test(txt(h)));
  if (h2) {
    let el = h2, best = null;
    while (el.parentElement && el.parentElement.tagName !== 'MAIN') {
      el = el.parentElement;
      if ([...el.querySelectorAll('button, [role=button], [role=tab]')].some(b => /^(stat buffs|bonus de param)/i.test(txt(b)))) { best = el; break; }
    }
    if (!best) { // pas de bonus de stats : on prend juste le bloc "Gameplay Effects"
      el = h2;
      for (let i = 0; i < 3 && el.parentElement; i++) el = el.parentElement;
      best = el;
    }
    best.setAttribute('data-relay-kit', '1'); found.kit = true;
  }
  return found;
}
"""


EXPAND_JS = """
el => {
  // 1) les barres collées (sticky / fixed) recouvrent le bas de la capture : on les cache
  for (const d of document.querySelectorAll('body *')) {
    const pos = getComputedStyle(d).position;
    if (pos !== 'fixed' && pos !== 'sticky') continue;
    if (d.contains(el)) { d.style.position = 'static'; d.setAttribute('data-relay-moved', '1'); }
    else if (!el.contains(d)) { d.style.visibility = 'hidden'; d.setAttribute('data-relay-moved', '1'); }
  }
  // 2) on déplie les zones à défilement (plusieurs passes : déplier l'une agrandit l'autre)
  for (let pass = 0; pass < 4; pass++) {
    let changed = false;
    for (const d of [el, ...el.querySelectorAll('*')]) {
      const cs = getComputedStyle(d);
      if (d.scrollHeight > d.clientHeight + 2 && /(auto|scroll|hidden|overlay)/.test(cs.overflowY + ' ' + cs.overflow)) {
        d.style.maxHeight = 'none'; d.style.height = 'auto'; d.style.overflow = 'visible';
        changed = true;
      }
    }
    for (let a = el.parentElement; a && a !== document.body; a = a.parentElement) {
      const cs = getComputedStyle(a);
      if (cs.maxHeight !== 'none' || /(auto|scroll|hidden)/.test(cs.overflowY)) {
        a.style.maxHeight = 'none'; a.style.overflow = 'visible';
      }
    }
    if (!changed) break;
  }
}
"""


WAIT_IMAGES_JS = """
el => Promise.all([...el.querySelectorAll('img')].map(i => i.complete ? 1 :
    new Promise(r => { i.addEventListener('load', r); i.addEventListener('error', r); setTimeout(r, 6000); })))
"""


def snapshot(page, locator) -> bytes | None:
    """Capture d'écran d'un élément de la page (bannière, carte de perso…)."""
    size = page.viewport_size
    try:
        if locator.count() == 0:
            return None
        el = locator.first
        el.scroll_into_view_if_needed(timeout=10000)
        el.evaluate(EXPAND_JS)
        # Fenêtre très haute le temps de la photo : tout l'élément est "à l'écran", donc les
        # effets qui n'apparaissent (en animation) qu'une fois visibles s'affichent tous.
        h = el.evaluate("e => Math.ceil(e.getBoundingClientRect().height)")
        page.set_viewport_size({"width": size["width"], "height": min(max(size["height"], h + 400), 8000)})
        el.evaluate("e => e.scrollIntoView({block: 'center'})")
        page.mouse.wheel(0, 1)  # petit défilement pour réveiller les animations "à l'apparition"
        page.wait_for_timeout(1800)
        el.evaluate(WAIT_IMAGES_JS)
        page.wait_for_timeout(500)
        png = el.screenshot(timeout=20000, animations="disabled")
        return png if len(png) < 9 * 1024 * 1024 else None
    except Exception as ex:  # pas de capture : on postera sans
        print(f"  capture impossible ({ex.__class__.__name__})")
        return None
    finally:
        try:
            page.set_viewport_size(size)
        except Exception:
            pass


LANG_NAMES = {"FR": "Français", "EN": "English"}
LANG_BUTTON = re.compile(r"^\s*(EN|FR|JA|ES|AR|ID|ZH)\s*$")


def set_lang(page, code):
    """Change la langue du site (le texte change, la page et ses repères restent)."""
    try:
        # on remet les barres cachées pendant les captures (le bouton de langue est dedans)
        page.evaluate("""() => document.querySelectorAll('[data-relay-moved]').forEach(d => {
            d.style.visibility = ''; d.style.position = ''; d.removeAttribute('data-relay-moved'); })""")
        btn = page.get_by_role("button").filter(has_text=LANG_BUTTON).first
        if btn.count() == 0 or btn.inner_text().strip().upper() == code:
            return
        btn.click()
        page.get_by_role("button", name=re.compile(LANG_NAMES[code])).first.click(timeout=5000)
        page.wait_for_timeout(2500)
    except Exception as ex:
        print(f"  changement de langue impossible ({ex.__class__.__name__})")


def to_display_lang(page):
    if LANGUE == "FR":
        set_lang(page, "FR")


def back_to_english(page):
    if LANGUE == "FR":
        set_lang(page, "EN")  # le site mémorise la langue : on remet l'anglais pour la détection


MONTHS_FR = ["janvier", "février", "mars", "avril", "mai", "juin", "juillet", "août",
             "septembre", "octobre", "novembre", "décembre"]
MONTHS_EN = ["January", "February", "March", "April", "May", "June", "July", "August",
             "September", "October", "November", "December"]


def fr_month_date(text):
    """'1 January 2027' -> '1 janvier 2027'"""
    if LANGUE != "FR" or not text:
        return text
    for en, fr in zip(MONTHS_EN, MONTHS_FR):
        text = text.replace(en, fr)
    return text


def fr_event_date(text):
    """'Dec 17, 08:00 AM' -> '17 décembre à 08h00'"""
    if LANGUE != "FR" or not text:
        return text
    try:
        d = datetime.strptime(text.replace("\u202f", " "), "%b %d, %I:%M %p")
        return f"{d.day} {MONTHS_FR[d.month - 1]} à {d.hour:02d}h{d.minute:02d}"
    except ValueError:
        return text


CARD_RECT_JS = r"""
a => {
  a.scrollIntoView({block: 'center'});
  let group = a, header = null;
  for (let i = 0; i < 5 && group.parentElement; i++) {
    group = group.parentElement;
    const first = group.firstElementChild;
    if (first && !first.contains(a) && /^\s*\d{1,2}\b/.test(first.innerText || '')) { header = first; break; }
  }
  const r = a.getBoundingClientRect();
  let x1 = r.left, y1 = r.top, x2 = r.right, y2 = r.bottom;
  if (header) {  // on ajoute le jour au-dessus de la carte
    const h = header.getBoundingClientRect();
    const hx = Math.max(h.left, r.left - 40);
    x1 = Math.min(x1, hx); y1 = Math.min(y1, h.top);
    x2 = Math.max(x2, Math.min(h.right, hx + Math.max(r.width, 80)));
  }
  const pad = 4;
  return {x: Math.max(0, x1 - pad), y: Math.max(0, y1 - pad), width: x2 - x1 + 2 * pad, height: y2 - y1 + 2 * pad};
}
"""


def card_thumb(page, uid):
    """Petite carte du perso telle qu'elle apparaît dans la liste Units (vue compacte)."""
    try:
        loc = page.locator(f'main a[href*="id={uid}"]').first
        if loc.count() == 0:
            return None
        rect = loc.evaluate(CARD_RECT_JS)
        page.wait_for_timeout(700)
        loc.evaluate(WAIT_IMAGES_JS)
        rect = loc.evaluate(CARD_RECT_JS)
        if rect["width"] < 10 or rect["height"] < 10:
            return None
        return page.screenshot(clip=rect)
    except Exception as ex:
        print(f"  vignette impossible ({ex.__class__.__name__})")
        return None


RATEUP_JS = r"""
() => {
  const label = [...document.querySelectorAll('main *')].find(e =>
      e.children.length === 0 && /featured|vedette/i.test(e.textContent || ''));
  if (!label) return null;
  let el = label;
  while (el.parentElement && el.parentElement.tagName !== 'MAIN' && !el.querySelector('a[href*="UnitDetails"]'))
    el = el.parentElement;
  if (!el.querySelector('a[href*="UnitDetails"]')) return null;
  el.setAttribute('data-relay-rateup', '1');
  const names = [...el.querySelectorAll('a[href*="UnitDetails"]')].map(a => {
    const ps = [...a.querySelectorAll('p')].map(p => p.textContent.trim()).filter(Boolean);
    return ps[0] || '';
  }).filter(Boolean);
  return {names};
}
"""


NOTICE_JS = r"""
() => {
  const art = document.querySelector('main article');
  if (!art) return null;
  const images = [];
  const md = node => {
    if (node.nodeType === 3) return node.textContent.replace(/\s+/g, ' ');
    if (node.nodeType !== 1) return '';
    const t = node.tagName.toLowerCase();
    if (t === 'img') {
      if (node.src && node.src.startsWith('http') && node.getBoundingClientRect().width > 120) images.push(node.src);
      return '';
    }
    if (t === 'br') return '\n';
    if (t === 'hr') return '\n';
    if (t === 'tr') return [...node.children].map(c => md(c).trim()).filter(Boolean).join(' | ') + '\n';
    const inner = [...node.childNodes].map(md).join('');
    if (/^h[1-6]$/.test(t)) return inner.trim() ? `\n**${inner.trim()}**\n` : '';
    if (t === 'li') return `• ${inner.trim().replace(/^・\s*/, '')}\n`;
    if (t === 'b' || t === 'strong') return inner.trim() ? `**${inner.trim()}** ` : '';
    if (t === 'a') { const h = node.getAttribute('href') || ''; return h.startsWith('http') && inner.trim() ? `[${inner.trim()}](${h})` : inner; }
    if (['p', 'div', 'ul', 'ol', 'section', 'table', 'tbody', 'blockquote'].includes(t)) return inner.trim() ? inner.trim() + '\n' : '';
    return inner;
  };
  // le 1er bloc de l'article = titre + dates (déjà dans la carte) : on le saute
  const blocks = [...art.children].slice(art.children.length > 1 ? 1 : 0);
  let text = blocks.map(md).join('\n');
  text = text.split('\n').map(l => l.trim()).join('\n').replace(/\n{3,}/g, '\n\n').trim();
  return {text, images};
}
"""


def open_notice(page, idx, recruitment):
    """Ouvre l'annonce n°idx de la page News (en français).
    Renvoie {url, text, images, rate_png, names}."""
    out = {"url": None, "text": "", "images": [], "rate_png": None, "names": []}
    try:
        page.goto(f"{SITE}/News", wait_until="domcontentloaded", timeout=60000)
        page.wait_for_selector("main h3", timeout=60000)
        page.wait_for_timeout(3000)
        page.evaluate(NEWS_JS)  # repère à nouveau les actus (même ordre)
        page.locator(f'[data-relay-news="{idx}"]').first.click()
        page.wait_for_url(re.compile(r"notice="), timeout=15000)
        page.wait_for_timeout(3500)
        out["url"] = page.url
        if recruitment and POST_RATE_UP:
            info = page.evaluate(RATEUP_JS)
            if info:
                out["rate_png"] = snapshot(page, page.locator('[data-relay-rateup="1"]'))
                out["names"] = info["names"]
        else:
            info = page.evaluate(NOTICE_JS) or {}
            out["text"], out["images"] = info.get("text", ""), info.get("images", [])
    except Exception as ex:
        print(f"  annonce illisible ({ex.__class__.__name__})")
    return out


NOTICE_MAX = 1800  # longueur max du texte de l'annonce recopié dans la carte


TRANSFERS_JS = r"""
() => [...document.querySelectorAll('main article')].map(a => {
  const link = a.querySelector('a[href*="TransferDetails"]');
  if (!link) return null;
  const id = (link.href.match(/id=([^&]+)/) || [])[1];
  const ps = [...a.querySelectorAll('p')].map(p => p.textContent.trim());
  const dates = ps.filter(t => /^[A-Z][a-z]{2} \d{1,2}, \d{4}$/.test(t));
  const times = ps.filter(t => /^\d{1,2}:\d{2}\s?[AP]M$/i.test(t));
  const kind = ((a.innerText || '').match(/\b(Paid|Free|Payant|Gratuit)\b/i) || [''])[0];
  return {id, url: link.href, kind,
          start: dates[0] && times[0] ? dates[0] + ' ' + times[0] : '',
          end: dates[1] && times[1] ? dates[1] + ' ' + times[1] : ''};
}).filter(b => b && b.id)
"""

FEATURED_JS = r"""
() => {
  const main = document.querySelector('main');
  const out = {banner: null, featured: null, players: []};
  const page = r => ({x: Math.max(0, r.left + scrollX), y: Math.max(0, r.top + scrollY), width: r.width, height: r.height});
  const hit = (a, b) => a.left < b.right && a.right > b.left && a.top < b.bottom && a.bottom > b.top;

  // 1) Joueurs en vedette : tous les liens de persos entre le titre "Joueurs en vedette" et le titre suivant
  let h2 = null; const links = [];
  for (const el of main.querySelectorAll('h2, a[href*="UnitDetails"]')) {
    if (el.tagName === 'H2') {
      if (h2) break;
      if (/featured|vedette/i.test(el.textContent || '')) h2 = el;
    } else if (h2) links.push(el);
  }
  if (h2 && links.length) {
    let r = h2.getBoundingClientRect();
    let L = r.left, T = r.top, R = r.right, B = r.bottom;
    for (const a of links) {
      const item = a.parentElement;
      const ir = item.getBoundingClientRect();
      L = Math.min(L, ir.left); R = Math.max(R, ir.right); B = Math.max(B, ir.bottom);
      let lines = [...a.querySelectorAll('p')].map(p => p.textContent.trim()).filter(Boolean);
      if (!lines.length) lines = (a.innerText || '').split('\n').map(s => s.trim()).filter(s => s.length > 2);
      if (!lines.length) lines = [...a.querySelectorAll('img[alt]')].map(i => i.alt.trim()).filter(Boolean);
      const rate = ((item.innerText || '').match(/\d+(?:[.,]\d+)?\s?%/) || [''])[0];
      out.players.push({name: lines[0] || '', rate});
    }
    out.featured = page({left: L - 12, top: T - 12, width: R - L + 24, height: B - T + 24});
  }

  // 2) La bannière : la plus grande image en forme de bannière (large et pas très haute) avant les joueurs
  const limit = h2 ? h2.getBoundingClientRect().top : Infinity;
  const cands = [...main.querySelectorAll('img')].map(i => [i, i.getBoundingClientRect()]).filter(([i, r]) =>
      r.width > 300 && r.height > 60 && r.width / r.height > 2 && r.width / r.height < 5 &&
      r.bottom <= limit + 5 && getComputedStyle(i).position !== 'fixed');
  cands.sort((x, y) => y[1].width * y[1].height - x[1].width * x[1].height);
  if (cands.length) {
    const [img, r] = cands[0];
    // on cache les boutons posés sur la bannière (Taux, Simulateur, Payant…)
    for (const el of main.querySelectorAll('button, a, span, div')) {
      if (el === img || el.contains(img) || el.querySelector('img') === img) continue;
      const er = el.getBoundingClientRect();
      if (er.width < r.width * 0.6 && hit(er, r) && (el.matches('button, a') || el.children.length <= 2 && (el.innerText || '').trim().length < 20))
        el.style.visibility = 'hidden';
    }
    out.banner = page(r);
  }
  return out;
}
"""

FEATURED_READY_JS = r"""
() => {
  const main = document.querySelector('main');
  if (!main) return false;
  let h2 = false;
  for (const el of main.querySelectorAll('h2, a[href*="UnitDetails"]')) {
    if (el.tagName === 'H2') {
      if (h2) return false;
      if (/featured|vedette/i.test(el.textContent || '')) h2 = true;
    } else if (h2) return true;
  }
  return false;
}
"""

PARIS = ZoneInfo("Europe/Paris")


def to_unix(text):
    """'Dec 21, 2026 08:00 AM' (heure de Paris, comme le navigateur du bot) -> timestamp"""
    try:
        return int(datetime.strptime(text, "%b %d, %Y %I:%M %p").replace(tzinfo=PARIS).timestamp())
    except (ValueError, TypeError):
        return None


def banner_post(ctx, b):
    """Ouvre la page de la bannière : photo de la bannière + photo des joueurs en vedette (en français)."""
    page = ctx.new_page()
    try:
        page.goto(b["url"], wait_until="domcontentloaded", timeout=60000)
        page.wait_for_selector('main a[href*="UnitDetails"]', timeout=60000)
        page.wait_for_timeout(2500)
        to_display_lang(page)
        page.wait_for_timeout(1500)
        try:  # les joueurs en vedette s'affichent parfois après le reste de la page
            page.wait_for_function(FEATURED_READY_JS, timeout=25000)
            page.wait_for_timeout(1500)
        except Exception:
            print("  pas (encore) de joueurs en vedette sur la page de la bannière")
        page.evaluate("document.querySelectorAll('main img').forEach(i => i.loading = 'eager')")
        page.evaluate("window.scrollTo(0, document.body.scrollHeight)")  # charge toutes les images
        page.wait_for_timeout(1500)
        page.evaluate("window.scrollTo(0, 0)")
        page.wait_for_timeout(1000)
        info = page.evaluate(FEATURED_JS)
        # le menu du site reste collé en haut : on le cache pour les photos
        page.evaluate("""() => document.querySelectorAll('body *').forEach(d => {
            const p = getComputedStyle(d).position;
            if ((p === 'fixed' || p === 'sticky') && !d.querySelector('main')) { d.style.visibility = 'hidden'; d.setAttribute('data-relay-moved', '1'); } })""")
        pngs = []
        for key in ("banner", "featured"):
            if info.get(key):
                try:
                    pngs.append(page.screenshot(full_page=True, clip=info[key]))
                except Exception as ex:
                    print(f"  photo '{key}' impossible ({ex.__class__.__name__})")
        print(f"  {len(info.get('players', []))} joueur(s) en vedette, {len(pngs)} image(s)")
        return combine(ctx, pngs), info.get("players", [])
    except Exception as ex:
        print(f"  page de la bannière indisponible ({ex.__class__.__name__})")
        return None, []
    finally:
        back_to_english(page)
        page.close()


def banner_embed(b, players):
    kind = b.get("kind", "")
    kind_fr = {"paid": "Payant", "free": "Gratuit"}.get(kind.lower(), kind.capitalize())
    color = {"payant": 0xE91E63, "gratuit": 0x2ECC71}.get(kind_fr.lower(), 0xF1C40F)
    names = [pl["name"] for pl in players if pl["name"]]
    title = "⭐ " + ", ".join(dict.fromkeys(names[:3])) if names else "Recrutement"
    lines = [f"⏳ Se termine <t:{b['end_ts']}:R>"]
    if b.get("start_ts"):
        lines.append(f"🗓️ Du <t:{b['start_ts']}:f> au <t:{b['end_ts']}:f>")
    if players:
        lines.append("")
        lines += [f"• **{pl['name']}**" + (f" — {pl['rate']}" if pl["rate"] else "") for pl in players if pl["name"]]
    return {
        "author": {"name": "🎰 Recrutement en cours" + (f" · {kind_fr}" if kind_fr else "")},
        "title": title[:256],
        "url": b["url"],
        "description": "\n".join(lines)[:4000],
        "color": color,
        "footer": {"text": "sunagitsunedt.com · le message disparaît à la fin de la bannière"},
    }


def update_banner_board(ctx, page, tracker):
    """Salon des bannières en cours : supprime les bannières finies, poste les nouvelles."""
    if not WEBHOOK_BANNIERES:
        print("[bannières] pas de webhook DISCORD_WEBHOOK_BANNIERES : section ignorée.")
        return
    if TEST_MODE:
        print("[bannières] mode test : rien n'est posté ni supprimé dans le salon des bannières.")
        return
    board = tracker.state.setdefault("banners", {})
    now = int(time.time())

    # Nouveau format des messages (avec les joueurs en vedette) : on efface une fois les anciens
    # messages du salon pour les reposter proprement.
    if tracker.state.get("banners_format", 1) < 3:
        print(f"[bannières] nouveau format : suppression des {len(board)} ancien(s) message(s)")
        for bid, info in list(board.items()):
            if not info.get("msg") or delete_message(WEBHOOK_BANNIERES, info["msg"]):
                del board[bid]
        if not board:
            tracker.state["banners_format"] = 3
        tracker.save()

    # 1) bannières en cours sur le site
    page.goto(f"{SITE}/Transfers", wait_until="domcontentloaded", timeout=60000)
    page.wait_for_timeout(2000)
    set_lang(page, "EN")
    try:
        page.wait_for_selector('main article a[href*="TransferDetails"]', timeout=60000)
    except Exception:
        pass
    page.wait_for_timeout(3000)
    live = page.evaluate(TRANSFERS_JS)
    for b in live:
        b["start_ts"], b["end_ts"] = to_unix(b["start"]), to_unix(b["end"])
    print(f"[bannières] {len(live)} bannière(s) en cours sur le site")

    # 2) suppression des bannières terminées (d'après leur date de fin)
    #    et des bannières payantes si on ne veut pas les afficher
    ends = {b["id"]: b["end_ts"] for b in live if b["end_ts"]}
    paid = {b["id"] for b in live if b["kind"].lower() in ("paid", "payant")}
    for bid, info in list(board.items()):
        if bid in ends:
            info["end"] = ends[bid]  # bannière prolongée : on suit la nouvelle date
        if not BANNIERES_PAYANTES and bid in paid and info.get("msg"):
            print(f"[bannières] {bid} est payante : retrait du message")
            if delete_message(WEBHOOK_BANNIERES, info["msg"]):
                info["msg"] = None  # gardée en mémoire pour ne pas la reposter
                tracker.save()
        if info.get("end") and info["end"] <= now:
            print(f"[bannières] fin de {bid} : suppression du message")
            if not info.get("msg") or delete_message(WEBHOOK_BANNIERES, info["msg"]):
                del board[bid]
                tracker.save()

    # 2 bis) bannières postées sans leurs joueurs en vedette (le site les ajoute parfois plus tard) :
    #        on réessaie, et dès qu'ils apparaissent on complète le message déjà posté
    by_id = {b["id"]: b for b in live}
    for bid, info in list(board.items()):
        b = by_id.get(bid)
        if not info.get("msg") or info.get("ok") or not b or bid in paid or (b["end_ts"] or 0) <= now:
            continue
        if "ok" not in info:  # message posté par une ancienne version : on regarde s'il a déjà ses joueurs
            m = get_message(WEBHOOK_BANNIERES, info["msg"])
            if m == "gone":  # supprimé à la main : on n'y touche plus
                info["ok"] = True
                tracker.save()
                continue
            if isinstance(m, dict) and str(((m.get("embeds") or [{}])[0]).get("title", "")).startswith("⭐"):
                info["ok"] = True
                tracker.save()
                continue
        if info.get("tries", 0) >= BANNIERE_ESSAIS:
            continue
        info["ok"] = False
        info["tries"] = info.get("tries", 0) + 1
        print(f"[bannières] {bid} : on cherche encore les joueurs en vedette (essai {info['tries']})")
        png, players = banner_post(ctx, b)
        if players:
            embed = banner_embed(b, players)
            if edit_message(WEBHOOK_BANNIERES, info["msg"], embed, png):
                print("  message complété avec les joueurs en vedette")
                info["ok"] = True
            else:  # modification refusée : on remplace le message
                mid = post_one(embed, png, webhook=WEBHOOK_BANNIERES)
                if mid and mid is not True:
                    delete_message(WEBHOOK_BANNIERES, info["msg"])
                    info["msg"], info["ok"] = mid, True
        tracker.save()

    # 3) nouvelles bannières (de la plus ancienne à la plus récente)
    new = [b for b in live if b["id"] not in board and b["end_ts"] and b["end_ts"] > now
           and (not b["start_ts"] or b["start_ts"] <= now)]  # seulement celles qui ont commencé
    new.sort(key=lambda b: b["start_ts"] or 0)
    for b in new:
        if not BANNIERES_PAYANTES and b["id"] in paid:
            board[b["id"]] = {"msg": None, "end": b["end_ts"]}  # payante : ignorée
            tracker.save()
            continue
        print(f"[bannières] nouvelle bannière {b['id']}")
        png, players = banner_post(ctx, b)
        mid = post_one(banner_embed(b, players), png, webhook=WEBHOOK_BANNIERES)
        if not mid:
            break
        if mid is not True:
            board[b["id"]] = {"msg": mid, "end": b["end_ts"], "ok": bool(players), "tries": 0}
            tracker.save()


TELEGRAM_JS = r"""
() => {
  const bg = el => { const m = (el.getAttribute('style') || '').match(/url\(['"]?(.*?)['"]?\)/); return m ? m[1] : null; };
  const md = node => {
    if (node.nodeType === 3) return node.textContent;
    if (node.nodeType !== 1) return '';
    const inner = [...node.childNodes].map(md).join('');
    const t = node.tagName.toLowerCase(), cls = node.classList;
    if (t === 'br') return '\n';
    if ((t === 'i' && cls.contains('emoji')) || t === 'tg-emoji') return node.textContent;
    if (!inner.trim()) return inner;
    if (t === 'b' || t === 'strong') return `**${inner}**`;
    if (t === 'i' || t === 'em') return `*${inner}*`;
    if (t === 'u') return `__${inner}__`;
    if (t === 's' || t === 'del') return `~~${inner}~~`;
    if (t === 'code') return '`' + inner + '`';
    if (t === 'pre') return '```\n' + node.textContent + '\n```';
    if (t === 'blockquote') return inner.split('\n').map(l => '> ' + l).join('\n');
    if (cls.contains('tg-spoiler') || t === 'tg-spoiler') return `||${inner}||`;
    if (t === 'a') {
      const href = node.getAttribute('href') || '';
      if (!href || inner.trim() === href) return href || inner;
      const abs = href.startsWith('?') ? 'https://t.me/s/' + location.pathname.split('/').pop() + href : href;
      return `[${inner}](${abs})`;
    }
    return inner;
  };
  return [...document.querySelectorAll('.tgme_widget_message[data-post]')].map(m => {
    const id = parseInt(m.dataset.post.split('/').pop(), 10);
    const textEl = [...m.querySelectorAll('.js-message_text')].find(e => !e.closest('.tgme_widget_message_reply'));
    const media = []; let tooBig = false;
    m.querySelectorAll('a.tgme_widget_message_photo_wrap').forEach(a => { const u = bg(a); if (u) media.push(u); });
    m.querySelectorAll('.tgme_widget_message_video_player').forEach(w => {
      const v = w.querySelector('video[src]');
      if (v) media.push(v.src);
      else { tooBig = true; const th = w.querySelector('.tgme_widget_message_video_thumb'); if (th && bg(th)) media.push(bg(th)); }
    });
    if (m.querySelector('.message_media_not_supported')) tooBig = true;
    const fwd = m.querySelector('.tgme_widget_message_forwarded_from_name');
    const time = m.querySelector('time[datetime]');
    const avatar = document.querySelector('.tgme_widget_message_user_photo img, .tgme_page_photo_image img, .tgme_channel_info_header img');
    return {id, text: textEl ? md(textEl).trim() : '', media: media.slice(0, 10), tooBig,
            fwd: fwd ? fwd.textContent.trim() : '', date: time ? time.getAttribute('datetime') : '',
            avatar: avatar && avatar.src.startsWith('http') ? avatar.src : ''};
  }).filter(p => p.id && (p.text || p.media.length));
}
"""


TG_ANNONCE_RE = re.compile(
    r"\[(upcoming|now on|notice|info|maintenance|update|event|campaign)\]|\bJST\b|transfer|banner|"
    r"recrutement|event|campaign|maintenance|login bonus|anniversary|dream fest|superstar|"
    r"coming soon|scenario|new player|rework|ver\.?\s?\d", re.I)
TG_PUB_RE = re.compile(
    r"whats\s?app|chat\.whatsapp\.com|telegram\.me/\+|\bpaypal\b|\bfor sale\b|\bselling\b|\bsell(ing)? (my |an? )?account|"
    r"\b(premium|cheap|selling|buy|sale)\s+account|\baccount\s+(for sale|available|shop)|\bPM\s*:|"
    r"\bcontacts?\s*(📞|:)|\bprice\b|\bdiscount\b|\+\d[\d\s-]{8,}|[$€£]\s?\d|\d+\s?(\$|€|£|usd|eur)\b", re.I)
TG_AVIS_RE = re.compile(r"\brating\b|tier ?list|\bopinion\b|\bpoll\b|\bvote\b", re.I)


def telegram_kind(post):
    """Classe un message : 'transfere', 'leak', 'annonce' ou 'avis'."""
    text = post["text"]
    if post["fwd"]:
        return "transfere"
    if TG_PUB_RE.search(text):
        return "pub"
    if TG_AVIS_RE.search(text):
        return "avis"
    if TG_ANNONCE_RE.search(text):
        return "annonce"
    if post["media"]:
        return "leak"
    return "avis"


def telegram_wanted(post):
    return {"annonce": TG_ANNONCES, "leak": TG_LEAKS, "avis": TG_AVIS,
            "transfere": TG_TRANSFERES, "pub": TG_PUBS}[telegram_kind(post)]


def photo_grid(ctx, images):
    """Plus de 4 photos : une seule image en grille (3 colonnes), fond sombre."""
    import base64
    cols = 3 if len(images) >= 5 else 2
    cells = "".join(f'<img src="data:image/jpeg;base64,{base64.b64encode(b).decode()}" '
                    f'style="width:100%;display:block;border-radius:8px">' for b in images)
    html = f"""<html><body style="margin:0;background:#0f1115">
      <div style="width:1500px;padding:14px;box-sizing:border-box;display:grid;
                  grid-template-columns:repeat({cols},1fr);gap:12px;align-items:start">{cells}</div>
      </body></html>"""
    page = ctx.browser.new_page(viewport={"width": 1500, "height": 800})
    try:
        page.set_content(html)
        page.wait_for_function("[...document.images].every(i => i.complete)", timeout=15000)
        return page.screenshot(full_page=True, type="jpeg", quality=88)
    except Exception as ex:
        print(f"  grille impossible ({ex.__class__.__name__})")
        return None
    finally:
        page.close()


TG_STYLE = {
    "annonce": ("📢 Annonce", 0x229ED9),
    "leak": ("🔍 Leak", 0x9B59B6),
    "avis": ("💬 Info", 0x95A5A6),
    "transfere": ("↪️ Transféré", 0x95A5A6),
    "pub": ("🛒 Pub", 0x95A5A6),
}


def telegram_post(post, ctx=None) -> bool:
    """Poste un message Telegram sous forme de carte Discord (texte, photos en galerie, vidéos jointes)."""
    photos, videos = [], []
    for url in post["media"]:
        try:
            r = requests.get(url, timeout=60, headers={"User-Agent": "Mozilla/5.0"})
        except requests.RequestException:
            post["tooBig"] = True
            continue
        if not r.ok or len(r.content) > 10 * 1024 * 1024:
            post["tooBig"] = True
            continue
        is_video = "video" in r.headers.get("Content-Type", "") or url.split("?")[0].endswith(".mp4")
        (videos if is_video else photos).append(r.content)

    link = f"https://t.me/{TELEGRAM_CHANNEL}/{post['id']}"
    label, color = TG_STYLE.get(post.get("kind", "annonce"), TG_STYLE["annonce"])
    text = post["text"].strip()
    # 1re ligne courte = titre de la carte, le reste = description
    title, body = "", text
    first, _, rest = text.partition("\n")
    if first and len(first) <= 200:
        title, body = first.strip("*_ "), rest.strip()
    if not title:
        title = "Nouveau leak" if post.get("kind") == "leak" else "CTDT Breaking News"
    extra = []
    if videos:
        extra.append("🎬 Vidéo ci-dessus")
    if post["tooBig"]:
        extra.append(f"📎 [Média complet sur Telegram]({link})")
    if post["fwd"]:
        extra.append(f"↪️ Transféré de {post['fwd']}")
    description = (body + ("\n\n" if body and extra else "") + "\n".join(extra))[:4000]

    embed = {
        "author": {"name": f"{label} · CTDT Breaking News", "url": f"https://t.me/{TELEGRAM_CHANNEL}"},
        "title": title[:256],
        "url": link,
        "description": description,
        "color": color,
        "footer": {"text": "Telegram · CTDT Breaking News"},
    }
    if post.get("avatar"):
        embed["author"]["icon_url"] = post["avatar"]
    if post.get("date"):
        embed["timestamp"] = post["date"]

    uploads, embeds = [], [embed]
    if len(photos) > 4 and ctx is not None:  # grosse série de leaks : une image en grille
        grid = photo_grid(ctx, photos)
        photos = [grid] if grid else photos[:4]
    for k, ph in enumerate(photos[:4]):  # jusqu'à 4 photos : galerie Discord (même lien = même carte)
        name = f"photo{k}.jpg"
        uploads.append((name, ph, "image/jpeg"))
        if k == 0:
            embed["image"] = {"url": f"attachment://{name}"}
        else:
            embeds.append({"url": link, "image": {"url": f"attachment://{name}"}})
    for k, vd in enumerate(videos[:2]):
        uploads.append((f"video{k}.mp4", vd, "video/mp4"))

    payload = {"username": BOT_NAME, "embeds": embeds, "allowed_mentions": {"parse": []}}
    for _ in range(5):
        multipart = {"payload_json": (None, json.dumps(payload), "application/json")}
        for k, (name, data, mime) in enumerate(uploads):
            multipart[f"files[{k}]"] = (name, data, mime)
        r = requests.post(WEBHOOK, files=multipart, timeout=90)
        if r.status_code == 429:
            time.sleep(float(r.json().get("retry_after", 2)) + 0.5)
            continue
        if r.status_code >= 400:
            print(f"  Erreur Discord {r.status_code} : {r.text[:300]}")
            return False
        time.sleep(1)
        return True
    return False


def update_telegram(page, tracker):
    """Nouveaux posts du canal Telegram public (page t.me/s/...)."""
    page.goto(TELEGRAM_URL or f"https://t.me/s/{TELEGRAM_CHANNEL}", wait_until="domcontentloaded", timeout=60000)
    page.wait_for_selector(".tgme_widget_message[data-post]", timeout=60000)
    posts = sorted(page.evaluate(TELEGRAM_JS), key=lambda p: p["id"])
    print(f"[telegram] {len(posts)} post(s) trouvé(s), dernier n°{posts[-1]['id'] if posts else '-'}")
    if not posts:
        return
    for p in posts:
        p["kind"] = telegram_kind(p)
    if TEST_MODE:
        wanted = [p for p in posts if telegram_wanted(p)]
        print("[telegram] mode test : envoi du dernier post retenu")
        if wanted:
            telegram_post(wanted[-1], page.context)
        return
    last = tracker.state.get("telegram")
    if last is None:  # premier lancement : on part du dernier post sans rien envoyer
        tracker.state["telegram"] = posts[-1]["id"]
        tracker.save()
        print(f"[telegram] premier lancement : départ après le post {posts[-1]['id']}")
        return
    new = [p for p in posts if p["id"] > last]
    if len(new) > MAX_NEW_PER_RUN:
        print(f"[telegram] {len(new)} posts d'un coup : seuls les {MAX_NEW_PER_RUN} derniers sont postés")
        new = new[-MAX_NEW_PER_RUN:]
    for p in new:
        if not telegram_wanted(p):
            print(f"[telegram] post {p['id']} ignoré ({p['kind']})")
        else:
            print(f"[telegram] post {p['id']} ({p['kind']})")
            if not telegram_post(p, page.context):
                break
        tracker.state["telegram"] = p["id"]
        tracker.save()


def unit_sheet(ctx, u):
    """Ouvre la fiche du perso et renvoie (capture du haut de la fiche, infos texte)."""
    if not u.get("url"):
        return None, None
    page = ctx.new_page()
    try:
        page.goto(u["url"], wait_until="domcontentloaded", timeout=60000)
        page.wait_for_selector("main h1", timeout=60000)
        page.wait_for_timeout(4000)
        set_lang(page, "EN")
        info = page.evaluate(HERO_JS)
        pngs = []
        if info:
            found = page.evaluate(SECTIONS_JS)
            to_display_lang(page)
            pngs.append(snapshot(page, page.locator('[data-relay-hero="1"]')))
            if found.get("skills"):
                pngs.append(snapshot(page, page.locator('[data-relay-skills="1"]')))
            if found.get("kit"):
                pngs.append(snapshot(page, page.locator('[data-relay-kit="1"]')))
        pngs = [p for p in pngs if p]
        return (combine(ctx, pngs) if pngs else None), info
    except Exception as ex:
        print(f"  fiche indisponible pour {u.get('name')} ({ex.__class__.__name__})")
        return None, None
    finally:
        back_to_english(page)
        page.close()


MIN_RATIO = 1.45  # largeur / hauteur minimale : Discord affiche alors l'image sur toute la largeur de la carte


def combine(ctx, pngs):
    """Assemble plusieurs captures en une seule image, assez large pour que toutes les cartes
    Discord soient alignées. 3 captures (fiche, attaques, kit) : fiche + attaques à gauche, kit à droite.
    2 captures (bannière + rate up) : l'une sous l'autre."""
    pngs = [p for p in (pngs or []) if p]
    if not pngs:
        return None
    if len(pngs) == 1 and (pngs[0][:4] == b"\x89PNG" or pngs[0][:2] == b"\xff\xd8"):
        return pngs[0]  # une seule image déjà en PNG/JPEG : rien à assembler
    import base64
    uri = lambda p: "data:image/png;base64," + base64.b64encode(p).decode()
    img = lambda p: f'<img src="{uri(p)}" style="width:100%;display:block">'
    if len(pngs) >= 3:
        inner = (f'<div style="display:flex;gap:16px;align-items:flex-start">'
                 f'<div style="flex:2;display:flex;flex-direction:column;gap:16px">{img(pngs[0])}{img(pngs[1])}</div>'
                 f'<div style="flex:1;display:flex;flex-direction:column;gap:16px">{"".join(img(p) for p in pngs[2:])}</div>'
                 f'</div>')
    else:
        inner = f'<div style="display:flex;flex-direction:column;gap:16px">{"".join(img(p) for p in pngs)}</div>'
    html = f"""<html><body style="margin:0;background:#0f1115">
      <div id="wrap" style="display:flex;justify-content:center">
        <div id="inner" style="width:1600px;padding:16px;box-sizing:border-box">{inner}</div>
      </div></body></html>"""
    page = ctx.browser.new_page(viewport={"width": 1600, "height": 900}, device_scale_factor=1)
    try:
        page.set_content(html)
        page.wait_for_function("[...document.images].every(i => i.complete)", timeout=15000)
        h = page.evaluate("document.getElementById('inner').offsetHeight")
        width = max(1600, int(h * MIN_RATIO))  # trop haute : on élargit le fond (image centrée)
        page.set_viewport_size({"width": width, "height": 900})
        page.evaluate(f"document.getElementById('wrap').style.width = '{width}px'")
        return page.screenshot(full_page=True, type="jpeg", quality=90)
    except Exception as ex:
        print(f"  assemblage impossible ({ex.__class__.__name__}), images envoyées séparément")
        return pngs
    finally:
        page.close()


class Tracker:
    """Se souvient de ce qui a déjà été posté (state.json)."""

    def __init__(self):
        self.state = json.loads(STATE_FILE.read_text()) if STATE_FILE.exists() else {}
        if self.state.get("version", 1) < 2:
            self.state.pop("coming", None)  # nouveau format des persos "Coming Soon"
        if self.state.get("version", 1) < 3:
            self.state.pop("reworks", None)  # la date des reworks inclut maintenant le jour
        self.state["version"] = 3

    def to_post(self, key, items):
        """items = [(id, élément)] du plus ancien au plus récent. Renvoie ceux à poster."""
        print(f"[{key}] {len(items)} élément(s) trouvé(s) sur le site")
        for _, it in items[-3:]:
            print("   ex:", json.dumps({k: v for k, v in it.items() if k != "idx"}, ensure_ascii=False)[:200])
        if not items:
            print(f"[{key}] rien trouvé : le site a peut-être changé, section ignorée.")
            return []
        if TEST_MODE:
            print(f"[{key}] mode test : envoi de l'élément le plus récent")
            return [items[-1]]
        seen = self.state.get(key)
        if seen is None:
            self.state[key] = [i for i, _ in items][-KEEP_IDS:]
            print(f"[{key}] premier lancement : {len(items)} élément(s) mémorisé(s), rien posté.")
            return []
        seen_set, new = set(seen), []
        for i, it in items:
            if i not in seen_set:
                seen_set.add(i)
                new.append((i, it))
        if len(new) > MAX_NEW.get(key, MAX_NEW_PER_RUN):
            print(f"[{key}] {len(new)} nouveautés d'un coup : mémorisées sans être postées.")
            self.mark(key, [i for i, _ in new])
            return []
        if new:
            print(f"[{key}] {len(new)} nouveauté(s) à poster")
        return new

    def mark(self, key, ids):
        if TEST_MODE:
            return
        seen = self.state.setdefault(key, [])
        seen.extend(ids)
        self.state[key] = seen[-KEEP_IDS:]
        self.save()

    def save(self):
        if not TEST_MODE:
            STATE_FILE.write_text(json.dumps(self.state, indent=1) + "\n")


def send_all(tracker, key, new, make_embed, make_png=None):
    for i, it in new:
        png = make_png(it) if make_png else None
        if not post_one(make_embed(it), png):
            break  # on réessaiera au prochain lancement
        tracker.mark(key, [i])


# ---------- Programme principal ----------

def main():
    if not WEBHOOK:
        sys.exit("DISCORD_WEBHOOK_URL manquant (à ajouter dans les secrets GitHub).")
    tracker = Tracker()

    with sync_playwright() as p:
        browser = p.chromium.launch()
        ctx = browser.new_context(locale="en-US", timezone_id="Europe/Paris",
                                  viewport={"width": 1280, "height": 1000}, device_scale_factor=2)
        page = ctx.new_page()

        def open_page(path, selector):
            page.goto(f"{SITE}/{path}", wait_until="domcontentloaded", timeout=60000)
            page.wait_for_selector(selector, timeout=60000)
            page.wait_for_timeout(4000)  # laisse le contenu finir de charger
            set_lang(page, "EN")  # le repérage des nouveautés se fait toujours en anglais

        # ----- Telegram : canal CTDT Breaking News
        if POST_TELEGRAM:
            try:
                update_telegram(page, tracker)
            except Exception as ex:
                print(f"[telegram] erreur ({ex.__class__.__name__}: {ex})")

        # ----- News : capture de la carte complète (bannière, titre, dates)
        try:
            if POST_NEWS:
                open_page("News", "main h3")
                skip = {c.upper() for c in SKIP_NEWS_CATEGORIES}
                news = [n for n in page.evaluate(NEWS_JS) if n["title"] and n["category"].upper() not in skip]
                news.reverse()  # le site affiche le plus récent en premier
                new = tracker.to_post("news", [(news_id(n), n) for n in news])
                if new and LANGUE == "FR":
                    to_display_lang(page)
                    fr = {n["idx"]: n for n in page.evaluate(NEWS_JS)}  # mêmes actus, textes en français
                    for _, n in new:
                        t = fr.get(n["idx"])
                        if t and t["title"]:
                            n["category_en"] = n["category"]
                            n["title"], n["category_show"] = t["title"], t["category"].capitalize()
                            n["period"], n["subs"] = t["period"] or n["period"], t["subs"]
                if new:
                    # 1) photo de la carte seulement si elle a une vraie bannière (sinon : cadre noir)
                    to_display_lang(page)
                    cards = {n["idx"]: snapshot(page, page.locator(f'[data-relay-news="{n["idx"]}"]'))
                             for _, n in new if n.get("hasBanner")}
                    # 2) on ouvre chaque annonce : rate up pour les recrutements, texte pour le reste
                    details = {}
                    for _, n in new:
                        rec = "TRANSFER" in n.get("category_en", n["category"]).upper()
                        details[n["idx"]] = open_notice(page, n["idx"], rec)
                    # 3) envoi
                    for i, n in new:
                        d = details.get(n["idx"], {})
                        if not n.get("hasBanner"):
                            n["image"] = (d.get("images") or [None])[0]  # image de l'annonce s'il y en a une
                        embed = news_embed(n)
                        if d.get("url"):
                            embed["url"] = d["url"]
                        if d.get("names"):
                            embed["description"] = (embed["description"] + "\n⭐ **Rate up :** " + ", ".join(d["names"]))[:4000]
                        if d.get("text"):
                            body = d["text"]
                            if len(body) > NOTICE_MAX:
                                body = body[:NOTICE_MAX].rsplit("\n", 1)[0] + "\n…"
                            more = f"\n\n📖 [Lire l'annonce complète]({d['url']})" if d.get("url") else ""
                            embed["description"] = ((embed["description"] + "\n\n" if embed["description"] else "") + body + more)[:4000]
                        pngs = [p for p in (cards.get(n["idx"]), d.get("rate_png")) if p]
                        if len(pngs) > 1:  # bannière en haut, rate up en dessous : une seule image
                            pngs = combine(page.context, pngs)
                        if not post_one(embed, pngs):
                            break
                        tracker.mark("news", [i])
                    back_to_english(page)
        except Exception as ex:  # une page en panne n'empêche pas les autres de passer
            print(f"[news] erreur ({ex.__class__.__name__}: {ex})")
            try:
                back_to_english(page)
            except Exception:
                pass

        # ----- Events : image de l'event (déjà parfait)
        try:
            if POST_EVENTS:
                open_page("Events", "main h3")
                evs = list(reversed([e for e in page.evaluate(EVENTS_JS) if e["title"]]))
                new = tracker.to_post("events", [(e["id"], e) for e in evs])
                if new and LANGUE == "FR":
                    to_display_lang(page)
                    fr = {e["idx"]: e for e in page.evaluate(EVENTS_JS)}
                    for _, e in new:
                        t = fr.get(e["idx"])
                        if t and t["title"]:
                            e["title"], e["section"] = t["title"], t["section"] or e["section"]
                            if t["category"] and t["category"] != "Event":
                                e["category_show"] = t["category"].capitalize()
                    back_to_english(page)
                send_all(tracker, "events", new, event_embed)
        except Exception as ex:  # une page en panne n'empêche pas les autres de passer
            print(f"[events] erreur ({ex.__class__.__name__}: {ex})")
            try:
                back_to_english(page)
            except Exception:
                pass

        # ----- Units : nouveaux persos, reworks, Coming Soon
        try:
            if POST_NEW_UNITS or POST_COMING_SOON or POST_REWORKS:
                open_page("Units", 'main a[href*="UnitDetails"]')
                data = page.evaluate(UNITS_JS)

                if POST_COMING_SOON:
                    coming = list(reversed(data["coming"]))
                    new = tracker.to_post("coming", [(u["id"], u) for u in coming])
                    if new:
                        # Un seul message : la photo de tout le bloc "Bientôt disponible" + la liste des nouveaux
                        to_display_lang(page)
                        png = snapshot(page, page.locator('[data-relay-soon-block="1"]'))
                        back_to_english(page)
                        lines = [f"• **{u['name']}**" + (f" — {u['title']}" if u["title"] else "") for _, u in new]
                        label, color = UNIT_STYLE["coming"]
                        embed = {
                            "author": {"name": label},
                            "title": (f"{len(new)} nouveaux persos à venir" if len(new) > 1 else "Nouveau perso à venir"),
                            "url": f"{SITE}/Units",
                            "description": "\n".join(lines)[:4000],
                            "color": color,
                            "footer": {"text": "sunagitsunedt.com"},
                        }
                        if post_one(embed, png):
                            tracker.mark("coming", [i for i, _ in new])

                new_units = []
                if POST_NEW_UNITS:
                    units = [u for u in data["list"] if not u["tag"].lower().startswith("rework")]
                    new_units = tracker.to_post("units", [(u["uid"], u) for u in reversed(units)])

                new_rw = []
                if POST_REWORKS:
                    set_lang(page, "EN")
                    page.get_by_role("button", name="Reworked", exact=True).click()
                    page.wait_for_timeout(5000)
                    rws = page.evaluate(UNITS_JS)["list"]
                    seen_rw = set(tracker.state.get("reworks") or [])
                    for _ in range(6):  # grosse vague de reworks : on clique "Load More" jusqu'à retrouver du connu
                        if not seen_rw or any(f"rw|{u['uid']}|{u['date']}" in seen_rw for u in rws):
                            break
                        more = page.get_by_role("button", name=re.compile("Load More", re.I))
                        if more.count() == 0:
                            break
                        more.first.click()
                        page.wait_for_timeout(4000)
                        rws = page.evaluate(UNITS_JS)["list"]
                    new_rw = tracker.to_post("reworks", [(f"rw|{u['uid']}|{u['date']}", u) for u in reversed(rws)])

                def batch_post(key, new):
                    """Grosse vague : une photo de la liste (groupée par jour) + les noms, en un seul message."""
                    to_display_lang(page)
                    days = list(dict.fromkeys(u["gkey"] for _, u in new if u.get("gkey")))
                    pngs = [snapshot(page, page.locator(f'[data-relay-day="{d}"]')) for d in days[:9]]
                    back_to_english(page)
                    label, color = UNIT_STYLE[key]
                    what = "persos retravaillés" if key == "reworks" else "nouveaux persos"
                    lines = [f"• **{u['name']}**" + (f" — {u['title']}" if u["title"] else "") for _, u in new]
                    dates = ", ".join(fr_month_date(d) for d in days)
                    embed = {
                        "author": {"name": label},
                        "title": f"{len(new)} {what}",
                        "url": f"{SITE}/Units",
                        "description": ((f"🗓️ {dates}\n\n" if dates else "") + "\n".join(lines))[:4000],
                        "color": color,
                        "footer": {"text": "sunagitsunedt.com"},
                    }
                    if post_one(embed, [x for x in pngs if x]):
                        tracker.mark(key, [i for i, _ in new])

                if len(new_rw) > BATCH_SIZE:  # le filtre "Reworked" est encore actif
                    batch_post("reworks", new_rw)
                    new_rw = []

                # Vignettes (petite carte de la liste, comme sur le site) — vue compacte, en français
                thumbs = {}
                if new_rw:  # le filtre "Reworked" est encore actif
                    to_display_lang(page)
                    for _, u in new_rw:
                        thumbs[u["uid"]] = card_thumb(page, u["uid"])
                    back_to_english(page)
                if new_units:
                    if POST_REWORKS:  # on enlève le filtre "Reworked" pour revoir les nouveautés
                        page.get_by_role("button", name="Reworked", exact=True).click()
                        page.wait_for_timeout(5000)
                    to_display_lang(page)
                    for _, u in new_units:
                        thumbs.setdefault(u["uid"], card_thumb(page, u["uid"]))
                    back_to_english(page)
                    if POST_REWORKS:  # on remet le filtre pour retrouver aussi les reworks en grandes cartes
                        page.get_by_role("button", name="Reworked", exact=True).click()
                        page.wait_for_timeout(5000)

                # Pour les images des persos, on passe en "grandes cartes" (l'illustration complète)
                if new_units or new_rw:
                    try:
                        page.get_by_role("button", name="Large cards", exact=True).click()
                        page.wait_for_timeout(4000)
                    except Exception:
                        print("  bouton 'Large cards' introuvable : persos postés sans grande image")

                    def send_units(key, new):
                        for i, u in new:
                            png, info = unit_sheet(ctx, u) if POST_UNIT_SHEET else (None, None)
                            if not png:  # pas de fiche : on prend la grande carte de la liste
                                png = snapshot(page, page.locator(f'main a[href*="id={u["uid"]}"]'))
                            embed = unit_embed(u, key)
                            if info and info.get("power"):
                                extra = f"\n⚡ Puissance : **{info['power']}**"
                                if info.get("top"):
                                    extra += f" ({info['top']})"
                                if info.get("rank"):
                                    extra += f"\n🏅 Rang global : **{info['rank']}**"
                                embed["description"] = (embed["description"] + extra)[:4000]
                            if not post_one(embed, png, thumbs.get(u["uid"])):
                                break
                            tracker.mark(key, [i])

                    if new_rw:
                        send_units("reworks", new_rw)
                    if new_units:
                        if POST_REWORKS:  # on enlève le filtre "Reworked" pour revoir les nouveautés
                            page.get_by_role("button", name="Reworked", exact=True).click()
                            page.wait_for_timeout(5000)
                        send_units("units", new_units)
        except Exception as ex:  # une page en panne n'empêche pas les autres de passer
            print(f"[persos] erreur ({ex.__class__.__name__}: {ex})")
            try:
                back_to_english(page)
            except Exception:
                pass

        try:
            update_banner_board(ctx, page, tracker)
        except Exception as ex:
            print(f"[bannières] erreur ({ex.__class__.__name__}: {ex})")

        browser.close()

    tracker.save()


if __name__ == "__main__":
    main()
