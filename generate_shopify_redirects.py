#!/usr/bin/env python3
import argparse
import csv
import io
import os
import sys
import gzip
from typing import Dict, Iterable, List, Optional, Set, Tuple

from urllib.parse import urlparse, unquote, quote

import requests
import xml.etree.ElementTree as ET
from slugify import slugify


def read_shopify_product_index(csv_path: str) -> Tuple[Set[str], Dict[str, str]]:
	"""Return (handles, titleSlug->handle) from a Shopify Products CSV.

	- Requires a 'Handle' column
	- Uses 'Title' column if present to build a slugified-title index
	"""
	if not os.path.isfile(csv_path):
		raise FileNotFoundError(f"Shopify products CSV not found: {csv_path}")
	handles: Set[str] = set()
	title_slug_to_handle: Dict[str, str] = {}
	with open(csv_path, "r", encoding="utf-8-sig", newline="") as f:
		reader = csv.DictReader(f)
		if not reader.fieldnames:
			raise RuntimeError("Products CSV has no header row")
		# Columns (case-insensitive)
		handle_col = None
		title_col = None
		for name in reader.fieldnames:
			lc = name.strip().lower()
			if lc == "handle":
				handle_col = name
			elif lc == "title":
				title_col = name
		if not handle_col:
			raise RuntimeError("Products CSV must include a 'Handle' column")
		for row in reader:
			h = (row.get(handle_col) or "").strip()
			if not h:
				continue
			h_lower = h.lower()
			handles.add(h_lower)
			if title_col:
				title_val = (row.get(title_col) or "").strip()
				if title_val:
					key = slugify(title_val, lowercase=True)
					# prefer first occurrence; do not overwrite if duplicates
					title_slug_to_handle.setdefault(key, h_lower)
	return handles, title_slug_to_handle


def read_shopify_tags(csv_path: str) -> Set[str]:
	"""Return set of tag slugs from Shopify products CSV (column 'Tags' if present)."""
	tags: Set[str] = set()
	with open(csv_path, "r", encoding="utf-8-sig", newline="") as f:
		reader = csv.DictReader(f)
		if not reader.fieldnames:
			return tags
		tags_col = None
		for name in reader.fieldnames:
			if name.strip().lower() == "tags":
				tags_col = name
				break
		if not tags_col:
			return tags
		for row in reader:
			raw = (row.get(tags_col) or "").strip()
			if not raw:
				continue
			parts = [p.strip() for p in raw.replace(";", ",").split(",") if p.strip()]
			for p in parts:
				s = slugify(p, lowercase=True)
				if s:
					tags.add(s)
	return tags


def _extract_urls_from_csv(path: str) -> List[str]:
	urls: List[str] = []
	with open(path, "r", encoding="utf-8-sig", newline="") as f:
		reader = csv.DictReader(f)
		if not reader.fieldnames:
			return []
		candidates = {n for n in reader.fieldnames if n and n.strip().lower() in {"url", "link", "permalink", "guid"}}
		if not candidates:
			# Fallback: try first column
			first = reader.fieldnames[0]
			candidates = {first}
		for row in reader:
			for c in candidates:
				val = (row.get(c) or "").strip()
				if val:
					urls.append(val)
	return urls


def iter_wp_urls_from_file(path: str) -> List[str]:
	"""Read WordPress URLs from a .txt (newline separated) or .csv (column named url/link/permalink)."""
	ext = os.path.splitext(path)[1].lower()
	if ext == ".csv":
		return _extract_urls_from_csv(path)
	# Assume plain text, one URL per line
	urls: List[str] = []
	with open(path, "r", encoding="utf-8") as f:
		for line in f:
			line = line.strip()
			if line and not line.startswith("#"):
				urls.append(line)
	return urls


def _read_text_or_gzip_bytes(content: bytes, url: str) -> str:
	try:
		if url.lower().endswith(".gz"):
			return gzip.decompress(content).decode("utf-8", errors="ignore")
		return content.decode("utf-8", errors="ignore")
	except Exception:
		return content.decode("utf-8", errors="ignore")


def _make_session_for_sitemaps(referer: Optional[str]) -> requests.Session:
	s = requests.Session()
	headers = {
		"User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0 Safari/537.36",
		"Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
		"Accept-Language": "en-US,en;q=0.9",
	}
	if referer:
		headers["Referer"] = referer
	s.headers.update(headers)
	return s


def fetch_urls_from_sitemap(sitemap_url: str, session: Optional[requests.Session] = None) -> List[str]:
	"""Recursively fetch all URLs from a sitemap.xml or sitemap index."""
	s = session or _make_session_for_sitemaps(referer=sitemap_url.rsplit("/", 1)[0] + "/")
	resp = s.get(sitemap_url, timeout=60)
	if resp.status_code == 403:
		# Retry once with a fresh session and headers
		s = _make_session_for_sitemaps(referer=sitemap_url.rsplit("/", 1)[0] + "/")
		resp = s.get(sitemap_url, timeout=60)
	resp.raise_for_status()
	text = _read_text_or_gzip_bytes(resp.content, sitemap_url)
	root = ET.fromstring(text)
	ns = "{http://www.sitemaps.org/schemas/sitemap/0.9}"
	urls: List[str] = []
	if root.tag.endswith("sitemapindex"):
		for sm in root.findall(f"{ns}sitemap"):
			loc_el = sm.find(f"{ns}loc")
			if loc_el is not None and (loc_el.text or "").strip():
				child = loc_el.text.strip()
				try:
					urls.extend(fetch_urls_from_sitemap(child, session=s))
				except Exception:
					pass
	elif root.tag.endswith("urlset"):
		for u in root.findall(f"{ns}url"):
			loc_el = u.find(f"{ns}loc")
			if loc_el is not None and (loc_el.text or "").strip():
				urls.append(loc_el.text.strip())
	return urls


def normalize_path_from_url(url: str) -> str:
	parsed = urlparse(url)
	path = parsed.path or "/"
	if not path.startswith("/"):
		path = "/" + path
	# Preserve as-is (including trailing slash) so it matches original requests
	return path


def extract_last_slug(path: str) -> str:
	parts = [p for p in (path or "").split("/") if p]
	return (parts[-1] if parts else "").strip().lower()


def strip_amp_suffix(path: str) -> str:
	# Remove trailing '/amp' or '/amp/'
	if path.endswith("/amp"):
		return path[:-4] or "/"
	if path.endswith("/amp/"):
		return path[:-5] or "/"
	return path


def add_trailing_variants(paths: Iterable[str]) -> Set[str]:
	variants: Set[str] = set()
	for p in paths:
		variants.add(p)
		if p != "/":
			if p.endswith("/"):
				variants.add(p[:-1])
			else:
				variants.add(p + "/")
	return variants



def add_percent_variants(paths: Iterable[str]) -> Set[str]:
	variants: Set[str] = set()
	for p in paths:
		variants.add(p)
		try:
			dec = unquote(p)
			variants.add(dec)
			enc = quote(dec, safe="/-_.~")
			variants.add(enc)
		except Exception:
			pass
	return variants


def strip_duplicate_suffix(slug: str) -> str:
	# Remove trailing -<digits>
	s = slug or ""
	if s.rfind("-") != -1:
		base, dash, maybe_num = s.rpartition("-")
		if maybe_num.isdigit() and base:
			return base
	return s



def _match_product(slug: str, product_handles: Set[str], title_slug_to_handle: Dict[str, str]) -> Optional[str]:
	if not slug:
		return None
	if slug in product_handles:
		return f"/products/{slug}"
	if slug in title_slug_to_handle:
		h = title_slug_to_handle.get(slug)
		if h:
			return f"/products/{h}"
	return None


def build_redirects(
	wp_urls: Iterable[str],
	product_handles: Set[str],
	title_slug_to_handle: Dict[str, str],
	collection_fallback_by_slug: Optional[Dict[str, str]] = None,
	page_handles: Optional[Set[str]] = None,
	page_title_slug_to_handle: Optional[Dict[str, str]] = None,
	blog_handle: Optional[str] = None,
	language_prefixes: Optional[List[str]] = None,
	add_variants: bool = True,
	homepage: str = "/",
) -> Dict[str, str]:
	redirects: Dict[str, str] = {}
	for url in wp_urls:
		try:
			base = normalize_path_from_url(url)
			base = strip_amp_suffix(base)
			candidates = [base]
			# Add language-prefixed variants (e.g., /he/path)
			if language_prefixes:
				for lp in language_prefixes:
					lp = (lp or "").strip().strip("/")
					if lp:
						pref = f"/{lp}"
						if base == "/":
							candidates.append(pref + "/")
						else:
							candidates.append(pref + base)

			# Add percent-encoding variants (encoded and decoded) for each candidate
			candidates = list(add_percent_variants(candidates))

			from_variants: Set[str] = set(candidates)
			if add_variants:
				from_variants = add_trailing_variants(from_variants)
			if base == "/":
				# Avoid redirecting homepage to itself
				continue

			# Determine target for the base (unprefixed) path
			slug = extract_last_slug(unquote(base))
			slug_base = strip_duplicate_suffix(slug)
			to: Optional[str] = None

			# Product direct/title match
			to = _match_product(slug, product_handles, title_slug_to_handle) or _match_product(slug_base, product_handles, title_slug_to_handle)

			# WordPress common patterns
			if not to:
				if base.startswith("/product-category/") or base.startswith("/category/") or base.startswith("/tag/"):
					# Prefer explicit collection mapping when provided
					if collection_fallback_by_slug and slug in collection_fallback_by_slug:
						to = collection_fallback_by_slug[slug]
					else:
						# Default to tag filter in 'all' collection (works out-of-box)
						to = f"/collections/all/{slug}" if slug else "/collections/all"
				elif base == "/shop" or base.startswith("/shop/"):
					to = "/collections/all"
				elif base.startswith("/product/"):
					# Product slug after '/product/'
					p_slug = extract_last_slug(unquote(base))
					p_slug_base = strip_duplicate_suffix(p_slug)
					to = _match_product(p_slug, product_handles, title_slug_to_handle) or _match_product(p_slug_base, product_handles, title_slug_to_handle) or homepage
				elif base.startswith("/cart"):
					to = "/cart"
				elif base.startswith("/checkout"):
					to = "/cart"
				elif base.startswith("/my-account") or base.startswith("/account"):
					to = "/account"
				elif blog_handle and (base.startswith("/blog/") or base.startswith("/news/") or base.startswith("/posts/")):
					# Map WP blog posts to default Shopify blog if requested
					post_slug = extract_last_slug(base)
					if post_slug:
						to = f"/blogs/{blog_handle}/{post_slug}"

			# Pages mapping if Shopify pages information is available
			if not to and (page_handles or page_title_slug_to_handle):
				if slug:
					if page_handles and slug in page_handles:
						to = f"/pages/{slug}"
					elif page_title_slug_to_handle and slug in page_title_slug_to_handle:
						to = f"/pages/{page_title_slug_to_handle[slug]}"

			if not to:
				to = homepage
			# Ensure both begin with '/'
			if not to.startswith("/"):
				to = "/" + to
			for frm in from_variants:
				redirects[frm] = to
		except Exception:
			# Skip malformed entries
			continue
	return redirects


def build_inferred_redirects(
	product_handles: Set[str],
	title_slug_to_handle: Dict[str, str],
	tag_slugs: Optional[Set[str]] = None,
	language_prefixes: Optional[List[str]] = None,
	add_variants: bool = True,
	homepage: str = "/",
) -> Dict[str, str]:
	"""Infer common WordPress URLs when sitemap/URL list is unavailable.

	- Products: /product/<handle>, /product/<title-slug>, and bare /<handle>/<title-slug>
	- Taxonomies: /product-category/<tag>, /category/<tag>, /tag/<tag> → /collections/all/<tag>
	- System pages: /shop, /cart, /checkout, /my-account
	"""
	redirects: Dict[str, str] = {}

	def add_source_variants(path: str) -> Set[str]:
		bases = {path}
		if language_prefixes:
			for lp in language_prefixes:
				lp = (lp or "").strip().strip("/")
				if lp:
					bases.add(f"/{lp}{path}")
		bases = add_percent_variants(bases)
		variants = add_trailing_variants(bases) if add_variants else bases
		return variants

	# Products by handle
	for handle in product_handles:
		for frm in add_source_variants(f"/product/{handle}") | add_source_variants(f"/{handle}"):
			redirects[frm] = f"/products/{handle}"
		# common WP duplicate suffix variant (e.g., -2)
		for frm in add_source_variants(f"/product/{handle}-2") | add_source_variants(f"/{handle}-2"):
			redirects[frm] = f"/products/{handle}"
	# Products by title slug resolving to handle
	for title_slug, handle in title_slug_to_handle.items():
		for frm in add_source_variants(f"/product/{title_slug}") | add_source_variants(f"/{title_slug}"):
			redirects[frm] = f"/products/{handle}"
		for frm in add_source_variants(f"/product/{title_slug}-2") | add_source_variants(f"/{title_slug}-2"):
			redirects[frm] = f"/products/{handle}"

	# Taxonomies via tags
	for tag in (tag_slugs or set()):
		to = f"/collections/all/{tag}"
		for base in (f"/product-category/{tag}", f"/category/{tag}", f"/tag/{tag}"):
			for frm in add_source_variants(base):
				redirects[frm] = to

	# System pages
	for frm in add_source_variants("/shop"):
		redirects[frm] = "/collections/all"
	for frm in add_source_variants("/cart"):
		redirects[frm] = "/cart"
	for frm in add_source_variants("/checkout"):
		redirects[frm] = "/cart"
	for frm in add_source_variants("/my-account"):
		redirects[frm] = "/account"

	return redirects


def write_shopify_redirect_csv(output_path: str, redirects: Dict[str, str]) -> None:
	with open(output_path, "w", encoding="utf-8", newline="") as f:
		writer = csv.writer(f)
		writer.writerow(["Redirect from", "Redirect to"])
		for frm, to in sorted(redirects.items()):
			writer.writerow([frm, to])


SHOPIFY_API_VERSION = "2025-07"


def _shopify_get(session: requests.Session, shop_domain: str, token: str, path: str, params: Dict[str, str]) -> Dict[str, any]:
	url = f"https://{shop_domain}/admin/api/{SHOPIFY_API_VERSION}/{path.lstrip('/')}"
	headers = {"X-Shopify-Access-Token": token}
	resp = session.get(url, headers=headers, params=params, timeout=60)
	resp.raise_for_status()
	return resp.json()


def fetch_shopify_indexes_via_api(shop_domain: str, token: str) -> Tuple[Tuple[Set[str], Dict[str, str]], Set[str], Dict[str, str], Set[str], Dict[str, str]]:
	"""Return product index, collection handles, collection title map, page handles, page title map."""
	s = requests.Session()
	# Products
	prod_handles: Set[str] = set()
	prod_title_map: Dict[str, str] = {}
	since_id = None
	for _ in range(10):
		params: Dict[str, str] = {"limit": "250", "fields": "handle,title"}
		if since_id:
			params["since_id"] = since_id
		data = _shopify_get(s, shop_domain, token, "products.json", params)
		arr = data.get("products", [])
		if not arr:
			break
		for p in arr:
			h = (p.get("handle") or "").strip().lower()
			if h:
				prod_handles.add(h)
				ts = slugify(p.get("title") or "", lowercase=True)
				if ts:
					prod_title_map.setdefault(ts, h)
			since_id = p.get("id")
	# Collections (custom + smart)
	collection_handles: Set[str] = set()
	collection_title_map: Dict[str, str] = {}
	for endpoint in ("custom_collections.json", "smart_collections.json"):
		since_id = None
		for _ in range(20):
			params = {"limit": "250", "fields": "handle,title"}
			if since_id:
				params["since_id"] = since_id
			data = _shopify_get(s, shop_domain, token, endpoint, params)
			key = "custom_collections" if "custom" in endpoint else "smart_collections"
			arr = data.get(key, [])
			if not arr:
				break
			for c in arr:
				h = (c.get("handle") or "").strip().lower()
				if h:
					collection_handles.add(h)
					ts = slugify(c.get("title") or "", lowercase=True)
					if ts:
						collection_title_map.setdefault(ts, h)
				since_id = c.get("id")
	# Pages
	page_handles: Set[str] = set()
	page_title_map: Dict[str, str] = {}
	since_id = None
	for _ in range(20):
		params = {"limit": "250", "fields": "handle,title"}
		if since_id:
			params["since_id"] = since_id
		data = _shopify_get(s, shop_domain, token, "pages.json", params)
		arr = data.get("pages", [])
		if not arr:
			break
		for p in arr:
			h = (p.get("handle") or "").strip().lower()
			if h:
				page_handles.add(h)
				ts = slugify(p.get("title") or "", lowercase=True)
				if ts:
					page_title_map.setdefault(ts, h)
			since_id = p.get("id")

	return (prod_handles, prod_title_map), collection_handles, collection_title_map, page_handles, page_title_map


def main() -> None:
	parser = argparse.ArgumentParser(description="Generate Shopify URL Redirects CSV from WordPress URLs and Shopify product handles.")
	parser.add_argument("--shopify-products", required=True, help="Path to Shopify products CSV (must contain 'Handle' column)")
	parser.add_argument("--wp-urls-file", help="Path to a file containing WordPress URLs (.txt newline-separated or .csv with 'url' column)")
	parser.add_argument("--wp-sitemap", help="URL to WordPress sitemap.xml (or sitemap index)")
	parser.add_argument("--homepage", default="/", help="Fallback target path for unmatched URLs (default '/')")
	parser.add_argument("--blog-handle", default=None, help="Shopify blog handle for mapping WP posts (default: disabled)")
	parser.add_argument("--language-prefixes", default=None, help="Comma-separated language prefixes to mirror (e.g., 'he,en')")
	parser.add_argument("--no-trailing-variants", action="store_true", help="Do not generate both slash/non-slash variants for sources")
	parser.add_argument("--use-shopify-api", action="store_true", help="Also fetch products/pages/collections from Shopify Admin API to improve matches (uses SHOPIFY_STORE_DOMAIN and SHOPIFY_ADMIN_API_ACCESS_TOKEN)")
	parser.add_argument("--output", default="shopify_redirects.csv", help="Output CSV path (default shopify_redirects.csv)")
	parser.add_argument("--infer-from-shopify", action="store_true", help="Infer WordPress URLs from Shopify products/tags when sitemap/URL list not available")
	args = parser.parse_args()

	# If neither sitemap nor URLs file is provided, allow inference mode
	if not args.wp_urls_file and not args.wp_sitemap and not args.infer_from_shopify:
		raise SystemExit("Provide --wp-urls-file or --wp-sitemap, or pass --infer-from-shopify")

	product_handles, title_slug_to_handle = read_shopify_product_index(args.shopify_products)
	if not product_handles:
		raise SystemExit("No product handles found in Shopify products CSV")

	collection_map: Dict[str, str] = {}
	page_handles: Set[str] = set()
	page_title_map: Dict[str, str] = {}
	if args.use_shopify_api:
		shop_domain = os.getenv("SHOPIFY_STORE_DOMAIN")
		shop_token = os.getenv("SHOPIFY_ADMIN_API_ACCESS_TOKEN")
		if not shop_domain or not shop_token:
			print("WARN: --use-shopify-api specified but SHOPIFY_STORE_DOMAIN/SHOPIFY_ADMIN_API_ACCESS_TOKEN not set; skipping API fetch")
		else:
			try:
				(prod_handles_api, prod_title_map_api), collection_handles, collection_title_map, page_handles, page_title_map = fetch_shopify_indexes_via_api(shop_domain, shop_token)
				# Merge API results with CSV (do not drop CSV content)
				product_handles.update(prod_handles_api)
				title_slug_to_handle.update(prod_title_map_api)
				# Build collection fallback map: prefer exact handle; else title slug
				for h in collection_handles:
					collection_map[h] = f"/collections/{h}"
				for ts, h in collection_title_map.items():
					collection_map.setdefault(ts, f"/collections/{h}")
			except Exception as e:
				print(f"WARN: Failed to fetch Shopify indexes via API: {e}")

	wp_urls: List[str] = []
	if args.wp_urls_file:
		wp_urls.extend(iter_wp_urls_from_file(args.wp_urls_file))
	if args.wp_sitemap:
		try:
			wp_urls.extend(fetch_urls_from_sitemap(args.wp_sitemap))
		except Exception as e:
			print(f"WARN: Failed to read sitemap {args.wp_sitemap}: {e}")

	# Deduplicate while preserving order of first occurrence
	seen: Set[str] = set()
	unique_urls: List[str] = []
	for u in wp_urls:
		if u not in seen:
			seen.add(u)
			unique_urls.append(u)

	language_prefixes = [p.strip() for p in (args.language_prefixes or "").split(",") if p.strip()] if args.language_prefixes else None
	redirects: Dict[str, str] = {}
	if unique_urls:
		redirects = build_redirects(
			unique_urls,
			product_handles,
			title_slug_to_handle,
			collection_fallback_by_slug=collection_map or None,
			page_handles=page_handles or None,
			page_title_slug_to_handle=page_title_map or None,
			blog_handle=(args.blog_handle or None),
			language_prefixes=language_prefixes,
			add_variants=not args.no_trailing_variants,
			homepage=args.homepage,
		)
	elif args.infer_from_shopify:
		tag_slugs = read_shopify_tags(args.shopify_products)
		redirects = build_inferred_redirects(
			product_handles,
			title_slug_to_handle,
			tag_slugs=tag_slugs,
			language_prefixes=language_prefixes,
			add_variants=not args.no_trailing_variants,
			homepage=args.homepage,
		)
	else:
		print("WARN: No WordPress URLs found and --infer-from-shopify not provided; writing empty CSV")
	write_shopify_redirect_csv(args.output, redirects)
	print(f"Wrote {len(redirects)} redirects -> {args.output}")


if __name__ == "__main__":
	try:
		main()
	except KeyboardInterrupt:
		sys.exit(130)
	except SystemExit as e:
		raise
	except Exception as exc:
		print(f"Fatal error: {exc}")
		sys.exit(1)


