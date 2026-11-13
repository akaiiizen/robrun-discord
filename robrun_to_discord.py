#!/usr/bin/env python3
"""Envoie chaque nouvelle mise à jour de https://robrun.info/fr/updates/ dans un salon Discord.

Variables d'environnement :
  DISCORD_WEBHOOK_URL  URL du webhook Discord (obligatoire sauf en DRY_RUN)
  BACKFILL=true        publie TOUS les posts non encore envoyés (même au 1er lancement)
  DRY_RUN=true         affiche ce qui serait envoyé, sans rien envoyer ni enregistrer

Usage local pour tester : python robrun_to_discord.py --html page.html
"""
import hashlib
import json
import os
import re
import sys
import time
from pathlib import Path
from urllib.parse import urljoin

import requests
from bs4 import BeautifulSoup, NavigableString, Tag

URL = "https://robrun.info/fr/updates/"
STATE_FILE = Path(__file__).parent / "state" / "seen.json"
USER_AGENT = "robrun-discord-relay/1.0 (usage personnel, flux vers un Discord privé)"

MONTHS = (
    "janvier|février|fevrier|mars|avril|mai|juin|juillet|août|aout|"
    "septembre|octobre|novembre|décembre|decembre"
)
DATE_RE = re.compile(rf"\b\d{{1,2}}(?:er)?\s+(?:{MONTHS})\s+\d{{4}}", re.I)
TAGS = {"patch", "annonce", "mise à jour", "mise a jour", "update", "news"}
EMOJIS = {"patch": "🛠️", "annonce": "📢", "mise à jour": "🔄", "mise a jour": "🔄"}
COLORS = {"patch": 0xE67E22, "annonce": 0x3498DB, "mise à jour": 0x2ECC71}
SKIP_TAGS = {"script", "style", "svg", "button", "noscript", "picture", "video", "iframe"}


def truthy(name):
    return os.environ.get(name, "").strip().lower() in ("1", "true", "yes", "oui")


# ---------------------------------------------------------------- parsing
def is_meta(node):
    """Date ou pastille de type (patch/annonce) : déjà affichées dans le pied de l'embed."""
    txt = node.get_text(" ", strip=True)
    if not txt or len(txt) > 30:
        return False
    return bool(DATE_RE.fullmatch(txt)) or txt.lower() in TAGS


def to_md(node, base):
    if isinstance(node, NavigableString):
        return re.sub(r"\s+", " ", str(node))
    if not isinstance(node, Tag) or node.name in SKIP_TAGS:
        return ""
    name = node.name
    if name in ("h1", "h2") or is_meta(node):
        return ""
    inner = "".join(to_md(c, base) for c in node.children)
    if name in ("h3", "h4", "h5", "h6"):
        t = inner.strip()
        return f"\n\n🔹 **{t}**\n" if t else ""
    if name == "p":
        return inner.strip() + "\n\n" if inner.strip() else ""
    if name == "li":
        return "🔸 " + inner.strip() + "\n"
    if name in ("ul", "ol"):
        return "\n" + inner.strip() + "\n\n"
    if name in ("strong", "b"):
        t = inner.strip()
        return f"**{t}**" if t else ""
    if name in ("em", "i"):
        t = inner.strip()
        return f"*{t}*" if t else ""
    if name == "br":
        return "\n"
    if name == "a":
        href = urljoin(base, node.get("href", ""))
        t = inner.strip()
        if "steampowered.com/news" in href or not t or not href.startswith("http"):
            return t if "steampowered.com/news" not in href else ""
        return f"[{t}]({href})"
    if name in ("div", "section", "article", "blockquote", "figure", "header", "footer"):
        return inner.strip() + "\n\n" if inner.strip() else ""
    return inner


def clean(text):
    text = re.sub(r"[ \t]+\n", "\n", text)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip()


def find_entries(soup):
    root = soup.find("main") or soup
    entries = []
    for h2 in root.find_all("h2"):
        container = h2
        while (
            container.parent is not None
            and container.parent is not root
            and container.parent.name not in ("body", "html", "[document]")
            and len(container.parent.find_all("h2")) == 1
        ):
            container = container.parent
        if container is h2:  # structure à plat : on prend les frères jusqu'au prochain titre
            nodes = []
            for sib in h2.next_siblings:
                if isinstance(sib, Tag) and sib.name in ("h1", "h2"):
                    break
                nodes.append(sib)
            holder = BeautifulSoup("", "html.parser").new_tag("div")
            holder.append(BeautifulSoup(str(h2), "html.parser"))
            for n in nodes:
                holder.append(BeautifulSoup(str(n), "html.parser"))
            container = holder
        text = container.get_text(" ", strip=True)
        m = DATE_RE.search(text)
        if not m:
            continue  # pas un post (titre de menu, etc.)
        entries.append(parse_entry(h2, container, m.group(0)))
    return entries


def parse_entry(h2, container, date):
    title = h2.get_text(" ", strip=True)
    tag = ""
    for el in container.find_all(["span", "em", "small", "div", "strong", "p"]):
        t = el.get_text(" ", strip=True).lower()
        if t in TAGS:
            tag = t
            break
    if not tag:  # cas « 11 novembre 2026patch » collé dans un seul texte
        m = re.search(rf"{DATE_RE.pattern}\s*({'|'.join(sorted(TAGS, key=len, reverse=True))})", container.get_text(" ", strip=True), re.I)
        tag = m.group(1).lower() if m else ""

    steam = None
    for a in container.find_all("a", href=True):
        if "steampowered.com/news" in a["href"]:
            steam = a["href"]
            break
    image = None
    for img in container.find_all("img", src=True):
        if "/assets/news/" in img["src"]:
            image = urljoin(URL, img["src"])
            break

    body = clean("".join(to_md(c, URL) for c in container.children))
    # retire la date / le type collés en tête du texte (déjà affichés dans le pied de l'embed)
    body = re.sub(
        rf"^\s*(?:{DATE_RE.pattern})\s*(?:{'|'.join(sorted(TAGS, key=len, reverse=True))})?\s*",
        "", body, flags=re.I,
    )
    if steam:
        uid = "steam-" + steam.rstrip("/").split("/")[-1]
    else:
        uid = "h-" + hashlib.sha1(f"{date}|{title}".encode()).hexdigest()[:16]
    return {
        "id": uid, "title": title, "date": date, "tag": tag,
        "url": steam or URL, "image": image, "body": body,
    }


# ---------------------------------------------------------------- Discord
def build_embed(e):
    desc = e["body"]
    limit = 3900
    if len(desc) > limit:
        cut = desc[:limit]
        cut = cut[: max(cut.rfind("\n\n"), limit // 2)]
        desc = cut.rstrip() + f"\n\n… [Lire la suite]({e['url']})"
    emoji = EMOJIS.get(e["tag"], "📰")
    footer = " · ".join(x for x in (e["tag"].capitalize(), e["date"], "robrun.info") if x)
    embed = {
        "title": f"{emoji} {e['title']}"[:256],
        "url": e["url"],
        "description": desc,
        "color": COLORS.get(e["tag"], 0x95A5A6),
        "footer": {"text": footer},
    }
    if e["image"]:
        embed["image"] = {"url": e["image"]}
    return embed


def send(webhook, embed):
    payload = {"username": "ROB RUN Info", "embeds": [embed], "allowed_mentions": {"parse": []}}
    for _ in range(5):
        r = requests.post(webhook, json=payload, timeout=30)
        if r.status_code == 429:
            time.sleep(float(r.json().get("retry_after", 2)) + 0.5)
            continue
        if r.status_code >= 400:
            raise RuntimeError(f"Discord a répondu {r.status_code} : {r.text[:300]}")
        return
    raise RuntimeError("Discord : trop de tentatives (429)")


# ---------------------------------------------------------------- main
def load_state():
    if STATE_FILE.exists():
        return set(json.loads(STATE_FILE.read_text("utf-8")))
    return None


def save_state(ids):
    STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
    STATE_FILE.write_text(json.dumps(sorted(ids), indent=1), "utf-8")


def main():
    if "--html" in sys.argv:
        html = Path(sys.argv[sys.argv.index("--html") + 1]).read_text("utf-8")
    else:
        r = requests.get(URL, headers={"User-Agent": USER_AGENT}, timeout=30)
        r.raise_for_status()
        html = r.content.decode("utf-8", errors="replace")  # le site n'annonce pas son encodage : on force UTF-8

    entries = find_entries(BeautifulSoup(html, "html.parser"))
    if not entries:
        sys.exit("ERREUR : aucun post trouvé sur la page (le site a peut-être changé de structure).")
    print(f"{len(entries)} posts trouvés sur la page.")

    dry = truthy("DRY_RUN")
    backfill = truthy("BACKFILL")
    webhook = os.environ.get("DISCORD_WEBHOOK_URL", "").strip()
    if not dry and not webhook:
        sys.exit("ERREUR : le secret DISCORD_WEBHOOK_URL est vide ou absent.")

    seen = load_state()
    first_run = seen is None
    seen = seen or set()
    new = [e for e in entries if e["id"] not in seen]

    if first_run and not backfill:
        # 1er lancement : on envoie seulement le plus récent (test), le reste est marqué comme déjà vu
        to_send = new[:1]
        print("Premier lancement : seul le post le plus récent est envoyé.")
    else:
        to_send = new

    if not dry:
        # on marque d'emblée comme « vus » les posts qu'on n'enverra pas (1er lancement)
        seen |= {e["id"] for e in entries} - {e["id"] for e in to_send}
        save_state(seen)

    for e in reversed(to_send):  # du plus ancien au plus récent
        print(f"→ {e['date']} [{e['tag']}] {e['title']}")
        if dry:
            print(json.dumps(build_embed(e), ensure_ascii=False, indent=1))
            continue
        send(webhook, build_embed(e))
        seen.add(e["id"])
        save_state(seen)  # sauvegarde après chaque envoi : pas de doublon si ça plante en route
        time.sleep(2)

    print(f"Terminé : {len(to_send)} message(s) envoyé(s).")


if __name__ == "__main__":
    main()
