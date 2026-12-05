#!/usr/bin/env python3
"""Builds a Google Merchant Center feed from Shopify: one row per product plus one row per compatible printer."""
import csv
import gzip
import shutil
import html
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

SHOP = os.environ.get("SHOPIFY_SHOP", "")
SITE = os.environ.get("SITE_URL", "https://myinktoner.co.uk").rstrip("/")
API_VERSION = os.environ.get("SHOPIFY_API_VERSION", "2026-04")
BRAND = os.environ.get("FEED_BRAND", "MyInkToner")
MAX_PRINTERS = int(os.environ.get("MAX_PRINTERS_PER_PRODUCT", "0") or 0)  # 0 = all printers
# Switch for the "<product> for <printer>" rows (set in feed.yml). Off (21 Oct 2026) while the new Merchant Center account
# is reviewed, so Google sees each product once; set INCLUDE_PRINTER_ROWS to yes to put them back.
INCLUDE_PRINTER_ROWS = os.environ.get("INCLUDE_PRINTER_ROWS", "yes").strip().lower() not in ("no", "false", "0", "off")
OUT_DIR = os.environ.get("OUT_DIR", "site")
MIN_PRODUCTS = int(os.environ.get("MIN_PRODUCTS", "100"))
MAX_DROP_PCT = float(os.environ.get("MAX_DROP_PCT", "20"))
REPO = os.environ.get("GITHUB_REPOSITORY", "")
CURRENCY = "GBP"
# Google's official IDs, all under Electronics > Print, Copy, Scan & Fax > Printer, Copier & Fax Machine Accessories > Printer Consumables
CATEGORY_CARTRIDGE = "356"    # Toner & Inkjet Cartridges
CATEGORY_DRUM = "5259"        # Printer Drums & Drum Kits
CATEGORY_MAINTENANCE = "5262"  # Printer Maintenance Kits
CATEGORY_REFILL = "7362"      # Toner & Inkjet Cartridge Refills

REFILL_RE = re.compile(r"\b(?:reload|refill)\s+kit\b", re.I)
DRUM_RE = re.compile(r"\b(?:drum|imaging\s+unit|photoconductor|opc)\b", re.I)
MAINTENANCE_RE = re.compile(
    r"maintenance\s+(?:kit|box|unit)|\bfuser\b|transfer\s+(?:belt|roller|unit)|belt\s+unit|waste\s+(?:toner\s+)?(?:container|bottle|box|collector)", re.I
)
CARTRIDGE_RE = re.compile(r"\b(?:toner|ink)\s+cartridges?\b", re.I)

PRINTER_KEYS = ["compatible_printer_collections"] + [f"compatible_printer_collections_{i}" for i in range(2, 9)]
COLUMNS = [
    "id", "title", "description", "link", "image_link", "additional_image_link", "availability", "price", "sale_price", "brand", "color", "mpn", "gtin",
    "identifier_exists", "condition", "is_bundle", "item_group_id", "google_product_category", "product_type",
    "custom_label_0", "custom_label_1", "custom_label_2", "product_highlight",
]


def get_token():
    token = os.environ.get("SHOPIFY_TOKEN")
    if token:
        return token
    body = urllib.parse.urlencode({
        "client_id": os.environ["SHOPIFY_CLIENT_ID"],
        "client_secret": os.environ["SHOPIFY_CLIENT_SECRET"],
        "grant_type": "client_credentials",
    }).encode()
    req = urllib.request.Request(
        f"https://{SHOP}/admin/oauth/access_token", data=body,
        headers={"Content-Type": "application/x-www-form-urlencoded"},
    )
    with urllib.request.urlopen(req, timeout=60) as resp:
        return json.load(resp)["access_token"]


class Shopify:
    def __init__(self):
        self.token = get_token()

    def gql(self, query, variables=None):
        payload = json.dumps({"query": query, "variables": variables or {}}).encode()
        req = urllib.request.Request(
            f"https://{SHOP}/admin/api/{API_VERSION}/graphql.json", data=payload,
            headers={"Content-Type": "application/json", "X-Shopify-Access-Token": self.token},
        )
        for attempt in range(5):
            try:
                with urllib.request.urlopen(req, timeout=120) as resp:
                    result = json.load(resp)
            except urllib.error.HTTPError as e:
                if e.code in (429, 500, 502, 503, 504) and attempt < 4:
                    time.sleep(2 ** attempt * 2)
                    continue
                raise
            if "errors" in result and not result.get("data"):
                if attempt < 4 and "throttled" in json.dumps(result["errors"]).lower():
                    time.sleep(2 ** attempt * 2)
                    continue
                raise RuntimeError(f"GraphQL errors: {result['errors']}")
            return result["data"]

    def online_store_publication(self):
        data = self.gql("{ publications(first: 50) { edges { node { id name } } } }")
        for edge in data["publications"]["edges"]:
            if edge["node"]["name"] == "Online Store":
                return edge["node"]["id"]
        raise RuntimeError("Online Store publication not found (does the app have read_publications?)")

    def bulk(self, query):
        deadline = time.time() + 1800
        while True:
            data = self.gql(
                "mutation($q: String!) { bulkOperationRunQuery(query: $q) { bulkOperation { id status } userErrors { message } } }",
                {"q": query},
            )["bulkOperationRunQuery"]
            errors = data["userErrors"]
            if not errors:
                break
            if "in progress" in json.dumps(errors).lower() and time.time() < deadline:
                time.sleep(15)
                continue
            raise RuntimeError(f"Bulk operation rejected: {errors}")
        op_id = data["bulkOperation"]["id"]
        while True:
            node = self.gql(
                "query($id: ID!) { node(id: $id) { ... on BulkOperation { status errorCode objectCount url } } }",
                {"id": op_id},
            )["node"]
            if node["status"] == "COMPLETED":
                break
            if node["status"] in ("FAILED", "CANCELED", "EXPIRED"):
                raise RuntimeError(f"Bulk operation {node['status']}: {node.get('errorCode')}")
            if time.time() > deadline:
                raise RuntimeError("Bulk operation timed out")
            time.sleep(5)
        if not node["url"]:
            return []
        with urllib.request.urlopen(node["url"], timeout=300) as resp:
            return [json.loads(line) for line in resp.read().decode("utf-8").splitlines() if line.strip()]


def products_query(pub_id):
    printer_fields = " ".join(
        f'p{i}: metafield(namespace: "custom", key: "{key}") {{ value }}' for i, key in enumerate(PRINTER_KEYS, 1)
    )
    return (
        '{ products(query: "status:active") { edges { node { id title handle vendor productType tags description '
        f'publishedOnPublication(publicationId: "{pub_id}") '
        "featuredMedia { preview { image { url } } } "
        "media(first: 10) { edges { node { ... on MediaImage { image { url } } } } } "
        'mpn: metafield(namespace: "custom", key: "mpn") { value } '
        'feed_title: metafield(namespace: "custom", key: "feed_title") { value } '
        'consumable_type: metafield(namespace: "custom", key: "consumable_type") { value } '
        'cartridge_type: metafield(namespace: "custom", key: "cartridge_type") { value } '
        'page_yield: metafield(namespace: "custom", key: "page_yield") { value } '
        'ink_colour: metafield(namespace: "custom", key: "ink_colour") { value } '
        f"{printer_fields} "
        "variants { edges { node { id sku barcode price compareAtPrice inventoryQuantity inventoryPolicy } } } } } } }"
    )


def collections_query(pub_id):
    return (
        "{ collections { edges { node { id title handle "
        f'publishedOnPublication(publicationId: "{pub_id}") '
        "} } } }"
    )


def clean(text):
    return re.sub(r"\s+", " ", (text or "")).replace('"', "'").strip()


def numeric_id(gid):
    return gid.rsplit("/", 1)[-1]


def make_id(*parts):
    return re.sub(r"[^A-Za-z0-9_.-]", "-", "-".join(parts))[:50]


CMYK_RE = re.compile(r"\bCMYK\s+4\s+Colou?r\b", re.I)
CAPACITY_RE = re.compile(r"\b(?:(?:Extra|Ultra|Super)\s+)?High\s+Capacity\b", re.I)
MULTIPACK_RE = re.compile(r"\bMulti-?\s?pack\b", re.I)
CODE_LIST_RE = re.compile(r"\(([^()]*/[^()]*)\)\s*$")


SET_SIZE_RE = re.compile(r"\b(\d{1,2})\s+(?:Colou?r\s+)?(?=(?:Ink|Toner)\b)(.*?)\bSet\b", re.I)
CARTRIDGE_RE = re.compile(r"\s*\bCartridges?\b", re.I)


def _squash(text):
    return re.sub(r"\s+", " ", text).strip()


def set_size(text):
    """'6 Colour Ink Cartridge Set' -> 'Ink Cartridge 6-Set'."""
    return _squash(SET_SIZE_RE.sub(lambda m: f"{m.group(2)}{m.group(1)}-Set", text))


# Trimming steps, used one at a time only while a title is over 150 characters.
TRIM_STEPS = (
    lambda s: _squash(CMYK_RE.sub("4 Colour", s)),   # 1. CMYK 4 Colour -> 4 Colour
    lambda s: _squash(CAPACITY_RE.sub("", s)),       # 2. drop High Capacity
    lambda s: _squash(MULTIPACK_RE.sub("Set", s)),   # 3. Multipack -> Set
    set_size,                                        # 3.1 '4 Colour ... Set' -> '4-Set'
    lambda s: _squash(CARTRIDGE_RE.sub("", s)),      # 3.2 drop the word Cartridge
)


def abbreviate_code(code, previous):
    common = 0
    while common < min(len(code), len(previous)) and code[common] == previous[common]:
        common += 1
    return code[min(common, max(len(code) - 2, 0)):]


def shorten_own_title(title, limit=150):
    """A product's own title within 150 chars (Google's limit): shorten 'CMYK 4 Colour' to '4 Colour', drop 'High Capacity', say 'Set' for
    'Multipack', then shorten the codes in brackets (C13T543100/ C13T543200 -> C13T543100/ 200). Only if that is still
    too long is it cut, at a word boundary. The title in Shopify is never changed."""
    if len(title) <= limit:
        return title
    for step in TRIM_STEPS:
        title = step(title)
        if len(title) <= limit:
            return title
    match = CODE_LIST_RE.search(title)
    if match:
        head = title[:match.start()]
        original = [c.strip() for c in match.group(1).split("/")]
        codes = list(original)
        for i in range(len(codes) - 1, 0, -1):
            codes[i] = abbreviate_code(original[i], original[i - 1])
            candidate = f"{head}({'/ '.join(codes)})"
            if len(candidate) <= limit:
                return candidate
    return title[:limit].rsplit(" ", 1)[0]


def shorten_printer_title(title, printer, brand):
    """Build '<title> for <printer>' within 150 chars, trimming one step at a time until it fits."""
    def fits(t, p):
        return len(f"{t} for {p}") <= 150

    if fits(title, printer):
        return f"{title} for {printer}"
    if brand and printer.casefold().startswith(brand.casefold() + " "):
        printer = printer[len(brand):].strip()
        if fits(title, printer):
            return f"{title} for {printer}"
    for step in TRIM_STEPS:
        title = step(title)
        if fits(title, printer):
            return f"{title} for {printer}"
    match = CODE_LIST_RE.search(title)
    if match:
        head = title[:match.start()]
        original = [c.strip() for c in match.group(1).split("/")]
        codes = list(original)
        for i in range(len(codes) - 1, 0, -1):
            codes[i] = abbreviate_code(original[i], original[i - 1])
            candidate = f"{head}({'/ '.join(codes)})"
            if fits(candidate, printer):
                return f"{candidate} for {printer}"
    return None


# Printer rows: printer first, e.g. 'Compatible OKI B4131 Black Drum Unit (1283601)' (live 5 Dec 2026).
def split_title(title, brand):
    """'Compatible OKI 44917607 Black Toner Cartridge (X)' -> ('Compatible OKI', '44917607', 'Black Toner Cartridge', 'X')"""
    m = re.match(r"^(Compatible|Remanufactured)\s+(.*)$", title)
    if not m or not brand or not m.group(2).casefold().startswith(brand.casefold() + " "):
        return None
    prefix = f"{m.group(1)} {m.group(2)[:len(brand)]}"
    rest = m.group(2)[len(brand):].strip()
    alt = ""
    b = re.search(r"\s*\(([^()]*)\)\s*$", rest)
    if b:
        alt, rest = b.group(1).strip(), rest[:b.start()].strip()
    toks = rest.split(" ")
    code = []
    while toks and toks[0] in ("Type", "Series") and len(toks) > 1 and re.search(r"\d", toks[1]):
        code.append(toks.pop(0))
    while toks and (re.search(r"\d", toks[0]) or "/" in toks[0] or (not code and re.fullmatch(r"[A-Z]{5}", toks[0]) and toks[0] not in ("CMYK",))):
        # a small number before a word ("T0487 6 Colour", "PFI-102 6 Ink") is the set size, not part of the code
        if code and re.fullmatch(r"\d{1,2}", toks[0]) and len(toks) > 1 and not re.search(r"\d", toks[1]):
            break
        code.append(toks.pop(0))
    if not code or not toks:
        return None
    return prefix, " ".join(code), " ".join(toks), alt

def assemble(prefix, printer, words, code, alt):
    capacity = CAPACITY_RE.search(words)  # capacity matters least, so it goes last, just before the codes
    if capacity:
        words = re.sub(r"\s+", " ", f"{words[:capacity.start()]} {words[capacity.end():]}").strip() + " " + capacity.group(0)
    codes = code if not alt else (f"{code}/ {alt}" if "/" not in alt else alt if code.replace(" ", "") in alt.replace(" ", "") else f"{code}: {alt}")
    return re.sub(r"\s+", " ", f"{prefix} {printer} {words} ({codes})").strip()

def printer_first_title(title, printer, brand):
    """Printer-first title within 150 chars, same trimming steps as today; falls back to today's '<title> for <printer>'."""
    parts = split_title(title, brand)
    short = printer[len(brand):].strip() if brand and printer.casefold().startswith(brand.casefold() + " ") else None
    if not parts or not short:
        return shorten_printer_title(title, printer, brand)
    prefix, code, words, alt = parts
    t = assemble(prefix, short, words, code, alt)
    if len(t) <= 150:
        return t
    for step in TRIM_STEPS:
        words = step(words)
        t = assemble(prefix, short, words, code, alt)
        if len(t) <= 150:
            return t
    m = CODE_LIST_RE.search(t)
    if m:
        head = t[:m.start()]
        original = [c.strip() for c in m.group(1).split("/")]
        codes = list(original)
        for i in range(len(codes) - 1, 0, -1):
            codes[i] = abbreviate_code(original[i], original[i - 1])
            cand = f"{head}({'/ '.join(codes)})"
            if len(cand) <= 150:
                return cand
    old = shorten_printer_title(title, printer, brand)
    if old:
        return old
    return None


def classify(title, consumable_type):
    """Returns (Google category ID, product type name or '' to use the ink/toner tag)."""
    if REFILL_RE.search(title):
        return CATEGORY_REFILL, "Toner Reload Kits"
    if DRUM_RE.search(title):
        return CATEGORY_DRUM, "Drum Units"
    if (MAINTENANCE_RE.search(title) and not CARTRIDGE_RE.search(title)) or (consumable_type or "").casefold() == "maintenance":
        return CATEGORY_MAINTENANCE, "Maintenance Kits"
    return CATEGORY_CARTRIDGE, ""


def color_value(colours):
    """Google allows at most 3 real colours joined with '/'; anything more complex is left blank."""
    expanded = []
    for c in colours:
        for part in (["cyan", "magenta", "yellow"] if c.casefold().startswith("tri") else [c.casefold()]):
            if part not in expanded:
                expanded.append(part)
    return "/".join(x.title() for x in expanded) if 1 <= len(expanded) <= 3 else ""


def yield_highlight(page_yield, colours):
    values = [v.strip() for v in (page_yield or "").split("|") if v.strip()]
    if not values:
        return ""
    if any(not v[0].isdigit() for v in values):
        text = "Approximate yields: " + ", ".join(values)
        return text if len(text) <= 150 else ""
    if len(set(values)) == 1:
        return f"Rated for approximately {values[0]}" + (" per cartridge" if len(values) > 1 else "")
    if len(values) == len(colours):
        return "Rated for approximately " + ", ".join(f"{v} ({c})" for c, v in zip(colours, values))
    return ""


def contents_highlight(colours, description, multipack):
    if multipack:
        if len(colours) < 2:
            return ""
        return f"Includes {len(colours)} cartridges: " + ", ".join(colours[:-1]) + f" and {colours[-1]}"
    match = re.search(r"This order includes ([^.,]+?)(?:,| rated|\.)", description or "")
    return f"Includes {match.group(1).strip()}" if match else ""


def format_highlights(items):
    items = [clean(i)[:150] for i in items if i][:6]
    return ",".join(f'"{i}"' for i in items) if len(items) >= 2 else ""


def tag_value(tags, prefix):
    for tag in tags:
        if tag.startswith(prefix):
            return tag[len(prefix):]
    return ""


def brand_name(slug):
    return {"hp": "HP", "oki": "OKI"}.get(slug, slug.replace("-", " ").title())


def valid_gtin(code):
    code = re.sub(r"\s+", "", code or "")
    if not code.isdigit() or len(code) not in (8, 12, 13, 14):
        return ""
    digits = [int(c) for c in code]
    total = sum(d * (3 if i % 2 == 0 else 1) for i, d in enumerate(reversed(digits[:-1])))
    return code if (10 - total % 10) % 10 == digits[-1] else ""


def build_rows(product_lines, collection_lines):
    printers_by_gid = {
        c["id"]: (clean(c["title"]), c["handle"])
        for c in collection_lines if c.get("publishedOnPublication")
    }
    variants = {}
    extra_images = {}          # product gid -> picture URLs (the box-back image etc.), sent as additional_image_link
    products = []
    for line in product_lines:
        if "__parentId" in line and "image" in line:
            url = (line.get("image") or {}).get("url")
            if url:
                extra_images.setdefault(line["__parentId"], []).append(url)
        elif "__parentId" in line and "ProductVariant" in (line.get("id") or ""):
            variants.setdefault(line["__parentId"], []).append(line)
        else:
            products.append(line)

    rows, stats = [], {"products": 0, "printer_rows": 0, "skipped_no_image": 0, "skipped_long_title": 0, "skipped_missing_printer": 0, "invalid_gtin": 0, "on_sale": 0, "held_back": 0, "long_titles": []}
    for p in products:
        if not p.get("publishedOnPublication"):
            continue
        # products tagged "feed-later" are on sale in the shop but held back from Google for now
        # (new CTS products are released to Google in batches; remove the tag to include a product)
        if "feed-later" in [t.strip().lower() for t in (p.get("tags") or [])]:
            stats["held_back"] += 1
            continue
        image = ((p.get("featuredMedia") or {}).get("preview") or {}).get("image") or {}
        if not image.get("url"):
            stats["skipped_no_image"] += 1
            continue
        pvars = variants.get(p["id"], [])
        if not pvars:
            continue

        printers, seen_titles = [], set()
        for i in range(1, len(PRINTER_KEYS) + 1):
            meta = p.get(f"p{i}")
            if not meta or not meta.get("value"):
                continue
            for gid in json.loads(meta["value"]):
                if gid not in printers_by_gid:
                    stats["skipped_missing_printer"] += 1
                    continue
                name, handle = printers_by_gid[gid]
                if name.casefold() in seen_titles:
                    continue
                seen_titles.add(name.casefold())
                printers.append((name, handle, numeric_id(gid)))
        printers.sort(key=lambda x: x[0].casefold())
        if MAX_PRINTERS:
            printers = printers[:MAX_PRINTERS]

        shop_title = clean(p["title"])
        full_title = clean((p.get("feed_title") or {}).get("value")) or shop_title
        title = shorten_own_title(full_title)
        if len(full_title) > 150:
            stats["long_titles"].append({
                "sku": clean(pvars[0].get("sku") or numeric_id(p["id"])), "product": full_title,
                "printer": "(the product's own title)", "characters": len(full_title),
                "action": f"shortened to {len(title)} characters: {title}",
            })
        description = clean(p["description"]) or title
        mpn = clean((p.get("mpn") or {}).get("value"))
        tags = p.get("tags") or []
        brand_slug = tag_value(tags, "brand-")
        cartridge_brand = brand_name(brand_slug) if brand_slug else ""
        google_category, type_name = classify(shop_title, (p.get("consumable_type") or {}).get("value"))
        product_type_root = type_name or {"toner": "Toner Cartridges", "ink": "Ink Cartridges"}.get(tag_value(tags, "type-"), "")
        product_type = " > ".join(x for x in (product_type_root, cartridge_brand) if x)
        # condition comes from the product's Cartridge type field (11 Nov 2026: reman inks are titled "Compatible" on the
        # site but are still remanufactured, so Google must get condition = refurbished). Old titles still count too.
        remanufactured = (((p.get("cartridge_type") or {}).get("value") or "").strip().casefold() == "remanufactured"
                          or shop_title.casefold().startswith("remanufactured"))
        colours = [c for c in re.split(r"\s*\|\s*|,\s+", (p.get("ink_colour") or {}).get("value") or "") if c]
        is_multipack = bool(re.search(r"multi-?\s?pack", shop_title, re.I))
        noun = {CATEGORY_DRUM: "drum unit", CATEGORY_REFILL: "toner reload kit", CATEGORY_MAINTENANCE: "maintenance item"}.get(google_category) or (
            "ink cartridge" if tag_value(tags, "type-") == "ink" else "toner cartridge"
        )
        shared_highlights = [
            # retitled remanufactured products (11 Nov 2026) are called "Compatible" on the site; Google still gets
            # condition = refurbished (see below), so no "newly manufactured" claim is made for them
            (f"Compatible {noun}" if shop_title.casefold().startswith("compatible") else f"Remanufactured {noun}") if remanufactured
            else f"Newly manufactured compatible {noun}",
            yield_highlight((p.get("page_yield") or {}).get("value"), colours),
            contents_highlight(colours, p.get("description"), is_multipack),
            "Won't void your printer's manufacturer warranty",
            "Chip compatibility guaranteed" if google_category == CATEGORY_CARTRIDGE else "",
        ]
        base_compat = f"Suits a wide range of {cartridge_brand} printers" if cartridge_brand else ""
        multi = len(pvars) > 1
        group_id = make_id(pvars[0].get("sku") or numeric_id(p["id"]))

        for v in pvars:
            sku = make_id(v.get("sku") or numeric_id(v["id"]))
            variant_mpn = mpn or (f"SET-{sku}" if is_multipack else "")
            in_stock = (v.get("inventoryQuantity") or 0) > 0 or v.get("inventoryPolicy") == "CONTINUE"
            base_link = f"{SITE}/products/{p['handle']}"
            query = [f"variant={numeric_id(v['id'])}"] if multi else []
            gtin = valid_gtin(v.get("barcode"))
            if v.get("barcode") and not gtin:
                stats["invalid_gtin"] += 1
            # Special price: Shopify's compare-at (was) price becomes Google's `price`, and the current price becomes `sale_price`.
            current = float(v["price"])
            compare_at = float(v.get("compareAtPrice") or 0)
            on_sale = compare_at > current
            common = {
                "image_link": image["url"],
                "additional_image_link": ",".join([u for u in extra_images.get(p["id"], []) if u != image["url"] and "myinktoner-quality-" not in u][:10]),   # skip the shared quality badge (site only, not for Google)
                "availability": "in stock" if in_stock else "out of stock",
                "price": f"{(compare_at if on_sale else current):.2f} {CURRENCY}",
                "sale_price": f"{current:.2f} {CURRENCY}" if on_sale else "",
                "brand": BRAND,
                "color": color_value(colours),
                "mpn": variant_mpn,
                "gtin": gtin,
                "identifier_exists": "" if (variant_mpn or gtin) else "no",
                "condition": "refurbished" if remanufactured else "new",
                "is_bundle": "yes" if re.search(r"multi-?\s?pack", shop_title, re.I) else "",
                "item_group_id": group_id,
                "google_product_category": google_category,
                "product_type": product_type,
                "custom_label_0": brand_slug,
                "custom_label_2": "remanufactured" if (remanufactured and not shop_title.casefold().startswith("compatible")) else "compatible",
                "product_highlight": format_highlights([base_compat] + shared_highlights),
            }
            rows.append({
                **common, "id": sku, "title": title, "description": description[:5000],
                "link": base_link + ("?" + "&".join(query) if query else ""), "custom_label_1": "base",
            })
            stats["products"] += 1
            stats["on_sale"] += 1 if on_sale else 0
            for name, handle, coll_id in (printers if INCLUDE_PRINTER_ROWS else []):
                ptitle = printer_first_title(title, name, cartridge_brand)
                if not ptitle:
                    stats["skipped_long_title"] += 1
                    stats["long_titles"].append({"sku": sku, "product": title, "printer": name, "characters": len(f"{title} for {name}"), "action": "printer row left out"})
                    continue
                short_name = name[len(cartridge_brand):].strip() if cartridge_brand and name.casefold().startswith(cartridge_brand.casefold() + " ") else name
                rows.append({
                    **common, "id": make_id(sku, coll_id), "title": ptitle,
                    "product_type": f"{product_type} > {short_name}" if product_type else short_name,
                    "product_highlight": format_highlights([f"Compatible with {name}"] + shared_highlights),
                    "description": f"Compatible with {name}. {description}"[:5000],
                    "link": base_link + "?" + "&".join(query + [f"printer={urllib.parse.quote(handle)}"]),
                    "custom_label_1": "printer",
                })
                stats["printer_rows"] += 1
    return rows, stats


def previous_status():
    if "/" not in REPO:
        return None
    owner, name = REPO.split("/", 1)
    try:
        with urllib.request.urlopen(f"https://{owner.lower()}.github.io/{name}/status.json", timeout=30) as resp:
            return json.load(resp)
    except Exception:
        return None


def find_problems(rows, stats, previous):
    problems = []
    if stats["products"] < MIN_PRODUCTS:
        problems.append(f"Only {stats['products']} products found (minimum {MIN_PRODUCTS})")
    if previous:
        # the row count is only compared when the printer rows were on (or off) last time too, so switching them
        # off or back on is not mistaken for a broken build; the product count is always checked
        same_mode = bool(previous.get("printer_rows")) == bool(stats["printer_rows"])
        for label, old, new in (
            ("Feed rows", (previous.get("rows") or 0) if same_mode else 0, len(rows)),
            ("Products", previous.get("products") or 0, stats["products"]),
        ):
            if old and new < old * (1 - MAX_DROP_PCT / 100):
                problems.append(f"{label} dropped from {old} to {new} (more than {MAX_DROP_PCT:g}% fewer)")
    if stats["skipped_no_image"] > max(3, stats["products"] * 0.02):
        problems.append(f"{stats['skipped_no_image']} products were skipped for having no image")
    skipped = stats["skipped_missing_printer"] + stats["skipped_long_title"]
    pairs = stats["printer_rows"] + skipped
    if INCLUDE_PRINTER_ROWS and pairs and skipped / pairs > 0.02:
        problems.append(f"{skipped} of {pairs} printer links were skipped (more than 2%)")
    required = ("id", "title", "description", "link", "image_link", "price", "availability", "brand")
    incomplete = sum(1 for r in rows if any(not r.get(c) for c in required))
    if incomplete:
        problems.append(f"{incomplete} rows are missing a required field")
    ids = [r["id"] for r in rows]
    if len(set(ids)) != len(ids):
        problems.append("Some feed ids are duplicated")
    return problems


def london_time(moment):
    try:
        return moment.astimezone(ZoneInfo("Europe/London")).strftime("%d %b %Y, %H:%M %Z")
    except ZoneInfoNotFoundError:
        return moment.strftime("%d %b %Y, %H:%M UTC")


def write_outputs(rows, stats):
    os.makedirs(OUT_DIR, exist_ok=True)
    with open(os.path.join(OUT_DIR, "feed.txt"), "w", encoding="utf-8", newline="") as f:
        f.write("\t".join(COLUMNS) + "\n")
        for r in rows:
            f.write("\t".join(r.get(c, "") if c == "product_highlight" else clean(r.get(c, "")) for c in COLUMNS) + "\n")
    # Zipped copy for Merchant Center (Google and Microsoft unzip .gz themselves); keeps the file far below GitHub's size limits.
    with open(os.path.join(OUT_DIR, "feed.txt"), "rb") as src, gzip.GzipFile(os.path.join(OUT_DIR, "feed.txt.gz"), "wb", compresslevel=9, mtime=0) as dst:
        shutil.copyfileobj(src, dst)
    with open(os.path.join(OUT_DIR, "feed.csv"), "w", encoding="utf-8-sig", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=COLUMNS)
        writer.writeheader()
        for r in rows:
            writer.writerow({c: r.get(c, "") for c in COLUMNS})
    long_titles = stats.get("long_titles", [])
    with open(os.path.join(OUT_DIR, "needs_attention.csv"), "w", encoding="utf-8-sig", newline="") as f:
        writer = csv.writer(f)
        writer.writerow(["SKU", "Product title", "Printer", "Characters", "Over by (limit 150)", "What happened"])
        for item in long_titles:
            writer.writerow([item["sku"], item["product"], item["printer"], item["characters"], item["characters"] - 150, item["action"]])
    if long_titles:
        attention = (
            f"<h2>Needs fixing ({len(long_titles)})</h2>"
            "<p>These titles are too long even after shortening. To fix one, open the product in Shopify and fill in "
            "its <b>Feed title</b> field with a shorter version, then run an update. The store's own title stays unchanged. "
            '<a href="needs_attention.csv">Download the list</a>.</p><ul>'
            + "".join(
                f"<li>SKU {html.escape(i['sku'])}: {html.escape(i['product'])} &mdash; for {html.escape(i['printer'])} "
                f"({i['characters']} characters, <b>over by {i['characters'] - 150}</b>; {html.escape(i['action'])})</li>"
                for i in long_titles[:50]
            )
            + "</ul>"
        )
    else:
        attention = "<p>Nothing needs fixing: every printer title fits.</p>"
    now = datetime.now(timezone.utc)
    built = london_time(now)
    with open(os.path.join(OUT_DIR, "status.json"), "w", encoding="utf-8") as f:
        json.dump({"built": now.isoformat(), "rows": len(rows), "products": stats["products"], "printer_rows": stats["printer_rows"], "on_sale": stats["on_sale"]}, f)
    run_link = (
        f'<p><a href="https://github.com/{REPO}/actions/workflows/feed.yml"><b>Run an update</b></a> (sign in to GitHub if asked)</p>'
        if REPO else ""
    )
    with open(os.path.join(OUT_DIR, "index.html"), "w", encoding="utf-8") as f:
        f.write(
            '<!doctype html><meta charset="utf-8"><meta name="robots" content="noindex,nofollow">'
            "<title>Feed status</title><body style=\"font-family:sans-serif;max-width:40rem;margin:2rem auto\">"
            f"<h1>Feed status</h1><p>Last built: {built}</p>"
            f"<p>{len(rows)} rows ({stats['products']} products, {stats['printer_rows']} printer rows). All checks passed.</p>"
            + ("" if INCLUDE_PRINTER_ROWS else "<p>Printer rows are switched off for now (INCLUDE_PRINTER_ROWS in feed.yml).</p>")
            + f"<p>Special prices sent to Google (as sale_price): <b>{stats['on_sale']}</b> products.</p>"
            '<p><a href="feed.txt.gz">feed.txt.gz</a> (zipped, for Merchant Center) &middot; <a href="feed.txt">feed.txt</a> &middot; <a href="feed.csv">feed.csv</a> (open in Excel)</p>'
            f"{attention}"
            "<h2>Run an update now</h2>"
            "<ol><li>Click <b>Run an update</b> below.</li>"
            "<li>Click <b>Run workflow</b>, then the green <b>Run workflow</b> button.</li>"
            "<li>Wait a few minutes.</li>"
            "<li>When it's green, the feed and this page have the new data.</li></ol>"
            f"{run_link}"
            "<p>The feed also updates by itself every 3 hours.</p>"
        )


def main():
    if not SHOP:
        sys.exit("SHOPIFY_SHOP is not set")
    shop = Shopify()
    pub_id = shop.online_store_publication()
    print("Fetching products...")
    product_lines = shop.bulk(products_query(pub_id))
    print("Fetching printer collections...")
    collection_lines = shop.bulk(collections_query(pub_id))
    rows, stats = build_rows(product_lines, collection_lines)
    print(f"Built {len(rows)} rows: { {k: v for k, v in stats.items() if k != 'long_titles'} }")
    if stats["long_titles"]:
        print(f"::warning::{len(stats['long_titles'])} titles are too long to fit. See needs_attention.csv on the status page.")
        for item in stats["long_titles"]:
            print(f" - SKU {item['sku']} | {item['product']} | for {item['printer']} | {item['characters']} characters, over by {item['characters'] - 150} | {item['action']}")
    problems = find_problems(rows, stats, previous_status())
    if problems:
        print("FEED NOT PUBLISHED - the last good feed stays live. Problems found:")
        for p in problems:
            print(f" - {p}")
        sys.exit(1)
    write_outputs(rows, stats)


if __name__ == "__main__":
    main()
