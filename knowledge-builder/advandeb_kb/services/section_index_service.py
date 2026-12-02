"""
SectionIndexService — the middle layer of the hierarchical index.

    document  ──<  section  ──<  chunk

A full-text library document is one long PDF-extracted string
(``documents.content``); its chunks are ~460-character slices. This module
recovers the layer in between: it segments ``content`` into ordered,
non-overlapping sections that cover every character exactly once, and assigns
each chunk to the section containing its midpoint.

No LLM is involved. Headings are found by heuristics that were tuned on the
live library, where the text has these properties:

* headings are not marked up, and almost no document has blank lines — a
  heading is just a short line between other lines;
* numbered headings exist in several notations ("2. Methods", "2.1 Model",
  "1 | INTRODUCTION"), are sometimes glued to the next heading
  ("2. Material and methods2.1. Mesocosm experiment") and compete with
  numbered reference lists, numbered enumerations and table rows;
* canonical names appear in any case, with letters spaced out
  ("a b s t r a c t"), with manuscript line numbers in front
  ("28 INTRODUCTION") or glued to the first sentence ("IntroductionThe ...");
* journal articles are mixed with theses, books and reports.

Pipeline (``segment_document``):

1. every line is turned into at most a few heading candidates
   (numbered / canonical / chapter / all-caps / stand-alone);
2. candidates inside a reference list are dropped;
3. numbered candidates only count if they form one consistent numbering chain
   (weighted longest chain: "1, 1.1, 1.2, 2, 2.1, 3" — a numbered enumeration
   or a reference list cannot be part of the same chain as the real headings);
4. the surviving headings cut the text; sections too short to stand alone are
   merged, sections too long are split into windows (``heading_split``);
5. a document without usable headings falls back to fixed windows of
   consecutive text (``fallback``), so every document gets a middle layer.

All thresholds are the named constants below.

Chunk offsets. ``chunks.char_start/char_end`` of the library lineage were
written by the old chunker and drift from ``documents.content`` (its text has
the separators removed). ``align_chunks`` therefore does not trust them: it
relocates each chunk by its text, ignoring whitespace and ligatures, and only
falls back to the stored offsets when the text cannot be found.

Storage (``section_documents`` / ``write_section_index``) — see
``advandeb_kb.models.section`` for the contract of the ``sections`` vertex
collection and the ``section_of`` / ``chunk_in_section`` edge collections.
Nothing here writes unless ``write_section_index`` is called; the CLI
(``scripts/build_section_index.py``) only calls it behind ``--apply`` and the
backup guard.
"""

from __future__ import annotations

import bisect
import re
from dataclasses import asdict, dataclass, field
from typing import Any, Iterable, Optional, Sequence

from advandeb_kb.models.section import (
    CHUNK_IN_SECTION_COLLECTION,
    SECTION_KINDS,
    SECTION_OF_COLLECTION,
    SECTIONS_COLLECTION,
    ChunkInSectionEdge,
    SectionOfEdge,
    SectionRecord,
    section_key,
)
from advandeb_kb.services.chunking_service import ChunkingService

SEGMENTER_VERSION = "sections-v1"

# ---------------------------------------------------------------------------
# Thresholds
# ---------------------------------------------------------------------------

# A document needs at least this many accepted headings to be segmented by
# headings; below it the structure is not trusted and the document falls back.
MIN_HEADINGS = 3
# After merging, a heading-segmented document must still have this many sections.
MIN_SECTIONS = 3
# A heading-segmented document counts as "headings" only if at least this
# share of its characters lies in sections that start at a detected heading
# and did not have to be split; below it the document is "partial".
MIN_HEADING_CHAR_SHARE = 0.5
# Over-segmentation guard: if the median heading section is shorter than this
# the "headings" are table rows or list items, not headings -> fallback.
MIN_MEDIAN_SECTION_CHARS = 500
# A section shorter than this cannot stand alone (it is a bare heading line or
# a false positive) and is merged into a neighbour.
MIN_SECTION_CHARS = 200
# A section longer than this is split into windows of about FALLBACK_WINDOW_CHARS.
MAX_SECTION_CHARS = 20_000
# Window size for documents without headings and for over-long sections
# (~13 chunks at the library's ~460 characters per chunk).
FALLBACK_WINDOW_CHARS = 6_000
# A window boundary may move this far to land on a paragraph/line/sentence end.
WINDOW_SNAP_CHARS = 400

# Heading shape.
MAX_HEADING_CHARS = 90
MAX_HEADING_WORDS = 14
MIN_HEADING_ALPHA_RATIO = 0.7
MAX_CAPS_HEADING_CHARS = 70
MAX_CAPS_HEADING_WORDS = 10
MAX_STANDALONE_HEADING_CHARS = 70
MAX_STANDALONE_HEADING_WORDS = 10
# Without a blank line, a short capitalised line is "stand-alone" only if the
# line before ends a sentence (or is a heading) and the line after starts a
# paragraph: capitalised and at least this long.
MIN_BODY_LINE_CHARS = 40
# ... and the line itself must be clearly shorter than the document's body
# lines (its 75th-percentile line length), or every first line of a paragraph
# in a narrow column would qualify.
MAX_STANDALONE_LINE_SHARE = 0.75
MIN_LINE_CHARS_FOR_TYPICAL = 20
# Non-canonical all-caps lines this close to the start are the title page.
FRONT_MATTER_SKIP_CHARS = 1_000
# The same un-numbered line this many times is a running header, not a heading.
RUNNING_HEADER_REPEATS = 3
# This many consecutive all-caps lines are a title page or a table, not a heading.
MAX_CONSECUTIVE_CAPS_LINES = 2

# Numbering chain.
MIN_NUMBERED_CHAIN = 3          # shorter chains are coincidences
MAX_NUMBER_SKIP = 1             # "2.1, 2.3" (one heading missed) is still a chain
MAX_NUMBER_COMPONENT = 40       # "1984 ..." is not a section number
MAX_NUMBERED_CANDIDATES = 3_000  # bound for the O(n^2) chain search
CHAIN_BASE_WEIGHT = 1.0
CHAIN_CANONICAL_BONUS = 1.0     # "1. Introduction" anchors a chain
CHAIN_DOTTED_BONUS = 0.3        # "2." / "2.1" is stronger evidence than "2"
CHAIN_PAGE_NUMBER_PENALTY = 0.6  # "2.1 Model 17" is a table-of-contents line
CHAIN_SKIP_PENALTY = 0.4        # per heading the chain has to assume was missed
CHAIN_CONTINUATION_PENALTY = 0.6  # the next line goes on in lower case: an enumeration item

# Chunk alignment.
ALIGN_ANCHOR_CHARS = 48         # head/tail anchor when the whole text is not found
ALIGN_MAX_ANCHOR_SPAN = 4.0     # tail anchor must lie within this many chunk lengths

# ---------------------------------------------------------------------------
# Data classes
# ---------------------------------------------------------------------------

METHOD_HEADING = "heading"
METHOD_HEADING_SPLIT = "heading_split"
METHOD_FALLBACK = "fallback"

SEGMENTATION_HEADINGS = "headings"
SEGMENTATION_PARTIAL = "partial"
SEGMENTATION_FALLBACK = "fallback"
SEGMENTATION_EMPTY = "empty"


@dataclass
class Section:
    """One contiguous slice ``content[char_start:char_end]`` of a document."""

    section_index: int
    title: str
    kind: str
    level: int
    char_start: int
    char_end: int
    # "heading": a detected heading starts it; "heading_split": a window of an
    # over-long headed section; "fallback": a fixed window of an unstructured
    # document (or the text before the first heading: title "Front matter").
    method: str
    number: Optional[str] = None        # "2.4.1" for a numbered heading
    parent_title: Optional[str] = None  # level-1 heading above a level-2 section
    part: Optional[int] = None          # 1-based, for heading_split / fallback windows
    n_parts: Optional[int] = None

    @property
    def length(self) -> int:
        return self.char_end - self.char_start

    def to_dict(self) -> dict:
        return asdict(self)


@dataclass
class Segmentation:
    sections: list[Section]
    # headings: most of the text lies in sections found by a heading;
    # partial: headings were found and used, but most of the text still lies in
    #          windows (front matter or over-long sections) — typically only the
    #          tail (Acknowledgements, References) was recognised;
    # fallback: no usable headings, fixed windows only; empty: no content.
    segmentation: str
    n_headings: int = 0          # accepted headings before merging/splitting
    fallback_reason: Optional[str] = None


@dataclass
class _Heading:
    pos: int                     # offset of the heading line (section start)
    title: str
    source: str                  # numbered | canonical | chapter | caps | standalone
    kind: str = "other"
    number: Optional[tuple] = None
    dotted: bool = False
    canonical: bool = False
    level: int = 1
    continues: bool = False      # the next line starts in lower case


@dataclass
class AlignedChunk:
    chunk_id: str
    chunk_index: int
    char_start: Optional[int]
    char_end: Optional[int]
    # exact: the stored offsets slice the chunk text out of content;
    # realigned: located by text (whitespace/ligature-insensitive);
    # anchored: only the head (and maybe tail) of the text was located;
    # stored: text not found (or not given), stored offsets kept as they are;
    # unmapped: no offsets inside the content.
    status: str


@dataclass
class ChunkAssignment:
    chunk_ids_by_section: dict[int, list[str]] = field(default_factory=dict)
    section_by_chunk: dict[str, int] = field(default_factory=dict)
    unmapped: list[str] = field(default_factory=list)


# ---------------------------------------------------------------------------
# Kind classification
# ---------------------------------------------------------------------------

# Whole-title matches: a line that is exactly one of these (any case, optional
# number in front, optional trailing colon) is a heading on that evidence alone.
_CANONICAL = [
    ("abstract", r"abstract|summary|synopsis|abstract article info|article info abstract|executive summary"),
    ("introduction", r"(?:general )?introduction|background|introduction and background|background and introduction"),
    ("methods", r"materials? (?:and|&) methods?|methods? (?:and|&) materials?|methods?|methodology|"
                r"experimental(?: section| procedures?| design| methods?)?|materials?|data and methods?|"
                r"model and methods?|methods? and models?|theory and methods?"),
    ("results", r"results?|results? (?:and|&) discussions?|findings"),
    ("discussion", r"(?:general )?discussions?|discussions? (?:and|&) conclusions?"),
    ("conclusion", r"(?:general )?conclusions?|concluding remarks|summary and conclusions?|conclusions? and summary|"
                   r"conclusions? and (?:outlook|perspectives?|future work|recommendations?)|outlook|perspectives?"),
    ("references", r"references?|reference list|references? cited|literature cited|literature|bibliography|"
                   r"works cited|cited literature|bibliographical references|literature references"),
    ("acknowledgements", r"acknowledge?ments?|acknowledge?ment"),
    ("appendix", r"appendix|appendices|appendix [a-z0-9]{1,3}(?:[.:—–-] ?[^()]{0,60})?|annex(?: [a-z0-9]{1,3})?|"
                 r"supplementary (?:data|materials?|information)|supporting information|"
                 r"electronic supplementary materials?|appendix [a-z0-9]{1,3}\. supplementary (?:data|materials?)"),
    ("other", r"conflicts? of interests?|competing interests?|declaration of competing interests?|"
              r"data accessibility|data availability(?: statement)?|authors?['’]? contributions?|"
              r"funding|nomenclature|notation|list of symbols|glossary|orcid"),
]
_CANONICAL_RES = [(kind, re.compile(rf"(?:{pat})\Z", re.I)) for kind, pat in _CANONICAL]

# Prefix matches: the kind of any heading, however it was detected
# ("Materials and methods for the mesocosm experiment" is still methods).
_KIND_PREFIXES = [
    ("abstract", r"abstract|synopsis"),
    ("references", r"references?\b|literature cited|bibliograph|works cited|cited literature"),
    ("acknowledgements", r"acknowledge?ments?"),
    ("appendix", r"appendi(?:x|ces)\b|annex\b|supplementary (?:data|materials?|information)|supporting information|"
                 r"electronic supplementary"),
    ("introduction", r"(?:general )?introduction|background"),
    ("methods", r"materials? (?:and|&) methods?|methods?\b|methodology|experimental (?:section|procedures?|design|methods?)|"
                r"model (?:description|formulation|development|structure)|study (?:area|site|species|design)|"
                r"data (?:collection|analysis|sources?|and methods?)|statistical analys[ie]s|"
                r"parameter estimation|theory and methods?"),
    ("results", r"results?\b|findings\b"),
    ("discussion", r"(?:general )?discussions?\b"),
    ("conclusion", r"(?:general )?conclusions?\b|concluding remarks|summary and conclusions?|outlook\b"),
]
_KIND_PREFIX_RES = [(kind, re.compile(rf"(?:the )?(?:{pat})", re.I)) for kind, pat in _KIND_PREFIXES]


def canonical_kind(title: str) -> Optional[str]:
    """
    The kind if ``title`` is exactly a canonical section name, else None.

    Any case is accepted when the name is capitalised or upper-case; an
    all-lower-case line only counts for the abstract ("abstract",
    "a b s t r a c t" in Elsevier layouts) — a lone "material" or
    "conclusions" is the end of a wrapped sentence.
    """
    t = _clean_title(title).rstrip(":. ").strip()
    for kind, rx in _CANONICAL_RES:
        if rx.match(t):
            return kind if (t[:1].isupper() or kind == "abstract") else None
    return None


def classify_kind(title: str) -> str:
    """Normalised kind of a heading title (one of SECTION_KINDS)."""
    exact = canonical_kind(title)
    if exact:
        return exact
    t = _clean_title(title)
    for kind, rx in _KIND_PREFIX_RES:
        if rx.match(t):
            return kind
    return "other"


# ---------------------------------------------------------------------------
# Line-level heading candidates
# ---------------------------------------------------------------------------

_WS_RE = re.compile(r"\s+")
_SPACED_LETTERS_RE = re.compile(r"(?<![^\s])(?:[A-Za-z] ){3,}[A-Za-z](?![^\s])")
_NUM_PREFIX_RE = re.compile(
    r"(?P<num>\d{1,2}(?:\.\d{1,2}){0,4})(?:(?P<sep>\.)\s*(?=[A-Z])|(?P<bar>\s?\|)\s*|\s+)(?P<title>\S.*)\Z"
)
# A number in front of a canonical/caps heading that is not a section number we
# can chain ("28 INTRODUCTION" in a line-numbered manuscript, "IV. RESULTS").
_LOOSE_PREFIX_RE = re.compile(r"(?:\d{1,4}(?:\.\d{1,2})*\.?\s*\|?|[IVX]{1,5}\.)\s+(?=\S)")
_CHAPTER_RE = re.compile(r"(chapter|part)\s+(\d{1,2}|[IVXLC]{1,6})\b\s*[.:–—-]?\s*(.*)\Z", re.I)
# "2. Material and methods2.1. Mesocosm experiment": a sub-number glued to the
# end of the previous heading.
_GLUED_NUMBER_RE = re.compile(r"(?<=[a-z)])(?=\d{1,2}(?:\.\d{1,2}){1,3}\.?\s*[A-Z])")
# "IntroductionThe ..." / "Abstract: We ..." — a canonical name glued to text.
_GLUED_CANONICAL_RE = re.compile(
    r"(?P<prefix>(?:\d{1,2}\.?\s+)?)(?P<name>Abstract|ABSTRACT|Summary|SUMMARY|Introduction|INTRODUCTION)"
    r"(?:(?=[A-Z][a-z])|\s*[:.—–]\s*(?=\S))"
)
_YEAR_RE = re.compile(r"\b(?:1[5-9]|20)\d\d\b")
_DOT_LEADER_RE = re.compile(r"\.{4,}|(?:\. ){4,}|…{2,}")
_NUMERIC_TOKEN_RE = re.compile(r"(?<![A-Za-z])[-+]?\d+(?:[.,]\d+)?%?(?![A-Za-z])")
_TRAILING_PAGE_RE = re.compile(r"\s\d{1,4}\Z")
# "Araujo MB, New M: Ensemble forecasting" / "Kooijman, S.A.L.M., 2010" — a reference entry.
_AUTHOR_LIST_RE = re.compile(r"[A-Z][\w'’-]+,? (?:[A-Z]{1,3}|(?:[A-Z]\.\s?){1,4})(?:[,:;]| and | & )")


def _clean_title(text: str) -> str:
    t = _WS_RE.sub(" ", text).strip()
    return _SPACED_LETTERS_RE.sub(lambda m: m.group().replace(" ", ""), t)


def _alpha_ratio(text: str) -> float:
    chars = [c for c in text if not c.isspace()]
    return sum(c.isalpha() for c in chars) / len(chars) if chars else 0.0


def _plausible_title(title: str) -> bool:
    """Shape test shared by every non-canonical heading."""
    if not (2 <= len(title) <= MAX_HEADING_CHARS):
        return False
    first_alpha = next((c for c in title if c.isalpha()), "")
    if not first_alpha or not first_alpha.isupper():
        return False
    if len(title.split()) > MAX_HEADING_WORDS or _alpha_ratio(title) < MIN_HEADING_ALPHA_RATIO:
        return False
    if title[-1] in ",;=-" or "=" in title or _DOT_LEADER_RE.search(title):
        return False
    if _YEAR_RE.search(title) or _AUTHOR_LIST_RE.match(title):   # reference entries, dates
        return False
    if len(_NUMERIC_TOKEN_RE.findall(title)) >= 2:  # table rows
        return False
    if title.endswith(".") and len(title.split()) > 8:   # a sentence
        return False
    if ". " in title[:-1] and re.search(r"[a-z]{2}\. [A-Z]", title):  # two sentences / a citation
        return False
    return True


def _iter_lines(content: str):
    """(offset, line without its newline) for every line."""
    pos = 0
    for line in content.split("\n"):
        yield pos, line
        pos += len(line) + 1


def _pieces(offset: int, line: str):
    """Split a line that holds two glued numbered headings into its pieces."""
    lead = len(line) - len(line.lstrip())
    body = line.strip()
    if not body:
        return
    if body[0].isdigit() and _GLUED_NUMBER_RE.search(body):
        start = 0
        for m in _GLUED_NUMBER_RE.finditer(body):
            if m.start() > start:
                yield offset + lead + start, body[start:m.start()]
            start = m.start()
        yield offset + lead + start, body[start:]
    else:
        yield offset + lead, body


def _numbered(pos: int, text: str) -> Optional[_Heading]:
    m = _NUM_PREFIX_RE.match(text)
    if not m:
        return None
    number = tuple(int(p) for p in m.group("num").split("."))
    if any(n > MAX_NUMBER_COMPONENT for n in number):
        return None
    title = m.group("title").strip()
    kind = canonical_kind(title) or canonical_kind(_TRAILING_PAGE_RE.sub("", title))
    if kind == "abstract":
        # An abstract is not a numbered section: "2 Abstract" is line 2 of a
        # line-numbered manuscript. Leave it to the canonical branch.
        return None
    if kind is None and not _plausible_title(title):
        return None
    dotted = bool(m.group("sep") or m.group("bar")) or len(number) > 1
    return _Heading(
        pos=pos, title=title.rstrip(":").strip(), source="numbered", number=number, dotted=dotted,
        canonical=kind is not None, kind=kind or classify_kind(title),
    )


def _is_caps_line(text: str) -> bool:
    if not (4 <= len(text) <= MAX_CAPS_HEADING_CHARS):
        return False
    letters = [c for c in text if c.isalpha()]
    if len(letters) < 4 or text != text.upper() or any(c.isdigit() for c in text):
        return False
    words = text.split()
    if not (2 <= len(words) <= MAX_CAPS_HEADING_WORDS) or max(len(w) for w in words) < 4:
        return False
    if _alpha_ratio(text) < 0.85 or any(c in text for c in ",=/()[]|"):
        return False
    return True


def _is_standalone_title(text: str) -> bool:
    words = text.split()
    if not (3 <= len(text) <= MAX_STANDALONE_HEADING_CHARS) or len(words) > MAX_STANDALONE_HEADING_WORDS:
        return False
    if not text[0].isupper() or text[-1] in ".,;:-" or any(c.isdigit() for c in text):
        return False
    if len(words) == 1 and len(text) < 8:
        return False
    if any(c in text for c in "=|@©®/\\") or text == text.upper():
        return False
    # "Kooijman SALM" / "J Sea Res": author and journal fragments are mostly capitalised short words
    if sum(1 for w in words if len(w) <= 2 and w[0].isupper()) >= 2:
        return False
    if any(w.lower() in _SENTENCE_WORDS for w in words[1:]) or words[0] in ("We", "It", "This", "These", "Our"):
        return False
    return _alpha_ratio(text) >= 0.9 and max(len(w) for w in words) >= 4


# Words that make a short line a sentence fragment rather than a title.
_SENTENCE_WORDS = frozenset(
    "is are was were be been has have had we that which this these can may might will would should could "
    "our their its it they he she not also however".split()
)


def _typical_line_chars(lines: list[tuple[int, str]]) -> int:
    lengths = sorted(n for n in (len(line.strip()) for _, line in lines) if n >= MIN_LINE_CHARS_FOR_TYPICAL)
    return lengths[(3 * len(lengths)) // 4] if lengths else MAX_STANDALONE_HEADING_CHARS


_SENTENCE_END_RE = re.compile(r"[.!?][)\]\"'”’]?\Z")


def _ends_sentence(line: str) -> bool:
    return bool(_SENTENCE_END_RE.search(line.rstrip()))


def _starts_paragraph(line: str) -> bool:
    text = line.strip()
    first_alpha = next((c for c in text if c.isalpha()), "")
    return len(text) >= MIN_BODY_LINE_CHARS and first_alpha.isupper() and text[:1].isalpha()


def _collect_candidates(content: str) -> list[_Heading]:
    """Every heading candidate, in text order, before any cross-line validation."""
    out: list[_Heading] = []
    lines = list(_iter_lines(content))
    max_standalone = MAX_STANDALONE_LINE_SHARE * _typical_line_chars(lines)
    # The first line is the document title, not a heading: no evidence before it.
    prev_blank = prev_sentence_end = prev_heading = False
    for line_no, (offset, line) in enumerate(lines):
        if not line.strip():
            prev_blank = True
            continue
        next_line = lines[line_no + 1][1] if line_no + 1 < len(lines) else ""
        standalone_evidence = prev_blank or (
            (prev_sentence_end or prev_heading)
            and _starts_paragraph(next_line)
            and len(line.strip()) <= max_standalone
        )
        n_before = len(out)
        first_piece = True
        for pos, raw in _pieces(offset, line):
            text = _clean_title(raw)
            if not text or _DOT_LEADER_RE.search(text):
                first_piece = False
                continue
            heading = _numbered(pos, text)
            if heading is None:
                stripped = _LOOSE_PREFIX_RE.sub("", text, count=1) if _LOOSE_PREFIX_RE.match(text) else text
                kind = canonical_kind(stripped)
                if kind is None and canonical_kind(_TRAILING_PAGE_RE.sub("", stripped)):
                    # "References 341": a heading followed by a manuscript line number
                    stripped = _TRAILING_PAGE_RE.sub("", stripped)
                    kind = canonical_kind(stripped)
                chapter = _CHAPTER_RE.match(text)
                glued = _GLUED_CANONICAL_RE.match(text)
                if kind is not None and len(stripped) <= MAX_HEADING_CHARS:
                    heading = _Heading(pos=pos, title=stripped.rstrip(":. ").strip(), source="canonical",
                                       kind=kind, canonical=True)
                elif chapter and len(text) <= MAX_HEADING_CHARS and not _TRAILING_PAGE_RE.search(chapter.group(3)) and (
                    not chapter.group(3) or _plausible_title(chapter.group(3)) or chapter.group(3).isupper()
                ):
                    heading = _Heading(pos=pos, title=text.rstrip(":. "), source="chapter",
                                       kind=classify_kind(chapter.group(3)))
                elif glued:
                    name = glued.group("name")
                    heading = _Heading(pos=pos, title=name.capitalize(), source="canonical",
                                       kind=canonical_kind(name) or "other", canonical=True)
                elif _is_caps_line(stripped):
                    heading = _Heading(pos=pos, title=stripped, source="caps", kind=classify_kind(stripped))
                elif first_piece and standalone_evidence and _is_standalone_title(text):
                    heading = _Heading(pos=pos, title=text, source="standalone", kind=classify_kind(text))
            if heading is not None:
                out.append(heading)
            first_piece = False
        if len(out) > n_before:
            out[-1].continues = next_line.lstrip()[:1].islower()
        prev_blank = False
        prev_heading = len(out) > n_before
        prev_sentence_end = _ends_sentence(line)
    return out


# ---------------------------------------------------------------------------
# Cross-line validation
# ---------------------------------------------------------------------------

_IMRAD_BODY_KINDS = {"methods", "results", "discussion"}
_SUBSECTION_PARENT_KINDS = {"methods", "results", "discussion", "appendix"}


def _drop_reference_zone(cands: list[_Heading]) -> list[_Heading]:
    """
    Inside a reference list, "12. Myers MG, Cowley MA" looks like a numbered
    heading and "NATURE COMMUNICATIONS" like an all-caps one. From a
    references heading until the next canonical heading (or a sub-numbered
    one, which a reference entry never is) only those two may start a section.
    """
    out, in_refs = [], False
    for h in cands:
        if h.kind == "references":
            in_refs = True
            out.append(h)
            continue
        if in_refs:
            if h.canonical or h.source == "chapter" or (h.number is not None and len(h.number) >= 2):
                in_refs = False
            else:
                continue
        out.append(h)
    return out


def _step_penalty(prev: tuple, cur: tuple) -> Optional[float]:
    """Penalty for ``cur`` following ``prev`` in a numbering chain; None = impossible."""
    limit = 1 + MAX_NUMBER_SKIP
    common = min(len(prev), len(cur))
    k = next((i for i in range(common) if prev[i] != cur[i]), None)
    if k is None:                       # descent: 2 -> 2.1
        if len(cur) <= len(prev):
            return None
        tail = cur[len(prev):]
    else:                               # next sibling at depth k: 2.3 -> 2.4, 2.3 -> 3, 2.3 -> 3.1
        diff = cur[k] - prev[k]
        if not (1 <= diff <= limit):
            return None
        tail = cur[k + 1:]
        skipped = diff - 1
    if any(not (0 <= t <= limit) for t in tail):
        return None
    if k is None:
        skipped = (len(tail) - 1) + sum(max(0, t - 1) for t in tail)
    else:
        skipped += len(tail) + sum(max(0, t - 1) for t in tail)
    return CHAIN_SKIP_PENALTY * skipped


def _select_numbered_chain(cands: list[_Heading]) -> list[_Heading]:
    """The heaviest consistent numbering chain among the numbered candidates."""
    nums = [h for h in cands if h.number is not None][:MAX_NUMBERED_CANDIDATES]
    if len(nums) < MIN_NUMBERED_CHAIN:
        return []
    limit = 1 + MAX_NUMBER_SKIP
    weight = [
        CHAIN_BASE_WEIGHT
        + (CHAIN_CANONICAL_BONUS if h.canonical else 0.0)
        + (CHAIN_DOTTED_BONUS if h.dotted else 0.0)
        - (CHAIN_PAGE_NUMBER_PENALTY if _TRAILING_PAGE_RE.search(h.title) else 0.0)
        - (CHAIN_CONTINUATION_PENALTY if h.continues and not h.canonical else 0.0)
        for h in nums
    ]
    best = [float("-inf")] * len(nums)
    back = [-1] * len(nums)
    for i, h in enumerate(nums):
        if h.number[0] <= limit and all(n <= limit for n in h.number[1:]):
            best[i] = weight[i] - CHAIN_SKIP_PENALTY * (max(0, h.number[0] - 1) + len(h.number) - 1)
        for j in range(i):
            if best[j] == float("-inf"):
                continue
            pen = _step_penalty(nums[j].number, h.number)
            if pen is not None and best[j] + weight[i] - pen > best[i]:
                best[i] = best[j] + weight[i] - pen
                back[i] = j
    end = max(range(len(nums)), key=lambda i: best[i])
    if best[end] == float("-inf"):
        return []
    chain = []
    while end != -1:
        chain.append(nums[end])
        end = back[end]
    chain.reverse()
    if len(chain) < MIN_NUMBERED_CHAIN:
        return []
    # A chain that neither starts at the beginning nor contains a canonical
    # name ("2 Time-varying / 4 Other / 5 Extrapolate": table rows) is rejected.
    if chain[0].number[0] > 1 and not any(h.canonical for h in chain):
        return []
    return chain


def _filter_caps(cands: list[_Heading], content: str) -> list[_Heading]:
    """Drop title-page caps, runs of caps lines and running headers; merge pairs."""
    caps = [h for h in cands if h.source == "caps"]
    if not caps:
        return []
    counts: dict[str, int] = {}
    for h in caps:
        counts[h.title] = counts.get(h.title, 0) + 1
    # group caps lines that sit on consecutive lines
    runs: list[list[_Heading]] = []
    for h in caps:
        if runs and content[runs[-1][-1].pos:h.pos].count("\n") == 1:
            runs[-1].append(h)
        else:
            runs.append([h])
    out = []
    for run in runs:
        if len(run) > MAX_CONSECUTIVE_CAPS_LINES:
            continue
        if any(counts[h.title] >= RUNNING_HEADER_REPEATS for h in run):
            continue
        if run[0].pos < FRONT_MATTER_SKIP_CHARS:
            continue
        title = " ".join(h.title for h in run)
        out.append(_Heading(pos=run[0].pos, title=title, source="caps", kind=classify_kind(title)))
    return out


def detect_headings(content: str) -> list[_Heading]:
    """Accepted headings of a document, in text order, with levels assigned."""
    cands = _drop_reference_zone(_collect_candidates(content))
    chain = _select_numbered_chain(cands)
    chain_ids = {id(h) for h in chain}
    # "1 Introduction 37", "2.1 Sampling 106": a line-numbered manuscript puts
    # its line number after every heading. Strip it when it is systematic.
    if chain and 2 * sum(bool(_TRAILING_PAGE_RE.search(h.title)) for h in chain) >= len(chain):
        for h in chain:
            h.title = _TRAILING_PAGE_RE.sub("", h.title)
    accepted: dict[int, _Heading] = {}
    for h in chain:
        h.level = 1 if len(h.number) == 1 else 2
        accepted[h.pos] = h
    for h in cands:
        if h.pos in accepted:
            continue
        if h.source == "numbered" and id(h) not in chain_ids:
            if not h.canonical:
                continue
            # "28 INTRODUCTION": the number is not a section number, the name is real.
            h = _Heading(pos=h.pos, title=h.title, source="canonical", kind=h.kind, canonical=True)
        if h.source in ("canonical", "chapter"):
            accepted[h.pos] = h
    for h in _filter_caps(cands, content):
        accepted.setdefault(h.pos, h)

    standalone = [h for h in cands if h.source == "standalone" and h.pos not in accepted]
    repeats: dict[str, int] = {}
    for h in standalone:
        repeats[h.title] = repeats.get(h.title, 0) + 1
    # In an IMRaD paper an un-numbered title line under Methods/Results/
    # Discussion is a subsection; in a review it is a top-level heading.
    imrad = len({h.kind for h in accepted.values() if h.level == 1} & _IMRAD_BODY_KINDS) >= 2
    tops = sorted((h.pos, h.kind) for h in accepted.values() if h.level == 1)
    top_positions = [p for p, _ in tops]
    for h in standalone:
        if repeats[h.title] >= RUNNING_HEADER_REPEATS:
            continue
        i = bisect.bisect_right(top_positions, h.pos) - 1
        under = tops[i][1] if i >= 0 else None
        h.level = 2 if imrad and under in _SUBSECTION_PARENT_KINDS and h.kind == "other" else 1
        accepted[h.pos] = h
    return [accepted[p] for p in sorted(accepted)]


# ---------------------------------------------------------------------------
# Windows
# ---------------------------------------------------------------------------

def _snap(content: str, target: int, lo: int, hi: int) -> int:
    """Move ``target`` to the nearest paragraph/line/sentence/word end in (lo, hi)."""
    a, b = max(lo + 1, target - WINDOW_SNAP_CHARS), min(hi - 1, target + WINDOW_SNAP_CHARS)
    if a >= b:
        return min(max(target, lo + 1), hi - 1) if hi - lo > 1 else target
    for sep in ("\n\n", "\n", ". ", " "):
        left = content.rfind(sep, a, target)
        right = content.find(sep, target, b)
        options = [p + len(sep) for p in (left, right) if p != -1 and lo < p + len(sep) < hi]
        if options:
            return min(options, key=lambda p: abs(p - target))
    return target


def _window_bounds(content: str, start: int, end: int) -> list[tuple[int, int]]:
    """Cut [start, end) into consecutive windows of about FALLBACK_WINDOW_CHARS."""
    length = end - start
    n = max(1, round(length / FALLBACK_WINDOW_CHARS))
    if n == 1:
        return [(start, end)]
    cuts = [start]
    for i in range(1, n):
        cut = _snap(content, start + round(i * length / n), cuts[-1], end)
        if cut > cuts[-1]:
            cuts.append(cut)
    cuts.append(end)
    return list(zip(cuts[:-1], cuts[1:]))


def _fallback_sections(content: str) -> list[Section]:
    bounds = _window_bounds(content, 0, len(content))
    n = len(bounds)
    return [
        Section(
            section_index=i, title="Full text" if n == 1 else f"Part {i + 1} of {n}", kind="other", level=1,
            char_start=a, char_end=b, method=METHOD_FALLBACK, part=i + 1, n_parts=n,
        )
        for i, (a, b) in enumerate(bounds)
    ]


# ---------------------------------------------------------------------------
# Segmentation
# ---------------------------------------------------------------------------

def _display_title(h: _Heading) -> str:
    return h.title if len(h.title) <= MAX_HEADING_CHARS else h.title[:MAX_HEADING_CHARS].rstrip() + "…"


def _sections_from_headings(content: str, headings: list[_Heading]) -> list[Section]:
    raw: list[Section] = []
    chapter_starts: set[int] = set()
    if headings[0].pos > 0:
        raw.append(Section(0, "Front matter", "other", 1, 0, headings[0].pos, METHOD_FALLBACK))
    parent: Optional[_Heading] = None
    for i, h in enumerate(headings):
        end = headings[i + 1].pos if i + 1 < len(headings) else len(content)
        if h.level == 1:
            parent = h
        elif parent is not None and h.number and parent.number and h.number[0] != parent.number[0]:
            parent = None               # "3.1" does not belong under "2 ..."; heading 3 was missed
        kind = h.kind
        if h.level == 2 and kind == "other" and parent is not None:
            kind = parent.kind          # "2.1 Study site" under "2. Methods" is methods
        raw.append(Section(
            section_index=0, title=_display_title(h), kind=kind, level=h.level, char_start=h.pos, char_end=end,
            method=METHOD_HEADING, number=".".join(map(str, h.number)) if h.number else None,
            parent_title=_display_title(parent) if (h.level == 2 and parent is not None) else None,
        ))
        if h.source == "chapter":
            chapter_starts.add(h.pos)

    # Merge sections too short to stand alone. A bare parent heading
    # ("2. Methods" directly followed by "2.1 ...") goes into its first child,
    # which keeps it as parent_title; anything else goes into the section
    # before it (a false-positive heading dissolves into the text around it).
    # "CHAPTER 3" on its own line followed by the chapter title: one heading.
    merged: list[Section] = []
    carry_start: Optional[int] = None
    for i, s in enumerate(raw):
        is_chapter = s.char_start in chapter_starts
        if carry_start is not None:
            s.char_start, carry_start = carry_start, None
        if s.length < MIN_SECTION_CHARS:
            nxt = raw[i + 1] if i + 1 < len(raw) else None
            if nxt is not None and is_chapter and nxt.level == s.level and nxt.method == METHOD_HEADING:
                nxt.title = f"{s.title}: {nxt.title}"[:MAX_HEADING_CHARS]
                carry_start = s.char_start
                continue
            if nxt is not None and (nxt.level > s.level or not merged):
                carry_start = s.char_start
                continue
            if merged:
                merged[-1].char_end = s.char_end
                continue
        merged.append(s)
    return merged


def _split_long(content: str, sections: list[Section]) -> list[Section]:
    out: list[Section] = []
    for s in sections:
        if s.length <= MAX_SECTION_CHARS:
            out.append(s)
            continue
        bounds = _window_bounds(content, s.char_start, s.char_end)
        n = len(bounds)
        for i, (a, b) in enumerate(bounds):
            out.append(Section(
                section_index=0, title=f"{s.title} (part {i + 1}/{n})", kind=s.kind, level=s.level, char_start=a,
                char_end=b, method=METHOD_HEADING_SPLIT if s.method == METHOD_HEADING else METHOD_FALLBACK,
                number=s.number, parent_title=s.parent_title, part=i + 1, n_parts=n,
            ))
    return out


def segment_document(content: Optional[str]) -> Segmentation:
    """
    Segment ``content`` into ordered sections that cover it exactly once.

    Invariants (for non-empty content): ``sections[0].char_start == 0``,
    ``sections[-1].char_end == len(content)``, each section starts where the
    previous one ends, no section is empty, ``section_index`` is 0..n-1.
    """
    content = content or ""
    if not content:
        return Segmentation(sections=[], segmentation=SEGMENTATION_EMPTY, fallback_reason="empty content")

    headings = detect_headings(content)
    reason = None
    sections: list[Section] = []
    if len(headings) < MIN_HEADINGS:
        reason = f"{len(headings)} headings (< {MIN_HEADINGS})"
    else:
        sections = _sections_from_headings(content, headings)
        lengths = sorted(s.length for s in sections)
        if len(sections) < MIN_SECTIONS:
            reason = f"{len(sections)} sections after merging (< {MIN_SECTIONS})"
        elif lengths[len(lengths) // 2] < MIN_MEDIAN_SECTION_CHARS:
            reason = f"median section {lengths[len(lengths) // 2]} chars (< {MIN_MEDIAN_SECTION_CHARS})"

    if reason is not None:
        sections = _fallback_sections(content)
        segmentation = SEGMENTATION_FALLBACK
    else:
        sections = _split_long(content, sections)
        headed = sum(s.length for s in sections if s.method == METHOD_HEADING)
        segmentation = (
            SEGMENTATION_HEADINGS if headed >= MIN_HEADING_CHAR_SHARE * len(content) else SEGMENTATION_PARTIAL
        )
    for i, s in enumerate(sections):
        s.section_index = i
    return Segmentation(sections=sections, segmentation=segmentation, n_headings=len(headings), fallback_reason=reason)


def validate_coverage(content: str, sections: Sequence[Section]) -> None:
    """Raise AssertionError unless the sections tile ``content`` exactly once."""
    if not content:
        assert not sections, "empty content must have no sections"
        return
    assert sections, "non-empty content must have sections"
    assert sections[0].char_start == 0, "first section must start at 0"
    assert sections[-1].char_end == len(content), "last section must end at len(content)"
    for i, s in enumerate(sections):
        assert s.section_index == i, f"section_index {s.section_index} at position {i}"
        assert s.char_end > s.char_start, f"empty section {i}"
        assert s.kind in SECTION_KINDS, f"unknown kind {s.kind!r}"
        assert s.level in (1, 2), f"bad level {s.level}"
        if i:
            assert s.char_start == sections[i - 1].char_end, f"gap/overlap before section {i}"


# ---------------------------------------------------------------------------
# Chunk alignment and assignment
# ---------------------------------------------------------------------------

_LIGATURES = {
    "ﬀ": "ff", "ﬁ": "fi", "ﬂ": "fl", "ﬃ": "ffi", "ﬄ": "ffl", "ﬅ": "st", "ﬆ": "st",
}
_LIGATURE_RE = re.compile("[ﬀ-ﬆ]")
_TOKEN_RE = re.compile(r"\S+")


def _squash(text: str) -> tuple[str, list[int]]:
    """``text`` without whitespace and with ligatures expanded, plus for every
    character of the result the index in ``text`` it came from."""
    parts: list[str] = []
    index: list[int] = []
    for m in _TOKEN_RE.finditer(text):
        token, start = m.group(), m.start()
        if _LIGATURE_RE.search(token):
            for off, ch in enumerate(token):
                rep = _LIGATURES.get(ch, ch)
                parts.append(rep)
                index.extend([start + off] * len(rep))
        else:
            parts.append(token)
            index.extend(range(start, m.end()))
    return "".join(parts), index


def _squash_text(text: str) -> str:
    return _LIGATURE_RE.sub(lambda m: _LIGATURES[m.group()], _WS_RE.sub("", text))


def _nearest_occurrence(haystack: str, needle: str, hint: int) -> int:
    """Start of the occurrence of ``needle`` closest to ``hint`` (-1 if none)."""
    after = haystack.find(needle, max(0, hint))
    before = haystack.rfind(needle, 0, max(0, hint) + len(needle) - 1)
    if after == -1 or (before != -1 and hint - before <= after - hint):
        return before
    return after


def align_chunks(content: Optional[str], chunks: Iterable[dict]) -> list[AlignedChunk]:
    """
    Locate each chunk in ``content``.

    ``chunks``: dicts with ``chunk_id`` (or ``_key``), ``chunk_index``,
    ``char_start``, ``char_end`` and, if available, ``text``. Stored offsets are
    used only if they reproduce the text (``exact``) or as the place to start
    looking; otherwise the chunk is found by its text with whitespace and
    ligatures ignored (``realigned``), by its first/last ALIGN_ANCHOR_CHARS
    (``anchored``), or left on its stored offsets (``stored``).
    """
    content = content or ""
    squashed: Optional[tuple[str, list[int]]] = None
    out: list[AlignedChunk] = []
    for c in chunks:
        cid = c.get("chunk_id") or c.get("_key")
        idx = c.get("chunk_index")
        idx = idx if isinstance(idx, int) else len(out)
        start, end, text = c.get("char_start"), c.get("char_end"), c.get("text")
        has_offsets = (
            isinstance(start, int) and isinstance(end, int) and 0 <= start < end <= len(content)
        )
        if text and has_offsets:
            piece = content[start:end]
            if piece == text or ChunkingService.normalize(piece) == text:
                out.append(AlignedChunk(cid, idx, start, end, "exact"))
                continue
        if text and content:
            if squashed is None:
                squashed = _squash(content)
            sq, index = squashed
            needle = _squash_text(text)
            hint = bisect.bisect_left(index, start) if isinstance(start, int) and start >= 0 else 0
            if needle:
                p = _nearest_occurrence(sq, needle, hint)
                if p != -1:
                    out.append(AlignedChunk(cid, idx, index[p], index[p + len(needle) - 1] + 1, "realigned"))
                    continue
                if len(needle) > 2 * ALIGN_ANCHOR_CHARS:
                    p = _nearest_occurrence(sq, needle[:ALIGN_ANCHOR_CHARS], hint)
                    if p != -1:
                        tail = needle[-ALIGN_ANCHOR_CHARS:]
                        q = sq.find(tail, p, p + int(ALIGN_MAX_ANCHOR_SPAN * len(needle)))
                        last = (q + len(tail) - 1) if q != -1 else min(len(sq) - 1, p + len(needle) - 1)
                        out.append(AlignedChunk(cid, idx, index[p], index[last] + 1, "anchored"))
                        continue
        if has_offsets:
            out.append(AlignedChunk(cid, idx, start, end, "stored"))
        else:
            out.append(AlignedChunk(cid, idx, None, None, "unmapped"))
    return out


def assign_chunks_to_sections(
    sections: Sequence[Section],
    chunks: Iterable[Any],
) -> ChunkAssignment:
    """
    Assign each chunk to the section containing its midpoint.

    ``chunks``: AlignedChunk objects, or dicts / objects with ``chunk_id``,
    ``chunk_index``, ``char_start``, ``char_end``. Chunks overlap each other
    (128 characters) and section borders; the midpoint rule puts each chunk in
    exactly one section. Within a section chunk ids are ordered by position,
    then chunk_index. Chunks without offsets inside the sections are returned
    in ``unmapped``.
    """
    result = ChunkAssignment(chunk_ids_by_section={s.section_index: [] for s in sections})
    if not sections:
        result.unmapped = [_get(c, "chunk_id") for c in chunks]
        return result
    starts = [s.char_start for s in sections]
    lo, hi = sections[0].char_start, sections[-1].char_end
    placed: list[tuple[int, float, int, str]] = []
    for c in chunks:
        cid, start, end = _get(c, "chunk_id"), _get(c, "char_start"), _get(c, "char_end")
        if not isinstance(start, int) or not isinstance(end, int) or end < start:
            result.unmapped.append(cid)
            continue
        mid = (start + end) / 2
        if not (lo <= mid < hi):
            result.unmapped.append(cid)
            continue
        sec = sections[bisect.bisect_right(starts, mid) - 1]
        order = _get(c, "chunk_index")
        placed.append((sec.section_index, mid, order if isinstance(order, int) else 0, cid))
    for sec_index, _, _, cid in sorted(placed, key=lambda t: (t[0], t[1], t[2])):
        result.chunk_ids_by_section[sec_index].append(cid)
        result.section_by_chunk[cid] = sec_index
    return result


def _get(obj: Any, name: str) -> Any:
    if isinstance(obj, dict):
        return obj.get(name, obj.get("_key") if name == "chunk_id" else None)
    return getattr(obj, name, None)


# ---------------------------------------------------------------------------
# Storage
# ---------------------------------------------------------------------------

def section_documents(
    document_key: str,
    sections: Sequence[Section],
    assignment: Optional[ChunkAssignment] = None,
    segmentation: Optional[str] = None,
) -> tuple[list[dict], list[dict], list[dict]]:
    """
    (sections, section_of edges, chunk_in_section edges) as Arango documents.

    Keys are derivable: section ``<document_key>_sec_<n>``; its section_of edge
    has the same key; a chunk_in_section edge has its chunk's key (a chunk is
    in exactly one section), so re-running overwrites instead of duplicating.
    """
    assignment = assignment or ChunkAssignment()
    vertices, section_edges, chunk_edges = [], [], []
    for s in sections:
        key = section_key(document_key, s.section_index)
        chunk_ids = assignment.chunk_ids_by_section.get(s.section_index, [])
        vertices.append(SectionRecord(
            key=key, document_id=document_key, section_index=s.section_index, title=s.title, kind=s.kind,
            level=s.level, char_start=s.char_start, char_end=s.char_end, method=s.method, number=s.number,
            parent_title=s.parent_title, part=s.part, n_parts=s.n_parts, num_chunks=len(chunk_ids),
            segmentation=segmentation, segmenter_version=SEGMENTER_VERSION,
        ).to_arango())
        section_edges.append(SectionOfEdge(
            key=key, from_id=f"{SECTIONS_COLLECTION}/{key}", to_id=f"documents/{document_key}",
            section_index=s.section_index,
        ).to_arango())
        for position, cid in enumerate(chunk_ids):
            chunk_edges.append(ChunkInSectionEdge(
                key=cid, from_id=f"chunks/{cid}", to_id=f"{SECTIONS_COLLECTION}/{key}",
                document_id=document_key, position=position,
            ).to_arango())
    return vertices, section_edges, chunk_edges


def ensure_section_collections(db) -> None:
    """Create ``sections`` and its two edge collections if they do not exist."""
    if not db.has_collection(SECTIONS_COLLECTION):
        db.create_collection(SECTIONS_COLLECTION)
    for name in (SECTION_OF_COLLECTION, CHUNK_IN_SECTION_COLLECTION):
        if not db.has_collection(name):
            db.create_collection(name, edge=True)
    db.collection(SECTIONS_COLLECTION).add_index(
        {"type": "persistent", "fields": ["document_id", "section_index"], "name": "sections_document"}
    )
    db.collection(CHUNK_IN_SECTION_COLLECTION).add_index(
        {"type": "persistent", "fields": ["document_id"], "name": "chunk_in_section_document"}
    )


def write_section_index(db, document_key: str, vertices: list[dict], section_edges: list[dict],
                        chunk_edges: list[dict]) -> dict:
    """
    Replace the section index of one document.

    WRITES to ArangoDB. The caller is responsible for the production guard
    (``--apply --production`` and ``require_recent_backup``, as in
    scripts/build_section_index.py); ``ensure_section_collections`` must have
    been called. Existing sections and edges of the document are removed first
    because a new segmenter version may produce fewer sections than the old.
    """
    for collection in (CHUNK_IN_SECTION_COLLECTION, SECTIONS_COLLECTION):
        db.aql.execute(
            "FOR x IN @@c FILTER x.document_id == @d REMOVE x IN @@c",
            bind_vars={"@c": collection, "d": document_key},
        )
    db.aql.execute(
        "FOR x IN @@c FILTER x._to == @d REMOVE x IN @@c",
        bind_vars={"@c": SECTION_OF_COLLECTION, "d": f"documents/{document_key}"},
    )
    written = {}
    for collection, docs in (
        (SECTIONS_COLLECTION, vertices), (SECTION_OF_COLLECTION, section_edges),
        (CHUNK_IN_SECTION_COLLECTION, chunk_edges),
    ):
        if docs:
            db.collection(collection).import_bulk(docs, on_duplicate="replace", halt_on_error=True)
        written[collection] = len(docs)
    return written
