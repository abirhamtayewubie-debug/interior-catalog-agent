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
import urllib.error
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
    recommended: bool = False
    cohesion_note: str = ""
    source_queries: list[str] = field(default_factory=list)  # found in a category chosen for these

    def text(self) -> str:
        return " ".join([self.title, self.product_type, " ".join(self.tags), self.description]).lower()


# ----------------------------------------------------------------------------
# HTTP helpers (polite: robots.txt + delay)
# ----------------------------------------------------------------------------

class Fetcher:
    def __init__(self, delay: float = 1.0, cache_dir: Path | None = None, cache_hours: float = 24):
        self.delay = delay
        self.cache_dir = cache_dir
        self.cache_seconds = cache_hours * 3600
        if cache_dir:
            cache_dir.mkdir(parents=True, exist_ok=True)
        self._robots: dict[str, urllib.robotparser.RobotFileParser] = {}
        self._last = 0.0

    def allowed(self, url: str) -> bool:
        parts = urllib.parse.urlsplit(url)
        root = f"{parts.scheme}://{parts.netloc}"
        if root not in self._robots:
            rp = urllib.robotparser.RobotFileParser(root + "/robots.txt")
            # fetch robots.txt with our own User-Agent (some sites refuse Python's default one)
            req = urllib.request.Request(root + "/robots.txt", headers={"User-Agent": USER_AGENT})
            try:
                with urllib.request.urlopen(req, timeout=30) as resp:
                    rp.parse(resp.read().decode("utf-8", errors="replace").splitlines())
            except urllib.error.HTTPError as e:
                if e.code in (401, 403):
                    rp.disallow_all = True   # standard: forbidden robots.txt means stay out
                else:
                    rp.allow_all = True      # no robots.txt: everything allowed
            except Exception:
                rp.allow_all = True
            self._robots[root] = rp
        return self._robots[root].can_fetch(USER_AGENT, url)

    def get(self, url: str, binary: bool = False):
        cached = self._cache_path(url)
        if cached and cached.exists() and time.time() - cached.stat().st_mtime < self.cache_seconds:
            meta = json.loads(cached.with_suffix(".json").read_text())
            data = cached.read_bytes()
            return (data, meta["type"]) if binary else data.decode(meta.get("charset") or "utf-8", errors="replace")
        if not self.allowed(url):
            raise PermissionError(f"robots.txt disallows {url}")
        wait = self.delay - (time.time() - self._last)
        if wait > 0:
            time.sleep(wait)
        req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, "Accept": "*/*"})
        with urllib.request.urlopen(req, timeout=30) as resp:
            self._last = time.time()
            data = resp.read()
            ctype = resp.headers.get_content_type()
            charset = resp.headers.get_content_charset() or "utf-8"
            if cached:
                cached.write_bytes(data)
                cached.with_suffix(".json").write_text(json.dumps({"url": url, "type": ctype, "charset": charset}))
            if binary:
                return data, ctype
            return data.decode(charset, errors="replace")

    def _cache_path(self, url: str) -> Path | None:
        if not self.cache_dir:
            return None
        import hashlib
        return self.cache_dir / hashlib.sha1(url.encode()).hexdigest()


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
    if parser.meta.get("og:title") and "product" in parser.meta.get("og:type", "").lower():
        # fallback: Open Graph product tags only (skips category/brand pages)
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


# ---- MOHD (shop.mohd.it, Milan) ----------------------------------------------
# MOHD's robots.txt disallows site search, so products are discovered through
# its category pages (listed in its public category sitemap). Listing pages
# embed name/brand/price/image for 40 products each; product pages add the
# description, designer and lead time.

# item words -> words used in MOHD category paths
MOHD_SYNONYMS = {
    "rug": ["carpet"], "runner": ["carpet"], "doormat": ["carpet"], "play mat": ["carpet"],
    "couch": ["sofa"], "sectional": ["corner", "modular"], "faucet": ["faucet", "tap"],
    "mixer": ["tap"], "tap": ["tap"], "basin": ["wash basin"], "washbasin": ["wash basin"],
    "sink": ["sink", "wash basin"], "flooring": ["parquet", "porcelain stoneware"],
    "floor tile": ["porcelain stoneware", "stone marble"], "wall tile": ["porcelain stoneware"],
    "backsplash": ["porcelain stoneware"], "zellige": ["porcelain stoneware"],
    "marble": ["stone marble"], "stone": ["stone marble"], "countertop": ["stone marble"],
    "wallpaper": ["wallpaper"], "panel": ["boiserie"], "art": ["painting print"],
    "artwork": ["painting print"], "print": ["painting print"], "wall decor": ["painting print"],
    "plant": ["artificial plant", "plant pot planter"], "planter": ["plant pot planter"],
    "pendant": ["chandelier"], "chandelier": ["chandelier"], "under cabinet": ["led lamp"],
    "led strip": ["led lamp"], "display cabinet": ["cabinet cupboard"], "cabinet": ["cabinet cupboard"], "ceiling light": ["ceiling lamp"],
    "flush mount": ["ceiling lamp"], "downlight": ["ceiling lamp", "architectural"],
    "recessed": ["architectural"], "wall light": ["wall lamp"], "sconce": ["wall lamp"],
    "vanity light": ["wall lamp", "mirror lamp"], "mirror light": ["mirror lamp"],
    "bedside lamp": ["bedside lamp"], "night light": ["kids lighting", "bedside lamp"],
    "bedside table": ["bedside table"], "nightstand": ["bedside table"],
    "dresser": ["dresser"], "chest of drawers": ["dresser"], "sideboard": ["cabinet cupboard"],
    "buffet": ["cabinet cupboard"], "credenza": ["cabinet cupboard"], "media unit": ["tv stand"],
    "media console": ["tv stand"], "tv unit": ["tv stand"], "bookcase": ["bookshelf"],
    "shelving": ["bookshelf", "wall unit"], "shelf": ["bookshelf"], "wardrobe": ["wardrobe"],
    "closet": ["wardrobe"], "stool": ["high stool"], "kids bed": ["kids bed cot"],
    "single bed": ["single", "kids bed cot"], "bed frame": ["double"], "bed": ["double"],
    "kids chair": ["children seating"], "desk": ["desk"], "toy storage": ["kids design", "storage"],
    "bedding": ["linen duvet"], "duvet cover": ["linen duvet"], "sheet set": ["linen duvet"],
    "towel": ["bath towel"], "bath mat": ["bathroom rug"], "towel rail": ["bathroom accessory"],
    "robe hook": ["bathroom accessory"], "soap dispenser": ["bathroom accessory"],
    "toilet roll holder": ["bathroom accessory"], "toilet": ["bathroom furniture", "sanitary"],
    "bathtub": ["tub"], "freestanding bath": ["tub"], "bath filler": ["tap", "faucet"],
    "vanity": ["bathroom furniture"], "shower": ["shower"], "curtain": ["fabric"],
    "drape": ["fabric"], "blind": ["fabric"], "cushion": ["cushion blanket"], "throw": ["cushion blanket"],
    "pillow": ["cushion blanket"], "vase": ["vase"], "centerpiece": ["centerpiece"],
    "fruit bowl": ["centerpiece", "bowl"], "canister": ["jar container"], "board": ["kitchen accessory"],
    "handle": ["handle"], "door handle": ["handle"], "knob": ["handle"], "pull": ["handle"],
    "coat rack": ["coat rack"], "coat hook": ["coat rack", "wall coat hanger"],
    "console": ["console table"], "console table": ["console table"], "bench": ["bench"],
    "shoe cabinet": ["hallway"], "shoe storage": ["hallway"], "ottoman": ["pouf"], "pouf": ["pouf"],
    "refrigerator": ["refrigerator"], "fridge": ["refrigerator"], "oven": ["oven"],
    "cooktop": ["hob"], "hob": ["hob"], "induction": ["induction hob"], "range hood": ["hood"],
    "extractor": ["hood"], "cooker hood": ["hood"], "dishwasher": ["dishwasher"],
    "microwave": ["microwave", "oven"], "kitchen cabinet": ["kitchen"], "speaker": ["hi tech audio"],
    "soundbar": ["hi tech audio"], "sound bar": ["hi tech audio"], "tv": ["hi tech audio"],
    "television": ["hi tech audio"], "heated towel": ["radiator"], "towel warmer": ["radiator"],
    "exhaust fan": ["fan"], "extractor fan": ["fan"], "switch": ["light accessory"],
    "socket": ["light accessory"], "lounge chair": ["armchair", "lounge"],
    "accent chair": ["armchair"], "armchair": ["armchair"], "dining chair": ["chair"],
    "dining table": ["dining table"], "coffee table": ["coffee table"], "side table": ["side table", "small table"],
    "game table": ["gaming table"], "bistro table": ["bar table bistro"], "kitchen table": ["dining table"],
    "storage box": ["decorative box"], "basket": ["basket", "decorative box"],
}


def _mohd_words(s: str) -> list[str]:
    words = re.findall(r"[a-z]+", s.lower().replace("&", " "))
    out = []
    for w in words:
        if w.endswith("ies") and len(w) > 4:
            w = w[:-3] + "y"
        elif w.endswith(("ches", "shes", "xes")):
            w = w[:-2]
        elif w.endswith("s") and not w.endswith("ss") and len(w) > 3:
            w = w[:-1]
        out.append(w)
    return out


def _brand_key(name: str) -> str:
    return re.sub(r"[^a-z0-9]", "", name.lower().replace("&", "e").replace(" and ", "e"))


def _mohd_next_data(page: str) -> dict:
    m = re.search(r'<script id="__NEXT_DATA__" type="application/json">(.*?)</script>', page, re.S)
    return json.loads(m.group(1)) if m else {}


def _mohd_image(base: str, path: str, size: int = 800) -> str:
    if not path:
        return ""
    if path.startswith("http"):
        return path
    return f"{base}/cache/image/width={size},height={size},fit=pad,background=white,format=jpeg/{path.lstrip('/')}"


def _mohd_categories(sup: dict, fetcher: Fetcher) -> list[str]:
    xml = fetcher.get(sup["base_url"].rstrip("/") + f"/sitemap/{sup.get('lang', 'en')}/categories")
    prefix = sup["base_url"].rstrip("/") + f"/{sup.get('lang', 'en')}/"
    paths = [u[len(prefix):-5] for u in re.findall(r"<loc>([^<]+)</loc>", xml)
             if u.startswith(prefix) and u.endswith(".html")]
    skip = tuple(sup.get("skip_category_prefixes", [
        "outdoor-furniture", "lighting/outdoor-lamps", "contract-furniture", "office",
        "accessories/luggage", "kitchen/pots-and-pans", "kitchen/sugar-bowls", "kitchen/coffee-pots"]))
    return [p for p in paths if not p.startswith(skip)]


def _mohd_match(terms: list[str], categories: list[str], limit: int) -> list[str]:
    """Rank categories whose path contains all the words of a term (synonyms included)."""
    scored: dict[str, float] = {}
    expanded = []
    for t in terms:
        expanded.append(t)
        expanded += MOHD_SYNONYMS.get(t.lower(), [])
    for t in expanded:
        tw = set(_mohd_words(t))
        if not tw:
            continue
        for c in categories:
            last = set(_mohd_words(c.rsplit("/", 1)[-1]))
            full = set(_mohd_words(c))
            if tw <= last:
                score = 3 - 0.1 * len(last - tw)
            elif tw <= full:
                score = 1 - 0.1 * len(full - tw)
            else:
                continue
            scored[c] = max(scored.get(c, -9), score)
    return [c for c, _ in sorted(scored.items(), key=lambda kv: -kv[1])][:limit]


def collect_mohd(sup: dict, slots: list["Slot"], fetcher: Fetcher) -> list[Product]:
    base = sup["base_url"].rstrip("/")
    lang = sup.get("lang", "en")
    cdn = sup.get("image_base", "https://cdn.mohd.it")
    brands = [_brand_key(b) for b in sup.get("brands_only", [])]
    manual = {k.lower(): v for k, v in sup.get("category_map", {}).items()}
    categories = _mohd_categories(sup, fetcher)
    print(f"   {len(categories)} categories in sitemap")

    # which categories to read, per search query (shared by rooms)
    wanted: dict[str, list[str]] = {}
    for s in slots:
        if s.query in wanted:
            continue
        cats = manual.get(s.query.lower(), manual.get(s.item.lower()))
        if cats is None:  # an empty list in category_map means "MOHD doesn't sell this"
            cats = _mohd_match([s.query] + s.keywords, categories, sup.get("categories_per_item", 2))
        wanted[s.query] = cats

    queries_for_cat: dict[str, list[str]] = {}
    for q, cs in wanted.items():
        for c in cs:
            queries_for_cat.setdefault(c, []).append(q)

    listed: dict[str, dict] = {}
    pages = sup.get("listing_pages", 1)
    for cat in sorted({c for cs in wanted.values() for c in cs}):
        for page_no in range(1, pages + 1):
            url = f"{base}/{lang}/{cat}.html" + (f"?p={page_no}" if page_no > 1 else "")
            try:
                data = _mohd_next_data(fetcher.get(url))
            except Exception as e:
                print(f"   ! {cat}: {e}")
                break
            items = data.get("props", {}).get("pageProps", {}).get("products") or []
            for it in items:
                bk = _brand_key(it.get("brand") or "")
                if brands and not any(bk == b or bk.startswith(b) for b in brands):
                    continue
                if not it.get("is_in_stock", True) and not sup.get("include_made_to_order", True):
                    continue
                listed.setdefault(it["slug"], {**it, "_category": cat})
            if len(items) < 40:
                break
    print(f"   {len(listed)} products from {len(brands) or 'all'} brands across "
          f"{len({c for cs in wanted.values() for c in cs})} categories")

    # product pages for description, designer and lead time (capped per category)
    per_cat: dict[str, int] = {}
    cap = sup.get("max_products_per_query", 12)
    out: list[Product] = []
    for slug, it in listed.items():
        price = to_float(it.get("price"))
        p = Product(
            supplier=f"{sup['name']} · {it.get('brand', '')}".strip(" ·"),
            id=str(it.get("id")),
            title=f"{it.get('brand', '')} {it.get('name', '')}".strip(),
            url=f"{base}/{lang}/{slug}.html",
            image_url=_mohd_image(cdn, it.get("image", "")),
            price=price,
            currency=sup.get("currency", "EUR"),
            product_type=it["_category"].rsplit("/", 1)[-1].replace("-", " "),
            tags=[it.get("brand", ""), it["_category"].replace("/", " ").replace("-", " ")],
            available=True,
            source_queries=queries_for_cat.get(it["_category"], []),
        )
        if per_cat.get(it["_category"], 0) < cap:
            per_cat[it["_category"]] = per_cat.get(it["_category"], 0) + 1
            try:
                prod = _mohd_next_data(fetcher.get(p.url)).get("props", {}).get("pageProps", {}).get("product") or {}
                desc = strip_html(prod.get("description", ""))
                designer = (prod.get("designer") or {}).get("name", "")
                lead = (((prod.get("stock_details") or {}).get("stock_status")) or {}).get("name", "")
                bits = [f"Designer: {designer}." if designer else "", f"Lead time: {lead}." if lead else "", desc]
                p.description = " ".join(b for b in bits if b)[:1500]
                if prod.get("price", {}).get("taxed"):
                    p.price = to_float(prod["price"]["taxed"])
            except Exception as e:
                print(f"   ! {p.url}: {e}")
        out.append(p)
    return out


# ----------------------------------------------------------------------------
# PrestaShop listing pages (e.g. Tomassini's ex-display "offers")
# ----------------------------------------------------------------------------

def _ps_text(fragment: str) -> str:
    return " ".join(html.unescape(re.sub(r"<[^>]+>", " ", fragment)).split())


def parse_prestashop_listing(page: str, sup: dict) -> list[Product]:
    """Reads the product cards (article.product-miniature) of a PrestaShop listing page."""
    out = []
    starts = [m.start() for m in re.finditer(r'<article[^>]*data-id-product="', page)]
    for i, a in enumerate(starts):
        card = page[a: starts[i + 1] if i + 1 < len(starts) else len(page)]
        pid = re.search(r'data-id-product="(\d+)"', card).group(1)
        link = re.search(r'<h3[^>]*product-title[^>]*>(.*?)</h3>', card, re.S)
        if not link:
            continue
        anchors = re.findall(r'<a href="([^"]+)"[^>]*>(.*?)</a>', link.group(1), re.S)
        if not anchors:
            continue
        url, name = anchors[-1][0], _ps_text(anchors[-1][1])
        brand = _ps_text(anchors[0][1]) if len(anchors) > 1 else ""
        img = re.search(r'data-full-size-image-url="([^"]+)"', card) or re.search(r'data-src="([^"]+)"', card)
        price = re.search(r'class="product-price"\s+content="([\d.]+)"', card)
        regular = re.search(r'class="regular-price[^"]*">\s*([^<]+)<', card)
        cat = re.search(r'class="product-category-name[^"]*">(.*?)</div>', card, re.S)
        short = re.search(r'class="product-description-short[^"]*">(.*?)</div>', card, re.S)
        flags = [_ps_text(f) for f in re.findall(r'<(?:li|div) class="(?:product-flag|flag-producta)[^"]*">(.*?)</', card, re.S)]
        desc = _ps_text(short.group(1)) if short else ""
        if regular:
            desc = f"Was {regular.group(1).strip()}. " + desc
        title = f"{name} - {brand}" if brand and brand.lower() not in name.lower() else name
        out.append(Product(
            supplier=sup["name"], id=pid, title=title, url=url,
            image_url=img.group(1) if img else "",
            price=float(price.group(1)) if price else None, currency=sup.get("currency", "EUR"),
            description=desc, product_type=_ps_text(cat.group(1)) if cat else "",
            tags=[t for t in [brand] + flags if t]))
    return out


def collect_prestashop(sup: dict, slots: list[Slot], fetcher: Fetcher) -> list[Product]:
    """Reads every page of `listing_urls` (e.g. the offers), plus the first `category_pages`
    pages of each category that `category_map` gives for the items in the brief."""
    out: dict[str, Product] = {}

    def read(listing: str, pages: int, query: str | None = None) -> None:
        for n in range(1, pages + 1):
            url = listing if n == 1 else f"{listing}{'&' if '?' in listing else '?'}page={n}"
            try:
                got = parse_prestashop_listing(fetcher.get(url), sup)
            except Exception as e:
                print(f"   ! {url}: {e}")
                return
            seen_before = all(p.id in out for p in got)
            for p in got:
                p = out.setdefault(p.id, p)
                if query and query not in p.source_queries:
                    p.source_queries.append(query)
            if len(got) < 24 or (n > 1 and seen_before):   # last page reached
                return

    for listing in sup.get("listing_urls", []):
        read(listing, sup.get("max_pages", 30))
    base = sup["base_url"].rstrip("/") + "/" + sup.get("lang", "en").strip("/") + "/"
    cmap = sup.get("category_map", {})
    paths_for: dict[str, set[str]] = {}
    for s in slots:   # tag with the slot's query, which is what prefilter() matches on
        for path in cmap.get(s.item, cmap.get(s.query, [])):
            paths_for.setdefault(path, set()).add(s.query)
    for path, queries in sorted(paths_for.items()):
        for q in sorted(queries):
            read(base + path, sup.get("category_pages", 2), q)
    items = list(out.values())
    skip = [t.lower() for t in sup.get("exclude_types", [])]
    if skip:
        items = [p for p in items if not any(t in (p.product_type + " " + p.title).lower() for t in skip)]
    brands = {b.lower() for b in sup.get("brands_only", [])}
    if brands:
        items = [p for p in items if p.tags and p.tags[0].lower() in brands]
    return items


def collect_all(suppliers: list[dict], slots: list[Slot], fetcher: Fetcher) -> list[Product]:
    queries = sorted({s.query for s in slots})  # same search shared by every room
    products: list[Product] = []
    for sup in suppliers:
        if not sup.get("enabled", True):
            continue
        print(f"-> {sup['name']} ({sup['type']})")
        default_delay = fetcher.delay
        fetcher.delay = max(default_delay, sup.get("delay", 0))  # a site's own crawl-delay
        try:
            if sup["type"] == "shopify":
                got = collect_shopify(sup, fetcher)
            elif sup["type"] == "jsonld":
                got = collect_jsonld(sup, queries, fetcher)
            elif sup["type"] == "mohd":
                got = collect_mohd(sup, slots, fetcher)
            elif sup["type"] == "prestashop":
                got = collect_prestashop(sup, slots, fetcher)
            else:
                print(f"   ! unknown supplier type {sup['type']}")
                continue
        except Exception as e:
            print(f"   ! failed: {e}")
            continue
        finally:
            fetcher.delay = default_delay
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


# words in a product name that mean it is a part/accessory, not the item itself
ACCESSORY_WORDS = ["cushion", "cover", "spare", "replacement", "driver", "bulb", "kit", "adapter",
                   "fixing", "connector", "transformer", "battery", "filter", "glass diffuser",
                   "base for", "shade for", "frame mirror", "sample"]


def prefilter(products: list[Product], slots: list[Slot]) -> dict[str, list[Product]]:
    by_slot: dict[str, list[Product]] = {}
    for s in slots:
        st = s.style
        picked = []
        for p in products:
            t = p.text()
            title_t = (p.title + " " + p.product_type).lower()
            matched = s.query in p.source_queries or _hits(title_t, s.keywords)
            if not p.available or not matched or _hits(title_t, s.exclude_keywords):
                continue
            if s.budget_max and p.price is not None and p.price > s.budget_max:
                continue
            # avoid-words reject on the name; in descriptions they often only list optional finishes
            if st.get("strict_avoid", True) and _hits(title_t, st.get("avoid", [])):
                continue
            wanted_words = " ".join([s.item, s.query] + s.keywords).lower()
            if any(w not in wanted_words for w in _hits(title_t, ACCESSORY_WORDS)):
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


def _ask_claude(client, system: str, content: list[dict], schema: dict, label: str,
                effort: str = "medium") -> dict | None:
    """One structured-output request. Returns the parsed JSON, or None on failure."""
    import anthropic

    try:
        resp = client.beta.messages.create(
            model=MODEL,
            max_tokens=16000,
            betas=["server-side-fallback-2026-07-01"],
            fallbacks="default",
            output_config={"effort": effort, "format": {"type": "json_schema", "schema": schema}},
            system=system,
            messages=[{"role": "user", "content": content}],
        )
    except anthropic.APIStatusError as e:
        print(f"   ! Claude API error ({e.status_code}) for {label}: {e.message}")
        return None
    except anthropic.APIConnectionError as e:
        print(f"   ! could not reach Claude for {label}: {e}")
        return None
    if resp.stop_reason != "end_turn":
        print(f"   ! Claude stopped ({resp.stop_reason}) for {label}")
        return None
    text = "".join(b.text for b in resp.content if b.type == "text")
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        print(f"   ! unreadable answer for {label}")
        return None


# ---- 3a. Floor plan + house-wide design scheme ------------------------------

_COLOR = {"type": "object", "properties": {"name": {"type": "string"}, "hex": {"type": "string"},
                                            "role": {"type": "string"}},
          "required": ["name", "hex", "role"], "additionalProperties": False}

DESIGN_SCHEMA = {
    "type": "object",
    "properties": {
        "scheme": {
            "type": "object",
            "properties": {
                "summary": {"type": "string"},
                "palette": {"type": "array", "items": _COLOR},
                "wood_tone": {"type": "string"},
                "metal_finish": {"type": "string"},
                "materials": {"type": "array", "items": {"type": "string"}},
                "textures": {"type": "array", "items": {"type": "string"}},
                "flow_notes": {"type": "string"},
                "avoid": {"type": "array", "items": {"type": "string"}},
            },
            "required": ["summary", "palette", "wood_tone", "metal_finish", "materials",
                         "textures", "flow_notes", "avoid"],
            "additionalProperties": False,
        },
        "rooms": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "room": {"type": "string"},
                    "found_on_plan": {"type": "boolean"},
                    "plan_label": {"type": "string"},
                    "dimensions_known": {"type": "boolean"},
                    "width_m": {"type": "number"},
                    "length_m": {"type": "number"},
                    "area_m2": {"type": "number"},
                    "features": {"type": "string"},
                    "layout_notes": {"type": "string"},
                    "size_guidance": {"type": "string"},
                    "accent_colors": {"type": "array", "items": _COLOR},
                },
                "required": ["room", "found_on_plan", "plan_label", "dimensions_known", "width_m",
                             "length_m", "area_m2", "features", "layout_notes", "size_guidance",
                             "accent_colors"],
                "additionalProperties": False,
            },
        },
    },
    "required": ["scheme", "rooms"],
    "additionalProperties": False,
}

DESIGN_SYSTEM = (
    "You are the lead interior designer on a whole-home project. First, read the floor plan "
    "carefully: identify each room, its dimensions (from written dimensions or the scale bar; "
    "never guess - set dimensions_known false and use 0 when you cannot read them), doors, "
    "windows, openings and fixed elements. Then define ONE design scheme for the whole home "
    "so every room feels part of the same house: a palette of 5-8 colours with roles "
    "(base, secondary, accent, wood, metal), a single wood tone, a single metal finish, core "
    "materials and textures, and how colour should flow between connected rooms. Each room may "
    "have 1-2 accent colours of its own that still sit inside the scheme. For each room give "
    "practical size guidance (e.g. max sofa width, rug size, dining table size, bed size, "
    "clearances) based on its real dimensions and openings."
)


def _floor_plan_block(ref: str, base_dir: Path) -> dict | None:
    path = (base_dir / ref).resolve()
    data = path.read_bytes()
    mime = mimetypes.guess_type(path.name)[0] or ""
    if mime == "application/pdf":
        return {"type": "document", "source": {"type": "base64", "media_type": mime,
                                               "data": base64.standard_b64encode(data).decode()}}
    block = _image_block(data, mime)
    if not block:
        print(f"   ! floor plan {ref}: use a JPG/PNG/WebP under 4.5 MB, or a PDF")
    return block


def make_design_plan(brief: dict, fetcher: Fetcher, base_dir: Path) -> dict | None:
    import anthropic

    client = anthropic.Anthropic()
    content: list[dict] = []
    if brief.get("floor_plan"):
        try:
            block = _floor_plan_block(brief["floor_plan"], base_dir)
        except OSError as e:
            print(f"   ! could not open floor plan {brief['floor_plan']}: {e}")
            block = None
        if block:
            content += [{"type": "text", "text": "Floor plan:"}, block]
    mood = _load_images(brief.get("mood_board_images", []), fetcher, base_dir)
    if mood:
        content += [{"type": "text", "text": "Project mood board:"}] + mood
    rooms_txt = []
    for r in brief["rooms"]:
        extra = f" (designer says: {r['dimensions']})" if r.get("dimensions") else ""
        style = r.get("style", {})
        own = f" Room style: {json.dumps(style)}" if style else ""
        rooms_txt.append(f"- {r['name']}{extra}.{own}")
    content.append({"type": "text", "text":
                    style_text(brief.get("project", ""), "whole home", brief.get("style", {}))
                    + "\n\nRooms in the brief (use these exact names in `room`; match them to the "
                    "plan's labels):\n" + "\n".join(rooms_txt)})
    return _ask_claude(client, DESIGN_SYSTEM, content, DESIGN_SCHEMA, "design plan", effort="high")


def scheme_text(plan: dict | None, room: str | None = None) -> str:
    if not plan:
        return ""
    sc = plan["scheme"]
    lines = ["HOUSE DESIGN SCHEME (every product must sit inside this):",
             sc["summary"],
             "Palette: " + "; ".join(f"{c['name']} {c['hex']} ({c['role']})" for c in sc["palette"]),
             f"Wood tone: {sc['wood_tone']}. Metal finish: {sc['metal_finish']}.",
             "Materials: " + ", ".join(sc["materials"]) + ". Textures: " + ", ".join(sc["textures"]) + ".",
             "Avoid: " + ", ".join(sc["avoid"]) + "."]
    r = room_plan(plan, room) if room else None
    if r:
        if r["dimensions_known"]:
            lines.append(f"ROOM SIZE: {r['width_m']:g} x {r['length_m']:g} m ({r['area_m2']:g} m2).")
        lines += [f"Room features: {r['features']}", f"Layout: {r['layout_notes']}",
                  f"Size guidance: {r['size_guidance']}"]
        if r["accent_colors"]:
            lines.append("Room accents: " + "; ".join(f"{c['name']} {c['hex']}" for c in r["accent_colors"]))
    return "\n".join(lines)


def room_plan(plan: dict | None, room: str) -> dict | None:
    if not plan:
        return None
    return next((r for r in plan.get("rooms", []) if r["room"].lower() == room.lower()), None)


# ---- 3b. Score each item's candidates ----------------------------------------

def _load_mood(brief: dict, fetcher: Fetcher, base_dir: Path) -> tuple[list[dict], dict[str, list[dict]]]:
    project_mood = _load_images(brief.get("mood_board_images", []), fetcher, base_dir)
    room_mood = {r["name"]: _load_images(r["mood_board_images"], fetcher, base_dir)
                 for r in brief["rooms"] if r.get("mood_board_images")}
    return project_mood, room_mood


def _product_blocks(p: Product, label: str, image_cache: dict) -> list[dict]:
    price = f"{p.price} {p.currency}" if p.price is not None else "unknown"
    blocks = [{"type": "text", "text": f"{label} {p.title} - {p.supplier} - price {price}\n{p.description[:600]}"}]
    img = image_cache.get(p.image_url)
    if img:
        b = _image_block(*img)
        if b:
            blocks.append(b)
    return blocks


def ai_judge(by_slot: dict[str, list[Product]], slots: list[Slot], brief: dict, plan: dict | None,
             fetcher: Fetcher, image_cache: dict, base_dir: Path) -> None:
    import anthropic

    client = anthropic.Anthropic()
    project_mood, room_mood = _load_mood(brief, fetcher, base_dir)
    for s in slots:
        cands = by_slot.get(s.key, [])[: s.ai_candidates]
        if not cands:
            continue
        print(f"   scoring {len(cands)} x {s.key}")
        content: list[dict] = [{"type": "text", "text": style_text(brief.get("project", ""), s.room, s.style)}]
        if plan:
            content.append({"type": "text", "text": scheme_text(plan, s.room)})
        mood = room_mood.get(s.room) or project_mood
        if mood:
            content.append({"type": "text", "text": "Mood board:"})
            content.extend(mood)
        content.append({"type": "text", "text":
                        f"Category: {s.category}. Item: {s.item}. "
                        f"Requirements: {s.requirements or 'none'}. "
                        f"Budget max: {s.budget_max or 'n/a'}.\nCandidates follow."})
        for i, p in enumerate(cands):
            content += _product_blocks(p, f"[{i}]", image_cache)
        content.append({"type": "text", "text": "Score every candidate by its [index]. "
                        "A product that does not fit the room's size or the house palette scores below 5."})
        res = _ask_claude(client, JUDGE_SYSTEM, content, JUDGE_SCHEMA, s.key)
        if not res:
            print(f"     keeping keyword ranking for {s.key}")
            continue
        for r in res["results"]:
            if 0 <= r["index"] < len(cands):
                cands[r["index"]].ai_score = float(r["score"])
                cands[r["index"]].reason = r["reason"]
        by_slot[s.key] = sorted(cands, key=lambda p: (p.ai_score or 0), reverse=True)


# ---- 3c. Curate a coordinated set per room -----------------------------------

CURATE_SCHEMA = {
    "type": "object",
    "properties": {
        "room_summary": {"type": "string"},
        "room_palette": {"type": "array", "items": _COLOR},
        "selections": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {"item_index": {"type": "integer"}, "option_index": {"type": "integer"},
                               "note": {"type": "string"}},
                "required": ["item_index", "option_index", "note"],
                "additionalProperties": False,
            },
        },
    },
    "required": ["room_summary", "room_palette", "selections"],
    "additionalProperties": False,
}

CURATE_SYSTEM = (
    "You are the lead interior designer assembling the final look for one room. You see every "
    "item the room needs with its shortlisted product options (photos and details). Choose "
    "exactly one option per item so that together they form ONE coordinated set: colours sit "
    "inside the house palette, wood tones and metal finishes match, textures are layered (not "
    "repeated), scale suits the room size, and the room is consistent with the pieces already "
    "chosen for other rooms. Prefer the stronger set over the single highest-scoring products. "
    "For each choice, write one short note on how it relates to the other pieces. Then write a "
    "2-3 sentence room summary a client would read, and give the room's final palette (4-6 colours "
    "actually present in the chosen products)."
)


def curate_rooms(selection: dict[str, list[Product]], slots: list[Slot], brief: dict, plan: dict | None,
                 image_cache: dict) -> dict[str, dict]:
    """Picks one option per item per room so the set works together; returns room notes."""
    import anthropic

    client = anthropic.Anthropic()
    notes: dict[str, dict] = {}
    chosen_so_far: list[str] = []
    for room in dict.fromkeys(s.room for s in slots):
        rs = [s for s in slots if s.room == room and selection.get(s.key)]
        if not rs:
            continue
        print(f"   coordinating {room} ({len(rs)} items)")
        content: list[dict] = [{"type": "text", "text": style_text(brief.get("project", ""), room, rs[0].style)}]
        if plan:
            content.append({"type": "text", "text": scheme_text(plan, room)})
        if chosen_so_far:
            content.append({"type": "text", "text": "Already chosen for other rooms (stay consistent):\n"
                            + "\n".join(chosen_so_far[-40:])})
        for i, s in enumerate(rs):
            content.append({"type": "text", "text": f"ITEM {i}: {s.category} / {s.item}. "
                            f"Requirements: {s.requirements or 'none'}."})
            for j, p in enumerate(selection[s.key]):
                content += _product_blocks(p, f"  option {i}.{j}:", image_cache)
        content.append({"type": "text", "text": "Return one selection for every ITEM index."})
        res = _ask_claude(client, CURATE_SYSTEM, content, CURATE_SCHEMA, f"{room} set")
        if not res:
            continue
        notes[room] = {"summary": res["room_summary"], "palette": res["room_palette"]}
        for sel in res["selections"]:
            i, j = sel["item_index"], sel["option_index"]
            if 0 <= i < len(rs) and 0 <= j < len(selection[rs[i].key]):
                ps = selection[rs[i].key]
                pick = ps.pop(j)
                pick.recommended, pick.cohesion_note = True, sel["note"]
                ps.insert(0, pick)
                chosen_so_far.append(f"{room} - {rs[i].item}: {pick.title} ({pick.supplier})")
    return notes


# ----------------------------------------------------------------------------
# Manual / chat selection: export candidates for a designer (or Claude in chat)
# to review, then load their judgments instead of calling the API.
# ----------------------------------------------------------------------------

def export_candidates(by_slot: dict[str, list[Product]], slots: list[Slot], out: Path, folder: Path) -> None:
    """Writes candidates.json and one contact sheet (PNG) per room and category."""
    folder.mkdir(parents=True, exist_ok=True)
    data = {}
    for s in slots:
        data[s.key] = [{"n": i, "id": p.id, "supplier": p.supplier, "title": p.title, "price": p.price,
                        "currency": p.currency, "url": p.url, "image": p.local_image,
                        "description": p.description[:400]}
                       for i, p in enumerate(by_slot.get(s.key, [])[: s.ai_candidates])]
    (folder / "candidates.json").write_text(json.dumps(data, indent=2, ensure_ascii=False))
    try:
        from PIL import Image, ImageDraw, ImageFont
    except ImportError:
        print("   (install Pillow to also get contact sheets: pip install pillow)")
        return
    try:
        font = ImageFont.truetype("DejaVuSans.ttf", 13)
        bold = ImageFont.truetype("DejaVuSans-Bold.ttf", 15)
    except OSError:
        font = bold = ImageFont.load_default()
    import textwrap
    thumb, cols, pad, cap = 200, 6, 10, 50
    for room in dict.fromkeys(s.room for s in slots):
        for cat in CATEGORIES:
            rs = [s for s in slots if s.room == room and s.category == cat and by_slot.get(s.key)]
            if not rs:
                continue
            # each item: a title line, then rows of `cols` thumbnails with a 3-line caption
            heights = [24 + -(-min(len(by_slot[s.key]), s.ai_candidates) // cols) * (thumb + cap + pad) for s in rs]
            sheet = Image.new("RGB", (pad + cols * (thumb + pad), pad + sum(heights) + pad * len(rs)), "white")
            d = ImageDraw.Draw(sheet)
            y = pad
            for s, h in zip(rs, heights):
                d.text((pad, y), f"{s.item}  ({s.requirements or 'no requirements'})"[:110], fill="black", font=bold)
                for i, p in enumerate(by_slot[s.key][: s.ai_candidates]):
                    x = pad + (i % cols) * (thumb + pad)
                    ty = y + 24 + (i // cols) * (thumb + cap + pad)
                    try:
                        im = Image.open(out / p.local_image).convert("RGB") if p.local_image else None
                    except Exception:
                        im = None
                    if im:
                        im.thumbnail((thumb, thumb))
                        sheet.paste(im, (x + (thumb - im.width) // 2, ty + (thumb - im.height) // 2))
                    d.rectangle([x, ty, x + thumb, ty + thumb], outline="#bbbbbb")
                    d.text((x + 4, ty + 4), str(i), fill="red", font=bold)
                    price = f"{p.price:,.0f} {p.currency}" if p.price else "price n/a"
                    lines = textwrap.wrap(p.title, 28)[:2]
                    for k, line in enumerate(lines):
                        d.text((x, ty + thumb + 2 + 15 * k), line, fill="black", font=font)
                    d.text((x, ty + thumb + 32), price, fill="#444444", font=font)
                y += h + pad
            sheet.save(folder / f"{_slug(room)}--{_slug(cat)}.png")
    print(f"   candidates + contact sheets -> {folder}")


def apply_judgments(by_slot: dict[str, list[Product]], slots: list[Slot], judg: dict) -> dict:
    """judgments.json format:
    {"items": {"<room> | <category> | <item>": [{"id": "..", "score": 8.5, "reason": ".."}]},
     "rooms": {"<room>": {"summary": "..", "palette": [{"name","hex","role"}],
                          "picks": {"<item>": {"id": "..", "note": ".."}}}}}
    Candidates without a judgment are dropped (they were reviewed and not chosen)."""
    for s in slots:
        if s.key not in judg.get("items", {}):
            continue   # not reviewed: keep the keyword ranking
        js = {str(j["id"]): j for j in judg["items"][s.key]}   # an empty list rejects them all
        kept = []
        for p in by_slot.get(s.key, []):
            j = js.get(str(p.id))
            if j:
                p.ai_score, p.reason = float(j["score"]), j.get("reason", "")
                kept.append(p)
        by_slot[s.key] = sorted(kept, key=lambda p: p.ai_score or 0, reverse=True)
    return judg.get("rooms", {})


def apply_room_picks(selection: dict[str, list[Product]], slots: list[Slot], rooms: dict) -> dict:
    notes = {}
    for room, r in rooms.items():
        notes[room] = {"summary": r.get("summary", ""), "palette": r.get("palette", [])}
        for item, pick in r.get("picks", {}).items():
            s = next((x for x in slots if x.room == room and x.item == item), None)
            if not s or not selection.get(s.key):
                continue
            ps = selection[s.key]
            idx = next((i for i, p in enumerate(ps) if str(p.id) == str(pick["id"])), None)
            if idx is None:
                continue
            chosen = ps.pop(idx)
            chosen.recommended, chosen.cohesion_note = True, pick.get("note", "")
            ps.insert(0, chosen)
    return notes


def has_claude_credentials() -> bool:
    try:
        import anthropic  # noqa: F401
    except ImportError:
        return False
    if os.environ.get("ANTHROPIC_API_KEY") or os.environ.get("ANTHROPIC_AUTH_TOKEN"):
        return True
    # `ant auth login` profile (macOS/Linux, then Windows)
    places = [Path(os.environ.get("ANTHROPIC_CONFIG_DIR", Path.home() / ".config" / "anthropic"))]
    if os.environ.get("APPDATA"):
        places.append(Path(os.environ["APPDATA"]) / "Anthropic")
    return any(p.exists() for p in places)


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
                  embed_images: bool = False, plan: dict | None = None,
                  room_notes: dict | None = None, brief_dir: Path = Path(".")) -> None:
    out.mkdir(parents=True, exist_ok=True)
    room_notes = room_notes or {}
    rows = [p for s in slots for p in selection.get(s.key, [])]
    with open(out / "catalog.json", "w") as f:
        json.dump({"brief": brief, "design_plan": plan, "room_notes": room_notes,
                   "products": [asdict(p) for p in rows]}, f, indent=2)
    with open(out / "catalog.csv", "w", newline="") as f:
        w = csv.writer(f)
        w.writerow(["room", "category", "item", "option", "recommended", "title", "supplier", "price",
                    "currency", "score", "reason", "how it fits the set", "url", "image_url"])
        for s in slots:
            for n, p in enumerate(selection.get(s.key, []), 1):
                score = p.ai_score if p.ai_score is not None else p.keyword_score
                w.writerow([s.room, s.category, s.item, n, "yes" if p.recommended else "", p.title,
                            p.supplier, p.price, p.currency, score, p.reason, p.cohesion_note,
                            p.url, p.image_url])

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
               'first-choice (recommended) option. *Sum of first choices; excludes items not yet found, delivery and installation.</p>')

    def img_src(p: Product) -> str:
        if embed_images and p.local_image:
            path = out / p.local_image
            mime = mimetypes.guess_type(path.name)[0] or "image/jpeg"
            return f"data:{mime};base64," + base64.standard_b64encode(path.read_bytes()).decode()
        return p.local_image or p.image_url

    def swatches(colors: list[dict]) -> str:
        return '<div class="swatches">' + "".join(
            f'<span class="sw"><i style="background:{e(c["hex"])}"></i>{e(c["name"])}'
            f'{"<small>" + e(c["role"]) + "</small>" if c.get("role") else ""}</span>' for c in colors) + "</div>"

    def card(p: Product) -> str:
        img = img_src(p)
        score = (f"{p.ai_score:.1f}/10 fit" if p.ai_score is not None
                 else f"keyword match {p.keyword_score:g}")
        price = f"{p.price:,.2f} {e(p.currency)}" if p.price is not None else "Price on request"
        reason = f'<p class="reason">{e(p.reason)}</p>' if p.reason else ""
        return f"""
        <article class="card{' rec' if p.recommended else ''}">
          {'<span class="badge">Recommended set</span>' if p.recommended else ''}
          <a href="{e(p.url)}" target="_blank" rel="noopener"><img src="{e(img)}" alt="{e(p.title)}" loading="lazy"></a>
          <div class="body">
            <p class="supplier">{e(p.supplier)}</p>
            <h5><a href="{e(p.url)}" target="_blank" rel="noopener">{e(p.title)}</a></h5>
            <p class="price">{price}</p>
            <p class="score">{e(score)}</p>
            {reason}
            {f'<p class="fits"><b>Works with the set:</b> {e(p.cohesion_note)}</p>' if p.cohesion_note else ''}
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
        rp = room_plan(plan, room)
        plan_html = ""
        if rp:
            size = (f"{rp['width_m']:g} × {rp['length_m']:g} m · {rp['area_m2']:g} m²"
                    if rp["dimensions_known"] else "Size not readable from plan")
            plan_html = (f'<div class="roomplan"><p><b>From the floor plan:</b> {e(size)}'
                         f'{" — " + e(rp["features"] if isinstance(rp["features"], str) else "; ".join(rp["features"])) if rp["features"] else ""}</p>'
                         f'<p><b>Size guidance:</b> {e(rp["size_guidance"])}</p></div>')
        look = ""
        note = room_notes.get(room)
        picks = [selection[s.key][0] for s in slots
                 if s.room == room and selection.get(s.key) and selection[s.key][0].recommended]
        if note or picks:
            strip = "".join(f'<figure><img src="{e(img_src(p))}" alt="{e(p.title)}"><figcaption>{e(p.item)}</figcaption></figure>'
                            for p in picks)
            look = (f'<div class="look"><h3>The look</h3>'
                    f'{"<p>" + e(note["summary"]) + "</p>" if note else ""}'
                    f'{swatches(note["palette"]) if note and note.get("palette") else ""}'
                    f'{"<div class=strip>" + strip + "</div>" if strip else ""}</div>')
        room_sections.append(f'<section class="room" id="{_slug(room)}"><h2>{e(room)}</h2>'
                             f'{style_line}{plan_html}{look}{"".join(cat_sections)}</section>')

    nav = "".join(f'<a href="#{_slug(r)}">{e(r)}</a>' for r in rooms)

    scheme_html = ""
    if plan:
        sc = plan["scheme"]
        fp = ""
        if brief.get("floor_plan"):
            src = (brief_dir / brief["floor_plan"]).resolve()
            mime = mimetypes.guess_type(src.name)[0] or ""
            if src.exists() and mime.startswith("image/"):
                if embed_images:
                    fp_src = f"data:{mime};base64," + base64.standard_b64encode(src.read_bytes()).decode()
                else:
                    (out / ("floor_plan" + src.suffix)).write_bytes(src.read_bytes())
                    fp_src = "floor_plan" + src.suffix
                fp = f'<figure class="fp"><img src="{e(fp_src)}" alt="Floor plan"><figcaption>Floor plan</figcaption></figure>'
        scheme_html = f"""
<div class="scheme">
  <div><h2>Design scheme</h2><p>{e(sc['summary'])}</p>
  {swatches(sc['palette'])}
  <p class="meta"><b>Wood:</b> {e(sc['wood_tone'])} &middot; <b>Metal:</b> {e(sc['metal_finish'])}</p>
  <p class="meta"><b>Materials:</b> {e(', '.join(sc['materials']))} &middot; <b>Textures:</b> {e(', '.join(sc['textures']))}</p>
  <p class="meta"><b>Flow between rooms:</b> {e(sc['flow_notes'])}</p></div>
  {fp}
</div>"""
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
  .scheme {{ margin: 0 6vw 24px; padding: 24px; background: #fff; border: 1px solid #e6dfd4; display: grid;
             grid-template-columns: 1fr auto; gap: 28px; font-family: system-ui, sans-serif; font-size: .9rem; line-height: 1.5; }}
  .scheme h2 {{ font-family: Georgia, serif; font-weight: normal; margin: 0 0 6px; }}
  .scheme .meta {{ margin: 6px 0; color: #4a443e; }}
  .fp {{ margin: 0; }} .fp img {{ max-width: 360px; max-height: 300px; border: 1px solid #e6dfd4; display: block; }}
  .fp figcaption {{ font-size: .75rem; color: #8a7f73; margin-top: 4px; }}
  .swatches {{ display: flex; flex-wrap: wrap; gap: 10px 16px; margin: 12px 0; font-family: system-ui, sans-serif; font-size: .78rem; }}
  .sw {{ display: flex; align-items: center; gap: 6px; }}
  .sw i {{ width: 26px; height: 26px; border-radius: 50%; border: 1px solid rgba(0,0,0,.12); display: inline-block; }}
  .sw small {{ color: #8a7f73; margin-left: 2px; }}
  .roomplan {{ font-family: system-ui, sans-serif; font-size: .88rem; color: #4a443e; margin: 10px 0; }}
  .roomplan p {{ margin: 3px 0; }}
  .look {{ background: #fff; border: 1px solid #e6dfd4; padding: 16px 20px; margin: 16px 0 8px; font-family: system-ui, sans-serif; font-size: .9rem; line-height: 1.5; }}
  .look h3 {{ font-family: Georgia, serif; font-weight: normal; font-size: 1.15rem; margin: 0 0 4px; }}
  .look p {{ margin: 0 0 6px; }}
  .strip {{ display: flex; gap: 10px; overflow-x: auto; padding-top: 6px; }}
  .strip figure {{ margin: 0; flex: 0 0 96px; }} .strip img {{ width: 96px; height: 96px; object-fit: cover; display: block; border: 1px solid #e6dfd4; }}
  .strip figcaption {{ font-size: .7rem; color: #6b625a; margin-top: 3px; }}
  .card {{ position: relative; }}
  .card.rec {{ border: 2px solid #5d7a5a; }}
  .badge {{ position: absolute; top: 10px; left: 10px; background: #5d7a5a; color: #fff; font-family: system-ui, sans-serif;
           font-size: .7rem; letter-spacing: .04em; padding: 3px 8px; border-radius: 3px; }}
  .fits {{ margin: 0 0 10px; color: #4a443e; line-height: 1.4; }}
  @media print {{ nav {{ display: none; }} .room {{ break-before: page; }} }}
</style></head>
<body>
<header>
  <h1>{e(brief.get('project', 'Product catalog'))}</h1>
  <p>Style: {e(', '.join(st.get('style_keywords', [])))}</p>
  <p>Palette: {e(', '.join(st.get('colors', [])))} &middot; Materials: {e(', '.join(st.get('materials', [])))}</p>
  <p>Generated {time.strftime('%Y-%m-%d %H:%M')} - prices and stock should be confirmed with suppliers.</p>
</header>
{scheme_html}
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
    ap.add_argument("--export-candidates", metavar="DIR",
                    help="write each item's shortlist (candidates.json + contact sheets) for manual review")
    ap.add_argument("--judgments", metavar="FILE",
                    help="use scores and room picks from this file (written by a designer or by Claude in "
                         "chat) instead of calling the Claude API")
    ap.add_argument("--cache-hours", type=float, default=24,
                    help="reuse downloaded pages/images for this many hours (0 = always download)")
    ap.add_argument("--embed-images", action="store_true",
                    help="put images inside catalog.html so it is a single file you can email")
    ap.add_argument("--design-plan", help="reuse a saved design_plan.json (floor plan reading + colour "
                    "scheme) instead of asking Claude again; edit it to lock the scheme across runs")
    args = ap.parse_args()

    brief_path = Path(args.brief)
    brief = json.loads(brief_path.read_text())
    suppliers = json.loads(Path(args.suppliers).read_text())["suppliers"]
    out = Path(args.out)
    fetcher = Fetcher(delay=args.delay, cache_dir=Path(".cache") if args.cache_hours > 0 else None,
                      cache_hours=args.cache_hours)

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
    use_ai = not args.no_ai and not args.judgments and has_claude_credentials()
    out.mkdir(parents=True, exist_ok=True)

    plan = None
    if args.design_plan:
        plan = json.loads(Path(args.design_plan).read_text())
        print(f"   using saved design plan {args.design_plan}")
    elif use_ai:
        what = "reading the floor plan and " if brief.get("floor_plan") else ""
        print(f"   Claude is {what}setting the house design scheme")
        plan = make_design_plan(brief, fetcher, brief_path.parent)
        if plan:
            (out / "design_plan.json").write_text(json.dumps(plan, indent=2))
            for r in plan["rooms"]:
                size = f"{r['width_m']:g} x {r['length_m']:g} m" if r["dimensions_known"] else "size not readable"
                print(f"     {r['room']}: {size}" + ("" if r["found_on_plan"] else " (not on plan)"))
    shortlist = [p for s in slots for p in by_slot.get(s.key, [])[: s.ai_candidates]]
    print(f"   downloading {len(shortlist)} product images")
    download_images(shortlist, fetcher, out / "images", image_cache)

    if args.export_candidates:
        export_candidates(by_slot, slots, out, Path(args.export_candidates))
    judged_rooms = None
    if args.judgments:
        print(f"3. Using judgments from {args.judgments} (no API calls)")
        judged_rooms = apply_judgments(by_slot, slots, json.loads(Path(args.judgments).read_text()))
    elif use_ai:
        calls = sum(1 for s in slots if by_slot.get(s.key))
        print(f"3. Claude is scoring fit with the room, size and scheme ({calls} requests)")
        ai_judge(by_slot, slots, brief, plan, fetcher, image_cache, brief_path.parent)
    else:
        print("3. Skipping AI steps (--no-ai, or no Claude credentials / SDK) - keyword ranking only")

    selection = {}
    for s in slots:
        ps = by_slot.get(s.key, [])
        if use_ai or judged_rooms is not None:
            ps = [p for p in ps if p.ai_score is None or p.ai_score >= s.min_score]
        selection[s.key] = ps[: s.count]

    room_notes: dict = {}
    if judged_rooms is not None:
        room_notes = apply_room_picks(selection, slots, judged_rooms)
    elif use_ai:
        print("   Claude is coordinating each room so the pieces work together")
        room_notes = curate_rooms(selection, slots, brief, plan, image_cache)

    print("4. Writing catalog")
    write_outputs(selection, slots, brief, out, embed_images=args.embed_images,
                  plan=plan, room_notes=room_notes, brief_dir=brief_path.parent)
    total = sum(len(v) for v in selection.values())
    print(f"Done: {total} product options -> {out / 'catalog.html'}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
