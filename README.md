# QuickCompare — Real-Time Indian Quick-Commerce Price & Unit-Weight Finder

Compare live prices, normalized per-weight unit rates (`₹/100g`, `₹/kg`, `₹/100ml`, `₹/L`, `₹/egg`), handling/delivery fees, and direct SKU links across **Blinkit**, **Zepto**, **Flipkart Minutes**, **Swiggy Instamart**, and **JioMart** for any 6-digit Indian PIN code.

## Key Features

1. **Multi-Pack & Multi-Brand Comparison:** Inspect up to 4 matching pack sizes and brands per store (`200g`, `250g`, `500g`, `1kg`) with interactive pack-switcher chips and live unit-rate recalculation.
2. **Weight-Normalized Value Engine (`₹/100g` & `₹/kg`):** Automatically normalizes different pack weights across platforms so a `500g` value pack and a `200g` jar can be compared fairly on per-unit cost.
3. **2-App Split-Order Optimizer (Smart Basket):** Evaluates single-app checkout against all 10 two-app combinations—factoring in handling and delivery fees on both apps—to calculate net split-order savings.
4. **Any 6-Digit Indian PIN Code Resolver:** Enter any 6-digit Indian PIN code (`560038`, `400050`, `110016`, `500081`, etc.) to auto-detect locality/state via India Post and update hyperlocal dark-store pricing.
5. **One-Click WhatsApp Sharing & Direct SKU Links:** Share itemized 5-app comparisons or Smart Basket split recommendations directly to WhatsApp, and jump straight to exact product pages (`Buy Exact Product ↗`).

## Tech Stack

- **Backend:** Python, FastAPI, Uvicorn, HTTPX, BeautifulSoup4, Playwright (headless Chromium with geolocation)
- **Frontend:** HTML5, Tailwind CSS, Vanilla JavaScript (zero build step)

## Quick Start in VS Code

```powershell
# 1. Clone the repository
git clone https://github.com/Sambhavi-Kumari/quick-compare.git
cd quick-compare

# 2. Create & activate a virtual environment
py -m venv venv
Set-ExecutionPolicy -Scope Process -ExecutionPolicy RemoteSigned
venv\Scripts\activate

# 3. Install dependencies & headless browser
pip install fastapi uvicorn httpx beautifulsoup4 playwright
playwright install chromium

# 4. Start the FastAPI server
uvicorn main:app --reload
```

Open **`http://127.0.0.1:8000`** in your browser—the top bar will automatically connect to **Live Scraper Active**.