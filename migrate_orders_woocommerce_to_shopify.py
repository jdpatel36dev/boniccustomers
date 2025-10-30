#!/usr/bin/env python3
import argparse
import json
import os
import sys
import time
from typing import Any, Dict, List, Optional, Set, Tuple

import requests

WC_API_VERSION = "wc/v3"
SHOPIFY_API_VERSION = "2025-07"

_session = requests.Session()
_session.headers.update({
	"User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0 Safari/537.36",
	"Accept": "*/*",
	"Accept-Language": "en-US,en;q=0.9",
})

# --- Simple REST throttling ---
MIN_INTERVAL_SEC = float(os.getenv("SHOPIFY_REST_MIN_INTERVAL_SEC", "0.5"))
_last_call_ts: float = 0.0


def _throttle_before_call() -> None:
	global _last_call_ts
	now = time.time()
	elapsed = now - _last_call_ts
	if elapsed < MIN_INTERVAL_SEC:
		time.sleep(MIN_INTERVAL_SEC - elapsed)
	_last_call_ts = time.time()


def _handle_rate_limits(resp: requests.Response) -> None:
	try:
		limit = resp.headers.get("X-Shopify-Shop-Api-Call-Limit") or ""
		used, cap = [int(x) for x in limit.split("/")] if "/" in limit else (0, 40)
		if cap and used >= max(0, cap - 5):
			time.sleep(1.0)
	except Exception:
		pass


def read_env(key: str, default: Optional[str] = None) -> str:
	value = os.getenv(key, default)
	if value is None:
		raise RuntimeError(f"Missing required env var: {key}")
	return value


def load_env_from_optional_file() -> None:
	for path in (".env", "config.env"):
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


def wc_request(site_url: str, key: str, secret: str, path: str, params: Dict[str, Any]) -> Any:
	url = f"{site_url}/wp-json/{WC_API_VERSION}/{path.lstrip('/')}"
	resp = _session.get(url, params=params, auth=(key, secret), timeout=60)
	resp.raise_for_status()
	return resp.json()


def wc_list_orders(site_url: str, key: str, secret: str, page: int, per_page: int = 100, since_iso: Optional[str] = None) -> List[Dict[str, Any]]:
	params: Dict[str, Any] = {"page": page, "per_page": per_page, "status": "any"}
	if since_iso:
		# Woo supports RFC3339 "after" to filter by date_modified
		params["after"] = since_iso
	res = wc_request(site_url, key, secret, "orders", params)
	if isinstance(res, dict):
		return res.get("data", [])
	return res


def wc_get_orders_all(site_url: str, key: str, secret: str, max_total: Optional[int], since_iso: Optional[str]) -> List[Dict[str, Any]]:
	orders: List[Dict[str, Any]] = []
	page = 1
	while True:
		batch = wc_list_orders(site_url, key, secret, page=page, since_iso=since_iso)
		if not batch:
			break
		orders.extend(batch)
		if max_total and len(orders) >= max_total:
			return orders[:max_total]
		if len(batch) < 100:
			break
		page += 1
		time.sleep(0.05)
	return orders


def shopify_list_products_variants(store_domain: str, token: str, pages: int = 8) -> Dict[str, int]:
	"""Return map sku->variant_id by scanning products."""
	sku_map: Dict[str, int] = {}
	headers = {"X-Shopify-Access-Token": token}
	since_id = None
	for _ in range(pages):
		params: Dict[str, Any] = {"limit": 250, "fields": "id,variants"}
		if since_id:
			params["since_id"] = since_id
		_throttle_before_call()
		resp = _session.get(f"https://{store_domain}/admin/api/{SHOPIFY_API_VERSION}/products.json", headers=headers, params=params, timeout=60)
		if resp.status_code == 429:
			delay = float(resp.headers.get("Retry-After", "2"))
			time.sleep(max(1.0, delay))
			continue
		if resp.status_code >= 400:
			break
		arr = resp.json().get("products", [])
		if not arr:
			break
		for p in arr:
			for v in (p.get("variants") or []):
				sku = (v.get("sku") or "").strip()
				vid = v.get("id")
				if sku and vid:
					sku_map.setdefault(sku, int(vid))
			since_id = p.get("id")
			_handle_rate_limits(resp)
		time.sleep(0.05)
	return sku_map


def shopify_find_customer_by_email(store_domain: str, token: str, email: str) -> Optional[int]:
	if not email:
		return None
	url = f"https://{store_domain}/admin/api/{SHOPIFY_API_VERSION}/customers/search.json"
	headers = {"X-Shopify-Access-Token": token}
	for attempt in range(6):
		_throttle_before_call()
		resp = _session.get(url, headers=headers, params={"query": f"email:{email}"}, timeout=60)
		if resp.status_code == 429:
			delay = float(resp.headers.get("Retry-After", "2"))
			time.sleep(max(1.0, delay))
			continue
		if resp.status_code >= 500:
			time.sleep(1.0 * (attempt + 1))
			continue
		if resp.status_code >= 400:
			return None
		_handle_rate_limits(resp)
		break
	if resp.status_code >= 400:
		return None
	for c in resp.json().get("customers", []) or []:
		if (c.get("email") or "").lower() == email.lower():
			return int(c.get("id"))
	return None


def shopify_create_order(store_domain: str, token: str, payload: Dict[str, Any]) -> Dict[str, Any]:
	url = f"https://{store_domain}/admin/api/{SHOPIFY_API_VERSION}/orders.json"
	headers = {"X-Shopify-Access-Token": token, "Content-Type": "application/json"}
	for attempt in range(6):
		_throttle_before_call()
		resp = _session.post(url, headers=headers, data=json.dumps({"order": payload}), timeout=60)
		if resp.status_code == 429:
			delay = float(resp.headers.get("Retry-After", "2"))
			time.sleep(max(1.0, delay))
			continue
		if resp.status_code >= 500:
			time.sleep(1.0 * (attempt + 1))
			continue
		resp.raise_for_status()
		_handle_rate_limits(resp)
		break
	return resp.json().get("order", {})


def shopify_create_order_metafield(store_domain: str, token: str, order_id: int, key: str, value: str, mtype: str = "single_line_text_field", namespace: str = "woo") -> None:
	url = f"https://{store_domain}/admin/api/{SHOPIFY_API_VERSION}/metafields.json"
	headers = {"X-Shopify-Access-Token": token, "Content-Type": "application/json"}
	payload = {"metafield": {"owner_resource": "order", "owner_id": order_id, "namespace": namespace, "key": key, "type": mtype, "value": value}}
	for attempt in range(6):
		_throttle_before_call()
		resp = _session.post(url, headers=headers, data=json.dumps(payload), timeout=30)
		if resp.status_code == 429:
			delay = float(resp.headers.get("Retry-After", "2"))
			time.sleep(max(1.0, delay))
			continue
		if resp.status_code >= 500:
			time.sleep(1.0 * (attempt + 1))
			continue
		_handle_rate_limits(resp)
		break


def build_shopify_order_payload(wc_order: Dict[str, Any], sku_to_variant: Dict[str, int], customer_id: Optional[int], mark_paid: bool, close: bool) -> Dict[str, Any]:
	status = (wc_order.get("status") or "").lower()
	financial_status = "paid" if mark_paid or status in ("completed", "processing") else "pending"
	created_at = wc_order.get("date_created_gmt") or wc_order.get("date_created")
	billing = wc_order.get("billing") or {}
	shipping = wc_order.get("shipping") or {}
	shipping_total = wc_order.get("shipping_total") or "0.00"
	currency = wc_order.get("currency") or "USD"
	line_items: List[Dict[str, Any]] = []
	for li in (wc_order.get("line_items") or []):
		sku = (li.get("sku") or "").strip() or (li.get("meta_data") or [{}])[0].get("value") or ""
		qty = int(li.get("quantity") or 1)
		price = str(li.get("price") or li.get("total") or "0.00")
		vid = sku_to_variant.get(sku)
		if vid:
			line_items.append({"variant_id": vid, "quantity": qty})
		else:
			# Fallback custom line when SKU not found in Shopify
			line_items.append({"title": li.get("name") or sku or "Item", "price": price, "quantity": qty})

	shipping_lines = []
	if shipping_total and float(shipping_total or 0) > 0:
		shipping_lines.append({"title": wc_order.get("shipping_lines", [{}])[0].get("method_title") or "Shipping", "price": str(shipping_total)})

	payload: Dict[str, Any] = {
		"email": billing.get("email") or wc_order.get("billing", {}).get("email") or wc_order.get("customer_id") and None,
		"line_items": line_items,
		"currency": currency,
		"financial_status": financial_status,
		"processed_at": created_at,
		"tags": "imported-from-woocommerce",
	}
	if customer_id:
		payload["customer"] = {"id": customer_id}
	if shipping_lines:
		payload["shipping_lines"] = shipping_lines
	def to_addr(src: Dict[str, Any]) -> Dict[str, Any]:
		return {
			"first_name": src.get("first_name") or "",
			"last_name": src.get("last_name") or "",
			"address1": src.get("address_1") or "",
			"address2": src.get("address_2") or "",
			"city": src.get("city") or "",
			"province": src.get("state") or "",
			"country": src.get("country") or "",
			"zip": src.get("postcode") or "",
			"phone": src.get("phone") or "",
		}
	if any((billing.get(k) for k in ("address_1", "city", "country", "postcode"))):
		payload["billing_address"] = to_addr(billing)
	if any((shipping.get(k) for k in ("address_1", "city", "country", "postcode"))):
		payload["shipping_address"] = to_addr(shipping)
	if close:
		payload["closed_at"] = created_at
	return payload


def load_state(path: str) -> Dict[str, Any]:
	if not path or not os.path.isfile(path):
		return {}
	try:
		with open(path, "r", encoding="utf-8") as f:
			return json.load(f)
	except Exception:
		return {}


def save_state(path: str, state: Dict[str, Any]) -> None:
	if not path:
		return
	try:
		with open(path, "w", encoding="utf-8") as f:
			json.dump(state, f, ensure_ascii=False, indent=2)
	except Exception:
		pass


def main() -> None:
	parser = argparse.ArgumentParser(description="Migrate WooCommerce orders to Shopify with delta support.")
	parser.add_argument("--since", help="Only migrate orders modified at/after this ISO8601 time (e.g., 2025-10-28T00:00:00Z)")
	parser.add_argument("--limit", type=int, default=0, help="Limit number of orders (0 = no limit)")
	parser.add_argument("--state-file", default="state_orders.json", help="Path to JSON state file for orders")
	parser.add_argument("--mark-paid", action="store_true", help="Mark imported orders as paid when possible")
	parser.add_argument("--close", action="store_true", help="Close imported orders using the original created date")
	args = parser.parse_args()

	load_env_from_optional_file()

	wc_site_url = read_env("WC_SITE_URL", "https://bonic.co.il").rstrip("/")
	wc_key = read_env("WC_CONSUMER_KEY", "")
	wc_secret = read_env("WC_CONSUMER_SECRET", "")

	shop_domain = read_env("SHOPIFY_STORE_DOMAIN", "bonic-il.myshopify.com")
	shop_token = read_env("SHOPIFY_ADMIN_API_ACCESS_TOKEN", "")

	if not wc_key or not wc_secret:
		raise RuntimeError("WooCommerce credentials missing. Set WC_CONSUMER_KEY and WC_CONSUMER_SECRET.")
	if not shop_token:
		raise RuntimeError("Shopify Admin API token missing. Set SHOPIFY_ADMIN_API_ACCESS_TOKEN.")

	state = load_state(args.state_file)
	state_since = state.get("orders_last_modified")
	imported_ids: Set[int] = set(state.get("orders_imported_ids", []))
	use_since = args.since or os.getenv("ORDERS_SINCE") or state_since

	print(f"Building SKU map from Shopify products ...")
	sku_to_variant = shopify_list_products_variants(shop_domain, shop_token)
	print(f"SKUs mapped: {len(sku_to_variant)}")

	print(f"Fetching Woo orders (since={use_since or 'ALL'}) ...")
	wc_orders = wc_get_orders_all(wc_site_url, wc_key, wc_secret, max_total=(args.limit or None), since_iso=use_since)
	print(f"Fetched {len(wc_orders)} orders")

	migrated = 0
	max_modified = use_since or ""
	for o in wc_orders:
		try:
			wid = int(o.get("id"))
			if wid in imported_ids:
				continue
			email = (o.get("billing") or {}).get("email") or ""
			customer_id = shopify_find_customer_by_email(shop_domain, shop_token, email)
			payload = build_shopify_order_payload(o, sku_to_variant, customer_id, mark_paid=args.mark_paid, close=args.close)
			created = shopify_create_order(shop_domain, shop_token, payload)
			shop_order_id = int(created.get("id"))
			# Save Woo order id as metafield for traceability
			shopify_create_order_metafield(shop_domain, shop_token, shop_order_id, "wc_order_id", str(wid))
			migrated += 1
			imported_ids.add(wid)
			dm = (o.get("date_modified_gmt") or o.get("date_modified") or o.get("date_created_gmt") or o.get("date_created") or "")
			if dm and dm > max_modified:
				max_modified = dm
		except Exception as e:
			print(f"WARN: order migration failed for {o.get('id')}: {e}")
			time.sleep(0.1)

	print(f"Done. Migrated {migrated} orders.")
	state["orders_last_modified"] = max_modified or use_since or state_since
	state["orders_imported_ids"] = sorted(list(imported_ids))
	save_state(args.state_file, state)
	print(f"State updated: orders_last_modified={state.get('orders_last_modified')} | ids={len(imported_ids)}")


if __name__ == "__main__":
	try:
		main()
	except Exception as exc:
		print(f"Fatal error: {exc}")
		sys.exit(1)


