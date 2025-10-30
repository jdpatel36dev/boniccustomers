#!/usr/bin/env python3
import argparse
import json
import os
import re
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

# Throttling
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


def is_valid_email(email: str) -> bool:
	if not email:
		return False
	return bool(re.match(r"^[^@\s]+@[^@\s]+\.[^@\s]+$", email))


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


def shopify_create_customer(store_domain: str, token: str, payload: Dict[str, Any]) -> Dict[str, Any]:
	url = f"https://{store_domain}/admin/api/{SHOPIFY_API_VERSION}/customers.json"
	headers = {"X-Shopify-Access-Token": token, "Content-Type": "application/json"}
	for attempt in range(6):
		_throttle_before_call()
		resp = _session.post(url, headers=headers, data=json.dumps({"customer": payload}), timeout=60)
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
	return resp.json().get("customer", {})


def build_shopify_customer_payload_from_order(order: Dict[str, Any]) -> Optional[Dict[str, Any]]:
	billing = order.get("billing") or {}
	email = (billing.get("email") or "").strip()
	if not is_valid_email(email):
		return None
	first_name = billing.get("first_name") or ""
	last_name = billing.get("last_name") or ""
	phone = billing.get("phone") or ""
	shipping = order.get("shipping") or {}
	def to_addr(src: Dict[str, Any]) -> Dict[str, Any]:
		return {
			"first_name": src.get("first_name") or first_name,
			"last_name": src.get("last_name") or last_name,
			"address1": src.get("address_1") or "",
			"address2": src.get("address_2") or "",
			"city": src.get("city") or "",
			"province": src.get("state") or "",
			"country": src.get("country") or "",
			"zip": src.get("postcode") or "",
			"phone": src.get("phone") or phone,
		}
	addresses: List[Dict[str, Any]] = []
	if any((billing.get(k) for k in ("address_1", "city", "country", "postcode"))):
		addresses.append(to_addr(billing))
	if any((shipping.get(k) for k in ("address_1", "city", "country", "postcode"))):
		addresses.append(to_addr(shipping))
	return {
		"email": email,
		"first_name": first_name,
		"last_name": last_name,
		"phone": phone,
		"addresses": addresses,
		"tags": "imported-from-woocommerce, created-from-orders",
	}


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
	parser = argparse.ArgumentParser(description="Create Shopify customers from WooCommerce orders' billing emails (guest checkouts), with delta state.")
	parser.add_argument("--since", help="Only scan orders modified at/after this ISO8601 time (e.g., 2025-10-28T00:00:00Z)")
	parser.add_argument("--limit", type=int, default=0, help="Limit number of orders scanned (0 = no limit)")
	parser.add_argument("--state-file", default="state_customers_from_orders.json", help="State file path (tracks emails_imported and orders_last_modified)")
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
	processed_emails: Set[str] = set(state.get("emails_imported", []))
	use_since = args.since or os.getenv("ORDERS_SINCE") or state_since

	print(f"Scanning Woo orders for unique emails (since={use_since or 'ALL'}) ...")
	orders = wc_get_orders_all(wc_site_url, wc_key, wc_secret, max_total=(args.limit or None), since_iso=use_since)
	print(f"Fetched {len(orders)} orders")

	created = 0
	updated = 0
	max_modified = use_since or ""
	for o in orders:
		try:
			payload = build_shopify_customer_payload_from_order(o)
			if not payload:
				continue
			email = payload.get("email")
			if not email or email.lower() in processed_emails:
				continue
			cid = shopify_find_customer_by_email(shop_domain, shop_token, email)
			if cid:
				# Update minimal details if found (addresses may be enriched)
				_throttle_before_call()
				resp = _session.put(
					f"https://{shop_domain}/admin/api/{SHOPIFY_API_VERSION}/customers/{cid}.json",
					headers={"X-Shopify-Access-Token": shop_token, "Content-Type": "application/json"},
					data=json.dumps({"customer": {"id": cid, **{k: payload[k] for k in ("first_name","last_name","phone","addresses","tags")}}}),
					timeout=60,
				)
				if resp.status_code == 429:
					delay = float(resp.headers.get("Retry-After", "2"))
					time.sleep(max(1.0, delay))
					continue
				resp.raise_for_status()
				updated += 1
			else:
				shopify_create_customer(shop_domain, shop_token, payload)
				created += 1
			processed_emails.add(email.lower())
			dm = (o.get("date_modified_gmt") or o.get("date_modified") or o.get("date_created_gmt") or o.get("date_created") or "")
			if dm and dm > max_modified:
				max_modified = dm
		except Exception as e:
			print(f"WARN: failed creating/updating customer from order {o.get('id')}: {e}")
			time.sleep(0.1)

	print(f"Done. Created {created}, updated {updated} customers from orders.")
	state["orders_last_modified"] = max_modified or use_since or state_since
	state["emails_imported"] = sorted(list(processed_emails))
	save_state(args.state_file, state)
	print(f"State updated: orders_last_modified={state.get('orders_last_modified')} | total_emails={len(processed_emails)}")


if __name__ == "__main__":
	try:
		main()
	except Exception as exc:
		print(f"Fatal error: {exc}")
		sys.exit(1)


