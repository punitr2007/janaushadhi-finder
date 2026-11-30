"""
Jan Aushadhi Medicine Catalog Sync
Fetches the latest official Jan Aushadhi product basket from:
  1. Primary:  https://www.pmbi.co.in/ProductList.aspx (official PMBI live basket)
  2. Enrich / Fallback: https://sarkariyojana.com/jan-aushadhi-products-medicines-list-with-price-drug-code/
  3. Tertiary Fallback: https://www.pib.gov.in/PressReleasePage.aspx?PRID=2224371&lang=1&reg=3#20

Preserves curated brand_equivalents from existing medicines.csv / seed mapping,
infers dosage_form & clean salt_composition, updates data/medicines.csv +
data/sync_meta.json, and rebuilds SQLite FTS5 database via setup_db.init_db().
"""
from __future__ import annotations

import csv
import html as htmllib
import http.cookiejar
import json
import os
import re
import ssl
import tempfile
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from html.parser import HTMLParser
from typing import Dict, List, Optional, Tuple

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = os.path.join(BASE_DIR, "data")
IS_VERCEL = bool(os.environ.get("VERCEL"))
RUNTIME_DATA_DIR = os.path.join(tempfile.gettempdir(), "janaushadhi") if IS_VERCEL else DATA_DIR
MEDICINES_CSV = os.path.join(DATA_DIR, "medicines.csv")
BRAND_SEED_CSV = os.path.join(DATA_DIR, "brand_equivalents_seed.csv")
SYNC_META_JSON = os.path.join(DATA_DIR, "sync_meta.json")

PMBI_URL = "https://www.pmbi.co.in/ProductList.aspx"
SARKARI_URL = "https://sarkariyojana.com/jan-aushadhi-products-medicines-list-with-price-drug-code/"
PIB_URL = "https://www.pib.gov.in/PressReleasePage.aspx?PRID=2224371&lang=1&reg=3#20"

USER_AGENT = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/126.0 Safari/537.36"


class _TableParser(HTMLParser):
    """Lightweight stdlib HTML table extractor."""

    def __init__(self):
        super().__init__()
        self.tables: List[List[List[str]]] = []
        self._in_table = False
        self._in_row = False
        self._in_cell = False
        self._cur_table: List[List[str]] = []
        self._cur_row: List[str] = []
        self._cur_cell: List[str] = []

    def handle_starttag(self, tag, attrs):
        t = tag.lower()
        if t == "table" and not self._in_table:
            self._in_table = True
            self._cur_table = []
        elif t == "tr" and self._in_table:
            self._in_row = True
            self._cur_row = []
        elif t in ("td", "th") and self._in_row:
            self._in_cell = True
            self._cur_cell = []

    def handle_endtag(self, tag):
        t = tag.lower()
        if t in ("td", "th") and self._in_cell:
            self._in_cell = False
            text = re.sub(r"\s+", " ", htmllib.unescape("".join(self._cur_cell))).strip()
            self._cur_row.append(text)
        elif t == "tr" and self._in_row:
            self._in_row = False
            if self._cur_row:
                self._cur_table.append(self._cur_row)
        elif t == "table" and self._in_table:
            self._in_table = False
            self.tables.append(self._cur_table)

    def handle_data(self, data):
        if self._in_cell:
            self._cur_cell.append(data)


def _ssl_context() -> ssl.SSLContext:
    # Some Indian govt portals have intermediate chain issues in local Python stores
    ctx = ssl.create_default_context()
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    return ctx


def _parse_tables(html_text: str) -> List[List[List[str]]]:
    parser = _TableParser()
    parser.feed(html_text)
    return parser.tables


def fetch_pmbi_products(timeout: int = 30) -> List[Dict[str, str]]:
    """Fetch official product basket from pmbi.co.in via ASP.NET WebForms postback."""
    cj = http.cookiejar.CookieJar()
    opener = urllib.request.build_opener(
        urllib.request.HTTPCookieProcessor(cj),
        urllib.request.HTTPSHandler(context=_ssl_context()),
    )
    req = urllib.request.Request(PMBI_URL, headers={"User-Agent": USER_AGENT})
    html_text = opener.open(req, timeout=timeout).read().decode("utf-8", "ignore")

    fields: Dict[str, str] = {}
    for inp in re.findall(r"<input[^>]+>", html_text, re.I):
        name_m = re.search(r'name=["\']([^"\']+)["\']', inp, re.I)
        val_m = re.search(r'value=["\']([^"\']*)["\']', inp, re.I)
        type_m = re.search(r'type=["\']([^"\']+)["\']', inp, re.I)
        if name_m and (not type_m or type_m.group(1).lower() == "hidden"):
            fields[name_m.group(1)] = htmllib.unescape(val_m.group(1)) if val_m else ""

    if "__VIEWSTATE" not in fields:
        raise RuntimeError("PMBI page did not return expected ASP.NET __VIEWSTATE")

    fields["ctl00$Bppi_body$ddlProduct"] = ""
    fields["ctl00$Bppi_body$txtSearch"] = ""
    fields["ctl00$Bppi_body$btnSearch"] = "Search"

    encoded = urllib.parse.urlencode(fields).encode("utf-8")
    post_req = urllib.request.Request(
        PMBI_URL,
        data=encoded,
        headers={"User-Agent": USER_AGENT, "Referer": PMBI_URL},
    )
    post_html = opener.open(post_req, timeout=timeout).read().decode("utf-8", "ignore")

    tables = _parse_tables(post_html)
    target = max(tables, key=len, default=[])
    if len(target) < 50:
        raise RuntimeError(f"PMBI returned unexpectedly few rows ({len(target)})")

    products: List[Dict[str, str]] = []
    for row in target[1:]:
        if len(row) < 5:
            continue
        # Columns: Sr. No., Drug Code, Generic Name, Unit Size, MRP (in Rs.)
        drug_code = row[1].strip()
        name = row[2].strip()
        unit_size = row[3].strip()
        mrp_raw = row[4].strip()
        if not drug_code or not name:
            continue
        products.append({
            "drug_code": drug_code,
            "product_name": name,
            "unit_size": unit_size,
            "mrp": _parse_mrp(mrp_raw),
            "category": "",
        })
    return products


def fetch_sarkari_products(timeout: int = 30) -> List[Dict[str, str]]:
    """Fetch Jan Aushadhi list with therapeutic Group Name from SarkariYojana."""
    req = urllib.request.Request(SARKARI_URL, headers={"User-Agent": USER_AGENT})
    html_text = urllib.request.urlopen(req, timeout=timeout, context=_ssl_context()).read().decode("utf-8", "ignore")
    tables = _parse_tables(html_text)

    target = []
    for tbl in tables:
        if tbl and len(tbl) > 100 and any("Drug Code" in c for c in tbl[0]):
            target = tbl
            break

    if not target:
        raise RuntimeError("Could not locate Jan Aushadhi product table on SarkariYojana")

    products: List[Dict[str, str]] = []
    for row in target[1:]:
        if len(row) < 5:
            continue
        # Columns: Drug Code, Generic Name, Unit Size, MRP (₹), Group Name
        drug_code = row[0].strip()
        name = row[1].strip()
        unit_size = row[2].strip()
        mrp_raw = row[3].strip()
        category = row[4].strip()
        if not drug_code or not name:
            continue
        products.append({
            "drug_code": drug_code,
            "product_name": name,
            "unit_size": unit_size,
            "mrp": _parse_mrp(mrp_raw),
            "category": category,
        })
    return products


def fetch_pib_products(timeout: int = 30) -> List[Dict[str, str]]:
    """Fetch official Parliamentary annexure list from PIB PressRelease PRID=2224371."""
    req = urllib.request.Request(PIB_URL, headers={"User-Agent": USER_AGENT})
    html_text = urllib.request.urlopen(req, timeout=timeout, context=_ssl_context()).read().decode("utf-8", "ignore")
    tables = _parse_tables(html_text)
    target = max(tables, key=len, default=[])
    if len(target) < 100:
        raise RuntimeError("Could not locate medicine annexure table on PIB")

    products: List[Dict[str, str]] = []
    for row in target[1:]:
        if len(row) < 4:
            continue
        # Columns: S. No., Drug Code, Generic Name of Item, Unit Size
        drug_code = row[1].strip()
        name = row[2].strip()
        unit_size = row[3].strip()
        if not drug_code or not name or drug_code.lower() == "drug code":
            continue
        products.append({
            "drug_code": drug_code,
            "product_name": name,
            "unit_size": unit_size,
            "mrp": "0.00",
            "category": "",
        })
    return products


def _parse_mrp(val: str) -> str:
    cleaned = re.sub(r"[^\d.]", "", val or "")
    try:
        return f"{float(cleaned):.2f}" if cleaned else "0.00"
    except ValueError:
        return "0.00"


# ── Dosage form, salt composition & category inference ────────────────────────

_DOSAGE_PATTERNS: List[Tuple[re.Pattern, str]] = [
    (re.compile(r"\b(sustained release|extended release|modified release|sr|er|xr|mr|cr|dr)\b.*\btablets?\b|\btablets?\b.*\b(sr|er|xr|mr|cr|dr)\b", re.I), "Tablet"),
    (re.compile(r"\btablets?\b|\btab\b|\bchewable\b|\bdispersible\b|\blozenges?\b", re.I), "Tablet"),
    (re.compile(r"\bcapsules?\b|\bcap\b|\bsoftgel\b", re.I), "Capsule"),
    (re.compile(r"\binjections?\b|\binj\b|\binfusion\b|\biv\b|\bvial\b|\bampoule\b", re.I), "Injection"),
    (re.compile(r"\bsyrups?\b|\bsuspensions?\b|\bsolutions?\b|\boral liquid\b|\belixir\b", re.I), "Syrup/Liquid"),
    (re.compile(r"\beye\s*/?\s*ear\s*drops?\b|\beye drops?\b|\bear drops?\b|\bnasal drops?\b|\boral drops?\b|\bdrops?\b", re.I), "Drops"),
    (re.compile(r"\binhalers?\b|\brotacaps?\b|\brespules?\b|\bnebuli[sz]er\b|\bnasal spray\b|\bspray\b", re.I), "Inhaler/Spray"),
    (re.compile(r"\bcreams?\b", re.I), "Cream"),
    (re.compile(r"\bointments?\b", re.I), "Ointment"),
    (re.compile(r"\bgels?\b", re.I), "Gel"),
    (re.compile(r"\blotions?\b|\bshampoos?\b|\bwash\b", re.I), "Lotion/Topical"),
    (re.compile(r"\bpowders?\b|\bsachets?\b|\bgranules?\b", re.I), "Powder/Sachet"),
    (re.compile(r"\bsuppositor(?:y|ies)\b|\bpessar(?:y|ies)\b", re.I), "Suppository"),
    (re.compile(r"\bgloves\b|\bsyringe\b|\bmask\b|\bbandage\b|\bgauze\b|\bcatheter\b|\bcannula\b|\bsuture\b|\bnapkin\b|\bcondom\b|\bneedle\b|\bkit\b|\bglucometer\b|\bthermometer\b|\bdiaper\b|\bdressing\b", re.I), "Surgical/Consumable"),
]

_NOISE_PHARM = re.compile(
    r"\b(?:I\.?P\.?|B\.?P\.?|U\.?S\.?P\.?|IP|BP|USP|Eq\.?\s*to|Film[\s\-]?coated|Uncoated|Enteric[\s\-]?coated|Gastro[\s\-]?resistant|Sustained[\s\-]?Release|Extended[\s\-]?Release|Modified[\s\-]?Release|Chewable|Dispersible|Tablets?|Capsules?|Injections?|Syrups?|Suspensions?|Solutions?|Ointments?|Creams?|Gels?|Drops?|Powders?|Inhalers?|Sprays?)\b",
    re.I,
)


def infer_dosage_form(product_name: str) -> str:
    for pat, form in _DOSAGE_PATTERNS:
        if pat.search(product_name):
            return form
    return "Other"


def extract_salt_composition(product_name: str) -> str:
    """Produce a clean chemical/salt string from official PMBI Generic Name."""
    s = _NOISE_PHARM.sub(" ", product_name)
    s = re.sub(r"\band\b", "+", s, flags=re.I)
    s = re.sub(r"\s+", " ", s).strip(" ,.-/")
    return s if len(s) >= 3 else product_name.strip()


def _normalize_key(text: str) -> str:
    """Normalize salt + strength for matching brand equivalents across naming styles."""
    s = (text or "").lower()
    s = re.sub(r"\b(?:ip|bp|usp|hcl|hydrochloride|sodium|potassium|besylate|maleate|succinate|tartrate|sulphate|sulfate|trihydrate|monohydrate|anhydrous|tablets?|capsules?|tab|cap|syrup|inj|injection|cream|gel|ointment|sr|er|xr)\b", " ", s)
    s = re.sub(r"(\d+(?:\.\d+)?)\s*(mg|mcg|g|ml|iu|%)", r"\1\2", s)
    s = re.sub(r"[^a-z0-9.+]+", " ", s)
    return " ".join(sorted(s.split()))


def _normalize_salt_only(text: str) -> str:
    """Salt words without numeric dosages for secondary matching."""
    k = _normalize_key(text)
    tokens = [t for t in k.split() if not re.match(r"^\d", t)]
    return " ".join(tokens)


def load_brand_seed() -> Tuple[Dict[str, str], Dict[str, str]]:
    """
    Build exact (salt+strength) and fallback (salt-only) lookup maps for
    brand_equivalents from brand_equivalents_seed.csv or current medicines.csv.
    """
    exact_map: Dict[str, str] = {}
    salt_map: Dict[str, List[str]] = {}

    sources = [p for p in (BRAND_SEED_CSV, MEDICINES_CSV) if os.path.exists(p)]
    if not sources:
        return exact_map, {}

    for src in sources:
        with open(src, newline="", encoding="utf-8") as f:
            for row in csv.DictReader(f):
                brands = (row.get("brand_equivalents") or "").strip()
                if not brands:
                    continue
                for field in (row.get("salt_composition", ""), row.get("product_name", "")):
                    k = _normalize_key(field)
                    if k and k not in exact_map:
                        exact_map[k] = brands
                    so = _normalize_salt_only(field)
                    if so:
                        salt_map.setdefault(so, []).append(brands)

    # Save seed file once from initial curated CSV so future syncs never lose brands
    if not os.path.exists(BRAND_SEED_CSV) and os.path.exists(MEDICINES_CSV):
        seed_rows = []
        with open(MEDICINES_CSV, newline="", encoding="utf-8") as f:
            for row in csv.DictReader(f):
                if (row.get("brand_equivalents") or "").strip():
                    seed_rows.append(row)
        if seed_rows:
            os.makedirs(DATA_DIR, exist_ok=True)
            with open(BRAND_SEED_CSV, "w", newline="", encoding="utf-8") as f:
                writer = csv.DictWriter(f, fieldnames=list(seed_rows[0].keys()))
                writer.writeheader()
                writer.writerows(seed_rows)

    merged_salt_map: Dict[str, str] = {}
    for so, brand_lists in salt_map.items():
        seen = []
        for bl in brand_lists:
            for b in bl.split(","):
                b = b.strip()
                if b and b not in seen:
                    seen.append(b)
        merged_salt_map[so] = ",".join(seen[:6])

    return exact_map, merged_salt_map


def sync_catalog(
    rebuild_db: bool = True,
    out_csv: Optional[str] = None,
    out_meta: Optional[str] = None,
    out_db: Optional[str] = None,
) -> Dict[str, object]:
    """
    Fetch live Jan Aushadhi catalog, merge categories + brand equivalents,
    write medicines.csv + sync_meta.json, and rebuild SQLite DB.
    """
    target_csv = out_csv or (os.path.join(RUNTIME_DATA_DIR, "medicines.csv") if IS_VERCEL else MEDICINES_CSV)
    target_meta = out_meta or (os.path.join(RUNTIME_DATA_DIR, "sync_meta.json") if IS_VERCEL else SYNC_META_JSON)
    target_db = out_db or (os.path.join(RUNTIME_DATA_DIR, "janaushadhi.db") if IS_VERCEL else os.path.join(BASE_DIR, "db", "janaushadhi.db"))

    os.makedirs(os.path.dirname(target_csv), exist_ok=True)
    os.makedirs(os.path.dirname(target_meta), exist_ok=True)
    exact_brands, salt_brands = load_brand_seed()

    source_used = ""
    warnings: List[str] = []
    products: List[Dict[str, str]] = []

    # 1. Try SarkariYojana for category map (and fallback dataset)
    sarkari_rows: List[Dict[str, str]] = []
    category_by_code: Dict[str, str] = {}
    try:
        sarkari_rows = fetch_sarkari_products()
        for r in sarkari_rows:
            if r["drug_code"] and r["category"]:
                category_by_code[r["drug_code"]] = r["category"]
    except Exception as e:
        warnings.append(f"SarkariYojana category fetch failed: {e}")

    # 2. Try PMBI official live portal first
    try:
        products = fetch_pmbi_products()
        source_used = "PMBI Official (pmbi.co.in)" + (" + SarkariYojana categories" if category_by_code else "")
    except Exception as e:
        warnings.append(f"PMBI fetch failed: {e}")
        if sarkari_rows:
            products = sarkari_rows
            source_used = "SarkariYojana Mirror (sarkariyojana.com)"
        else:
            # 3. Tertiary official PIB fallback
            products = fetch_pib_products()
            source_used = "PIB Official Annexure (pib.gov.in PRID=2224371)"

    # Deduplicate by drug_code while preserving order
    seen_codes = set()
    final_rows: List[Dict[str, str]] = []
    brands_matched = 0

    for item in products:
        code = item["drug_code"].strip()
        if code in seen_codes:
            continue
        seen_codes.add(code)

        name = item["product_name"].strip()
        salt = extract_salt_composition(name)
        form = infer_dosage_form(name)
        cat = item.get("category") or category_by_code.get(code) or ("Surgical & Consumables" if form == "Surgical/Consumable" else "General Medicine")

        # Match curated brand equivalents
        k_exact = _normalize_key(salt)
        k_name = _normalize_key(name)
        k_salt = _normalize_salt_only(salt)
        brands = exact_brands.get(k_exact) or exact_brands.get(k_name) or salt_brands.get(k_salt, "")
        if brands:
            brands_matched += 1

        final_rows.append({
            "drug_code": code,
            "product_name": name,
            "salt_composition": salt,
            "dosage_form": form,
            "unit_size": item.get("unit_size", ""),
            "mrp": item.get("mrp", "0.00"),
            "category": cat,
            "brand_equivalents": brands,
        })

    # Write atomically via temp file
    tmp_csv = target_csv + ".tmp"
    fieldnames = [
        "drug_code", "product_name", "salt_composition", "dosage_form",
        "unit_size", "mrp", "category", "brand_equivalents",
    ]
    with open(tmp_csv, "w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=fieldnames)
        writer.writeheader()
        writer.writerows(final_rows)
    os.replace(tmp_csv, target_csv)

    now = datetime.now(timezone.utc).astimezone()
    meta = {
        "source": source_used,
        "count": len(final_rows),
        "categories_enriched": sum(1 for r in final_rows if r["category"] not in ("General Medicine", "Surgical & Consumables")),
        "brands_matched": brands_matched,
        "data_date": now.strftime("%d %b %Y"),
        "synced_at": now.isoformat(timespec="seconds"),
        "warnings": warnings,
    }
    with open(target_meta, "w", encoding="utf-8") as f:
        json.dump(meta, f, indent=2)

    if rebuild_db:
        from setup_db import init_db
        init_db(db_path=target_db, medicines_csv=target_csv)

    return meta


if __name__ == "__main__":
    print("Syncing latest Jan Aushadhi medicines...")
    result = sync_catalog(rebuild_db=True)
    print(json.dumps(result, indent=2))
