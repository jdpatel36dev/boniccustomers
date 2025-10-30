import os
import sys
import time
import json
import mimetypes
import base64
import re
import html
from typing import Any, Dict, List, Optional, Tuple

import requests
from slugify import slugify

WC_API_VERSION = "wc/v3"
SHOPIFY_API_VERSION = "2025-07"

_session = requests.Session()
_session.headers.update({
	"User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0 Safari/537.36",
	"Accept": "*/*",
	"Accept-Language": "en-US,en;q=0.9",
	"Referer": "https://bonic.co.il/",
})

UPLOADS_BASE = "https://bonic.co.il/wp-content/uploads/"

# --- Option name normalization ---
# Many Shopify themes (e.g., Dawn) render color swatches only when the
# product option name is exactly "Color". Woo attributes often come in various
# languages or formats (e.g., "Color 1", "צבע", "גוון"). We map such
# synonyms to "Color" so swatches work.
COLOR_OPTION_SYNONYMS = {
    "color",
    "colour",
    "color 1",
    "color1",
    "couleur",
    "צבע",
    "צבעים",
    "צבע 1",
    "גוון",
    "גוונים",
    "shade",
    "tone",
}


def normalize_option_name(name: str) -> str:
	"""Normalize Woo/WordPress attribute names to Shopify-friendly option names.

	Currently focuses on Color so swatches render in theme.
	"""
	try:
		key = (name or "").strip().lower()
		if key in COLOR_OPTION_SYNONYMS:
			return "Color"
		return name
	except Exception:
		return name


# --- Smart collection helpers ---
_smart_collection_cache_by_title: Dict[str, int] = {}


def shopify_list_smart_collections(store_domain: str, token: str, limit: int = 250) -> List[Dict[str, Any]]:
	"""Fetch smart collections (single page). Good enough for <=250 collections."""
	headers = {"X-Shopify-Access-Token": token}
	resp = _session.get(
		f"https://{store_domain}/admin/api/{SHOPIFY_API_VERSION}/smart_collections.json",
		headers=headers,
		params={"limit": limit},
		timeout=60,
	)
	if resp.status_code >= 400:
		return []
	return resp.json().get("smart_collections", [])


def shopify_create_smart_collection(store_domain: str, token: str, title: str) -> Optional[Dict[str, Any]]:
	"""Create a smart collection that auto-collects by product tag equals title."""
	url = f"https://{store_domain}/admin/api/{SHOPIFY_API_VERSION}/smart_collections.json"
	headers = {"X-Shopify-Access-Token": token, "Content-Type": "application/json"}
	payload = {
		"smart_collection": {
			"title": title,
			"rules": [
				{"column": "tag", "relation": "equals", "condition": title}
			],
			"disjunctive": False,
		}
	}
	resp = _session.post(url, headers=headers, data=json.dumps(payload), timeout=60)
	if resp.status_code >= 400:
		print(f"WARN: create smart collection '{title}' failed: {resp.status_code} {resp.text}")
		return None
	return resp.json().get("smart_collection")


def ensure_smart_collection(store_domain: str, token: str, title: str) -> Optional[int]:
	"""Return smart collection id by title, creating if absent; cached per run."""
	if not title:
		return None
	if title in _smart_collection_cache_by_title:
		return _smart_collection_cache_by_title[title]
	# Populate cache on first call
	if not _smart_collection_cache_by_title:
		for sc in shopify_list_smart_collections(store_domain, token):
			try:
				_smart_collection_cache_by_title[sc.get("title")] = int(sc.get("id"))
			except Exception:
				pass
	if title in _smart_collection_cache_by_title:
		return _smart_collection_cache_by_title[title]
	created = shopify_create_smart_collection(store_domain, token, title)
	if created and created.get("id"):
		_smart_collection_cache_by_title[title] = int(created.get("id"))
		return int(created.get("id"))
	return None


def get_wc_category_names(wc_product: Dict[str, Any]) -> List[str]:
	"""Extract category names from Woo product as flat list of strings."""
	names: List[str] = []
	for c in wc_product.get("categories", []) or []:
		name = c.get("name")
		if name and name not in names:
			names.append(name)
	return names


def ensure_collections_for_categories(store_domain: str, token: str, category_names: List[str]) -> None:
	for title in category_names:
		try:
			ensure_smart_collection(store_domain, token, title)
		except Exception as e:
			print(f"WARN: ensure collection failed for '{title}': {e}")

# --- Custom field mapping ---
CUSTOM_FIELD_SYNONYMS: Dict[str, List[str]] = {
	"usage_instructions_warnings": [
		"הוראות שימוש ואזהרות", "הוראות שימוש", "אזהרות", "instructions", "usage", "warnings", "instructions_and_warnings",
		"use_warrning", "use_warning", "use_warnings", "use_instructions", "directions",
	],
	"product_ingredients": [
		"רכיבי מוצר", "מרכיבים", "ingredients", "product_ingredients", "product_spes", "product_specs",
	],
	"gotolstoys_code": [
		"קוד gotolstoys", "gotolstoys", "gotolstoys_code", "קוד gotoloystoys", "gotolstoyscode",
		"gotolstoy", "gotolstoy_code", "קוד gotolstoy",
	],
	"review_text": [
		"טקסט חוות דעת", "חוות דעת", "review_text", "reviews_text",
	],
}

# Metafield keys and types we will ensure definitions for (namespace 'woo')
METAFIELD_DEFS: List[Tuple[str, str]] = [
	("wc_id", "single_line_text_field"),
	("wc_permalink", "single_line_text_field"),
	("wc_slug", "single_line_text_field"),
	("wc_type", "single_line_text_field"),
	("wc_price", "single_line_text_field"),
	("wc_regular_price", "single_line_text_field"),
	("wc_sale_price", "single_line_text_field"),
	("wc_stock_status", "single_line_text_field"),
	("wc_manage_stock", "single_line_text_field"),
	("wc_stock_quantity", "single_line_text_field"),
	("wc_dimensions", "json"),
	("wc_weight", "single_line_text_field"),
	("wc_tax_status", "single_line_text_field"),
	("wc_tax_class", "single_line_text_field"),
	("wc_shipping_class", "single_line_text_field"),
	("wc_attributes", "json"),
	("wc_categories", "json"),
	("wc_tags", "json"),
	("wc_images", "json"),
	("wc_variations", "json"),
	("wc_short_description", "multi_line_text_field"),
	("wc_meta_data", "json"),
	("wc_upsell_ids", "json"),
	("wc_cross_sell_ids", "json"),
	("wc_raw", "json"),
	("usage_instructions_warnings", "multi_line_text_field"),
	("product_ingredients", "multi_line_text_field"),
	("gotolstoys_code", "single_line_text_field"),
	("review_text", "multi_line_text_field"),
]


def normalize_image_url(url: str) -> str:
	if not url:
		return url
	if url.startswith("/wp-content/uploads/"):
		return UPLOADS_BASE + url.split("/wp-content/uploads/", 1)[1]
	if ("/wp-content/uploads/" in url) and url.startswith("http"):
		idx = url.index("/wp-content/uploads/")
		return UPLOADS_BASE + url[idx + len("/wp-content/uploads/"):]
	return url


def normalize_key_for_match(key: str) -> str:
	k = (key or "").strip().lower()
	k = re.sub(r"\s+", " ", k)
	k = k.replace("_", " ")
	k = re.sub(r"[^0-9a-z\u0590-\u05FF ]", "", k)  # keep latin, hebrew, digits, spaces
	return k


def extract_tolstoy_id(raw: str) -> str:
	if not raw:
		return ""
	val = html.unescape(str(raw))
	m = re.search(r'id="([^"]+)"', val)
	if m:
		return m.group(1).strip()
	# fallback: strip tags and whitespace to a single token
	text = re.sub(r'<[^>]+>', ' ', val)
	text = re.sub(r'\s+', ' ', text).strip()
	return text[:250]


def get_custom_fields_from_wc(wc_product: Dict[str, Any]) -> Dict[str, str]:
	found: Dict[str, str] = {}
	# Search meta_data
	for md in wc_product.get("meta_data", []) or []:
		key = md.get("key")
		val = md.get("value")
		if key is None or val in (None, "", [], {}):
			continue
		nk = normalize_key_for_match(str(key))
		for target, synonyms in CUSTOM_FIELD_SYNONYMS.items():
			for syn in synonyms:
				if normalize_key_for_match(syn) == nk:
					if target == "gotolstoys_code":
						found.setdefault(target, extract_tolstoy_id(str(val)))
					else:
						found.setdefault(target, str(val))
					break

	# Search attributes by name
	for attr in wc_product.get("attributes", []) or []:
		name = attr.get("name")
		values = attr.get("options") or []
		if not name or not values:
			continue
		nk = normalize_key_for_match(str(name))
		joined = ", ".join([str(v) for v in values if v])
		for target, synonyms in CUSTOM_FIELD_SYNONYMS.items():
			for syn in synonyms:
				if normalize_key_for_match(syn) == nk and joined:
					# Do not overwrite if meta_data already provided a value
					found.setdefault(target, joined)
					break

	return found


def html_to_richtext_json(html_str: str) -> Dict[str, Any]:
	text = html.unescape(str(html_str or ""))
	parts = re.split(r"</p>|<br\s*/?>|\n{2,}|\r\n{2,}", text, flags=re.IGNORECASE)
	paragraphs: List[str] = []
	for part in parts:
		clean = re.sub(r"<[^>]+>", " ", part)
		clean = re.sub(r"\s+", " ", clean).strip()
		if clean:
			paragraphs.append(clean)
	if not paragraphs:
		clean = re.sub(r"<[^>]+>", " ", text)
		clean = re.sub(r"\s+", " ", clean).strip()
		paragraphs = [clean] if clean else [""]
	children: List[Dict[str, Any]] = []
	for p in paragraphs:
		children.append({"type": "paragraph", "children": [{"type": "text", "value": p}]})
	return {"type": "root", "children": children}


def read_env(key: str, default: Optional[str] = None) -> str:
	value = os.getenv(key, default)
	if value is None:
		raise RuntimeError(f"Missing required env var: {key}")
	return value


def load_env_from_optional_file() -> None:
	paths = [".env", "config.env"]
	for path in paths:
		if os.path.isfile(path):
			try:
				with open(path, "r", encoding="utf-8") as f:
					for line in f:
						line = line.strip()
						if not line or line.startswith("#"):
							continue
						if "=" in line:
							k, v = line.split("=", 1)
							os.environ.setdefault(k.strip(), v.strip())
			except Exception:
				pass


def wc_request(site_url: str, key: str, secret: str, path: str, params: Dict[str, Any]) -> Dict[str, Any]:
	url = f"{site_url}/wp-json/{WC_API_VERSION}/{path.lstrip('/')}"
	resp = _session.get(url, params=params, auth=(key, secret), timeout=60)
	resp.raise_for_status()
	return resp.json()


def wc_get_products(site_url: str, key: str, secret: str, per_page: int = 5) -> List[Dict[str, Any]]:
	params = {"per_page": per_page, "page": 1, "status": "publish"}
	products = wc_request(site_url, key, secret, "products", params)
	if isinstance(products, dict):
		products = products.get("data", [])
	return products


def wc_get_products_all(site_url: str, key: str, secret: str, status: str = "publish", max_total: Optional[int] = None) -> List[Dict[str, Any]]:
	all_products: List[Dict[str, Any]] = []
	page = 1
	per_page = 100
	while True:
		params = {"per_page": per_page, "page": page, "status": status}
		batch = wc_request(site_url, key, secret, "products", params)
		if isinstance(batch, dict):
			batch = batch.get("data", [])
		if not batch:
			break
		all_products.extend(batch)
		if max_total and len(all_products) >= max_total:
			all_products = all_products[:max_total]
			break
		if len(batch) < per_page:
			break
		page += 1
		time.sleep(0.1)
	return all_products


def is_valid_image_url(url: str) -> bool:
	try:
		resp = _session.head(url, timeout=15, allow_redirects=True)
		if resp.status_code >= 400:
			return False
		ct = resp.headers.get("content-type", "").lower()
		if "image" in ct:
			return True
		resp2 = _session.get(url, stream=True, timeout=15)
		resp2.raise_for_status()
		ct2 = resp2.headers.get("content-type", "").lower()
		return "image" in ct2
	except Exception:
		return False


def download_image_as_attachment(url: str) -> Optional[Tuple[str, str]]:
	try:
		norm = normalize_image_url(url)
		resp = _session.get(norm, timeout=60)
		resp.raise_for_status()
		data = resp.content
		if len(data) > 20 * 1024 * 1024:
			return None
		b64 = base64.b64encode(data).decode("utf-8")
		filename = norm.split("?")[0].rstrip("/").split("/")[-1] or "image.jpg"
		if "." not in filename:
			ext = mimetypes.guess_extension(resp.headers.get("content-type", "").split(";")[0].strip()) or ".jpg"
			filename = f"{filename}{ext}"
		return b64, filename
	except Exception:
		return None


def shopify_create_product(store_domain: str, token: str, product_payload: Dict[str, Any]) -> Dict[str, Any]:
	url = f"https://{store_domain}/admin/api/{SHOPIFY_API_VERSION}/products.json"
	headers = {"X-Shopify-Access-Token": token, "Content-Type": "application/json"}
	resp = _session.post(url, headers=headers, data=json.dumps({"product": product_payload}), timeout=120)
	if resp.status_code >= 400:
		raise RuntimeError(f"Shopify product create failed: {resp.status_code} {resp.text}")
	return resp.json()["product"]


def shopify_update_product(store_domain: str, token: str, product_id: int, fields: Dict[str, Any]) -> Dict[str, Any]:
	url = f"https://{store_domain}/admin/api/{SHOPIFY_API_VERSION}/products/{product_id}.json"
	headers = {"X-Shopify-Access-Token": token, "Content-Type": "application/json"}
	payload = {"product": {"id": product_id, **fields}}
	resp = _session.put(url, headers=headers, data=json.dumps(payload), timeout=120)
	if resp.status_code >= 400:
		raise RuntimeError(f"Shopify product update failed: {resp.status_code} {resp.text}")
	return resp.json()["product"]


def shopify_update_product_partial(store_domain: str, token: str, product_id: int, fields: Dict[str, Any]) -> Optional[Dict[str, Any]]:
	"""Update product with partial fields; returns product or None on error."""
	try:
		return shopify_update_product(store_domain, token, product_id, fields)
	except Exception as e:
		print(f"WARN: partial product update failed for {product_id}: {e}")
		return None


def shopify_get_product(store_domain: str, token: str, product_id: int) -> Dict[str, Any]:
	url = f"https://{store_domain}/admin/api/{SHOPIFY_API_VERSION}/products/{product_id}.json"
	headers = {"X-Shopify-Access-Token": token}
	resp = _session.get(url, headers=headers, timeout=60)
	resp.raise_for_status()
	return resp.json().get("product", {})


def shopify_list_images(store_domain: str, token: str, product_id: int) -> List[Dict[str, Any]]:
	url = f"https://{store_domain}/admin/api/{SHOPIFY_API_VERSION}/products/{product_id}/images.json"
	headers = {"X-Shopify-Access-Token": token}
	resp = _session.get(url, headers=headers, timeout=60)
	if resp.status_code >= 400:
		return []
	return resp.json().get("images", [])


def shopify_delete_image(store_domain: str, token: str, product_id: int, image_id: int) -> None:
	url = f"https://{store_domain}/admin/api/{SHOPIFY_API_VERSION}/products/{product_id}/images/{image_id}.json"
	headers = {"X-Shopify-Access-Token": token}
	_session.delete(url, headers=headers, timeout=60)


def shopify_add_images(store_domain: str, token: str, product_id: int, images: List[Dict[str, Any]]) -> None:
	if not images:
		return
	url = f"https://{store_domain}/admin/api/{SHOPIFY_API_VERSION}/products/{product_id}/images.json"
	headers = {"X-Shopify-Access-Token": token, "Content-Type": "application/json"}
	position = 1
	for img in images:
		payload = {"image": {**img, "position": position}}
		try:
			resp = _session.post(url, headers=headers, data=json.dumps(payload), timeout=120)
			if resp.status_code >= 400:
				print(f"WARN: image add failed: {resp.status_code} {resp.text}")
		except Exception as e:
			print(f"WARN: image add exception: {e}")
		position += 1
		time.sleep(0.15)


def shopify_create_metafields(store_domain: str, token: str, owner_resource: str, owner_id: int, metafields: List[Dict[str, Any]]) -> None:
	url = f"https://{store_domain}/admin/api/{SHOPIFY_API_VERSION}/metafields.json"
	headers = {"X-Shopify-Access-Token": token, "Content-Type": "application/json"}
	for mf in metafields:
		mf_payload = dict(mf)
		mf_payload["owner_resource"] = owner_resource
		mf_payload["owner_id"] = owner_id
		resp = _session.post(url, headers=headers, data=json.dumps({"metafield": mf_payload}), timeout=60)
		if resp.status_code >= 400:
			print(f"WARN: metafield create failed for {mf.get('key')}: {resp.status_code} {resp.text}")
			time.sleep(0.1)


def shopify_get_primary_location_id(store_domain: str, token: str) -> Optional[int]:
	url = f"https://{store_domain}/admin/api/{SHOPIFY_API_VERSION}/locations.json"
	headers = {"X-Shopify-Access-Token": token}
	try:
		resp = _session.get(url, headers=headers, timeout=60)
		resp.raise_for_status()
		locs = resp.json().get("locations", [])
		active = [l for l in locs if l.get("active")]
		loc = (active[0] if active else (locs[0] if locs else None))
		return int(loc.get("id")) if loc else None
	except Exception as e:
		print(f"WARN: could not fetch locations: {e}")
		return None


def shopify_update_variant_tracking(store_domain: str, token: str, variant_id: int, track: bool = True) -> Dict[str, Any]:
	url = f"https://{store_domain}/admin/api/{SHOPIFY_API_VERSION}/variants/{variant_id}.json"
	headers = {"X-Shopify-Access-Token": token, "Content-Type": "application/json"}
	payload = {"variant": {"id": variant_id}}
	if track:
		payload["variant"]["inventory_management"] = "shopify"
		payload["variant"]["inventory_policy"] = "deny"
	resp = _session.put(url, headers=headers, data=json.dumps(payload), timeout=60)
	resp.raise_for_status()
	return resp.json().get("variant", {})


def shopify_set_inventory_level(store_domain: str, token: str, location_id: int, inventory_item_id: int, available: int) -> None:
	url = f"https://{store_domain}/admin/api/{SHOPIFY_API_VERSION}/inventory_levels/set.json"
	headers = {"X-Shopify-Access-Token": token, "Content-Type": "application/json"}
	payload = {"location_id": location_id, "inventory_item_id": inventory_item_id, "available": int(available)}
	resp = _session.post(url, headers=headers, data=json.dumps(payload), timeout=60)
	if resp.status_code >= 400:
		print(f"WARN: inventory set failed: {resp.status_code} {resp.text}")


def ensure_inventory(store_domain: str, token: str, sp: Dict[str, Any], wc_product: Dict[str, Any], force_default_qty: bool, default_qty: int) -> None:
	location_id = shopify_get_primary_location_id(store_domain, token)
	if not location_id:
		print("WARN: No location found; cannot set inventory levels")
		return

	# Build desired quantities from WooCommerce or default
	wc_type = wc_product.get("type")
	sku_to_qty: Dict[str, int] = {}
	if wc_type == "variable" and wc_product.get("variations_expanded"):
		for var in wc_product.get("variations_expanded"):
			sku = var.get("sku") or str(var.get("id"))
			qty = var.get("stock_quantity")
			if qty is None or qty == "":
				qty_val = default_qty if force_default_qty else 0
			else:
				qty_val = int(float(qty))
			sku_to_qty[sku] = qty_val
	else:
		sku = wc_product.get("sku") or str(wc_product.get("id"))
		qty = wc_product.get("stock_quantity")
		if qty is None or qty == "":
			qty_val = default_qty if force_default_qty else 0
		else:
			qty_val = int(float(qty))
		sku_to_qty[sku] = qty_val

	product = sp if sp.get("variants") else shopify_get_product(store_domain, token, int(sp.get("id")))
	for variant in product.get("variants", []) or []:
		variant_id = int(variant.get("id"))
		sku = variant.get("sku") or ""
		qty = sku_to_qty.get(sku, default_qty if force_default_qty else 0)
		try:
			updated_variant = shopify_update_variant_tracking(store_domain, token, variant_id, track=True)
			inv_item_id = int((updated_variant or variant).get("inventory_item_id"))
			shopify_set_inventory_level(store_domain, token, location_id, inv_item_id, qty)
		except Exception as e:
			print(f"WARN: inventory update failed for variant {variant_id}: {e}")
		time.sleep(0.1)


def extract_shopify_product_payload(wc_product: Dict[str, Any], publish: bool, default_vendor: str) -> Tuple[Dict[str, Any], List[Dict[str, Any]], List[str]]:
	title = wc_product.get("name") or f"Product {wc_product.get('id')}"
	body_html = wc_product.get("description") or wc_product.get("short_description") or ""
	status = "active" if publish else "draft"
	vendor = wc_product.get("brand") or default_vendor

	tags: List[str] = []
	for t in wc_product.get("tags", []) or []:
		name = t.get("name")
		if name:
			tags.append(name)
	for c in wc_product.get("categories", []) or []:
		name = c.get("name")
		if name and name not in tags:
			tags.append(name)

	options: List[Dict[str, Any]] = []
	variants: List[Dict[str, Any]] = []
	wc_type = wc_product.get("type")
	if wc_type == "variable":
		for attr in wc_product.get("attributes", []) or []:
			if not attr.get("variation"):
				continue
			name = attr.get("name") or attr.get("slug") or "Option"
			name = normalize_option_name(name)
			values = attr.get("options") or []
			if values:
				options.append({"name": name, "values": values})

		for var in wc_product.get("variations_expanded", []) or []:
			variant_options: List[str] = []
			for attr in var.get("attributes", []) or []:
				variant_options.append(attr.get("option") or "")
			variant_obj: Dict[str, Any] = {
				"title": " / ".join([v for v in variant_options if v]),
				"sku": var.get("sku") or str(var.get("id")),
				"price": var.get("price") or var.get("regular_price") or "0.00",
				"compare_at_price": var.get("regular_price") or None,
				"requires_shipping": True,
				"weight": float(var.get("weight") or 0) if var.get("weight") else 0,
				"weight_unit": "g",
				"option1": variant_options[0] if len(variant_options) > 0 else None,
				"option2": variant_options[1] if len(variant_options) > 1 else None,
				"option3": variant_options[2] if len(variant_options) > 2 else None,
			}
			variants.append(variant_obj)
	else:
		variants = [{
			"title": title,
			"sku": wc_product.get("sku") or str(wc_product.get("id")),
			"price": wc_product.get("price") or wc_product.get("regular_price") or "0.00",
			"compare_at_price": wc_product.get("regular_price") or None,
			"requires_shipping": True,
			"weight": float(wc_product.get("weight") or 0) if wc_product.get("weight") else 0,
			"weight_unit": "g",
		}]

	# Prepare images and fallback srcs
	images_for_upload: List[Dict[str, Any]] = []
	wc_image_srcs: List[str] = []
	for img in (wc_product.get("images") or [])[:15]:
		src = normalize_image_url(img.get("src"))
		alt = img.get("alt") or img.get("name") or title
		if not src:
			continue
		wc_image_srcs.append(src)
		att = download_image_as_attachment(src)
		if att:
			b64, filename = att
			images_for_upload.append({"attachment": b64, "alt": alt, "filename": filename})
		else:
			if is_valid_image_url(src):
				images_for_upload.append({"src": src, "alt": alt})

	payload: Dict[str, Any] = {
		"title": title,
		"body_html": body_html,
		"vendor": vendor,
		"product_type": wc_product.get("type") or "",
		"status": status,
		"tags": ", ".join(tags) if tags else "",
		"variants": variants,
	}
	if options:
		payload["options"] = options

	return payload, images_for_upload, wc_image_srcs


def ensure_tags_for_product(store_domain: str, token: str, product: Dict[str, Any], wc_product: Dict[str, Any]) -> None:
	"""Ensure Shopify product has Woo categories/tags as product tags."""
	current_tags = [t.strip() for t in (product.get("tags") or "").split(",") if t.strip()]
	desired: List[str] = list(current_tags)
	for t in wc_product.get("tags", []) or []:
		name = t.get("name")
		if name and name not in desired:
			desired.append(name)
	for c in wc_product.get("categories", []) or []:
		name = c.get("name")
		if name and name not in desired:
			desired.append(name)
	if set(desired) != set(current_tags):
		shopify_update_product_partial(store_domain, token, int(product.get("id")), {"tags": ", ".join(desired)})


def normalize_product_color_option(store_domain: str, token: str, product: Dict[str, Any]) -> None:
	"""Rename any color-like option name to 'Color' so theme swatches work."""
	changed = False
	options_payload: List[Dict[str, Any]] = []
	for opt in product.get("options", []) or []:
		name = opt.get("name") or ""
		if (name or "").strip().lower() in COLOR_OPTION_SYNONYMS and name != "Color":
			options_payload.append({"id": opt.get("id"), "name": "Color"})
			changed = True
	if changed and options_payload:
		shopify_update_product_partial(store_domain, token, int(product.get("id")), {"options": options_payload})


def build_wc_metafields(wc_product: Dict[str, Any]) -> List[Dict[str, Any]]:
	mf: List[Dict[str, Any]] = []
	namespace = "woo"
	# Namespace used to surface values in Admin (user may have created defs in 'custom')
	display_ns = os.getenv("DISPLAY_METAFIELD_NAMESPACE", namespace)
	use_rich = os.getenv("DISPLAY_RICH_TEXT", "true").lower() == "true"

	def add_text_ns(ns: str, key: str, value: Optional[str]):
		if not value:
			return
		mf.append({"namespace": ns, "key": key, "type": "single_line_text_field", "value": str(value)})

	def add_multiline_ns(ns: str, key: str, value: Optional[str]):
		if not value:
			return
		mf.append({"namespace": ns, "key": key, "type": "multi_line_text_field", "value": str(value)})

	def add_richtext_ns(ns: str, key: str, value_html: Optional[str]):
		if not value_html:
			return
		rt = html_to_richtext_json(value_html)
		mf.append({"namespace": ns, "key": key, "type": "rich_text_field", "value": json.dumps(rt, ensure_ascii=False)})

	def add_json_ns(ns: str, key: str, value: Any):
		if value in (None, "", [], {}):
			return
		mf.append({"namespace": ns, "key": key, "type": "json", "value": json.dumps(value, ensure_ascii=False)})

	# Existing mappings (system namespace 'woo')
	add_text_ns(namespace, "wc_id", str(wc_product.get("id")))
	add_text_ns(namespace, "wc_permalink", wc_product.get("permalink"))
	add_text_ns(namespace, "wc_slug", wc_product.get("slug"))
	add_text_ns(namespace, "wc_type", wc_product.get("type"))
	add_text_ns(namespace, "wc_price", wc_product.get("price"))
	add_text_ns(namespace, "wc_regular_price", wc_product.get("regular_price"))
	add_text_ns(namespace, "wc_sale_price", wc_product.get("sale_price"))
	add_text_ns(namespace, "wc_stock_status", wc_product.get("stock_status"))
	add_text_ns(namespace, "wc_manage_stock", str(wc_product.get("manage_stock")))
	add_text_ns(namespace, "wc_stock_quantity", str(wc_product.get("stock_quantity")))
	add_json_ns(namespace, "wc_dimensions", wc_product.get("dimensions"))
	add_text_ns(namespace, "wc_weight", wc_product.get("weight"))
	add_text_ns(namespace, "wc_tax_status", wc_product.get("tax_status"))
	add_text_ns(namespace, "wc_tax_class", wc_product.get("tax_class"))
	add_text_ns(namespace, "wc_shipping_class", wc_product.get("shipping_class"))
	add_json_ns(namespace, "wc_attributes", wc_product.get("attributes"))
	add_json_ns(namespace, "wc_categories", wc_product.get("categories"))
	add_json_ns(namespace, "wc_tags", wc_product.get("tags"))
	add_json_ns(namespace, "wc_images", wc_product.get("images"))
	if wc_product.get("variations_expanded"):
		add_json_ns(namespace, "wc_variations", wc_product.get("variations_expanded"))
	add_multiline_ns(namespace, "wc_short_description", wc_product.get("short_description"))
	add_json_ns(namespace, "wc_meta_data", wc_product.get("meta_data"))
	add_json_ns(namespace, "wc_upsell_ids", wc_product.get("upsell_ids"))
	add_json_ns(namespace, "wc_cross_sell_ids", wc_product.get("cross_sell_ids"))
	add_json_ns(namespace, "wc_raw", wc_product)

	# Custom fields mapping
	custom = get_custom_fields_from_wc(wc_product)

	# Write to system namespace (raw, multi-line/json)
	add_multiline_ns(namespace, "usage_instructions_warnings", custom.get("usage_instructions_warnings"))
	add_multiline_ns(namespace, "product_ingredients", custom.get("product_ingredients"))
	add_text_ns(namespace, "gotolstoys_code", custom.get("gotolstoys_code"))
	add_multiline_ns(namespace, "review_text", custom.get("review_text"))

	# Duplicate to display namespace (so Admin shows values under user-created defs)
	if display_ns != namespace:
		# Always write gotolstoys_code as single line in display namespace
		add_text_ns(display_ns, "gotolstoys_code", custom.get("gotolstoys_code"))
		if use_rich:
			# rich text fields will be set via GraphQL later
			pass
		else:
			add_multiline_ns(display_ns, "usage_instructions_warnings", custom.get("usage_instructions_warnings"))
			add_multiline_ns(display_ns, "product_ingredients", custom.get("product_ingredients"))
			add_multiline_ns(display_ns, "review_text", custom.get("review_text"))

	return mf


def expand_wc_variations(site_url: str, key: str, secret: str, product_id: int) -> List[Dict[str, Any]]:
	try:
		variations = wc_request(site_url, key, secret, f"products/{product_id}/variations", {"per_page": 100})
		if isinstance(variations, dict):
			variations = variations.get("data", [])
		return variations
	except Exception as e:
		print(f"WARN: Unable to fetch variations for product {product_id}: {e}")
		return []


def find_shopify_product_by_wc_id(store_domain: str, token: str, wc_id: str) -> Optional[int]:
	url = f"https://{store_domain}/admin/api/{SHOPIFY_API_VERSION}/metafields.json"
	params = {"owner_resource": "product", "namespace": "woo", "key": "wc_id", "limit": 250}
	headers = {"X-Shopify-Access-Token": token}
	try:
		resp = _session.get(url, headers=headers, params=params, timeout=60)
		resp.raise_for_status()
		for mf in resp.json().get("metafields", []):
			if str(mf.get("value")) == str(wc_id):
				return int(mf.get("owner_id"))
		return None
	except Exception as e:
		print(f"WARN: find by wc_id failed: {e}")
		return None


def find_shopify_product_by_title_or_sku(store_domain: str, token: str, wc_product: Dict[str, Any]) -> Optional[int]:
	name = (wc_product.get("name") or "").strip()
	skus: List[str] = []
	if wc_product.get("type") == "variable" and wc_product.get("variations_expanded"):
		for var in wc_product["variations_expanded"]:
			skus.append(var.get("sku") or str(var.get("id")))
	else:
		skus.append(wc_product.get("sku") or str(wc_product.get("id")))
	products = shopify_list_products(store_domain, token, pages=6)
	cand_id: Optional[int] = None
	for p in products:
		if p.get("title") == name:
			cand_id = int(p.get("id"))
			break
		for v in p.get("variants", []) or []:
			if (v.get("sku") or "") in skus:
				cand_id = int(p.get("id"))
				break
		if cand_id:
			break
	return cand_id


def ensure_images(store_domain: str, token: str, product_id: int, images_for_upload: List[Dict[str, Any]], wc_image_srcs: Optional[List[str]] = None) -> None:
	# Remove existing
	existing = shopify_list_images(store_domain, token, product_id)
	for img in existing:
		try:
			shopify_delete_image(store_domain, token, product_id, int(img.get("id")))
		except Exception:
			pass
	# Try attachments/src prepared
	shopify_add_images(store_domain, token, product_id, images_for_upload)
	time.sleep(0.2)
	post = shopify_list_images(store_domain, token, product_id)
	if post:
		print(f"Images attached: {len(post)}")
		return
	# Fallback: try direct srcs if available
	fallback_images: List[Dict[str, Any]] = []
	if wc_image_srcs:
		pos = 1
		for src in wc_image_srcs:
			fallback_images.append({"src": src, "position": pos})
			pos += 1
		shopify_add_images(store_domain, token, product_id, fallback_images)
		time.sleep(0.2)
		post2 = shopify_list_images(store_domain, token, product_id)
		print(f"Fallback images attached: {len(post2)}")


def _basename(url: str) -> str:
	try:
		base = url.split("?", 1)[0].rstrip("/")
		return base.split("/")[-1].lower()
	except Exception:
		return url


def assign_variant_images_from_wc(store_domain: str, token: str, sp: Dict[str, Any], wc_product: Dict[str, Any]) -> None:
	"""Assign Shopify variant image_id based on Woo variation image src.

	Requires that product images already exist in Shopify.
	"""
	if not wc_product.get("variations_expanded"):
		return
	# Get images and variants from Shopify
	product = sp if sp.get("variants") else shopify_get_product(store_domain, token, int(sp.get("id")))
	shop_images = shopify_list_images(store_domain, token, int(product.get("id")))
	image_by_basename = { _basename(img.get("src", "")): int(img.get("id")) for img in shop_images if img.get("src") and img.get("id") }

	# Ensure all variation images exist as product images
	missing_images: List[Dict[str, Any]] = []
	for wv in wc_product.get("variations_expanded") or []:
		img_src = (((wv.get("image") or {}) ).get("src")) or ""
		if not img_src:
			continue
		bn = _basename(normalize_image_url(img_src))
		if bn and bn not in image_by_basename:
			# Try to upload via direct src
			missing_images.append({"src": normalize_image_url(img_src), "alt": wc_product.get("name") or ""})
	# Append missing ones
	if missing_images:
		shopify_add_images(store_domain, token, int(product.get("id")), missing_images)
		time.sleep(0.2)
		shop_images = shopify_list_images(store_domain, token, int(product.get("id")))
		image_by_basename = { _basename(img.get("src", "")): int(img.get("id")) for img in shop_images if img.get("src") and img.get("id") }

	# Build order of options in Shopify for consistent keying
	option_order = [ (opt.get("name") or "").strip() for opt in product.get("options", []) or [] ]
	option_order_lc = [ o.lower() for o in option_order ]

	def key_from_variant(v: Dict[str, Any]) -> tuple:
		return (
			(v.get("option1") or ""),
			(v.get("option2") or ""),
			(v.get("option3") or ""),
		)

	shop_var_by_key = { key_from_variant(v): v for v in product.get("variants", []) or [] }

	# Map Woo variations to keys in the same order as Shopify options
	for wv in wc_product.get("variations_expanded") or []:
		img = (((wv.get("image") or {}) ).get("src")) or ""
		if not img:
			continue
		basename = _basename(normalize_image_url(img))
		img_id = image_by_basename.get(basename)
		if not img_id:
			# Try looser match by endswith
			for bn, iid in image_by_basename.items():
				if bn and (basename.endswith(bn) or bn.endswith(basename)):
					img_id = iid
					break
		if not img_id:
			continue
		# Build key tuple from Woo attributes per Shopify option order
		attr_map = { (a.get("name") or a.get("slug") or "").strip(): (a.get("option") or "") for a in (wv.get("attributes") or []) }
		vals = []
		for name in option_order:
			val = attr_map.get(name)
			if val is None:
				# fallback: match by lower-cased name
				for k,v in attr_map.items():
					if (k or "").strip().lower() == name.strip().lower():
						val = v
						break
			vals.append(val or "")
		key = (vals[0] if len(vals)>0 else "", vals[1] if len(vals)>1 else "", vals[2] if len(vals)>2 else "")
		shop_var = shop_var_by_key.get(key)
		if not shop_var:
			# Fallbacks: match by Woo variant attributes directly
			wv_vals = [a.get("option") or "" for a in (wv.get("attributes") or [])]
			joined = " / ".join([v for v in wv_vals if v])
			first_val = next((v for v in wv_vals if v), "")
			for sv in product.get("variants", []) or []:
				if sv.get("title") == joined or sv.get("title") == first_val or (sv.get("option1") or "") == first_val:
					shop_var = sv
					break
		if not shop_var:
			continue
		try:
			variant_id = int(shop_var.get("id"))
			url = f"https://{store_domain}/admin/api/{SHOPIFY_API_VERSION}/variants/{variant_id}.json"
			headers = {"X-Shopify-Access-Token": token, "Content-Type": "application/json"}
			payload = {"variant": {"id": variant_id, "image_id": img_id}}
			resp = _session.put(url, headers=headers, data=json.dumps(payload), timeout=60)
			if resp.status_code >= 400:
				print(f"WARN: set variant image failed for variant {variant_id}: {resp.status_code} {resp.text}")
		except Exception as e:
			print(f"WARN: set variant image exception: {e}")
		time.sleep(0.05)


# Metafield definition helpers

def shopify_get_metafield_definitions(store_domain: str, token: str, namespace: str, key: Optional[str] = None) -> List[Dict[str, Any]]:
	url = f"https://{store_domain}/admin/api/{SHOPIFY_API_VERSION}/metafield_definitions.json"
	params: Dict[str, Any] = {"owner_type": "product", "namespace": namespace}
	if key:
		params["key"] = key
	headers = {"X-Shopify-Access-Token": token}
	resp = _session.get(url, headers=headers, params=params, timeout=60)
	if resp.status_code >= 400:
		return []
	return resp.json().get("metafield_definitions", [])


def shopify_create_metafield_definition(store_domain: str, token: str, namespace: str, key: str, mtype: str, name: str, description: Optional[str] = None) -> Optional[Dict[str, Any]]:
	url = f"https://{store_domain}/admin/api/{SHOPIFY_API_VERSION}/metafield_definitions.json"
	headers = {"X-Shopify-Access-Token": token, "Content-Type": "application/json"}
	payload = {
		"metafield_definition": {
			"name": name,
			"namespace": namespace,
			"key": key,
			"type": mtype,
			"owner_types": ["product"],
			"visible_to_storefront": False,
		}
	}
	if description:
		payload["metafield_definition"]["description"] = description
	resp = _session.post(url, headers=headers, data=json.dumps(payload), timeout=60)
	if resp.status_code >= 400:
		print(f"WARN: create definition {namespace}.{key} failed: {resp.status_code} {resp.text}")
		return None
	return resp.json().get("metafield_definition")


def ensure_product_metafield_definitions(store_domain: str, token: str) -> None:
	namespace = "woo"
	for key, mtype in METAFIELD_DEFS:
		try:
			defs = shopify_get_metafield_definitions(store_domain, token, namespace, key)
			if defs:
				continue
			name = key.replace("_", " ").title()
			desc = f"Imported from WooCommerce: {key}"
			shopify_create_metafield_definition(store_domain, token, namespace, key, mtype, name, desc)
			time.sleep(0.05)
		except Exception as e:
			print(f"WARN: ensure definition failed for {key}: {e}")

def get_metafield_value(store_domain: str, token: str, owner_resource: str, owner_id: int, namespace: str, key: str) -> Optional[str]:
	"""Fetch a single metafield value via REST; returns value string or None."""
	url = f"https://{store_domain}/admin/api/{SHOPIFY_API_VERSION}/metafields.json"
	headers = {"X-Shopify-Access-Token": token}
	params = {"owner_resource": owner_resource, "owner_id": owner_id, "namespace": namespace, "key": key, "limit": 1}
	resp = _session.get(url, headers=headers, params=params, timeout=60)
	if resp.status_code >= 400:
		return None
	arr = resp.json().get("metafields", [])
	if not arr:
		return None
	return arr[0].get("value")


def get_metafield_value_graphql(store_domain: str, token: str, product_id: int, namespace: str, key: str) -> Optional[str]:
	"""Fetch metafield via GraphQL regardless of definition typing."""
	query = """
	query mf($id: ID!, $ns: String!, $key: String!) {
	  product(id: $id) {
	    metafield(namespace: $ns, key: $key) { value type }
	  }
	}
	"""
	try:
		gid = f"gid://shopify/Product/{product_id}"
		res = graphql_request(store_domain, token, query, {"id": gid, "ns": namespace, "key": key})
		return (((res.get("data", {}) or {}).get("product", {}) or {}).get("metafield") or {}).get("value")
	except Exception:
		return None


def assign_variant_images_from_wc_variations_metafield(store_domain: str, token: str, product_id: int) -> None:
	"""Assign variant images using the stored woo.wc_variations metafield for a product.

	Useful when wc_id is unknown but wc_variations were saved during migration.
	"""
	sp = shopify_get_product(store_domain, token, product_id)
	value = get_metafield_value(store_domain, token, "product", product_id, "woo", "wc_variations") or get_metafield_value_graphql(store_domain, token, product_id, "woo", "wc_variations")
	if not value:
		print(f"INFO: No wc_variations metafield for product {product_id}")
		return
	try:
		wc_vars = json.loads(value)
	except Exception:
		print(f"WARN: wc_variations metafield not valid JSON for product {product_id}")
		return
	wc_product = {"name": sp.get("title"), "variations_expanded": wc_vars}
	assign_variant_images_from_wc(store_domain, token, sp, wc_product)



def shopify_list_products(store_domain: str, token: str, limit: int = 250, pages: int = 4) -> List[Dict[str, Any]]:
	products: List[Dict[str, Any]] = []
	headers = {"X-Shopify-Access-Token": token}
	since_id = None
	for _ in range(pages):
		params: Dict[str, Any] = {"limit": limit, "fields": "id,title,handle,tags,variants"}
		if since_id:
			params["since_id"] = since_id
		resp = _session.get(f"https://{store_domain}/admin/api/{SHOPIFY_API_VERSION}/products.json", headers=headers, params=params, timeout=60)
		if resp.status_code >= 400:
			break
		batch = resp.json().get("products", [])
		if not batch:
			break
		products.extend(batch)
		since_id = batch[-1].get("id")
		if not since_id:
			break
		time.sleep(0.05)
	return products


def graphql_request(store_domain: str, token: str, query: str, variables: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
	url = f"https://{store_domain}/admin/api/{SHOPIFY_API_VERSION}/graphql.json"
	headers = {"X-Shopify-Access-Token": token, "Content-Type": "application/json"}
	payload = {"query": query, "variables": variables or {}}
	resp = _session.post(url, headers=headers, data=json.dumps(payload), timeout=60)
	resp.raise_for_status()
	return resp.json()


def shopify_set_richtext_metafields(store_domain: str, token: str, product_id: int, namespace: str, html_by_key: Dict[str, Optional[str]]) -> None:
	entries: List[Dict[str, Any]] = []
	for key, html_value in html_by_key.items():
		if not html_value:
			continue
		value_json = html_to_richtext_json(html_value)
		entries.append({
			"ownerId": f"gid://shopify/Product/{product_id}",
			"namespace": namespace,
			"key": key,
			"type": "rich_text_field",
			"value": json.dumps(value_json, ensure_ascii=False)
		})
	if not entries:
		return
	mutation = """
	mutation metafieldsSet($metafields: [MetafieldsSetInput!]!) {
	  metafieldsSet(metafields: $metafields) {
	    metafields { id key namespace type }
	    userErrors { field message code }
	  }
	}
	"""
	try:
		res = graphql_request(store_domain, token, mutation, {"metafields": entries})
		errs = (res.get("data", {}) or {}).get("metafieldsSet", {}).get("userErrors", [])
		for e in errs:
			print(f"WARN: rich text metafield error: {e}")
	except Exception as e:
		print(f"WARN: GraphQL rich text set failed: {e}")


def shopify_set_metafields_graphql(store_domain: str, token: str, owner_gid: str, metafields: List[Dict[str, Any]]) -> None:
	"""Bulk set metafields via GraphQL metafieldsSet to reduce REST errors.

	metafields: list of dicts with keys namespace, key, type, value
	"""
	if not metafields:
		return
	entries: List[Dict[str, Any]] = []
	for mf in metafields:
		try:
			entries.append({
				"ownerId": owner_gid,
				"namespace": mf.get("namespace"),
				"key": mf.get("key"),
				"type": mf.get("type"),
				"value": str(mf.get("value", "")),
			})
		except Exception:
			pass
	if not entries:
		return
	mutation = """
	mutation metafieldsSet($metafields: [MetafieldsSetInput!]!) {
	  metafieldsSet(metafields: $metafields) {
	    metafields { id key namespace type }
	    userErrors { field message code }
	  }
	}
	"""
	try:
		res = graphql_request(store_domain, token, mutation, {"metafields": entries})
		errs = (res.get("data", {}) or {}).get("metafieldsSet", {}).get("userErrors", [])
		for e in errs:
			print(f"WARN: metafieldsSet error: {e}")
	except Exception as e:
		print(f"WARN: GraphQL metafieldsSet failed: {e}")


def main() -> None:
	load_env_from_optional_file()

	wc_site_url = read_env("WC_SITE_URL", "https://bonic.co.il").rstrip("/")
	wc_key = read_env("WC_CONSUMER_KEY", "")
	wc_secret = read_env("WC_CONSUMER_SECRET", "")

	shop_domain = read_env("SHOPIFY_STORE_DOMAIN", "bonic-il.myshopify.com")
	shop_token = read_env("SHOPIFY_ADMIN_API_ACCESS_TOKEN", "")

	limit = int(read_env("MIGRATE_LIMIT", "5"))
	publish = read_env("SHOPIFY_PUBLISH", "true").lower() == "true"
	default_vendor = read_env("DEFAULT_VENDOR", "Bonic")
	update_existing = read_env("UPDATE_EXISTING", "true").lower() == "true"
	force_default_qty = read_env("FORCE_DEFAULT_INVENTORY", "true").lower() == "true"
	default_qty = int(read_env("DEFAULT_INVENTORY", "100"))

	if not wc_key or not wc_secret:
		raise RuntimeError("WooCommerce credentials missing. Set WC_CONSUMER_KEY and WC_CONSUMER_SECRET.")
	if not shop_token:
		raise RuntimeError("Shopify Admin API token missing. Set SHOPIFY_ADMIN_API_ACCESS_TOKEN.")

	# Ensure metafield definitions first so Admin UI shows values
	ensure_product_metafield_definitions(shop_domain, shop_token)

	print(f"Fetching up to {limit} products from WooCommerce {wc_site_url} ...")
	if limit <= 0:
		wc_products = wc_get_products_all(wc_site_url, wc_key, wc_secret)
		print(f"Fetched {len(wc_products)} products (all)")
	else:
		wc_products = wc_get_products(wc_site_url, wc_key, wc_secret, per_page=limit)
		print(f"Fetched {len(wc_products)} products")

	# Optional filtering for targeted updates
	flt_title = os.getenv("FILTER_TITLE_CONTAINS", "").strip()
	flt_slug = os.getenv("FILTER_SLUG_EQUALS", "").strip()
	if flt_title or flt_slug:
		before = len(wc_products)
		if flt_title:
			lc = flt_title.lower()
			wc_products = [p for p in wc_products if lc in (p.get("name") or "").lower()]
		if flt_slug:
			wc_products = [p for p in wc_products if (p.get("slug") or "") == flt_slug]
		print(f"Filtered products: {len(wc_products)} (from {before})")

	migrated = 0
	for wc_p in wc_products:
		product_id = wc_p.get("id")
		if wc_p.get("type") == "variable":
			wc_p["variations_expanded"] = expand_wc_variations(wc_site_url, wc_key, wc_secret, int(product_id))

		payload, images_for_upload, wc_image_srcs = extract_shopify_product_payload(wc_p, publish=publish, default_vendor=default_vendor)
		try:
			sp = None
			shopify_product_id: Optional[int] = None

			if update_existing:
				shopify_product_id = find_shopify_product_by_wc_id(shop_domain, shop_token, str(product_id))
				if not shopify_product_id:
					shopify_product_id = find_shopify_product_by_title_or_sku(shop_domain, shop_token, wc_p)

			if shopify_product_id:
				sp = shopify_update_product(shop_domain, shop_token, shopify_product_id, {"status": ("active" if publish else "draft")})
				ensure_images(shop_domain, shop_token, shopify_product_id, images_for_upload, wc_image_srcs)
				sp = shopify_get_product(shop_domain, shop_token, shopify_product_id)
			else:
				if update_existing:
					print(f"SKIP CREATE: WC {product_id} not found in Shopify and UPDATE_EXISTING=true")
					continue
				else:
					sp = shopify_create_product(shop_domain, shop_token, payload)
					ensure_images(shop_domain, shop_token, sp["id"], images_for_upload, wc_image_srcs)

			print(f"Upserted Shopify product #{sp.get('id')} for WC product {product_id} - {sp.get('title')}")

			metafields = build_wc_metafields(wc_p)
			# Prefer GraphQL bulk write to minimize rate limiting and 406 errors
			owner_gid = f"gid://shopify/Product/{int(sp['id'])}"
			shopify_set_metafields_graphql(shop_domain, shop_token, owner_gid, metafields)

			# Ensure product tags mirror Woo tags/categories
			ensure_tags_for_product(shop_domain, shop_token, sp, wc_p)
			# Ensure smart collections exist for each category
			ensure_collections_for_categories(shop_domain, shop_token, get_wc_category_names(wc_p))

			# Normalize color option naming for swatches
			normalize_product_color_option(shop_domain, shop_token, sp)

			# If WC variable with per-variation image, assign to Shopify variants
			assign_variant_images_from_wc(shop_domain, shop_token, sp, wc_p)

			# If using rich text, set via GraphQL to satisfy schema
			display_ns = os.getenv("DISPLAY_METAFIELD_NAMESPACE", "woo")
			if os.getenv("DISPLAY_RICH_TEXT", "true").lower() == "true":
				shopify_set_richtext_metafields(
					shop_domain,
					shop_token,
					int(sp["id"]),
					display_ns,
					{
						"usage_instructions_warnings": get_custom_fields_from_wc(wc_p).get("usage_instructions_warnings"),
						"product_ingredients": get_custom_fields_from_wc(wc_p).get("product_ingredients"),
						"review_text": get_custom_fields_from_wc(wc_p).get("review_text"),
					}
				)

			ensure_inventory(shop_domain, shop_token, sp, wc_p, force_default_qty=force_default_qty, default_qty=default_qty)

			migrated += 1
		except Exception as e:
			print(f"ERROR: Failed to migrate WC product {product_id}: {e}")
			time.sleep(0.3)

	print(f"Done. Migrated {migrated}/{len(wc_products)} products.")


if __name__ == "__main__":
	try:
		main()
	except Exception as exc:
		print(f"Fatal error: {exc}")
		sys.exit(1)
