"""News shown on the product page ('#news') for products without a news page.

A product with news (prod.json 'news_count' >= 1; a vendor-level count) but no news page of its own
('/products/<slug>/news', from the sitemap) nor of its vendor ('/vendors/<vendor>/news', matched by
name as search does) shows its news in a section of the product page. Each such product gets a news
line '/products/<slug>-x-<id>#news' in the source file. The source's existing '#news' lines are
replaced, so a re-run after prod.json changes adds and removes as needed.

  python -m scripts.section_news [--dry-run]
Then 'python -m scripts.source sync' updates the index."""
import gzip
import json
import sys

from config import SOURCE_URL
from scripts.Textutil import norm
from scripts.documents import page_owner
from scripts.source import ROOT, _path, read_source

PROD_JSON = ROOT / "prod.json"


def is_section(d: dict) -> bool:
    return d["type"] == "news" and "#" in d["url"]


def section_news_lines(lines: list[dict], prod: dict) -> list[dict]:
    news = [d for d in lines if d["type"] == "news" and not is_section(d)]
    dedicated = {d["product_id"] for d in news if d.get("product_id") is not None}
    vendors = {v for d in news if d.get("product_id") is None and (v := page_owner(_path(d["url"])))}

    def has_vendor_page(name: str) -> bool:          # as search._vendor_of: the vendor name starts the product's
        return any(f"{norm(name)} ".startswith(f"{v} ") for v in vendors)

    out = []
    for d in lines:
        if d["type"] != "product" or not d.get("url") or d["id"] in dedicated:
            continue
        count = prod.get(f"CFProdCode-{d['id']}", {}).get("news_count") or 0
        if count >= 1 and not has_vendor_page(d["name"]):
            out.append({"type": "news", "url": d["url"].rstrip("/") + "#news", "product_id": d["id"]})
    return out


def write_source(lines: list[dict], target: str) -> None:
    out = ROOT / target
    opener = gzip.open if out.suffix == ".gz" else open
    with opener(out, "wt", encoding="utf-8", newline="\n") as f:
        for line in lines:
            f.write(json.dumps(line, ensure_ascii=False, separators=(",", ":")) + "\n")


def main(argv: list[str]) -> None:
    prod = json.loads(PROD_JSON.read_text(encoding="utf-8"))
    lines = [json.loads(s) for s in read_source(SOURCE_URL) if s.strip()]
    new = section_news_lines(lines, prod)
    old, now = {d["url"] for d in lines if is_section(d)}, {d["url"] for d in new}
    print(f"'#news' lines: {len(now)} ({len(now - old)} added, {len(old - now)} removed); e.g. {sorted(now)[:2]}")
    if "--dry-run" in argv or old == now:
        return
    merged = [d for d in lines if not is_section(d)] + new
    for target in dict.fromkeys([SOURCE_URL, "data/catalog.jsonl.gz", "data/catalog.jsonl"]):
        if target == SOURCE_URL or (ROOT / target).exists():   # the zipped and unzipped copies in step
            write_source(merged, target)
            print(f"Wrote {len(merged)} lines to {target}")


if __name__ == "__main__":
    main(sys.argv[1:])
