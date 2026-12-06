"""Sprints 2 and 3: objectives and endpoints, eligibility criteria, interventions,
arms, epochs and the overall study design, each item cited to a PDF page.

One model call reads the synopsis, the objectives and endpoints, the eligibility
criteria and the study design sections (found by headings). Every item is then
checked against its cited page, like the Sprint 1 fields."""

import json
import re

import fields as F
import llm
import parse

MAX_PAGES = 32
MAX_ELIGIBILITY_PAGES = 12

_CITE = {"page": {"type": "integer"}, "source_text": {"type": "string"}}
_REQ = ["page", "source_text"]


def _obj(props, required):
    return {"type": "object", "additionalProperties": False,
            "properties": {**props, **_CITE}, "required": required + _REQ}


def _enum(*values):
    return {"type": "string", "enum": list(values)}


SCHEMA = {"type": "object", "additionalProperties": False,
          "required": ["objectives", "eligibility", "interventions", "arms", "epochs", "design"],
          "properties": {
    "objectives": {"type": "array", "items": _obj({
        "level": _enum("primary", "secondary", "exploratory"), "text": {"type": "string"},
        "endpoints": {"type": "array", "items": _obj({"text": {"type": "string"}}, ["text"])}},
        ["level", "text", "endpoints"])},
    "eligibility": {"type": "array", "items": _obj({
        "category": _enum("inclusion", "exclusion"), "number": {"type": "string"},
        "text": {"type": "string"}}, ["category", "number", "text"])},
    "interventions": {"type": "array", "items": _obj({
        "name": {"type": "string"},
        "role": _enum("investigational", "placebo", "active comparator", "background", "rescue", "other"),
        "type": _enum("drug", "biological", "device", "procedure", "behavioral", "other"),
        "dose": {"type": "string"}, "route": {"type": "string"}, "frequency": {"type": "string"}},
        ["name", "role", "type", "dose", "route", "frequency"])},
    "arms": {"type": "array", "items": _obj({
        "name": {"type": "string"},
        "type": _enum("investigational", "placebo control", "active comparator", "no intervention", "other"),
        "description": {"type": "string"},
        "interventions": {"type": "array", "items": {"type": "string"}}},
        ["name", "type", "description", "interventions"])},
    "epochs": {"type": "array", "items": _obj({
        "name": {"type": "string"},
        "type": _enum("screening", "run-in", "treatment", "blinded treatment", "open label treatment",
                      "follow-up", "long-term follow-up", "washout", "other"),
        "description": {"type": "string"}}, ["name", "type", "description"])},
    "design": _obj({
        "model": _enum("parallel", "crossover", "factorial", "single group", "other"),
        "blinding": _enum("double blind", "single blind", "observer blind", "open label", "other"),
        "randomized": {"type": "boolean"}, "planned_enrollment": {"type": "integer"},
        "healthy_volunteers": {"type": "boolean"}},
        ["model", "blinding", "randomized", "planned_enrollment", "healthy_volunteers"]),
}}

SECTIONS = {"objectives": "Objectives and endpoints", "eligibility": "Eligibility criteria",
            "interventions": "Interventions", "arms": "Arms", "epochs": "Epochs (study periods)"}


def _is_toc(text):
    return text.count("....") > 8 or len(re.findall(r"\.{5,}\s*\d+", text)) > 5


def pages_to_read(texts):
    """Synopsis pages, plus the pages after headings for objectives, eligibility and
    design, skipping the table of contents. Returns sorted 1-based page numbers."""
    pages = set(range(1, min(F.FIRST_PAGES, len(texts)) + 1))
    headings = [(r"objectives\s+and\s+endpoints", 3), (r"overall\s+design", 3), (r"study\s+intervention\(?s?\)?\s+administered", 2),
                (r"scientific\s+rationale\s+for\s+study\s+design", 1)]
    eligibility = eligibility_sections(texts)
    if not eligibility:  # no clear headings: first mention, as a last resort
        headings.append((r"inclusion\s+criteria", 7))
    for pattern, span in headings:
        for i, t in enumerate(texts, start=1):
            if i > F.FIRST_PAGES and not _is_toc(t) and re.search(pattern, t, re.I):
                pages.update(range(i, min(i + span, len(texts) + 1)))
                break
    must = {p for start, end, _ in eligibility.values() for p in range(start, end + 1)}
    rest = [p for p in sorted(pages) if p not in must]
    return sorted(must | set(rest[:max(MAX_PAGES - len(must), 0)]))


def _heading(texts, word, start):
    """(page, position after it, section number) of a line that is only the heading,
    for example '5.2 Exclusion Criteria'. A mention inside a sentence does not count."""
    pattern = rf"^[ \t]*(?:(\d+(?:\.\d+)*)\.?\s+)?{word}\s+criteria[ \t]*:?[ \t]*$"
    for p in range(start, len(texts) + 1):
        if not _is_toc(texts[p - 1]):
            m = re.search(pattern, texts[p - 1], re.I | re.M)
            if m:
                return p, m.end(), m.group(1) or ""
    return None


def eligibility_sections(texts):
    """{"inclusion": (first page, last page, text), "exclusion": ...}, or {} when the two
    headings are not found. Exclusion runs to the next section number, such as 5.3 after 5.2."""
    inc = _heading(texts, "inclusion", F.FIRST_PAGES + 1)
    exc = inc and _heading(texts, "exclusion", inc[0])
    if not exc or exc[0] - inc[0] > MAX_ELIGIBILITY_PAGES:
        return {}

    def join(first, start, last, end):
        parts = [texts[p - 1] for p in range(first, last + 1)]
        parts[-1] = parts[-1][:end]
        parts[0] = parts[0][start:]
        return "\n".join(parts)

    nums = [int(n) for n in exc[2].split(".")] if exc[2] else []
    nexts = [".".join(map(str, nums[:i] + [nums[i] + 1])) for i in range(len(nums) - 1, 0, -1)]
    last, end = min(exc[0] + MAX_ELIGIBILITY_PAGES - 1, len(texts)), None
    if nexts:
        stop = re.compile(rf"^[ \t]*(?:{'|'.join(map(re.escape, nexts))})\.?[ \t]*\n?[ \t]*[A-Z]", re.M)
        for p in range(exc[0], last + 1):
            m = stop.search(texts[p - 1], exc[1] if p == exc[0] else 0)
            if m:
                last, end = p, m.start()
                break
    return {"inclusion": (inc[0], exc[0], join(inc[0], inc[1], exc[0], exc[1])),
            "exclusion": (exc[0], last, join(exc[0], exc[1], last, end))}


def source_counts(texts):
    """How many numbered criteria the protocol itself lists (1, 2, 3... or I 01, E 01...).
    A rough count to catch missing ones; a category is left out when none are numbered."""
    counts = {}
    for cat, (_, _, text) in eligibility_sections(texts).items():
        n = 0
        for m in re.finditer(r"^[ \t]*(?:[IE][ \t]*)?0?(\d{1,2})[.)](?!\d)", text, re.M):
            n += int(m.group(1)) == n + 1
        if n:
            counts[cat] = n
    return counts


def completeness_warnings(d, texts):
    """Plain messages when eligibility criteria look missing from the extracted design."""
    source = source_counts(texts)
    out = []
    for cat in ["inclusion", "exclusion"]:
        got, want = sum(c["category"] == cat for c in d["eligibility"]), source.get(cat)
        if got == 0:
            out.append(f"No {cat} criteria were extracted"
                       + (f", but the protocol lists about {want}." if want else "."))
        elif want and want - got > max(1, 0.1 * want):
            out.append(f"Only {got} {cat} criteria were extracted; the protocol lists about {want}.")
    return out


def extract(pdf_bytes):
    """Returns (design dict, cost). Items carry page, source_text and verified."""
    texts = parse.page_texts(pdf_bytes)
    pages = pages_to_read(texts)
    doc = "\n\n".join(f"=== PDF page {p} ===\n{texts[p - 1]}" for p in pages)
    prompt = (
        "Below is text from a clinical trial protocol, split by PDF page. Extract:\n"
        "- objectives: every objective with its level and its endpoints. Attach to an objective "
        "only the endpoints the protocol lists for it; endpoints under headings such as "
        "'additional', 'other' or 'supportive' efficacy endpoints are not primary endpoints;\n"
        "- eligibility: every inclusion and exclusion criterion, numbered as in the protocol, "
        "with its full text (sub-points included);\n"
        "- interventions: each study intervention (investigational, placebo, comparators, "
        "background) with dose, route and frequency as written;\n"
        "- arms: each arm participants are randomized or assigned to at the start, with the "
        "interventions it receives (names as in 'interventions'). Optional, conditional or rescue "
        "treatment that some participants may switch to later (for example an open-label escape "
        "or extension) is not a separate arm;\n"
        "- epochs: the planned study periods in order (for example screening, treatment, "
        "follow-up). Use the protocol's own list of periods when it gives one; an optional or "
        "conditional phase that not every participant enters is not a separate epoch unless the "
        "protocol counts it as one;\n"
        "- design: model, blinding, whether randomized, planned number of participants "
        "(0 if not stated), and whether healthy volunteers are enrolled.\n"
        "For every item give the PDF page from the '=== PDF page N ===' marker and copy the "
        "exact line it came from as source_text. Use only this text; do not guess or add "
        "items that are not stated. Prefer the main body sections over the synopsis when "
        "both give the same item, and do not list an item twice.\n\n" + doc)
    text, spent = llm.call_json("strong", [{"type": "text", "text": prompt}], SCHEMA,
                                max_tokens=32000, effort="low")
    found = llm.parse_json(text)
    for item in _items(found):
        item["verified"] = _check(item, texts)
    found["pages_read"] = pages
    return found, spent


def _check(item, texts):
    """True when the item's source text (or its text/name) is on the cited page. A long
    quote found on another page moves the citation there; a short name (like "Placebo")
    found elsewhere does not, since it appears on many pages, and is flagged instead."""
    probe = {"value": item.get("text") or item.get("name") or "", "source_text": item.get("source_text", ""),
             "page": item.get("page", 0)}
    ok = F.verify(probe, texts)
    longest = max(len(" ".join(str(x).split())) for x in (probe["value"], probe["source_text"]))
    if probe.get("page_corrected") and longest < 25:
        return False
    item["page"] = probe["page"]
    return ok


def _items(d):
    for key in ["objectives", "eligibility", "interventions", "arms", "epochs"]:
        for it in d.get(key, []):
            yield it
            for ep in it.get("endpoints", []) if key == "objectives" else []:
                yield ep
    if d.get("design"):
        yield d["design"]


# ---------- answer-key values ----------

SUMMARY = [  # key, label
    ("n_primary_endpoints", "Number of primary endpoints"),
    ("n_inclusion", "Number of inclusion criteria"),
    ("n_exclusion", "Number of exclusion criteria"),
    ("n_arms", "Number of arms"),
    ("n_epochs", "Number of epochs"),
    ("design_model", "Intervention model"),
    ("design_blinding", "Blinding"),
    ("design_randomized", "Randomized (yes/no)"),
    ("design_enrollment", "Planned enrollment"),
]


def summary_values(d):
    """Countable facts for the answer key, in the same shape as the 12 fields."""
    if not d:
        return {}
    des = d.get("design", {})
    v = {"n_primary_endpoints": sum(len(o["endpoints"]) for o in d["objectives"] if o["level"] == "primary"),
         "n_inclusion": sum(1 for c in d["eligibility"] if c["category"] == "inclusion"),
         "n_exclusion": sum(1 for c in d["eligibility"] if c["category"] == "exclusion"),
         "n_arms": len(d["arms"]), "n_epochs": len(d["epochs"]),
         "design_model": des.get("model", ""), "design_blinding": des.get("blinding", ""),
         "design_randomized": "yes" if des.get("randomized") else "no",
         "design_enrollment": des.get("planned_enrollment") or F.NOT_STATED}
    return {k: {"value": str(x), "page": des.get("page", 0) if k.startswith("design") else 0,
                "confidence": "", "method": "llm"} for k, x in v.items()}
