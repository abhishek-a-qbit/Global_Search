"""Query understanding + grouped retrieval on top of Typesense."""
import contextvars
import functools
import itertools
import re
from urllib.parse import urlsplit

from config import ALIAS, BASE, SEMANTIC_MAX_DISTANCE, SEMANTIC_USE_CASES, make_client
from scripts.Textutil import norm
from scripts.documents import category_slug_candidates, path_id

MIN_CHARS = 2
MAX_SPLIT_TOKENS = 6
MAX_EXTRACT_TOKENS = 8
MAX_SPAN_TOKENS = 4
MAX_CANDIDATES = 10000      # words a prefix expands to; Typesense's default 4 drops rarer ones ('soc' -> no 'Socialflow')
LIST_ALL = True             # no exact/parent/dominant collapse: while typing, the board always lists every
                            # matching product, use case and comparison (continuity); only a clear
                            # two-product comparison still resolves
client = make_client(timeout_seconds=2)             # search-as-you-type: fail fast
bulk_client = make_client(timeout_seconds=30)       # ... except the full lists of an ambiguous query (many pages)
COLLECTION = contextvars.ContextVar("collection", default=ALIAS)   # per request: the alias, or a build to compare

SECTION_LABELS = {
    "products": "Products",
    "news": "News",
    "customer_story": "Customer stories",
    "alternatives": "Alternatives",
    "compare": "Comparisons",
    "category": "Categories",
    "industry": "Industries",
    "use_cases": "Use cases",
    "use_case": "Use cases",
}
PRODUCT_PAGE_TYPES = ("news", "customer_story", "alternatives", "use_cases")   # one page per product
VENDOR_PAGE_TYPES = ("news", "customer_story", "alternatives")                # ... also per vendor
USE_CASES_SHOWN = 10                                                            # names listed per product on '... use cases'
USE_CASES_PREVIEW = 5                                                           # ... on a plain product search
COMPARE_POOL = 249                                                              # a product's comparisons fetched (all but
#                                                                                 1 product's; + itself = Typesense's 250 max) ...
COMPARES_SHOWN = 5                                                              # ... and shown, same category first
USE_CASES_CAP = 6                                                               # any other use-case list (2 products: in total)
PAGE_SIZE = 50                                                                  # ambiguous lists: items per page (more on scroll)
COMPARE_CHUNK = 5                                                               # ... comparisons: of this many products per page
AMBIGUOUS_FOCUS = 5                                                             # candidates whose own pages are shown
TOPIC_TYPES = ("category", "industry")                             # matched by title
TOPIC_ALIASES = {        # extra names for categories / industries, keyed by normalized title
    "crm": ["customer relationship management"],
    "cpq": ["configure price quote"],
    "pos": ["point of sale"],
    "seo": ["search engine optimization"],
    "business intelligence": ["bi"],
    "public relations": ["pr"],
    "human resources": ["hr"],
    "information technology and services": ["it", "it services"],
    "digital experience platform": ["dxp"],
    "customer experience management": ["cx", "cxm"],
    "employee experience management": ["ex", "exm"],
    "e commerce platform": ["ecommerce"],
    "e commerce software": ["ecommerce"],
}
GENERIC_WORDS = {"software", "softwares", "tool", "tools", "platform", "platforms", "solution", "solutions",
                 "app", "apps", "system", "systems", "vendor", "vendors", "provider", "providers", "best", "top"}
INITIALS_SKIP = {"and", "or", "of"}
INITIALS_BLOCKLIST = {"its"}                     # real words: would hijack plain queries
HEAVY_FIELDS = "use_case_names,use_case_text,embedding,use_case_ids"


def use_case_search(nq: str, semantic: bool = SEMANTIC_USE_CASES) -> dict:
    """Use-case names by meaning only (pure vector search, closest first): 'companies visiting my
    site' -> 'Website visitor identification'; weak matches are cut off. Keyword search if disabled."""
    if semantic:
        return dict(q=nq, query_by="embedding", filter_by="type:=use_case", per_page=20,
                    vector_query=f"embedding:([], distance_threshold: {SEMANTIC_MAX_DISTANCE})")
    return dict(q=nq, query_by="title", filter_by="type:=use_case", prefix=True, num_typos=0,
                drop_tokens_threshold=0, max_candidates=MAX_CANDIDATES, prioritize_token_position=True,
                sort_by="_text_match(buckets: 3):desc,popularity:desc", per_page=20)


def is_use_case_name(nq: str) -> bool:
    """The whole query is a use-case name ('lead management automation for agencies')."""
    hits = msearch([dict(q=nq, query_by="title", filter_by="type:=use_case", prefix=False, num_typos=0,
                         drop_tokens_threshold=0, per_page=10)])[0]
    return any(norm(d["title"]) == nq for d in hits)


MAX_MULTI_SEARCH = 50                               # Typesense's limit_multi_searches default


def _perform(searches: list[dict], cl=client) -> list[dict]:
    results = []
    for i in range(0, len(searches), MAX_MULTI_SEARCH):   # long queries ('https://...') make more than 50
        response = cl.multi_search.perform({"searches": [{"collection": COLLECTION.get(), "exclude_fields": HEAVY_FIELDS, **s}
                                                             for s in searches[i:i + MAX_MULTI_SEARCH]]})   # long lists: fetched only when shown
        for res in response["results"]:
            if "error" in res:
                raise RuntimeError(res["error"])
        results += response["results"]
    return results


def msearch(searches: list[dict], cl=client) -> list[list[dict]]:
    return [[h["document"] for h in res["hits"]] for res in _perform(searches, cl)]


def msearch_all(search: dict) -> list[dict]:
    """Every hit of one search: page 1, then all other pages in one round trip."""
    first = _perform([{**search, "per_page": 250, "page": 1}], bulk_client)[0]
    docs = [h["document"] for h in first["hits"]]
    pages = [{**search, "per_page": 250, "page": i} for i in range(2, -(-first["found"] // 250) + 1)]
    for i in range(0, len(pages), 50):              # Typesense: at most 50 searches per multi_search
        docs += [d for batch in msearch(pages[i:i + 50], bulk_client) for d in batch]
    return docs


# ---- intent parsing ---------------------------------------------------------
INTENT_PHRASES = {
    "news": ["news", "press", "announcements"],
    "customer_story": ["story", "stories", "customer story", "customer stories",
                       "case study", "case studies"],
    "compare": ["compare", "comparison", "comparisons"],
    "alternatives": ["alternatives", "alternative", "competitors", "competitor"],
    "use_cases": ["use case", "use cases", "usecase", "usecases"],
    "category": ["category", "categories"],
}
PHRASE_INTENT = {ph: intent for intent, phrases in INTENT_PHRASES.items() for ph in phrases}
HARD_SEPS = {"vs", "versus", "v"}
SOFT_SEPS = {"and", "or", "with"}                    # only count as compare if both sides check out
COMPARE_LEADS = [("difference", "between"), ("differences", "between"),
                 ("compare",), ("comparing",), ("comparison",)]
FILLER = {"about", "for", "of", "on", "from", "by", "to", "the", "latest", "recent", "top", "best"}
NON_ENTITY_WORDS = HARD_SEPS | SOFT_SEPS | FILLER | {w for p in COMPARE_LEADS for w in p} | {"compared", "to"}


def match_intent(tail: str):
    if len(tail) < 2:
        return None
    for intent, phrases in INTENT_PHRASES.items():
        if any(ph.startswith(tail) for ph in phrases):     # prefix match => works while typing
            return intent
    return None


def _strip_filler(toks: list[str], lead: bool) -> list[str]:
    toks = list(toks)
    while toks and toks[0 if lead else -1] in FILLER:
        toks.pop(0 if lead else -1)
    return toks


def split_intent(toks: list[str]):
    """'news about 6sense' / '6sense latest ne' -> (intent, entity tokens)."""
    lead = _strip_filler(toks, True)
    for n in (2, 1):                                   # leading: whole words only
        if len(lead) > n and " ".join(lead[:n]) in PHRASE_INTENT:
            rest = _strip_filler(lead[n:], True)
            if rest:
                return PHRASE_INTENT[" ".join(lead[:n])], rest
    for n in (2, 1):                                   # trailing: prefix match on the word being typed
        if len(toks) > n:
            intent = match_intent(" ".join(toks[-n:]))
            rest = _strip_filler(toks[:-n], False)
            if intent and rest:
                return intent, rest
    return None, toks


def split_compare(toks: list[str]):
    """Returns (left, right, kind); kind is hard | soft | lead | None."""
    lead = False
    for phrase in COMPARE_LEADS:
        if tuple(toks[:len(phrase)]) == phrase and len(toks) > len(phrase):
            toks, lead = toks[len(phrase):], True
            break
    for i in range(1, len(toks)):
        t = toks[i]
        if t in HARD_SEPS:
            return toks[:i], toks[i + 1:], "hard"
        if t in SOFT_SEPS:
            return toks[:i], toks[i + 1:], "hard" if lead else "soft"
        if t == "compared" and i + 1 < len(toks) and toks[i + 1] in ("to", "with"):
            return toks[:i], toks[i + 2:], "hard"
    return toks, [], "lead" if lead else None


# ---- stage 1: resolve products ---------------------------------------------
TEXT_POOL, POPULAR_POOL = 20, 30


def _product_queries(nq: str, typos: int) -> list[dict]:
    """Best text matches + most popular matches: Typesense ranks a whole-word hit ('Zed Sales')
    above a prefix hit ('Salesforce'), so popular prefix matches need their own pool."""
    base = dict(q=nq, query_by="product_names", filter_by="type:=product", prefix=True,
                num_typos=typos, drop_tokens_threshold=0, max_candidates=MAX_CANDIDATES)
    return [
        dict(base, prioritize_exact_match=True, prioritize_token_position=True,
             sort_by="_text_match(buckets: 3):desc,name_len:asc,popularity:desc", per_page=TEXT_POOL),
        dict(base, sort_by="popularity:desc", per_page=POPULAR_POOL),
    ]


def _all_product_hits(nq: str) -> list[dict]:
    """Every product the text matches (prefix, no typos): the list shown while it is ambiguous."""
    return rank_products(nq, msearch_all(dict(q=nq, query_by="product_names", filter_by="type:=product",
                                              prefix=True, num_typos=0, drop_tokens_threshold=0,
                                              max_candidates=MAX_CANDIDATES, sort_by="popularity:desc")))


def match_tier(name: str, nq: str) -> int:
    """3 exact name, 2 name starts with the query, 1 a later word does, 0 other (typos, scattered words)."""
    if name == nq:
        return 3
    if name.startswith(nq):
        return 2
    return 1 if f" {nq}" in f" {name}" else 0


def rank_products(nq: str, hits: list[dict]) -> list[dict]:
    """Match tier, then popularity, then shorter name: pure popularity order within a tier."""
    hits = sorted(_dedupe(hits), key=lambda h: (-match_tier(norm(h["product_names"][0]), nq),
                                                -h["popularity"], h["name_len"]))
    return hits


def resolve_products(texts) -> dict[str, list[dict]]:
    """Ranked product hits for many texts in one round trip (+1 for the typo fallback)."""
    def run_pools(ts, typos):
        res = iter(msearch([s for t in ts for s in _product_queries(t, typos)]))
        return {t: rank_products(t, next(res) + next(res)) for t in ts}

    texts = [t for t in dict.fromkeys(texts) if len(t) >= MIN_CHARS]
    found = run_pools(texts, 0)
    found.update(run_pools([t for t in texts if not found[t] and len(t) >= 4], 2))   # typos only when nothing matches
    return found


def pick_anchor(text: str, hits: list[dict]):
    """Returns (doc, rule). Rules: exact | parent | dominant | ambiguous | none. Expects ranked hits."""
    nq = norm(text)
    if not hits:
        return None, "none"
    names = [norm(h["product_names"][0]) for h in hits]
    for h, n in zip(hits, names):                  # 1. exact name
        if n == nq:
            return h, "exact"
    starts = [n for n in names if n.startswith(nq)]
    group = starts or names
    if len(group) > 1:                             # 2. "parent": a name every other match extends ('Demandbase One')
        for h, n in sorted(zip(hits, names), key=lambda x: len(x[1])):
            if n in group and all(g.split()[:len(n.split())] == n.split() for g in group):
                return h, "parent"
        qw = nq.split()                            # ... or every prefix match is '<query> ...' ('salesforce'): its top product,
        if starts and all(n.split()[:len(qw)] == qw for n in names if match_tier(n, nq) >= 2):
            tops = [h for h, n in zip(hits, names) if n.startswith(nq)]   # a brand with several products ('adobe')
            if tops[0]["popularity"] >= 3 * max((h["popularity"] for h in tops[1:]), default=1):   # is ambiguous unless one dominates
                return hits[0], "parent"
    if len(nq) >= 3 and match_tier(names[0], nq) != 1:   # 3. clear popularity winner (not a later-word match like 'crm' -> 'C3 CRM')
        p0 = hits[0]["popularity"]
        p1 = max((h["popularity"] for h in hits[1:]), default=0)
        if len(hits) == 1 or p0 >= 3 * max(p1, 1):
            return hits[0], "dominant"
    return None, "ambiguous"                       # 4. show a product list only


RULE_RANK = {"exact": 3, "parent": 2, "dominant": 1}


# ---- interpretation ---------------------------------------------------------
def _other_name(d: dict, aid: int) -> str:
    ids = d["product_ids"]
    k = ids.index(aid) if aid in ids else 0
    return norm(d["product_names"][1 - k]) if len(d["product_names"]) > 1 else ""


def _compare_candidates(toks: list[str]):
    """Yields (group, left, right, kind). group 0 = explicit compare, 2 = bare pair."""
    left, right, kind = split_compare(toks)
    if kind in ("hard", "soft"):
        yield 0, " ".join(left), " ".join(right), kind
        return
    if kind == "lead" or len(toks) <= MAX_SPLIT_TOKENS:
        group = 0 if kind == "lead" else 2
        if len(left) <= MAX_SPLIT_TOKENS:
            for i in range(1, len(left)):
                yield group, " ".join(left[:i]), " ".join(left[i:]), "bare"


def interpret(nq: str) -> dict:
    toks = nq.split()
    _, _, ckind = split_compare(toks)
    intent, rest = split_intent(toks) if ckind is None else (None, toks)
    pairs = list(_compare_candidates(toks)) if intent is None else []
    lead_entity = " ".join(split_compare(toks)[0]) if ckind == "lead" else None

    found = resolve_products(
        [nq, " ".join(rest)] + [t for _, l, r, _ in pairs for t in (l, r)] + ([lead_entity] if lead_entity else [])
    )

    def anchor(text):
        hits = found.get(text, [])
        return (*pick_anchor(text, hits), hits)

    a0, r0, hits0 = anchor(nq)
    plain = {"intent": None, "anchor": a0, "rule": r0, "hits": hits0}
    bare_intent = {"anchor": None, "rule": "none", "hits": hits0, "scope": None}   # scope None: across all products
    if r0 != "exact" and nq in PHRASE_INTENT:      # 'news', 'case studies': the intent alone
        return {"intent": PHRASE_INTENT[nq], **bare_intent}
    if r0 == "exact" or any(norm(h["product_names"][0]).startswith(nq) for h in hits0):
        return plain                                # the whole query is (the start of) a real product name
    if len(nq) >= 4 and match_intent(nq):           # 'alternat' while typing, if no product starts that way
        return {"intent": match_intent(nq), **bare_intent}

    def evaluate(pairs):
        """Compare candidates: anchor on a confident side, the other side filters its comparisons."""
        cands = []
        for group, ltext, rtext, kind in pairs:
            (la, lr, lh), (ra, rr, rh) = anchor(ltext), (anchor(rtext) if rtext else (None, "none", []))
            if lr not in RULE_RANK and rr in RULE_RANK:
                (la, lr, lh), (ra, rr, rh), ltext, rtext = (ra, rr, rh), (la, lr, lh), rtext, ltext
            if lr not in RULE_RANK:
                continue
            if ra and ra["id"] == la["id"]:
                ra, rr = None, "none"
            if rr == "ambiguous" and rh:             # 'hubspot vs salesforce': compare against its top product
                ra = rh[0]                           # but keep showing the ambiguous side's candidates
            cands.append({"group": group, "kind": kind, "anchor": la, "rule": lr, "hits": lh, "e2": rtext,
                          "b": ra if rr in RULE_RANK or ra else None, "b_rule": rr, "e2_hits": rh})

        def partner_search(q, pid):
            return dict(q=q, query_by="product_names", prefix=True, num_typos=0,
                        filter_by=f"type:=compare && product_ids:={pid}", per_page=50)

        searches = []
        for c in cands:
            c["e2q"] = norm(c["b"]["product_names"][0]) if c["b"] and c["b_rule"] in RULE_RANK else c["e2"]
            if c["e2q"]:
                searches.append(partner_search(c["e2q"], c["anchor"]["product_ids"][0]))
            if c["b"]:                              # ... and the other way round: 'hubspot vs salesforce'
                searches.append(partner_search(norm(c["anchor"]["product_names"][0]), c["b"]["product_ids"][0]))
        partner_results = iter(msearch(searches))
        prefix = lambda c: "^" if c["kind"] == "bare" else r"(^| )"
        for c in cands:
            c["pair"], c["partners"] = [], []
            if not c["e2q"]:
                continue
            aid = c["anchor"]["product_ids"][0]
            bid = c["b"]["product_ids"][0] if c["b"] else None
            pat = re.compile(prefix(c) + re.escape(c["e2q"]))
            for d in next(partner_results):
                if bid is not None and bid in d["product_ids"]:
                    c["pair"].append(d)
                elif pat.search(_other_name(d, aid)):
                    c["partners"].append(d)
            if c["b"]:
                pat = re.compile(prefix(c) + re.escape(norm(c["anchor"]["product_names"][0])))
                c["partners"] = _dedupe(c["partners"] + [d for d in next(partner_results)
                                                         if aid not in d["product_ids"] and pat.search(_other_name(d, bid))])
        return cands

    def extract_products(ext_toks):
        """Up to 2 product mentions anywhere in the query, skipping unmatched words; an
        'ambiguous' span is a weak mention: not anchorable, but its hits still get shown."""
        spans = [(i, j) for i in range(len(ext_toks))
                 for j in range(i + 1, min(len(ext_toks), i + MAX_SPAN_TOKENS) + 1)]
        texts = [" ".join(ext_toks[i:j]) for i, j in spans]
        found.update(resolve_products([t for t in texts if t not in found]))
        ext_rank = {**RULE_RANK, "ambiguous": 0}
        scored = sorted(((j - i, ext_rank[anchor(t)[1]], -i, i, j, t) for (i, j), t in zip(spans, texts)
                         if anchor(t)[1] in ext_rank), reverse=True)    # longer span, stronger rule first
        chosen = []
        for *_, i, j, t in scored:
            mid = anchor(t)                    # dedupe by anchor doc, or the ambiguous span's top hit
            if all(j <= ci or i >= cj for ci, cj, _ in chosen) \
                    and all((mid[0] or mid[2][0])["id"] != (anchor(ct)[0] or anchor(ct)[2][0])["id"]
                            for _, _, ct in chosen):
                chosen.append((i, j, t))
            if len(chosen) == 2:
                break
        return [t for _, _, t in sorted(chosen)]

    cands = evaluate(pairs)

    def valid(c):
        if c["kind"] == "hard":
            return True
        if not c["e2"]:
            return c["kind"] == "soft"              # 'canva and' while the second name is being typed
        return bool(c["pair"] or c["partners"] or c["b"])

    def score(c):
        return (bool(c["pair"]), RULE_RANK[c["rule"]] + RULE_RANK.get(c["b_rule"], 0), len(c["partners"]))

    def compare_result(c, intent=None):
        """Two products: compare intent only if asked for or a comparison page exists; otherwise
        ('demandbase outreach' without a page) both products' own pages lead."""
        has_page = bool(c["pair"] or c["partners"])
        return {"intent": intent or ("compare" if c["group"] == 0 or has_page else None),
                "anchor": c["anchor"], "rule": c["rule"], "hits": c["hits"],
                "anchor2": c["b"], "e2": c["e2"], "e2_hits": c["e2_hits"],
                "pair": c["pair"], "partners": c["partners"]}

    explicit = [c for c in cands if c["group"] == 0 and valid(c)]
    if explicit:
        return compare_result(max(explicit, key=score))
    if intent:
        a, r, h = anchor(" ".join(rest))
        if a:
            return {"intent": intent, "anchor": a, "rule": r, "hits": h}
    bare = [c for c in cands if c["group"] == 2 and valid(c)]
    if bare:
        return compare_result(max(bare, key=score))
    if lead_entity:
        a, r, h = anchor(lead_entity)
        if a:
            return {"intent": "compare", "anchor": a, "rule": r, "hits": h}

    # Last resort: 'algolia xqyz landingi' / 'landingi xqzw' -> find the product names among unmatched words.
    ext_toks = [t for t in rest if t not in NON_ENTITY_WORDS]
    if 2 <= len(ext_toks) <= MAX_EXTRACT_TOKENS and not is_use_case_name(nq):   # a use case: not product mentions
        mentions = extract_products(ext_toks)
        if len(mentions) == 2:
            c = evaluate([(3, mentions[0], mentions[1], "bare")])
            if c:                                   # 'outreach demandbase news': news of both products
                return compare_result(c[0], intent if ckind is None else None)
            h1, h2 = anchor(mentions[0])[2], anchor(mentions[1])[2]
            hits = _dedupe([d for pair in zip(h1, h2) for d in pair] + h1 + h2)
            if hits:                                # neither side confident: offer both sides' candidates
                return {"intent": intent if ckind is None else "compare", "anchor": None,
                        "rule": "ambiguous", "hits": hits,
                        "scope": [d["product_ids"][0] for d in hits]}
        if len(mentions) == 1:
            a, r, h = anchor(mentions[0])
            if r in ("exact", "parent"):
                return {"intent": intent if ckind is None else "compare", "anchor": a, "rule": r, "hits": h}
            if r == "ambiguous":                    # one fuzzy mention: offer its product candidates
                return {"intent": intent if ckind is None else "compare", "anchor": None,
                        "rule": r, "hits": h, "entity": mentions[0],
                        "scope": [d["product_ids"][0] for d in h]}

    if intent and not hits0:                        # 'news cr': no confident product yet, list candidates
        a, r, h = anchor(" ".join(rest))            # ... and lead with their intent pages
        return {"intent": intent, "anchor": None, "rule": r, "hits": h,
                "scope": [d["product_ids"][0] for d in h], "entity": " ".join(rest)}
    return plain


# ---- stage 2: grouped results ----------------------------------------------
def _item(d: dict) -> dict:
    it = {"title": d["title"], "path": d["path"], "url": BASE + d["path"], "type": d["type"]}
    if d["type"] == "product" and d.get("product_ids"):
        it["pid"] = d["product_ids"][0]
    return it


def _dedupe(docs):
    return list({d["id"]: d for d in docs}.values())


def _key_ordered(docs: list[dict], key_pids: list[int]) -> list[dict]:
    """'X vs Y' rewritten with the key product on the left: the product the user means
    (the one searched for or whose page they're on), when it's the right side of a pair."""
    if not key_pids:
        return docs
    out = []
    for d in docs:
        pair, names = d.get("product_ids", []), d.get("product_names", [])
        keys = [k for k in key_pids if k in pair]
        if d.get("type") == "compare" and len(pair) == len(names) == 2 and keys and pair.index(keys[0]) == 1:
            d = {**d, "title": f"{names[1]} vs {names[0]}",       # ids/names flipped along, so a later
                 "product_ids": [pair[1], pair[0]], "product_names": [names[1], names[0]]}   # pass can re-flip
        out.append(d)
    return out


def _same_category_compares(anchor: dict, docs: list[dict]) -> list[dict]:
    """A product's comparisons with products shown in a category (not 'Leandata', none linked),
    of its own category if any ('6sense': ABM tools, not Sendoso's marketing automation ones)."""
    if not docs:
        return docs
    aid = anchor["product_ids"][0]
    other = {d["id"]: next((p for p in d["product_ids"] if p != aid), aid) for d in docs}
    ids = ",".join(map(str, {aid, *other.values()}))
    recs, prods = msearch([dict(q="*", filter_by=f"type:={t} && product_ids:[{ids}]", per_page=COMPARE_POOL + 1,
                                include_fields=f"product_ids,{f}")
                           for t, f in (("record", "category_link"), ("product", "category_id"))])
    main = {r["product_ids"][0]: category_slug_candidates(r["category_link"])[0] if r.get("category_link") else None
            for r in recs}
    shown = {p["product_ids"][0] for p in prods if p.get("category_id")}
    docs = [d for d in docs if other[d["id"]] in shown]
    same = [d for d in docs if main.get(aid) and main.get(other[d["id"]]) == main[aid]]
    return same or docs


def _drop_focus_pages(got: dict, focus: list, intent) -> list:
    """Removes the top candidates' own pages (not the intent's, listed for every candidate); returns no focus."""
    if focus:
        for kind in PRODUCT_PAGE_TYPES:
            if kind != intent:
                got.pop(kind, None)
    return []


PAGE_TITLE_SUFFIX = {"news": "news", "customer_story": "customer stories", "alternatives": "alternatives",
                     "use_cases": "use cases"}


def _vendor_of(d: dict, kind: str, product_name: str) -> bool:
    """A vendor-level page ('Demandbase News', no product) whose vendor name starts the product name."""
    vendor = norm(d["title"]).removesuffix(PAGE_TITLE_SUFFIX[kind]).strip()
    return not d["product_ids"] and bool(vendor) and f"{product_name} ".startswith(f"{vendor} ")


@functools.cache
def topic_aliases(collection: str = ALIAS) -> dict[str, list[dict]]:
    """alias -> category/industry docs. Aliases: title initials ('abm') + TOPIC_ALIASES."""
    docs, page = [], 1
    while True:
        batch = msearch([dict(q="*", filter_by=f"type:[{','.join(TOPIC_TYPES)}]", per_page=250, page=page)])[0]
        docs += batch
        if len(batch) < 250:
            break
        page += 1
    out = {}
    for d in docs:
        title = norm(d["title"])
        words = [w for w in title.split() if w not in INITIALS_SKIP]
        initials = "".join(w[0] for w in words)
        names = list(TOPIC_ALIASES.get(title, []))
        if len(words) > 1 and len(initials) >= 3 and initials not in INITIALS_BLOCKLIST:
            names.append(initials)
        for name in names:
            out.setdefault(name, []).append(d)
    return out


def topic_alias_hits(nq: str):
    """(exact, inner, partial) alias matches: the whole query, a phrase inside it ('abm software'),
    or a multi-word alias being typed ('customer rel'). Inner skips 2-letter aliases ('it', 'pr')."""
    aliases = topic_aliases(COLLECTION.get())
    toks = nq.split()
    spans = [" ".join(toks[i:j]) for i in range(len(toks))
             for j in range(i + 1, min(len(toks), i + MAX_SPAN_TOKENS) + 1)]
    inner = [d for s in spans if s != nq and len(s) >= 3 for d in aliases.get(s, [])]
    partial = [d for a, ds in aliases.items() if " " in nq and a != nq and a.startswith(nq) for d in ds]
    return aliases.get(nq, []), inner, partial


def run(q: str, semantic: bool | None = None, collection: str | None = None,
        context_url: str | None = None, context_pid: int | None = None) -> dict:
    """collection: search this collection instead of the alias (side-by-side comparison of builds).
    context_url: the page the search is made from (see resolve_context); its results are boosted,
    never filtered. context_pid: a product page, by product id."""
    token = COLLECTION.set(collection or ALIAS)
    try:
        return _run(q, semantic, resolve_context(context_url, context_pid))
    finally:
        COLLECTION.reset(token)


# ---- page context: searching from a product, compare or category page -------------------
CONTEXT_COMPARE_LEADS = HARD_SEPS | {"compare", "comparing", "compared", "against", "with"}
CATEGORY_MEMBERS = 250                          # a category's most popular products: its context
PANEL_ORDER = ["category", "use_cases", "news", "customer_story", "alternatives", "compare"]
NO_HEAVY = {"exclude_fields": "use_case_text,embedding,use_case_ids"}


def resolve_context(url: str | None = None, pid: int | None = None) -> dict | None:
    """The page a search is made from, by its URL (or a product id):
      /products/<slug>-x-<id>[/news|/customer-story|/alternatives]   product
      /compare/<a>-vs-<b>/<id>/<id>                                    compare (both products)
      /categories/<slug>                                               category (its most popular products)
    -> {"kind", "path", "name", "products": [(product doc, its use-case ids)], "category", "members"};
    None for other pages and unknown products / categories."""
    if url:
        path = urlsplit(url.strip()).path.rstrip("/")
        parts = path.strip("/").split("/")
        if parts[0] == "categories" and len(parts) == 2:
            return _category_context(path)
        if parts[0] == "products" and len(parts) >= 2 and (m := re.search(r"-x-(\d+)$", parts[1])):
            pids = [int(m.group(1))]
        elif parts[0] == "compare" and len(parts) >= 3 and parts[-1].isdigit() and parts[-2].isdigit():
            pids = list(dict.fromkeys([int(parts[-2]), int(parts[-1])]))
        else:
            return None
    elif pid is not None:
        path, pids = None, [pid]
    else:
        return None
    res = msearch([s for i in pids for s in (
        dict(q="*", filter_by=f"type:=product && product_ids:={i}", per_page=1),
        dict(q="*", filter_by=f"type:=use_cases && product_ids:={i}", per_page=1,
             include_fields="use_case_ids", exclude_fields="embedding,use_case_text"))])
    products = [(res[2 * k][0], res[2 * k + 1][0].get("use_case_ids", []) if res[2 * k + 1] else [])
                for k in range(len(pids)) if res[2 * k]]
    if not products:
        return None
    return {"kind": "compare" if len(products) == 2 else "product", "path": path or products[0][0]["path"],
            "name": " vs ".join(d["title"] for d, _ in products), "products": products,
            "category": None, "members": []}


def _category_context(path: str) -> dict | None:
    cat = msearch([dict(q="*", filter_by=f"id:=`{path_id('category', path)}`", per_page=1)])[0]
    if not cat:
        return None
    members = msearch([dict(q="*", filter_by=f"type:=product && category_id:=`{cat[0]['id']}`",
                            sort_by="popularity:desc", per_page=CATEGORY_MEMBERS)])[0]
    return {"kind": "category", "path": path, "name": cat[0]["title"], "products": [],
            "category": cat[0], "members": members}


def _context_info(ctx) -> dict | None:
    if not ctx:
        return None
    return {"kind": ctx["kind"], "url": BASE + ctx["path"], "name": ctx["name"],
            "pids": [d["product_ids"][0] for d, _ in ctx["products"]]}


def _member_ids(ctx) -> list[int]:
    return [d["product_ids"][0] for d in ctx["members"]]


def _members_search(kind: str, ids: list[int]) -> dict:
    """A category's products' pages of one type, most popular first."""
    return dict(q="*", filter_by=f"type:={kind} && product_ids:[{','.join(map(str, ids))}]",
                sort_by="popularity:desc", per_page=PAGE_SIZE, **(NO_HEAVY if kind == "use_cases" else {}))


COMPARE_MEMBERS = 40     # members whose in-category comparisons are fetched: one search each (<= 50 per request)


def _within_searches(ids: list[int]) -> list[dict]:
    """Comparisons inside a category: for each top member, its comparisons with another member
    (Typesense cannot filter 'both products in a set' in one search)."""
    return [dict(q="*", filter_by=f"type:=compare && product_ids:={pid} && "
                                  f"product_ids:[{','.join(str(i) for i in ids if i != pid)}]",
                 sort_by="popularity:desc", per_page=10) for pid in ids[:COMPARE_MEMBERS] if len(ids) > 1]


def _merge_within(results: list[list[dict]]) -> list[dict]:
    return sorted(_dedupe(d for r in results for d in r), key=lambda d: -d["popularity"])


def _use_case_links(docs: list[dict]) -> list[dict]:
    """Products' use-case list docs -> one link per name, taking turns across products."""
    lists = [[{"id": f"{d['id']}-{k}", "path": d["path"], "type": "use_case", "title": name}
              for k, name in enumerate(d.get("use_case_names", []))] for d in docs]
    return _by_title([x for row in itertools.zip_longest(*lists) for x in row if x])


def _context_panels(q: str, ctx) -> dict:
    """Empty query: the page's own panels. A product: as on hover; a comparison: both products'
    (taking turns, the page itself first); a category: its top products and their pages."""
    if ctx["kind"] == "category":
        prods, ids = ctx["members"][:PAGE_SIZE], _member_ids(ctx)
        kinds = ["use_case", "news", "customer_story", "alternatives"]
        res = msearch([_members_search(k, ids) for k in kinds] + _within_searches(ids)) if ids else []
        got = {"category": [ctx["category"]], **dict(zip(kinds, res)),
               "compare": _merge_within(res[len(kinds):])[:PAGE_SIZE]}
        sections = [{"key": k, "label": SECTION_LABELS[k], "items": [_item(d) for d in got[k]]}
                    for k in ["category", *kinds, "compare"] if got.get(k)]
    else:
        prods = [d for d, _ in ctx["products"]]
        panels = [{s["key"]: s["items"] for s in product_panels(d["product_ids"][0])["sections"]} for d in prods]
        sections = []
        for k in PANEL_ORDER:
            first = {}
            for x in (x for row in itertools.zip_longest(*(pl.get(k, []) for pl in panels)) for x in row if x):
                first.setdefault(norm(x["title"]) if k == "use_cases" else x["url"], x)
            if first:
                sections.append({"key": k, "label": SECTION_LABELS[k], "items": list(first.values())})
    prods = [d for d in prods if d.get("path") != ctx["path"]]   # never list the page itself
    sections = [dict(s, items=[x for x in s["items"] if x["path"] != ctx["path"]]) for s in sections]
    return {"query": q, "rule": "context", "intent": None,
            "anchor": prods[0]["title"] if prods and ctx["kind"] != "category" else None,
            "anchor2": prods[1]["title"] if ctx["kind"] == "compare" else None,
            "category_exact": ctx["name"] if ctx["kind"] == "category" else None,
            "use_cases_semantic": False, "context": _context_info(ctx),
            "sections": ([{"key": "products", "label": SECTION_LABELS["products"],
                           "items": [_item(d) for d in prods]}] if prods else [])
                        + [s for s in sections if s["items"]]}


def _run(q: str, semantic: bool | None = None, ctx=None) -> dict:
    semantic = SEMANTIC_USE_CASES if semantic is None else semantic
    nq = norm(q)
    if len(nq) < MIN_CHARS:
        if ctx:
            return _context_panels(q, ctx)
        return {"query": q, "rule": "too_short", "anchor": None, "anchor2": None, "intent": None, "sections": []}

    force_compare = False
    if ctx and ctx["kind"] != "category" and nq.split()[0] in CONTEXT_COMPARE_LEADS:
        # 'vs demandbase' on the 6sense page: 6sense vs Demandbase
        rest = " ".join(_strip_filler(nq.split()[1:], True))
        if len(rest) >= MIN_CHARS:
            nq, force_compare = rest, True

    p = interpret(nq)
    bare = bool(p["intent"]) and not p.get("anchor") and not p.get("scope") and not p.get("entity")   # 'news'
    anchor, b, hits = p["anchor"], p.get("anchor2"), p["hits"]
    if LIST_ALL and anchor and not p.get("pair") and not p.get("partners"):   # keep the candidate list
        anchor, b = None, None
        p = {k: v for k, v in p.items() if k not in ("e2", "e2_hits", "pair", "partners")}
        p["rule"] = "ambiguous"
        if p.get("intent"):                        # intent pages of the candidates, not the most popular overall
            p["scope"] = list(dict.fromkeys(h["product_ids"][0] for h in hits if h.get("product_ids")))

    searches, keys = [], []
    focus = ([anchor] + ([b] if b else [])) if anchor else \
        hits[:AMBIGUOUS_FOCUS] if p["rule"] == "ambiguous" else []   # whose own pages are shown
    for i, prod in enumerate(focus):                # group info for both products / the top candidates
        for kind in PRODUCT_PAGE_TYPES:
            listed = not anchor and kind == p["intent"]                    # 'news cr': the intent search lists them
            if listed and kind not in VENDOR_PAGE_TYPES:
                continue                                                    # ... but vendor pages have no product_ids
            if not listed:
                names = kind == "use_cases"                                # its use-case names: listed as links
                searches.append(dict(q="*", filter_by=f"type:={kind} && product_ids:={prod['product_ids'][0]}",
                                     per_page=1, **({"exclude_fields": "use_case_text,embedding,use_case_ids"}
                                                    if names else {})))
                keys.append(f"{kind}_{i}")
            if kind in VENDOR_PAGE_TYPES:
                searches.append(dict(q=norm(prod["product_names"][0]).split()[0], query_by="title",
                                     filter_by=f"type:={kind}", num_typos=0, prefix=False, per_page=10))
                keys.append(f"{kind}_vendor_{i}")
    if anchor:
        aid = anchor["product_ids"][0]
        if not p.get("e2") or not (b or p["pair"] or p["partners"]):   # nothing matched the 2nd side: show anchor's
            searches.append(dict(q="*", filter_by=f"type:=compare && product_ids:={aid}",
                                 sort_by="popularity:desc", per_page=COMPARE_POOL))   # same category: below
            keys.append("compare")
        elif b and not p["pair"]:                   # both products known, no page for the pair
            for pid, key in ((aid, "compare_a"), (b["product_ids"][0], "compare_b")):
                searches.append(dict(q="*", filter_by=f"type:=compare && product_ids:={pid}",
                                     sort_by="popularity:desc", per_page=COMPARE_POOL))   # filtered like 'compare'
                keys.append(key)
    elif p["intent"]:                               # intent, no confident product: candidates' pages, else the most popular
        scope, entity = p.get("scope"), p.get("entity")
        if scope or not entity:
            searches.append(dict(q="*", filter_by=f"type:={p['intent']}" + (
                f" && product_ids:[{','.join(map(str, scope))}]" if scope else ""),
                sort_by="popularity:desc", per_page=PAGE_SIZE if bare else 50 if scope else 5,
                **({"exclude_fields": "use_case_text,embedding,use_case_ids"} if p["intent"] == "use_cases" else {})))
            keys.append(p["intent"])
        if entity:                                  # pages not tied to one product, e.g. '/vendors/salesforce/news'
            searches.append(dict(q=entity, query_by="title", filter_by=f"type:={p['intent']}", prefix=True,
                                 num_typos=0, sort_by="_text_match(buckets: 3):desc,popularity:desc", per_page=10))
            keys.append("intent_titles")
    amb_ids = []
    all_text = (p.get("entity") or nq) if not anchor and p["rule"] == "ambiguous" \
        and ("scope" not in p or p.get("entity")) else None   # one text, still ambiguous: every match is listed
    all_prods = (_all_product_hits(all_text) or hits) if all_text else []
    cmp_text = all_text if "compare" not in keys else None
    if not anchor and p["rule"] == "ambiguous" and "compare" not in keys and not cmp_text:
        amb_ids = [h["product_ids"][0] for h in hits[:5] if h.get("product_ids")]   # the candidates' comparisons
        for pid in amb_ids:                        # one search each: mixed below, not one product dominating
            searches.append(dict(q="*", filter_by=f"type:=compare && product_ids:={pid}",
                                 sort_by="popularity:desc", per_page=10))
            keys.append(f"compare_{pid}")
    if not anchor and (not p["intent"] or p["intent"] == "compare"):
        topic_q = nq                                     # confident product: its own category is enough
    elif not anchor and p["intent"] not in TOPIC_TYPES:   # 'usecase crm': the entity's categories / industries too
        topic_q = p.get("entity")
    else:
        topic_q = None
    short = bool(topic_q) and len(topic_q) < 3      # 'cr': a wider pool, re-ranked below (title starts with it first)
    if topic_q:
        for kind in TOPIC_TYPES:
            searches.append(dict(q=topic_q, query_by="title", filter_by=f"type:={kind}",
                                 prefix=True, num_typos=0, per_page=10 if short else 2,
                                 **({"sort_by": "_text_match:desc,name_len:asc"} if short else {}),
                                 **({"drop_tokens_threshold": 0} if p["intent"] else {})))
            keys.append(kind)
    multi = len(nq.split()) >= 2                    # 'rev' while ambiguous: every use case it starts, paged
    uc_kw = p["intent"] in (None, "compare") and not b and (
        not anchor and p["rule"] == "ambiguous" or multi and p["rule"] not in ("exact", "parent"))
    if uc_kw:
        searches.append({**use_case_search(nq, False), "per_page": PAGE_SIZE})
        keys.append("use_case")                     # 'lead management automation': a use-case name
        if semantic and multi:                      # ... and, additionally, the closest meanings
            searches.append(use_case_search(nq, True))
            keys.append("use_case_sem")
    cmp_pids = [h["product_ids"][0] for h in all_prods] if cmp_text else         ([h["product_ids"][0] for h in hits if h.get("product_ids")]
         if p.get("intent") and not anchor and p["rule"] == "ambiguous" else [])   # intent: the candidates' comparisons
    if cmp_pids:                                    # how many comparisons all the matching products have
        searches.append(dict(q="*", filter_by=f"type:=compare && product_ids:[{','.join(map(str, cmp_pids))}]",
                             per_page=1, include_fields="id"))
        keys.append("compare_count")
    results = _perform(searches)
    got = {k: [h["document"] for h in r["hits"]] for k, r in zip(keys, results)}
    found = {k: r["found"] for k, r in zip(keys, results)}
    got.pop("compare_count", None)
    paging = {}                                     # ambiguous lists: page 1 now, the rest on scroll (/api/more)
    if uc_kw:
        paging["use_case"] = {"total": found["use_case"],
                              "next": {"kind": "use_case", "q": nq, "page": 2} if found["use_case"] > PAGE_SIZE else None}
    if cmp_pids:                                    # in the product list's order, most popular first per product
        got["compare"] = compare_chunk(cmp_pids[:COMPARE_CHUNK])
        paging["compare"] = {"total": found["compare_count"],
                             "next": {"kind": "compare", "offset": COMPARE_CHUNK} if len(cmp_pids) > COMPARE_CHUNK else None}
    if p.get("intent") and not p.get("anchor") and not p.get("scope") and not p.get("entity") \
            and found.get(p["intent"], 0) > PAGE_SIZE:    # bare 'news': the rest loads on scroll (/api/more?kind=page)
        paging[p["intent"]] = {"total": found[p["intent"]],
                               "next": {"kind": "page", "type": p["intent"], "page": 2}}
    if anchor and got.get("compare"):
        got["compare"] = _same_category_compares(anchor, got["compare"])[:COMPARES_SHOWN]
    for key, prod in (("compare_a", anchor), ("compare_b", b)):
        if key in got:
            got[key] = _same_category_compares(prod, got[key])[:3]
    if amb_ids:                                     # ambiguous: one comparison per candidate, taking turns
        by_pid = {h["product_ids"][0]: h for h in hits[:5]}
        lists = [_same_category_compares(by_pid[pid], got.pop(f"compare_{pid}", [])) for pid in amb_ids]
        items = [d for row in itertools.zip_longest(*lists) for d in row if d]
        first = {}
        for d in items:
            first.setdefault(d["id"], d)
        got["compare"] = list(first.values())[:COMPARES_SHOWN]
    uc_sem = got.pop("use_case_sem", [])
    if short:
        for kind in TOPIC_TYPES:
            got[kind] = sorted(got.get(kind, []), key=lambda d: -match_tier(norm(d["title"]), topic_q))[:2]
    if not anchor and p["intent"] and p.get("entity"):   # keep the candidates' ranking: 'news cr' -> Crayon News first
        rank = {pid: i for i, pid in enumerate(p["scope"])}
        scoped = sorted(got.get(p["intent"], []), key=lambda d: min(
            rank.get(pid, len(rank)) for pid in d["product_ids"]))
        got[p["intent"]] = sorted(_dedupe(scoped + got.pop("intent_titles")),
                                  key=lambda d: -match_tier(norm(d["title"]), p["entity"]))[:5]
    for kind in PRODUCT_PAGE_TYPES:
        for i, prod in enumerate(focus):
            own, vendor = got.pop(f"{kind}_{i}", []), got.pop(f"{kind}_vendor_{i}", [])
            if not own:                             # no page of its own: 'Demandbase One' -> Demandbase News
                own = [d for d in vendor if _vendor_of(d, kind, norm(prod["product_names"][0]))][:1]
            got[kind] = _dedupe(got.get(kind, []) + own)[:5]   # two candidates may share a vendor page
    if got.get("use_cases"):                        # the top candidates' use-case names, as links to their pages
        lists = [[{"id": f"{d['id']}-{k}", "path": d["path"], "type": "use_case", "title": name,
                   "url": BASE + d["path"]} for k, name in enumerate(d.get("use_case_names", []))]
                 for d in got.get("use_cases", [])]
        items = [x for row in itertools.zip_longest(*lists) for x in row if x]   # taking turns across products
        if len(lists) > 1:                          # one per name
            first = {}
            for x in items:
                first.setdefault(norm(x["title"]), x)
            items = list(first.values())
        got["use_cases"] = items
    kw = got.get("use_case", [])                   # keyword hits in Typesense order, paged like the products
    sem = uc_sem                                    # closest meaning first, as returned
    seen, uc = set(), []
    for d in kw + sem:                              # keyword hits, then semantic ones; one per name
        if norm(d["title"]) not in seen:
            seen.add(norm(d["title"]))
            uc.append(d)
    got["use_case"] = uc
    if uc:                                          # use cases matching the query win over a product's own
        got.pop("use_cases", None)
    sem_titles = {norm(d["title"]) for d in sem}
    if any(norm(d["title"]) == nq for d in uc):     # the query is a use-case name
        if not anchor and p["intent"] == "compare":    # 'customer engagement and retention': not 2 products
            got.pop("compare", None)
            p = {**p, "intent": None}
        if not anchor:                              # the use case is the answer: drop the candidates' pages
            focus = _drop_focus_pages(got, focus, p["intent"])
    alias_exact, alias_inner, alias_partial = topic_alias_hits(nq)
    if not anchor:                                  # 'abm xyz': nothing else matched, the abbreviation leads
        alias_exact = alias_exact + alias_inner
    for kind in TOPIC_TYPES:                        # abbreviations / full forms: 'abm' -> Account Based Marketing
        exact = _dedupe(d for d in alias_exact + alias_inner if d["type"] == kind)
        partial = [d for d in alias_partial if d["type"] == kind]
        if exact or partial:
            got[kind] = _dedupe(exact + got.get(kind, []) + partial)[:max(2, len(exact))]
    alias_ids = {d["id"] for d in alias_exact}
    if not anchor and any(norm(c["title"]) == nq or c["id"] in alias_ids for kind in TOPIC_TYPES for c in got.get(kind, [])):
        focus = _drop_focus_pages(got, focus, p["intent"])   # 'crm', 'banking': the topic is the answer
    prod_cats = [{"id": d["category_id"], "title": d["category_title"], "path": d["category_path"], "type": "category"}
                 for d in focus if d.get("category_id")]
    if prod_cats:                                   # the product's category (in a comparison: both, if different);
        got["category"] = _dedupe(prod_cats + got.get("category", []) if anchor   # the candidates': after the
                                  else got.get("category", []) + prod_cats)       # categories matching the query
    if not anchor and p["intent"] == "compare" and any(norm(c["title"]) == nq for kind in TOPIC_TYPES for c in got.get(kind, [])):
        got.pop("compare", None)                    # 'collaboration and productivity': a category name, not 2 products
        p = {**p, "intent": None}

    if p.get("e2") and (b or p["pair"] or p["partners"]):
        if p["pair"] or not b:
            got["compare"] = (p["pair"] + p["partners"])[:5]
        else:
            got["compare"] = _dedupe(p["partners"] + got.pop("compare_a") + got.pop("compare_b"))[:6]   # 'salesforce
            # vs hubspot': no HubSpot page, but HubSpot CRM vs Salesforce CRM first

    if b:
        prods = [anchor, b]
    elif anchor:
        # exact / parent: the anchor is the answer. dominant: also its closest alternatives.
        # unmatched 2nd side of a comparison: its candidates too
        prods = ([anchor] + [h for h in hits if h["id"] != anchor["id"]])[:1 if p["rule"] in ("exact", "parent") else 3]
        if p.get("e2"):                             # 2nd side unmatched/ambiguous: offer its candidates
            seen = {h["id"] for h in prods}
            prods += [h for h in p.get("e2_hits", []) if h["id"] not in seen][:5]
    else:
        prods = all_prods or (hits if p["rule"] == "ambiguous" else hits[:5])   # ambiguous: every product it matches
    if p.get("intent") and not p.get("anchor") and not p.get("scope") and not p.get("entity"):
        # bare intent ('news'): the product list shows every product the text matches, paged on scroll
        pres = _perform([dict(q=nq, query_by="product_names", filter_by="type:=product", prefix=True,
                              num_typos=0, drop_tokens_threshold=0, max_candidates=MAX_CANDIDATES,
                              sort_by="popularity:desc", per_page=PAGE_SIZE, page=1)], bulk_client)[0]
        prods = [h["document"] for h in pres["hits"]]
        if pres["found"] > PAGE_SIZE:
            paging["products"] = {"total": pres["found"],
                                  "next": {"kind": "page", "type": "product", "q": nq, "page": 2}}
    core = " ".join(t for t in nq.split() if t not in GENERIC_WORDS)   # 'crm software' -> 'crm'
    core_ids = {d["id"] for d in topic_aliases(COLLECTION.get()).get(core, [])}
    topic_cats = [] if anchor else [c for c in got.get("category", [])
                                    if norm(c["title"]) in (nq, core) or c["id"] in alias_ids | core_ids]
    if topic_cats:                                  # 'crm', 'abm': the category's products first, most popular first
        members = msearch([dict(q="*", filter_by="type:=product && category_id:[" + ",".join(
            f"`{c['id']}`" for c in topic_cats) + "]", sort_by="popularity:desc", per_page=CATEGORY_MEMBERS)])[0]
        prods = _dedupe(members + prods)
    if ctx:
        prods = _boost_context(ctx, nq, p, got, prods, bare, semantic and len(nq.split()) >= 2)
        if force_compare:
            p = {**p, "intent": "compare"}
    sections = {"products": prods, **got}
    key_pids = list(dict.fromkeys(d["product_ids"][0]
                                  for d in [c for c, _ in (ctx or {}).get("products", [])]     # the page's own
                                           + [x for x in (anchor, b) if x] + prods             # products lead 'vs'
                                  if d.get("product_ids")))
    if sections.get("compare"):                     # the product the user means is 'X' in 'X vs Y'
        sections["compare"] = _key_ordered(sections["compare"], key_pids)
    if ctx:                                         # never list the page the search is made from
        sections = {k: [d for d in v if d.get("path") != ctx["path"]] for k, v in sections.items()}

    order = ["products", "category", *PRODUCT_PAGE_TYPES, "compare", "industry", "use_case"]
    if p["intent"]:
        order.remove(p["intent"])
        order.insert(0, p["intent"])
    for kind in TOPIC_TYPES:                        # an exact category/industry name goes first
        if any(norm(c["title"]) == nq or c["id"] in alias_ids for c in got.get(kind, [])):
            order.remove(kind)
            order.insert(0, kind)
    category_exact = next((c["title"] for c in got.get("category", []) if norm(c["title"]) == nq), None)

    return {
        "query": q,
        "rule": p["rule"],
        "intent": p["intent"],
        "anchor": anchor["title"] if anchor else None,
        "anchor2": b["title"] if b else None,
        "category_exact": category_exact,          # a category named exactly as the query
        "use_cases_semantic": any(norm(d["title"]) in sem_titles for d in uc),   # some use cases matched by meaning, not words
        "context": _context_info(ctx),
        "sections": [
            {"key": k, "label": SECTION_LABELS[k], "items": [_item(d) for d in sections[k]], **paging.get(k, {})}
            for k in order if sections.get(k)
        ],
    }


def _boost_context(ctx, nq: str, p: dict, got: dict, prods: list[dict], bare: bool, sem: bool) -> list[dict]:
    """Searching from a page: its own results first, the global ones kept below. Returns the product list."""
    return (_boost_category if ctx["kind"] == "category" else _boost_products)(ctx, nq, p, got, prods, bare, sem)


def _boost_products(ctx, nq: str, p: dict, got: dict, prods: list[dict], bare: bool, sem: bool) -> list[dict]:
    """A product page (one product) or a compare page (both):
    - bare intent ('news'): their news / stories / alternatives / use cases / comparisons first
    - other products shown: '<context> vs <product>' comparisons first (implicit comparison)
    - their own use cases matching the query first (keyword, and by meaning when semantic)"""
    cprods = [d for d, _ in ctx["products"]]
    cpids = [d["product_ids"][0] for d in cprods]
    intent = p["intent"]
    searches, keys = [], []
    if bare:
        for i, cprod in enumerate(cprods):
            pid, cname = cprod["product_ids"][0], norm(cprod["product_names"][0])
            if intent in PRODUCT_PAGE_TYPES:
                searches.append(dict(q="*", filter_by=f"type:={intent} && product_ids:={pid}", per_page=1,
                                     **(NO_HEAVY if intent == "use_cases" else {})))
                keys.append(f"own_{i}")
            if intent in VENDOR_PAGE_TYPES:
                searches.append(dict(q=cname.split()[0], query_by="title", filter_by=f"type:={intent}",
                                     num_typos=0, prefix=False, per_page=10))
                keys.append(f"vendor_{i}")
            if intent == "compare":
                searches.append(dict(q="*", filter_by=f"type:=compare && product_ids:={pid}",
                                     sort_by="popularity:desc", per_page=COMPARE_POOL))
                keys.append(f"own_{i}")
    others = [d["product_ids"][0] for d in prods
              if d.get("type") == "product" and d["product_ids"][0] not in cpids][:AMBIGUOUS_FOCUS]
    if not bare and others and intent in (None, "compare") and not p.get("pair"):
        searches.append(dict(q="*", filter_by=f"type:=compare && product_ids:[{','.join(map(str, cpids))}] && "
                                              f"product_ids:[{','.join(map(str, others))}]", per_page=20))
        keys.append("pairs")
    owner = {u: d["path"] for d, ids in reversed(ctx["products"]) for u in ids}   # use case -> (first) owner's page
    if not bare and owner and len(nq) >= 3:
        own_ucs = f"type:=use_case && id:[{','.join(f'`use_case-{u}`' for u in owner)}]"
        searches.append({**use_case_search(nq, False), "filter_by": own_ucs})
        keys.append("uc")
        if sem:
            searches.append({**use_case_search(nq, True), "filter_by": own_ucs})
            keys.append("uc_sem")
    res = dict(zip(keys, msearch(searches))) if searches else {}

    if bare:
        lists = []
        for i, cprod in enumerate(cprods):
            own, cname = res.get(f"own_{i}", []), norm(cprod["product_names"][0])
            if intent == "compare":
                own = _dedupe(_same_category_compares(cprod, own) + own)
            elif intent in VENDOR_PAGE_TYPES and not own:   # no page of its own: the vendor's
                own = [d for d in res.get(f"vendor_{i}", []) if _vendor_of(d, intent, cname)][:1]
            elif intent == "category" and cprod.get("category_id"):
                own = [{"id": cprod["category_id"], "title": cprod["category_title"],
                        "path": cprod["category_path"], "type": "category"}]
            lists.append(own)
        if intent == "use_cases":
            got[intent] = _by_title(_use_case_links([d for own in lists for d in own]) + got.get(intent, []))
        else:                                      # both products' pages taking turns; a compare page's own pair first
            own = [d for row in itertools.zip_longest(*lists) for d in row if d]
            own.sort(key=lambda d: d.get("path") != ctx["path"])
            got[intent] = _dedupe(own + got.get(intent, []))
        return _dedupe(cprods + prods)

    if pairs := res.get("pairs"):                  # implicit comparison, in the product list's order
        rank = {pid: i for i, pid in enumerate(others)}
        pairs.sort(key=lambda d: min(rank.get(i, len(rank)) for i in d["product_ids"] if i not in cpids))
        got["compare"] = _dedupe(pairs + got.get("compare", []))
    if own_uc := res.get("uc", []) + res.get("uc_sem", []):   # their own use cases, linked to the owner's page
        got["use_case"] = _by_title([dict(d, path=f"{owner[d['id'].removeprefix('use_case-')]}#use-cases")
                                     for d in own_uc] + got.get("use_case", []))
        got.pop("use_cases", None)
    return prods


def _boost_category(ctx, nq: str, p: dict, got: dict, prods: list[dict], bare: bool, sem: bool) -> list[dict]:
    """A category page, through its most popular products:
    - bare intent ('news'): its products' news / stories / ... first; 'compare': pairs inside the category
    - products matching the query: the ones in this category first
    - use cases matching the query: those of its products first"""
    cat, ids, intent = ctx["category"], _member_ids(ctx), p["intent"]
    if not ids:
        return prods
    searches, keys = [], []
    if bare and intent in PRODUCT_PAGE_TYPES:
        searches.append(_members_search(intent, ids))
        keys.append("own")
    within = _within_searches(ids) if bare and intent == "compare" else []
    if not bare and not p.get("anchor2"):          # not while comparing two named products
        searches.append(dict(q=nq, query_by="product_names", filter_by=f"type:=product && category_id:=`{cat['id']}`",
                             prefix=True, num_typos=0, drop_tokens_threshold=0, max_candidates=MAX_CANDIDATES,
                             per_page=PAGE_SIZE))
        keys.append("prods")
    if not bare and len(nq) >= 3:
        own_ucs = f"type:=use_case && product_ids:[{','.join(map(str, ids))}]"
        searches.append({**use_case_search(nq, False), "filter_by": own_ucs})
        keys.append("uc")
        if sem:
            searches.append({**use_case_search(nq, True), "filter_by": own_ucs})
            keys.append("uc_sem")
    found = msearch(searches + within) if searches or within else []
    res = dict(zip(keys, found))

    if bare:
        own = res.get("own", [])
        if intent == "compare":
            own = _merge_within(found[len(searches):])
        elif intent == "use_cases":
            own = _use_case_links(own)
        elif intent == "category":
            own = [cat]
        got[intent] = _by_title(own + got.get(intent, [])) if intent == "use_cases" \
            else _dedupe(own + got.get(intent, []))
        return _dedupe(ctx["members"][:PAGE_SIZE] + prods)
    if in_cat := rank_products(nq, res.get("prods", [])):
        prods = _dedupe(in_cat + prods)
    if own_uc := res.get("uc", []) + res.get("uc_sem", []):
        got["use_case"] = _by_title(own_uc + got.get("use_case", []))
        got.pop("use_cases", None)
    return prods


def _by_title(docs: list[dict]) -> list[dict]:
    """The first doc of each (normalized) title, in order."""
    first = {}
    for d in docs:
        first.setdefault(norm(d["title"]), d)
    return list(first.values())


def compare_chunk(pids: list[int]) -> list[dict]:
    """The comparisons of these products, in their order (most popular first per product)."""
    if not pids:
        return []
    rank = {pid: i for i, pid in enumerate(pids)}
    docs = msearch_all(dict(q="*", filter_by=f"type:=compare && product_ids:[{','.join(map(str, pids))}]",
                            sort_by="popularity:desc"))
    return _key_ordered(sorted(docs, key=lambda d: min(rank.get(i, len(rank)) for i in d["product_ids"])),
                        list(pids))                 # the product whose list it is stays on the left of 'vs'


PAGE_TYPES = ("news", "customer_story", "alternatives", "use_cases", "compare", "category", "industry")


def more(kind: str, q: str = "", page: int = 2, pids: list[int] = (), ptype: str = "") -> dict:
    """The next page of an ambiguous query's list: use cases by page, comparisons by products,
    or (kind 'page') the next page of a bare intent's section ('news', 'compare', ...)."""
    if kind == "page":
        if ptype == "product":                     # bare intent: every product the text matches
            if not q:
                raise ValueError("page type 'product' needs q")
            s = dict(q=q, query_by="product_names", filter_by="type:=product", prefix=True, num_typos=0,
                     drop_tokens_threshold=0, max_candidates=MAX_CANDIDATES, sort_by="popularity:desc",
                     per_page=PAGE_SIZE, page=page)
        elif ptype in PAGE_TYPES:
            kw = {"exclude_fields": "use_case_text,embedding,use_case_ids"} if ptype == "use_cases" else {}
            s = dict(q="*", filter_by=f"type:={ptype}", sort_by="popularity:desc", per_page=PAGE_SIZE,
                     page=page, **kw)
        else:
            raise ValueError(f"Unknown page type: {ptype}")
        res = _perform([s], bulk_client)[0]
        docs = [h["document"] for h in res["hits"]]
        if ptype == "use_cases":                     # same shape as _run's use-case links
            items, seen = [], set()
            for d in docs:
                for k, name in enumerate(d.get("use_case_names", [])):
                    if norm(name) not in seen:
                        seen.add(norm(name))
                        items.append({"id": f"{d['id']}-{k}", "path": d["path"], "type": "use_case",
                                      "title": name, "url": BASE + d["path"]})
        else:
            items = [_item(d) for d in docs]
        nxt = {"kind": "page", "type": ptype, "page": page + 1, **({"q": q} if ptype == "product" else {})}
        return {"items": items, "next": nxt if page * PAGE_SIZE < res["found"] else None}
    if kind == "use_case":
        res = _perform([{**use_case_search(norm(q), False), "per_page": PAGE_SIZE, "page": page}], bulk_client)[0]
        return {"items": [_item(h["document"]) for h in res["hits"]],
                "next": {"kind": "use_case", "q": q, "page": page + 1} if page * PAGE_SIZE < res["found"] else None}
    return {"items": [_item(d) for d in compare_chunk(list(pids))]}


def _all_docs(filter_by: str, **kw) -> list[dict]:
    """Every doc matching filter_by."""
    return msearch_all(dict(q="*", filter_by=filter_by, **kw))


def product_panels(pid: int) -> dict:
    """Everything the UI shows for one product on hover: its category, use cases and pages
    (news, customer stories, alternatives, comparisons). Raises KeyError when unknown."""
    prods = msearch([dict(q="*", filter_by=f"type:=product && product_ids:={pid}", per_page=1)])[0]
    if not prods:
        raise KeyError(pid)
    d = prods[0]
    got = {}
    for kind in ("news", "customer_story", "alternatives", "use_cases"):
        kw = {"exclude_fields": "use_case_text,embedding,use_case_ids"} if kind == "use_cases" else {}
        got[kind] = _all_docs(f"type:={kind} && product_ids:={pid}", **kw)
        if kind in VENDOR_PAGE_TYPES:                        # vendor-level pages, like _run
            vendor = msearch([dict(q=norm(d["product_names"][0]).split()[0], query_by="title",
                                   filter_by=f"type:={kind}", num_typos=0, prefix=False, per_page=250)])[0]
            got[kind] = _dedupe(got[kind] + [v for v in vendor
                                            if _vendor_of(v, kind, norm(d["product_names"][0]))])
    compares = _all_docs(f"type:=compare && product_ids:={pid}", sort_by="popularity:desc")
    same = _same_category_compares(d, compares)     # same category first, then all the others
    got["compare"] = _key_ordered(_dedupe(same + compares), [pid])   # the product itself on the left of 'vs'
    names = got.pop("use_cases")
    got["use_cases"] = [{"id": f"{u['id']}-{k}", "path": u["path"], "type": "use_case", "title": name}
                        for u in names for k, name in enumerate(u.get("use_case_names", []))]
    cat = [{"id": d["category_id"], "title": d["category_title"], "path": d["category_path"],
            "type": "category"}] if d.get("category_id") else []
    sections = {"category": cat, **got}
    order = ["category", "use_cases", "news", "customer_story", "alternatives", "compare"]
    return {
        "pid": pid,
        "name": d["title"],
        "sections": [
            {"key": k, "label": SECTION_LABELS[k], "items": [_item(x) for x in sections[k]]}
            for k in order if sections.get(k)
        ],
    }
