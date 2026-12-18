"""يجلب المنتجات من قوقل شوبنق (SerpApi) ويكتب data.json و state.json."""
import hashlib, json, os, re, sys, urllib.error, urllib.parse, urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(os.environ.get("RADAR_ROOT") or Path(__file__).resolve().parent.parent)
ENDPOINT = os.environ.get("SERPAPI_ENDPOINT", "https://serpapi.com/search.json")
MAX_SEARCHES = 6  # لكل تحديث: 6 × 31 = 186 من أصل 250 بالشهر
KEEP_DAYS = 7     # يبقى المنتج معروض هالمدة بعد آخر مرة انلقى
RIYADH = timezone(timedelta(hours=3))


def read(name, default):
    path = ROOT / name
    return json.loads(path.read_text("utf-8")) if path.exists() else default


def write(name, value):
    (ROOT / name).write_text(json.dumps(value, ensure_ascii=False, indent=1) + "\n", "utf-8")


def search(query, cfg, key):
    params = {"engine": "google_shopping", "q": query, "gl": cfg.get("country", "sa"),
              "hl": cfg.get("language", "ar"), "api_key": key}
    try:
        with urllib.request.urlopen(ENDPOINT + "?" + urllib.parse.urlencode(params), timeout=60) as r:
            body = json.load(r)
    except urllib.error.HTTPError as e:
        try:
            detail = json.load(e).get("error", "")
        except Exception:
            detail = ""
        raise RuntimeError(f"{e.code} {detail}".replace(key, "***").strip()) from None
    except Exception as e:
        raise RuntimeError(type(e).__name__) from None
    results = body.get("shopping_results") or []
    if body.get("error") and not results and "any results" not in body["error"]:
        raise RuntimeError(body["error"].replace(key, "***"))
    return results


def matches(word, store):
    word = word.lower()
    start = r"(?<!\w)" if re.match(r"\w", word) else ""
    return re.search(start + re.escape(word) + r"(?!\w)", store.lower())


def pick_site(store, sites):
    # أطول كلمة مطابقة تفوز: «desertcart» تغلب «.sa»
    hits = [(len(m), s) for s in sites for m in s.get("match", []) if m and matches(m, store)]
    if hits:
        site = max(hits, key=lambda h: h[0])[1]
        # المواقع اللي مصدرها غير قوقل شوبنق نتجاهل نتائجها هنا
        return site if site["source"] == "google_shopping" else None
    return next((s for s in sites if s.get("catch_all")), None)


def product_id(store, title):
    return hashlib.sha1(f"{store}|{title}".lower().encode()).hexdigest()[:12]


def currency(text):
    text = text or ""
    if "$" in text or "USD" in text:
        return "USD"
    for code in ("AED", "EUR", "GBP"):
        if code in text:
            return code
    return "SAR"


def http(url):
    return url if str(url or "").startswith(("https://", "http://")) else ""


def main():
    key = os.environ.get("SERPAPI_KEY", "").strip()
    if not key:
        print("::warning::SERPAPI_KEY غير مضاف في أسرار المستودع")
        return 0 if os.environ.get("GITHUB_EVENT_NAME") == "schedule" else 1

    cfg, old = read("config.json", {}), read("data.json", {})
    state = read("state.json", {"next": 0, "queries": [], "first_seen": {}})
    now = datetime.now(RIYADH)
    today = now.date().isoformat()
    cutoff = (now.date() - timedelta(days=KEEP_DAYS)).isoformat()
    cats, sites = cfg["categories"], cfg["sites"]

    # نوزع البحث بين الأقسام، ونكمل من حيث وقف التحديث السابق
    depth = max((len(c.get("queries", [])) for c in cats), default=0)
    plan = [(c["id"], c["queries"][i]) for i in range(depth) for c in cats if i < len(c.get("queries", []))]
    if not plan:
        print("::error::ما فيه كلمات بحث في config.json")
        return 1
    start, count = state["next"] % len(plan), min(MAX_SEARCHES, len(plan))
    todo = [plan[(start + i) % len(plan)] for i in range(count)]

    found, errors, done = {}, [], 0
    for cat, query in todo:
        try:
            results = search(query, cfg, key)
        except RuntimeError as e:
            errors.append(f"قوقل شوبنق «{query}»: {e}")
            continue
        done += 1
        tag = f"{cat}|{query}"
        baseline = tag not in state["queries"]  # أول مرة نبحث بهالكلمة: أساس مقارنة، مو «جديد»
        if baseline:
            state["queries"].append(tag)
        for r in results:
            title, store = (r.get("title") or "").strip(), (r.get("source") or "").strip()
            url = http(r.get("link")) or http(r.get("product_link"))
            site = pick_site(store, sites)
            if not (title and url and site):
                continue
            pid = product_id(store, title)
            if pid in found:
                continue
            is_new = pid not in state["first_seen"] and not baseline
            found[pid] = {
                "id": pid, "category": cat, "site": site["id"], "title": title, "url": url,
                "image": http(r.get("thumbnail")), "price": r.get("extracted_price"),
                "currency": currency(r.get("price")), "store": store, "verified": None, "orders": None,
                "reviews": r.get("reviews"), "rating": r.get("rating"),
                "first_seen": state["first_seen"].setdefault(pid, today), "last_seen": today,
                "is_new": is_new, "alibaba": None}

    if not done:
        print("::error::فشلت كل عمليات البحث: " + " | ".join(errors))
        return 1

    cat_ids, site_ids = {c["id"] for c in cats}, {s["id"] for s in sites}
    for p in old.get("products", []):
        if p["id"] not in found and p.get("last_seen", "") >= cutoff and p["category"] in cat_ids and p["site"] in site_ids:
            found[p["id"]] = {**p, "is_new": False}

    off = [s["name"] for s in sites if s["source"] != "google_shopping"]
    if off:
        errors.append("غير مفعّل حاليًا: " + "، ".join(off))
    products = list(found.values())
    by_cat = {}
    for c in cats:
        items = [p for p in products if p["category"] == c["id"]]
        by_cat[c["id"]] = {"total": len(items), "new": sum(p["is_new"] for p in items),
                           "cheapest": min((p["price"] for p in items if p["price"]), default=None), "top_orders": None}
    state["next"] = (start + count) % len(plan)
    write("data.json", {
        "updated_at": now.isoformat(timespec="seconds"), "previous_update": old.get("updated_at"),
        "first_run": not old.get("updated_at"),
        "categories": [{"id": c["id"], "name": c["name"]} for c in cats],
        "sites": [{"id": s["id"], "name": s["name"]} for s in sites],
        "summary": {"new_total": sum(p["is_new"] for p in products), "by_category": by_cat},
        "products": products, "errors": errors})
    write("state.json", state)
    print(f"تم: {done} بحث، {len(products)} منتج")
    return 0


if __name__ == "__main__":
    sys.exit(main())
