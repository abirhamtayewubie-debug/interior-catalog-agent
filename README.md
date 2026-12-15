# Interior Product Catalog Agent

You describe a home **room by room**. Each room's items are grouped into six categories:

1. **Furniture**: sofas, beds, tables, chairs, cabinets
2. **Fixtures & Fittings**: built-in shelves, kitchen cabinets, sanitary fixtures, hardware
3. **Appliances & Equipment**: TVs, refrigerators, ovens, washing machines
4. **Finishes & Materials**: floor, wall, ceiling, countertops
5. **Lighting & Electrical**: ceiling lights, wall lights, floor lamps, switches, sockets
6. **Decor & Soft Furnishings**: artwork, rugs, curtains, cushions, plants, accessories

The starter brief (`config/brief.json`) already lists typical items for 10 rooms: Living Room, Dining Room, Master Bedroom, Children's Bedroom, Guest Bedroom, Kitchen, Bathroom, Master Bathroom, Entrance / Foyer and Family Room. That's 161 items to edit or delete.

For every item, the agent:

1. **Collects** products from your supplier websites
2. **Filters** them against your brief (category, budget, stock, words to avoid)
3. **Judges** the shortlist with Claude, which looks at each product's **photo** and your mood board and gives a 0–10 fit score with a one-line reason
4. **Builds a catalog**: `output/catalog.html`, organized Room → Category → Item, with an overview table (items found per room and category, and a cost estimate) and product cards with images, prices and links. It also writes `catalog.csv`, `catalog.json` and the downloaded images in `output/images/`

## Setup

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
python agent.py --suppliers config/suppliers.demo.json --delay 0   # terminal 2
```

## Configure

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

**`config/suppliers.json`**: two kinds of supplier:

| type | works for | what to give |
|---|---|---|
| `shopify` | any Shopify store (check: `https://shop.com/products.json` shows JSON) | `base_url` |
| `jsonld` | most other shops (their product pages contain schema.org Product data for Google) | `search_url` with `{query}`, and `product_link_pattern`, a regex matching product page paths such as `^/p/` |

To find a site's `product_link_pattern`, open a product page and look at its URL path (e.g. `/products/oak-chair` → `^/products/`).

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
- **Cost:** one Claude request per item that has candidates, with up to 6 product photos each. The full 10-room brief is up to about 160 requests. Use `--rooms` to run one room at a time, or `--no-ai` for a quick keyword-only draft.
- **Finishes and fixtures** (tiles, countertops, cabinets, sanitaryware) often come from specialist suppliers, so add those suppliers too. Empty items show as "Not found yet" and are counted in the overview.
