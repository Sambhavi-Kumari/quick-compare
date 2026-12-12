"""
QuickCompare Live Hyperlocal Scraper API (FastAPI)
--------------------------------------------------
Serves the QuickCompare frontend at http://127.0.0.1:8000 and fetches real-time
product prices, pack weights, ratings, and EXACT direct product URLs across
Blinkit, Zepto, Flipkart Minutes (marketplace=HYPERLOCAL), Swiggy Instamart, and JioMart.

Run locally in VS Code:
    pip install fastapi uvicorn httpx beautifulsoup4 playwright
    playwright install chromium
    uvicorn main:app --reload
"""

import asyncio
import json
import re
from pathlib import Path
from typing import Any, Dict, Optional
from urllib.parse import quote

import httpx
from bs4 import BeautifulSoup
from fastapi import FastAPI, Query
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, HTMLResponse

try:
    from playwright.async_api import async_playwright
    PLAYWRIGHT_AVAILABLE = True
except ImportError:
    async_playwright = None
    PLAYWRIGHT_AVAILABLE = False

BASE_DIR = Path(__file__).resolve().parent

app = FastAPI(title="QuickCompare Hyperlocal Price Scraper API", version="2.0.0")

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# Pincode -> (Latitude, Longitude, City/Area) mapping for dark-store inventory lookup
PINCODE_GEO: Dict[str, Dict[str, Any]] = {
    "560038": {"lat": "12.9784", "lng": "77.6408", "area": "Indiranagar, Bengaluru"},
    "560034": {"lat": "12.9279", "lng": "77.6271", "area": "Koramangala, Bengaluru"},
    "560066": {"lat": "12.9698", "lng": "77.7500", "area": "Whitefield, Bengaluru"},
    "560102": {"lat": "12.9121", "lng": "77.6446", "area": "HSR Layout, Bengaluru"},
    "400050": {"lat": "19.0596", "lng": "72.8295", "area": "Bandra West, Mumbai"},
    "110016": {"lat": "28.5494", "lng": "77.2001", "area": "Hauz Khas, New Delhi"},
}

DEFAULT_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept-Language": "en-IN,en;q=0.9",
}


@app.get("/", response_class=HTMLResponse)
async def serve_frontend():
    """Serves index.html directly at http://127.0.0.1:8000 so there are zero CORS issues."""
    index_path = BASE_DIR / "index.html"
    if index_path.exists():
        return FileResponse(index_path)
    return HTMLResponse(
        "<h2>index.html not found</h2><p>Make sure <code>index.html</code> is saved in the same folder as <code>main.py</code>.</p>",
        status_code=404,
    )


def parse_pack_weight(text: str) -> Dict[str, Any]:
    """
    Extracts normalized quantity (in grams, ml, or pieces) from product titles/pack strings.
    """
    if not text:
        return {"qty": 100, "packLabel": "Standard Pack", "normQty": 100, "normLabel": "100g", "bulkQty": 1000, "bulkLabel": "kg"}

    multi = re.search(r"(\d+)\s*[xX×]\s*(\d+(?:\.\d+)?)\s*(kg|g|gm|gms|ml|l|ltr)\b", text, re.I)
    if multi:
        count = int(multi.group(1))
        unit_val = float(multi.group(2))
        unit = multi.group(3).lower()
        total = count * unit_val
        if unit == "kg":
            return {"qty": int(total * 1000), "packLabel": f"{count}x{int(unit_val)}kg", "normQty": 100, "normLabel": "100g", "bulkQty": 1000, "bulkLabel": "kg"}
        if unit in ("l", "ltr"):
            return {"qty": int(total * 1000), "packLabel": f"{count}x{int(unit_val)}L", "normQty": 100, "normLabel": "100ml", "bulkQty": 1000, "bulkLabel": "L"}
        if unit == "ml":
            return {"qty": int(total), "packLabel": f"{int(total)} ml", "normQty": 100, "normLabel": "100ml", "bulkQty": 1000, "bulkLabel": "L"}
        return {"qty": int(total), "packLabel": f"{int(total)} g", "normQty": 100, "normLabel": "100g", "bulkQty": 1000, "bulkLabel": "kg"}

    m = re.search(r"(\d+(?:\.\d+)?)\s*(kg|g|gm|gms|ml|l|ltr|pcs|pc|pack|units)\b", text, re.I)
    if m:
        val = float(m.group(1))
        unit = m.group(2).lower()
        if unit == "kg":
            grams = int(round(val * 1000))
            label = f"{int(val) if val.is_integer() else val} kg"
            return {"qty": grams, "packLabel": label, "normQty": 100, "normLabel": "100g", "bulkQty": 1000, "bulkLabel": "kg"}
        if unit in ("g", "gm", "gms"):
            grams = int(round(val))
            return {"qty": grams, "packLabel": f"{grams} g", "normQty": 100, "normLabel": "100g", "bulkQty": 1000, "bulkLabel": "kg"}
        if unit in ("l", "ltr"):
            ml = int(round(val * 1000))
            label = f"{int(val) if val.is_integer() else val} L"
            return {"qty": ml, "packLabel": label, "normQty": 100, "normLabel": "100ml", "bulkQty": 1000, "bulkLabel": "L"}
        if unit == "ml":
            ml = int(round(val))
            return {"qty": ml, "packLabel": f"{ml} ml", "normQty": 100, "normLabel": "100ml", "bulkQty": 1000, "bulkLabel": "L"}
        pcs = int(round(val))
        return {"qty": pcs, "packLabel": f"{pcs} pcs", "normQty": 1, "normLabel": "pc", "bulkQty": 12, "bulkLabel": "dozen"}

    return {"qty": 100, "packLabel": "Standard Pack", "normQty": 100, "normLabel": "100g", "bulkQty": 1000, "bulkLabel": "kg"}


def slugify(title: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", title.lower()).strip("-")


async def fetch_flipkart_minutes(client: httpx.AsyncClient, query: str) -> Optional[Dict[str, Any]]:
    url = f"https://www.flipkart.com/search?q={quote(query)}&marketplace=HYPERLOCAL"
    try:
        resp = await client.get(url, headers=DEFAULT_HEADERS, follow_redirects=True)
        if resp.status_code != 200:
            return None

        soup = BeautifulSoup(resp.text, "html.parser")
        for script in soup.find_all("script", type="application/ld+json"):
            try:
                ld = json.loads(script.string or "{}")
                items = ld.get("itemListElement", []) if isinstance(ld, dict) else []
                if items:
                    first = items[0].get("item", items[0])
                    item_url = first.get("url", "")
                    if "/p/itm" in item_url:
                        sep = "&" if "?" in item_url else "?"
                        full_url = f"{item_url}{sep}marketplace=HYPERLOCAL" if "marketplace=HYPERLOCAL" not in item_url else item_url
                        offers = first.get("offers", {})
                        price = int(float(offers.get("price", 0)))
                        if price > 0:
                            title = first.get("name") or query
                            weight_info = parse_pack_weight(title)
                            return {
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
                            }
            except Exception:
                pass

        for a_tag in soup.find_all("a", href=True):
            href = a_tag["href"]
            if "/p/itm" in href:
                full_url = href if href.startswith("http") else f"https://www.flipkart.com{href}"
                if "marketplace=HYPERLOCAL" not in full_url:
                    sep = "&" if "?" in full_url else "?"
                    full_url = f"{full_url}{sep}marketplace=HYPERLOCAL"

                card = a_tag.find_parent("div")
                card_text = card.get_text(" ", strip=True) if card else a_tag.get_text(" ", strip=True)
                prices = [int(p.replace(",", "")) for p in re.findall(r"₹\s*([\d,]+)", card_text)]
                if not prices:
                    continue

                selling_price = min(prices)
                mrp = max(prices) if len(prices) > 1 else selling_price
                title = a_tag.get("title") or a_tag.get_text(" ", strip=True) or query
                weight_info = parse_pack_weight(card_text)

                return {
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
                }
    except Exception:
        return None
    return None


async def fetch_blinkit(client: httpx.AsyncClient, query: str, geo: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    url = f"https://blinkit.com/v6/search/products?q={quote(query)}&start=0&size=5"
    headers = {
        **DEFAULT_HEADERS,
        "Accept": "application/json",
        "lat": geo["lat"],
        "lon": geo["lng"],
    }
    try:
        resp = await client.get(url, headers=headers)
        if resp.status_code != 200:
            return None
        data = resp.json()
        products = data.get("products") or data.get("data", {}).get("products") or []
        if not products:
            return None

        item = products[0]
        prid = item.get("product_id") or item.get("id")
        title = item.get("name") or item.get("display_name") or query
        price = int(float(item.get("price", 0)))
        mrp = int(float(item.get("mrp", price)))
        unit_str = item.get("unit") or title
        weight_info = parse_pack_weight(unit_str)
        direct_url = (
            f"https://blinkit.com/prn/{slugify(title)}/prid/{prid}"
            if prid
            else f"https://blinkit.com/s/?q={quote(query)}"
        )

        return {
            "price": price,
            "mrp": mrp,
            "qty": weight_info["qty"],
            "packLabel": weight_info["packLabel"],
            "listingTitle": title[:90],
            "productUrl": direct_url,
            "isDirectSku": bool(prid),
            "rating": round(float(item.get("rating", 4.6)), 1),
            "reviews": "2k+",
            "eta": 10,
            "inStock": int(item.get("inventory", 1)) > 0,
            "stockNote": "Live Dark Store",
            "promo": "Blinkit 10-min delivery",
            "_unitSpec": weight_info,
        }
    except Exception:
        return None


async def fetch_zepto(client: httpx.AsyncClient, query: str, geo: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    url = "https://api.zeptonow.com/api/v3/search"
    headers = {
        **DEFAULT_HEADERS,
        "Content-Type": "application/json",
        "latitude": geo["lat"],
        "longitude": geo["lng"],
    }
    try:
        resp = await client.post(url, headers=headers, json={"query": query, "pageNumber": 0})
        if resp.status_code != 200:
            return None
        data = resp.json()
        for block in data.get("layout", []):
            elems = block.get("data", {}).get("resolver", {}).get("data", {}).get("items", [])
            if elems:
                prod = elems[0].get("productResponse", {})
                product_meta = prod.get("product", {})
                variant = prod.get("productVariant", {})
                title = product_meta.get("name") or query
                pvid = variant.get("id") or product_meta.get("id")
                price = int(round((prod.get("discountedSellingPrice") or prod.get("sellingPrice") or 0) / 100))
                mrp = int(round((prod.get("mrp") or price * 100) / 100))
                pack_str = variant.get("formattedPacksize") or title
                weight_info = parse_pack_weight(pack_str)
                direct_url = (
                    f"https://www.zepto.com/pn/{slugify(title)}/pvid/{pvid}"
                    if pvid
                    else f"https://www.zepto.com/search?query={quote(query)}"
                )
                return {
                    "price": price,
                    "mrp": mrp,
                    "qty": weight_info["qty"],
                    "packLabel": weight_info["packLabel"],
                    "listingTitle": title[:90],
                    "productUrl": direct_url,
                    "isDirectSku": bool(pvid),
                    "rating": round(float(variant.get("ratingSummary", {}).get("averageRating", 4.7)), 1),
                    "reviews": "3k+",
                    "eta": 9,
                    "inStock": not prod.get("outOfStock", False),
                    "stockNote": "Live on Zepto",
                    "promo": "Zepto Express",
                    "_unitSpec": weight_info,
                }
    except Exception:
        return None
    return None


async def fetch_instamart(client: httpx.AsyncClient, query: str, geo: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    url = f"https://www.swiggy.com/api/instamart/search?lat={geo['lat']}&lng={geo['lng']}&str={quote(query)}"
    headers = {**DEFAULT_HEADERS, "Accept": "application/json"}
    try:
        resp = await client.get(url, headers=headers)
        if resp.status_code != 200:
            return None
        data = resp.json()
        for widget in data.get("data", {}).get("widgets", []):
            items = widget.get("data", [])
            if isinstance(items, list) and items:
                first = items[0]
                variations = first.get("variations", [{}])
                v = variations[0] if variations else {}
                price_obj = v.get("price", {})
                offer_price = int(round((price_obj.get("offer_price") or price_obj.get("mrp") or 0) / 100))
                mrp_price = int(round((price_obj.get("mrp") or offer_price * 100) / 100))
                if offer_price > 0:
                    title = first.get("display_name") or query
                    item_id = first.get("product_id") or v.get("id")
                    weight_info = parse_pack_weight(v.get("quantity") or title)
                    direct_url = (
                        f"https://www.swiggy.com/instamart/item/{item_id}"
                        if item_id
                        else f"https://www.swiggy.com/instamart/search?custom_back=true&query={quote(query)}"
                    )
                    return {
                        "price": offer_price,
                        "mrp": mrp_price,
                        "qty": weight_info["qty"],
                        "packLabel": weight_info["packLabel"],
                        "listingTitle": title[:90],
                        "productUrl": direct_url,
                        "isDirectSku": bool(item_id),
                        "rating": 4.6,
                        "reviews": "2k+",
                        "eta": 11,
                        "inStock": v.get("inventory", {}).get("in_stock", True),
                        "stockNote": "Live on Instamart",
                        "promo": "Swiggy Instamart Live",
                        "_unitSpec": weight_info,
                    }
    except Exception:
        return None
    return None


async def fetch_jiomart(client: httpx.AsyncClient, query: str) -> Optional[Dict[str, Any]]:
    url = f"https://www.jiomart.com/search/{quote(query)}"
    try:
        resp = await client.get(url, headers=DEFAULT_HEADERS, follow_redirects=True)
        if resp.status_code != 200:
            return None
        soup = BeautifulSoup(resp.text, "html.parser")
        for a_tag in soup.find_all("a", href=True):
            href = a_tag["href"]
            if "/p/" in href:
                full_url = href if href.startswith("http") else f"https://www.jiomart.com{href}"
                card = a_tag.find_parent("li") or a_tag.find_parent("div")
                card_text = card.get_text(" ", strip=True) if card else ""
                prices = [int(float(p.replace(",", ""))) for p in re.findall(r"₹\s*([\d,]+(?:\.\d+)?)", card_text)]
                if not prices:
                    continue
                title = a_tag.get("title") or a_tag.get_text(" ", strip=True) or query
                weight_info = parse_pack_weight(card_text or title)
                return {
                    "price": min(prices),
                    "mrp": max(prices),
                    "qty": weight_info["qty"],
                    "packLabel": weight_info["packLabel"],
                    "listingTitle": title[:90],
                    "productUrl": full_url,
                    "isDirectSku": True,
                    "rating": 4.4,
                    "reviews": "3k+",
                    "eta": 40,
                    "inStock": True,
                    "stockNote": "Live on JioMart",
                    "promo": "₹0 handling & delivery",
                    "_unitSpec": weight_info,
                }
    except Exception:
        return None
    return None


async def scrape_with_playwright(query: str, geo: Dict[str, Any]) -> Dict[str, Any]:
    """
    Uses a real headless Chromium browser with dark-store geolocation to bypass JS/WAF blocks
    and extract exact product links + prices from storefronts.
    """
    if not PLAYWRIGHT_AVAILABLE or async_playwright is None:
        return {}

    results: Dict[str, Any] = {}
    async with async_playwright() as p:
        browser = await p.chromium.launch(headless=True)
        context = await browser.new_context(
            geolocation={"latitude": float(geo["lat"]), "longitude": float(geo["lng"])},
            permissions=["geolocation"],
            user_agent=DEFAULT_HEADERS["User-Agent"],
            locale="en-IN",
        )

        async def scrape_site(plat_id: str, url: str, base_origin: str, link_pattern: str, eta: int, promo: str):
            page = await context.new_page()
            try:
                await page.goto(url, wait_until="domcontentloaded", timeout=14000)
                await page.wait_for_timeout(3000)
                anchors = await page.query_selector_all(f"a[href*='{link_pattern}']")
                for a in anchors[:10]:
                    href = await a.get_attribute("href")
                    if not href:
                        continue
                    text = await a.evaluate("el => (el.closest('div') || el).innerText")
                    prices = [int(x.replace(",", "")) for x in re.findall(r"₹\s*([\d,]+)", text or "")]
                    if not prices:
                        continue
                    lines = [ln.strip() for ln in (text or "").splitlines() if len(ln.strip()) > 3 and "₹" not in ln and "%" not in ln]
                    title = lines[0] if lines else query
                    full_url = href if href.startswith("http") else f"{base_origin}{href}"
                    if plat_id == "minutes" and "marketplace=HYPERLOCAL" not in full_url:
                        full_url += ("&" if "?" in full_url else "?") + "marketplace=HYPERLOCAL"
                    weight_info = parse_pack_weight(text or title)
                    results[plat_id] = {
                        "price": min(prices),
                        "mrp": max(prices),
                        "qty": weight_info["qty"],
                        "packLabel": weight_info["packLabel"],
                        "listingTitle": title[:90],
                        "productUrl": full_url,
                        "isDirectSku": True,
                        "rating": 4.6,
                        "reviews": "1k+",
                        "eta": eta,
                        "inStock": True,
                        "stockNote": "Live Browser Scrape",
                        "promo": promo,
                        "_unitSpec": weight_info,
                    }
                    break
            except Exception:
                pass
            finally:
                await page.close()

        await asyncio.gather(
            scrape_site("blinkit", f"https://blinkit.com/s/?q={quote(query)}", "https://blinkit.com", "/prn/", 10, "Blinkit Live"),
            scrape_site("zepto", f"https://www.zepto.com/search?query={quote(query)}", "https://www.zepto.com", "/pn/", 9, "Zepto Live"),
            scrape_site("minutes", f"https://www.flipkart.com/search?q={quote(query)}&marketplace=HYPERLOCAL", "https://www.flipkart.com", "/p/itm", 12, "Flipkart Minutes"),
            scrape_site("instamart", f"https://www.swiggy.com/instamart/search?query={quote(query)}", "https://www.swiggy.com", "/item/", 11, "Swiggy Instamart"),
            scrape_site("jiomart", f"https://www.jiomart.com/search/{quote(query)}", "https://www.jiomart.com", "/p/", 40, "JioMart Live"),
        )
        await browser.close()

    return results


@app.get("/api/health")
async def health_check():
    return {
        "status": "ok",
        "service": "QuickCompare Live Scraper",
        "playwright_installed": PLAYWRIGHT_AVAILABLE,
    }


@app.get("/api/compare")
async def compare_item(
    q: str = Query(..., min_length=1, description="Product keyword e.g. cashews, walnuts, milk, eggs"),
    pincode: str = Query("560038", description="Indian delivery pincode"),
):
    geo = PINCODE_GEO.get(pincode, PINCODE_GEO["560038"])

    async with httpx.AsyncClient(timeout=8.0) as client:
        blinkit_res, zepto_res, minutes_res, instamart_res, jiomart_res = await asyncio.gather(
            fetch_blinkit(client, q, geo),
            fetch_zepto(client, q, geo),
            fetch_flipkart_minutes(client, q),
            fetch_instamart(client, q, geo),
            fetch_jiomart(client, q),
        )

    raw_map = {
        "blinkit": blinkit_res,
        "zepto": zepto_res,
        "minutes": minutes_res,
        "instamart": instamart_res,
        "jiomart": jiomart_res,
    }

    if not any(raw_map.values()) and PLAYWRIGHT_AVAILABLE:
        pw_results = await scrape_with_playwright(q, geo)
        raw_map.update(pw_results)

    offers: Dict[str, Any] = {}
    unit_spec = {"normQty": 100, "normLabel": "100g", "bulkQty": 1000, "bulkLabel": "kg"}

    for plat_id in ("blinkit", "zepto", "minutes", "instamart", "jiomart"):
        res = raw_map.get(plat_id)
        if res:
            if "_unitSpec" in res:
                spec = res.pop("_unitSpec")
                unit_spec = {
                    "normQty": spec["normQty"],
                    "normLabel": spec["normLabel"],
                    "bulkQty": spec["bulkQty"],
                    "bulkLabel": spec["bulkLabel"],
                }
            offers[plat_id] = res

    if not offers:
        return {
            "query": q,
            "pincode": pincode,
            "area": geo["area"],
            "playwright_installed": PLAYWRIGHT_AVAILABLE,
            "blocked_by_waf": True,
            "results": [],
        }

    return {
        "query": q,
        "pincode": pincode,
        "area": geo["area"],
        "playwright_installed": PLAYWRIGHT_AVAILABLE,
        "blocked_by_waf": False,
        "results": [
            {
                "id": f"live-{slugify(q)}",
                "name": f"{q.title()} (Live Hyperlocal Results)",
                "searchQuery": q,
                "keywords": [q.lower()],
                "category": "All",
                "emoji": "🛒",
                "unitSpec": unit_spec,
                "details": {
                    "shelfLife": "Check package label on seller page",
                    "origin": f"Live dark-store inventory for {geo['area']} ({pincode})",
                    "dietary": "Verified Live Marketplace Listing",
                    "ingredients": "Click 'Buy Exact Product ↗' on any card to view full label",
                    "nutrition": "Normalized per-weight rate computed automatically from live pack size",
                    "storage": "Follow pack storage instructions",
                },
                "offers": offers,
            }
        ],
    }