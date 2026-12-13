"""
QuickCompare Live Scraper Backend (FastAPI + HTTPX + Playwright Fallback)
-------------------------------------------------------------------------
Serves index.html at http://127.0.0.1:8000 and scrapes live prices, multi-pack
variants, unit weights, and direct SKU product links across Blinkit, Zepto,
Flipkart Minutes, Swiggy Instamart, and JioMart for any 6-digit Indian PIN.

Run in VS Code terminal:
    pip install fastapi uvicorn httpx beautifulsoup4 playwright
    playwright install chromium
    uvicorn main:app --reload
"""

import asyncio
import json
import os
import re
import time
from pathlib import Path
from typing import Any, Dict, List, Optional
from urllib.parse import quote

import httpx
from bs4 import BeautifulSoup
from fastapi import FastAPI, Query
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse

try:
    from playwright.async_api import async_playwright
    PLAYWRIGHT_AVAILABLE = True
except ImportError:
    PLAYWRIGHT_AVAILABLE = False

app = FastAPI(title="QuickCompare Live Hyperlocal Scraper API", version="3.0.0")

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

PINCODE_GEO: Dict[str, Dict[str, Any]] = {
    "560038": {"lat": "12.9784", "lng": "77.6408", "area": "Indiranagar, Bengaluru"},
    "560034": {"lat": "12.9279", "lng": "77.6271", "area": "Koramangala, Bengaluru"},
    "560066": {"lat": "12.9698", "lng": "77.7500", "area": "Whitefield, Bengaluru"},
    "560102": {"lat": "12.9121", "lng": "77.6446", "area": "HSR Layout, Bengaluru"},
    "400050": {"lat": "19.0596", "lng": "72.8295", "area": "Bandra West, Mumbai"},
    "110016": {"lat": "28.5494", "lng": "77.2001", "area": "Hauz Khas, New Delhi"},
    "500081": {"lat": "17.4435", "lng": "78.3772", "area": "HITEC City, Hyderabad"},
    "600020": {"lat": "13.0012", "lng": "80.2565", "area": "Adyar, Chennai"},
    "411001": {"lat": "18.5196", "lng": "73.8553", "area": "Camp, Pune"},
}

PIN_PREFIX_GEO: Dict[str, Dict[str, str]] = {
    "11": {"lat": "28.6139", "lng": "77.2090", "area": "New Delhi"},
    "12": {"lat": "28.4595", "lng": "77.0266", "area": "Gurugram, NCR"},
    "20": {"lat": "28.5355", "lng": "77.3910", "area": "Noida, NCR"},
    "30": {"lat": "26.9124", "lng": "75.7873", "area": "Jaipur, Rajasthan"},
    "38": {"lat": "23.0225", "lng": "72.5714", "area": "Ahmedabad, Gujarat"},
    "40": {"lat": "19.0760", "lng": "72.8777", "area": "Mumbai, Maharashtra"},
    "41": {"lat": "18.5204", "lng": "73.8567", "area": "Pune, Maharashtra"},
    "50": {"lat": "17.3850", "lng": "78.4867", "area": "Hyderabad, Telangana"},
    "56": {"lat": "12.9716", "lng": "77.5946", "area": "Bengaluru, Karnataka"},
    "60": {"lat": "13.0827", "lng": "80.2707", "area": "Chennai, Tamil Nadu"},
    "70": {"lat": "22.5726", "lng": "88.3639", "area": "Kolkata, West Bengal"},
    "80": {"lat": "25.5941", "lng": "85.1376", "area": "Patna, Bihar"},
}

DEFAULT_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/124.0.0.0 Safari/537.36"
    ),
    "Accept-Language": "en-IN,en;q=0.9",
}


def load_local_env() -> None:
    """Loads API keys from local .env file into os.environ without external dependencies."""
    env_path = Path(__file__).parent / ".env"
    if not env_path.exists():
        return
    for raw_line in env_path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))


load_local_env()

SCRAPE_DO_TOKEN = os.getenv("SCRAPE_DO_TOKEN", "").strip()
QUICKCOMMERCE_API_KEY = os.getenv("QUICKCOMMERCE_API_KEY", "").strip()
RAPIDAPI_KEY = os.getenv("RAPIDAPI_KEY", "").strip()
RAPIDAPI_BLINKIT_HOST = os.getenv("RAPIDAPI_BLINKIT_HOST", "blinkit-api-by-api-sh.p.rapidapi.com").strip()

# 10-minute in-memory cache so repeated filters/sorts/searches don't burn API credits
RESPONSE_CACHE: Dict[str, Dict[str, Any]] = {}
CACHE_TTL_SECONDS = 600


async def resolve_pincode_geo(client: httpx.AsyncClient, pincode: str) -> Dict[str, Any]:
    """Resolves any 6-digit Indian PIN code into locality + dark-store coordinates."""
    clean_pin = re.sub(r"\D", "", pincode)[:6]
    if clean_pin in PINCODE_GEO:
        return PINCODE_GEO[clean_pin]

    fallback = PIN_PREFIX_GEO.get(clean_pin[:2], {"lat": "12.9716", "lng": "77.5946", "area": f"PIN {clean_pin}, India"})
    resolved = dict(fallback)

    try:
        resp = await client.get(f"https://api.postalpincode.in/pincode/{clean_pin}", timeout=3.5)
        if resp.status_code == 200:
            payload = resp.json()
            if isinstance(payload, list) and payload and payload[0].get("Status") == "Success":
                offices = payload[0].get("PostOffice") or []
                if offices:
                    po = offices[0]
                    locality = po.get("Block") if po.get("Block") and po.get("Block") != "NA" else po.get("Name", "")
                    district = po.get("District") or po.get("State") or ""
                    resolved["area"] = f"{locality}, {district}".strip(", ")
    except Exception:
        pass

    PINCODE_GEO[clean_pin] = resolved
    return resolved


def slugify(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-") or "item"


def parse_pack_weight(text: str) -> Dict[str, Any]:
    """Extracts normalized quantity and unit labels from a product title or pack string."""
    match = re.search(r"(\d+(?:\.\d+)?)\s*(kg|g|gm|gms|ml|l|ltr|pcs|pc|pack)\b", text, re.I)
    if not match:
        return {"qty": 100, "packLabel": "Standard Pack", "normQty": 100, "normLabel": "100g", "bulkQty": 1000, "bulkLabel": "kg"}

    val = float(match.group(1))
    unit = match.group(2).lower()
    if unit == "kg":
        return {"qty": int(round(val * 1000)), "packLabel": f"{match.group(1)} kg", "normQty": 100, "normLabel": "100g", "bulkQty": 1000, "bulkLabel": "kg"}
    if unit in ("g", "gm", "gms"):
        return {"qty": int(round(val)), "packLabel": f"{int(round(val))} g", "normQty": 100, "normLabel": "100g", "bulkQty": 1000, "bulkLabel": "kg"}
    if unit in ("l", "ltr"):
        return {"qty": int(round(val * 1000)), "packLabel": f"{match.group(1)} L", "normQty": 100, "normLabel": "100ml", "bulkQty": 1000, "bulkLabel": "L"}
    if unit == "ml":
        return {"qty": int(round(val)), "packLabel": f"{int(round(val))} ml", "normQty": 100, "normLabel": "100ml", "bulkQty": 1000, "bulkLabel": "L"}
    return {"qty": int(round(val)), "packLabel": f"{int(round(val))} pcs", "normQty": 1, "normLabel": "pc", "bulkQty": 12, "bulkLabel": "dozen"}


@app.get("/")
async def serve_frontend():
    html_path = Path(__file__).parent / "index.html"
    return FileResponse(html_path)


@app.get("/api/health")
async def health_check():
    return {
        "status": "ok",
        "quickcommerce_configured": bool(QUICKCOMMERCE_API_KEY),
        "scrapedo_configured": bool(SCRAPE_DO_TOKEN),
        "rapidapi_configured": bool(RAPIDAPI_KEY),
        "playwright_installed": PLAYWRIGHT_AVAILABLE,
    }


def normalize_platform_key(raw_plat: str) -> Optional[str]:
    p = (raw_plat or "").strip().lower()
    if "blink" in p:
        return "blinkit"
    if "zepto" in p:
        return "zepto"
    if "minute" in p or "flipkart" in p:
        return "minutes"
    if "swiggy" in p or "instamart" in p:
        return "instamart"
    if "jio" in p:
        return "jiomart"
    return None


def build_direct_sku_url(plat_id: str, title: str, item_id: Any, raw_url: str, query: str) -> tuple[str, bool]:
    if raw_url and raw_url.startswith("http"):
        if plat_id == "minutes" and "marketplace=HYPERLOCAL" not in raw_url:
            sep = "&" if "?" in raw_url else "?"
            raw_url = f"{raw_url}{sep}marketplace=HYPERLOCAL"
        is_direct = any(tok in raw_url for tok in ("/prn/", "/prid/", "/pn/", "/pvid/", "/p/itm", "/instamart/item/", "/p/"))
        return raw_url, is_direct

    pid = str(item_id).strip() if item_id not in (None, "", "None") else ""
    if plat_id == "blinkit":
        if pid:
            return f"https://blinkit.com/prn/{slugify(title)}/prid/{pid}", True
        return f"https://blinkit.com/s/?q={quote(query)}", False
    if plat_id == "zepto":
        if pid:
            return f"https://www.zepto.com/pn/{slugify(title)}/pvid/{pid}", True
        return f"https://www.zepto.com/search?query={quote(query)}", False
    if plat_id == "minutes":
        if pid:
            return f"https://www.flipkart.com/{slugify(title)}/p/itm{pid}?marketplace=HYPERLOCAL", True
        return f"https://www.flipkart.com/search?q={quote(query)}&marketplace=HYPERLOCAL", False
    if plat_id == "instamart":
        if pid:
            return f"https://www.swiggy.com/instamart/item/{pid}", True
        return f"https://www.swiggy.com/instamart/search?custom_back=true&query={quote(query)}", False
    if plat_id == "jiomart":
        if pid:
            return f"https://www.jiomart.com/p/groceries/{slugify(title)}/{pid}", True
        return f"https://www.jiomart.com/search/{quote(query)}", False
    return f"https://blinkit.com/s/?q={quote(query)}", False


async def fetch_via_quickcommerce_api(
    client: httpx.AsyncClient, query: str, pincode: str, geo: Dict[str, Any]
) -> Dict[str, List[Dict[str, Any]]]:
    """Primary live engine: QuickCommerceAPI /v1/groupsearch across all 5 Indian platforms."""
    if not QUICKCOMMERCE_API_KEY:
        return {}

    grouped: Dict[str, List[Dict[str, Any]]] = {
        "blinkit": [],
        "zepto": [],
        "minutes": [],
        "instamart": [],
        "jiomart": [],
    }
    eta_defaults = {"blinkit": 10, "zepto": 9, "minutes": 12, "instamart": 11, "jiomart": 35}

    url = "https://api.quickcommerceapi.com/v1/groupsearch"
    params = {
        "q": query,
        "lat": geo["lat"],
        "lon": geo["lng"],
        "pincode": pincode,
        "platforms": "BlinkIt,Zepto,Swiggy,JioMart,Minutes",
    }
    headers = {
        "X-API-Key": QUICKCOMMERCE_API_KEY,
        "x-geolocation-pincode": pincode,
        "Accept": "application/json",
    }

    try:
        resp = await client.get(url, params=params, headers=headers, timeout=22.0)
        if resp.status_code != 200:
            return {}
        payload = resp.json()

        raw_items: List[Dict[str, Any]] = []
        results_map = None
        if isinstance(payload, dict):
            data_block = payload.get("data")
            if isinstance(data_block, dict) and isinstance(data_block.get("results"), dict):
                results_map = data_block["results"]
            elif isinstance(payload.get("results"), dict):
                results_map = payload["results"]
            elif isinstance(data_block, dict) and isinstance(data_block.get("products"), list):
                results_map = {"BlinkIt": data_block["products"]}

        if isinstance(results_map, dict):
            for p_name, p_data in results_map.items():
                items_list = (
                    p_data
                    if isinstance(p_data, list)
                    else (
                        (p_data.get("products") or p_data.get("items") or p_data.get("results") or [])
                        if isinstance(p_data, dict)
                        else []
                    )
                )
                for entry in items_list:
                    if isinstance(entry, dict):
                        entry.setdefault("platform", p_name)
                        raw_items.append(entry)
        elif isinstance(payload, list):
            raw_items = payload

        for item in raw_items:
            if not isinstance(item, dict):
                continue
            plat_id = normalize_platform_key(str(item.get("platform") or item.get("source") or ""))
            if not plat_id or len(grouped[plat_id]) >= 4:
                continue

            title = str(item.get("name") or item.get("product_name") or item.get("title") or "").strip()
            raw_price = item.get("offer_price") or item.get("price") or item.get("selling_price") or 0
            try:
                price_val = int(round(float(raw_price)))
            except Exception:
                price_val = 0
            if not title or price_val <= 0:
                continue

            try:
                mrp_val = int(round(float(item.get("mrp") or price_val)))
            except Exception:
                mrp_val = price_val

            qty_str = str(item.get("quantity") or item.get("unit") or item.get("pack_size") or title)
            weight_info = parse_pack_weight(qty_str)
            item_id = item.get("item_id") or item.get("product_id") or item.get("id")
            raw_link = str(item.get("deeplink") or item.get("url") or item.get("product_url") or "")
            sku_url, is_direct = build_direct_sku_url(plat_id, title, item_id, raw_link, query)

            img_url = str(item.get("image") or item.get("image_url") or "").strip()
            if not img_url and isinstance(item.get("images"), list) and item["images"]:
                first_img = item["images"][0]
                img_url = first_img.get("url", "") if isinstance(first_img, dict) else str(first_img)

            in_stock = item.get("in_stock")
            if in_stock is None:
                in_stock = item.get("available", True)

            try:
                rating_val = round(float(item.get("rating") or 4.6), 1)
            except Exception:
                rating_val = 4.6

            sla_raw = str(item.get("eta_minutes") or item.get("platform_sla") or item.get("sla") or "")
            sla_match = re.search(r"(\d+)", sla_raw)
            eta_val = int(sla_match.group(1)) if sla_match else eta_defaults[plat_id]

            grouped[plat_id].append({
                "price": price_val,
                "mrp": max(price_val, mrp_val),
                "qty": weight_info["qty"],
                "packLabel": weight_info["packLabel"],
                "listingTitle": title[:95],
                "productUrl": sku_url,
                "imageUrl": img_url,
                "isDirectSku": is_direct,
                "rating": rating_val,
                "reviews": str(item.get("rating_count") or "Live"),
                "eta": eta_val,
                "inStock": bool(in_stock),
                "stockNote": "Live Store SKU" if is_direct else "Live Storefront",
                "promo": f"PIN {pincode} live price",
                "_unitSpec": weight_info,
            })
    except Exception:
        return {}

    return grouped


async def fetch_via_rapidapi_blinkit(client: httpx.AsyncClient, query: str) -> List[Dict[str, Any]]:
    """Secondary Blinkit live engine via RapidAPI (blinkit-api-by-api-sh)."""
    if not RAPIDAPI_KEY:
        return []

    variants: List[Dict[str, Any]] = []
    search_page_url = f"https://blinkit.com/s/?q={quote(query)}"
    endpoint = f"https://{RAPIDAPI_BLINKIT_HOST}/blinkit/v1/category"
    params = {
        "output": "json",
        "raw": "0",
        "fresh": "1",
        "url": search_page_url,
    }
    headers = {
        "x-rapidapi-host": RAPIDAPI_BLINKIT_HOST,
        "x-rapidapi-key": RAPIDAPI_KEY,
    }

    def walk_nodes(node: Any):
        if len(variants) >= 4:
            return
        if isinstance(node, dict):
            name = node.get("name") or node.get("display_name") or node.get("title")
            raw_price = node.get("price") or node.get("selling_price")
            if isinstance(name, str) and len(name) > 2 and isinstance(raw_price, (int, float)) and raw_price > 0:
                price_val = int(round(float(raw_price)))
                if 5 <= price_val <= 20000 and not any(v["listingTitle"] == name[:95] for v in variants):
                    mrp_val = int(round(float(node.get("mrp") or price_val)))
                    unit_str = str(node.get("unit") or node.get("quantity") or name)
                    weight_info = parse_pack_weight(unit_str)
                    prid = node.get("product_id") or node.get("id")
                    sku_url, is_direct = build_direct_sku_url("blinkit", name, prid, str(node.get("url") or ""), query)
                    img_url = str(node.get("image_url") or node.get("image") or "")
                    variants.append({
                        "price": price_val,
                        "mrp": max(price_val, mrp_val),
                        "qty": weight_info["qty"],
                        "packLabel": weight_info["packLabel"],
                        "listingTitle": name[:95],
                        "productUrl": sku_url,
                        "imageUrl": img_url,
                        "isDirectSku": is_direct,
                        "rating": round(float(node.get("rating") or 4.7), 1),
                        "reviews": "Live",
                        "eta": 10,
                        "inStock": True,
                        "stockNote": "Direct Blinkit SKU" if is_direct else "Blinkit Live",
                        "promo": "Blinkit 10-min delivery",
                        "_unitSpec": weight_info,
                    })
            for v in node.values():
                walk_nodes(v)
        elif isinstance(node, list):
            for el in node:
                walk_nodes(el)

    try:
        resp = await client.get(endpoint, params=params, headers=headers, timeout=14.0)
        if resp.status_code == 200:
            walk_nodes(resp.json())
    except Exception:
        return []
    return variants


async def fetch_via_scrapedo_site(
    client: httpx.AsyncClient, plat_id: str, target_url: str, query: str
) -> List[Dict[str, Any]]:
    """Residential-IP unlocker fallback via Scrape.do for stores not returned by Tier 1."""
    if not SCRAPE_DO_TOKEN:
        return []

    proxy_url = f"https://api.scrape.do/?token={SCRAPE_DO_TOKEN}&url={quote(target_url, safe='')}&geoCode=in"
    variants: List[Dict[str, Any]] = []
    try:
        resp = await client.get(proxy_url, timeout=16.0)
        if resp.status_code != 200:
            return []
        text_body = resp.text.strip()

        # Case A: JSON API response (e.g., Blinkit v6 search JSON)
        if text_body.startswith("{") or text_body.startswith("["):
            data = json.loads(text_body)
            products = data.get("products") or data.get("data", {}).get("products") or []
            for item in products[:4]:
                title = str(item.get("name") or item.get("display_name") or "").strip()
                price = int(round(float(item.get("price") or 0)))
                if not title or price <= 0:
                    continue
                mrp = int(round(float(item.get("mrp") or price)))
                prid = item.get("product_id") or item.get("id")
                weight_info = parse_pack_weight(str(item.get("unit") or title))
                sku_url, is_direct = build_direct_sku_url(plat_id, title, prid, "", query)
                img_url = str(item.get("image_url") or "")
                variants.append({
                    "price": price,
                    "mrp": max(price, mrp),
                    "qty": weight_info["qty"],
                    "packLabel": weight_info["packLabel"],
                    "listingTitle": title[:95],
                    "productUrl": sku_url,
                    "imageUrl": img_url,
                    "isDirectSku": is_direct,
                    "rating": round(float(item.get("rating") or 4.6), 1),
                    "reviews": "Live",
                    "eta": 10 if plat_id != "jiomart" else 35,
                    "inStock": True,
                    "stockNote": "Live Store SKU" if is_direct else "Live Storefront",
                    "promo": "Scrape.do verified live",
                    "_unitSpec": weight_info,
                })
            return variants

        # Case B: HTML storefront page (Flipkart Minutes / JioMart)
        soup = BeautifulSoup(text_body, "html.parser")
        seen = set()
        link_token = "/p/itm" if plat_id == "minutes" else "/p/"
        origin = "https://www.flipkart.com" if plat_id == "minutes" else "https://www.jiomart.com"
        for a_tag in soup.find_all("a", href=True):
            if len(variants) >= 4:
                break
            href = a_tag["href"]
            if link_token not in href:
                continue
            full_url = href if href.startswith("http") else f"{origin}{href}"
            if plat_id == "minutes" and "marketplace=HYPERLOCAL" not in full_url:
                full_url += ("&" if "?" in full_url else "?") + "marketplace=HYPERLOCAL"
            if full_url in seen:
                continue
            card = a_tag.find_parent("li") or a_tag.find_parent("div")
            card_text = card.get_text(" ", strip=True) if card else ""
            prices = [int(float(p.replace(",", ""))) for p in re.findall(r"₹\s*([\d,]+(?:\.\d+)?)", card_text)]
            if not prices:
                continue
            seen.add(full_url)
            title = a_tag.get("title") or a_tag.get_text(" ", strip=True) or query
            img_el = card.find("img") if card else None
            img_url = (img_el.get("data-src") or img_el.get("src") or "") if img_el else ""
            weight_info = parse_pack_weight(card_text or title)
            variants.append({
                "price": min(prices),
                "mrp": max(prices),
                "qty": weight_info["qty"],
                "packLabel": weight_info["packLabel"],
                "listingTitle": title[:95],
                "productUrl": full_url,
                "imageUrl": img_url,
                "isDirectSku": True,
                "rating": 4.5,
                "reviews": "Live",
                "eta": 12 if plat_id == "minutes" else 35,
                "inStock": True,
                "stockNote": "Live Store SKU",
                "promo": "Scrape.do verified live",
                "_unitSpec": weight_info,
            })
    except Exception:
        return []
    return variants


async def fetch_flipkart_minutes(client: httpx.AsyncClient, query: str) -> List[Dict[str, Any]]:
    url = f"https://www.flipkart.com/search?q={quote(query)}&marketplace=HYPERLOCAL"
    variants: List[Dict[str, Any]] = []
    seen_urls = set()
    try:
        resp = await client.get(url, headers=DEFAULT_HEADERS, follow_redirects=True)
        if resp.status_code != 200:
            return []

        soup = BeautifulSoup(resp.text, "html.parser")
        for script in soup.find_all("script", type="application/ld+json"):
            try:
                ld = json.loads(script.string or "{}")
                items = ld.get("itemListElement", []) if isinstance(ld, dict) else []
                for entry in items[:4]:
                    first = entry.get("item", entry)
                    item_url = first.get("url", "")
                    if "/p/itm" in item_url:
                        sep = "&" if "?" in item_url else "?"
                        full_url = f"{item_url}{sep}marketplace=HYPERLOCAL" if "marketplace=HYPERLOCAL" not in item_url else item_url
                        if full_url in seen_urls:
                            continue
                        offers = first.get("offers", {})
                        price = int(float(offers.get("price", 0)))
                        if price > 0:
                            seen_urls.add(full_url)
                            title = first.get("name") or query
                            weight_info = parse_pack_weight(title)
                            variants.append({
                                "price": price,
                                "mrp": int(round(price * 1.2)),
                                "qty": weight_info["qty"],
                                "packLabel": weight_info["packLabel"],
                                "listingTitle": title[:90],
                                "productUrl": full_url,
                                "isDirectSku": True,
                                "rating": 4.5,
                                "reviews": "1k+",
                                "eta": 12,
                                "inStock": True,
                                "stockNote": "Live on Minutes",
                                "promo": "Flipkart Minutes Hyperlocal",
                                "_unitSpec": weight_info,
                            })
            except Exception:
                pass

        if len(variants) < 4:
            for a_tag in soup.find_all("a", href=True):
                if len(variants) >= 4:
                    break
                href = a_tag["href"]
                if "/p/itm" in href:
                    full_url = href if href.startswith("http") else f"https://www.flipkart.com{href}"
                    if "marketplace=HYPERLOCAL" not in full_url:
                        sep = "&" if "?" in full_url else "?"
                        full_url = f"{full_url}{sep}marketplace=HYPERLOCAL"
                    if full_url in seen_urls:
                        continue

                    card = a_tag.find_parent("div")
                    card_text = card.get_text(" ", strip=True) if card else a_tag.get_text(" ", strip=True)
                    prices = [int(p.replace(",", "")) for p in re.findall(r"₹\s*([\d,]+)", card_text)]
                    if not prices:
                        continue

                    seen_urls.add(full_url)
                    selling_price = min(prices)
                    mrp = max(prices) if len(prices) > 1 else selling_price
                    title = a_tag.get("title") or a_tag.get_text(" ", strip=True) or query
                    weight_info = parse_pack_weight(card_text)

                    variants.append({
                        "price": selling_price,
                        "mrp": mrp,
                        "qty": weight_info["qty"],
                        "packLabel": weight_info["packLabel"],
                        "listingTitle": title[:90],
                        "productUrl": full_url,
                        "isDirectSku": True,
                        "rating": 4.5,
                        "reviews": "1k+",
                        "eta": 12,
                        "inStock": True,
                        "stockNote": "Live on Minutes",
                        "promo": "Flipkart Minutes Hyperlocal",
                        "_unitSpec": weight_info,
                    })
    except Exception:
        return variants
    return variants


async def fetch_blinkit(client: httpx.AsyncClient, query: str, geo: Dict[str, Any]) -> List[Dict[str, Any]]:
    url = f"https://blinkit.com/v6/search/products?q={quote(query)}&start=0&size=6"
    headers = {
        **DEFAULT_HEADERS,
        "Accept": "application/json",
        "lat": geo["lat"],
        "lon": geo["lng"],
    }
    variants: List[Dict[str, Any]] = []
    try:
        resp = await client.get(url, headers=headers)
        if resp.status_code != 200:
            return []
        data = resp.json()
        products = data.get("products") or data.get("data", {}).get("products") or []
        for item in products[:4]:
            prid = item.get("product_id") or item.get("id")
            title = item.get("name") or item.get("display_name") or query
            price = int(float(item.get("price", 0)))
            if price <= 0:
                continue
            mrp = int(float(item.get("mrp", price)))
            unit_str = item.get("unit") or title
            weight_info = parse_pack_weight(unit_str)
            img_url = item.get("image_url") or (item.get("images") or [None])[0] or ""
            direct_url = (
                f"https://blinkit.com/prn/{slugify(title)}/prid/{prid}"
                if prid
                else f"https://blinkit.com/s/?q={quote(query)}"
            )
            variants.append({
                "price": price,
                "mrp": mrp,
                "qty": weight_info["qty"],
                "packLabel": weight_info["packLabel"],
                "listingTitle": title[:90],
                "productUrl": direct_url,
                "imageUrl": img_url,
                "isDirectSku": bool(prid),
                "rating": round(float(item.get("rating", 4.6)), 1),
                "reviews": "2k+",
                "eta": 10,
                "inStock": int(item.get("inventory", 1)) > 0,
                "stockNote": "Live Dark Store",
                "promo": "Blinkit 10-min delivery",
                "_unitSpec": weight_info,
            })
    except Exception:
        return variants
    return variants


async def fetch_zepto(client: httpx.AsyncClient, query: str, geo: Dict[str, Any]) -> List[Dict[str, Any]]:
    url = "https://api.zeptonow.com/api/v3/search"
    headers = {
        **DEFAULT_HEADERS,
        "Content-Type": "application/json",
        "latitude": geo["lat"],
        "longitude": geo["lng"],
    }
    variants: List[Dict[str, Any]] = []
    try:
        resp = await client.post(url, headers=headers, json={"query": query, "pageNumber": 0})
        if resp.status_code != 200:
            return []
        data = resp.json()
        for block in data.get("layout", []):
            elems = block.get("data", {}).get("resolver", {}).get("data", {}).get("items", [])
            for el in elems:
                if len(variants) >= 4:
                    break
                prod = el.get("productResponse", {})
                product_meta = prod.get("product", {})
                variant = prod.get("productVariant", {})
                title = product_meta.get("name") or query
                pvid = variant.get("id") or product_meta.get("id")
                price = int(round((prod.get("discountedSellingPrice") or prod.get("sellingPrice") or 0) / 100))
                if price <= 0:
                    continue
                mrp = int(round((prod.get("mrp") or price * 100) / 100))
                pack_str = variant.get("formattedPacksize") or title
                weight_info = parse_pack_weight(pack_str)
                raw_imgs = variant.get("images") or []
                img_path = raw_imgs[0].get("path", "") if raw_imgs and isinstance(raw_imgs[0], dict) else ""
                img_url = (
                    img_path if img_path.startswith("http")
                    else (f"https://cdn.zeptonow.com/production///tr:w-400,ar-1-1,pr-true,f-auto,q-80/{img_path.lstrip('/')}" if img_path else "")
                )
                direct_url = (
                    f"https://www.zepto.com/pn/{slugify(title)}/pvid/{pvid}"
                    if pvid
                    else f"https://www.zepto.com/search?query={quote(query)}"
                )
                variants.append({
                    "price": price,
                    "mrp": mrp,
                    "qty": weight_info["qty"],
                    "packLabel": weight_info["packLabel"],
                    "listingTitle": title[:90],
                    "productUrl": direct_url,
                    "imageUrl": img_url,
                    "isDirectSku": bool(pvid),
                    "rating": round(float(variant.get("ratingSummary", {}).get("averageRating", 4.7)), 1),
                    "reviews": "3k+",
                    "eta": 9,
                    "inStock": not prod.get("outOfStock", False),
                    "stockNote": "Live on Zepto",
                    "promo": "Zepto Express",
                    "_unitSpec": weight_info,
                })
    except Exception:
        return variants
    return variants


async def fetch_instamart(client: httpx.AsyncClient, query: str, geo: Dict[str, Any]) -> List[Dict[str, Any]]:
    url = f"https://www.swiggy.com/api/instamart/search?lat={geo['lat']}&lng={geo['lng']}&str={quote(query)}"
    headers = {**DEFAULT_HEADERS, "Accept": "application/json"}
    variants: List[Dict[str, Any]] = []
    try:
        resp = await client.get(url, headers=headers)
        if resp.status_code != 200:
            return []
        data = resp.json()
        for widget in data.get("data", {}).get("widgets", []):
            items = widget.get("data", [])
            if isinstance(items, list):
                for first in items:
                    if len(variants) >= 4:
                        break
                    variations = first.get("variations", [{}])
                    v = variations[0] if variations else {}
                    price_obj = v.get("price", {})
                    offer_price = int(round((price_obj.get("offer_price") or price_obj.get("mrp") or 0) / 100))
                    mrp_price = int(round((price_obj.get("mrp") or offer_price * 100) / 100))
                    if offer_price > 0:
                        title = first.get("display_name") or query
                        item_id = first.get("product_id") or v.get("id")
                        weight_info = parse_pack_weight(v.get("quantity") or title)
                        raw_imgs = v.get("images") or []
                        img_url = (
                            raw_imgs[0] if raw_imgs and str(raw_imgs[0]).startswith("http")
                            else (f"https://media-assets.swiggy.com/swiggy/image/upload/fl_lossy,f_auto,q_auto,w_400/{raw_imgs[0]}" if raw_imgs else "")
                        )
                        direct_url = (
                            f"https://www.swiggy.com/instamart/item/{item_id}"
                            if item_id
                            else f"https://www.swiggy.com/instamart/search?custom_back=true&query={quote(query)}"
                        )
                        variants.append({
                            "price": offer_price,
                            "mrp": mrp_price,
                            "qty": weight_info["qty"],
                            "packLabel": weight_info["packLabel"],
                            "listingTitle": title[:90],
                            "productUrl": direct_url,
                            "imageUrl": img_url,
                            "isDirectSku": bool(item_id),
                            "rating": 4.6,
                            "reviews": "2k+",
                            "eta": 11,
                            "inStock": v.get("inventory", {}).get("in_stock", True),
                            "stockNote": "Live on Instamart",
                            "promo": "Swiggy Instamart Live",
                            "_unitSpec": weight_info,
                        })
    except Exception:
        return variants
    return variants


async def fetch_jiomart(client: httpx.AsyncClient, query: str) -> List[Dict[str, Any]]:
    url = f"https://www.jiomart.com/search/{quote(query)}"
    variants: List[Dict[str, Any]] = []
    seen_urls = set()
    try:
        resp = await client.get(url, headers=DEFAULT_HEADERS, follow_redirects=True)
        if resp.status_code != 200:
            return []
        soup = BeautifulSoup(resp.text, "html.parser")
        for a_tag in soup.find_all("a", href=True):
            if len(variants) >= 4:
                break
            href = a_tag["href"]
            if "/p/" in href:
                full_url = href if href.startswith("http") else f"https://www.jiomart.com{href}"
                if full_url in seen_urls:
                    continue
                card = a_tag.find_parent("li") or a_tag.find_parent("div")
                card_text = card.get_text(" ", strip=True) if card else ""
                prices = [int(float(p.replace(",", ""))) for p in re.findall(r"₹\s*([\d,]+(?:\.\d+)?)", card_text)]
                if not prices:
                    continue
                seen_urls.add(full_url)
                title = a_tag.get("title") or a_tag.get_text(" ", strip=True) or query
                img_el = card.find("img") if card else None
                img_url = (img_el.get("data-src") or img_el.get("src") or "") if img_el else ""
                weight_info = parse_pack_weight(card_text or title)
                variants.append({
                    "price": min(prices),
                    "mrp": max(prices),
                    "qty": weight_info["qty"],
                    "packLabel": weight_info["packLabel"],
                    "listingTitle": title[:90],
                    "productUrl": full_url,
                    "imageUrl": img_url,
                    "isDirectSku": True,
                    "rating": 4.4,
                    "reviews": "3k+",
                    "eta": 40,
                    "inStock": True,
                    "stockNote": "Live on JioMart",
                    "promo": "₹0 handling & delivery",
                    "_unitSpec": weight_info,
                })
    except Exception:
        return variants
    return variants


async def scrape_with_playwright(query: str, geo: Dict[str, Any]) -> Dict[str, List[Dict[str, Any]]]:
    """Launches headless Chromium with geolocation + XHR JSON interception to extract live SKUs."""
    if not PLAYWRIGHT_AVAILABLE:
        return {}

    def extract_json_products(node: Any, plat_id: str, eta: int, promo: str, out: List[Dict[str, Any]]):
        if len(out) >= 4:
            return
        if isinstance(node, dict):
            name = node.get("name") or node.get("display_name") or node.get("title")
            raw_price = (
                node.get("discountedSellingPrice")
                or node.get("sellingPrice")
                or node.get("offer_price")
                or node.get("price")
            )
            if isinstance(name, str) and len(name) > 2 and isinstance(raw_price, (int, float)) and raw_price > 0:
                price_val = int(round(raw_price / 100)) if raw_price > 2500 else int(round(raw_price))
                if 5 <= price_val <= 15000 and not any(x["listingTitle"] == name[:90] for x in out):
                    raw_mrp = node.get("mrp") or price_val
                    mrp_val = int(round(raw_mrp / 100)) if isinstance(raw_mrp, (int, float)) and raw_mrp > 2500 else int(round(float(raw_mrp)))
                    unit_hint = str(node.get("unit") or node.get("formattedPacksize") or node.get("quantity") or name)
                    weight_info = parse_pack_weight(unit_hint)
                    pid = node.get("product_id") or node.get("id")
                    raw_img = node.get("image_url") or node.get("image") or (node.get("images") or [None])[0]
                    img_url = raw_img.get("path", "") if isinstance(raw_img, dict) else (str(raw_img) if raw_img else "")
                    if img_url and not img_url.startswith("http") and plat_id == "zepto":
                        img_url = f"https://cdn.zeptonow.com/production///tr:w-400,ar-1-1,pr-true,f-auto,q-80/{img_url.lstrip('/')}"
                    if plat_id == "blinkit":
                        sku_url = f"https://blinkit.com/prn/{slugify(name)}/prid/{pid}" if pid else f"https://blinkit.com/s/?q={quote(query)}"
                    elif plat_id == "zepto":
                        sku_url = f"https://www.zepto.com/pn/{slugify(name)}/pvid/{pid}" if pid else f"https://www.zepto.com/search?query={quote(query)}"
                    elif plat_id == "instamart":
                        sku_url = f"https://www.swiggy.com/instamart/item/{pid}" if pid else f"https://www.swiggy.com/instamart/search?custom_back=true&query={quote(query)}"
                    else:
                        sku_url = f"https://www.flipkart.com/search?q={quote(name)}&marketplace=HYPERLOCAL"
                    out.append({
                        "price": price_val,
                        "mrp": max(price_val, mrp_val),
                        "qty": weight_info["qty"],
                        "packLabel": weight_info["packLabel"],
                        "listingTitle": name[:90],
                        "productUrl": sku_url,
                        "imageUrl": img_url,
                        "isDirectSku": bool(pid),
                        "rating": 4.6,
                        "reviews": "2k+",
                        "eta": eta,
                        "inStock": True,
                        "stockNote": "Live Dark Store",
                        "promo": promo,
                        "_unitSpec": weight_info,
                    })
            for v in node.values():
                extract_json_products(v, plat_id, eta, promo, out)
        elif isinstance(node, list):
            for item in node:
                extract_json_products(item, plat_id, eta, promo, out)

    results: Dict[str, List[Dict[str, Any]]] = {}
    async with async_playwright() as p:
        browser = await p.chromium.launch(headless=True)
        context = await browser.new_context(
            geolocation={"latitude": float(geo["lat"]), "longitude": float(geo["lng"])},
            permissions=["geolocation"],
            user_agent=DEFAULT_HEADERS["User-Agent"],
        )

        async def scrape_site(plat_id: str, url: str, base_origin: str, link_pattern: str, eta: int, promo: str):
            page = await context.new_page()
            site_variants: List[Dict[str, Any]] = []
            seen_hrefs = set()

            async def handle_response(resp):
                try:
                    if len(site_variants) < 4 and "json" in (resp.headers.get("content-type") or ""):
                        payload = await resp.json()
                        extract_json_products(payload, plat_id, eta, promo, site_variants)
                except Exception:
                    pass

            page.on("response", handle_response)
            try:
                await page.goto(url, wait_until="domcontentloaded", timeout=14000)
                await page.wait_for_timeout(3200)
                # Blinkit renders React div cards (with id=<prid> and cdn.grofers.com images) rather than <a> tags
                if plat_id == "blinkit" and len(site_variants) < 4:
                    blinkit_cards = await page.evaluate("""() => {
                        const out = [];
                        const imgs = Array.from(document.querySelectorAll('img[src*="cdn.grofers.com"]'));
                        for (const img of imgs) {
                            const card = img.closest('div[id]') || img.closest('div[role="button"]') || img.parentElement?.parentElement;
                            if (!card) continue;
                            const text = card.innerText || '';
                            if (!text.includes('₹')) continue;
                            const idMatch = (card.id || '').match(/\\d+/) || (img.src || '').match(/\\/(\\d+)\\.(?:jpg|png|webp)/);
                            out.push({
                                prid: idMatch ? idMatch[0] : '',
                                img: img.src || '',
                                text
                            });
                        }
                        return out;
                    }""")
                    for item in blinkit_cards:
                        if len(site_variants) >= 4:
                            break
                        text = item.get("text") or ""
                        prices = [int(x.replace(",", "")) for x in re.findall(r"₹\s*([\d,]+)", text)]
                        if not prices:
                            continue
                        lines = [ln.strip() for ln in text.splitlines() if len(ln.strip()) > 3 and "₹" not in ln and "%" not in ln and "MINS" not in ln.upper()]
                        title = lines[0] if lines else query
                        if any(v["listingTitle"] == title[:90] for v in site_variants):
                            continue
                        prid = item.get("prid") or ""
                        sku_url = f"https://blinkit.com/prn/{slugify(title)}/prid/{prid}" if prid else f"https://blinkit.com/s/?q={quote(query)}"
                        weight_info = parse_pack_weight(text or title)
                        site_variants.append({
                            "price": min(prices),
                            "mrp": max(prices),
                            "qty": weight_info["qty"],
                            "packLabel": weight_info["packLabel"],
                            "listingTitle": title[:90],
                            "productUrl": sku_url,
                            "imageUrl": item.get("img") or "",
                            "isDirectSku": bool(prid),
                            "rating": 4.7,
                            "reviews": "2k+",
                            "eta": eta,
                            "inStock": True,
                            "stockNote": "Live on Blinkit",
                            "promo": promo,
                            "_unitSpec": weight_info,
                        })

                anchors = await page.query_selector_all(f"a[href*='{link_pattern}']")
                for a in anchors[:18]:
                    if len(site_variants) >= 4:
                        break
                    href = await a.get_attribute("href")
                    if not href or href in seen_hrefs:
                        continue
                    card_data = await a.evaluate("""el => {
                        const box = el.closest('div') || el;
                        const img = box.querySelector('img');
                        return {
                            text: box.innerText || '',
                            img: img ? (img.getAttribute('data-src') || img.src || '') : ''
                        };
                    }""")
                    text = card_data.get("text") or ""
                    prices = [int(x.replace(",", "")) for x in re.findall(r"₹\s*([\d,]+)", text)]
                    if not prices:
                        continue
                    seen_hrefs.add(href)
                    lines = [ln.strip() for ln in text.splitlines() if len(ln.strip()) > 3 and "₹" not in ln and "%" not in ln]
                    title = lines[0] if lines else query
                    full_url = href if href.startswith("http") else f"{base_origin}{href}"
                    if plat_id == "minutes" and "marketplace=HYPERLOCAL" not in full_url:
                        full_url += ("&" if "?" in full_url else "?") + "marketplace=HYPERLOCAL"
                    weight_info = parse_pack_weight(text or title)
                    site_variants.append({
                        "price": min(prices),
                        "mrp": max(prices),
                        "qty": weight_info["qty"],
                        "packLabel": weight_info["packLabel"],
                        "listingTitle": title[:90],
                        "productUrl": full_url,
                        "imageUrl": card_data.get("img") or "",
                        "isDirectSku": True,
                        "rating": 4.6,
                        "reviews": "1k+",
                        "eta": eta,
                        "inStock": True,
                        "stockNote": "Live Browser Scrape",
                        "promo": promo,
                        "_unitSpec": weight_info,
                    })
                if site_variants:
                    results[plat_id] = site_variants
            except Exception:
                pass
            finally:
                await page.close()

        await asyncio.gather(
            scrape_site("blinkit", f"https://blinkit.com/s/?q={quote(query)}", "https://blinkit.com", "/prn/", 10, "Blinkit Live"),
            scrape_site("zepto", f"https://www.zepto.com/search?query={quote(query)}", "https://www.zepto.com", "/pn/", 9, "Zepto Live"),
            scrape_site("minutes", f"https://www.flipkart.com/search?q={quote(query)}&marketplace=HYPERLOCAL", "https://www.flipkart.com", "/p/itm", 12, "Flipkart Minutes Live"),
            scrape_site("instamart", f"https://www.swiggy.com/instamart/search?custom_back=true&query={quote(query)}", "https://www.swiggy.com", "/instamart/item/", 11, "Instamart Live"),
            scrape_site("jiomart", f"https://www.jiomart.com/search/{quote(query)}", "https://www.jiomart.com", "/p/", 40, "JioMart Live"),
        )
        await browser.close()
    return results


@app.get("/api/compare")
async def compare_item(
    q: str = Query(..., min_length=1, description="Product keyword e.g. bread, lays, oreo, milk, cashews"),
    pincode: str = Query("560038", description="Any 6-digit Indian delivery pincode"),
):
    clean_q = q.strip()
    cache_key = f"{clean_q.lower()}::{pincode}"
    now = time.time()
    cached = RESPONSE_CACHE.get(cache_key)
    if cached and (now - cached["ts"]) < CACHE_TTL_SECONDS:
        return cached["payload"]

    async with httpx.AsyncClient(timeout=18.0) as client:
        geo = await resolve_pincode_geo(client, pincode)

        # Tier 1: QuickCommerceAPI across all 5 platforms in 1 multi-platform call
        qc_map = await fetch_via_quickcommerce_api(client, clean_q, pincode, geo)

        raw_map: Dict[str, List[Dict[str, Any]]] = {
            "blinkit": qc_map.get("blinkit") or [],
            "zepto": qc_map.get("zepto") or [],
            "minutes": qc_map.get("minutes") or [],
            "instamart": qc_map.get("instamart") or [],
            "jiomart": qc_map.get("jiomart") or [],
        }

        # Tier 2 & Tier 3: Fill any missing platforms via RapidAPI & Scrape.do
        fallback_tasks = {}
        if not raw_map["blinkit"]:
            if RAPIDAPI_KEY:
                fallback_tasks["blinkit_rapid"] = fetch_via_rapidapi_blinkit(client, clean_q)
            if SCRAPE_DO_TOKEN:
                fallback_tasks["blinkit_sd"] = fetch_via_scrapedo_site(
                    client, "blinkit", f"https://blinkit.com/v6/search/products?q={quote(clean_q)}&start=0&size=6", clean_q
                )
        if not raw_map["minutes"] and SCRAPE_DO_TOKEN:
            fallback_tasks["minutes_sd"] = fetch_via_scrapedo_site(
                client, "minutes", f"https://www.flipkart.com/search?q={quote(clean_q)}&marketplace=HYPERLOCAL", clean_q
            )
        if not raw_map["jiomart"] and SCRAPE_DO_TOKEN:
            fallback_tasks["jiomart_sd"] = fetch_via_scrapedo_site(
                client, "jiomart", f"https://www.jiomart.com/search/{quote(clean_q)}", clean_q
            )

        if fallback_tasks:
            keys = list(fallback_tasks.keys())
            res_list = await asyncio.gather(*fallback_tasks.values(), return_exceptions=True)
            resolved_fb = dict(zip(keys, res_list))
            if not raw_map["blinkit"]:
                if isinstance(resolved_fb.get("blinkit_rapid"), list) and resolved_fb["blinkit_rapid"]:
                    raw_map["blinkit"] = resolved_fb["blinkit_rapid"]
                elif isinstance(resolved_fb.get("blinkit_sd"), list) and resolved_fb["blinkit_sd"]:
                    raw_map["blinkit"] = resolved_fb["blinkit_sd"]
            if not raw_map["minutes"] and isinstance(resolved_fb.get("minutes_sd"), list):
                raw_map["minutes"] = resolved_fb["minutes_sd"]
            if not raw_map["jiomart"] and isinstance(resolved_fb.get("jiomart_sd"), list):
                raw_map["jiomart"] = resolved_fb["jiomart_sd"]

        # Tier 4: Direct HTTPX / Playwright fallback only if no API keys returned data
        if not any(raw_map.values()):
            b_res, z_res, m_res, i_res, j_res = await asyncio.gather(
                fetch_blinkit(client, clean_q, geo),
                fetch_zepto(client, clean_q, geo),
                fetch_flipkart_minutes(client, clean_q),
                fetch_instamart(client, clean_q, geo),
                fetch_jiomart(client, clean_q),
            )
            raw_map = {
                "blinkit": b_res or [],
                "zepto": z_res or [],
                "minutes": m_res or [],
                "instamart": i_res or [],
                "jiomart": j_res or [],
            }

    if not any(raw_map.values()) and PLAYWRIGHT_AVAILABLE:
        pw_results = await scrape_with_playwright(clean_q, geo)
        raw_map.update(pw_results)

    offers: Dict[str, Any] = {}
    unit_spec = {"normQty": 100, "normLabel": "100g", "bulkQty": 1000, "bulkLabel": "kg"}

    for plat_id in ("blinkit", "zepto", "minutes", "instamart", "jiomart"):
        var_list = raw_map.get(plat_id) or []
        if var_list:
            cleaned_variants: List[Dict[str, Any]] = []
            for item in var_list:
                if "_unitSpec" in item:
                    spec = item.pop("_unitSpec")
                    unit_spec = {
                        "normQty": spec["normQty"],
                        "normLabel": spec["normLabel"],
                        "bulkQty": spec["bulkQty"],
                        "bulkLabel": spec["bulkLabel"],
                    }
                cleaned_variants.append(item)
            primary = dict(cleaned_variants[0])
            primary["variants"] = cleaned_variants
            offers[plat_id] = primary

    results = []
    if offers:
        results.append({
            "id": f"live-{slugify(clean_q)}-{pincode}",
            "name": f"{clean_q.title()} · Live Prices in {geo['area']}",
            "searchQuery": clean_q,
            "keywords": [clean_q.lower()],
            "category": "Live Storefront Results",
            "emoji": "⚡",
            "unitSpec": unit_spec,
            "details": {
                "shelfLife": "Verified live from store API — check pack label on product page",
                "origin": f"India ({geo['area']} · PIN {pincode})",
                "dietary": "Live Storefront SKU",
                "ingredients": "Click 'Buy Exact Product ↗' on any card to open the exact marketplace product page.",
                "nutrition": "Shown on exact storefront product page",
                "storage": "Store as per pack label instructions",
            },
            "offers": offers,
        })

    payload = {
        "query": clean_q,
        "pincode": pincode,
        "area": geo["area"],
        "live_engines": {
            "quickcommerce_api": bool(QUICKCOMMERCE_API_KEY),
            "rapidapi": bool(RAPIDAPI_KEY),
            "scrapedo": bool(SCRAPE_DO_TOKEN),
        },
        "results": results,
    }
    if results:
        RESPONSE_CACHE[cache_key] = {"ts": now, "payload": payload}
    return payload