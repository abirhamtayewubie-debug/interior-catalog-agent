#!/usr/bin/env python3
"""Local mock of two supplier websites, for testing the agent offline.

  /oaklinen/products.json          - a Shopify-style store
  /nordhem/search?q=...            - a shop with search + schema.org product pages
  /nordhem/product/<slug>
  /img/<slug>.svg                  - simple generated product illustrations

Run:  python demo/mock_store.py   (serves on http://127.0.0.1:8765)
"""
import json
import struct
import sys
import urllib.parse
import zlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

# (slug, title, type, price, color rgb, description)
OAKLINEN = [
    ("arc-linen-sofa", "Arc 3-Seater Sofa in Natural Linen", "Sofa", 1890, (222, 211, 190),
     "Low-profile Japandi sofa, 220 cm wide, solid oak base, washed natural linen cover in sand."),
    ("hana-boucle-sofa", "Hana Boucle Sofa", "Sofa", 2290, (236, 230, 218),
     "Rounded minimal sofa in ivory boucle, 215 cm, matte black oak legs."),
    ("milano-velvet-sofa", "Milano Tufted Velvet Sofa", "Sofa", 1650, (40, 80, 70),
     "Glamorous tufted velvet sofa in emerald with chrome legs."),
    ("kumo-round-coffee-table", "Kumo Round Coffee Table, Solid Oak", "Coffee Table", 640, (196, 160, 112),
     "Low round coffee table in solid natural oak, soft edges, matte oil finish."),
    ("glass-chrome-coffee-table", "Vista Glass Coffee Table", "Coffee Table", 420, (190, 200, 210),
     "Tempered glass top on a mirrored chrome frame."),
    ("sen-jute-rug", "Sen Hand-Woven Jute Rug 200x300", "Rug", 520, (190, 165, 125),
     "Natural jute rug, flat weave, 200 x 300 cm, organic texture."),
    ("toki-paper-floor-lamp", "Toki Paper Floor Lamp", "Floor Lamp", 290, (245, 240, 228),
     "Rice paper shade on a walnut stand, warm diffused light, Japandi classic."),
    # kitchen
    ("sora-oak-counter-stool", "Sora Oak Counter Stool", "Stool", 260, (200, 165, 115),
     "Counter height 65 cm stool in solid oak with woven paper cord seat."),
    ("matte-black-pull-down-faucet", "Kanso Pull-Down Kitchen Faucet, Matte Black", "Faucet", 340, (35, 35, 35),
     "Minimal pull-down kitchen mixer tap in matte black."),
    ("chrome-kitchen-faucet", "Classic Chrome Kitchen Faucet", "Faucet", 150, (200, 205, 210),
     "Polished chrome mixer tap."),
    ("zellige-backsplash-cream", "Cream Zellige Backsplash Wall Tile", "Wall Tile", 89, (240, 232, 214),
     "Handmade zellige wall tile in cream, natural variation, matte glaze."),
    ("induction-cooktop-80", "Induction Cooktop 80 cm, Black Glass", "Cooktop", 1450, (25, 25, 25),
     "Flush-mount induction hob with 4 zones, black."),
    ("built-in-oven-black", "Built-in Pyrolytic Oven, Matte Black", "Oven", 1890, (40, 40, 40),
     "60 cm built-in oven, matte black finish, minimal controls."),
    ("rattan-pendant-light", "Kago Rattan Pendant Light", "Pendant", 220, (205, 170, 120),
     "Hand-woven natural rattan pendant, warm and organic."),
    # bathroom
    ("hinoki-oak-vanity", "Hinoki Wall-Hung Oak Vanity 80 cm", "Vanity", 1100, (195, 160, 115),
     "Wall-hung vanity in oak veneer with moisture-resistant core, matte stone top."),
    ("stone-vessel-basin", "Travertine Vessel Basin", "Basin", 420, (225, 210, 185),
     "Natural travertine stone basin, honed finish."),
    ("round-oak-mirror", "Round Oak Frame Mirror 70 cm", "Mirror", 240, (200, 165, 115),
     "Round mirror with a slim solid oak frame."),
    ("waffle-cotton-towel", "Waffle Cotton Bath Towel, Sand", "Towel", 45, (215, 195, 165),
     "Organic cotton waffle towel in sand."),
    # entrance / kids
    ("oak-console-table", "Ren Oak Console Table", "Console Table", 780, (190, 155, 110),
     "Slim console table in solid oak with rounded edges."),
    ("kids-oak-single-bed", "Mori Kids Single Bed with Guard Rail, Oak", "Kids Bed", 890, (205, 170, 120),
     "Low single bed for children in solid oak, rounded corners, removable guard rail, non-toxic finish."),
    ("sage-kids-play-rug", "Washable Kids Play Rug, Sage", "Rug", 210, (170, 190, 160),
     "Soft washable cotton play rug in sage green, 140 x 200 cm, playful and natural."),
]

NORDHEM = [
    ("fjord-lounge-chair", "Fjord Lounge Chair - Oak & Wool", "lounge chair", 980, (205, 190, 165),
     "Scandinavian lounge chair with solid oak frame and cream wool upholstery.", "cream", "oak, wool"),
    ("rattan-accent-chair", "Rattan Accent Chair", "lounge chair", 460, (200, 170, 120),
     "Hand-woven natural rattan armchair with linen cushion.", "natural", "rattan, linen"),
    ("neon-pop-armchair", "Pop Armchair", "lounge chair", 350, (250, 60, 160),
     "Glossy moulded plastic armchair in neon pink.", "pink", "plastic"),
    ("valle-wool-rug", "Valle Wool Rug 200x300", "rug", 840, (225, 215, 200),
     "Low pile hand-loomed wool rug in ivory with subtle texture.", "ivory", "wool"),
    ("stilla-walnut-coffee-table", "Stilla Walnut Coffee Table", "coffee table", 720, (110, 80, 55),
     "Oval low coffee table in solid walnut with rounded edges.", "walnut", "walnut"),
    ("lunda-floor-lamp", "Lunda Floor Lamp", "floor lamp", 260, (30, 30, 30),
     "Minimal matte black floor lamp with linen shade.", "black", "steel, linen"),
    ("ottar-sofa", "Ottar Modular Sofa", "sofa", 3400, (150, 150, 150),
     "Large grey modular sofa, 320 cm.", "grey", "polyester"),
]


def png(rgb, w=400, h=400):
    raw = b"".join(b"\x00" + bytes(rgb) * w for _ in range(h))
    def chunk(t, d):
        return struct.pack(">I", len(d)) + t + d + struct.pack(">I", zlib.crc32(t + d) & 0xFFFFFFFF)
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(raw, 9)) + chunk(b"IEND", b""))


def _shade(rgb, f):
    return "#%02x%02x%02x" % tuple(max(0, min(255, int(c * f))) for c in rgb)


def svg(slug, rgb):
    """Simple product illustration so the demo catalog looks like a catalog."""
    c, d, l = _shade(rgb, 1), _shade(rgb, .72), _shade(rgb, 1.12)
    wood, dark = "#b98b5a", "#2e2a27"
    s = slug
    if "sofa" in s:
        g = (f'<rect x="70" y="170" width="260" height="70" rx="22" fill="{c}"/>'
             f'<rect x="55" y="215" width="290" height="60" rx="20" fill="{d}"/>'
             f'<rect x="90" y="225" width="105" height="30" rx="10" fill="{l}"/><rect x="205" y="225" width="105" height="30" rx="10" fill="{l}"/>'
             f'<rect x="80" y="275" width="10" height="22" fill="{wood if "linen" in s else dark}"/><rect x="310" y="275" width="10" height="22" fill="{wood if "linen" in s else dark}"/>')
    elif "coffee-table" in s or "console" in s:
        tall = "console" in s
        top = 150 if tall else 215
        g = (f'<ellipse cx="200" cy="{top}" rx="{120 if not tall else 130}" ry="{28 if not tall else 10}" fill="{l}"/>'
             f'<rect x="{80 if not tall else 70}" y="{top}" width="{240 if not tall else 260}" height="16" fill="{d}"/>'
             f'<rect x="110" y="{top+16}" width="14" height="{300-top-16}" fill="{d}"/><rect x="276" y="{top+16}" width="14" height="{300-top-16}" fill="{d}"/>')
    elif "chair" in s or "stool" in s:
        if "stool" in s:
            g = (f'<rect x="150" y="150" width="100" height="22" rx="8" fill="{c}"/>'
                 f'<path d="M160 172 L145 300 M240 172 L255 300 M163 250 H237" stroke="{d}" stroke-width="9" fill="none"/>')
        else:
            g = (f'<path d="M120 110 Q200 85 280 110 L270 220 L130 220 Z" fill="{c}"/>'
                 f'<rect x="110" y="200" width="180" height="50" rx="18" fill="{d}"/>'
                 f'<path d="M125 250 L115 300 M275 250 L285 300" stroke="{wood}" stroke-width="9"/>')
    elif "rug" in s or s.endswith("-mat"):
        g = (f'<path d="M60 250 L120 130 L340 130 L280 250 Z" fill="{c}"/>'
             f'<path d="M85 238 L132 142 L322 142 L275 238 Z" fill="none" stroke="{d}" stroke-width="4" stroke-dasharray="2 6"/>')
    elif "floor-lamp" in s:
        g = (f'<path d="M150 70 H250 L270 150 H130 Z" fill="{l if "paper" in s else "#e9e1d3"}"/>'
             f'<rect x="196" y="150" width="8" height="140" fill="{wood if "paper" in s else dark}"/>'
             f'<ellipse cx="200" cy="295" rx="45" ry="9" fill="{wood if "paper" in s else dark}"/>')
    elif "pendant" in s:
        g = (f'<line x1="200" y1="20" x2="200" y2="120" stroke="{dark}" stroke-width="3"/>'
             f'<path d="M110 220 Q110 120 200 120 Q290 120 290 220 Z" fill="{c}"/>'
             f'<path d="M130 210 Q135 140 200 135 M270 210 Q265 140 200 135 M200 135 V215" stroke="{d}" stroke-width="3" fill="none"/>'
             f'<ellipse cx="200" cy="222" rx="40" ry="8" fill="#fff3d6"/>')
    elif "faucet" in s:
        g = (f'<rect x="185" y="140" width="30" height="150" rx="6" fill="{c}"/>'
             f'<path d="M200 145 Q200 70 270 80 L275 150" stroke="{c}" stroke-width="18" fill="none" stroke-linecap="round"/>'
             f'<rect x="215" y="170" width="45" height="10" rx="5" fill="{c}"/><ellipse cx="200" cy="292" rx="40" ry="8" fill="{d}"/>')
    elif "tile" in s:
        g = "".join(f'<rect x="{70+(i%4)*66}" y="{70+(i//4)*66}" width="62" height="62" rx="3" fill="{[c,l,d,c][(i*7)%4]}"/>' for i in range(16))
    elif "oven" in s:
        g = (f'<rect x="80" y="70" width="240" height="240" rx="8" fill="{c}"/><rect x="105" y="130" width="190" height="150" rx="6" fill="#4a4743"/>'
             f'<rect x="130" y="118" width="140" height="6" rx="3" fill="#8b8681"/><circle cx="280" cy="95" r="9" fill="#8b8681"/><circle cx="120" cy="95" r="9" fill="#8b8681"/>')
    elif "cooktop" in s:
        g = (f'<path d="M60 250 L110 140 L340 140 L290 250 Z" fill="{c}"/>'
             + "".join(f'<ellipse cx="{x}" cy="{y}" rx="38" ry="15" fill="none" stroke="#6b6660" stroke-width="3"/>' for x, y in ((150, 170), (270, 170), (130, 220), (250, 220))))
    elif "vanity" in s:
        g = (f'<rect x="70" y="150" width="260" height="22" fill="#e8e1d5"/><ellipse cx="200" cy="150" rx="55" ry="12" fill="#f4efe6"/>'
             f'<rect x="80" y="172" width="240" height="90" fill="{c}"/><line x1="200" y1="180" x2="200" y2="255" stroke="{d}" stroke-width="3"/>'
             f'<rect x="190" y="95" width="20" height="50" rx="5" fill="{dark}"/>')
    elif "basin" in s:
        g = (f'<rect x="60" y="250" width="280" height="20" fill="#d9d2c6"/>'
             f'<path d="M110 160 H290 Q285 250 200 250 Q115 250 110 160 Z" fill="{c}"/><ellipse cx="200" cy="160" rx="90" ry="20" fill="{l}"/>')
    elif "mirror" in s:
        g = f'<circle cx="200" cy="190" r="120" fill="{c}"/><circle cx="200" cy="190" r="108" fill="#e3e8ea"/><path d="M140 140 L170 110 M150 165 L195 120" stroke="#fff" stroke-width="6"/>'
    elif "towel" in s:
        g = (f'<rect x="90" y="190" width="220" height="45" rx="10" fill="{c}"/><rect x="100" y="150" width="200" height="45" rx="10" fill="{l}"/>'
             f'<rect x="110" y="110" width="180" height="45" rx="10" fill="{c}"/>')
    elif "bed" in s:
        g = (f'<rect x="60" y="110" width="40" height="170" rx="6" fill="{c}"/><rect x="300" y="170" width="40" height="110" rx="6" fill="{c}"/>'
             f'<rect x="95" y="200" width="210" height="45" fill="{d}"/><rect x="95" y="175" width="210" height="35" rx="10" fill="#f2ede4"/>'
             f'<rect x="110" y="155" width="70" height="30" rx="10" fill="#e7f0e4"/><path d="M100 150 H300" stroke="{d}" stroke-width="8"/>')
    else:
        g = f'<rect x="100" y="100" width="200" height="200" rx="20" fill="{c}"/>'
    return (f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 400 400" width="400" height="400">'
            f'<rect width="400" height="400" fill="#f1ece4"/><ellipse cx="200" cy="320" rx="150" ry="14" fill="#e2dacd"/>{g}</svg>')


COLORS = {p[0]: p[4] for p in OAKLINEN + NORDHEM}


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def send(self, body, ctype, code=200):
        if isinstance(body, str):
            body = body.encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        u = urllib.parse.urlsplit(self.path)
        q = urllib.parse.parse_qs(u.query)
        host = f"http://{self.headers['Host']}"
        if u.path == "/oaklinen/products.json":
            page = int(q.get("page", ["1"])[0])
            items = [] if page > 1 else [{
                "id": i + 1000, "title": t, "handle": s, "product_type": pt,
                "body_html": f"<p>{d}</p>", "tags": "living room, " + pt.lower(),
                "variants": [{"price": f"{pr:.2f}", "available": True}],
                "images": [{"src": f"{host}/img/{s}.svg"}],
            } for i, (s, t, pt, pr, _, d) in enumerate(OAKLINEN)]
            return self.send(json.dumps({"products": items}), "application/json")
        if u.path == "/nordhem/search":
            term = q.get("q", [""])[0].lower()
            hits = [p for p in NORDHEM if any(w in (p[1] + " " + p[2]).lower() for w in term.split())]
            links = "".join(f'<li><a href="/nordhem/product/{p[0]}">{p[1]}</a></li>' for p in hits)
            return self.send(f"<html><body><ul>{links}</ul><a href='/nordhem/about'>About</a></body></html>", "text/html")
        if u.path.startswith("/nordhem/product/"):
            slug = u.path.rsplit("/", 1)[1]
            p = next((p for p in NORDHEM if p[0] == slug), None)
            if not p:
                return self.send("not found", "text/plain", 404)
            ld = {"@context": "https://schema.org", "@type": "Product", "name": p[1], "sku": "NH-" + slug,
                  "description": p[5], "category": p[2], "color": p[6], "material": p[7],
                  "image": [f"/img/{slug}.svg"],
                  "offers": {"@type": "Offer", "price": str(p[3]), "priceCurrency": "USD",
                             "availability": "https://schema.org/InStock"}}
            return self.send(f'<html><head><script type="application/ld+json">{json.dumps(ld)}</script>'
                             f"</head><body><h1>{p[1]}</h1></body></html>", "text/html")
        if u.path.startswith("/img/"):
            name = u.path[5:]
            slug, ext = name.rsplit(".", 1) if "." in name else (name, "")
            if slug in COLORS and ext == "svg":
                return self.send(svg(slug, COLORS[slug]), "image/svg+xml")
            if slug in COLORS:
                return self.send(png(COLORS[slug]), "image/png")
        self.send("not found", "text/plain", 404)


if __name__ == "__main__":
    port = int(sys.argv[1]) if len(sys.argv) > 1 else 8765
    print(f"Mock suppliers on http://127.0.0.1:{port}")
    ThreadingHTTPServer(("127.0.0.1", port), Handler).serve_forever()
