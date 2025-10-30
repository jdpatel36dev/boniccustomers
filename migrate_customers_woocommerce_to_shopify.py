#!/usr/bin/env python3
import argparse
import json
import os
import sys
import time
from typing import Any, Dict, List, Optional, Tuple

import requests

WC_API_VERSION = "wc/v3"
SHOPIFY_API_VERSION = "2025-07"

_session = requests.Session()
_session.headers.update({
	"User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0 Safari/537.36",
	"Accept": "*/*",
	"Accept-Language": "en-US,en;q=0.9",
})

# --- Simple REST throttling (leaky bucket ~40 capacity, ~2 rps refill) ---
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
	# If header shows near limit, pause a bit
	try:
		limit = resp.headers.get("X-Shopify-Shop-Api-Call-Limit") or ""
		# e.g., "10/40"
		used, cap = [int(x) for x in limit.split("/")] if "/" in limit else (0, 40)
		if cap and used >= max(0, cap - 5):
			# close to bucket cap → brief cool down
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


def wc_list_customers(site_url: str, key: str, secret: str, page: int, per_page: int = 100) -> List[Dict[str, Any]]:
	params = {"page": page, "per_page": per_page}
	res = wc_request(site_url, key, secret, "customers", params)
	if isinstance(res, dict):
		return res.get("data", [])
	return res


def wc_get_customers_all(site_url: str, key: str, secret: str, max_total: Optional[int] = None, since_iso: Optional[str] = None) -> List[Dict[str, Any]]:
	all_rows: List[Dict[str, Any]] = []
	page = 1
	while True:
		batch = wc_list_customers(site_url, key, secret, page=page)
		if not batch:
			break
		for c in batch:
			if since_iso:
				# Use date_modified or date_created if modified is missing
				dm = (c.get("date_modified_gmt") or c.get("date_modified") or c.get("date_created_gmt") or c.get("date_created") or "")
				if dm and dm < since_iso:
					continue
			all_rows.append(c)
			if max_total and len(all_rows) >= max_total:
				return all_rows[:max_total]
		if len(batch) < 100:
			break
		page += 1
		time.sleep(0.05)
	return all_rows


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


def shopify_update_customer(store_domain: str, token: str, cid: int, payload: Dict[str, Any]) -> Dict[str, Any]:
	url = f"https://{store_domain}/admin/api/{SHOPIFY_API_VERSION}/customers/{cid}.json"
	headers = {"X-Shopify-Access-Token": token, "Content-Type": "application/json"}
	for attempt in range(6):
		_throttle_before_call()
		resp = _session.put(url, headers=headers, data=json.dumps({"customer": {"id": cid, **payload}}), timeout=60)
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


def shopify_create_customer_metafield(store_domain: str, token: str, customer_id: int, key: str, value: str, mtype: str = "single_line_text_field", namespace: str = "woo") -> None:
	url = f"https://{store_domain}/admin/api/{SHOPIFY_API_VERSION}/metafields.json"
	headers = {"X-Shopify-Access-Token": token, "Content-Type": "application/json"}
	payload = {"metafield": {"owner_resource": "customer", "owner_id": customer_id, "namespace": namespace, "key": key, "type": mtype, "value": value}}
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
	# ignore failures
	return None


def build_shopify_customer_payload(wc_customer: Dict[str, Any]) -> Dict[str, Any]:
	first_name = wc_customer.get("first_name") or ""
	last_name = wc_customer.get("last_name") or ""
	email = wc_customer.get("email") or ""
	phone = wc_customer.get("billing", {}).get("phone") or wc_customer.get("shipping", {}).get("phone") or ""
	addresses: List[Dict[str, Any]] = []
	b = wc_customer.get("billing") or {}
	s = wc_customer.get("shipping") or {}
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
	if any((b.get(k) for k in ("address_1", "city", "country", "postcode"))):
		addresses.append(to_addr(b))
	if any((s.get(k) for k in ("address_1", "city", "country", "postcode"))):
		addresses.append(to_addr(s))
	return {
		"email": email,
		"first_name": first_name,
		"last_name": last_name,
		"phone": phone,
		"addresses": addresses,
		"tags": "imported-from-woocommerce",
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
	parser = argparse.ArgumentParser(description="Migrate WooCommerce customers to Shopify with optional delta sync.")
	parser.add_argument("--since", help="Only migrate WooCommerce customers modified at/after this ISO8601 time (e.g., 2025-10-28T00:00:00Z)")
	parser.add_argument("--limit", type=int, default=0, help="Limit number of customers to migrate (0 = no limit)")
	parser.add_argument("--state-file", default="state_customers.json", help="Path to JSON state file for last migrated timestamp")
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
	state_since = state.get("customers_last_modified")
	use_since = args.since or os.getenv("CUSTOMERS_SINCE") or state_since

	print(f"Fetching Woo customers (since={use_since or 'ALL'}) ...")
	wc_customers = wc_get_customers_all(wc_site_url, wc_key, wc_secret, max_total=(args.limit or None), since_iso=use_since)
	print(f"Fetched {len(wc_customers)} customers")

	migrated = 0
	max_modified = use_since or ""
	for c in wc_customers:
		try:
			email = c.get("email") or ""
			payload = build_shopify_customer_payload(c)
			shop_id = shopify_find_customer_by_email(shop_domain, shop_token, email)
			if shop_id:
				shopify_update_customer(shop_domain, shop_token, shop_id, payload)
				cid = shop_id
			else:
				created = shopify_create_customer(shop_domain, shop_token, payload)
				cid = int(created.get("id"))
			# Save Woo id as metafield for traceability
			wc_id = str(c.get("id"))
			if wc_id:
				shopify_create_customer_metafield(shop_domain, shop_token, cid, "wc_customer_id", wc_id)
			migrated += 1
			# track max date_modified
			dm = (c.get("date_modified_gmt") or c.get("date_modified") or c.get("date_created_gmt") or c.get("date_created") or "")
			if dm and dm > max_modified:
				max_modified = dm
		except Exception as e:
			print(f"WARN: customer migration failed for {c.get('id')}: {e}")
			time.sleep(0.1)

	print(f"Done. Migrated/updated {migrated} customers.")
	if max_modified and max_modified != use_since:
		state["customers_last_modified"] = max_modified
		save_state(args.state_file, state)
		print(f"State updated: customers_last_modified={max_modified}")


if __name__ == "__main__":
	try:
		main()
	except Exception as exc:
		print(f"Fatal error: {exc}")
		sys.exit(1)


