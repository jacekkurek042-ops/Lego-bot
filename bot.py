import os
import re
import json
import sqlite3
import asyncio
import aiohttp
import discord
from discord.ext import commands, tasks
from bs4 import BeautifulSoup
from dotenv import load_dotenv

load_dotenv()

TOKEN = os.getenv("DISCORD_TOKEN", "").strip()
CHANNEL_ID = int(os.getenv("CHANNEL_ID", "0").strip() or "0")
CHECK_INTERVAL_MINUTES = 3
DISCOUNT_THRESHOLD = 0.50  # 50% ceny bazowej

BLACKLIST_WORDS = [
    "puste pudełko", "samo pudełko", "pudełko bez", "bez klocków",
    "instrukcja", "sama instrukcja", "figurka", "figurki",
    "lepin", "zamiennik", "kompatybilne", "podróbka", "uszkodzone pudełko",
    "brak klocków", "na wagę", "luzem", "same klocki", "części", "elementy"
]

POSITIVE_WORDS = [
    "nowe", "nowy", "plomby", "zaplombowane", "w pudełku",
    "kompletny", "komplet", "misb", "nisb", "zestaw", "pudełko"
]

intents = discord.Intents.default()
intents.message_content = True
bot = commands.Bot(command_prefix="!", intents=intents)


# --- BAZA DANYCH (widziane linki + cache wycen wszystkich zestawów) ---
def init_db():
    conn = sqlite3.connect("lego_bot.db")
    c = conn.cursor()
    c.execute("CREATE TABLE IF NOT EXISTS seen_offers (url TEXT PRIMARY KEY)")
    c.execute("""
        CREATE TABLE IF NOT EXISTS price_cache (
            set_num TEXT PRIMARY KEY,
            market_price REAL,
            source_name TEXT,
            updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
    """)
    conn.commit()
    conn.close()


def is_seen(url: str) -> bool:
    conn = sqlite3.connect("lego_bot.db")
    c = conn.cursor()
    c.execute("SELECT 1 FROM seen_offers WHERE url = ?", (url,))
    exists = c.fetchone() is not None
    conn.close()
    return exists


def mark_seen(url: str):
    conn = sqlite3.connect("lego_bot.db")
    c = conn.cursor()
    c.execute("INSERT OR IGNORE INTO seen_offers (url) VALUES (?)", (url,))
    conn.commit()
    conn.close()


def get_cached_price(set_num: str) -> tuple[float, str] | None:
    conn = sqlite3.connect("lego_bot.db")
    c = conn.cursor()
    c.execute("SELECT market_price, source_name FROM price_cache WHERE set_num = ?", (set_num,))
    row = c.fetchone()
    conn.close()
    if row:
        return float(row[0]), str(row[1])
    return None


def save_cached_price(set_num: str, price: float, source: str):
    conn = sqlite3.connect("lego_bot.db")
    c = conn.cursor()
    c.execute(
        "INSERT OR REPLACE INTO price_cache (set_num, market_price, source_name) VALUES (?, ?, ?)",
        (set_num, price, source)
    )
    conn.commit()
    conn.close()


# --- RĘCZNE NADPISANIA CEN (opcjonalne) ---
def load_custom_prices() -> dict:
    if not os.path.exists("ceny.json"):
        return {}
    with open("ceny.json", "r", encoding="utf-8") as f:
        return json.load(f)


def save_custom_prices(prices: dict):
    with open("ceny.json", "w", encoding="utf-8") as f:
        json.dump(prices, f, indent=2, ensure_ascii=False)


# --- AUTOMATYCZNA WYCENA DOWOLNEGO ZESTAWU LEGO ---
async def lookup_market_price(session: aiohttp.ClientSession, set_num: str) -> tuple[float | None, str]:
    # 1. Sprawdź ręczne nadpisania z ceny.json
    custom = load_custom_prices()
    if set_num in custom:
        return float(custom[set_num]), "Baza własna"

    # 2. Sprawdź lokalny cache SQLite
    cached = get_cached_price(set_num)
    if cached:
        return cached[0], cached[1]

    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                      "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
        "Accept-Language": "pl-PL,pl;q=0.9"
    }

    # 3. Automatyczne sprawdzenie ceny rynkowej w polskiej porównywarce LEGO (Promoklocki / Ceneo)
    search_urls = [
        (f"https://promoklocki.pl/szukaj?q={set_num}", "Promoklocki"),
        (f"https://www.ceneo.pl/;szukaj-lego+{set_num}", "Ceneo")
    ]

    for search_url, src_name in search_urls:
        try:
            async with session.get(search_url, headers=headers, timeout=15) as resp:
                if resp.status != 200:
                    continue
                html = await resp.text()
                soup = BeautifulSoup(html, "html.parser")
                text = soup.get_text(" ", strip=True)

                # Szukamy cen w formacie np. 129,99 zł lub 1 299,00 zł
                raw_prices = re.findall(r"(\d{1,2}\s?\d{3}[,.]\d{2}|\d{2,4}[,.]\d{2})\s*zł", text)
                valid_prices = []
                for rp in raw_prices:
                    val = float(rp.replace(" ", "").replace(",", "."))
                    if 25.0 <= val <= 10000.0:
                        valid_prices.append(val)

                if valid_prices:
                    # Bierzemy medianę z pierwszych trafień, żeby odrzucić pojedyncze akcesoria/pudełka
                    sample = sorted(valid_prices[:7])
                    market_price = sample[len(sample) // 2]
                    save_cached_price(set_num, market_price, src_name)
                    return market_price, src_name
        except Exception as e:
            print(f"[WYCENA] Błąd dla {set_num} ({src_name}): {e}")
        await asyncio.sleep(1)

    return None, "Brak danych"


# --- ANALIZA OFERTY ---
def extract_price(price_text: str) -> float | None:
    cleaned = re.sub(r"[^\d,.]", "", price_text).replace(",", ".")
    try:
        return float(cleaned)
    except ValueError:
        return None


def extract_set_number(text: str) -> str | None:
    matches = re.findall(r"\b\d{4,5}\b", text)
    for m in matches:
        num = int(m)
        # Odfiltrowujemy lata 2000-2030, żeby nie mylić rocznika z numerem zestawu
        if not (2000 <= num <= 2030):
            return m
    return None


def is_valid_listing(title: str) -> bool:
    lower = title.lower()
    if "lego" not in lower:
        return False
    if any(bad in lower for bad in BLACKLIST_WORDS):
        return False
    return True


async def fetch_olx_offers(session: aiohttp.ClientSession):
    url = "https://www.olx.pl/oferty/q-lego/?search%5Border%5D=created_at:desc"
    headers = {
        "User-Agent": "Mozilla/5.0 (Linux; Android 14) AppleWebKit/537.36 "
                      "(KHTML, like Gecko) Chrome/124.0.0.0 Mobile Safari/537.36",
        "Accept-Language": "pl-PL,pl;q=0.9"
    }

    offers = []
    try:
        async with session.get(url, headers=headers, timeout=20) as resp:
            if resp.status != 200:
                print(f"[OLX] Błąd HTTP: {resp.status}")
                return offers
            html = await resp.text()
    except Exception as e:
        print(f"[OLX] Błąd połączenia: {e}")
        return offers

    soup = BeautifulSoup(html, "html.parser")
    cards = soup.select('[data-cy="l-card"]')

    for card in cards:
        link_el = card.select_one("a")
        title_el = card.select_one("h4") or card.select_one("h6")
        price_el = card.select_one('[data-testid="ad-price"]')

        if not link_el or not title_el or not price_el:
            continue

        href = link_el.get("href", "")
        if href.startswith("/"):
            href = "https://www.olx.pl" + href
        href = href.split("?")[0]

        title = title_el.get_text(strip=True)
        price_val = extract_price(price_el.get_text(strip=True))

        if price_val is not None and price_val >= 15:
            offers.append({
                "source": "OLX",
                "title": title,
                "price": price_val,
                "url": href
            })

    return offers


@tasks.loop(minutes=CHECK_INTERVAL_MINUTES)
async def check_deals():
    channel = bot.get_channel(CHANNEL_ID)
    if not channel:
        print("Nie znaleziono kanału! Sprawdź CHANNEL_ID.")
        return

    async with aiohttp.ClientSession() as session:
        offers = await fetch_olx_offers(session)

        for offer in offers:
            url = offer["url"]
            if is_seen(url):
                continue

            mark_seen(url)
            title = offer["title"]
            price = offer["price"]

            if not is_valid_listing(title):
                continue

            set_num = extract_set_number(title)
            if not set_num:
                continue

            market_price, price_source = await lookup_market_price(session, set_num)
            if not market_price or market_price <= 0:
                continue

            ratio = price / market_price
            if ratio <= DISCOUNT_THRESHOLD:
                discount_pct = round((1 - ratio) * 100)
                lower_title = title.lower()
                box_info = "✅ Pudełko/Nowy" if any(w in lower_title for w in POSITIVE_WORDS) else "⚠️ Sprawdź opis/pudełko"

                embed = discord.Embed(
                    title=f"🔥 OKAZJA LEGO {set_num} (-{discount_pct}%)",
                    url=url,
                    description=f"**{title}**",
                    color=discord.Color.green()
                )
                embed.add_field(name="Cena z oferty", value=f"**{price:.0f} zł**", inline=True)
                embed.add_field(name="Cena rynkowa", value=f"{market_price:.0f} zł ({price_source})", inline=True)
                embed.add_field(name="Stan / Pudełko", value=box_info, inline=True)
                await channel.send(embed=embed)


@check_deals.before_loop
async def before_check():
    await bot.wait_until_ready()


@bot.command(name="sprawdz")
async def check_set_cmd(ctx, numer: str):
    """Sprawdza aktualną cenę rynkową dowolnego zestawu LEGO. Użycie: !sprawdz 75192"""
    async with aiohttp.ClientSession() as session:
        price, src = await lookup_market_price(session, numer)
        if price:
            await ctx.send(f"📊 Zestaw **{numer}**: cena rynkowa ok. **{price:.0f} zł** (źródło: {src}) → próg okazji ≤ **{price * DISCOUNT_THRESHOLD:.0f} zł**.")
        else:
            await ctx.send(f"❌ Nie udało się automatycznie znaleźć ceny dla zestawu **{numer}**. Możesz dodać ją ręcznie: `!dodaj {numer} CENA`")


@bot.command(name="dodaj")
async def add_set(ctx, numer: str, cena_rynkowa: float):
    """Ręcznie ustawia cenę rynkową zestawu. Użycie: !dodaj 75192 3200"""
    prices = load_custom_prices()
    prices[numer] = cena_rynkowa
    save_custom_prices(prices)
    save_cached_price(numer, cena_rynkowa, "Baza własna")
    await ctx.send(f"✅ Ustawiono dla zestawu **{numer}** cenę rynkową **{cena_rynkowa:.0f} zł** (alert ≤ **{cena_rynkowa * DISCOUNT_THRESHOLD:.0f} zł**).")


@bot.command(name="status")
async def bot_status(ctx):
    """Sprawdza, czy bot działa i ile zestawów ma już w pamięci."""
    conn = sqlite3.connect("lego_bot.db")
    c = conn.cursor()
    c.execute("SELECT COUNT(*) FROM price_cache")
    cached_count = c.fetchone()[0]
    conn.close()
    await ctx.send(f"✅ Bot działa 24/7! Automatycznie wycenia wszystkie zestawy LEGO (w pamięci cache: **{cached_count}** zestawów).")


@bot.event
async def on_ready():
    init_db()
    print(f"Zalogowano jako {bot.user}! Bot wycenia WSZYSTKIE zestawy LEGO automatycznie.")
    if not check_deals.is_running():
        check_deals.start()


if not TOKEN or TOKEN == "TUTAJ_WKLEJ_TOKEN_BOTA":
    print("BŁĄD: Ustaw zmienną DISCORD_TOKEN!")
else:
    bot.run(TOKEN)
