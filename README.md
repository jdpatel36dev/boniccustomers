# WooCommerce → Shopify Product Migrator (Limited to 5)

This tool migrates products from WooCommerce (`https://bonic.co.il`) to Shopify (`bonic-il.myshopify.com`). It fetches products (and variations), maps fields, uploads images, and stores all extra details into Shopify metafields. By default, it migrates only 5 products as drafts.

## Setup

1. Create and activate virtual environment
```bash
python3 -m venv .venv && source .venv/bin/activate
```

2. Install dependencies
```bash
pip install -r requirements.txt
```

3. Create `.env` or `config.env` with your credentials (see `env.example`).

Example `.env`:
```bash
WC_SITE_URL=https://bonic.co.il
WC_CONSUMER_KEY=... 
WC_CONSUMER_SECRET=...
SHOPIFY_STORE_DOMAIN=bonic-il.myshopify.com
SHOPIFY_ADMIN_API_ACCESS_TOKEN=...
MIGRATE_LIMIT=5
SHOPIFY_PUBLISH=false
DEFAULT_VENDOR=Bonic
```

## Run

```bash
python migrate_woocommerce_to_shopify.py
```

- Products are created as drafts unless `SHOPIFY_PUBLISH=true`.
- Script will stop after the first `MIGRATE_LIMIT` products.

## Notes
- All unknown/extra WooCommerce product fields are persisted in product metafields under namespace `wc`.
- Images are uploaded to Shopify and attached to the product.
- Variations become Shopify variants where possible.
- Categories/tags become Shopify tags and basic collections are not created (can be added later).

## URL Redirects (301) Woo → Shopify

Generate a Shopify-compatible redirects CSV so old WordPress/WooCommerce URLs 301 to Shopify, avoiding 404s.

1) Place your Shopify products export at the repo root as `shopify_products.csv` (must include a `Handle` column).

2) Provide WordPress URLs via one of:
- A text file: one URL per line, e.g. `wp_urls.txt`
- A CSV with a URL column named `url`, `link`, or `permalink`
- A sitemap URL (e.g. `https://example.com/sitemap.xml`)

3) Run the generator:
```bash
# Using a URLs file
python generate_shopify_redirects.py \
  --shopify-products ./shopify_products.csv \
  --wp-urls-file ./wp_urls.txt \
  --output ./shopify_redirects.csv

# Or using a sitemap
python generate_shopify_redirects.py \
  --shopify-products ./shopify_products.csv \
  --wp-sitemap https://example.com/sitemap.xml \
  --output ./shopify_redirects.csv
```

Behavior:
- **Handle match**: if the last URL segment equals a product handle, redirect to `/products/<handle>`.
- **Title match**: if the last segment equals the slugified product title, redirect to `/products/<resolved handle>`.
- **Fallback**: if no match is found, redirect to `/` (homepage), ensuring no 404s for crawled URLs.
- Output CSV headers match Shopify import: `Redirect from,Redirect to`.

Shopify Admin import: Navigation → URL redirects → Import.
## Customers Migration (Woo → Shopify)

Migrate customers once (full) and then delta (new/updated since last run) up to launch day.

Run (full or with a --since cutoff):
```bash
python migrate_customers_woocommerce_to_shopify.py \
  --since 2025-10-28T00:00:00Z \
  --state-file state_customers.json
```

Details:
- Deduplicates by email; updates if customer exists, else creates.
- Writes Woo customer id to a Shopify customer metafield `woo.wc_customer_id`.
- Tracks last migrated timestamp in `state_customers.json` (key `customers_last_modified`).
- For delta on launch day: rerun without `--since` and it will use saved state to migrate only new/updated customers.

Prereqs: `.env` with `WC_*` and `SHOPIFY_*` (see Setup section above).

## Orders Migration (Woo → Shopify)

Migrate historical orders now, then delta at cutover.

Run (full or with a --since cutoff):
```bash
python migrate_orders_woocommerce_to_shopify.py \
  --since 2025-10-28T00:00:00Z \
  --state-file state_orders.json \
  --mark-paid --close
```

Details:
- Resolves variants by SKU when possible; falls back to custom line items.
- Sets `processed_at` from the original Woo order date; `--mark-paid` sets financial_status=paid; `--close` closes the order.
- Saves Woo order id as Shopify order metafield `woo.wc_order_id`.
- Tracks `orders_last_modified` and `orders_imported_ids` in `state_orders.json` for safe deltas.

Cutover day:
```bash
python migrate_customers_woocommerce_to_shopify.py --state-file state_customers.json
python migrate_orders_woocommerce_to_shopify.py --state-file state_orders.json --mark-paid --close
```

### Handling 429 Too Many Requests
- The scripts include throttling and retries. If you still see 429s, increase spacing between REST calls:
```bash
export SHOPIFY_REST_MIN_INTERVAL_SEC=0.8  # try 0.5 → 0.8 → 1.0
```
- They also honor Retry-After response headers and back off on 5xx errors.


### Advanced options

The generator covers more WordPress patterns and can enrich matches using the Shopify Admin API:

```bash
# Enrich with Shopify Admin API (requires env SHOPIFY_STORE_DOMAIN & SHOPIFY_ADMIN_API_ACCESS_TOKEN)
python generate_shopify_redirects.py \
  --shopify-products ./shopify_products.csv \
  --wp-sitemap https://example.com/sitemap.xml \
  --use-shopify-api \
  --language-prefixes he,en \
  --blog-handle news \
  --output ./shopify_redirects.csv
```

- **Patterns handled**: `/product/<slug>`, `/product-category/<slug>`, `/category/<slug>`, `/tag/<slug>`, `/shop`, `/cart`, `/checkout`, `/my-account`.
- **Collections**: category and tag URLs map to `/collections/all/<slug>` (works out-of-box since products were tagged with Woo categories during migration).
- **Pages**: if using `--use-shopify-api`, known Shopify pages map to `/pages/<handle>`; otherwise they fall back to the homepage.
- **Blog posts**: if you pass `--blog-handle <handle>`, `/blog/...`-style posts map to `/blogs/<handle>/<slug>`; otherwise fallback.
- **Language prefixes**: pass `--language-prefixes he,en` to generate `/he/...` and `/en/...` variants.
- **AMP**: trailing `/amp`/`/amp/` is stripped automatically.
- **Variants**: by default it generates both trailing slash and non-slash variants for each source path (disable via `--no-trailing-variants`).

