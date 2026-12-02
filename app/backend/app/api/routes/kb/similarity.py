"""
KB similarity API — related sources, clusters and coverage gaps.

GET /api/kb/similarity/status                              — is there a persisted run, and what is in it
GET /api/kb/similarity/clusters?level=document             — clusters with titles, sizes, central members
GET /api/kb/similarity/clusters/{level}/{cluster}/members  — members of one cluster (paginated)
GET /api/kb/similarity/elements?level=document&search=     — elements that can be asked about (paginated)
GET /api/kb/similarity/documents/{doc_id}/related          — nearest library documents of a document
GET /api/kb/similarity/stylized-facts/{ref}/related        — nearest documents and facts of a stylized
                                                             fact (key, or its number)
GET /api/kb/similarity/search?q=&level=document            — nearest elements to free text (optional)
GET /api/kb/similarity/coverage/gaps                       — weakly covered stylized facts (paginated)
GET /api/kb/similarity/coverage/categories                 — coverage per category

Read-only, for any signed-in member — the same audience as the corpus and the
stylized facts these results point at (/api/kb/documents, /api/kb/stylized-facts).

Every response carries ``built``. When no similarity run has been persisted
it is ``false`` with a ``message`` and empty ``items``: the index is produced
offline (knowledge-builder/scripts/build_similarity_index.py) and its absence
is a state of the deployment, not an error of the request.

Scores are embedding cosines and the coverage threshold is a calibrated
similarity cut, not a verified judgement; see
app/services/kb_similarity_service.py for what each number means.
"""
import asyncio
import logging
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Callable, Dict, Literal

from fastapi import APIRouter, Depends, HTTPException, Query

from app.core.auth import get_current_user
from app.services.kb_similarity_service import MAX_PAGE, MAX_QUERY_CHARS, MAX_RELATED, get_similarity_service

router = APIRouter()
logger = logging.getLogger(__name__)

_executor = ThreadPoolExecutor(max_workers=4, thread_name_prefix="kb-similarity-route")

Level = Literal["document", "stylized_fact"]


async def _run(fn: Callable[..., Any], *args, **kwargs) -> Any:
    """Run a service call off the event loop; a store failure is a 503, not a stack trace."""
    loop = asyncio.get_running_loop()
    try:
        return await loop.run_in_executor(_executor, lambda: fn(*args, **kwargs))
    except HTTPException:
        raise
    except Exception as exc:
        logger.exception("similarity query failed")
        raise HTTPException(status_code=503, detail="The similarity index could not be read.") from exc


@router.get("/status")
async def similarity_status(current_user: dict = Depends(get_current_user)) -> Dict[str, Any]:
    return await _run(get_similarity_service().status)


@router.get("/clusters")
async def list_clusters(
    level: Level = "document",
    current_user: dict = Depends(get_current_user),
) -> Dict[str, Any]:
    return await _run(get_similarity_service().clusters, level)


@router.get("/clusters/{level}/{cluster}/members")
async def list_cluster_members(
    level: Level,
    cluster: int,
    search: str = Query(default="", max_length=MAX_QUERY_CHARS),
    limit: int = Query(default=50, ge=1, le=MAX_PAGE),
    skip: int = Query(default=0, ge=0),
    current_user: dict = Depends(get_current_user),
) -> Dict[str, Any]:
    result = await _run(get_similarity_service().cluster_members, level, cluster,
                        search=search, skip=skip, limit=limit)
    if result is None:
        raise HTTPException(status_code=404, detail="Cluster not found")
    return result


@router.get("/elements")
async def list_elements(
    level: Level = "document",
    search: str = Query(default="", max_length=MAX_QUERY_CHARS),
    limit: int = Query(default=50, ge=1, le=MAX_PAGE),
    skip: int = Query(default=0, ge=0),
    current_user: dict = Depends(get_current_user),
) -> Dict[str, Any]:
    return await _run(get_similarity_service().elements, level, search=search, skip=skip, limit=limit)


@router.get("/documents/{doc_id}/related")
async def related_documents(
    doc_id: str,
    limit: int = Query(default=10, ge=1, le=MAX_RELATED),
    current_user: dict = Depends(get_current_user),
) -> Dict[str, Any]:
    result = await _run(get_similarity_service().related_documents, doc_id, limit)
    if result is None:
        raise HTTPException(status_code=404, detail="Document is not in the similarity index")
    return result


@router.get("/stylized-facts/{ref}/related")
async def related_for_stylized_fact(
    ref: str,
    limit: int = Query(default=10, ge=1, le=MAX_RELATED),
    current_user: dict = Depends(get_current_user),
) -> Dict[str, Any]:
    result = await _run(get_similarity_service().related_for_stylized_fact, ref, limit)
    if result is None:
        raise HTTPException(status_code=404, detail="Stylized fact is not in the similarity index")
    return result


@router.get("/search")
async def search_similar(
    q: str = Query(default="", max_length=MAX_QUERY_CHARS),
    level: Level = "document",
    limit: int = Query(default=10, ge=1, le=MAX_RELATED),
    current_user: dict = Depends(get_current_user),
) -> Dict[str, Any]:
    return await _run(get_similarity_service().search, q, level, limit)


@router.get("/coverage/gaps")
async def coverage_gaps(
    max_docs: int = Query(default=0, ge=0, le=100000,
                          description="List stylized facts with at most this many documents above the threshold"),
    category: str = Query(default="", max_length=200),
    search: str = Query(default="", max_length=MAX_QUERY_CHARS),
    limit: int = Query(default=50, ge=1, le=MAX_PAGE),
    skip: int = Query(default=0, ge=0),
    current_user: dict = Depends(get_current_user),
) -> Dict[str, Any]:
    return await _run(get_similarity_service().coverage_gaps, max_docs=max_docs, category=category,
                      search=search, skip=skip, limit=limit)


@router.get("/coverage/categories")
async def coverage_categories(current_user: dict = Depends(get_current_user)) -> Dict[str, Any]:
    return await _run(get_similarity_service().coverage_categories)
