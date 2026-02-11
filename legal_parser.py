"""
Core parsing logic for extracting structured legal data from Cornell LII.

Contains: data models, citation parsing, HTTP client, and DOM parsers
for both USC (US Code) and CFR (Code of Federal Regulations) pages.
"""

import re
import hashlib
import time
from dataclasses import dataclass, field, asdict
from pathlib import Path
from typing import Optional
from urllib.parse import urljoin

import warnings

import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry
from bs4 import BeautifulSoup, Tag

# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------
BASE_URL = "https://www.law.cornell.edu"
CACHE_DIR = Path(".cache")
RATE_LIMIT_SECONDS = 1.0
USER_AGENT = "USLawScraper/1.0 (Legal Research Tool)"
CACHE_TTL_SECONDS = 7 * 24 * 3600  # 7 days

# ---------------------------------------------------------------------------
# Citation regex patterns
# ---------------------------------------------------------------------------
CFR_PATTERNS = [
    re.compile(
        r"(?:Reg\.?\s*§|Treas\.?\s*Reg\.?|26\s*C\.F\.R\.?)\s*§?\s*"
        r"([\d]+\.[\d]+[A-Za-z]*(?:\([a-z]\))?(?:-\d+)?)"
    ),
]

USC_PATTERNS = [
    re.compile(
        r"(?:Code\s*Sec\.?|I\.R\.C\.?|26\s*U\.S\.C\.?)\s*§?\s*(\d+[A-Za-z]*)"
    ),
    re.compile(r"§\s*(\d+[A-Za-z]*)\b"),
]

# USC provision CSS classes (nested DOM)
PROVISION_TYPES = {
    "subsection",
    "paragraph",
    "subparagraph",
    "clause",
    "subclause",
}

# CFR depth → provision type mapping (flat DOM)
_CFR_DEPTH_TYPE = {
    1: "paragraph",
    2: "subparagraph",
    3: "clause",
    4: "subclause",
    5: "item",
}

_PSECTION_RE = re.compile(r"psection-(\d+)")

# Breadcrumb link text pattern
_BC_PATTERN = re.compile(
    r"(Title|Subtitle|Chapter|Subchapter|Part|Subpart)\s+"
    r"([A-Za-z0-9]+)\s*[-–—]?\s*(.*)",
    re.IGNORECASE,
)

# ---------------------------------------------------------------------------
# Data models
# ---------------------------------------------------------------------------

@dataclass
class CrossReference:
    citation: str
    url: str


@dataclass
class DefinedTerm:
    term: str
    definition_url: str


@dataclass
class Provision:
    id: str
    designator: str          # e.g. "(a)", "(1)", "(A)", "(i)", "(I)"
    type: str                # subsection | paragraph | subparagraph | clause | subclause
    heading: Optional[str] = None
    chapeau: Optional[str] = None
    content: Optional[str] = None
    continuation: Optional[str] = None
    children: list = field(default_factory=list)
    cross_references: list = field(default_factory=list)
    defined_terms: list = field(default_factory=list)

    def to_dict(self) -> dict:
        d: dict = {
            "id": self.id,
            "designator": self.designator,
            "type": self.type,
        }
        if self.heading:
            d["heading"] = self.heading
        if self.chapeau:
            d["chapeau"] = self.chapeau
        if self.content:
            d["content"] = self.content
        if self.continuation:
            d["continuation"] = self.continuation
        if self.children:
            d["children"] = [c.to_dict() for c in self.children]
        if self.cross_references:
            d["cross_references"] = [asdict(x) for x in self.cross_references]
        if self.defined_terms:
            d["defined_terms"] = [asdict(x) for x in self.defined_terms]
        return d


@dataclass
class BreadcrumbItem:
    level: str         # Title | Subtitle | Chapter | Subchapter | Part | Subpart
    designation: str   # e.g. "26", "F", "68"
    name: str          # e.g. "Internal Revenue Code"
    url: Optional[str] = None


@dataclass
class LegalSection:
    id: str
    citation: str
    title: str
    type: str            # USC | CFR
    source_url: str
    breadcrumbs: list = field(default_factory=list)
    provisions: list = field(default_factory=list)
    source_credit: Optional[str] = None
    notes: list = field(default_factory=list)
    cross_references: list = field(default_factory=list)
    defined_terms: list = field(default_factory=list)

    def to_dict(self) -> dict:
        d: dict = {
            "id": self.id,
            "citation": self.citation,
            "title": self.title,
            "type": self.type,
            "source_url": self.source_url,
        }
        if self.breadcrumbs:
            d["breadcrumbs"] = [asdict(b) for b in self.breadcrumbs]
        if self.provisions:
            d["provisions"] = [p.to_dict() for p in self.provisions]
        if self.source_credit:
            d["source_credit"] = self.source_credit
        if self.notes:
            d["notes"] = self.notes
        if self.cross_references:
            d["cross_references"] = [asdict(x) for x in self.cross_references]
        if self.defined_terms:
            d["defined_terms"] = [asdict(x) for x in self.defined_terms]
        return d


@dataclass
class ParsedCitation:
    type: str      # USC | CFR
    section: str   # e.g. "6707A" or "301.6707A-1"
    raw: str

# ---------------------------------------------------------------------------
# Citation parsing
# ---------------------------------------------------------------------------

def parse_citation(text: str) -> Optional[ParsedCitation]:
    """Parse a citation string into a structured form."""
    text = text.strip()

    # Check CFR patterns first (more specific)
    for pattern in CFR_PATTERNS:
        match = pattern.search(text)
        if match:
            return ParsedCitation(type="CFR", section=match.group(1), raw=text)

    # Then USC patterns
    for pattern in USC_PATTERNS:
        match = pattern.search(text)
        if match:
            return ParsedCitation(type="USC", section=match.group(1), raw=text)

    # Bare number → assume USC
    bare = re.match(r"^(\d+[A-Za-z]*)$", text)
    if bare:
        return ParsedCitation(type="USC", section=bare.group(1), raw=text)

    return None


def build_url(citation: ParsedCitation) -> str:
    """Build the Cornell LII URL for a citation."""
    if citation.type == "USC":
        return f"{BASE_URL}/uscode/text/26/{citation.section}"
    else:
        return f"{BASE_URL}/cfr/text/26/{citation.section}"

# ---------------------------------------------------------------------------
# HTTP client
# ---------------------------------------------------------------------------

class LIIClient:
    def __init__(
        self,
        cache_dir: Path = CACHE_DIR,
        rate_limit: float = RATE_LIMIT_SECONDS,
        cache_ttl: float = CACHE_TTL_SECONDS,
    ):
        self.cache_dir = cache_dir
        self.cache_dir.mkdir(exist_ok=True)
        self.rate_limit = rate_limit
        self.cache_ttl = cache_ttl
        self._last_request = 0.0
        self.session = requests.Session()
        self.session.headers.update({
            "User-Agent": USER_AGENT,
            "Accept": "text/html,application/xhtml+xml",
        })
        retry = Retry(total=3, backoff_factor=1, status_forcelist=[429, 500, 502, 503, 504])
        self.session.mount("https://", HTTPAdapter(max_retries=retry))

    def _cache_path(self, url: str) -> Path:
        key = hashlib.sha256(url.encode()).hexdigest()[:32]
        return self.cache_dir / f"{key}.html"

    def fetch(self, url: str, use_cache: bool = True) -> str:
        """Fetch HTML with disk caching and rate limiting."""
        cache_path = self._cache_path(url)

        if use_cache and cache_path.exists():
            if time.time() - cache_path.stat().st_mtime < self.cache_ttl:
                return cache_path.read_text(encoding="utf-8")

        # Rate limit
        elapsed = time.time() - self._last_request
        if elapsed < self.rate_limit:
            time.sleep(self.rate_limit - elapsed)

        resp = self.session.get(url, timeout=30)
        resp.raise_for_status()
        self._last_request = time.time()

        html = resp.text
        if use_cache:
            cache_path.write_text(html, encoding="utf-8")

        return html

# ---------------------------------------------------------------------------
# DOM helpers
# ---------------------------------------------------------------------------

def _text(el: Tag) -> str:
    """Extract clean text, normalising whitespace around inline elements."""
    raw = el.get_text(separator=" ", strip=True)
    return re.sub(r" {2,}", " ", raw)


def _get_provision_type(el: Tag) -> Optional[str]:
    """Return the provision type if the element is a provision div."""
    for cls in el.get("class", []):
        if cls in PROVISION_TYPES:
            return cls
    return None


def _extract_cross_references(el: Tag) -> list[CrossReference]:
    """Pull cross-reference links (to other USC/CFR sections) from an element."""
    refs: list[CrossReference] = []
    for a in el.find_all("a", href=True):
        href = a["href"]
        if "/uscode/text/" in href or "/cfr/text/" in href:
            refs.append(CrossReference(
                citation=a.get_text(strip=True),
                url=urljoin(BASE_URL, href),
            ))
    return refs


def _extract_defined_terms(el: Tag) -> list[DefinedTerm]:
    """Pull defined-term links from an element."""
    terms: list[DefinedTerm] = []
    seen: set[str] = set()
    for a in el.find_all("a", class_="definedterm"):
        term = a.get_text(strip=True).strip("() ,.")
        if term and term not in seen:
            seen.add(term)
            terms.append(DefinedTerm(
                term=term,
                definition_url=urljoin(BASE_URL, a.get("href", "")),
            ))
    return terms


def _dedup_xrefs(refs: list[CrossReference]) -> list[CrossReference]:
    seen: set[str] = set()
    out: list[CrossReference] = []
    for r in refs:
        if r.url not in seen:
            seen.add(r.url)
            out.append(r)
    return out


def _dedup_terms(terms: list[DefinedTerm]) -> list[DefinedTerm]:
    seen: set[str] = set()
    out: list[DefinedTerm] = []
    for t in terms:
        if t.term not in seen:
            seen.add(t.term)
            out.append(t)
    return out

# ---------------------------------------------------------------------------
# USC parser (recursive descent — nested DOM)
# ---------------------------------------------------------------------------

def _parse_provision(el: Tag, section_id: str) -> Optional[Provision]:
    """
    Recursively parse a provision <div> into a Provision tree.

    The Cornell LII DOM nests child provisions inside parent provisions,
    so we walk direct children to find sub-provisions and recurse.
    """
    ptype = _get_provision_type(el)
    if ptype is None:
        return None

    # --- designator ---
    num_span = el.find("span", class_="num", recursive=False)
    designator = num_span.get_text(strip=True) if num_span else ""

    # --- id from <a name="..."> anchor ---
    anchor = el.find("a", attrs={"name": True}, recursive=False)
    if anchor:
        prov_id = f"{section_id}_{anchor['name']}"
    else:
        clean = re.sub(r"[^a-zA-Z0-9]", "", designator)
        prov_id = f"{section_id}_{clean}"

    # --- heading ---
    heading_span = el.find("span", class_="heading", recursive=False)
    heading = _text(heading_span) if heading_span else None

    # --- chapeau (introductory text before sub-items) ---
    chapeau_span = el.find(
        "span",
        class_=lambda c: c and "chapeau" in c,
        recursive=False,
    )
    chapeau = _text(chapeau_span) if chapeau_span else None

    # --- content text ---
    content_div = el.find("div", class_="content", recursive=False)
    content = _text(content_div) if content_div else None

    # --- continuation text (flush text after child provisions) ---
    continuation_div = el.find(
        "div",
        class_=lambda c: c and "continuation" in c,
        recursive=False,
    )
    continuation = _text(continuation_div) if continuation_div else None

    # --- cross-references and defined terms ---
    xrefs: list[CrossReference] = []
    terms: list[DefinedTerm] = []
    for src in [content_div, chapeau_span, continuation_div]:
        if src:
            xrefs.extend(_extract_cross_references(src))
            terms.extend(_extract_defined_terms(src))

    # --- recurse into child provisions ---
    children: list[Provision] = []
    for child in el.children:
        if not isinstance(child, Tag):
            continue
        child_prov = _parse_provision(child, section_id)
        if child_prov:
            children.append(child_prov)

    return Provision(
        id=prov_id,
        designator=designator,
        type=ptype,
        heading=heading,
        chapeau=chapeau,
        content=content,
        continuation=continuation,
        children=children,
        cross_references=_dedup_xrefs(xrefs),
        defined_terms=_dedup_terms(terms),
    )

# ---------------------------------------------------------------------------
# CFR parser (stack-based — flat psection-N DOM)
# ---------------------------------------------------------------------------

def _parse_cfr_provisions(container: Tag, section_id: str) -> list[Provision]:
    """
    Parse CFR flat <p class="psection-N"> elements into a nested Provision tree
    using a stack-based algorithm.

    CFR HTML is flat: all provision paragraphs are siblings with depth encoded
    in the class name (psection-1, psection-2, etc.). We reconstruct the
    nesting by tracking depth on a stack.
    """
    root = Provision(id=section_id, designator="", type="root")
    stack: list[tuple[int, Provision]] = [(0, root)]

    div8 = container.find("div", class_="div8")
    if not div8:
        div8 = container

    for el in div8.children:
        if not isinstance(el, Tag):
            continue

        classes = el.get("class", [])
        class_str = " ".join(classes)

        # --- psection-N provision ---
        depth_match = _PSECTION_RE.search(class_str)
        if depth_match:
            depth = int(depth_match.group(1))
            ptype = _CFR_DEPTH_TYPE.get(depth, f"level-{depth}")

            enum_span = el.find("span", class_="enumxml")
            designator = enum_span.get_text(strip=True) if enum_span else ""

            enum_id = enum_span.get("id", "") if enum_span else ""
            if enum_id:
                prov_id = f"{section_id}_{enum_id}"
            else:
                clean = re.sub(r"[^a-zA-Z0-9]", "", designator)
                prov_id = f"{section_id}_{clean}"

            heading_spans = el.find_all("span", class_="et03")
            heading = " — ".join(
                s.get_text(strip=True) for s in heading_spans
            ) if heading_spans else None

            content = _text(el)
            xrefs = _extract_cross_references(el)
            terms = _extract_defined_terms(el)

            prov = Provision(
                id=prov_id,
                designator=designator,
                type=ptype,
                heading=heading,
                content=content,
                cross_references=_dedup_xrefs(xrefs),
                defined_terms=_dedup_terms(terms),
            )

            while stack and stack[-1][0] >= depth:
                stack.pop()
            if stack:
                stack[-1][1].children.append(prov)
            stack.append((depth, prov))
            continue

        # --- Flush paragraph (continuation text) ---
        if "fp" in classes:
            text = _text(el)
            if stack and stack[-1][0] > 0:
                target = stack[-1][1]
                if target.continuation:
                    target.continuation += " " + text
                else:
                    target.continuation = text
            continue

    return root.children

# ---------------------------------------------------------------------------
# Breadcrumb parser
# ---------------------------------------------------------------------------

def _parse_breadcrumbs(soup: BeautifulSoup) -> list[BreadcrumbItem]:
    """Extract breadcrumb hierarchy from the page."""
    items: list[BreadcrumbItem] = []

    bc = (
        soup.find("nav", class_="breadcrumb")
        or soup.find("div", class_="breadcrumb")
        or soup.find("ol", class_="breadcrumb")
    )
    if bc:
        for link in bc.find_all("a"):
            text = link.get_text(strip=True)
            href = link.get("href", "")
            m = _BC_PATTERN.match(text)
            if m:
                items.append(BreadcrumbItem(
                    level=m.group(1).title(),
                    designation=m.group(2),
                    name=m.group(3),
                    url=urljoin(BASE_URL, href) if href else None,
                ))
        return items

    # Fallback: derive minimal breadcrumb from the page title
    title_el = soup.find("h1", id="page_title")
    if title_el:
        title_text = title_el.get_text(strip=True)
        m = re.match(r"(\d+)\s*U\.S\.\s*Code\s*§\s*(\S+)", title_text)
        if m:
            items.append(BreadcrumbItem(
                level="Title",
                designation=m.group(1),
                name="Internal Revenue Code",
            ))

    return items

# ---------------------------------------------------------------------------
# Notes parser
# ---------------------------------------------------------------------------

def _parse_notes(soup: BeautifulSoup) -> list[dict]:
    notes: list[dict] = []
    notes_tab = soup.find("div", id="tab_default_2")
    if not notes_tab:
        return notes

    for note_div in notes_tab.find_all("div", class_="note"):
        topic = note_div.get("topic", "")
        heading_el = note_div.find("span", class_="heading")
        heading = heading_el.get_text(strip=True) if heading_el else topic

        paragraphs: list[str] = []
        for p in note_div.find_all("p"):
            paragraphs.append(_text(p))
        for q in note_div.find_all("div", class_="quotedContent"):
            paragraphs.append(_text(q))

        if paragraphs:
            notes.append({
                "topic": topic,
                "heading": heading,
                "text": paragraphs,
            })

    return notes

# ---------------------------------------------------------------------------
# Ref aggregation helper
# ---------------------------------------------------------------------------

def _collect_all_refs(
    provisions: list[Provision],
) -> tuple[list[CrossReference], list[DefinedTerm]]:
    """Walk the provision tree and collect all xrefs and defined terms."""
    xrefs: list[CrossReference] = []
    terms: list[DefinedTerm] = []
    for p in provisions:
        xrefs.extend(p.cross_references)
        terms.extend(p.defined_terms)
        child_x, child_t = _collect_all_refs(p.children)
        xrefs.extend(child_x)
        terms.extend(child_t)
    return xrefs, terms

# ---------------------------------------------------------------------------
# Page-level parsers
# ---------------------------------------------------------------------------

def parse_usc_page(html: str, citation: ParsedCitation, url: str) -> LegalSection:
    """Parse a US Code section page into a LegalSection."""
    soup = BeautifulSoup(html, "lxml")

    title_el = soup.find("h1", id="page_title")
    title = title_el.get_text(strip=True) if title_el else f"26 U.S.C. § {citation.section}"

    section_id = f"26_USC_{citation.section}"
    breadcrumbs = _parse_breadcrumbs(soup)

    section_div = soup.find("div", class_="section")
    provisions: list[Provision] = []
    if section_div:
        for child in section_div.children:
            if isinstance(child, Tag):
                prov = _parse_provision(child, section_id)
                if prov:
                    provisions.append(prov)
    else:
        warnings.warn(f"No section div found for {citation.section}")

    sc_div = section_div.find("div", class_="sourceCredit") if section_div else None
    source_credit = _text(sc_div) if sc_div else None
    notes = _parse_notes(soup)
    all_xrefs, all_terms = _collect_all_refs(provisions)

    return LegalSection(
        id=section_id,
        citation=f"26 U.S.C. § {citation.section}",
        title=title,
        type="USC",
        source_url=url,
        breadcrumbs=breadcrumbs,
        provisions=provisions,
        source_credit=source_credit,
        notes=notes,
        cross_references=_dedup_xrefs(all_xrefs),
        defined_terms=_dedup_terms(all_terms),
    )


def parse_cfr_page(html: str, citation: ParsedCitation, url: str) -> LegalSection:
    """Parse a CFR regulation page into a LegalSection."""
    soup = BeautifulSoup(html, "lxml")

    title_el = soup.find("h1", id="page_title") or soup.find("h1")
    title = title_el.get_text(strip=True) if title_el else f"26 C.F.R. § {citation.section}"

    section_id = f"26_CFR_{citation.section}".replace(".", "_")
    breadcrumbs = _parse_breadcrumbs(soup)

    section_div = soup.find("div", class_="section")
    provisions: list[Provision] = []
    if section_div:
        provisions = _parse_cfr_provisions(section_div, section_id)
    else:
        warnings.warn(f"No section div found for {citation.section}")

    authority_div = soup.find("div", class_="authority")
    authority_xrefs: list[CrossReference] = []
    notes: list[dict] = []
    if authority_div:
        authority_xrefs = _extract_cross_references(authority_div)
        notes.append({
            "topic": "authority",
            "heading": "Authority",
            "text": [_text(authority_div)],
        })

    sc_div = (
        soup.find("div", class_="cita")
        or soup.find("div", class_="sourceCredit")
        or soup.find("div", class_="source")
    )
    source_credit = _text(sc_div) if sc_div else None

    all_xrefs, all_terms = _collect_all_refs(provisions)
    all_xrefs.extend(authority_xrefs)

    return LegalSection(
        id=section_id,
        citation=f"26 C.F.R. § {citation.section}",
        title=title,
        type="CFR",
        source_url=url,
        breadcrumbs=breadcrumbs,
        provisions=provisions,
        source_credit=source_credit,
        notes=notes,
        cross_references=_dedup_xrefs(all_xrefs),
        defined_terms=_dedup_terms(all_terms),
    )

# ---------------------------------------------------------------------------
# Core scrape function
# ---------------------------------------------------------------------------

def scrape(citation_str: str, use_cache: bool = True, client: Optional[LIIClient] = None) -> dict:
    """
    Scrape a legal section from Cornell LII and return structured JSON.

    Args:
        citation_str: e.g. "Code Sec. 6707A", "Reg. § 301.6707A-1",
                      "26 U.S.C. 409A", or bare "6707A"
        use_cache: use disk cache to avoid re-fetching
        client: shared LIIClient instance (created if not provided)

    Returns:
        dict with hierarchical legal structure
    """
    citation = parse_citation(citation_str)
    if not citation:
        raise ValueError(f"Could not parse citation: {citation_str!r}")

    url = build_url(citation)
    client = client or LIIClient()

    html = client.fetch(url, use_cache=use_cache)

    if citation.type == "USC":
        section = parse_usc_page(html, citation, url)
    else:
        section = parse_cfr_page(html, citation, url)

    return section.to_dict()
