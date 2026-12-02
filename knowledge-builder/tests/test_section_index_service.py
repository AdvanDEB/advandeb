"""Tests for SectionIndexService: segmentation, chunk alignment, chunk mapping, storage docs.

The fixtures imitate what PDF extraction gives the library: no blank lines,
headings as plain short lines, numbered headings in several notations, glued
headings, reference lists that look like numbered headings.
"""

import importlib.util
import random
from argparse import Namespace
from pathlib import Path

import pytest

from advandeb_kb.models.section import SECTION_KINDS, section_key
from advandeb_kb.services import section_index_service as sis
from advandeb_kb.services.chunking_service import ChunkingService
from advandeb_kb.services.section_index_service import (
    align_chunks,
    assign_chunks_to_sections,
    canonical_kind,
    classify_kind,
    section_documents,
    segment_document,
    validate_coverage,
)

SENTENCES = [
    "The standard DEB model distinguishes structural volume and the reserve density of an individual.",
    "Growth is fuelled by reserve mobilisation, and the kappa-rule allocates a fixed fraction to soma.",
    "Experimental evidence points to developmental processes being heterochronic in many taxa.",
    "We focus on zebrafish since it is widely used to study development under controlled conditions.",
    "Maturity does not depend on food or temperature, contrary to age and to some extent length.",
    "The digestion efficiency was around one half while the growth efficiency was somewhat higher.",
]


def body(n_lines: int, seed: int = 0) -> str:
    """n_lines of wrapped body text, single newlines, the last line ends a sentence."""
    if n_lines == 0:
        return ""
    rng = random.Random(seed)
    return "\n".join(rng.choice(SENTENCES) for _ in range(n_lines)) + "\n"


def build(parts: list[tuple[str, int]], preamble_lines: int = 1) -> str:
    """A document: a title block, then (heading line, body lines) pairs."""
    text = "Developmental energetics of zebrafish\nA. Author, B. Author\n" + body(preamble_lines, 99)
    for i, (heading, n) in enumerate(parts):
        text += heading + "\n" + body(n, i)
    return text


def titles(seg) -> list[str]:
    return [((s.number + " ") if s.number else "") + s.title for s in seg.sections]


def check(content: str):
    seg = segment_document(content)
    validate_coverage(content, seg.sections)
    assert "".join(content[s.char_start:s.char_end] for s in seg.sections) == content
    return seg


# ---------------------------------------------------------------------------
# Kinds
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("title,kind", [
    ("Abstract", "abstract"), ("a b s t r a c t", "abstract"), ("SUMMARY", "abstract"),
    ("Introduction", "introduction"), ("Background", "introduction"),
    ("Materials and methods", "methods"), ("Material and Methods", "methods"), ("METHODS", "methods"),
    ("Results", "results"), ("Results and discussion", "results"), ("Discussion", "discussion"),
    ("Conclusions", "conclusion"), ("Concluding remarks", "conclusion"),
    ("References", "references"), ("Literature Cited", "references"), ("Bibliography", "references"),
    ("Acknowledgements", "acknowledgements"), ("Acknowledgments", "acknowledgements"),
    ("Appendix A", "appendix"), ("Supplementary material", "appendix"), ("Supporting Information", "appendix"),
    ("Data availability", "other"),
])
def test_canonical_kind(title, kind):
    assert canonical_kind(title) == kind
    assert classify_kind(title) == kind


@pytest.mark.parametrize("title", ["material", "conclusions", "Model description", "The results were clear",
                                   "Appendix C for the details of computation)"])
def test_not_canonical(title):
    assert canonical_kind(title) is None


@pytest.mark.parametrize("title,kind", [
    ("Model description", "methods"), ("Study area and sampling", "methods"), ("Statistical analysis", "methods"),
    ("Results of the mesocosm experiment", "results"), ("Discussion and outlook", "discussion"),
    ("Hypoxia and growth", "other"),
])
def test_classify_kind_by_prefix(title, kind):
    assert classify_kind(title) == kind
    assert classify_kind(title) in SECTION_KINDS


# ---------------------------------------------------------------------------
# Segmentation by headings
# ---------------------------------------------------------------------------

def test_numbered_headings_with_subsections():
    content = build([
        ("1. Introduction", 12), ("2. Materials and methods", 0), ("2.1. Study site", 8),
        ("2.2. Model description", 9), ("3. Results", 10), ("4. Discussion", 12),
        ("Acknowledgements", 4), ("References", 15),
    ])
    seg = check(content)
    assert seg.segmentation == "headings"
    assert titles(seg) == [
        "1 Introduction", "2.1 Study site", "2.2 Model description", "3 Results", "4 Discussion",
        "Acknowledgements", "References",
    ]
    by_title = {s.title: s for s in seg.sections}
    # the short preamble went into the first section, which therefore starts at 0
    assert by_title["Introduction"].char_start == 0
    # a bare parent heading is merged into its first child, which keeps it as parent
    assert by_title["Study site"].level == 2
    assert by_title["Study site"].parent_title == "Materials and methods"
    assert content[by_title["Study site"].char_start:].startswith("2. Materials and methods\n2.1. Study site")
    # "Study site" is not a canonical name: it inherits the kind of its parent
    assert by_title["Study site"].kind == "methods"
    assert [s.kind for s in seg.sections] == [
        "introduction", "methods", "methods", "results", "discussion", "acknowledgements", "references"]
    assert all(s.method == "heading" for s in seg.sections)
    assert by_title["Results"].level == 1 and by_title["Results"].number == "3"


def test_front_matter_is_its_own_section_when_long_enough():
    content = build([("1. Introduction", 10), ("2. Methods", 10), ("3. Results", 10)], preamble_lines=6)
    seg = check(content)
    assert seg.sections[0].title == "Front matter"
    assert seg.sections[0].method == "fallback" and seg.sections[0].kind == "other"
    assert content[seg.sections[1].char_start:].startswith("1. Introduction")


@pytest.mark.parametrize("notation", ["{n}. {t}", "{n} {t}", "{n} | {t}", "{n} |{t}", "{n}.{t}", "{n}.  {t}"])
def test_numbering_notations(notation):
    names = ["Introduction", "Methods", "Results", "Discussion"]
    content = build([(notation.format(n=i + 1, t=t), 8) for i, t in enumerate(names)])
    seg = check(content)
    assert seg.segmentation == "headings"
    assert [s.title for s in seg.sections] == names
    assert [s.number for s in seg.sections] == ["1", "2", "3", "4"]


def test_all_caps_headings():
    content = build([
        ("INTRODUCTION", 10), ("THE EXTRAPOLATION PROBLEM", 9), ("DEMANDS ON THE PROCESS MODEL", 9),
        ("CONCLUDING REMARKS", 6), ("REFERENCES", 10),
    ], preamble_lines=14)
    seg = check(content)
    assert seg.segmentation == "headings"
    assert titles(seg)[1:] == ["INTRODUCTION", "THE EXTRAPOLATION PROBLEM", "DEMANDS ON THE PROCESS MODEL",
                               "CONCLUDING REMARKS", "REFERENCES"]
    assert [s.kind for s in seg.sections][1:] == ["introduction", "other", "other", "conclusion", "references"]
    assert all(s.level == 1 for s in seg.sections)


def test_line_numbered_manuscript_headings():
    # every line of a review manuscript carries its line number in front
    content = build([("28 INTRODUCTION", 10), ("80 THE EXTRAPOLATION PROBLEM", 10),
                     ("247 CONCLUDING REMARKS", 8), ("272 REFERENCES", 8)], preamble_lines=14)
    seg = check(content)
    assert titles(seg)[1:] == ["INTRODUCTION", "THE EXTRAPOLATION PROBLEM", "CONCLUDING REMARKS", "REFERENCES"]
    assert all(s.number is None for s in seg.sections)


def test_trailing_line_numbers_are_stripped_from_numbered_headings():
    content = build([("1 Introduction 37", 10), ("2 Methods 104", 0), ("2.1 Sampling 106", 8),
                     ("3 Results 208", 9), ("4 Discussion 242", 9), ("References 341", 9)])
    seg = check(content)
    assert titles(seg) == ["1 Introduction", "2.1 Sampling", "3 Results", "4 Discussion", "References"]
    assert seg.sections[-1].kind == "references"


def test_glued_numbered_headings_are_split():
    content = build([("1. Introduction", 10), ("2. Material and methods2.1. Mesocosm experiment", 8),
                     ("2.2. Model description", 8), ("3. Results3.1. Exposure scenarios", 8), ("4. Discussion", 8)])
    seg = check(content)
    assert titles(seg) == ["1 Introduction", "2.1 Mesocosm experiment", "2.2 Model description",
                           "3.1 Exposure scenarios", "4 Discussion"]
    assert seg.sections[1].parent_title == "Material and methods"
    assert seg.sections[3].kind == "results"


def test_glued_canonical_names():
    content = build([("AbstractUsing zebrafish as a case study we show that maturity is a useful metric.", 6),
                     ("1. IntroductionTheoretical progress in the analysis of these processes lags behind.", 8),
                     ("2. Methods", 8), ("3. Results", 8)], preamble_lines=0)
    seg = check(content)
    assert [s.kind for s in seg.sections] == ["abstract", "introduction", "methods", "results"]
    assert seg.sections[0].title == "Abstract"


def test_reference_list_does_not_become_headings():
    refs = "\n".join(
        f"{i}. {name} 2012 Mechanisms for insulin resistance: common threads\nand missing links. Cell 148, 852–871."
        for i, name in enumerate(["Zeevi D et al.", "Bengio Y, Goodfellow IJ.", "Bishop CM.", "Friedman J, Hastie T.",
                                  "Murphy KP.", "Samuel VT, Shulman GI.", "Strogatz SH.", "Frayn KN."], 1)
    ) + "\n"
    content = build([("1. Introduction", 10), ("2. Models of endocrine feedback", 10), ("3. Body composition", 10),
                     ("4. Conclusion", 8)]) + "References\n" + refs + "7. Nonlinear dynamics and chaos\n" + body(4)
    seg = check(content)
    assert titles(seg) == ["1 Introduction", "2 Models of endocrine feedback", "3 Body composition",
                           "4 Conclusion", "References"]
    assert seg.sections[-1].kind == "references"
    assert seg.sections[-1].char_end == len(content)


def test_numbered_enumeration_does_not_break_the_chain():
    items = "".join(f"{i}. To develop new methods for assessing the cumulative risks\nof combined exposures.\n"
                    for i in range(1, 8))
    content = build([("1. Introduction", 6), ("1.1. Background", 8)]) + "1.2. The project\n" + body(3) + items \
        + build([("2. Risk assessment of chemical mixtures", 8), ("2.1. Mixture experiments", 8),
                 ("3. Combinations of stressors", 8), ("4. Discussion", 8)], preamble_lines=0).split("\n", 2)[2]
    seg = check(content)
    numbers = [s.number for s in seg.sections if s.number]
    assert numbers == ["1", "1.1", "1.2", "2", "2.1", "3", "4"]


def test_table_rows_are_not_a_numbering_chain():
    rows = "2 Time-varying\n4 Other environmental\n5 Extrapolate across\n6 Extrapolate across\n7 Extrapolate over\n"
    content = build([("Abstract", 5), ("Introduction", 10)]) + rows + body(30)
    assert all(s.number is None for s in check(content).sections)


def test_table_of_contents_with_dot_leaders_is_ignored():
    toc = "".join(f"{n} {t} ........................ {p}\n" for n, t, p in
                  [("1.", "Introduction", 3), ("2.", "Methods", 7), ("3.", "Results", 12), ("4.", "Discussion", 20)])
    content = "Guidance document\n" + toc + build(
        [("1. Introduction", 10), ("2. Methods", 10), ("3. Results", 10), ("4. Discussion", 10)], preamble_lines=0)
    seg = check(content)
    intro = next(s for s in seg.sections if s.title == "Introduction")
    assert content[intro.char_start:intro.char_end].count("\n") > 5      # the body one, not the TOC line
    assert titles(seg)[-3:] == ["2 Methods", "3 Results", "4 Discussion"]


def test_unnumbered_title_lines_between_paragraphs():
    # a review: no numbers, no canonical names in the body, no blank lines
    content = build([("Introduction", 10), ("Evolutionary responses to changing climates", 12),
                     ("Thermal performance curves", 12), ("Concluding remarks", 6), ("References", 8)],
                    preamble_lines=14)
    seg = check(content)
    assert titles(seg)[1:] == ["Introduction", "Evolutionary responses to changing climates",
                               "Thermal performance curves", "Concluding remarks", "References"]
    assert all(s.level == 1 for s in seg.sections)


def test_unnumbered_subsections_in_an_imrad_paper_are_level_2():
    content = build([("Introduction", 10), ("Methods", 6), ("Stochastic dynamic programming", 8),
                     ("Simulated scenarios", 8), ("Results", 6), ("Disturbance scenarios", 8), ("Discussion", 10)])
    seg = check(content)
    by_title = {s.title: s for s in seg.sections}
    assert by_title["Simulated scenarios"].level == 2
    assert by_title["Simulated scenarios"].kind == "methods"
    assert by_title["Simulated scenarios"].parent_title == "Methods"
    assert by_title["Disturbance scenarios"].kind == "results"
    assert by_title["Discussion"].level == 1


def test_blank_line_separated_headings():
    paragraphs = lambda n, seed: "\n\n".join(" ".join(SENTENCES) for _ in range(n))  # noqa: E731
    content = "A report on growth\n\n" + "\n\n".join(
        f"{h}\n\n{paragraphs(3, i)}" for i, h in enumerate(
            ["Overview of the approach", "Growth and somatic maintenance", "Maturity and reproduction"])) + "\n"
    seg = check(content)
    assert seg.segmentation == "headings"
    assert [s.title for s in seg.sections][-3:] == [
        "Overview of the approach", "Growth and somatic maintenance", "Maturity and reproduction"]


def test_chapter_heading_is_joined_with_its_title_line():
    content = build([("CHAPTER 1", 0), ("INTRODUCTION", 12), ("CHAPTER 2", 0), ("MODEL SPECIFICATION AND DATA", 12),
                     ("REFERENCES", 8)], preamble_lines=14)
    seg = check(content)
    assert "CHAPTER 1: INTRODUCTION" in titles(seg)
    assert "CHAPTER 2: MODEL SPECIFICATION AND DATA" in titles(seg)


def test_long_section_is_split_into_windows():
    content = build([("1. Introduction", 10), ("2. Methods", 10), ("3. Results", 400), ("4. Discussion", 10)])
    seg = check(content)
    parts = [s for s in seg.sections if s.method == "heading_split"]
    assert len(parts) >= 3 and all(s.kind == "results" and s.number == "3" for s in parts)
    assert [s.part for s in parts] == list(range(1, len(parts) + 1))
    assert all(s.n_parts == len(parts) for s in parts)
    assert parts[0].title == f"Results (part 1/{len(parts)})"
    assert max(s.length for s in seg.sections) <= sis.MAX_SECTION_CHARS
    # windows end at line ends
    assert all(content[s.char_end - 1] == "\n" for s in parts)


def test_mostly_windows_document_is_partial():
    content = body(300, 5) + "Acknowledgements\n" + body(4) + "Data availability\n" + body(4) + "References\n" + body(8)
    seg = check(content)
    assert seg.segmentation == "partial"
    assert seg.sections[0].title.startswith("Front matter (part 1/")
    assert [s.kind for s in seg.sections][-3:] == ["acknowledgements", "other", "references"]


# ---------------------------------------------------------------------------
# Fallback
# ---------------------------------------------------------------------------

def test_no_headings_falls_back_to_windows():
    content = body(250, 3)
    seg = check(content)
    assert seg.segmentation == "fallback" and "headings" in seg.fallback_reason
    n = len(seg.sections)
    assert n == round(len(content) / sis.FALLBACK_WINDOW_CHARS)
    assert [s.title for s in seg.sections] == [f"Part {i + 1} of {n}" for i in range(n)]
    assert all(s.method == "fallback" and s.kind == "other" and s.level == 1 for s in seg.sections)
    assert all(abs(s.length - sis.FALLBACK_WINDOW_CHARS) <= 2 * sis.WINDOW_SNAP_CHARS for s in seg.sections)


def test_fallback_without_any_whitespace():
    content = "x" * 20_000
    seg = check(content)
    assert seg.segmentation == "fallback" and len(seg.sections) == 3


def test_short_document_is_one_section():
    content = "Erratum\n" + body(5)
    seg = check(content)
    assert [s.title for s in seg.sections] == ["Full text"]
    assert (seg.sections[0].char_start, seg.sections[0].char_end) == (0, len(content))


def test_two_headings_are_not_enough():
    seg = check(body(40) + "Acknowledgements\n" + body(4) + "References\n" + body(10))
    assert seg.segmentation == "fallback" and seg.n_headings == 2


def test_over_segmentation_falls_back():
    # short "headed" paragraphs: a glossary, not a document structure
    content = "".join(f"{i}. Parameter group {chr(64 + i)}\n" + body(3, i) for i in range(1, 12))
    seg = check(content)
    assert seg.segmentation == "fallback" and "median" in seg.fallback_reason


@pytest.mark.parametrize("content", ["", None])
def test_empty_content(content):
    seg = segment_document(content)
    assert seg.sections == [] and seg.segmentation == "empty"
    validate_coverage("", seg.sections)


# ---------------------------------------------------------------------------
# Coverage invariants
# ---------------------------------------------------------------------------

def test_every_character_is_covered_exactly_once_on_random_documents():
    rng = random.Random(7)
    heads = ["1. Introduction", "2. Methods", "2.1. Study site", "3. Results", "DISCUSSION OF RESULTS", "References",
             "Abstract", "4 | DISCUSSION", "Appendix A", "12 March 2012", "R / L3", "PAL, PAN, SAH, SIN", "", "   ",
             "Thermal performance curves", "3.Results", "Fig. 2", "\f", "Chapter 3", "1.1", "2.5.1"]
    for trial in range(60):
        pieces = []
        for _ in range(rng.randint(0, 40)):
            pieces.append(rng.choice(heads))
            pieces.append(body(rng.randint(0, 60), rng.randint(0, 999)).rstrip("\n") if rng.random() < 0.8 else "")
        content = rng.choice(["\n", "\n\n", "\r\n"]).join(pieces)
        seg = segment_document(content)
        validate_coverage(content, seg.sections)
        counts = [0] * len(content)
        for s in seg.sections:
            for i in range(s.char_start, s.char_end):
                counts[i] += 1
        assert all(c == 1 for c in counts), trial
        assert all(s.kind in SECTION_KINDS and s.level in (1, 2) for s in seg.sections)
        assert all(s.length <= sis.MAX_SECTION_CHARS for s in seg.sections if seg.segmentation != "fallback")


def test_segmentation_is_deterministic():
    content = build([("1. Introduction", 10), ("2. Methods", 10), ("3. Results", 10)])
    assert [s.to_dict() for s in segment_document(content).sections] == \
           [s.to_dict() for s in segment_document(content).sections]


def test_validate_coverage_rejects_gaps_and_overlaps():
    content = build([("1. Introduction", 10), ("2. Methods", 10), ("3. Results", 10)])
    sections = segment_document(content).sections
    sections[1].char_start += 1
    with pytest.raises(AssertionError):
        validate_coverage(content, sections)


# ---------------------------------------------------------------------------
# Chunk mapping
# ---------------------------------------------------------------------------

PAPER = build([("1. Introduction", 12), ("2. Materials and methods", 0), ("2.1. Study site", 8),
               ("2.2. Model description", 9), ("3. Results", 10), ("4. Discussion", 12), ("References", 15)])


def test_chunks_of_the_fixed_chunker_are_exact_and_all_mapped():
    sections = segment_document(PAPER).sections
    chunks = ChunkingService().chunk_document(PAPER, "doc1")
    aligned = align_chunks(PAPER, [
        {"chunk_id": c.chunk_id, "chunk_index": c.chunk_index, "char_start": c.char_start,
         "char_end": c.char_end, "text": c.text} for c in chunks])
    assert {a.status for a in aligned} == {"exact"}
    result = assign_chunks_to_sections(sections, aligned)
    assert result.unmapped == []
    assert sorted(result.section_by_chunk) == sorted(c.chunk_id for c in chunks)
    # every chunk is in exactly one section, the one holding its midpoint
    flat = [cid for s in sections for cid in result.chunk_ids_by_section[s.section_index]]
    assert len(flat) == len(set(flat)) == len(chunks)
    for c in chunks:
        s = sections[result.section_by_chunk[c.chunk_id]]
        assert s.char_start <= (c.char_start + c.char_end) / 2 < s.char_end
    # ordered within a section, and sections in document order
    assert flat == [c.chunk_id for c in chunks]
    # the mapping needs offsets only: Chunk objects work as they are, without text
    assert assign_chunks_to_sections(sections, chunks).section_by_chunk == result.section_by_chunk


def test_midpoint_rule_at_a_section_border():
    sections = [sis.Section(0, "A", "other", 1, 0, 100, "heading"), sis.Section(1, "B", "other", 1, 100, 200, "heading")]
    chunks = [{"chunk_id": "c0", "chunk_index": 0, "char_start": 60, "char_end": 139},    # mid 99.5 -> A
              {"chunk_id": "c1", "chunk_index": 1, "char_start": 60, "char_end": 140},    # mid 100  -> B
              {"chunk_id": "c2", "chunk_index": 2, "char_start": 150, "char_end": 260},   # mid 205  -> outside
              {"chunk_id": "c3", "chunk_index": 3, "char_start": None, "char_end": None}]
    result = assign_chunks_to_sections(sections, chunks)
    assert result.chunk_ids_by_section == {0: ["c0"], 1: ["c1"]}
    assert result.unmapped == ["c2", "c3"]


def test_no_sections_means_all_chunks_unmapped():
    result = assign_chunks_to_sections([], [{"chunk_id": "c0", "chunk_index": 0, "char_start": 0, "char_end": 5}])
    assert result.unmapped == ["c0"] and result.chunk_ids_by_section == {}


def _old_chunker_chunks(content: str, size: int = 450, step: int = 330, drift: int = 0) -> list[dict]:
    """Chunks as the old chunker stored them: line breaks removed from the text
    (words glued), offsets drifting away from the content."""
    chunks = []
    for i, start in enumerate(range(0, len(content) - 50, step)):
        glued = content[start:start + size].replace("\n", "")
        shift = (i * drift) // 10
        chunks.append({"chunk_id": f"doc1_chunk_{i}", "chunk_index": i, "char_start": max(0, start - shift),
                       "char_end": max(1, start - shift + len(glued)), "text": glued, "_true": (start, start + size)})
    return chunks


def test_glued_chunks_with_drifting_offsets_are_relocated_by_text():
    chunks = _old_chunker_chunks(PAPER, drift=40)
    aligned = align_chunks(PAPER, chunks)
    assert {a.status for a in aligned} <= {"realigned", "exact"}
    assert sum(a.status == "realigned" for a in aligned) > len(chunks) * 0.9
    for a, c in zip(aligned, chunks):
        true_start, true_end = c["_true"]
        assert abs(a.char_start - true_start) <= 1 and abs(a.char_end - min(true_end, len(PAPER))) <= 1
        # the relocated span holds exactly the chunk's text, whitespace aside
        assert "".join(PAPER[a.char_start:a.char_end].split()) == "".join(c["text"].split())
    sections = segment_document(PAPER).sections
    assert assign_chunks_to_sections(sections, aligned).unmapped == []


def test_repeated_text_is_located_near_the_stored_offset():
    paragraph = "The same boilerplate sentence appears on every page of this report.\n"
    content = (paragraph + body(20, 1)) * 5
    second = content.index(paragraph, len(content) // 2)
    aligned = align_chunks(content, [{"chunk_id": "c", "chunk_index": 0, "char_start": second + 30,
                                      "char_end": second + 90, "text": paragraph.replace(" ", "")}])
    assert aligned[0].status == "realigned" and aligned[0].char_start == second


def test_ligatures_do_not_prevent_alignment():
    content = "Zebraﬁsh deﬁne the eﬃciency of digestion in the ﬂow of energy.\n" + body(5)
    aligned = align_chunks(content, [{"chunk_id": "c", "chunk_index": 0, "char_start": 3, "char_end": 40,
                                      "text": "Zebrafish define the efficiency of digestion"}])
    assert aligned[0].status == "realigned"
    assert content[aligned[0].char_start:aligned[0].char_end] == "Zebraﬁsh deﬁne the eﬃciency of digestion"


def test_partially_matching_chunk_is_anchored():
    start = PAPER.index("2.1. Study site")
    text = PAPER[start:start + 400]
    damaged = text[:200] + " [OCR NOISE] " + text[200:]
    aligned = align_chunks(PAPER, [{"chunk_id": "c", "chunk_index": 0, "char_start": 0, "char_end": 10,
                                    "text": damaged}])
    assert aligned[0].status == "anchored"
    assert aligned[0].char_start == start and abs(aligned[0].char_end - (start + 400)) <= 1


def test_unfindable_text_keeps_stored_offsets_or_is_unmapped():
    aligned = align_chunks(PAPER, [
        {"chunk_id": "a", "chunk_index": 0, "char_start": 10, "char_end": 60, "text": "text from another paper " * 6},
        {"chunk_id": "b", "chunk_index": 1, "char_start": 10, "char_end": len(PAPER) + 99, "text": "zzz qqq " * 20},
        {"chunk_id": "c", "chunk_index": 2, "char_start": 10, "char_end": 60},      # no text given
    ])
    assert [(a.status, a.char_start) for a in aligned] == [("stored", 10), ("unmapped", None), ("stored", 10)]
    assert align_chunks("", [{"chunk_id": "a", "chunk_index": 0, "char_start": 0, "char_end": 5, "text": "x"}])[0] \
        .status == "unmapped"


# ---------------------------------------------------------------------------
# Storage documents and the writer
# ---------------------------------------------------------------------------

def test_section_key_scheme():
    assert section_key("69d443d7915338a7a9da8c2f", 12) == "69d443d7915338a7a9da8c2f_sec_12"


def test_section_documents():
    seg = segment_document(PAPER)
    chunks = ChunkingService().chunk_document(PAPER, "doc1")
    assignment = assign_chunks_to_sections(seg.sections, chunks)
    vertices, section_edges, chunk_edges = section_documents("doc1", seg.sections, assignment, seg.segmentation)

    assert [v["_key"] for v in vertices] == [f"doc1_sec_{i}" for i in range(len(seg.sections))]
    v = vertices[1]
    s = seg.sections[1]
    assert (v["document_id"], v["title"], v["kind"], v["level"]) == ("doc1", s.title, s.kind, s.level)
    assert PAPER[v["char_start"]:v["char_end"]] == PAPER[s.char_start:s.char_end]
    assert v["segmenter_version"] == sis.SEGMENTER_VERSION and v["segmentation"] == "headings"
    assert v["num_chunks"] == len(assignment.chunk_ids_by_section[1])
    assert "text" not in v and "content" not in v
    assert sum(v["num_chunks"] for v in vertices) == len(chunks)

    assert [(e["_key"], e["_from"], e["_to"]) for e in section_edges] == [
        (f"doc1_sec_{i}", f"sections/doc1_sec_{i}", "documents/doc1") for i in range(len(seg.sections))]

    assert len(chunk_edges) == len(chunks)
    assert {e["_key"] for e in chunk_edges} == {c.chunk_id for c in chunks}     # one edge per chunk
    for e in chunk_edges:
        assert e["_from"] == f"chunks/{e['_key']}" and e["document_id"] == "doc1"
        assert e["_to"] == f"sections/doc1_sec_{assignment.section_by_chunk[e['_key']]}"
    first = [e for e in chunk_edges if e["_to"] == "sections/doc1_sec_0"]
    assert [e["position"] for e in first] == list(range(len(first)))


class _FakeCollection:
    def __init__(self):
        self.docs, self.indexes = {}, []

    def import_bulk(self, docs, on_duplicate=None, halt_on_error=None):
        assert on_duplicate == "replace"
        for d in docs:
            self.docs[d["_key"]] = d

    def add_index(self, spec):
        self.indexes.append(spec)


class _FakeAql:
    def __init__(self, db):
        self.db = db

    def execute(self, query, bind_vars=None):
        assert "REMOVE" in query
        coll = self.db.collections[bind_vars["@c"]]
        field = "_to" if "x._to" in query else "document_id"
        for key in [k for k, d in coll.docs.items() if d.get(field) == bind_vars["d"]]:
            del coll.docs[key]


class _FakeDb:
    def __init__(self):
        self.collections, self.edge = {}, set()
        self.aql = _FakeAql(self)

    def has_collection(self, name):
        return name in self.collections

    def create_collection(self, name, edge=False):
        self.collections[name] = _FakeCollection()
        if edge:
            self.edge.add(name)

    def collection(self, name):
        return self.collections[name]


def test_writer_replaces_a_documents_sections():
    db = _FakeDb()
    sis.ensure_section_collections(db)
    sis.ensure_section_collections(db)      # idempotent
    assert set(db.collections) == {"sections", "section_of", "chunk_in_section"}
    assert db.edge == {"section_of", "chunk_in_section"}

    seg = segment_document(PAPER)
    chunks = ChunkingService().chunk_document(PAPER, "doc1")
    docs = section_documents("doc1", seg.sections, assign_chunks_to_sections(seg.sections, chunks), seg.segmentation)
    other = section_documents("doc2", seg.sections[:2])
    sis.write_section_index(db, "doc2", *other)
    written = sis.write_section_index(db, "doc1", *docs)
    assert written == {"sections": len(seg.sections), "section_of": len(seg.sections), "chunk_in_section": len(chunks)}

    # a later run with fewer sections leaves no stale rows, and does not touch doc2
    fewer = segment_document(body(30) + "Front\n")     # one "Full text" section
    docs2 = section_documents("doc1", fewer.sections, assign_chunks_to_sections(fewer.sections, chunks[:3]))
    sis.write_section_index(db, "doc1", *docs2)
    assert sorted(db.collection("sections").docs) == ["doc1_sec_0", "doc2_sec_0", "doc2_sec_1"]
    assert sorted(db.collection("section_of").docs) == ["doc1_sec_0", "doc2_sec_0", "doc2_sec_1"]
    assert len(db.collection("chunk_in_section").docs) == 3


# ---------------------------------------------------------------------------
# CLI guard
# ---------------------------------------------------------------------------

@pytest.fixture(scope="module")
def cli():
    path = Path(__file__).resolve().parents[1] / "scripts" / "build_section_index.py"
    spec = importlib.util.spec_from_file_location("build_section_index", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_cli_refuses_production_writes(cli, tmp_path, monkeypatch):
    monkeypatch.setenv("ADVANDEB_BACKUP_DIR", str(tmp_path))     # no backups here
    base = dict(arango_db="advandeb_kb", backup_max_age_hours=26.0)
    cli.guard_arango_writes(Namespace(apply=False, production=False, **base))          # dry run: fine
    with pytest.raises(SystemExit, match="without --production"):
        cli.guard_arango_writes(Namespace(apply=True, production=False, **base))
    from advandeb_kb.backup_guard import NoRecentBackupError
    with pytest.raises(NoRecentBackupError):
        cli.guard_arango_writes(Namespace(apply=True, production=True, **base))
    # a scratch database needs neither
    cli.guard_arango_writes(Namespace(apply=True, production=False, arango_db="advandeb_kb_scratch",
                                      backup_max_age_hours=26.0))
    assert not cli.is_scratch("advandeb_kb") and cli.is_scratch("advandeb_kb_sections_scratch")


def test_cli_process_document_is_pure_and_consistent(cli):
    chunks = _old_chunker_chunks(PAPER, drift=40)
    for c in chunks:
        c["_key"] = c["chunk_id"]
    result = cli.process_document({"_key": "doc1", "title": "T", "content": PAPER, "num_chunks": len(chunks)},
                                  chunks, verify=True)
    info = result["info"]
    assert info["n_chunks"] == info["n_chunks_mapped"] == len(chunks) and info["n_chunks_unmapped"] == 0
    assert info["chunk_keys_derive_from_document_key"] and info["duplicate_chunk_indexes"] == 0
    rows = cli.section_rows("doc1", result)
    assert sum(r["n_chunks"] for r in rows) == len(chunks)
    assert rows[0]["section_key"] == "doc1_sec_0" and "text" not in rows[0]
    stored = cli.process_document({"_key": "doc1", "content": PAPER}, chunks, verify=False)
    assert stored["info"]["chunk_alignment"]["stored"] == len(chunks)
