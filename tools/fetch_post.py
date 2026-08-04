#!/usr/bin/env python3
"""Trova ed estrae il post "Giorno N" di r/ITAGLIA senza usare un browser.

    python3 tools/fetch_post.py 31            # -> JSON su stdout
    python3 tools/fetch_post.py <permalink>   # stesso JSON, post indicato per URL
    python3 tools/fetch_post.py 31 --check    # verifica il parser sui giorni gia' noti

Il feed del subreddit tiene solo gli ultimi 100 post: per recuperare giorni piu'
vecchi si passa direttamente il permalink, che espone lo stesso markup su .rss.

Perche' RSS e non .json: dal 2026 Reddit risponde 403 alle chiamate .json fatte con
curl (qualunque User-Agent), mentre i feed .rss restano accessibili. Anche il feed
delle submission dell'autore risponde 200 ma vuoto, quindi l'unica fonte utilizzabile
e' il listing del subreddit.

Exit code 0 = post trovato (JSON su stdout), 2 = non ancora pubblicato,
1 = errore di rete o di parsing (in questo caso NON si aggiorna niente).
"""

import html
import json
import os
import re
import subprocess
import sys
import time
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET

# I post fino al giorno 15 usano un markup diverso (punteggi e immagini in altra
# forma) e sono gia' archiviati in data.json: il parser copre il formato
# in uso dal giorno 16 in poi.
MIN_SUPPORTED_DAY = 16

AUTHOR = "DateAffectionate3719"
SUBREDDIT = "ITAGLIA"
NS = {"a": "http://www.w3.org/2005/Atom"}

# Un UA da browser e' necessario: con UA custom Reddit risponde 403 anche sui feed.
UA = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)

FEEDS = [
    f"https://www.reddit.com/r/{SUBREDDIT}/new.rss?limit=100",
    f"https://old.reddit.com/r/{SUBREDDIT}/new.rss?limit=100",
]

# Il titolo ha spesso un suffisso libero dopo il numero del giorno
# ("- BONUS", "- UMBRIA SECONDA REGIONE A PERDERE...", "- BONUS (Pausa...)").
# Per questo si aggancia solo il prefisso fino al numero, mai il titolo intero.
TITLE_RE = re.compile(
    r"Conquista\s+delle\s+Province\s+d'?ITAGLIA\s*[-–—]\s*Giorno\s*0*(\d+)(?!\d)",
    re.IGNORECASE,
)


def fetch(url, attempts=3):
    """Scarica via curl, con urllib come ripiego.

    curl per primo perche' usa i certificati di sistema: l'interprete python.org
    non ha i root CA installati e urllib fallisce con CERTIFICATE_VERIFY_FAILED.
    """
    last = None
    for i in range(attempts):
        try:
            p = subprocess.run(
                ["curl", "-sS", "--fail", "--max-time", "30", "-A", UA,
                 "-H", "Accept: application/atom+xml", url],
                capture_output=True, text=True,
            )
            if p.returncode == 0 and p.stdout.strip():
                return p.stdout
            last = f"curl rc={p.returncode} {p.stderr.strip()[:200]}"
        except (OSError, subprocess.SubprocessError) as e:
            last = e
            try:
                req = urllib.request.Request(
                    url, headers={"User-Agent": UA, "Accept": "application/atom+xml"}
                )
                with urllib.request.urlopen(req, timeout=30) as r:
                    return r.read().decode("utf-8", "replace")
            except Exception as e2:
                last = f"{e} / {e2}"
        if i < attempts - 1:
            time.sleep(3 * (i + 1))  # backoff: aiuta sui 429
    raise RuntimeError(f"{url}: {last}")


def load_entries():
    # Cache locale: evita di martellare il feed (Reddit risponde 429 in fretta)
    # durante i test ripetuti. In produzione la variabile non e' impostata.
    cached = os.environ.get("CONQUISTA_FEED_FILE")
    if cached and os.path.exists(cached):
        return ET.parse(cached).getroot().findall("a:entry", NS)

    errors = []
    for url in FEEDS:
        try:
            root = ET.fromstring(fetch(url))
        except Exception as e:  # feed irraggiungibile o XML rotto: prova il prossimo
            errors.append(str(e))
            continue
        entries = root.findall("a:entry", NS)
        if entries:
            return entries
        errors.append(f"{url}: 0 entry")
    raise RuntimeError("nessun feed utilizzabile -> " + " | ".join(errors))


def entry_fields(e):
    author = (e.findtext("a:author/a:name", "", NS) or "").lstrip("/").removeprefix("u/")
    link = e.find("a:link", NS)
    return {
        "title": e.findtext("a:title", "", NS) or "",
        "author": author,
        "link": link.get("href") if link is not None else "",
        "content": html.unescape(e.findtext("a:content", "", NS) or ""),
    }


def strongs(fragment):
    """Nomi in <strong>, scartando i separatori di soli trattini."""
    out = []
    for m in re.findall(r"<strong>(.*?)</strong>", fragment, re.S):
        name = html.unescape(re.sub(r"<[^>]+>", "", m)).strip()
        if name and not re.fullmatch(r"[-–—\s]+", name):
            out.append(name)
    return out


def section(content, heading_re):
    """Testo che segue un <h1> fino all'<h1> successivo."""
    m = re.search(r"<h1>[^<]*?" + heading_re + r"[^<]*?</h1>", content, re.I)
    if not m:
        return None
    rest = content[m.end():]
    nxt = re.search(r"<h1>", rest)
    return rest[: nxt.start()] if nxt else rest


def parse_contenders(content, day):
    """Blocco "Scontro del Giorno N": "A contro B [contro C ...]".

    Il tipo si deduce dal NUMERO di contendenti, non dal titolo del post:
    duel = 2, bonus = 3+. Duelli e bonus usano lo stesso identico markup.
    """
    sec = section(content, rf"Scontro\s+del\s+Giorno\s*0*{day}\b")
    if sec is None:
        raise ValueError(f"blocco 'Scontro del Giorno {day}' non trovato")
    names = strongs(sec)
    if len(names) < 2:
        raise ValueError(f"contendenti illeggibili nel giorno {day}: {names!r}")
    return names, ("duel" if len(names) == 2 else "bonus")


def parse_previous(content):
    """Blocco "Scontro Precedente" -> {scores, winner, losers}.

    duel:  <strong>Treviso</strong> 27 - 46 <strong>Trento</strong>
    bonus: lista con "<rank>. <strong>Nome</strong> <punteggio>" e 👑 sul vincitore.
    """
    sec = section(content, r"Scontro\s+Precedente")
    if sec is None:
        raise ValueError("blocco 'Scontro Precedente' non trovato")

    scores = {}
    items = re.findall(r"<li>(.*?)</li>", sec, re.S)
    if len(items) >= 3:  # bonus
        for it in items:
            names = strongs(it)
            plain = html.unescape(re.sub(r"<[^>]+>", " ", it))
            nums = re.findall(r"(?<![\w/])(-?\d+)(?!\s*\.)", plain)
            if len(names) != 1 or not nums:
                raise ValueError(f"riga bonus illeggibile: {plain.strip()!r}")
            scores[names[0]] = int(nums[-1])
    else:  # duel
        m = re.search(
            r"<strong>(.*?)</strong>\s*(-?\d+)\s*[-–—]\s*(-?\d+)\s*<strong>(.*?)</strong>",
            sec,
            re.S,
        )
        if not m:
            raise ValueError("punteggi del duello precedente illeggibili")
        a, sa, sb, b = m.groups()
        a = html.unescape(re.sub(r"<[^>]+>", "", a)).strip()
        b = html.unescape(re.sub(r"<[^>]+>", "", b)).strip()
        scores = {a: int(sa), b: int(sb)}  # assegnazione PER NOME, non per posizione

    if len(scores) < 2:
        raise ValueError(f"troppi pochi punteggi: {scores!r}")
    best = max(scores.values())
    if list(scores.values()).count(best) > 1:
        raise ValueError(f"pareggio in testa, vincitore ambiguo: {scores!r}")
    winner = max(scores, key=scores.get)
    return {
        "scores": scores,
        "winner": winner,
        "losers": [p for p in scores if p != winner],
    }


def parse_table(content):
    """Tabella finale -> (province_rimaste, {provincia: eliminata_da})."""
    m = re.search(r"Province\s+rimaste:\s*(\d+)\s*/\s*(\d+)", content, re.I)
    if not m:
        raise ValueError("'Province rimaste: X/107' non trovato")
    remaining, total = int(m.group(1)), int(m.group(2))

    eliminated = {}
    for row in re.findall(r"<tr>(.*?)</tr>", content, re.S):
        cells = [
            html.unescape(re.sub(r"<[^>]+>", "", c)).strip()
            for c in re.findall(r"<t[dh][^>]*>(.*?)</t[dh]>", row, re.S)
        ]
        if len(cells) >= 3 and re.fullmatch(r"\d+", cells[0]):
            eliminated[cells[1]] = cells[2]
    return remaining, total, eliminated


def find_post(day):
    for e in load_entries():
        f = entry_fields(e)
        m = TITLE_RE.search(f["title"])
        if not m or int(m.group(1)) != day:
            continue
        if f["author"].lower() != AUTHOR.lower():
            continue
        return f
    return None


def find_post_by_url(url):
    """Post indicato per permalink: la .rss del post espone lo stesso markup.

    Le entry sono il post seguito dai commenti, quindi si tiene la prima entry
    dell'autore; il numero del giorno si legge dal titolo.
    """
    feed = url.split("?")[0].rstrip("/") + "/.rss"
    root = ET.fromstring(fetch(feed))
    for e in root.findall("a:entry", NS):
        f = entry_fields(e)
        if f["author"].lower() != AUTHOR.lower():
            continue
        m = TITLE_RE.search(f["title"])
        if m:
            return f, int(m.group(1))
    return None, None


def extract(f, day):
    contenders, kind = parse_contenders(f["content"], day)
    prev = parse_previous(f["content"])
    remaining, total, eliminated = parse_table(f["content"])
    imgs = re.findall(
        r"https://i\.redd\.it/[A-Za-z0-9._-]+\.(?:png|jpg|jpeg|webp)", f["content"]
    )
    if not imgs:
        raise ValueError("URL immagine (i.redd.it) non trovato")
    return {
        "day": day,
        "title": f["title"],
        "permalink": f["link"],
        "type": kind,
        "contenders": contenders,
        "image_url": imgs[0],
        "previous": prev,
        "remaining": remaining,
        "total": total,
        "eliminated": eliminated,
    }


def check():
    """Riparsa ogni post nel feed e confronta con i dati gia' in data.json."""
    data = json.load(open("data.json", encoding="utf-8"))
    known = {d["day"]: d for d in data["days"]}
    entries = load_entries()
    ok = fail = skip = 0
    for e in entries:
        f = entry_fields(e)
        m = TITLE_RE.search(f["title"])
        if not m or f["author"].lower() != AUTHOR.lower():
            continue
        day = int(m.group(1))
        if day < MIN_SUPPORTED_DAY:
            skip += 1
            continue
        try:
            got = extract(f, day)
        except Exception as exc:
            print(f"  giorno {day}: PARSE FALLITO: {exc}")
            fail += 1
            continue
        for label, a, b in [
            ("contendenti", got["contenders"], known.get(day, {}).get("contenders")),
            ("tipo", got["type"], known.get(day, {}).get("type")),
            (
                f"result giorno {day - 1}",
                got["previous"],
                (known.get(day - 1) or {}).get("result"),
            ),
        ]:
            if b is None:
                continue
            if label.startswith("result"):
                same = a["winner"] == b["winner"] and a["scores"] == b["scores"] and sorted(
                    a["losers"]
                ) == sorted(b["losers"])
            else:
                same = a == b
            if same:
                ok += 1
            else:
                fail += 1
                print(f"  giorno {day} {label}: atteso {b!r}, letto {a!r}")
    print(f"check: {ok} confronti OK, {fail} falliti, "
          f"{skip} post pre-giorno-{MIN_SUPPORTED_DAY} ignorati (formato legacy)")
    return 0 if fail == 0 else 1


def main():
    if "--check" in sys.argv:
        return check()
    if len(sys.argv) < 2:
        print(__doc__, file=sys.stderr)
        return 1
    arg = sys.argv[1]
    if arg.startswith("http"):
        try:
            f, day = find_post_by_url(arg)
        except Exception as e:
            print(f"ERRORE RETE: {e}", file=sys.stderr)
            return 1
        if f is None:
            print(f"nessun post di u/{AUTHOR} in {arg}", file=sys.stderr)
            return 2
    elif arg.isdigit():
        day = int(arg)
        try:
            f = find_post(day)
        except RuntimeError as e:
            print(f"ERRORE RETE: {e}", file=sys.stderr)
            return 1
    else:
        print(__doc__, file=sys.stderr)
        return 1
    if f is None:
        print(f"Giorno {day} non ancora pubblicato", file=sys.stderr)
        return 2
    try:
        out = extract(f, day)
    except ValueError as e:
        print(f"ERRORE PARSING: {e}", file=sys.stderr)
        return 1
    json.dump(out, sys.stdout, ensure_ascii=False, indent=1)
    print()
    return 0


if __name__ == "__main__":
    sys.exit(main())
