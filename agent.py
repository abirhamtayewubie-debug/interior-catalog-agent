#!/usr/bin/env python3
"""
Interior product catalog agent.

Reads a room-by-room design brief + a list of supplier websites, collects
products from each supplier, keeps the ones that fit each room, and writes a
catalog (HTML + CSV + JSON) organised Room -> Category -> Item, with product
links and images.

Categories (fixed order):
  Furniture | Fixtures & Fittings | Appliances & Equipment |
  Finishes & Materials | Lighting & Electrical | Decor & Soft Furnishings

Pipeline:
  1. Collect  - pull products from each supplier (Shopify feed or JSON-LD pages)
  2. Filter   - keyword/budget/size pre-filter against the brief
  3. Judge    - Claude looks at each shortlisted product (photo + details) and
                scores how well it fits the brief and mood board (optional;
                skipped with --no-ai or when no Claude credentials exist)
  4. Publish  - write output/catalog.html, catalog.csv, catalog.json, images/

Usage:
  python agent.py --brief config/brief.json --suppliers config/suppliers.json
  python agent.py --rooms "Kitchen,Master Bathroom"     # only some rooms
"""

from __future__ import annotations

import argparse
import base64
import csv
import html
import json
import mimetypes
import os
import re
import sys
import time
import urllib.parse
import urllib.request
import urllib.robotparser
from dataclasses import asdict, dataclass, field
from html.parser import HTMLParser
from pathlib import Path

USER_AGENT = "InteriorCatalogAgent/0.1 (+product research tool)"
MODEL = "claude-opus-5-5"


# ----------------------------------------------------------------------------
# Data model
# ----------------------------------------------------------------------------

@dataclass
class Product:
    supplier: str
    id: str
    title: str
    url: str
    image_url: str = ""
    price: float | None = None
    currency: str = ""
    description: str = ""
    product_type: str = ""
    tags: list[str] = field(default_factory=list)
    available: bool = True
    # filled in later
    room: str = ""
    category: str = ""
    item: str = ""
    keyword_score: float = 0.0
    ai_score: float | None = None
    reason: str = ""
    local_image: str = ""

    def text(self) -> str:
        return " ".join([self.title, self.product_type, " ".join(self.tags), self.description]).lower()


# ----------------------------------------------------------------------------
# HTTP helpers (polite: robots.txt + delay)
# ----------------------------------------------------------------------------

class Fetcher:
    def __init__(self, delay: float = 1.0):
        self.delay = delay
        self._robots: dict[str, urllib.robotparser.RobotFileParser] = {}
        self._last = 0.0

    def allowed(self, url: str) -> bool:
        parts = urllib.parse.urlsplit(url)
        root = f"{parts.scheme}://{parts.netloc}"
        if root not in self._robots:
            rp = urllib.robotparser.RobotFileParser(root + "/robots.txt")
            try:
                rp.read()
            except Exception:
                rp.allow_all = True
            self._robots[root] = rp
        return self._robots[root].can_fetch(USER_AGENT, url)

    def get(self, url: str, binary: bool = False):
        if not self.allowed(url):
            raise PermissionError(f"robots.txt disallows {url}")
        wait = self.delay - (time.time() - self._last)
        if wait > 0:
            time.sleep(wait)
        req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, "Accept": "*/*"})
        with urllib.request.urlopen(req, timeout=30) as resp:
            self._last = time.time()
            data = resp.read()
            if binary:
                return data, resp.headers.get_content_type()
            charset = resp.headers.get_content_charset() or "utf-8"
            return data.decode(charset, errors="replace")


def strip_html(s: str) -> str:
    return re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", " ", s or ""))).strip()


def to_float(v) -> float | None:
    try:
        return float(str(v).replace(",", ""))
    except (TypeError, ValueError):
        return None


# ----------------------------------------------------------------------------
# 1. Collect: supplier adapters
# ----------------------------------------------------------------------------

def collect_shopify(sup: dict, fetcher: Fetcher) -> list[Product]:
    """Shopify stores expose their catalog at /products.json (paged)."""
    base = sup["base_url"].rstrip("/")
    out: list[Product] = []
    for page in range(1, sup.get("max_pages", 5) + 1):
        data = json.loads(fetcher.get(f"{base}/products.json?limit=250&page={page}"))
        items = data.get("products", [])
        if not items:
            break
        for p in items:
            variants = p.get("variants") or [{}]
            images = p.get("images") or []
            tags = p.get("tags") or []
            if isinstance(tags, str):
                tags = [t.strip() for t in tags.split(",") if t.strip()]
            out.append(Product(
                supplier=sup["name"],
                id=str(p.get("id")),
                title=p.get("title", ""),
                url=f"{base}/products/{p.get('handle')}",
                image_url=images[0]["src"] if images else "",
                price=to_float(variants[0].get("price")),
                currency=sup.get("currency", ""),
                description=strip_html(p.get("body_html", ""))[:1500],
                product_type=p.get("product_type", ""),
                tags=tags,
                available=any(v.get("available", True) for v in variants),
            ))
    return out


class _LinkAndLdParser(HTMLParser):
    def __init__(self):
        super().__init__()
        self.links: list[str] = []
        self.ld_blocks: list[str] = []
        self.meta: dict[str, str] = {}
        self._in_ld = False
        self._buf: list[str] = []

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        if tag == "a" and a.get("href"):
            self.links.append(a["href"])
        elif tag == "script" and (a.get("type") or "").lower() == "application/ld+json":
            self._in_ld, self._buf = True, []
        elif tag == "meta" and a.get("property", "").startswith("og:"):
            self.meta[a["property"]] = a.get("content", "")

    def handle_data(self, data):
        if self._in_ld:
            self._buf.append(data)

    def handle_endtag(self, tag):
        if tag == "script" and self._in_ld:
            self._in_ld = False
            self.ld_blocks.append("".join(self._buf))


def _find_ld_products(node):
    if isinstance(node, list):
        for n in node:
            yield from _find_ld_products(n)
    elif isinstance(node, dict):
        t = node.get("@type")
        if t == "Product" or (isinstance(t, list) and "Product" in t):
            yield node
        for key in ("@graph", "itemListElement", "item"):
            if key in node:
                yield from _find_ld_products(node[key])


def _ld_image(img) -> str:
    if isinstance(img, list):
        img = img[0] if img else ""
    if isinstance(img, dict):
        img = img.get("url") or img.get("contentUrl") or ""
    return img or ""


def collect_jsonld(sup: dict, queries: list[str], fetcher: Fetcher) -> list[Product]:
    """Generic sites: run their search page, follow product links, read the
    schema.org Product data most shops embed for Google."""
    pattern = re.compile(sup["product_link_pattern"])
    out: list[Product] = []
    seen: set[str] = set()
    for q in queries:
        search_url = sup["search_url"].format(query=urllib.parse.quote_plus(q))
        try:
            page = fetcher.get(search_url)
        except Exception as e:
            print(f"   ! search failed ({q}): {e}")
            continue
        parser = _LinkAndLdParser()
        parser.feed(page)
        links = []
        for href in parser.links:
            full = urllib.parse.urljoin(search_url, href).split("#")[0]
            if pattern.search(urllib.parse.urlsplit(full).path) and full not in seen:
                seen.add(full)
                links.append(full)
        for link in links[: sup.get("max_products_per_query", 12)]:
            try:
                p = _parse_product_page(sup, link, fetcher.get(link))
            except Exception as e:
                print(f"   ! {link}: {e}")
                continue
            if p:
                out.append(p)
    return out


def _parse_product_page(sup: dict, url: str, page: str) -> Product | None:
    parser = _LinkAndLdParser()
    parser.feed(page)
    for block in parser.ld_blocks:
        try:
            data = json.loads(block)
        except json.JSONDecodeError:
            continue
        for node in _find_ld_products(data):
            offers = node.get("offers") or {}
            if isinstance(offers, list):
                offers = offers[0] if offers else {}
            extra = [str(node.get(k)) for k in ("color", "material", "category") if node.get(k)]
            return Product(
                supplier=sup["name"],
                id=str(node.get("sku") or node.get("productID") or url),
                title=node.get("name", ""),
                url=node.get("url") and urllib.parse.urljoin(url, node["url"]) or url,
                image_url=urllib.parse.urljoin(url, _ld_image(node.get("image"))) if node.get("image") else parser.meta.get("og:image", ""),
                price=to_float(offers.get("price") or offers.get("lowPrice")),
                currency=offers.get("priceCurrency", sup.get("currency", "")),
                description=strip_html(node.get("description", ""))[:1500],
                product_type=str(node.get("category", "")),
                tags=extra,
                available="OutOfStock" not in str(offers.get("availability", "")),
            )
    if parser.meta.get("og:title"):  # fallback: Open Graph only
        return Product(supplier=sup["name"], id=url, title=parser.meta["og:title"], url=url,
                       image_url=parser.meta.get("og:image", ""),
                       description=parser.meta.get("og:description", ""))
    return None



# ----------------------------------------------------------------------------
# Brief -> slots (one slot = one item to source in one room)
# ----------------------------------------------------------------------------

CATEGORIES = [
    "Furniture",
    "Fixtures & Fittings",
    "Appliances & Equipment",
    "Finishes & Materials",
    "Lighting & Electrical",
    "Decor & Soft Furnishings",
]
STYLE_KEYS = ("style_keywords", "colors", "materials", "avoid", "strict_avoid", "notes")


@dataclass
class Slot:
    room: str
    category: str
    item: str
    query: str
    keywords: list[str]
    exclude_keywords: list[str]
    budget_max: float | None
    count: int
    requirements: str
    min_score: float
    ai_candidates: int
    style: dict

    @property
    def key(self) -> str:
        return f"{self.room} | {self.category} | {self.item}"


def build_slots(brief: dict, only_rooms: set[str] | None) -> list[Slot]:
    """Flatten rooms -> categories -> items. A room's "style" overrides any
    project-level style key it sets (e.g. a colourful children's room)."""
    base_style = {k: brief["style"][k] for k in STYLE_KEYS if k in brief.get("style", {})}
    slots = []
    for room in brief["rooms"]:
        name = room["name"]
        if not room.get("enabled", True):
            continue
        if only_rooms and name.lower() not in only_rooms:
            continue
        style = {**base_style, **room.get("style", {})}
        room_exclude = room.get("exclude_keywords", [])
        if room.get("notes"):
            style["notes"] = (style.get("notes", "") + f"\nRoom notes: {room['notes']}").strip()
        for cat, items in room.get("categories", {}).items():
            if cat not in CATEGORIES:
                print(f"   ! {name}: unknown category '{cat}' (use one of {CATEGORIES})")
            for it in items:
                if isinstance(it, str):
                    it = {"item": it}
                label = it["item"]
                slots.append(Slot(
                    room=name, category=cat, item=label,
                    query=it.get("query", label),
                    keywords=it.get("keywords", [label]),
                    exclude_keywords=it.get("exclude_keywords", []) + room_exclude,
                    budget_max=it.get("budget_max"),
                    count=it.get("count", brief.get("defaults", {}).get("count", 3)),
                    requirements=it.get("requirements", ""),
                    min_score=it.get("min_score", brief.get("defaults", {}).get("min_score", 6)),
                    ai_candidates=it.get("ai_candidates", brief.get("defaults", {}).get("ai_candidates", 6)),
                    style=style,
                ))
    return slots


def collect_all(suppliers: list[dict], slots: list[Slot], fetcher: Fetcher) -> list[Product]:
    queries = sorted({s.query for s in slots})  # same search shared by every room
    products: list[Product] = []
    for sup in suppliers:
        print(f"-> {sup['name']} ({sup['type']})")
        try:
            if sup["type"] == "shopify":
                got = collect_shopify(sup, fetcher)
            elif sup["type"] == "jsonld":
                got = collect_jsonld(sup, queries, fetcher)
            else:
                print(f"   ! unknown supplier type {sup['type']}")
                continue
        except Exception as e:
            print(f"   ! failed: {e}")
            continue
        print(f"   {len(got)} products")
        products.extend(got)
    # the same product can come back from several searches
    unique = {(p.supplier, p.id): p for p in products}
    return list(unique.values())


# ----------------------------------------------------------------------------
# 2. Filter: keyword + budget pre-filter
# ----------------------------------------------------------------------------

def _hits(text: str, words: list[str]) -> list[str]:
    return [w for w in words if re.search(r"\b" + re.escape(w.lower()) + r"(s|es)?\b", text)]


def prefilter(products: list[Product], slots: list[Slot]) -> dict[str, list[Product]]:
    by_slot: dict[str, list[Product]] = {}
    for s in slots:
        st = s.style
        picked = []
        for p in products:
            t = p.text()
            title_t = (p.title + " " + p.product_type).lower()
            if not p.available or not _hits(title_t, s.keywords) or _hits(title_t, s.exclude_keywords):
                continue
            if s.budget_max and p.price is not None and p.price > s.budget_max:
                continue
            if st.get("strict_avoid", True) and _hits(t, st.get("avoid", [])):
                continue
            score = (2.0 * len(_hits(t, st.get("style_keywords", [])))
                     + 1.5 * len(_hits(t, st.get("colors", [])))
                     + 1.5 * len(_hits(t, st.get("materials", [])))
                     - 4.0 * len(_hits(t, st.get("avoid", []))))
            picked.append(Product(**{**asdict(p), "room": s.room, "category": s.category,
                                     "item": s.item, "keyword_score": round(score, 1)}))
        picked.sort(key=lambda x: x.keyword_score, reverse=True)
        by_slot[s.key] = picked
    return by_slot


# ----------------------------------------------------------------------------
# 3. Judge: Claude scores fit using product photos + mood board
# ----------------------------------------------------------------------------

SUPPORTED_IMAGE_TYPES = {"image/jpeg", "image/png", "image/gif", "image/webp"}

JUDGE_SCHEMA = {
    "type": "object",
    "properties": {
        "results": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "index": {"type": "integer"},
                    "score": {"type": "number"},
                    "reason": {"type": "string"},
                },
                "required": ["index", "score", "reason"],
                "additionalProperties": False,
            },
        }
    },
    "required": ["results"],
    "additionalProperties": False,
}

JUDGE_SYSTEM = (
    "You are a senior interior designer selecting products for a client catalog. "
    "Judge each candidate on visual fit with the room's brief and the mood board (style, "
    "colour, material, proportion, finish), then on practical fit for that specific room "
    "(size, durability, moisture or child safety where relevant, price vs budget). "
    "Score 0-10 where 8+ means you would confidently present it to the client, and give a "
    "one-sentence reason a client would understand. Be critical: a product that merely "
    "matches the item type but clashes with the room's style scores below 5."
)


def _image_block(data: bytes, mime: str) -> dict | None:
    if mime not in SUPPORTED_IMAGE_TYPES or len(data) > 4_500_000:
        return None
    return {"type": "image", "source": {"type": "base64", "media_type": mime,
                                        "data": base64.standard_b64encode(data).decode()}}


def _load_images(refs: list[str], fetcher: Fetcher, base_dir: Path) -> list[dict]:
    blocks = []
    for ref in refs:
        try:
            if ref.startswith(("http://", "https://")):
                data, mime = fetcher.get(ref, binary=True)
            else:
                path = (base_dir / ref).resolve()
                data, mime = path.read_bytes(), mimetypes.guess_type(path.name)[0] or ""
            b = _image_block(data, mime)
            if b:
                blocks.append(b)
        except Exception as e:
            print(f"   ! mood board image {ref}: {e}")
    return blocks


def style_text(project: str, room: str, style: dict) -> str:
    lines = [f"Project: {project}", f"Room: {room}"]
    for k in ("style_keywords", "colors", "materials", "avoid"):
        if style.get(k):
            lines.append(f"{k.replace('_', ' ').title()}: {', '.join(style[k])}")
    if style.get("notes"):
        lines.append(f"Designer notes: {style['notes']}")
    return "\n".join(lines)


def ai_judge(by_slot: dict[str, list[Product]], slots: list[Slot], brief: dict,
             fetcher: Fetcher, image_cache: dict, base_dir: Path) -> None:
    import anthropic  # imported lazily so --no-ai works without the SDK

    client = anthropic.Anthropic()
    project_mood = _load_images(brief.get("mood_board_images", []), fetcher, base_dir)
    room_mood: dict[str, list[dict]] = {}
    for room in brief["rooms"]:
        if room.get("mood_board_images"):
            room_mood[room["name"]] = _load_images(room["mood_board_images"], fetcher, base_dir)

    for s in slots:
        cands = by_slot.get(s.key, [])[: s.ai_candidates]
        if not cands:
            continue
        print(f"   judging {len(cands)} x {s.key}")
        content: list[dict] = [{"type": "text", "text": style_text(brief.get("project", ""), s.room, s.style)}]
        mood = room_mood.get(s.room) or project_mood
        if mood:
            content.append({"type": "text", "text": "Mood board:"})
            content.extend(mood)
        content.append({"type": "text", "text":
                        f"Category: {s.category}. Item: {s.item}. "
                        f"Requirements: {s.requirements or 'none'}. "
                        f"Budget max: {s.budget_max or 'n/a'}.\nCandidates follow."})
        for i, p in enumerate(cands):
            price = f"{p.price} {p.currency}" if p.price is not None else "unknown"
            content.append({"type": "text", "text":
                            f"[{i}] {p.title} - {p.supplier} - price {price}\n{p.description[:600]}"})
            img = image_cache.get(p.image_url)
            if img:
                b = _image_block(*img)
                if b:
                    content.append(b)
        content.append({"type": "text", "text": "Score every candidate by its [index]."})

        try:
            resp = client.beta.messages.create(
                model=MODEL,
                max_tokens=16000,
                betas=["server-side-fallback-2026-07-01"],
                fallbacks="default",
                output_config={"effort": "medium",
                               "format": {"type": "json_schema", "schema": JUDGE_SCHEMA}},
                system=JUDGE_SYSTEM,
                messages=[{"role": "user", "content": content}],
            )
        except anthropic.APIStatusError as e:
            print(f"   ! Claude API error ({e.status_code}); keeping keyword ranking for {s.key}")
            continue
        except anthropic.APIConnectionError as e:
            print(f"   ! could not reach Claude ({e}); keeping keyword ranking for {s.key}")
            continue
        if resp.stop_reason != "end_turn":
            print(f"   ! Claude stopped ({resp.stop_reason}); keeping keyword ranking for {s.key}")
            continue
        text = "".join(b.text for b in resp.content if b.type == "text")
        for r in json.loads(text)["results"]:
            if 0 <= r["index"] < len(cands):
                cands[r["index"]].ai_score = float(r["score"])
                cands[r["index"]].reason = r["reason"]
        by_slot[s.key] = sorted(cands, key=lambda p: (p.ai_score or 0), reverse=True)


def has_claude_credentials() -> bool:
    try:
        import anthropic  # noqa: F401
    except ImportError:
        return False
    if os.environ.get("ANTHROPIC_API_KEY") or os.environ.get("ANTHROPIC_AUTH_TOKEN"):
        return True
    return (Path.home() / ".config" / "anthropic").exists()  # `ant auth login` profile


# ----------------------------------------------------------------------------
# 4. Publish
# ----------------------------------------------------------------------------

def download_images(products: list[Product], fetcher: Fetcher, img_dir: Path, cache: dict) -> None:
    img_dir.mkdir(parents=True, exist_ok=True)
    for p in products:
        if not p.image_url:
            continue
        if p.image_url not in cache:
            try:
                cache[p.image_url] = fetcher.get(p.image_url, binary=True)
            except Exception as e:
                print(f"   ! image {p.image_url}: {e}")
                cache[p.image_url] = None
        got = cache[p.image_url]
        if got:
            data, mime = got
            ext = mimetypes.guess_extension(mime) or ".jpg"
            safe = re.sub(r"[^a-zA-Z0-9]+", "-", f"{p.supplier}-{p.id}")[:80]
            path = img_dir / f"{safe}{ext}"
            path.write_bytes(data)
            p.local_image = f"images/{path.name}"


def _slug(s: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", s.lower()).strip("-")


def write_outputs(selection: dict[str, list[Product]], slots: list[Slot], brief: dict, out: Path,
                  embed_images: bool = False) -> None:
    out.mkdir(parents=True, exist_ok=True)
    rows = [p for s in slots for p in selection.get(s.key, [])]
    with open(out / "catalog.json", "w") as f:
        json.dump({"brief": brief, "products": [asdict(p) for p in rows]}, f, indent=2)
    with open(out / "catalog.csv", "w", newline="") as f:
        w = csv.writer(f)
        w.writerow(["room", "category", "item", "option", "title", "supplier", "price", "currency",
                     "score", "reason", "url", "image_url"])
        for s in slots:
            for n, p in enumerate(selection.get(s.key, []), 1):
                score = p.ai_score if p.ai_score is not None else p.keyword_score
                w.writerow([s.room, s.category, s.item, n, p.title, p.supplier, p.price, p.currency,
                            score, p.reason, p.url, p.image_url])

    e = html.escape
    rooms = list(dict.fromkeys(s.room for s in slots))

    # Summary: per room x category, how many items found and the cost of the first pick
    head = "".join(f"<th>{e(c)}</th>" for c in CATEGORIES)
    summary_rows = []
    grand = 0.0
    for room in rooms:
        cells, room_total = [], 0.0
        for cat in CATEGORIES:
            rs = [s for s in slots if s.room == room and s.category == cat]
            if not rs:
                cells.append('<td class="na">-</td>')
                continue
            found = sum(1 for s in rs if selection.get(s.key))
            cost = sum(selection[s.key][0].price or 0 for s in rs if selection.get(s.key))
            room_total += cost
            cls = "ok" if found == len(rs) else ("part" if found else "none")
            cells.append(f'<td class="{cls}">{found}/{len(rs)}<br><small>{cost:,.0f}</small></td>')
        grand += room_total
        summary_rows.append(f'<tr><th><a href="#{_slug(room)}">{e(room)}</a></th>{"".join(cells)}'
                            f'<td class="total">{room_total:,.0f}</td></tr>')
    summary = (f'<table class="summary"><thead><tr><th>Room</th>{head}<th>Est. total*</th></tr></thead>'
               f'<tbody>{"".join(summary_rows)}</tbody>'
               f'<tfoot><tr><th colspan="{len(CATEGORIES) + 1}">Project estimate*</th>'
               f'<td class="total">{grand:,.0f}</td></tr></tfoot></table>'
               '<p class="footnote">Cells show items sourced / items requested, and the price of the '
               'first-choice option. *Sum of first choices; excludes items not yet found, delivery and installation.</p>')

    def img_src(p: Product) -> str:
        if embed_images and p.local_image:
            path = out / p.local_image
            mime = mimetypes.guess_type(path.name)[0] or "image/jpeg"
            return f"data:{mime};base64," + base64.standard_b64encode(path.read_bytes()).decode()
        return p.local_image or p.image_url

    def card(p: Product) -> str:
        img = img_src(p)
        score = (f"{p.ai_score:.1f}/10 fit" if p.ai_score is not None
                 else f"keyword match {p.keyword_score:g}")
        price = f"{p.price:,.2f} {e(p.currency)}" if p.price is not None else "Price on request"
        reason = f'<p class="reason">{e(p.reason)}</p>' if p.reason else ""
        return f"""
        <article class="card">
          <a href="{e(p.url)}" target="_blank" rel="noopener"><img src="{e(img)}" alt="{e(p.title)}" loading="lazy"></a>
          <div class="body">
            <p class="supplier">{e(p.supplier)}</p>
            <h5><a href="{e(p.url)}" target="_blank" rel="noopener">{e(p.title)}</a></h5>
            <p class="price">{price}</p>
            <p class="score">{e(score)}</p>
            {reason}
            <a class="link" href="{e(p.url)}" target="_blank" rel="noopener">View on supplier site →</a>
          </div>
        </article>"""

    room_sections = []
    for room in rooms:
        cat_sections = []
        for cat in CATEGORIES:
            rs = [s for s in slots if s.room == room and s.category == cat]
            if not rs:
                continue
            items_html = []
            for s in rs:
                ps = selection.get(s.key, [])
                cards = "".join(card(p) for p in ps) or \
                    '<p class="empty">Not found yet - add a supplier that carries this, or widen its keywords.</p>'
                req = f'<span class="req">{e(s.requirements)}</span>' if s.requirements else ""
                items_html.append(f'<div class="item"><h4>{e(s.item)} {req}</h4><div class="grid">{cards}</div></div>')
            cat_sections.append(f'<div class="cat"><h3>{e(cat)}</h3>{"".join(items_html)}</div>')
        room_style = next((r.get("style", {}) for r in brief["rooms"] if r["name"] == room), {})
        style_line = ""
        if room_style:
            bits = [", ".join(room_style[k]) for k in ("style_keywords", "colors") if room_style.get(k)]
            style_line = f'<p class="roomstyle">Room style: {e(" · ".join(bits))}</p>' if bits else ""
        room_sections.append(f'<section class="room" id="{_slug(room)}"><h2>{e(room)}</h2>'
                             f'{style_line}{"".join(cat_sections)}</section>')

    nav = "".join(f'<a href="#{_slug(r)}">{e(r)}</a>' for r in rooms)
    st = brief.get("style", {})
    doc = f"""<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>{e(brief.get('project', 'Product catalog'))}</title>
<style>
  body {{ font-family: Georgia, 'Times New Roman', serif; margin: 0; background: #f7f4ef; color: #2b2724; }}
  header {{ padding: 48px 6vw 24px; }}
  header h1 {{ font-weight: normal; font-size: 2.2rem; margin: 0 0 8px; }}
  header p, .footnote, .roomstyle {{ margin: 4px 0; color: #6b625a; font-family: system-ui, sans-serif; font-size: .9rem; }}
  nav {{ position: sticky; top: 0; z-index: 2; background: #2b2724; padding: 10px 6vw; display: flex; flex-wrap: wrap; gap: 4px 18px;
         font-family: system-ui, sans-serif; font-size: .85rem; }}
  nav a {{ color: #f7f4ef; text-decoration: none; }}
  nav a:hover {{ text-decoration: underline; }}
  .overview {{ padding: 8px 6vw 24px; overflow-x: auto; }}
  .summary {{ border-collapse: collapse; font-family: system-ui, sans-serif; font-size: .82rem; background: #fff; min-width: 900px; }}
  .summary th, .summary td {{ border: 1px solid #e6dfd4; padding: 8px 10px; text-align: center; }}
  .summary tbody th {{ text-align: left; font-weight: 600; }}
  .summary a {{ color: inherit; }}
  .summary small {{ color: #6b625a; }}
  .summary td.ok {{ background: #eef3ec; }} .summary td.part {{ background: #fbf4e3; }}
  .summary td.none {{ background: #f8ebe8; }} .summary td.na {{ color: #b8ad9f; }}
  .summary .total {{ font-weight: 600; }}
  .room {{ padding: 32px 6vw 8px; border-top: 1px solid #ddd5c8; scroll-margin-top: 48px; }}
  .room h2 {{ font-weight: normal; font-size: 1.9rem; margin: 0 0 4px; }}
  .cat h3 {{ font-family: system-ui, sans-serif; font-size: .78rem; letter-spacing: .12em; text-transform: uppercase;
            color: #8a7f73; margin: 28px 0 4px; border-bottom: 1px solid #ddd5c8; padding-bottom: 6px; }}
  .item h4 {{ font-weight: normal; font-size: 1.2rem; margin: 14px 0 10px; }}
  .req {{ font-family: system-ui, sans-serif; font-size: .8rem; color: #8a7f73; margin-left: 8px; }}
  .grid {{ display: grid; grid-template-columns: repeat(auto-fill, minmax(220px, 1fr)); gap: 20px; }}
  .card {{ background: #fff; border: 1px solid #e6dfd4; display: flex; flex-direction: column; }}
  .card img {{ width: 100%; aspect-ratio: 1; object-fit: cover; background: #eee8de; display: block; }}
  .body {{ padding: 12px 14px 16px; font-family: system-ui, sans-serif; font-size: .86rem; }}
  .body h5 {{ font-family: Georgia, serif; font-weight: normal; font-size: 1rem; margin: 2px 0 6px; }}
  .body h5 a {{ color: inherit; text-decoration: none; }}
  .supplier {{ text-transform: uppercase; letter-spacing: .08em; font-size: .68rem; color: #8a7f73; margin: 0; }}
  .price {{ margin: 0 0 4px; font-weight: 600; }}
  .score {{ margin: 0 0 6px; color: #5d7a5a; }}
  .reason {{ margin: 0 0 10px; color: #4a443e; line-height: 1.4; }}
  .link {{ color: #2b2724; }}
  .empty {{ color: #8a7f73; font-family: system-ui, sans-serif; font-size: .88rem; margin: 0 0 8px; }}
  @media print {{ nav {{ display: none; }} .room {{ break-before: page; }} }}
</style></head>
<body>
<header>
  <h1>{e(brief.get('project', 'Product catalog'))}</h1>
  <p>Style: {e(', '.join(st.get('style_keywords', [])))}</p>
  <p>Palette: {e(', '.join(st.get('colors', [])))} &middot; Materials: {e(', '.join(st.get('materials', [])))}</p>
  <p>Generated {time.strftime('%Y-%m-%d %H:%M')} - prices and stock should be confirmed with suppliers.</p>
</header>
<nav><a href="#overview">Overview</a>{nav}</nav>
<div class="overview" id="overview"><h2 style="font-weight:normal">Overview</h2>{summary}</div>
{''.join(room_sections)}
</body></html>"""
    (out / "catalog.html").write_text(doc)


# ----------------------------------------------------------------------------
# Main
# ----------------------------------------------------------------------------

def main() -> int:
    ap = argparse.ArgumentParser(description="Build a room-by-room interior product catalog from supplier sites.")
    ap.add_argument("--brief", default="config/brief.json")
    ap.add_argument("--suppliers", default="config/suppliers.json")
    ap.add_argument("--out", default="output")
    ap.add_argument("--rooms", help='comma-separated room names to run, e.g. "Kitchen,Living Room"')
    ap.add_argument("--no-ai", action="store_true", help="skip Claude; rank by keywords only")
    ap.add_argument("--delay", type=float, default=1.0, help="seconds between requests to a site")
    ap.add_argument("--embed-images", action="store_true",
                    help="put images inside catalog.html so it is a single file you can email")
    args = ap.parse_args()

    brief_path = Path(args.brief)
    brief = json.loads(brief_path.read_text())
    suppliers = json.loads(Path(args.suppliers).read_text())["suppliers"]
    out = Path(args.out)
    fetcher = Fetcher(delay=args.delay)

    only = {r.strip().lower() for r in args.rooms.split(",")} if args.rooms else None
    slots = build_slots(brief, only)
    if not slots:
        print("No rooms/items selected - check --rooms and the brief.")
        return 1
    print(f"Sourcing {len(slots)} items across {len({s.room for s in slots})} rooms")

    print("1. Collecting products")
    products = collect_all(suppliers, slots, fetcher)
    if not products:
        print("No products collected - check supplier URLs.")
        return 1

    print("2. Filtering against each room's brief")
    by_slot = prefilter(products, slots)
    found = sum(1 for s in slots if by_slot.get(s.key))
    print(f"   candidates found for {found}/{len(slots)} items")

    image_cache: dict = {}
    use_ai = not args.no_ai and has_claude_credentials()
    shortlist = [p for s in slots for p in by_slot.get(s.key, [])[: s.ai_candidates]]
    print(f"   downloading {len(shortlist)} product images")
    download_images(shortlist, fetcher, out / "images", image_cache)

    if use_ai:
        calls = sum(1 for s in slots if by_slot.get(s.key))
        print(f"3. Claude is judging visual fit ({calls} requests)")
        ai_judge(by_slot, slots, brief, fetcher, image_cache, brief_path.parent)
    else:
        print("3. Skipping AI judging (--no-ai, or no Claude credentials / SDK) - keyword ranking only")

    selection = {}
    for s in slots:
        ps = by_slot.get(s.key, [])
        if use_ai:
            ps = [p for p in ps if p.ai_score is None or p.ai_score >= s.min_score]
        selection[s.key] = ps[: s.count]

    print("4. Writing catalog")
    write_outputs(selection, slots, brief, out, embed_images=args.embed_images)
    total = sum(len(v) for v in selection.values())
    print(f"Done: {total} product options -> {out / 'catalog.html'}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
