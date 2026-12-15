# Interior Product Catalog Agent

You describe a home **room by room**. Each room's items are grouped into six categories:

1. **Furniture**: sofas, beds, tables, chairs, cabinets
2. **Fixtures & Fittings**: built-in shelves, kitchen cabinets, sanitary fixtures, hardware
3. **Appliances & Equipment**: TVs, refrigerators, ovens, washing machines
4. **Finishes & Materials**: floor, wall, ceiling, countertops
5. **Lighting & Electrical**: ceiling lights, wall lights, floor lamps, switches, sockets
6. **Decor & Soft Furnishings**: artwork, rugs, curtains, cushions, plants, accessories

The starter brief (`config/brief.json`) already lists typical items for 10 rooms: Living Room, Dining Room, Master Bedroom, Children's Bedroom, Guest Bedroom, Kitchen, Bathroom, Master Bathroom, Entrance / Foyer and Family Room. That's 161 items to edit or delete.

How the agent works:

1. **Collects** products from your supplier websites.
2. **Filters** them against the brief (category, budget, stock, words to avoid).
3. **Reads your floor plan and sets one design scheme.** Claude reads each room's size, doors and windows, and gives size guidance (maximum sofa width, rug size, bed size, clearances). It then sets one palette (with hex colors), one wood tone, one metal finish, and core materials for the whole house, so every room feels like the same home. The result is saved as `output/design_plan.json`.
4. **Scores each product.** Claude looks at each product's **photo** and scores it 0–10 against the room's brief, the house scheme and the room's real size.
5. **Coordinates each room.** Claude looks at all the shortlisted options in a room together and picks **one coordinated set**: matching wood and metal, colors from the palette, layered textures, the right scale. Each room also stays consistent with the rooms already chosen.
6. **Builds the catalog**: `output/catalog.html`, organized Room → Category → Item. It has:
   - The design scheme (palette swatches, materials and floor plan).
   - An overview table with a cost estimate.
   - For each room, its size from the plan and a **"The look"** panel: the room's palette, a short summary and a strip of the recommended pieces side by side.
   - Product cards. The recommended pieces are marked **Recommended set**, with a note on how each works with the rest.

   It also writes `catalog.csv`, `catalog.json` and the downloaded images in `output/images/`

## Setup

Needs Python 3.10 or newer.

```bash
pip install -r requirements.txt
ant auth login        # or: export ANTHROPIC_API_KEY=...
```

Without Claude credentials the agent still runs, ranking products by keyword matches only (or force this with `--no-ai`).

## Run

```bash
python agent.py --brief config/brief.json --suppliers config/suppliers.json
```

Then open `output/catalog.html`. To source only some rooms:

```bash
python agent.py --rooms "Kitchen,Master Bathroom"
```

To get a single `catalog.html` with the images inside it (easy to email to a client), add `--embed-images`.

### Try it offline first

```bash
python demo/mock_store.py          # terminal 1: two fake supplier sites
python agent.py --brief demo/brief.demo.json --suppliers config/suppliers.demo.json --delay 0   # terminal 2
```

## Configure

**Floor plan:** put your plan next to the brief and set `"floor_plan": "my_plan.png"` (JPG/PNG/WebP under 4.5 MB, or a PDF). Plans with written room dimensions or a scale bar work best. If a size can't be read, the catalog says so. You can also state a room's size yourself with `"dimensions": "4.2 x 5.0 m"` on that room.

**Keeping the scheme locked:** each run saves `output/design_plan.json`. Check it, edit it if you like (colors, sizes, guidance), then reuse it so later runs, including room-by-room runs, use exactly the same scheme:

```bash
python agent.py --rooms "Kitchen" --design-plan output/design_plan.json
```

**`config/brief.json`**: one file per project.

```json
{
  "project": "Family Home - Warm Japandi",
  "style": { "style_keywords": [...], "colors": [...], "materials": [...], "avoid": [...], "notes": "..." },
  "defaults": { "count": 3, "min_score": 6, "ai_candidates": 6 },
  "rooms": [
    {
      "name": "Children's Bedroom",
      "enabled": true,
      "style": { "colors": ["sage", "sky blue", ...], "notes": "child-safe, washable" },
      "exclude_keywords": [],
      "mood_board_images": ["moodboards/kids.jpg"],
      "categories": {
        "Furniture": [
          { "item": "Kids bed", "keywords": ["kids bed", "single bed"], "budget_max": 1200,
            "requirements": "low height or guard rail" }
        ],
        "Lighting & Electrical": [ ... ]
      }
    }
  ]
}
```

- **Project `style`** applies to every room. A room's own `style` replaces any key it sets; for example, the children's room has its own colors.
- **`avoid`**: words that reject a product (e.g. `chrome`, `velvet`).
- **Room `exclude_keywords`** applies to every item in that room. Adult rooms exclude `kids`, `children`, `baby` and `nursery`.
- **`enabled: false`** skips a room. Room `mood_board_images` (image URLs, or paths relative to the brief) replace the project mood board for that room.
- **Item fields:**
  - `item`: the label shown in the catalog
  - `query`: the search term
  - `keywords`: at least one must appear in the product name or type
  - `exclude_keywords`
  - `budget_max`
  - `count`: how many options to show
  - `requirements`: free text Claude reads
  - `min_score`

  An item can also be just a string, such as `"Vase"`.

**`config/suppliers.json`**: three kinds of supplier:

| type | works for | what to give |
|---|---|---|
| `mohd` | [MOHD](https://shop.mohd.it), the Milan design store and authorized dealer for 1,100+ brands | already set up |
| `shopify` | any Shopify store (check: `https://shop.com/products.json` shows JSON) | `base_url` |
| `jsonld` | most other shops (their product pages contain schema.org Product data for Google) | `search_url` with `{query}`, and `product_link_pattern`, a regex matching product page paths such as `^/p/` |

**MOHD (Italian brands):**
- **No site search.** MOHD's `robots.txt` doesn't allow automated site search. Instead, the agent matches each item to MOHD's own categories (for example "floor lamp" → `lighting/floor-lamps`) and reads those category pages. Each page lists 40 products with brand, price and image.
- **Brands.** `brands_only` keeps only famous Italian brands, more than 100, grouped in `brands_by_group`: B&B Italia, Cassina, Poltrona Frau, Minotti, Molteni&C, Flexform, Poliform, Flos, Artemide, Foscarini, Antoniolupi, Agape, Gessi, Boffi, Mutina, Salvatori, Smeg and more.
- **Fixing a category.** `category_map` sets exact categories for an item. An empty list means MOHD doesn't sell it (for example paint or light switches); source those from another supplier.
- **Prices.** Prices are in EUR, including Italian VAT (22%). Many pieces are made to order; the lead time (for example "18/20 weeks") is added to each product's description for Claude.
- **Budgets.** Italian designer pieces cost well above the starter brief's budgets (a designer sofa is typically €3,000–15,000), so set `budget_max` for each item to suit the project.

**Speed and caching:** the agent waits 1 second between requests. A full room takes about 7 minutes the first time and about 2 minutes on re-runs, because pages and images are cached in `.cache/` for 24 hours (`--cache-hours 0` turns this off).

## Automate it

Run on a schedule (cron, Windows Task Scheduler, or a GitHub Action) to refresh catalogs weekly:

```
0 7 * * 1  cd /path/to/interior-catalog-agent && python agent.py --out output/$(date +\%F)
```

## Good to know

- **Respect supplier rules.** The agent obeys `robots.txt` and waits between requests (`--delay`, default 1 s). Check each supplier's terms of use; trade/affiliate product feeds are the most reliable source where available.
- **Sites that load products with JavaScript** or block bots won't return results with this simple fetcher. Those need a headless browser (Playwright) adapter. That's a good next step if one of your key suppliers needs it.
- **Images** are linked from the supplier and also downloaded for your own presentations; don't republish them publicly without permission.
- **Prices and stock change**, so confirm them before sending a catalog to a client.
- **Cost:** one request for the floor plan and scheme, one per item that has candidates (up to 6 product photos each), and one per room to coordinate the set. The full 10-room brief is up to about 170 requests. Use `--rooms` to run one room at a time, or `--no-ai` for a quick keyword-only draft.
- **Finishes and fixtures** (tiles, countertops, cabinets, sanitaryware) often come from specialist suppliers, so add those suppliers too. Empty items show as "Not found yet" and are counted in the overview.
