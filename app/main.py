import time
from pathlib import Path
from typing import Literal

import httpx
from fastapi import FastAPI, HTTPException, Query
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles
from typesense.exceptions import ObjectNotFound, TypesenseClientError

from app.catalog_api import router as catalog_router
from config import ALIAS, CATALOG_API, CORS_ORIGINS
from scripts import catalog, search

app = FastAPI(title="Cuspera global search")
app.add_middleware(CORSMiddleware, allow_origins=CORS_ORIGINS, allow_methods=["GET"], allow_headers=["*"])
if CATALOG_API:
    app.include_router(catalog_router)

for _exc, _status in ((catalog.NotFound, 404), (catalog.Conflict, 409), (ValueError, 422)):
    app.add_exception_handler(_exc, lambda request, e, status=_status: JSONResponse({"detail": str(e)}, status))


@app.get("/api/health")
def health():
    try:
        healthy = search.client.operations.is_healthy()
    except TypesenseClientError as e:
        raise HTTPException(503, f"Typesense unreachable: {e}")
    if not healthy:
        raise HTTPException(503, "Typesense is not healthy")
    return {"api": "ok", "typesense": {"ok": True}}


@app.get("/api/product/{pid}")
def api_product(pid: int):
    """One product's panels for the UI: category, use cases, news, stories, alternatives, comparisons."""
    try:
        return search.product_panels(pid)
    except KeyError:
        raise HTTPException(404, f"Product not found: {pid}")
    except (TypesenseClientError, RuntimeError, httpx.HTTPError) as e:   # httpx: timeouts, connection errors
        raise HTTPException(503, f"Typesense error: {e}")


@app.get("/api/more")
def api_more(kind: Literal["use_case", "compare", "page"],
             q: str = Query("", max_length=200, description="use_case: the query"),
             page: int = Query(2, ge=2, le=1000, description="use_case / page: the page"),
             pids: str = Query("", max_length=1000, pattern=r"^(\d+(,\d+){0,49})?$",
                               description="compare: the products (comma-separated, in list order)"),
             type: str = Query("", description="page: the section type (news, customer_story, "
                                               "alternatives, use_cases, compare, category, industry)")):
    """The next page of an ambiguous search's use cases or comparisons, or of a bare
    intent's section (the board loads it on scroll)."""
    try:
        return search.more(kind, q, page, [int(x) for x in pids.split(",") if x], ptype=type)
    except (TypesenseClientError, RuntimeError, httpx.HTTPError) as e:
        raise HTTPException(503, f"Typesense error: {e}")


@app.get("/api/collections")
def api_collections():
    """The index builds (newest first) and the one search uses; any can be searched with ?collection=."""
    builds = sorted((c for c in search.client.collections.retrieve() if c["name"].startswith(f"{ALIAS}_build_")),
                    key=lambda c: c["name"], reverse=True)
    try:
        live = search.client.aliases[ALIAS].retrieve()["collection_name"]
    except ObjectNotFound:
        live = None
    return {"alias": ALIAS, "live": live,
            "collections": [{"name": c["name"], "documents": c["num_documents"], "created_at": c["created_at"],
                             "live": c["name"] == live} for c in builds]}


@app.get("/api/search")
def api_search(q: str = Query("", max_length=200),
               semantic: bool | None = Query(None, description="Override semantic use-case search "
                                              "for this request (0/1); default: the server's setting"),
               collection: str | None = Query(None, pattern=rf"^{ALIAS}_build_\d+$",
                                              description="Search this build instead of the live one "
                                                          "(see /api/collections)"),
               context_url: str | None = Query(None, max_length=1000, description="The page the search is "
                                               "made from: a product page (or its news / customer-story / "
                                               "alternatives page), a compare page or a category page. Its "
                                               "results come first, and an empty query shows its panels "
                                               "(other or unknown pages are ignored)"),
               context_pid: int | None = Query(None, ge=0, description="Shortcut for a product page, by "
                                               "product id (context_url wins if both are given)")):
    t0 = time.perf_counter()
    try:
        result = search.run(q, semantic, collection, context_url, context_pid)
    except (TypesenseClientError, RuntimeError, httpx.HTTPError) as e:   # httpx: timeouts, connection errors
        if collection and collection not in {c["name"] for c in api_collections()["collections"]}:
            raise HTTPException(404, f"Collection not found: {collection}")
        if _index_missing():
            raise HTTPException(503, "Search index is still loading (a minute or two after a cold start)")
        raise HTTPException(503, f"Typesense error: {e}")
    result["took_ms"] = round((time.perf_counter() - t0) * 1000, 1)
    return result


def _index_missing() -> bool:
    try:
        search.client.aliases[ALIAS].retrieve()
        return False
    except ObjectNotFound:
        return True
    except TypesenseClientError:
        return False


app.mount("/", StaticFiles(directory=Path(__file__).parent.parent / "frontend", html=True), name="frontend")
