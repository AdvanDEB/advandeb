"""
Section layer of the hierarchical index: document > section > chunk.

PLANNED collections — none of them exists in production yet. They are created
only by ``scripts/build_section_index.py --apply`` (see
``advandeb_kb.services.section_index_service.ensure_section_collections``);
they are deliberately NOT listed in ``database/arango_client.py``, so starting
the application does not create them.

Contract (same terms as docs/STORAGE-CONTRACT.md):

| Entity | Authoritative store | Derived from | Sync trigger | Staleness tolerance |
|---|---|---|---|---|
| **Sections** | ArangoDB ``sections`` | ``documents.content`` (segmentation), ``chunks`` (membership) | ``build_section_index.py --apply``, by hand, after ingestion or re-chunking | days — fully rebuildable, never edited by hand |
| **Section → Document** | ArangoDB ``section_of`` (edge) | ``sections.document_id`` | same run | same |
| **Chunk → Section** | ArangoDB ``chunk_in_section`` (edge) | chunk text located in ``documents.content`` | same run; **must be rebuilt whenever a document is re-chunked** | same |

Keys are stable and derivable, so a rebuild overwrites instead of duplicating:

    sections/<document_key>_sec_<n>            n = section_index, 0-based
    section_of/<document_key>_sec_<n>          sections/<...> -> documents/<document_key>
    chunk_in_section/<chunk_key>               chunks/<chunk_key> -> sections/<...>

``section_index`` is only stable for a given ``segmenter_version``: a new
version may cut a document differently, which is why the writer replaces all
sections of a document at once. Section text is not stored — it is
``documents.content[char_start:char_end]``.

Scope: the full-text library (documents whose ``general_domain`` is not
"reproduction"). An OpenAlex abstract is a single section by construction and
gets no row here.
"""
from typing import Literal, Optional

from pydantic import BaseModel, ConfigDict, Field

SECTIONS_COLLECTION = "sections"
SECTION_OF_COLLECTION = "section_of"
CHUNK_IN_SECTION_COLLECTION = "chunk_in_section"

SECTION_KINDS = (
    "abstract",
    "introduction",
    "methods",
    "results",
    "discussion",
    "conclusion",
    "references",
    "acknowledgements",
    "appendix",
    "other",
)

SectionKind = Literal[
    "abstract", "introduction", "methods", "results", "discussion", "conclusion",
    "references", "acknowledgements", "appendix", "other",
]
SectionMethod = Literal["heading", "heading_split", "fallback"]

_BASE_CONFIG = ConfigDict(populate_by_name=True)


def section_key(document_key: str, section_index: int) -> str:
    """``<document_key>_sec_<n>`` — mirrors the chunk key ``<document_key>_chunk_<n>``."""
    return f"{document_key}_sec_{section_index}"


class _ArangoModel(BaseModel):
    model_config = _BASE_CONFIG

    def to_arango(self) -> dict:
        return self.model_dump(by_alias=True, exclude_none=True)


class SectionRecord(_ArangoModel):
    """A vertex of ``sections``: one contiguous slice of ``documents.content``."""

    key: str = Field(alias="_key")
    document_id: str                      # documents._key
    section_index: int = Field(ge=0)      # order within the document
    title: str                            # detected heading, or a generated one
    kind: SectionKind
    level: int = Field(ge=1, le=2)        # 1 = top heading, 2 = subsection
    char_start: int = Field(ge=0)         # offsets into documents.content
    char_end: int = Field(gt=0)
    # heading: starts at a detected heading; heading_split: a window of an
    # over-long headed section; fallback: a fixed window of unstructured text.
    method: SectionMethod
    number: Optional[str] = None          # "2.4.1" for numbered headings
    parent_title: Optional[str] = None    # level-1 heading above a level-2 section
    part: Optional[int] = None            # 1-based window number for split sections
    n_parts: Optional[int] = None
    num_chunks: int = 0                   # chunks of the document's own lineage
    segmentation: Optional[Literal["headings", "fallback"]] = None  # how the document was cut
    segmenter_version: str


class SectionOfEdge(_ArangoModel):
    """``section_of``: Section -> Document."""

    key: str = Field(alias="_key")
    from_id: str = Field(alias="_from")   # sections/<key>
    to_id: str = Field(alias="_to")       # documents/<document_key>
    section_index: int = Field(ge=0)


class ChunkInSectionEdge(_ArangoModel):
    """``chunk_in_section``: Chunk -> Section (each chunk is in exactly one)."""

    key: str = Field(alias="_key")        # the chunk's _key
    from_id: str = Field(alias="_from")   # chunks/<chunk_key>
    to_id: str = Field(alias="_to")       # sections/<key>
    document_id: str                      # documents._key, for per-document replacement
    position: int = Field(ge=0)           # order of the chunk within its section
