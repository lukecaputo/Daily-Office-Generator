#!/usr/bin/env python3
from __future__ import annotations

import argparse
import asyncio
import functools
import hashlib
import html
import json
import os
import re
import shutil
import subprocess
import sys
import time
import urllib.parse
from dataclasses import dataclass, field
from datetime import date, timedelta
from pathlib import Path
from typing import Dict, List, Optional, Tuple

# ---------------------------------------------------------------------------
# Dependency checks
# ---------------------------------------------------------------------------

try:
    from playwright.async_api import (
        BrowserContext,
        Page,
        async_playwright,
    )
except ImportError:
    sys.exit(
        "Playwright not found.\n"
        "Install with:  pip install playwright && playwright install chromium"
    )

try:
    from bs4 import BeautifulSoup, Comment, NavigableString, Tag
except ImportError:
    sys.exit("BeautifulSoup not found.\nInstall with:  pip install beautifulsoup4 lxml")

try:
    from ebooklib import epub
except ImportError:
    sys.exit("EbookLib not found.\nInstall with:  pip install ebooklib")


# ===========================================================================
# Configuration
# ===========================================================================

DEFAULT_YEAR = 2027

# Cover image: place cover.jpg (or .jpeg / .png) next to this script.
# The generator will use it automatically if found.
#
# Optional seasonal covers: cover_advent.jpg, cover_christmas.jpg,
# cover_epiphany.jpg, cover_lent.jpg, cover_holy-week.jpg, cover_easter.jpg,
# cover_pentecost.jpg (.jpeg / .png also accepted).  A book whose days all
# fall in one season (a single day, a season, ...) uses that season's cover
# when it exists; every other book uses cover.jpg.
_SCRIPT_DIR = Path(__file__).resolve().parent
COVER_CANDIDATES = [
    _SCRIPT_DIR / "cover.jpg",
    _SCRIPT_DIR / "cover.jpeg",
    _SCRIPT_DIR / "cover.png",
]

OFFICES: List[Tuple[str, str]] = [
    ("morning-prayer", "Morning Prayer"),
    ("noonday-prayer", "Noonday Prayer"),
    ("evening-prayer", "Evening Prayer"),
    ("compline",       "Compline"),
]

# Accepted spellings for --offices (comma-separated list).
_OFFICE_ALIASES: Dict[str, str] = {
    "morning": "morning-prayer", "morning-prayer": "morning-prayer",
    "mp": "morning-prayer",
    "noonday": "noonday-prayer", "noon": "noonday-prayer",
    "noonday-prayer": "noonday-prayer",
    "evening": "evening-prayer", "evening-prayer": "evening-prayer",
    "ep": "evening-prayer",
    "compline": "compline",
}

# Short names used in output filenames when only some offices are built.
_OFFICE_SHORT: Dict[str, str] = {
    "morning-prayer": "morning", "noonday-prayer": "noonday",
    "evening-prayer": "evening", "compline": "compline",
}


def _parse_offices(value: str) -> List[Tuple[str, str]]:
    """Parse '--offices' (e.g. 'morning,evening' or 'all') into OFFICES order."""
    v = value.strip().lower()
    if v in ("", "all", "full"):
        return list(OFFICES)
    chosen = set()
    for part in re.split(r"[,\s&+]+", v):
        if not part or part == "prayer":
            continue
        if part not in _OFFICE_ALIASES:
            raise argparse.ArgumentTypeError(
                f"Unknown office {part!r}. Use any of: morning, noonday, "
                "evening, compline (comma-separated), or 'all'."
            )
        chosen.add(_OFFICE_ALIASES[part])
    return [o for o in OFFICES if o[0] in chosen]


def _offices_suffix(offices: List[Tuple[str, str]]) -> str:
    """'' for the full set of offices, else e.g. '_morning_evening'."""
    if [o[0] for o in offices] == [o[0] for o in OFFICES]:
        return ""
    return "_" + "_".join(_OFFICE_SHORT[slug] for slug, _ in offices)

# URL structure: /pray/{lang}/{rite}/{calendar}/{year}/{month}/{day}/{office}
BASE_URL = "https://www.venite.app/pray/en/Rite-II/bcp1979"

# Liturgy-specific preferences (passed as JSON via ?prefs= URL parameter).
# Numeric values select an option by 0-based index for "option"-type elements.
# String values set a specific option value for preference-type elements.
LITURGY_PREFS: Dict = {
    # Translations
    "bibleVersion":    "NRSV",
    "psalterVersion":  "bcp1979",
    # Cycles
    "psalmCycle":      "daily-office-psalter",   # Daily Office Lectionary
    "canticleTable":   "Rite-II",                 # 1979 Rite-II table
    "lectionary":      "daily-office",
    # Option selections (0-based index)
    "lords_prayer":    0,   # 0=Traditional, 1=Contemporary
    "suffrages_mp":    0,   # 0=Suffrages A, 1=Suffrages B (Morning Prayer)
    "suffrages_ep":    0,   # 0=Suffrages A, 1=Suffrages B (Evening Prayer)
    "confession_intro": 1,  # 0=Long form, 1=Short form
    "absolution":      1,   # 0=Priest, 1=Lay/Deacon
    "venite":          0,   # 0=Venite (BCP), 1=Jubilate, 2=Pascha Nostrum
    # Include collects for minor feasts
    "includeMinorFeasts": True,
}

# Display preferences stored in localStorage to suppress rubrics, verse
# numbers, and other display elements before the page renders.
LOCALSTORAGE_PREFS: Dict[str, str] = {
    "preference-rubrics":     "false",  # hide red rubric text
    "preference-bibleVerses": "false",  # hide verse numbers in readings
    "preference-psalmVerses": "false",  # hide psalm verse numbers
    "preference-dropcaps":    "none",
    "preference-response":    "bold",
    "preference-bolded":      "none",
    "preference-darkmode":    "light",
}

CACHE_DIR = Path("bcp_cache")

# How long (ms) to wait for the liturgy section to appear after navigation.
CONTENT_LOAD_TIMEOUT = 60_000  # 60 s – some pages compile slowly

# Concurrent browser tabs used to fetch the 4 offices of one day in parallel.
MAX_CONCURRENT_OFFICES = 4

# Extra pause (s) between each day when pages are being freshly fetched.
POLITE_DELAY = 1.5

# A page is ready once it shows the liturgy, no reading is still loading, and
# nothing has changed for this long.
SETTLE_SECONDS      = 3.0
LOADING_PLACEHOLDER = ">Loading...<"   # shown where a reading has not arrived

# A failed download is tried this many times in all, waiting longer each time.
FETCH_ATTEMPTS    = 3
FETCH_RETRY_DELAY = 5   # seconds before the second try; doubles after that


# ===========================================================================
# Helpers
# ===========================================================================

def day_ordinal(d: date) -> str:
    """Return e.g. 'January 1, 2026' without zero-padded day."""
    return f"{d.strftime('%B')} {d.day}, {d.year}"


def build_url(d: date, office_slug: str) -> str:
    """Assemble the venite.app URL with preferences encoded in the query string."""
    prefs_json = json.dumps(LITURGY_PREFS, separators=(",", ":"))
    prefs_enc  = urllib.parse.quote(prefs_json)
    return (
        f"{BASE_URL}/{d.year}/{d.month}/{d.day}/{office_slug}"
        f"?prefs={prefs_enc}"
    )


def cache_path(d: date, office_slug: str) -> Path:
    return CACHE_DIR / f"{d.isoformat()}-{office_slug}.html"


# ===========================================================================
# Playwright fetching
# ===========================================================================

async def configure_localstorage(context: BrowserContext) -> None:
    """
    Navigate to the site once so localStorage can be seeded with the display
    preferences we want before any liturgy page loads.
    """
    page = await context.new_page()
    try:
        await page.goto(
            "https://www.venite.app",
            wait_until="domcontentloaded",
            timeout=30_000,
        )
        js = "; ".join(
            f'localStorage.setItem("{k}", "{v}")'
            for k, v in LOCALSTORAGE_PREFS.items()
        )
        await page.evaluate(js)
    except Exception as exc:
        print(f"  Warning: could not seed localStorage – {exc}")
    finally:
        await page.close()


async def _wait_until_ready(page) -> None:
    """
    Wait until the liturgy is on the page, no reading still says "Loading..."
    and the content has settled.  Raises if that does not happen in time.
    """
    await page.wait_for_selector("ldf-liturgy ldf-heading", timeout=CONTENT_LOAD_TIMEOUT)

    loop     = asyncio.get_running_loop()
    deadline = loop.time() + CONTENT_LOAD_TIMEOUT / 1000
    previous, unchanged_since = None, loop.time()
    while loop.time() < deadline:
        html = await page.content()
        if html != previous:
            previous, unchanged_since = html, loop.time()
        elif (loop.time() - unchanged_since >= SETTLE_SECONDS
              and LOADING_PLACEHOLDER not in html):
            return
        await page.wait_for_timeout(500)
    raise RuntimeError("the page did not finish loading")


def is_cached(d: date, office_slug: str) -> bool:
    """True if a complete copy of the page is saved."""
    cp = cache_path(d, office_slug)
    return cp.exists() and LOADING_PLACEHOLDER not in cp.read_text(encoding="utf-8")


async def _download_office_html(context: BrowserContext, url: str) -> str:
    """
    Load one office page and return its rendered HTML.  Raises if the page
    cannot be loaded or never shows the liturgy, so that a half-loaded page is
    never cached.
    """
    page = await context.new_page()
    try:
        await page.goto(url, wait_until="domcontentloaded", timeout=CONTENT_LOAD_TIMEOUT)

        # venite.app renders an Angular app: the liturgy appears first and the
        # readings are filled in afterwards.
        await _wait_until_ready(page)

        # Inject LDF document data as HTML data-attributes so the Python
        # processing pipeline can access psalm numbers, section labels, etc.
        # without needing to read Angular/Stencil JS component internals.
        try:
            await page.evaluate("""() => {
                const tags = [
                    'ldf-heading', 'ldf-psalm', 'ldf-bible-reading',
                    'ldf-text', 'ldf-responsive-prayer'
                ];
                for (const tag of tags) {
                    for (const el of document.querySelectorAll(tag)) {
                        try {
                            const d = el.doc;
                            if (!d || typeof d !== 'object') continue;
                            // Heading label (section title text)
                            if (d.value && typeof d.value === 'string')
                                el.dataset.ldfLabel = d.value;
                            else if (d.label && typeof d.label === 'string')
                                el.dataset.ldfLabel = d.label;
                            if (d.type)  el.dataset.ldfType  = d.type;
                            if (d.style) el.dataset.ldfStyle = d.style;
                            // Psalm / canticle number
                            if (d.metadata && d.metadata.number != null)
                                el.dataset.ldfNumber = d.metadata.number;
                            // Bible reading citation (book, chapter, verse)
                            if (d.citation && typeof d.citation === 'string')
                                el.dataset.ldfCitation = d.citation;
                        } catch (e) { /* silently ignore */ }
                    }
                }
            }""")
        except Exception:
            pass  # JS injection is best-effort; pipeline has text-pattern fallback

        return await page.content()
    finally:
        await page.close()


async def fetch_office_html(
    context: BrowserContext,
    d: date,
    office_slug: str,
    office_name: str,
) -> Optional[str]:
    """
    Return the fully-rendered HTML for one office on one day, or None if every
    attempt failed.  Uses an on-disk cache; re-fetches only if not cached.
    """
    cp = cache_path(d, office_slug)
    if is_cached(d, office_slug):
        return cp.read_text(encoding="utf-8")

    url = build_url(d, office_slug)
    for attempt in range(1, FETCH_ATTEMPTS + 1):
        try:
            html = await _download_office_html(context, url)
            CACHE_DIR.mkdir(parents=True, exist_ok=True)
            cp.write_text(html, encoding="utf-8")
            return html
        except Exception as exc:
            if attempt == FETCH_ATTEMPTS:
                print(f"\n  ✗ {office_name} {day_ordinal(d)}: {exc}")
            else:
                await asyncio.sleep(FETCH_RETRY_DELAY * 2 ** (attempt - 1))
    return None


# ===========================================================================
# HTML processing pipeline
# ===========================================================================

# ---------------------------------------------------------------------------
# Regex patterns
# ---------------------------------------------------------------------------

_BCP_PAGE_RE   = re.compile(
    r"\bBCP\s+p+\.?\s*\d+(?:[-–]\d+)?\b", re.IGNORECASE
)
_PAGE_ONLY_RE  = re.compile(r"\bp{1,2}\.?\s*\d{2,4}\b")
_PARENS_NUM_RE = re.compile(r"\(\s*(?:p|pp)\.?\s*\d+\s*\)")

_REMOVE_SECTION_HEADINGS = [
    "a period of silence",
    "prayers and thanksgivings",
    "prayers and thanksgivings following the prayer for mission",
]

# Option picker labels that are purely preference/variant selectors and
# should be silently discarded (no heading created).
_PREF_OPTION_LABELS: set = {
    "Rite II", "Rite I", "EOW",
    "Lay/Deacon", "Priest",
    "Short", "Long",                    # confession intro form
    "BCP",                              # Phos Hilaron / invitatory variant label
    "Change Canticle",                  # canticle swap button
    "Prayers and Thanksgivings",
    "Daily Office Lectionary", "30-day Cycle",
    "1979 Table of Suggested Canticles", "Te Deum/Benedictus",
}

# Option picker labels that should become section headings with transformed
# text.  The value is (heading_tag, heading_text).
_LABEL_TRANSFORMS: Dict[str, tuple] = {
    "Venite (BCP)":   ("h3", "Venite"),
    "Jubilate (BCP)": ("h3", "Jubilate"),
    "Ps. 95 (BCP)":   ("h3", "Psalm 95"),
    "Suffrages A":    ("h3", "Suffrages"),
    "Suffrages B":    ("h3", "Suffrages"),
    "Traditional":    ("h3", "The Lord's Prayer"),
    "Contemporary":   ("h3", "The Lord's Prayer"),
}


# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

# Canonical single-line Gloria Patri text to replace split verse/halfverse
GLORIA_FULL = (
    "Glory to the Father, and to the Son, and to the Holy Spirit: "
    "as it was in the beginning, is now, and will be for ever. Amen."
)

# Traditional (Rite I) Lord's Prayer — one entry per line, matching the
# per-<p> structure venite.app uses when it renders the Traditional version.
# Used to replace Contemporary text when venite.app ignores lords_prayer:0
# (known issue for Compline).
_LORDS_PRAYER_TRADITIONAL: tuple = (
    "Our Father, who art in heaven,",
    "hallowed be thy Name,",
    "thy kingdom come,",
    "thy will be done,",
    "on earth as it is in heaven.",
    "Give us this day our daily bread.",
    "And forgive us our trespasses,",
    "as we forgive those",
    "who trespass against us.",
    "And lead us not into temptation,",
    "but deliver us from evil.",
    "For thine is the kingdom,",
    "and the power, and the glory,",
    "for ever and ever. Amen.",
)

# Phrases that appear only in the Contemporary Lord's Prayer (not Traditional).
_CONTEMPORARY_LP_MARKERS: tuple = (
    "save us from the time of trial",
    "forgive us our sins as we forgive those who sin",
)

# Preces response texts that should never be indented (case-insensitive match
# after stripping trailing punctuation).
_PRECES_INLINE_TEXTS: frozenset = frozenset({
    # Morning/Evening Prayer opening versicles
    "and our mouth shall proclaim your praise",
    # O God make speed (opening preces)
    "o lord, make haste to help us",
    # Suffrages
    "and let our cry come to you",
    "and also with you",
    "the maker of heaven and earth",
    # Kyrie eleison
    "lord, have mercy",
    "christ, have mercy",
    # Closing versicle
    "thanks be to god",
    # Compline — Into your hands
    "for you have redeemed me, o lord, o god of truth",
    # Compline — Keep us O Lord
    "hide us under the shadow of your wings",
})

# ---------------------------------------------------------------------------
# Helper
# ---------------------------------------------------------------------------

def _normalise_text(tag_or_str) -> str:
    if isinstance(tag_or_str, str):
        return " ".join(tag_or_str.split()).lower()
    return " ".join(tag_or_str.get_text().split()).lower()


# ---------------------------------------------------------------------------
# 1a. Fix antiphons
#
# venite.app renders psalms/canticles that have antiphons as follows:
#   Inside ldf-psalm → psalm-parent.no-numbers:
#     ldf-liturgical-document.antiphon  (antiphon BEFORE the psalm)
#     div.psalm-set ×N  (each ends with a div.repeat-antiphon between stanzas)
#     ldf-liturgical-document.antiphon  (trailing copy — in DOM it sits BEFORE
#                                         the sibling gloria refrain)
#   Outside ldf-psalm, as sibling ldf-refrain elements:
#     ldf-refrain containing div.gloria    (Gloria Patri)
#     ldf-refrain containing div.antiphon  ×N  (post-gloria repeats)
#
# Desired output: Antiphon → psalm text → Gloria → Antiphon  (once each)
# ---------------------------------------------------------------------------

def _fix_antiphons(soup: BeautifulSoup) -> None:
    """
    Step 1 — inside invitatory ldf-psalm elements:
      • Remove every div.repeat-antiphon from psalm-set stanzas.
      • Remove every div.antiphon that is nested inside a psalm-set.
      • Remove the trailing ldf-liturgical-document.antiphon (keep only first).

    Step 2 — ldf-refrain sequences anywhere in the document:
      After each gloria ldf-refrain keep only the FIRST antiphon ldf-refrain;
      decompose all subsequent antiphon ldf-refrains (stanza-boundary repeats).
    """
    # ── Step 1: clean inside invitatory / canticle ldf-psalm ─────────────
    for psalm_el in soup.find_all("ldf-psalm"):
        psalm_parent = psalm_el.find(class_="psalm-parent")
        if not psalm_parent:
            continue
        if "no-numbers" not in (psalm_parent.get("class") or []):
            continue  # only invitatory psalms and canticles need this

        # Remove every div.repeat-antiphon inside any psalm-set stanza
        for rv in psalm_el.find_all("div", class_="repeat-antiphon"):
            rv.decompose()

        # Remove any div.antiphon that is inside a psalm-set stanza
        for div in psalm_el.find_all("div", class_="antiphon"):
            if div.find_parent(class_="psalm-set"):
                div.decompose()

        # Determine whether an external gloria refrain already follows this psalm.
        psalm_art_s1 = psalm_el.find_parent("article") or psalm_el
        next_sib = psalm_art_s1.find_next_sibling()
        while next_sib and isinstance(next_sib, NavigableString):
            next_sib = next_sib.find_next_sibling()
        has_external_gloria = bool(next_sib and next_sib.find("div", class_="gloria"))

        # Handle ldf-liturgical-document.antiphon elements inside psalm-parent.
        #
        # Stanza-boundary antiphons (appearing BEFORE the internal Gloria)
        # are repeats already handled by the psalm renderer and must be removed.
        # Closing antiphons (appearing AFTER the internal Gloria) are legitimate
        # — e.g. the "Guide us waking" repeat after the Nunc Dimittis — and
        # must be preserved.
        #
        # If there is no internal Gloria (because an external refrain will serve,
        # e.g. Phos Hilaron), all trailing antiphons are duplicates → remove all.
        ant_wrappers = psalm_parent.find_all(
            "ldf-liturgical-document", class_="antiphon"
        )
        if len(ant_wrappers) > 1:
            internal_gloria_ref = psalm_parent.find("div", class_="gloria")
            if internal_gloria_ref:
                all_desc = list(psalm_parent.descendants)
                try:
                    gloria_i = all_desc.index(internal_gloria_ref)
                except ValueError:
                    gloria_i = -1
                for aw in ant_wrappers[1:]:
                    try:
                        aw_i = all_desc.index(aw)
                    except ValueError:
                        continue
                    if gloria_i == -1 or aw_i <= gloria_i:
                        aw.decompose()   # before/at Gloria → stanza repeat → remove
                    # after Gloria → closing antiphon → keep
            else:
                # No internal Gloria: all trailing antiphons are duplicates
                for aw in ant_wrappers[1:]:
                    aw.decompose()

        # If an external gloria refrain already follows this psalm,
        # remove the internal div.gloria to avoid duplication (e.g. Phos Hilaron).
        if has_external_gloria:
            for internal_g in psalm_el.find_all("div", class_="gloria"):
                internal_g.decompose()

        # Add a closing antiphon repeat after the internal Gloria when the psalm
        # has an opening antiphon but no explicit closing antiphon wrapper.
        # This covers the Nunc Dimittis in Compline: venite.app renders only
        # the opening "Guide us waking" antiphon inside the psalm-parent but
        # expects the repeat to follow the Gloria Patri.
        internal_g = psalm_parent.find("div", class_="gloria")
        if internal_g and ant_wrappers:
            all_desc = list(psalm_parent.descendants)
            try:
                gloria_i = all_desc.index(internal_g)
            except ValueError:
                gloria_i = -1
            has_closing = False
            if gloria_i >= 0:
                for aw in ant_wrappers:
                    try:
                        if all_desc.index(aw) > gloria_i:
                            has_closing = True
                            break
                    except ValueError:
                        pass
            if not has_closing and gloria_i >= 0:
                ant_source = ant_wrappers[0]
                ant_div = ant_source.find("div", class_="antiphon")
                ant_p   = ant_source.find("p")
                ant_text = (
                    ant_div.get_text(strip=True) if ant_div
                    else ant_p.get_text(strip=True) if ant_p
                    else ""
                )
                if ant_text:
                    repeat_wrapper = soup.new_tag(
                        "ldf-liturgical-document", attrs={"class": "antiphon"}
                    )
                    repeat_div = soup.new_tag("div", attrs={"class": "antiphon"})
                    repeat_div.string = ant_text
                    repeat_wrapper.append(repeat_div)
                    internal_g.insert_after(repeat_wrapper)

    # ── Step 2a: move pre-psalm gloria article to AFTER the psalm ────────
    # venite.app sometimes places the gloria ldf-refrain article BEFORE the
    # invitatory ldf-psalm article in document order.  Detect this pattern
    # and reorder so that the sequence becomes:
    #   Antiphon (inside psalm) → Psalm text → Gloria → Antiphon repeat
    for psalm_el in soup.find_all("ldf-psalm"):
        psalm_parent_el = psalm_el.find(class_="psalm-parent")
        if not psalm_parent_el:
            continue
        if "no-numbers" not in (psalm_parent_el.get("class") or []):
            continue  # only invitatory psalms need this

        psalm_art = psalm_el.find_parent("article")
        if not psalm_art:
            continue

        # Look for an opening-doxology gloria in the preceding sibling articles.
        # In Lent the gloria sits immediately before the psalm.  Outside Lent
        # venite.app inserts a standalone "Alleluia." ldf-text article between
        # the gloria and the psalm, so we scan back up to 2 siblings.
        def _prev_sib(el):
            s = el.find_previous_sibling()
            while s and isinstance(s, NavigableString):
                s = s.find_previous_sibling()
            return s

        prev_art = _prev_sib(psalm_art)
        if not (prev_art and prev_art.find("div", class_="gloria")):
            prev_art = _prev_sib(prev_art) if prev_art else None
        if not (prev_art and prev_art.find("div", class_="gloria")):
            continue  # no out-of-order gloria found within 2 preceding siblings

        # Capture antiphon text from the first antiphon wrapper inside the psalm
        ant_wrapper = psalm_parent_el.find("ldf-liturgical-document", class_="antiphon")
        ant_div = ant_wrapper.find("div", class_="antiphon") if ant_wrapper else None
        ant_text = ant_div.get_text(strip=True) if ant_div else ""

        # Leave the original gloria article in place between the preces and the
        # psalm — it serves as the opening doxology after "And our mouth shall
        # proclaim your praise."  Create a fresh ending gloria article to appear
        # AFTER the psalm as the Venite's own closing Gloria Patri.
        ending_gloria_art = soup.new_tag("article", attrs={"class": "sc-ldf-liturgy"})
        ending_gloria_div = soup.new_tag("div", attrs={"class": "gloria"})
        ending_gloria_art.append(ending_gloria_div)
        psalm_art.insert_after(ending_gloria_art)

        # Remove any internal div.gloria from the psalm (now superseded by the
        # new ending gloria article directly above).
        for internal_g in psalm_el.find_all("div", class_="gloria"):
            internal_g.decompose()

        # Insert a post-gloria antiphon repeat article
        if ant_text:
            repeat_art = soup.new_tag("article", attrs={"class": "sc-ldf-liturgy"})
            repeat_div = soup.new_tag("div", attrs={"class": "antiphon"})
            repeat_div.string = ant_text
            repeat_art.append(repeat_div)
            ending_gloria_art.insert_after(repeat_art)

    # ── Step 2b: deduplicate post-gloria antiphon ldf-refrain elements ────
    all_refrains = soup.find_all("ldf-refrain")
    i = 0
    while i < len(all_refrains):
        if all_refrains[i].find("div", class_="gloria"):
            # Collect consecutive antiphon refrains that follow this gloria
            j = i + 1
            antiphon_refs = []
            while j < len(all_refrains) and not all_refrains[j].find(
                "div", class_="gloria"
            ):
                antiphon_refs.append(all_refrains[j])
                j += 1
            # Keep only the first antiphon refrain; decompose the rest
            for ar in antiphon_refs[1:]:
                ar.decompose()
            i = j
        else:
            i += 1


# ---------------------------------------------------------------------------
# 1b. Fix Gloria Patri — collapse split verse/halfverse into one sentence
# ---------------------------------------------------------------------------

def _fix_gloria(soup: BeautifulSoup) -> None:
    """
    Replace every div.gloria (which contains split div.verse / div.halfverse
    children) with a single <p class="gloria-text"> containing the full
    canonical Gloria Patri text.
    """
    for div in soup.find_all("div", class_="gloria"):
        p = soup.new_tag("p", attrs={"class": "gloria-text"})
        p.string = GLORIA_FULL
        div.replace_with(p)


# ---------------------------------------------------------------------------
# 1c. Fix preces indentation — remove indent from specific V/R pairs
#     The user expects these short call-and-response lines to sit flush
#     left, unlike longer responsive prayers that keep the 2em indent.
# ---------------------------------------------------------------------------

# Responses that get extra bottom-margin to separate from the next element.
# "And also with you" precedes "Let us pray" in MP/EP.
# "And let our cry come to you" precedes "Let us pray" in Noonday/Compline
# and ends the Suffrages A block in MP/EP.
# "For you have redeemed me" precedes "Keep us, O Lord" in Compline.
_PRECES_SECTION_END_TEXTS: frozenset = frozenset({
    "for you have redeemed me, o lord, o god of truth",
    "and also with you",
    "and let our cry come to you",
})


def _fix_preces_layout(soup: BeautifulSoup) -> None:
    """
    Change p.preces-response → p.preces-response-inline for any response
    whose text matches a known no-indent pair (Kyrie, versicles, etc.).
    Responses in _PRECES_SECTION_END_TEXTS also get preces-section-end for
    extra bottom-margin to visually separate the next liturgical block.
    """
    for p in soup.find_all("p", class_="preces-response"):
        # Normalise: strip trailing punctuation and lowercase
        text = re.sub(r"[.!?,;:]+$", "", p.get_text(strip=True)).lower()
        if text in _PRECES_INLINE_TEXTS:
            classes = ["preces-response-inline"]
            if text in _PRECES_SECTION_END_TEXTS:
                classes.append("preces-section-end")
            p["class"] = classes


# ---------------------------------------------------------------------------
# 1. Remove option-picker tab bars
#    venite.app wraps every selectable liturgical variant in <ldf-option>.
#    The tab strip (div.select-control > ldf-label-bar > ion-segment) shows
#    "Rite II | EOW", "Suffrages A | B | EOW", etc.
#    Before removing, we capture the selected tab label for option blocks
#    that represent collects/day-headings so those titles survive.
# ---------------------------------------------------------------------------

def _remove_option_selectors(soup: BeautifulSoup) -> None:
    """
    Remove the ion-segment tab navigation inside every ldf-option.

    Selected label handling:
      • In _LABEL_TRANSFORMS  → emit an <h3 class="section-heading"> with
                                the mapped text (Venite, Suffrages, etc.)
      • In _PREF_OPTION_LABELS → discard silently (Short/Long, Rite II, …)
      • Otherwise             → emit a <p class="collect-title"> (feast names,
                                collect headings, etc.)
    """
    for ctrl in soup.find_all("div", class_="select-control"):
        selected = ctrl.find(
            "ion-segment-button", attrs={"aria-selected": "true"}
        )
        if selected:
            label_el = selected.find("ion-label")
            label = label_el.get_text(strip=True) if label_el else selected.get_text(strip=True)
            if label:
                if label in _LABEL_TRANSFORMS:
                    tag, text = _LABEL_TRANSFORMS[label]
                    h = soup.new_tag(tag, attrs={"class": "section-heading"})
                    h.string = text
                    ctrl.insert_before(h)
                elif label not in _PREF_OPTION_LABELS:
                    p = soup.new_tag("p", attrs={"class": "collect-title"})
                    p.string = label
                    ctrl.insert_before(p)
        ctrl.decompose()

    # Remove any orphaned ldf-label-bar elements
    for el in soup.find_all("ldf-label-bar"):
        el.decompose()


# ---------------------------------------------------------------------------
# 2. Remove rubrics (red liturgical instruction text)
# ---------------------------------------------------------------------------

def _remove_rubrics(soup: BeautifulSoup) -> None:
    """Remove rubric instruction elements and inline rubric phrases."""
    for el in soup.find_all(class_="rubric"):
        el.decompose()


# ---------------------------------------------------------------------------
# 3. Remove meditation timer (ldf-meditation web component)
# ---------------------------------------------------------------------------

def _remove_meditation(soup: BeautifulSoup) -> None:
    """Remove the meditation timer component and any prayer-list UI."""
    for el in soup.find_all("ldf-meditation"):
        el.decompose()
    for el in soup.find_all(class_=["meditation", "prayer-list", "prayers-and-thanksgivings"]):
        el.decompose()
    # Text-based fallback for sections with matching heading text
    for h_tag in list(soup.find_all(re.compile(r"^h[1-6]$"))):
        if _normalise_text(h_tag) in _REMOVE_SECTION_HEADINGS:
            level = int(h_tag.name[1])
            parent = h_tag.parent
            if parent is None:
                continue
            siblings = list(parent.children)
            try:
                idx = siblings.index(h_tag)
            except ValueError:
                continue
            to_remove = [h_tag]
            for sib in siblings[idx + 1:]:
                if isinstance(sib, Tag) and sib.name in [f"h{l}" for l in range(1, level + 1)]:
                    break
                to_remove.append(sib)
            wrapper = h_tag.find_parent("article")
            if wrapper and wrapper != parent:
                to_remove = [wrapper]
            for el in to_remove:
                try:
                    el.decompose()
                except Exception:
                    pass


# ---------------------------------------------------------------------------
# 4. Convert preces tables to clean paragraph layout
#    <table class="preces">
#      <tr class="row">
#        <td class="cell">Officiant / V.</td>      ← remove (label)
#        <td class="cell [response]">prayer text</td>  ← keep
#      </tr>
#    Replaced by <div class="preces-block"><p class="preces-v/r">…</p></div>
# ---------------------------------------------------------------------------

def _convert_preces_tables(soup: BeautifulSoup) -> None:
    """Flatten preces tables: remove label column, emit clean paragraphs."""
    for table in soup.find_all("table", class_="preces"):
        container = soup.new_tag("div", attrs={"class": "preces-block"})
        for row in table.find_all("tr", class_="row"):
            cells = row.find_all("td", class_="cell")
            if not cells:
                continue
            # Identify the text cell: prefer one with "response" class, else last
            text_cell = next(
                (c for c in cells if "response" in (c.get("class") or [])),
                cells[-1],
            )
            is_response = "response" in (text_cell.get("class") or [])
            p_class = "preces-response" if is_response else "preces-versicle"
            p = soup.new_tag("p", attrs={"class": p_class})
            for child in list(text_cell.children):
                p.append(child.__copy__() if hasattr(child, "__copy__") else child)
            container.append(p)
        table.replace_with(container)

    # Remove any remaining <em class="label"> role labels
    for label in soup.find_all("em", class_="label"):
        label.decompose()


# ---------------------------------------------------------------------------
# 4b. Force Traditional Lord's Prayer if Contemporary was rendered
#     venite.app ignores lords_prayer:0 for Compline; detect via unique
#     Contemporary phrases and replace the ldf-text content.
# ---------------------------------------------------------------------------

def _fix_lords_prayer(soup: BeautifulSoup, office_name: str = "") -> None:
    """
    Replace a Contemporary Lord's Prayer with the Traditional (Rite I) text.
    For Compline (preceded by the Kyrie), the doxology is omitted per BCP rubric,
    so the prayer ends with "but deliver us from evil."

    Detection: any ldf-text element whose text contains a phrase that exists
    only in the Contemporary version ("save us from the time of trial", etc.).
    Replacement: clear the element's children and insert a single <p> with
    the Traditional text (truncated for Compline).
    """
    is_compline = office_name == "Compline"
    # BCP rubric: when the Lord's Prayer follows the Kyrie (Compline), omit
    # the doxology ("For thine is the kingdom…"). Lines 0–10 end with
    # "but deliver us from evil."
    lp_lines = _LORDS_PRAYER_TRADITIONAL[:11] if is_compline else _LORDS_PRAYER_TRADITIONAL

    for ldf in soup.find_all("ldf-text"):
        text_lower = " ".join(ldf.get_text().split()).lower()
        if "our father" not in text_lower:
            continue
        if any(m in text_lower for m in _CONTEMPORARY_LP_MARKERS):
            # Contemporary Lord's Prayer detected — replace with Traditional.
            # venite.app renders the Traditional version as a single <p class="text-body">
            # with <br> tags between lines (no inter-line paragraph spacing).
            ldf.clear()
            p = soup.new_tag("p", attrs={"class": "text-body"})
            for i, line in enumerate(lp_lines):
                p.append(NavigableString(line))
                if i < len(lp_lines) - 1:
                    p.append(soup.new_tag("br"))
            ldf.append(p)
        elif is_compline and "for thine is the kingdom" in text_lower:
            # Natively-rendered Traditional in Compline — strip doxology.
            p = ldf.find("p")
            if p:
                children = list(p.children)
                for i, child in enumerate(children):
                    if (isinstance(child, NavigableString)
                            and "for thine is the kingdom" in str(child).lower()):
                        # Remove the preceding <br> (if any) and all nodes from here on.
                        start = (i - 1
                                 if i > 0 and getattr(children[i - 1], "name", None) == "br"
                                 else i)
                        for node in children[start:]:
                            node.extract()
                        break


# ---------------------------------------------------------------------------
# 5. Move scripture citations below their header / reading intro
# ---------------------------------------------------------------------------

def _move_citations_under_headers(soup: BeautifulSoup) -> None:
    """
    Handle scripture citations in two ways:

    Case A — citation inside an h-tag (collect / feast headings):
        Move to a standalone <p class="citation-ref"> immediately below the
        heading (unchanged behaviour).

    Case B — citation inside a <p>:
        • "A Reading from…" lesson heading → append "(citation)" inline on
          the same line (no separate element created).
        • All other short-reading paragraphs → append an italic
          <span class="inline-citation"> at the end of the same paragraph,
          matching the Gloria Patri style.
    """
    # Case A: citation inside a heading element
    for article in soup.find_all(class_="heading"):
        h_tag = article.find(re.compile(r"^h[1-6]$"))
        if not h_tag:
            continue
        citation = h_tag.find(class_="citation") or article.find(class_="citation")
        if not citation:
            continue
        cite_text = citation.get_text(strip=True)
        citation.decompose()
        for node in list(h_tag.children):
            if isinstance(node, NavigableString):
                cleaned = node.strip(" :–-,")
                if cleaned != str(node):
                    node.replace_with(cleaned)
        cite_p = soup.new_tag("p", attrs={"class": "citation-ref"})
        cite_p.string = cite_text
        h_tag.insert_after(cite_p)

    # Case B: citation inside a <p> — always rendered inline
    for p in list(soup.find_all("p")):
        if p.parent and p.parent.name in ("h1", "h2", "h3", "h4", "h5", "h6"):
            continue
        citation = p.find(class_="citation")
        if not citation:
            continue
        cite_text = citation.get_text(strip=True)
        citation.decompose()

        p_norm = " ".join(p.get_text().split()).lower()
        if p_norm.startswith("a reading from"):
            # Lesson heading: append citation in parentheses, normal weight
            p.append(f" ({cite_text})")
        else:
            # Short reading: append citation as italic span (gloria style)
            p.append(" ")
            cite_span = soup.new_tag("span", attrs={"class": "inline-citation"})
            cite_span.string = cite_text
            p.append(cite_span)


# ---------------------------------------------------------------------------
# 6. Remove asterisks (psalm mediant markers)
# ---------------------------------------------------------------------------

def _remove_asterisks(soup: BeautifulSoup) -> None:
    """Remove the mediant asterisk (*) used in BCP psalm pointing."""
    for text_node in soup.find_all(string=True):
        txt = str(text_node)
        if "*" in txt:
            text_node.replace_with(txt.replace(" *", "").replace("*", ""))


# ---------------------------------------------------------------------------
# 7. Remove verse numbers from Bible readings and psalms
# ---------------------------------------------------------------------------

def _remove_verse_numbers(soup: BeautifulSoup) -> None:
    """Remove superscript verse numbers from lessons."""
    for sup in list(soup.find_all("sup")):
        txt = sup.get_text(strip=True)
        if re.match(r"^\d+[a-z]?$", txt):
            sup.decompose()


# ---------------------------------------------------------------------------
# 8. Handle psalm / canticle headings
#    venite.app renders these via <h5 slot="additional"> inside ldf-psalm:
#      • Regular psalms (have <sup> verse numbers) → remove Latin subtitle
#      • Canticles       (no <sup>, h5 has text)   → convert to <h3>
#      • Venite/antiphon (no <sup>, h5 is empty)   → remove empty element
#
#    IMPORTANT: must run BEFORE _remove_verse_numbers so <sup> presence
#    can still distinguish psalms from canticles.
# ---------------------------------------------------------------------------

def _handle_psalm_headings(soup: BeautifulSoup) -> None:
    """
    For each h5[slot="additional"] inside an ldf-psalm:
      - Psalm with verse numbers  → discard (Latin subtitle not needed)
      - Canticle (no verse nums)  → promote to <h3 class="canticle-heading">
      - Empty heading             → discard
    Also check JS-injected data-ldf-number attributes on ldf-psalm elements
    to insert English psalm-number headings.
    """
    # ── Canticle / psalm heading from slot="additional" ──────────────────
    for h5 in list(soup.find_all("h5", slot="additional")):
        text = h5.get_text(strip=True)
        psalm_parent = h5.find_parent(class_="psalm-parent")

        if not text:
            h5.decompose()
            continue

        has_verse_numbers = bool(
            psalm_parent.find("sup") if psalm_parent else False
        )
        if has_verse_numbers:
            # Regular psalm → remove Latin subtitle
            h5.decompose()
        else:
            # Canticle → convert to h3 before the psalm-parent block
            h3 = soup.new_tag("h3", attrs={"class": "canticle-heading"})
            h3.string = text
            if psalm_parent:
                psalm_parent.insert_before(h3)
            else:
                h5.replace_with(h3)
            h5.decompose()

    # ── Psalm numbers from JS injection (data-ldf-number on ldf-psalm) ───
    seen_numbers: set = set()
    for psalm_el in soup.find_all("ldf-psalm"):
        num = psalm_el.get("data-ldf-number")
        if not num or num in seen_numbers:
            continue
        # Skip the Venite/invitatory psalm (already has a Venite heading
        # injected by _remove_option_selectors)
        psalm_parent = psalm_el.find(class_="psalm-parent")
        if psalm_parent and "no-numbers" in (psalm_parent.get("class") or []):
            # no-numbers ← invitatory psalms and canticles; canticles get
            # their heading from the h5 branch above, Venite from option picker
            continue
        seen_numbers.add(num)
        art = psalm_el.find_parent("article")
        target = art if art else psalm_el
        # Only insert if no section heading immediately precedes it
        prev = target.find_previous_sibling()
        while prev and isinstance(prev, NavigableString):
            prev = prev.find_previous_sibling()
        if prev and getattr(prev, "name", None) in ("h1", "h2", "h3", "h4"):
            continue
        h4 = soup.new_tag("h3", attrs={"class": "psalm-heading"})
        h4.string = f"Psalm {num}"
        target.insert_before(h4)

    # ── Belt-and-suspenders: remove any remaining latin-name elements ─────
    for el in soup.find_all(class_="latin-name"):
        el.decompose()


# ---------------------------------------------------------------------------
# 9. Fix spaces around small-caps divine-name spans
#    venite.app renders "LORD" (YHWH) as <span class="sc sc-ldf-string">Lord</span>
#    with no whitespace between the span and surrounding text.
# ---------------------------------------------------------------------------

def _fix_sc_span_spaces(soup: BeautifulSoup) -> None:
    """
    Ensure a space exists on both sides of <span class="sc"> elements, then
    unwrap the span entirely so "LORD" (YHWH) renders with no special styling.
    venite.app marks the divine name with class="sc sc-ldf-string", which our
    CSS previously styled as small-caps.  Removing the element guarantees the
    word matches surrounding psalm text regardless of reader or CSS cascade.
    """
    for span in soup.find_all("span", class_="sc"):
        # Ensure space BEFORE the span
        prev = span.previous_sibling
        if isinstance(prev, NavigableString) and prev and not str(prev)[-1].isspace():
            prev.replace_with(str(prev) + " ")

        # Ensure space AFTER the span — but never before punctuation
        nxt = span.next_sibling
        if isinstance(nxt, NavigableString) and nxt:
            first_char = str(nxt)[0]
            # Closing punctuation (including the curly apostrophe of "Lord’s"
            # and closing quotes) must hug the word before it.
            if not first_char.isspace() and first_char not in ',;:.!?)]’”\'"':
                nxt.replace_with(" " + str(nxt))

        # Remove the span wrapper; its text content stays in place
        span.unwrap()


# ---------------------------------------------------------------------------
# 10. Remove BCP page references (without disturbing surrounding whitespace)
# ---------------------------------------------------------------------------

def _remove_bcp_page_refs(soup: BeautifulSoup) -> None:
    """
    Strip BCP page number references from text nodes.
    IMPORTANT: only replace the node when a reference was actually found;
    never call .strip() on the result, which would destroy the leading/
    trailing whitespace that adjacent elements depend on for word spacing.
    """
    for text_node in soup.find_all(string=True):
        txt = str(text_node)
        new = _BCP_PAGE_RE.sub("", txt)
        new = _PAGE_ONLY_RE.sub("", new)
        new = _PARENS_NUM_RE.sub("", new)
        if new != txt:
            # Collapse internal double-spaces that may result from the removal
            new = re.sub(r"[ \t]{2,}", " ", new)
            text_node.replace_with(new)


# ---------------------------------------------------------------------------
# 11. Append LDF citation to lesson headings
#     The citation (e.g. "Ezek 18:1–4, 25–32") is stored only in the LDF
#     document's `citation` property.  It is never rendered to the HTML by
#     venite.app, so we capture it via JS injection (data-ldf-citation on
#     every ldf-bible-reading element) and append it here.
# ---------------------------------------------------------------------------

def _extract_citation_from_ldf_string_ids(br_el: Tag) -> str:
    """
    Fallback citation extractor: parse ldf-string id attributes.

    venite.app assigns ids of the form  {chapter}-{book_abbrev}-{verse}
    to every ldf-string verse element (e.g. "39-Gen.-1", "2-Mark-12",
    "10-1 Cor.-5").  From the first and last ids we construct:
      • single-chapter:  "ch:v1–v2"      e.g. "39:1–23"
      • multi-chapter:   "ch1:v1—ch2:v2" e.g. "9:23—10:5"
    Returns "" when no parseable ids are found.
    """
    ids = [el.get("id", "") for el in br_el.find_all("ldf-string") if el.get("id")]
    if not ids:
        return ""

    def _parse(id_str: str):
        parts = id_str.split("-")
        if len(parts) < 3:
            return None
        try:
            return int(parts[0]), int(parts[-1])   # (chapter, verse)
        except ValueError:
            return None

    first = _parse(ids[0])
    last  = _parse(ids[-1])
    if not first:
        return ""
    ch1, v1 = first
    if last and last != first:
        ch2, v2 = last
        if ch1 == ch2:
            return f"{ch1}:{v1}–{v2}"
        return f"{ch1}:{v1}—{ch2}:{v2}"
    return f"{ch1}:{v1}"


def _add_lesson_citations(soup: BeautifulSoup) -> None:
    """
    For each ldf-bible-reading, find the rendered "A Reading from…" heading
    and append " (chapter:verse)" to it inline.

    Primary source: data-ldf-citation attribute written by the JS injection.
    Fallback: parse chapter:verse from ldf-string id attributes.
    """
    for br in soup.find_all("ldf-bible-reading"):
        citation = br.get("data-ldf-citation", "").strip()
        if not citation:
            citation = _extract_citation_from_ldf_string_ids(br)
        if not citation:
            continue
        # The heading sits inside: ldf-liturgical-document.sc-ldf-bible-reading
        #   → div.container.sc-ldf-liturgical-document
        ldf_doc = br.find("ldf-liturgical-document")
        if not ldf_doc:
            continue
        container = ldf_doc.find("div", class_="container")
        if not container:
            continue
        # Find the specific child element that holds "A Reading from…" so the
        # citation is appended inline to that line rather than after all
        # child elements of the container (which would place it below the text).
        heading_el = None
        for child in container.children:
            if hasattr(child, "get_text"):
                child_text = " ".join(child.get_text().split()).lower()
                if child_text.startswith("a reading from"):
                    heading_el = child
                    break
        if heading_el is not None:
            # Append inside the heading's own <p> so the citation stays on the
            # same line (appending to the surrounding block puts it below).
            target = heading_el
            if heading_el.name != "p":
                for para in heading_el.find_all("p"):
                    if " ".join(para.get_text().split()).lower().startswith("a reading from"):
                        target = para
                        break
            target.append(f" ({citation})")


# ---------------------------------------------------------------------------
# 12. Remove empty elements left after processing
# ---------------------------------------------------------------------------

def _clean_empty_elements(soup: BeautifulSoup) -> None:
    """Remove elements that are empty after all other processing."""
    changed = True
    while changed:
        changed = False
        for el in soup.find_all(True):
            if (
                el.name not in ("br", "hr", "img", "link", "meta")
                and not el.get_text(strip=True)
                and not el.find(["br", "hr", "img"])
            ):
                el.decompose()
                changed = True


# ---------------------------------------------------------------------------
# 12. Inject liturgical section headings
#     venite.app stores section titles only in its JS component state; they
#     are not rendered to HTML.  This step inserts them two ways:
#       A) via data-ldf-label attributes written by the JS injection in
#          fetch_office_html (most accurate)
#       B) via text-content pattern matching as a reliable fallback
# ---------------------------------------------------------------------------

def _add_section_headings(soup: BeautifulSoup, office_name: str = "") -> None:
    """
    Insert h3/h4 section headings that venite.app does not render as HTML.
    Runs after _remove_verse_numbers so <sup> elements are gone, but before
    _clean_empty_elements so article wrappers are still intact.
    """

    def _norm(el) -> str:
        return " ".join(el.get_text().split()).lower()

    def _prev_is_heading(el) -> bool:
        """True if an h1-h4 immediately precedes el's outermost article."""
        art = el.find_parent("article") or el
        prev = art.find_previous_sibling()
        while prev and isinstance(prev, NavigableString):
            prev = prev.find_previous_sibling()
        return bool(prev and getattr(prev, "name", "") in ("h1","h2","h3","h4"))

    def _insert_h3_before(el, text, css="section-heading"):
        art = el.find_parent("article") or el
        h = soup.new_tag("h3", attrs={"class": css})
        h.string = text
        art.insert_before(h)

    def _insert_h4_before(el, text, css="lesson-heading"):
        art = el.find_parent("article") or el
        h = soup.new_tag("h3", attrs={"class": css})
        h.string = text
        art.insert_before(h)

    # ── A. Section titles from JS-injected data-ldf-label on ldf-heading ──
    # Map normalised label text → display text (keep only section titles)
    _ldf_heading_map = {
        "confession of sin":          "A Confession of Sin",
        "a confession of sin":        "A Confession of Sin",
        "invitatory and psalter":     "Invitatory and Psalter",
        "the invitatory and psalter": "Invitatory and Psalter",
        "the lessons":                "The Lessons",
        "lessons":                    "The Lessons",
        "the apostles' creed":        "The Apostles' Creed",
        "apostles' creed":            "The Apostles' Creed",
        "the prayers":                "The Prayers",
        "prayers":                    "The Prayers",
        "the lord's prayer":          "The Lord's Prayer",
        "lord's prayer":              "The Lord's Prayer",
        "suffrages":                  "Suffrages",
    }
    # Invitatory canticles: labelled like psalms/canticles, not sections.
    _ldf_canticle_map = {
        "venite": "Venite", "venite (bcp)": "Venite",
        "jubilate": "Jubilate", "jubilate (bcp)": "Jubilate",
        "pascha nostrum": "Pascha Nostrum",
    }
    injected_sections: set = set()
    for ldf_h in soup.find_all("ldf-heading"):
        label = ldf_h.get("data-ldf-label", "").strip()
        norm  = label.lower()
        mapped = _ldf_heading_map.get(norm)
        if mapped and mapped not in injected_sections:
            h = soup.new_tag("h3", attrs={"class": "section-heading"})
            h.string = mapped
            ldf_h.insert_before(h)
            injected_sections.add(mapped)

    # The Venite / Jubilate / Pascha Nostrum are ldf-psalm elements whose
    # label is the canticle's name; give them a heading like any canticle.
    for ldf_p in soup.find_all(["ldf-psalm", "ldf-heading"]):
        canticle = _ldf_canticle_map.get(ldf_p.get("data-ldf-label", "").strip().lower())
        if canticle and not any(
            " ".join(x.get_text().split()) == canticle for x in soup.find_all("h3")
        ):
            _insert_h3_before(ldf_p, canticle, css="canticle-heading")

    # ── B. Text-pattern fallback ──────────────────────────────────────────
    # Only inject headings for sections not already added via A above.

    # B1. Confession of Sin
    # Patterns cover MP/EP ("Most merciful God…"), Compline invitation
    # ("Let us confess our sins to God"), and Compline confession body
    # ("Almighty God, our heavenly Father: we have sinned…").
    if "A Confession of Sin" not in injected_sections:
        for el in soup.find_all(["p", "div"]):
            t = _norm(el)
            if ("most merciful god" in t
                    or "almighty and most merciful father" in t
                    or "i confess to almighty god" in t
                    or "let us confess our sins to god" in t):
                if not _prev_is_heading(el):
                    _insert_h3_before(el, "A Confession of Sin")
                break

    # B2. Invitatory and Psalter
    #     Morning Prayer: "Lord, open our lips" versicle.
    #     Evening Prayer: "O God, make speed to save us" opening versicle.
    if "Invitatory and Psalter" not in injected_sections:
        for preces in soup.find_all("div", class_="preces-block"):
            t = _norm(preces)
            if "open our lips" in t or (
                "make speed to save us" in t and office_name == "Evening Prayer"
            ):
                if not _prev_is_heading(preces):
                    _insert_h3_before(preces, "Invitatory and Psalter")
                break

    # B3. The Lessons (section header) + The First / Second Lesson
    # For Noonday Prayer and Compline the single short lesson is headed
    # "A Short Reading" (an h3 section heading, not a subsection h4).
    # Short readings don't have "A Reading from…" text; find any bible-reading div.
    # Full lessons in MP/EP always start with "A Reading from [book]", so filter those.
    _is_noonday_or_compline = office_name in ("Noonday Prayer", "Compline")
    if _is_noonday_or_compline:
        lesson_divs = soup.find_all("div", class_="bible-reading")
    else:
        lesson_divs = [
            d for d in soup.find_all("div", class_="bible-reading")
            if "a reading from" in _norm(d) or "a reading" in _norm(d)
        ]
    if lesson_divs:
        if _is_noonday_or_compline:
            if not _prev_is_heading(lesson_divs[0]):
                _insert_h3_before(lesson_divs[0], "A Short Reading")
        else:
            if "The Lessons" not in injected_sections and len(lesson_divs) > 1:
                _insert_h3_before(lesson_divs[0], "The Lessons")
            names = {1: "The First Lesson", 2: "The Second Lesson", 3: "The Third Lesson"}
            for i, br_div in enumerate(lesson_divs, start=1):
                label = names.get(i, f"Lesson {i}") if len(lesson_divs) > 1 else "The Lesson"
                # The "The Lessons" section heading directly precedes the first
                # lesson, so only skip if a lesson heading is already there.
                art  = br_div.find_parent("article") or br_div
                prev = art.find_previous_sibling()
                if not (prev and "lesson-heading" in (prev.get("class") or [])):
                    _insert_h4_before(br_div, label)

    # B4. The Apostles' Creed
    if "The Apostles' Creed" not in injected_sections:
        for el in soup.find_all(["p", "div"]):
            t = _norm(el)
            if "i believe in god" in t and len(t) > 40:
                if not _prev_is_heading(el):
                    _insert_h3_before(el, "The Apostles' Creed")
                break

    # B5. The Prayers
    #     MP/EP: opened by "The Lord be with you".
    #     Compline: opened by the "Into your hands" responsory.
    #     Noonday: opened by the Kyrie (if present).
    if "The Prayers" not in injected_sections:
        found_prayers = False
        for preces in soup.find_all("div", class_="preces-block"):
            t = _norm(preces)
            if "lord be with you" in t:
                if not _prev_is_heading(preces):
                    _insert_h3_before(preces, "The Prayers")
                found_prayers = True
                break
        if not found_prayers and office_name == "Compline":
            # Compline: "The Prayers" begins with the "Into your hands" responsory
            for preces in soup.find_all("div", class_="preces-block"):
                t = _norm(preces)
                if "into your hands" in t and "commend my spirit" in t:
                    if not _prev_is_heading(preces):
                        _insert_h3_before(preces, "The Prayers")
                    found_prayers = True
                    break
        if not found_prayers and office_name == "Noonday Prayer":
            # Noonday: the Kyrie may be ldf-responsive-prayer.responsive rather than
            # a preces-block, so search any element for the Kyrie text.
            for el in soup.find_all(["div", "ldf-responsive-prayer"]):
                t = _norm(el)
                if "lord, have mercy" in t and "christ, have mercy" in t:
                    if not _prev_is_heading(el):
                        _insert_h3_before(el, "The Prayers")
                    found_prayers = True
                    break

    # B6. Compline: the "Into your hands" responsory is headed "Responsory";
    #     The Prayers (Kyrie, Lord's Prayer, collects) begin at the Kyrie —
    #     the same place they begin in Noonday Prayer.
    if office_name == "Compline":
        for h in soup.find_all("h3"):
            if " ".join(h.get_text().split()) == "The Prayers":
                h.string = "Responsory"
        for preces in soup.find_all("div", class_="preces-block"):
            t = _norm(preces)
            if "lord, have mercy" in t and "christ, have mercy" in t:
                if not _prev_is_heading(preces):
                    _insert_h3_before(preces, "The Prayers")
                break

    # B7. Closing Prayer — Noonday Prayer only.
    #     The "Lord, hear our prayer" versicle pair that precedes the collect.
    if office_name == "Noonday Prayer":
        for preces in soup.find_all("div", class_="preces-block"):
            t = _norm(preces)
            if "lord, hear our prayer" in t and "let our cry come to you" in t:
                if not _prev_is_heading(preces):
                    _insert_h3_before(preces, "Closing Prayer")
                break

    # B8. Nunc Dimittis — Compline only.
    #     Insert heading before the opening antiphon ("Guide us waking") that
    #     precedes the canticle.
    if office_name == "Compline":
        for el in soup.find_all(string=re.compile(r"guide us waking", re.I)):
            art = el.find_parent("article") or el.parent
            if not _prev_is_heading(art):
                _insert_h3_before(art, "Nunc Dimittis", css="canticle-heading")
            break

    # B9. Closing Prayer — Compline only.
    #     Insert heading immediately before "Let us bless the Lord."
    if office_name == "Compline":
        for preces in soup.find_all("div", class_="preces-block"):
            t = _norm(preces)
            if "let us bless the lord" in t:
                if not _prev_is_heading(preces):
                    _insert_h3_before(preces, "Closing Prayer")
                break
        else:
            # Fallback: search any element text
            for el in soup.find_all(string=re.compile(r"let us bless the lord", re.I)):
                art = el.find_parent("article") or el.parent
                if not _prev_is_heading(art):
                    _insert_h3_before(art, "Closing Prayer")
                break

    # B10. Opening Sentence — Morning and Evening Prayer.
    #      The seasonal scripture sentence precedes every other heading.
    if office_name in ("Morning Prayer", "Evening Prayer"):
        first_br = soup.find("div", class_="bible-reading")
        if (first_br is not None and first_br.find_previous("h3") is None
                and not _prev_is_heading(first_br)):
            _insert_h3_before(first_br, "Opening Sentence")

    # B11. Absolution — the prayer that follows the Confession of Sin.
    for art in soup.find_all("article"):
        if art.find("article"):
            continue          # only the innermost article
        if _norm(art).startswith("almighty god have mercy on us, forgive us all our sins"):
            if not _prev_is_heading(art):
                _insert_h3_before(art, "Absolution", css="subsection-heading")
            break


# ---------------------------------------------------------------------------
# 12b. Flatten drop caps; strip venite.app's framework markup
# ---------------------------------------------------------------------------

def _flatten_dropcaps(soup: BeautifulSoup) -> None:
    """
    venite.app wraps an initial letter as <span class="firstword"><span
    class="drop">P</span>urify</span>.  Merge it back into plain text so no
    reader can break the word apart.
    """
    for span in soup.find_all("span", class_=["drop", "firstword"]):
        span.unwrap()
    if hasattr(soup, "smooth"):
        soup.smooth()           # merge adjacent text nodes


def _strip_framework_markup(soup: BeautifulSoup) -> None:
    """
    Last step: remove everything venite.app's Angular/Stencil app left behind
    that an EPUB does not need — comments, custom <ldf-*>/<ion-*> elements
    (unwrapped; their children stay), framework class names, and every
    attribute except `class`
    (this drops hundreds of empty or auto-generated ids per page and keeps
    the XHTML valid).
    """
    for c in soup.find_all(string=lambda t: isinstance(t, Comment)):
        c.extract()
    for el in soup.find_all(
        lambda t: t.name and (t.name.startswith("ldf-") or t.name.startswith("ion-"))
    ):
        el.unwrap()
    # Framework class names (sc-ldf-*, hydrated …) are noise, except the two
    # the stylesheet still targets.
    keep_sc = {"sc-ldf-psalm", "sc-ldf-refrain"}
    for el in soup.find_all(True):
        classes = [
            c for c in (el.get("class") or [])
            if c in keep_sc or not (c.startswith("sc-") or c == "hydrated")
        ]
        el.attrs = {"class": classes} if classes else {}
    if hasattr(soup, "smooth"):
        soup.smooth()


# ---------------------------------------------------------------------------
# 13. Add structural <hr> separators at major liturgical transitions
# ---------------------------------------------------------------------------

def _add_structural_separators(soup: BeautifulSoup) -> None:
    """
    Insert <hr class="office-break"> between major liturgical sections that
    otherwise run together visually, and annotate specific paragraphs with
    helper CSS classes for fine-grained spacing.

    Handled transitions (all offices where applicable):
      • After confession → before absolution
      • After absolution → before "O God, make speed" (Compline)
      • Before "Our help is in the name of the Lord" (Compline)
      • Before "Let us bless the Lord" (closing)
      • "Thanks be to God" short-reading response → reading-response class
      • "Let us pray" paragraph → preces-letuspray class (extra top-margin)
    """

    def _norm(el) -> str:
        return " ".join(el.get_text().split()).lower()

    def _hr():
        return soup.new_tag("hr", attrs={"class": "office-break"})

    def _after_art(el):
        art = el.find_parent("article") or el
        art.insert_after(_hr())

    def _before_art(el):
        art = el.find_parent("article") or el
        art.insert_before(_hr())

    # -- 1. After confession article --
    for el in soup.find_all(["p", "div"]):
        t = _norm(el)
        if (("most merciful god" in t and "sinned against you" in t)
                or ("almighty god, our heavenly father" in t and "sinned against you" in t)):
            _after_art(el)
            break

    # -- 2. After absolution article (before "O God make speed" in Compline) --
    for el in soup.find_all(["p", "div"]):
        t = _norm(el)
        if "may the almighty god grant" in t and "forgiveness" in t:
            _after_art(el)
            break

    # -- 3. Before "Our help is in the name of the Lord" (Compline opening) --
    #    This preces exchange follows the opening blessing; hr marks the section break.
    for preces in soup.find_all("div", class_="preces-block"):
        t = _norm(preces)
        if "our help is in the name of the lord" in t and "maker of heaven" in t:
            _before_art(preces)
            break

    # -- 4. Before "Let us bless the Lord" (closing of every office) --
    # Search preces-blocks first (MP/EP/Compline); fall back to any element
    # for offices (Noonday) where the closing versicle is in ldf-responsive-prayer.
    # Skip the <hr> if a section heading already immediately precedes the article
    # (e.g. Compline's "Closing Prayer" h3 already marks the transition).
    def _before_art_unless_headed(el):
        art = el.find_parent("article") or el
        prev = art.find_previous_sibling()
        while prev and isinstance(prev, NavigableString):
            prev = prev.find_previous_sibling()
        if prev and getattr(prev, "name", "") in ("h1", "h2", "h3", "h4"):
            return  # heading already provides the visual break
        art.insert_before(_hr())

    _bless_found = False
    for preces in soup.find_all("div", class_="preces-block"):
        t = _norm(preces)
        if "let us bless the lord" in t:
            _before_art_unless_headed(preces)
            _bless_found = True
            break
    if not _bless_found:
        for el in soup.find_all(string=re.compile(r"let us bless the lord", re.I)):
            _before_art_unless_headed(el.parent)
            break

    # -- 5. "Thanks be to God" response inside short readings → reading-response class --
    for reading_div in soup.find_all("div", class_="bible-reading"):
        for span in reading_div.find_all("span", class_="response"):
            if "thanks be to god" in _norm(span):
                p = span.find_parent("p")
                if p:
                    cls = list(p.get("class") or [])
                    if "reading-response" not in cls:
                        p["class"] = cls + ["reading-response"]

    # -- 6. "Let us pray" versicle → preces-letuspray class (extra top-margin) --
    for p in soup.find_all("p"):
        t = re.sub(r"[.,!?;:]+$", "", _norm(p)).strip()
        if t == "let us pray":
            cls = list(p.get("class") or [])
            if "preces-letuspray" not in cls:
                p["class"] = cls + ["preces-letuspray"]


# ---------------------------------------------------------------------------
# 14. Add collect headings and separators
# ---------------------------------------------------------------------------

# Distinctive substrings (lowercase) for fixed named collects.
# Using `in` containment rather than prefix matching so minor wording
# variations (punctuation, capitalisation) in venite.app don't break the match.
_FIXED_COLLECT_FINGERPRINTS: List[Tuple[str, str]] = [
    # Morning Prayer: "A Collect for Guidance"
    # venite.app Rite II: "Heavenly Father, in you we live and move…"
    ("heavenly father, in you we live and move and have our being",
     "A Collect for Guidance"),
    # Morning Prayer: "A Prayer for Mission" (standard form)
    ("almighty and everlasting god, by whose spirit the whole body of your faithful",
     "A Prayer for Mission"),
    # Morning Prayer: "A Prayer for Mission" (Lenten/alternate form)
    ("lord jesus christ, you stretched out your arms of love on the hard wood of the cross",
     "A Prayer for Mission"),
    # Evening Prayer: "A Collect for Peace"
    ("o god, you manifest in your servants the signs of your presence",
     "A Collect for Peace"),
    ("most holy god, the source of all good desires",
     "A Collect for Peace"),
    # Evening Prayer: "A Collect for Aid Against Perils" (multiple BCP variants)
    ("keep watch, dear lord, with those who work, or watch, or weep",
     "A Collect for Aid Against Perils"),
    ("lighten our darkness, we pray, o lord",
     "A Collect for Aid Against Perils"),
    ("o god, the life of all who live, the light of the faithful",
     "A Collect for Aid Against Perils"),
    # Evening Prayer: "A Prayer for Mission"
    ("o god and father of all, whom the whole heavens adore",
     "A Prayer for Mission"),
    # Compline collects (aid against perils — multiple BCP variants)
    ("be our light in the darkness, o lord, and in your great mercy",
     "A Collect for Aid Against Perils"),
    ("visit this place, o lord, and drive far from it all snares of the enemy",
     "A Collect for Aid Against Perils"),
    ("be present, o merciful god, and protect us through the hours of this night",
     "A Collect for Aid Against Perils"),
    ("look down, o lord, from your heavenly throne, and illumine this night",
     "A Collect for Aid Against Perils"),
    # Shared (MP + EP): "The General Thanksgiving"
    ("accept, o lord, our thanks and praise for all that you have done for us",
     "The General Thanksgiving"),
    # venite.app may have no space after comma: "Father of all mercies,we your unworthy servants"
    ("father of all mercies",
     "The General Thanksgiving"),
    # Belt-and-suspenders: "unworthy servants give you humble thanks" is unique
    ("unworthy servants give you humble thanks",
     "The General Thanksgiving"),
    # Shared: "A Prayer of St. Chrysostom"
    ("almighty god, you have given us grace at this time with one accord to make",
     "A Prayer of St. Chrysostom"),
]


def _add_collect_structure(soup: BeautifulSoup, office_name: str = "") -> None:
    """
    Add h4 collect headings and hr separators between named collects.

    Strategy:
      1. Label fixed collects (Guidance, Mission, Thanksgiving, Chrysostom …)
         by matching text fingerprints against ldf-text elements.
      2. Label day-specific collects using data-ldf-label from JS injection.
         "Collect of the Day" labels are normalised to "The Collect(s) of the Day".
      3. For Noonday / Compline, add an office-specific h4 heading before the
         first unlabelled ldf-text article that follows a "Let us pray" block.
         Compline receives a heading only on the first collect.
      4. Insert <hr class="collect-break"> between consecutive collect h4s.
    """

    def _norm(el) -> str:
        return " ".join(el.get_text().split()).lower()

    def _prev_heading(el) -> Optional[Tag]:
        """Return the immediately preceding h3/h4, skipping whitespace nodes."""
        art = el.find_parent("article") or el
        sib = art.find_previous_sibling()
        while sib and isinstance(sib, NavigableString):
            sib = sib.find_previous_sibling()
        return sib if (sib and getattr(sib, "name", "") in ("h3", "h4")) else None

    labeled: set = set()    # ids of already-labelled article elements

    def _label_art(art, heading_text: str) -> None:
        if id(art) in labeled:
            return
        labeled.add(id(art))
        if not _prev_heading(art.find("ldf-text") or art):
            h4 = soup.new_tag("h3", attrs={"class": "collect-heading"})
            h4.string = heading_text
            art.insert_before(h4)

    # ── 1. Fixed collects by text fingerprint ─────────────────────────────
    for fingerprint, label in _FIXED_COLLECT_FINGERPRINTS:
        for ldf in soup.find_all("ldf-text"):
            t = _norm(ldf)
            if fingerprint in t:
                art = ldf.find_parent("article") or ldf
                _label_art(art, label)
                break

    # ── 2. Day-specific collects via data-ldf-label (JS injection) ────────
    for ldf in soup.find_all("ldf-text"):
        raw_label = ldf.get("data-ldf-label", "").strip()
        if not raw_label:
            continue
        ll = raw_label.lower()
        if any(k in ll for k in ("collect", "prayer for", "thanksgiving")):
            art = ldf.find_parent("article") or ldf
            display_label = (
                "The Collect(s) of the Day" if "collect of the day" in ll
                else raw_label
            )
            _label_art(art, display_label)

    # ── 2b. MP/EP: anchor backward from first labeled fixed collect ──────────
    # On feast days venite.app sets data-ldf-label to the feast name (e.g.
    # "Philip and James, Apostles") rather than "Collect of the Day", so
    # Step 2 misses it.  The actual DOM order in the Prayers section is:
    #   "Let us pray" preces → Lord's Prayer → Suffrages → [day collect] →
    #   A Collect for Guidance (MP) / A Collect for Peace (EP) → …
    # Walking forward from "Let us pray" always hits the Lord's Prayer first
    # and breaks.  Instead, anchor on the first already-labeled fixed collect
    # in document order and look at the element immediately preceding it —
    # that is always the day collect.  Handles both direct <article> siblings
    # and day collects wrapped in an <ldf-option> element.
    if office_name in ("Morning Prayer", "Evening Prayer"):
        for art in soup.find_all("article"):
            if id(art) not in labeled or not art.find("ldf-text"):
                continue
            # art is the first labeled fixed collect in document order.
            # Walk backward past any h3/hr elements that _label_art already
            # injected before this article (e.g. the "A Collect for Fridays"
            # heading inserted by Step 2 just above) to reach the preceding
            # article or ldf-option element.
            sib = art.find_previous_sibling()
            while sib and (
                isinstance(sib, NavigableString)
                or getattr(sib, "name", "") in ("h3", "hr")
            ):
                sib = sib.find_previous_sibling()
            if not sib:
                break
            candidate_art = None
            sib_name = getattr(sib, "name", "")
            if sib_name == "article":
                candidate_art = sib
            elif sib_name == "ldf-option":
                candidate_art = sib.find("article")
            if (candidate_art
                    and id(candidate_art) not in labeled
                    and candidate_art.find("ldf-text")
                    and not candidate_art.find("ldf-psalm")
                    and not candidate_art.find("div", class_="preces-block")
                    and "our father" not in _norm(candidate_art)):
                _label_art(candidate_art, "The Collect(s) of the Day")
            break  # only process the first labeled article

    # ── 3. Noonday / Compline: office-specific heading after "Let us pray" ─
    # Walk forward from each "Let us pray" preces block and label unlabelled
    # ldf-text articles.  Compline gets a heading only on the first collect.
    if office_name == "Compline":
        collect_label = "The Collects for Compline"
    elif office_name == "Noonday Prayer":
        collect_label = "The Collect of Noonday Prayer"
    else:
        collect_label = "The Collect(s) of the Day"

    for preces_div in soup.find_all("div", class_="preces-block"):
        if "let us pray" not in _norm(preces_div):
            continue
        preces_art = preces_div.find_parent("article") or preces_div
        sib = preces_art
        for _ in range(3):          # label up to 3 following collect articles
            sib = sib.find_next_sibling("article")  # skip headings/hrs
            if not sib:
                break
            if not sib.find("ldf-text"):
                break               # hit a non-ldf-text element; stop
            if sib.find("ldf-psalm") or sib.find("div", class_="preces-block"):
                break               # hit psalms or another preces block; stop
            if "our father" in _norm(sib):
                break               # The Lord's Prayer, not a collect
            _label_art(sib, collect_label)
            if office_name == "Compline":
                break               # heading on first collect only

    # ── 4. hr separator between consecutive collect headings ──────────────
    for h4 in soup.find_all("h3", class_="collect-heading"):
        prev = h4.find_previous_sibling()
        while prev and isinstance(prev, NavigableString):
            prev = prev.find_previous_sibling()
        # If previous sibling is an article (a collect body), add separator
        if prev and getattr(prev, "name", "") == "article":
            hr = soup.new_tag("hr", attrs={"class": "collect-break"})
            h4.insert_before(hr)

    # ── 5. Compline: override any fingerprint-derived heading with generic label ──
    # Steps 1–2 may label individual Compline collects by name (e.g.
    # "A Collect for Aid Against Perils") before Step 3 can apply the generic
    # label.  Rename every collect heading in Compline to the office label.
    if office_name == "Compline":
        for h in soup.find_all("h3", class_="collect-heading"):
            h.string = collect_label


# ---------------------------------------------------------------------------
# 14b. Name The Lord's Prayer and the Suffrages
# ---------------------------------------------------------------------------

def _add_prayer_headings(soup: BeautifulSoup) -> None:
    """
    Head "The Lord's Prayer" and "Suffrages" wherever an office has them, in
    the same style as the collect headings ("The Collect(s) of the Day").

    Runs after the collect headings are in place: _add_collect_structure
    renames every collect-heading in Compline, so these must come later.
    """
    def _norm(el) -> str:
        return " ".join(el.get_text().split()).lower()

    def _art(el):
        return el.find_parent("article") or el

    def _prev_is_heading(art) -> bool:
        sib = art.find_previous_sibling()
        while sib and isinstance(sib, NavigableString):
            sib = sib.find_previous_sibling()
        return bool(sib and getattr(sib, "name", "") in ("h1", "h2", "h3", "h4"))

    done: set = set()

    def _label(art, text: str) -> None:
        if id(art) in done:
            return
        done.add(id(art))
        if _prev_is_heading(art):
            return
        sib = art.find_previous_sibling()
        while sib and isinstance(sib, NavigableString):
            sib = sib.find_previous_sibling()
        if sib is not None and getattr(sib, "name", "") == "article":
            art.insert_before(soup.new_tag("hr", attrs={"class": "collect-break"}))
        h = soup.new_tag("h3", attrs={"class": "collect-heading"})
        h.string = text
        art.insert_before(h)

    # The Lord's Prayer — by venite.app label where present (Morning and
    # Evening Prayer) …
    for el in soup.find_all("ldf-text"):
        label = el.get("data-ldf-label", "").strip().lower().replace("’", "'")
        if label == "the lord's prayer":
            _label(_art(el), "The Lord's Prayer")
    # … otherwise by its opening words (Noonday Prayer, Compline).
    for art in soup.find_all("article"):
        if art.find("article"):
            continue                      # innermost articles only
        if _norm(art).startswith("our father, who art in heaven"):
            _label(art, "The Lord's Prayer")

    # Suffrages A / B — by label, or by the opening of Suffrages A.
    for el in soup.find_all("ldf-responsive-prayer"):
        if el.get("data-ldf-label", "").strip().lower().startswith("suffrages"):
            _label(_art(el), "Suffrages")
    for art in soup.find_all("article"):
        if art.find("article"):
            continue
        if _norm(art).startswith("show us your mercy, o lord"):
            _label(art, "Suffrages")


# ---------------------------------------------------------------------------
# 14c. Compact edition: let the device handle indents and line breaks
# ---------------------------------------------------------------------------

_SENTENCE_END = (".", "?", "!", ".”", "?”", "!”", ".\"", "?\"", "!\"")


def _ends_sentence(text: str) -> bool:
    return text.rstrip().endswith(_SENTENCE_END)


def _compact_reflow(soup: BeautifulSoup) -> None:
    """
    Flow text instead of hard-wrapping it, for small displays where indented
    and short lines wrap awkwardly.

      • Psalms and canticles: every verse/half-verse pair (the indented
        second line) becomes one flowing line.
      • Prayers set with hard line breaks (Confession, Creed, General
        Thanksgiving …): a break is kept only where a sentence ends.
      • The Lord's Prayer: its short lines are joined the same way, so it
        reads as five sentences.
    """
    # Psalms and canticles
    for text_div in soup.find_all("div", class_="text"):
        lines = text_div.find_all("div", class_=["verse", "halfverse"], recursive=False)
        if not lines:
            continue
        others = [
            c for c in text_div.children
            if not (isinstance(c, NavigableString) and not c.strip())
            and c not in lines and getattr(c, "name", "") != "br"
        ]
        if others:
            continue                     # unexpected content: leave untouched
        para = soup.new_tag("p", attrs={"class": "psalm-verse"})
        for i, line in enumerate(lines):
            if i:
                para.append(" ")
            for child in list(line.contents):
                para.append(child.extract())
        text_div.replace_with(para)

    # A short reading's citation ("... Baruch 5:5", "... Amen. Ephesians
    # 3:20,21") follows the text on the same line, not on a line of its own.
    for span in soup.find_all("span", class_="inline-citation"):
        prev = span.previous_element
        while isinstance(prev, NavigableString) and not prev.strip():
            prev = prev.previous_element
        if getattr(prev, "name", None) == "br":
            prev.replace_with(" ")

    # Hard line breaks inside prayers
    for br in list(soup.find_all("br")):
        prev = br.find_previous(string=True)
        while prev is not None and not prev.strip():
            prev = prev.find_previous(string=True)
        if prev is None:
            continue
        if not _ends_sentence(str(prev)):
            br.replace_with(" ")

    # The device indents only the first line of a paragraph, so a prayer with
    # line breaks looks ragged.  Turn each remaining break into a paragraph
    # break so every line is treated alike (as psalm verses already are).
    for par in list(soup.find_all("p")):
        if par.find("br") is None:
            continue
        for wrap in par.find_all(True):
            if wrap.name != "br" and wrap.find("br") is not None:
                wrap.unwrap()             # wrapper around a break: lift it
        if par.find("br", recursive=False) is None:
            continue
        pieces, cur = [], []
        for child in list(par.contents):
            if getattr(child, "name", None) == "br":
                pieces.append(cur)
                cur = []
            else:
                cur.append(child.extract())
        pieces.append(cur)
        anchor = par
        for piece in pieces:
            if not "".join(getattr(n, "get_text", lambda: str(n))() for n in piece).strip():
                continue
            new_p = soup.new_tag("p", attrs=dict(par.attrs))
            for n in piece:
                new_p.append(n)
            anchor.insert_after(new_p)
            anchor = new_p
        par.decompose()

    # The Lord's Prayer: one <p> per short line -> join until a sentence ends
    for art in soup.find_all("article"):
        if art.find("article"):
            continue
        if " ".join(art.get_text().split()).lower().startswith("our father, who art"):
            paras = art.find_all("p", class_="text-body")
            keep = None
            for para in paras:
                if keep is not None and not _ends_sentence(keep.get_text()):
                    keep.append(" ")
                    for child in list(para.contents):
                        keep.append(child.extract())
                    para.decompose()
                else:
                    keep = para
    # The device sizes headings by level and ignores the book's CSS, so use
    # real levels: section headings h4, items (psalm, lesson, collect) h5.
    for h in soup.find_all("h3"):
        h.name = "h4" if "section-heading" in h.get("class", []) else "h5"

    if hasattr(soup, "smooth"):
        soup.smooth()


# ---------------------------------------------------------------------------
# 15. Filter Compline to a single collect
# ---------------------------------------------------------------------------

_COMPLINE_KEEP_COLLECT = "keep watch, dear lord, with those who work, or watch, or weep"

def _filter_compline_collect(soup: BeautifulSoup) -> None:
    """
    Compline provides several interchangeable collects; retain only
    "Keep watch, dear Lord…" and remove any others that venite.app rendered.

    Strategy: find every ldf-text article that follows a "Let us pray" preces
    block; keep the first one whose text contains the desired fingerprint,
    and decompose the rest.
    """
    def _norm(el) -> str:
        return " ".join(el.get_text().split()).lower()

    for preces_div in soup.find_all("div", class_="preces-block"):
        if "let us pray" not in _norm(preces_div):
            continue
        preces_art = preces_div.find_parent("article") or preces_div

        # Collect all consecutive ldf-text articles following "Let us pray"
        collect_arts = []
        sib = preces_art
        while True:
            sib = sib.find_next_sibling("article")
            if not sib or not sib.find("ldf-text"):
                break
            if sib.find("ldf-psalm") or sib.find("div", class_="preces-block"):
                break
            if "our father" in _norm(sib):
                break
            collect_arts.append(sib)

        if not collect_arts:
            continue

        # Identify which article contains the desired collect
        keep = None
        for art in collect_arts:
            if _COMPLINE_KEEP_COLLECT in _norm(art):
                keep = art
                break

        # If the desired collect is present, remove all others
        if keep is not None:
            for art in collect_arts:
                if art is not keep:
                    art.decompose()


# ---------------------------------------------------------------------------
# Main HTML processing pipeline
# ---------------------------------------------------------------------------

def process_office_html(
    raw_html: str,
    d: date,
    office_name: str,
    debug: bool = False,
    compact: bool = False,
) -> str:
    """
    Parse and format raw HTML from venite.app into clean XHTML for the EPUB.
    Returns an HTML fragment string (no <html>/<body> wrappers).

    compact – flow indented and hard-wrapped lines (see _compact_reflow).
    """
    soup = BeautifulSoup(raw_html, "lxml")

    # Locate the compiled liturgy section
    liturgy: Optional[Tag] = (
        soup.find("section", class_="liturgy")
        or soup.find(class_=re.compile(r"\bliturgy\b"))
        or soup.find("ion-content")
        or soup.find("main")
    )

    if liturgy is None:
        if debug:
            (CACHE_DIR / f"debug_{d.isoformat()}_{office_name.replace(' ', '_')}.html"
             ).write_text(raw_html, encoding="utf-8")
        return (
            f'<p class="error"><em>Content unavailable for '
            f'{office_name} on {day_ordinal(d)}</em></p>'
        )

    working = BeautifulSoup(str(liturgy), "lxml")

    # ── Processing pipeline ──────────────────────────────────────────────
    _remove_option_selectors(working)    # tab bars → h3/p headings or removed
    _remove_rubrics(working)             # red instruction text
    _remove_meditation(working)          # meditation timer + P&T section
    _convert_preces_tables(working)      # label | text → clean paragraphs
    _fix_lords_prayer(working, office_name)  # force Traditional if Contemporary rendered; strip doxology for Compline
    _fix_antiphons(working)              # antiphon only before psalm + after Gloria
    _fix_gloria(working)                 # collapse split Gloria Patri to one string
    _fix_preces_layout(working)          # remove indent from short V/R pairs
    _move_citations_under_headers(working)
    _remove_asterisks(working)           # psalm mediant *
    _handle_psalm_headings(working)      # canticle h5 → h3; psalm sub → removed
                                         # MUST run before _remove_verse_numbers
    _remove_verse_numbers(working)       # <sup> verse numbers in lessons
    _add_lesson_citations(working)       # append (Book chapter:verse) to lesson headings
    _add_section_headings(working, office_name)  # inject missing liturgical headings
    _flatten_dropcaps(working)           # "<span drop>P</span>urify" -> "Purify"
    _fix_sc_span_spaces(working)         # spaces around "Lord"/"God" spans
    _remove_bcp_page_refs(working)       # BCP p. XX references
    _add_structural_separators(working)  # <hr> at major section transitions
    _add_collect_structure(working, office_name)  # h4 headings + separators for collects
    if office_name == "Compline":
        _filter_compline_collect(working)    # keep only "Keep watch, dear Lord…"
    _add_prayer_headings(working)        # "The Lord's Prayer", "Suffrages"
    _clean_empty_elements(working)
    if compact:
        _compact_reflow(working)         # merge verse/half-verse, flow prayers
    _strip_framework_markup(working)     # drop ldf-*/ion-* wrappers, ids, styles

    body = working.find("body")
    if body:
        return "".join(str(c) for c in body.children)
    return str(working)


# ===========================================================================
# EPUB assembly
# ===========================================================================

EPUB_CSS = """\
@charset "UTF-8";

/* ═══════════════════════════════════════════════════════════════════════
   BCP Daily Office — EPUB stylesheet

   Deliberately light: no font-family and no absolute sizes, so the reader's
   own font and size settings always win.  Hierarchy, from loudest to
   quietest:
     h1 day · h2 office · h3.section-heading · h3 item headings (psalm,
     canticle, lesson, collect) · h3.subsection-heading
   ═══════════════════════════════════════════════════════════════════════ */

body {
    line-height: 1.5;
    margin: 0;
    padding: 0.5em 0.8em;
    color: #000;
}

/* ── Day heading and orientation line (first office of each day) ── */
h1.day-header {
    font-size: 1.5em;
    text-align: center;
    margin: 0.6em 0 0.2em;
}
p.day-subtitle {
    text-align: center;
    font-style: italic;
    font-size: 1.1em;
    margin: 0.1em 0;
}
p.day-meta {
    text-align: center;
    font-size: 0.85em;
    margin: 0.1em 0 1em;
    color: #444;
}

/* ── Office heading (one office per chapter file) ── */
h2.office-heading {
    font-size: 1.3em;
    font-variant: small-caps;
    letter-spacing: 0.06em;
    text-align: center;
    margin: 0.4em 0 0;
    padding: 0.5em 0;
    border-top: 2px solid #333;
    border-bottom: 2px solid #333;
}
p.office-date {
    text-align: center;
    font-size: 0.85em;
    margin: 0.4em 0 0;
    color: #444;
}

/* ── Major section headings (Confession, Invitatory, The Lessons …) ── */
h3 {
    font-size: 1.05em;
    font-weight: bold;
    margin: 1.8em 0 0.4em;
}
h3.section-heading {
    font-variant: small-caps;
    letter-spacing: 0.05em;
    padding-bottom: 0.15em;
    border-bottom: 1px solid #555;
}

/* ── Item headings: psalms, canticles, lessons, collects ── */
h3.psalm-heading,
h3.canticle-heading,
h3.lesson-heading,
h3.collect-heading {
    font-size: 1em;
    font-style: italic;
    margin: 1.4em 0 0.3em;
    border: none;
}

/* ── Quietest level: small labels inside a section (Absolution, …) ── */
h3.subsection-heading {
    font-size: 0.95em;
    font-style: italic;
    font-weight: normal;
    margin: 1.2em 0 0.3em;
    border: none;
}

h5, h6 {
    font-size: 0.92em;
    font-style: italic;
    font-weight: normal;
    margin: 0.8em 0 0.2em;
}

/* ── Citation moved under header ── */
p.citation-ref {
    font-style: italic;
    font-size: 0.87em;
    margin: -0.2em 0 0.9em 0.4em;
    color: #444;
}

span.inline-citation {
    font-style: italic;
}

/* ── General text ── */
p {
    margin: 0.4em 0;
    text-indent: 0;
}

p.collect-title {
    font-weight: bold;
    font-size: 0.92em;
    margin: 1.5em 0 0.3em;
}

article {
    margin-top: 1em;
}

.text-body {
    margin: 0.3em 0;
}

/* ── Responsive prayers: officiant in roman, people in bold ── */
div.preces-block {
    margin: 0.5em 0 0.8em;
}
p.preces-versicle {
    margin: 0;
}
p.preces-response,
p.preces-response-inline,
span.response {
    margin: 0;
    font-weight: bold;
}
span.response {
    display: inline;
}
p.preces-section-end {
    margin-bottom: 1.4em;
}
p.preces-letuspray {
    margin-top: 1.4em;
}

/* ── Psalm structure ── */
div.psalm-parent {
    margin-top: 0.6em;
    margin-bottom: 1.2em;
}
p.psalm,
div.text {
    margin: 0;
    padding: 0;
}
div.verse {
    display: block;
    margin: 0;
}
div.halfverse {
    display: block;
    padding-left: 2em;
    margin: 0;
}
br.sc-ldf-psalm {
    display: none;
}

/* ── Antiphon ── */
div.antiphon {
    font-style: italic;
    margin-bottom: 1em;
}
div.repeat-antiphon {
    font-style: italic;
    margin-top: 1em;
    margin-bottom: 1em;
}

/* ── Gloria Patri / refrain ── */
div.gloria,
p.gloria,
div.sc-ldf-refrain {
    margin-top: 1em;
    margin-bottom: 1.2em;
    font-style: italic;
}
p.gloria-text {
    margin-top: 1em;
    margin-bottom: 1.2em;
}

/* ── Bible reading ── */
div.bible-reading {
    margin: 0.4em 0 1em;
}
div.bible-reading p {
    margin: 0.4em 0;
}
p.reading-response {
    margin-top: 1em;
}
sup {
    display: none;
}

/* ── Separators between liturgical sections ── */
hr.office-break {
    border: none;
    margin: 1.2em 0;
}
hr.collect-break {
    border: none;
    margin: 0.8em 0;
}

/* ── Title page and Seasons & Sundays page ── */
div.title-page {
    text-align: center;
    margin-top: 3em;
}
p.title-day {
    font-size: 1.15em;
    font-style: italic;
}
p.title-meta {
    font-size: 0.9em;
    color: #444;
}
h1.page-title {
    text-align: center;
    margin: 0.6em 0;
}
ul.seasons-list {
    list-style: none;
    padding-left: 0.5em;
}
ul.seasons-list li {
    margin: 0.3em 0;
}

/* ── Errors ── */
p.error { color: #800; }
"""


# Compact edition (--compact): for small e-ink readers such as the Xteink X4,
# whose firmware has little memory and only basic CSS support.  Nothing here
# depends on indents, borders, small-caps, letter-spacing or absolute sizes;
# margins, fonts and line spacing are left to the device.
COMPACT_CSS = """\
@charset "UTF-8";

h1, h2, h3, h4, h5, div.title-page, h1.page-title { text-align: center; }
p.title-meta { text-align: center; font-size: 0.85em; }

h3.office-heading { font-size: 1.1em; margin: 0.5em 0 0.3em; }
h4 { font-size: 1em;    font-weight: bold; margin: 1em 0 0.3em; }
h5 { font-size: 0.95em; font-weight: bold; font-style: italic; margin: 0.9em 0 0.3em; }

p { margin: 0.35em 0; text-indent: 0; text-align: left; }
p.psalm-verse { margin: 0.4em 0; }
p.citation-ref, span.inline-citation { font-style: italic; }
p.preces-response, p.preces-response-inline, span.response { font-weight: bold; }
p.preces-versicle, p.preces-response, p.preces-response-inline { margin: 0; }

div.antiphon, div.repeat-antiphon, div.gloria, p.gloria, p.gloria-text,
div.sc-ldf-refrain { font-style: italic; }

hr.office-break, hr.collect-break { border: none; margin: 0.6em 0; }
br.sc-ldf-psalm, sup { display: none; }
ul.seasons-list { list-style: none; }
p.error { color: #800; }
"""


# ---------------------------------------------------------------------------
# Data model: one chapter file per office, grouped into days
# ---------------------------------------------------------------------------

@dataclass
class OfficeChapter:
    slug:     str
    name:     str
    chapter:  "epub.EpubHtml"


@dataclass
class DayEntry:
    date:    date
    info:    LitDay
    offices: List[OfficeChapter]


def _office_filename(d: date, slug: str) -> str:
    return f"day_{d.strftime('%Y_%m_%d')}_{slug}.xhtml"


def _make_office_xhtml(
    d: date, info: LitDay, name: str, content: str, first_of_day: bool,
    compact: bool = False,
) -> str:
    """
    Build the XHTML for one office on one day.

    The first office of each day opens with the day heading and orientation
    line (liturgical day, season, customary colour); later offices carry a
    smaller date line so each chapter is self-explanatory.
    """
    title = day_ordinal(d)
    if not content:
        content = '<p class="error"><em>Content unavailable</em></p>\n'

    if compact:
        # The date is part of the heading, so it can't be read as part of the
        # prayer.  No liturgical-day or colour lines.
        head = (
            f'<h3 class="office-heading" id="top">{name}<br/>'
            f"{d.strftime('%A, %B')} {d.day}</h3>\n"
        )
    elif first_of_day:
        head = (
            f'<h1 class="day-header" id="top">{title}</h1>\n'
            f'<p class="day-subtitle">{html.escape(info.name)}</p>\n'
            f'<p class="day-meta">{_SEASON_DISPLAY[info.season]} · '
            f'Customary colour: {info.color}</p>\n'
            f'<h2 class="office-heading">{name}</h2>\n'
        )
    else:
        head = (
            f'<h2 class="office-heading" id="top">{name}</h2>\n'
            f'<p class="office-date">{title} · {html.escape(info.name)}</p>\n'
        )

    xhtml = (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<!DOCTYPE html>\n'
        '<html xmlns="http://www.w3.org/1999/xhtml" xml:lang="en" lang="en">\n'
        "<head>\n"
        f'  <title>{name}: {title}</title>\n'
        '  <link rel="stylesheet" type="text/css" href="../style/main.css"/>\n'
        "</head>\n"
        "<body>\n"
        f"{head}{content}"
        "</body>\n"
        "</html>\n"
    )
    return xhtml


def build_day_entry(
    d: date,
    offices: List[Tuple[str, str]],
    office_content: Dict[str, str],
    css_item: "epub.EpubItem",
    compact: bool = False,
) -> DayEntry:
    """Turn the processed HTML of one day's offices into EPUB chapters."""
    info   = liturgical_day(d)
    chapters: List[OfficeChapter] = []
    for i, (slug, name) in enumerate(offices):
        xhtml = _make_office_xhtml(
            d, info, name, office_content.get(slug, ""), first_of_day=(i == 0),
            compact=compact,
        )
        # A fixed ID per page: chapters are shared between books, and IDs
        # numbered by EbookLib would repeat within the liturgical-year book.
        ch = epub.EpubHtml(
            uid=_office_filename(d, slug).removesuffix(".xhtml"),
            title=f"{name}, {day_ordinal(d)}",
            file_name=_office_filename(d, slug),
            lang="en",
        )
        ch.content = xhtml.encode("utf-8")
        ch.add_item(css_item)
        chapters.append(OfficeChapter(slug, name, ch))
    return DayEntry(d, info, chapters)


# ---------------------------------------------------------------------------
# Covers
# ---------------------------------------------------------------------------

@functools.lru_cache(maxsize=None)
def _read_cover(season: Optional[str]) -> Optional[Tuple[bytes, str, str]]:
    """Return (bytes, mime type, filename) for the best matching cover."""
    names: List[str] = []
    if season:
        slug = season.lower().replace(" ", "-")
        names += [f"cover_{slug}.{ext}" for ext in ("jpg", "jpeg", "png")]
    names += ["cover.jpg", "cover.jpeg", "cover.png"]
    for n in names:
        p = _SCRIPT_DIR / n
        if p.exists():
            mime = "image/png" if p.suffix.lower() == ".png" else "image/jpeg"
            return p.read_bytes(), mime, n
    return None


# Xteink X4 (v1): 4.3" e-ink, 800 x 480 grayscale, held in portrait.
COMPACT_COVER_SIZE = (480, 800)


def _compact_cover(
    cover: Optional[Tuple[bytes, str, str]],
) -> Optional[Tuple[bytes, str, str]]:
    """
    Shrink a cover to the compact reader's screen: grayscale, at most
    480x800, baseline (non-progressive) JPEG.  Needs Pillow; without it the
    cover is used as it is.
    """
    if cover is None:
        return None
    try:
        from PIL import Image
    except ImportError:
        print("  (Pillow not installed — compact cover left at full size; "
              "pip install Pillow to shrink it)")
        return cover
    from io import BytesIO
    img = Image.open(BytesIO(cover[0])).convert("L")
    img.thumbnail(COMPACT_COVER_SIZE)
    buf = BytesIO()
    img.save(buf, format="JPEG", quality=85, progressive=False, optimize=False)
    return buf.getvalue(), "image/jpeg", cover[2]


def _cover_for(
    entries: List[DayEntry], compact: bool = False,
) -> Optional[Tuple[bytes, str, str]]:
    """
    The cover for a book.  The compact edition prefers a dedicated
    cover_compact.{jpg,jpeg,png}, drawn for a small grayscale screen.
    Otherwise: a seasonal cover when every day is in one season, else the
    generic one.
    """
    if compact:
        for ext in ("jpg", "jpeg", "png"):
            p = _SCRIPT_DIR / f"cover_compact.{ext}"
            if p.exists():
                mime = "image/png" if ext == "png" else "image/jpeg"
                return p.read_bytes(), mime, p.name
    seasons = {e.info.season for e in entries}
    return _read_cover(next(iter(seasons)) if len(seasons) == 1 else None)


# ---------------------------------------------------------------------------
# Front matter and table of contents
# ---------------------------------------------------------------------------

def _xhtml_page(title: str, body: str) -> str:
    return (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<!DOCTYPE html>\n'
        '<html xmlns="http://www.w3.org/1999/xhtml" xml:lang="en" lang="en">\n'
        "<head>\n"
        f'  <title>{html.escape(title)}</title>\n'
        '  <link rel="stylesheet" type="text/css" href="../style/main.css"/>\n'
        "</head>\n"
        f"<body>\n{body}</body>\n"
        "</html>\n"
    )


def _make_title_xhtml(
    title_label: str,
    offices: List[Tuple[str, str]],
    entries: List[DayEntry],
    compact: bool = False,
) -> str:
    """Title page: scope, date range (or the day itself) and offices included."""
    lines = ""
    if len(entries) == 1:
        e = entries[0]
        lines = (
            f'<p class="title-day">{html.escape(e.info.name)}</p>\n'
            f'<p class="title-meta">{_SEASON_DISPLAY[e.info.season]} · '
            f'Customary colour: {e.info.color}</p>\n'
        )
    elif entries:
        lines = (
            f'<p class="title-meta">{day_ordinal(entries[0].date)} – '
            f'{day_ordinal(entries[-1].date)}</p>\n'
        )
    body = (
        '<div class="title-page">\n'
        '<h1>The Book of Common Prayer<br/>Daily Office</h1>\n'
        f'<h2>{html.escape(title_label)}</h2>\n'
        f'{lines}'
        "<p><em>The Episcopal Church</em></p>\n"
        "<p><em>Rite II · NRSV · 1979 BCP Psalter</em></p>\n"
        "<hr/>\n"
        f"<p><em>{' · '.join(n for _, n in offices)}</em></p>\n"
        + ("<p><em>Compact edition for small e-ink readers</em></p>\n" if compact else "")
        + "</div>\n"
    )
    return _xhtml_page(f"Daily Office: {title_label}", body)


def _group_runs(items: list, key) -> List[Tuple[object, list]]:
    """Group consecutive items that share key(item)."""
    runs: List[Tuple[object, list]] = []
    for it in items:
        k = key(it)
        if runs and runs[-1][0] == k:
            runs[-1][1].append(it)
        else:
            runs.append((k, [it]))
    return runs


def _first_href(e: DayEntry) -> str:
    return f"{e.offices[0].chapter.file_name}#top"


def _day_label(e: DayEntry) -> str:
    """e.g. 'Dec 20 · The Fourth Sunday of Advent' or 'Dec 21 · Monday'."""
    d    = e.date
    tail = e.info.name if e.info.special else d.strftime("%A")
    return f"{d.strftime('%b')} {d.day} · {tail}"


def _range_label(group: List[DayEntry]) -> str:
    a, b = group[0].date, group[-1].date
    if a == b:
        return f"{a.strftime('%b')} {a.day}"
    if a.month == b.month:
        return f"{a.strftime('%b')} {a.day}–{b.day}"
    return f"{a.strftime('%b')} {a.day}–{b.strftime('%b')} {b.day}"


def _link(href: str, title: str) -> "epub.Link":
    return epub.Link(href, title, uid=re.sub(r"[^A-Za-z0-9_-]", "-", href))


def _office_nodes(e: DayEntry) -> list:
    return [_link(f"{oc.chapter.file_name}#top", oc.name) for oc in e.offices]


def _day_node(e: DayEntry):
    """A day: its offices nested under it (a plain link if only one office)."""
    kids = _office_nodes(e)
    if len(kids) == 1:
        return _link(_first_href(e), f"{_day_label(e)} · {e.offices[0].name}")
    return (epub.Section(_day_label(e), _first_href(e)), tuple(kids))


def _build_toc(
    entries: List[DayEntry], toc_mode: str, extra_front: list, compact: bool = False,
) -> list:
    """
    Nested table of contents.

      one day         Office
      calendar mode   Month → Day → Office
      liturgical mode Season → Week → Day → Office   (Week → Day → Office
                      when the book covers a single season)
      compact         one flat list, "Sun Dec 20 · Morning Prayer" — no
                      nesting, for readers navigated with buttons only
    """
    if len(entries) == 1:
        return extra_front + _office_nodes(entries[0])

    if compact:
        flat = list(extra_front)
        for e in entries:
            stamp = f"{e.date.strftime('%a %b')} {e.date.day}"
            for oc in e.offices:
                flat.append(_link(f"{oc.chapter.file_name}#top", f"{stamp} · {oc.name}"))
        return flat

    toc: list = list(extra_front)

    if toc_mode == "liturgical":
        def week_nodes(group: List[DayEntry]) -> list:
            nodes = []
            for (_, week), days in _group_runs(group, lambda e: (e.info.season, e.info.week)):
                title = f"{week} · {_range_label(days)}"
                nodes.append((epub.Section(title, _first_href(days[0])),
                              tuple(_day_node(e) for e in days)))
            return nodes

        season_runs = _group_runs(entries, lambda e: e.info.season)
        if len(season_runs) == 1:
            toc += week_nodes(entries)
        else:
            for season, group in season_runs:
                toc.append((
                    epub.Section(_SEASON_DISPLAY[season], _first_href(group[0])),
                    tuple(week_nodes(group)),
                ))
        return toc

    for (year, month), group in _group_runs(entries, lambda e: (e.date.year, e.date.month)):
        title = f"{date(year, month, 1).strftime('%B')} {year}"
        toc.append((epub.Section(title, _first_href(group[0])),
                    tuple(_day_node(e) for e in group)))
    return toc


def _make_seasons_xhtml(entries: List[DayEntry]) -> str:
    """'Seasons & Sundays' page: a link to the start of every week."""
    parts = ['<h1 class="page-title">Seasons &amp; Sundays</h1>\n']
    for season, group in _group_runs(entries, lambda e: e.info.season):
        parts.append(f"<h2>{html.escape(_SEASON_DISPLAY[season])}</h2>\n"
                     '<ul class="seasons-list">\n')
        for week, days in _group_runs(group, lambda e: e.info.week):
            first = days[0]
            parts.append(
                f'<li><a href="{_first_href(first)}">{html.escape(week)}</a> '
                f'· {_range_label(days)}</li>\n'
            )
        parts.append("</ul>\n")
    return _xhtml_page("Seasons & Sundays", "".join(parts))


# Books longer than this get the "Seasons & Sundays" page.
_SEASONS_PAGE_MIN_DAYS = 28


def build_epub(
    title_label: str,
    identifier_suffix: str,
    entries: List[DayEntry],
    css_item: "epub.EpubItem",
    cover: Optional[Tuple[bytes, str, str]] = None,
    offices: Optional[List[Tuple[str, str]]] = None,
    toc_mode: str = "calendar",
    compact: bool = False,
) -> "epub.EpubBook":
    """
    Assemble the final EPUB book object.

    title_label       – human-readable scope, e.g. '2027', 'March 2027'
    identifier_suffix – used in the book's unique ID, e.g. '2027-03'
    entries           – the days to include, in order
    cover             – (bytes, mime type, filename) or None to omit
    offices           – offices included (default: all four)
    toc_mode          – 'calendar' (Month → Day → Office) or 'liturgical'
                        (Season → Week → Day → Office)
    compact           – compact edition (title page note, small grayscale cover)
    """
    offices   = offices or list(OFFICES)
    full_title = f"Daily Office: {title_label}"
    office_names = [n for _, n in offices]

    book = epub.EpubBook()
    # Fold a hash of the content into the ID: e-readers cache layout and
    # reading position by book identity, so a regenerated book with changed
    # content must not look like the old one.  Identical rebuilds stay stable.
    digest = hashlib.sha1()
    for entry in entries:
        for oc in entry.offices:
            digest.update(oc.chapter.content)
    digest.update(getattr(css_item, "content", b"") or b"")
    book.set_identifier(f"bcp-daily-office-{identifier_suffix}-{digest.hexdigest()[:8]}")
    book.set_title(full_title)
    book.set_language("en")
    book.add_author("The Episcopal Church")
    book.add_metadata(
        "DC", "description",
        (
            f"Pre-formatted Daily Offices ({', '.join(office_names)}) from the "
            f"1979 Book of Common Prayer for {title_label}.  "
            "Rite II, NRSV, 1979 BCP Psalter."
            + ("  Compact edition for small e-ink readers." if compact else "")
        ),
    )
    book.add_metadata("DC", "subject", "Religion; Prayer; Anglican; Episcopal")
    book.add_item(css_item)
    if compact:
        cover = _compact_cover(cover)

    # ── Cover image and cover page ───────────────────────────────────────
    cover_page_item: Optional[epub.EpubHtml] = None
    if cover:
        cover_bytes, cover_media_type, _ = cover
        ext = "png" if cover_media_type == "image/png" else "jpg"
        cover_img_filename = f"images/cover.{ext}"

        cover_img = epub.EpubCover(uid="cover-image", file_name=cover_img_filename)
        cover_img.media_type = cover_media_type
        cover_img.content = cover_bytes
        book.add_item(cover_img)

        # <meta name="cover"> for EPUB 2 / older readers
        book.add_metadata(None, "meta", "", {"name": "cover", "content": "cover-image"})

        cover_page_item = epub.EpubCoverHtml(
            title="Cover", file_name="cover.xhtml", image_name=cover_img_filename,
        )
        book.add_item(cover_page_item)

    # ── Title page ───────────────────────────────────────────────────────
    title_page = epub.EpubHtml(title=full_title, file_name="title.xhtml", lang="en")
    title_page.content = _make_title_xhtml(
        title_label, offices, entries, compact).encode("utf-8")
    title_page.add_item(css_item)
    book.add_item(title_page)

    # ── Optional Seasons & Sundays page (long books only) ────────────────
    seasons_page: Optional[epub.EpubHtml] = None
    extra_front: list = []
    if len(entries) > _SEASONS_PAGE_MIN_DAYS:
        seasons_page = epub.EpubHtml(
            title="Seasons & Sundays", file_name="seasons.xhtml", lang="en",
        )
        seasons_page.content = _make_seasons_xhtml(entries).encode("utf-8")
        seasons_page.add_item(css_item)
        book.add_item(seasons_page)
        extra_front.append(_link("seasons.xhtml", "Seasons & Sundays"))

    # ── Chapters: one file per office ────────────────────────────────────
    chapters: List["epub.EpubHtml"] = []
    for e in entries:
        for oc in e.offices:
            book.add_item(oc.chapter)
            chapters.append(oc.chapter)

    book.toc = _build_toc(entries, toc_mode, extra_front, compact)
    book.add_item(epub.EpubNcx())
    book.add_item(epub.EpubNav())

    spine_front = [cover_page_item] if cover_page_item else []
    book.spine = (
        spine_front + ["nav", title_page]
        + ([seasons_page] if seasons_page else [])
        + chapters
    )
    return book


# ===========================================================================
# Main
# ===========================================================================

async def _collect_entries(
    days: List[date],
    offices: List[Tuple[str, str]],
    css_item: "epub.EpubItem",
    debug: bool,
    compact: bool = False,
) -> List[DayEntry]:
    """
    Fetch (or load from cache) and process every office on every day, in a
    single browser session, and return one DayEntry per day.
    """
    entries: List[DayEntry] = []

    async with async_playwright() as pw:
        browser = await pw.chromium.launch(headless=True)
        context = await browser.new_context(
            viewport={"width": 1280, "height": 900},
            user_agent=(
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/124.0.0.0 Safari/537.36"
            ),
            locale="en-US",
        )

        print("Configuring browser preferences…")
        await configure_localstorage(context)
        print("Done.\n")

        for i, d in enumerate(days):
            already_cached = all(is_cached(d, slug) for slug, _ in offices)
            print(f"[{i + 1:3d}/{len(days)}] {day_ordinal(d)}  ", end="", flush=True)

            results = await asyncio.gather(
                *[fetch_office_html(context, d, slug, name) for slug, name in offices],
                return_exceptions=True,
            )

            office_content: Dict[str, str] = {}
            for (slug, name), result in zip(offices, results):
                if isinstance(result, Exception):
                    print(f"\n  Error {name}: {result}")
                    office_content[slug] = ""
                elif isinstance(result, str) and result:
                    office_content[slug] = process_office_html(
                        result, d, name, debug=debug, compact=compact
                    )
                else:
                    office_content[slug] = ""

            entries.append(build_day_entry(d, offices, office_content, css_item, compact))
            print("✓")

            # Polite delay only when actually fetching (not from cache)
            if not already_cached:
                await asyncio.sleep(POLITE_DELAY)

        await browser.close()

    return entries


def _make_css_item(compact: bool = False) -> "epub.EpubItem":
    return epub.EpubItem(
        uid="style-main",
        file_name="style/main.css",
        media_type="text/css",
        content=(COMPACT_CSS if compact else EPUB_CSS).encode("utf-8"),
    )


def _report_cache(days: List[date], offices: List[Tuple[str, str]]) -> None:
    """Print how much is already downloaded, and what is left to fetch."""
    total  = len(days) * len(offices)
    cached = sum(1 for d in days for slug, _ in offices if is_cached(d, slug))
    to_fetch = total - cached
    print(f"Cached:   {cached}/{total} pages")
    if cached and to_fetch:
        print(f"Resuming: {cached} pages were already downloaded by an earlier run")
    if to_fetch > 0:
        print(
            f"Fetching: {to_fetch} pages  "
            f"(~{to_fetch * 2 // 60} min estimated, may vary)"
        )
    print()


def _cleanup_cache(days: List[date], offices: List[Tuple[str, str]]) -> None:
    """Delete cached pages for the generated days (and the cache dir if empty)."""
    removed = 0
    for d in days:
        for slug, _ in offices:
            cp = cache_path(d, slug)
            if cp.exists():
                cp.unlink()
                removed += 1
    if removed:
        print(f"Cache: removed {removed} file(s) from {CACHE_DIR}")
        try:
            CACHE_DIR.rmdir()
        except OSError:
            pass  # not empty (files from other runs remain)


def _finish_cache(
    days: List[date], offices: List[Tuple[str, str]], keep_cache: bool
) -> List[str]:
    """
    Delete the cache after a complete run.  If any page is missing, keep it and
    list the gaps.  Returns the missing pages.
    """
    missing = [
        f"{d.isoformat()} {name}"
        for d in days for slug, name in offices
        if not is_cached(d, slug)
    ]
    if missing:
        print(f"\nWARNING: {len(missing)} page(s) could not be downloaded. "
              "Those offices are blank in the books.")
        for item in missing[:20]:
            print(f"  {item}")
        if len(missing) > 20:
            print(f"  …and {len(missing) - 20} more")
        print(f"Cache: kept in {CACHE_DIR}. Run the same command again to fetch "
              "the missing pages and rebuild.")
    elif keep_cache:
        print(f"\nCache: kept in {CACHE_DIR} (--keep-cache)")
    else:
        print()
        _cleanup_cache(days, offices)
    return missing


def _validate_epub(path: Path) -> None:
    """Run epubcheck on *path* if it is installed."""
    exe = shutil.which("epubcheck")
    if not exe:
        print("  (epubcheck not found — skipping validation; "
              "install with 'brew install epubcheck')")
        return
    result = subprocess.run([exe, str(path)], capture_output=True, text=True)
    tail   = (result.stdout + result.stderr).strip().splitlines()[-3:]
    status = "valid" if result.returncode == 0 else "PROBLEMS FOUND"
    print(f"  epubcheck: {status}")
    for line in tail:
        print(f"    {line}")


async def run(
    days: List[date],
    title_label: str,
    identifier_suffix: str,
    output_file: str,
    debug: bool,
    offices: Optional[List[Tuple[str, str]]] = None,
    keep_cache: bool = False,
    validate: bool = False,
    toc_mode: str = "calendar",
    compact: bool = False,
) -> None:
    """
    Core generator.

    days              – ordered list of calendar dates to include
    title_label       – human-readable scope label for title page / metadata
    identifier_suffix – slug used in EPUB identifier
    output_file       – path of the .epub file to write
    debug             – if True, dump raw HTML for pages with missing selectors
    offices           – offices to include (default: all four)
    keep_cache        – keep downloaded pages instead of deleting them on success
    validate          – run epubcheck on the result (if installed)
    toc_mode          – 'calendar' or 'liturgical' (see build_epub)
    compact           – build the compact edition for small e-ink readers
    """
    offices     = offices or list(OFFICES)
    total_pages = len(days) * len(offices)
    cover_found = _read_cover(None)

    print(f"\nBCP Daily Office eBook Generator")
    print(f"══════════════════════════════════════════")
    print(f"Scope:    {title_label}")
    print(f"Days:     {len(days)}")
    print(f"Offices:  {len(offices)} per day  ({', '.join(n for _, n in offices)})")
    if compact:
        print("Edition:  compact (Xteink X4 and similar small e-ink readers)")
    print(f"Pages:    {total_pages} total")
    print(f"Cover:    {cover_found[2] if cover_found else '(none — place cover.jpg next to script)'}")
    print(f"Cache:    {CACHE_DIR.resolve()}")
    print(f"Output:   {output_file}")
    print()

    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    _report_cache(days, offices)

    css_item = _make_css_item(compact)
    entries  = await _collect_entries(days, offices, css_item, debug, compact)

    cover = _cover_for(entries, compact)
    if cover:
        print(f"\nCover:    {cover[2]}")

    n_files = sum(len(e.offices) for e in entries)
    print(f"\nAssembling EPUB ({len(entries)} days, {n_files} chapters)…")
    book = build_epub(
        title_label, identifier_suffix, entries, css_item, cover, offices, toc_mode,
        compact,
    )
    epub.write_epub(output_file, book)
    size_mb = os.path.getsize(output_file) / 1_048_576
    print(f"Saved: {output_file}  ({size_mb:.1f} MB)")
    if validate:
        _validate_epub(Path(output_file))

    missing = _finish_cache(days, offices, keep_cache)

    print("\nFinished with missing pages (see above)." if missing else "\nDone!")


# ---------------------------------------------------------------------------
# Date-range helpers used by main()
# ---------------------------------------------------------------------------

_MONTH_NAMES = {
    "january": 1,  "jan": 1,
    "february": 2, "feb": 2,
    "march": 3,    "mar": 3,
    "april": 4,    "apr": 4,
    "may": 5,
    "june": 6,     "jun": 6,
    "july": 7,     "jul": 7,
    "august": 8,   "aug": 8,
    "september": 9,"sep": 9,  "sept": 9,
    "october": 10, "oct": 10,
    "november": 11,"nov": 11,
    "december": 12,"dec": 12,
}


def _parse_month(value: str) -> int:
    """Accept a month number (1-12) or full/abbreviated month name."""
    v = value.strip().lower()
    if v.isdigit():
        m = int(v)
        if 1 <= m <= 12:
            return m
        raise argparse.ArgumentTypeError(f"Month number must be 1-12, got {value!r}")
    if v in _MONTH_NAMES:
        return _MONTH_NAMES[v]
    raise argparse.ArgumentTypeError(
        f"Unrecognised month {value!r}. "
        "Use a number (1-12) or a name such as 'March' or 'Mar'."
    )


def _parse_date(value: str) -> date:
    """Accept ISO format YYYY-MM-DD."""
    try:
        return date.fromisoformat(value)
    except ValueError:
        raise argparse.ArgumentTypeError(
            f"Invalid date {value!r}. Use ISO format YYYY-MM-DD."
        )


def _days_for_year(year: int) -> List[date]:
    days, cur = [], date(year, 1, 1)
    while cur.year == year:
        days.append(cur)
        cur += timedelta(days=1)
    return days


def _days_for_liturgical_year(year: int) -> List[date]:
    """Days of liturgical year *year*: Advent Sunday of year-1 through the
    day before Advent Sunday of *year* (the year is named for the calendar
    year in which it ends, e.g. 2027 = Nov 29, 2026 - Nov 27, 2027)."""
    cur, end = _advent_sunday(year - 1), _advent_sunday(year)
    days = []
    while cur < end:
        days.append(cur)
        cur += timedelta(days=1)
    return days


def _days_for_month(year: int, month: int) -> List[date]:
    days, cur = [], date(year, month, 1)
    while cur.month == month:
        days.append(cur)
        cur += timedelta(days=1)
    return days


# ---------------------------------------------------------------------------
# Liturgical-season helpers
# ---------------------------------------------------------------------------

def _easter(year: int) -> date:
    """Return Easter Sunday for the given year (Anonymous Gregorian algorithm)."""
    a = year % 19
    b, c = divmod(year, 100)
    d, e = divmod(b, 4)
    f = (b + 8) // 25
    g = (b - f + 1) // 3
    h = (19 * a + b - d - g + 15) % 30
    i, k = divmod(c, 4)
    l = (32 + 2 * e + 2 * i - h - k) % 7
    m = (a + 11 * h + 22 * l) // 451
    month = (h + l - 7 * m + 114) // 31
    day   = (h + l - 7 * m + 114) % 31 + 1
    return date(year, month, day)


def _advent_sunday(year: int) -> date:
    """Return Advent Sunday for the given year.

    Advent Sunday is always the Sunday that falls between November 27 and
    December 3 — i.e., the first Sunday on or after November 27.
    """
    d = date(year, 11, 27)
    # weekday(): Mon=0 … Sun=6; advance to next Sunday if not already Sunday
    d += timedelta(days=(6 - d.weekday()) % 7)
    return d


# Canonical season names keyed by their accepted lower-case aliases.
_SEASON_NAMES: Dict[str, str] = {
    "advent":        "Advent",
    "christmas":     "Christmas",
    "xmas":          "Christmas",
    "epiphany":      "Epiphany",
    "lent":          "Lent",
    "holy-week":     "Holy Week",
    "holyweek":      "Holy Week",
    "easter":        "Easter",
    "eastertide":    "Easter",
    "pentecost":     "Pentecost",
    "ordinary-time": "Pentecost",
    "ordinarytime":  "Pentecost",
}


def _parse_season(value: str) -> str:
    """Accept a liturgical season name (case-insensitive) and return its canonical form."""
    v = value.strip().lower().replace(" ", "-")
    if v in _SEASON_NAMES:
        return _SEASON_NAMES[v]
    valid = ", ".join(sorted(set(_SEASON_NAMES.values())))
    raise argparse.ArgumentTypeError(
        f"Unrecognised season {value!r}. Valid seasons: {valid}"
    )


def _days_for_season(year: int, season: str) -> List[date]:
    """Return a list of every date in the given liturgical season.

    'year' is the calendar year in which the season starts (or primarily falls).

    Season boundaries (BCP 1979 / Episcopal Church):
      Advent    : Advent Sunday (Nov 27–Dec 3) … Christmas Eve (Dec 24)
      Christmas : Dec 25 … Jan 5 of the following year  (12 days)
      Epiphany  : Jan 6 … day before Ash Wednesday
      Lent      : Ash Wednesday (Easter − 46) … Holy Saturday (Easter − 1)
      Holy Week : Palm Sunday (Easter − 7)   … Holy Saturday (Easter − 1)
      Easter    : Easter Sunday … day before Pentecost (Easter + 48)
      Pentecost : Pentecost Sunday (Easter + 49) … day before Advent Sunday
    """
    easter        = _easter(year)
    ash_wednesday = easter - timedelta(days=46)

    if season == "Advent":
        start = _advent_sunday(year)
        end   = date(year, 12, 24)
    elif season == "Christmas":
        start = date(year, 12, 25)
        end   = date(year + 1, 1, 5)
    elif season == "Epiphany":
        start = date(year, 1, 6)
        end   = ash_wednesday - timedelta(days=1)
    elif season == "Lent":
        start = ash_wednesday
        end   = easter - timedelta(days=1)        # Holy Saturday
    elif season == "Holy Week":
        start = easter - timedelta(days=7)        # Palm Sunday
        end   = easter - timedelta(days=1)        # Holy Saturday
    elif season == "Easter":
        start = easter
        end   = easter + timedelta(days=48)       # day before Pentecost
    elif season == "Pentecost":
        start = easter + timedelta(days=49)       # Pentecost Sunday
        end   = _advent_sunday(year) - timedelta(days=1)
    else:
        raise ValueError(f"Unknown season: {season!r}")

    days, cur = [], start
    while cur <= end:
        days.append(cur)
        cur += timedelta(days=1)
    return days


# ---------------------------------------------------------------------------
# Liturgical calendar: day names, weeks, seasons and customary colours
#
# Used for the orientation line at the top of each day, the grouped table of
# contents and seasonal covers.  Covers the Sundays, the principal feasts and
# the special weekdays of Lent, Holy Week and Easter Week.  Lesser feasts and
# saints' days are not named here (the Collect of the Day, fetched from
# venite.app, still carries them).
# ---------------------------------------------------------------------------

_ORD_WORDS = {1: "First", 2: "Second", 3: "Third", 4: "Fourth",
              5: "Fifth", 6: "Sixth", 7: "Seventh"}

# Display names for the canonical seasons (the key stays the short name).
_SEASON_DISPLAY: Dict[str, str] = {
    "Advent": "Advent", "Christmas": "Christmas", "Epiphany": "Epiphany",
    "Lent": "Lent", "Holy Week": "Holy Week", "Easter": "Easter",
    "Pentecost": "Season after Pentecost",
}

# Week label for days that precede the first Sunday of their season.
_PRE_SUNDAY_WEEK: Dict[str, str] = {
    "Christmas": "Christmas Week",
    "Epiphany":  "The Epiphany",
    "Lent":      "Ash Wednesday Week",
}


@dataclass(frozen=True)
class LitDay:
    """What the Church calls a given day."""
    name:    str    # e.g. 'The Fourth Sunday of Advent' or 'Monday, Week of Advent 4'
    season:  str    # canonical season key (see _CANONICAL_SEASONS)
    week:    str    # e.g. 'Advent 4', 'Proper 12'
    color:   str    # customary liturgical colour
    special: bool   # True for Sundays, feasts and named days (not plain weekdays)


def _season_of(d: date) -> str:
    """Canonical season key for *d* (seasons here do not overlap)."""
    y      = d.year
    easter = _easter(y)
    if d >= _advent_sunday(y):
        return "Advent" if d <= date(y, 12, 24) else "Christmas"
    if d <= date(y, 1, 5):
        return "Christmas"
    if d < easter - timedelta(days=46):
        return "Epiphany"
    if d < easter - timedelta(days=7):
        return "Lent"
    if d < easter:
        return "Holy Week"
    if d < easter + timedelta(days=49):
        return "Easter"
    return "Pentecost"


def _sunday_info(d: date, season: str) -> Tuple[str, str]:
    """(full name, short week label) for Sunday *d* in *season*."""
    y      = d.year
    easter = _easter(y)

    if season == "Advent":
        n = (d - _advent_sunday(y)).days // 7 + 1
        return f"The {_ORD_WORDS[n]} Sunday of Advent", f"Advent {n}"

    if season == "Christmas":
        xmas = date(y if d.month == 12 else y - 1, 12, 25)
        n = ((d - xmas).days - 1) // 7 + 1
        return f"The {_ORD_WORDS[n]} Sunday after Christmas Day", f"Christmas {n}"

    if season == "Epiphany":
        if d == easter - timedelta(days=49):
            return "The Last Sunday after the Epiphany", "Last Epiphany"
        n = ((d - date(y, 1, 6)).days - 1) // 7 + 1
        if n == 1:
            return ("The First Sunday after the Epiphany: The Baptism of Our Lord",
                    "Epiphany 1")
        return f"The {_ORD_WORDS[n]} Sunday after the Epiphany", f"Epiphany {n}"

    if season == "Lent":
        n = (d - (easter - timedelta(days=42))).days // 7 + 1
        return f"The {_ORD_WORDS[n]} Sunday in Lent", f"Lent {n}"

    if season == "Holy Week":
        return "Palm Sunday: The Sunday of the Passion", "Holy Week"

    if season == "Easter":
        n = (d - easter).days // 7 + 1
        if n == 1:
            return "Easter Day: The Sunday of the Resurrection", "Easter Week"
        return f"The {_ORD_WORDS[n]} Sunday of Easter", f"Easter {n}"

    # Pentecost season
    if d == easter + timedelta(days=49):
        return "The Day of Pentecost", "Pentecost"
    if d == easter + timedelta(days=56):
        return "Trinity Sunday", "Trinity"
    n = (d - date(y, 5, 8)).days // 7 + 1          # Proper 1 = May 8-14, ...
    if n == 29:
        return "Proper 29: The Last Sunday after Pentecost (Christ the King)", "Proper 29"
    return f"Proper {n}", f"Proper {n}"


def _principal_feast(d: date, easter: date) -> Optional[Tuple[str, str]]:
    """(name, colour) when *d* is a principal feast that outranks the day."""
    if (d.month, d.day) == (12, 25):
        return "The Nativity of Our Lord: Christmas Day", "White"
    if (d.month, d.day) == (1, 1):
        return "The Holy Name of Our Lord Jesus Christ", "White"
    if (d.month, d.day) == (1, 6):
        return "The Epiphany of Our Lord", "White"
    if (d.month, d.day) == (11, 1):
        return "All Saints' Day", "White"
    if d == easter + timedelta(days=39):
        return "Ascension Day", "White"
    return None


def liturgical_day(d: date) -> LitDay:
    """Describe *d* in terms of the 1979 BCP calendar."""
    y      = d.year
    easter = _easter(y)
    season = _season_of(d)
    wd     = d.strftime("%A")
    is_sun = d.weekday() == 6

    # Week label: the Sunday on or before d, if it belongs to the same season.
    sun = d - timedelta(days=(d.weekday() + 1) % 7)
    if _season_of(sun) == season:
        week = _sunday_info(sun, season)[1]
    else:
        week = _PRE_SUNDAY_WEEK.get(season, _SEASON_DISPLAY[season])

    # Customary colour by season (refined below for special days).
    color = {
        "Advent": "Blue or purple", "Christmas": "White", "Lent": "Purple",
        "Holy Week": "Purple", "Easter": "White", "Pentecost": "Green",
        "Epiphany": "Green",
    }[season]

    name, special = f"{wd}, Week of {week}", False
    feast = _principal_feast(d, easter)

    if feast:
        name, color = feast
        special = True
    elif is_sun:
        name, week_short = _sunday_info(d, season)
        special = True
        if season == "Epiphany" and (week_short in ("Epiphany 1", "Last Epiphany")):
            color = "White"
        elif season == "Holy Week":
            color = "Red"
        elif season == "Pentecost":
            if week_short == "Pentecost":
                color = "Red"
            elif week_short in ("Trinity", "Proper 29"):
                color = "White"
    elif season == "Holy Week":
        special = True
        if d == easter - timedelta(days=3):
            name, color = "Maundy Thursday", "White"
        elif d == easter - timedelta(days=2):
            name, color = "Good Friday", "Red"
        elif d == easter - timedelta(days=1):
            name = "Holy Saturday"
        else:
            name = f"{wd} in Holy Week"
    elif season == "Easter" and d < easter + timedelta(days=7):
        name, special = f"{wd} in Easter Week", True
    elif season == "Lent" and d == easter - timedelta(days=46):
        name, special = "Ash Wednesday", True
    elif season == "Lent" and d < easter - timedelta(days=42):
        name, special = f"{wd} after Ash Wednesday", True

    return LitDay(name=name, season=season, week=week, color=color, special=special)


# ---------------------------------------------------------------------------
# Full-package generator  (--package full)
# ---------------------------------------------------------------------------

_CANONICAL_SEASONS: tuple = (
    "Advent", "Christmas", "Epiphany", "Lent",
    "Holy Week", "Easter", "Pentecost",
)


async def _write_package_edition(
    year: int,
    days: List[date],
    lit_days: List[date],
    offices: List[Tuple[str, str]],
    compact: bool,
    debug: bool,
    validate: bool,
) -> int:
    """Assemble one edition of the package; return the number of EPUBs."""
    suffix    = _offices_suffix(offices) + ("_compact" if compact else "")
    out_dir   = _package_dir(year, offices, compact)
    daily_dir = out_dir / "daily"
    out_dir.mkdir(exist_ok=True)
    daily_dir.mkdir(exist_ok=True)

    css_item    = _make_css_item(compact)
    all_entries = await _collect_entries(days, offices, css_item, debug, compact)
    entries     = [e for e in all_entries if e.date.year == year]

    # ── Assemble all EPUBs from the in-memory chapters ───────────────────
    written = 0

    def _write(
        label: str,
        id_suffix: str,
        subset: List[DayEntry],
        path: Path,
        *,
        toc_mode: str = "calendar",
        verbose: bool = True,
        check: bool = True,
    ) -> None:
        """Build one EPUB from *subset* and write it to *path*."""
        nonlocal written
        if not subset:
            return
        book = build_epub(
            label, id_suffix + suffix.replace("_", "-"), subset, css_item,
            _cover_for(subset, compact), offices, toc_mode, compact,
        )
        epub.write_epub(str(path), book)
        written += 1
        if verbose:
            size_mb = path.stat().st_size / 1_048_576
            print(f"  {path.name}  ({size_mb:.1f} MB)")
        if validate and check:
            _validate_epub(path)

    # Full year
    print(f"\n── Full year ──────────────────────────────────────────────────────")
    _write(str(year), str(year), entries,
           out_dir / f"bcp_daily_office_{year}{suffix}.epub")

    # Monthly
    print(f"\n── Monthly ────────────────────────────────────────────────────────")
    for month in range(1, 13):
        mc = [e for e in entries if e.date.month == month]
        if not mc:
            continue
        mname = date(year, month, 1).strftime("%B")
        _write(f"{mname} {year}", f"{year}-{month:02d}", mc,
               out_dir / f"bcp_daily_office_{year}_{mname}{suffix}.epub")

    # Daily (progress counter replaces per-file output to avoid 365 lines)
    print(f"\n── Daily ({len(entries)} files) ──────────────────────────────────────────────")
    for count, e in enumerate(entries, 1):
        _write(day_ordinal(e.date), e.date.strftime("%Y-%m-%d"), [e],
               daily_dir / f"bcp_daily_office_{e.date.strftime('%Y_%m_%d')}{suffix}.epub",
               verbose=False, check=False)
        print(f"\r  {count}/{len(entries)}", end="", flush=True)
    print()   # newline after running counter

    # Liturgical seasons (season days filtered to those within the target year)
    print(f"\n── Liturgical seasons ─────────────────────────────────────────────")
    for season in _CANONICAL_SEASONS:
        season_day_set = set(_days_for_season(year, season))
        sc = [e for e in entries if e.date in season_day_set]
        if not sc:
            continue
        slug = season.replace(" ", "_")
        _write(f"{season} {year}", f"{year}-{slug}", sc,
               out_dir / f"bcp_daily_office_{year}_{slug}{suffix}.epub",
               toc_mode="liturgical")
        # Warn when the season's full span extends beyond the target year
        if any(d.year != year for d in season_day_set):
            print(
                f"    ^ Note: {season} extends beyond {year}; "
                f"only days within {year} are included."
            )

    # Liturgical year
    print(f"\n── Liturgical year ────────────────────────────────────────────────")
    lit_set = set(lit_days)
    lc = [e for e in all_entries if e.date in lit_set]
    _write(f"Liturgical Year {year}", f"{year}-liturgical", lc,
           out_dir / f"bcp_daily_office_{year}_liturgical_year{suffix}.epub",
           toc_mode="liturgical")

    return written


# --package choices -> the editions built, as "compact?" flags
PACKAGE_EDITIONS: Dict[str, Tuple[bool, ...]] = {
    "full":     (False, True),
    "standard": (False,),
    "compact":  (True,),
}


def _package_dir(year: int, offices: List[Tuple[str, str]], compact: bool) -> Path:
    suffix = _offices_suffix(offices) + ("_compact" if compact else "")
    return Path(f"bcp_daily_office_{year}{suffix}")


async def run_package(
    year: int,
    debug: bool,
    offices: Optional[List[Tuple[str, str]]] = None,
    keep_cache: bool = False,
    validate: bool = False,
    package: str = "full",
) -> None:
    """
    Fetch all days for *year* once, then assemble the EPUB package:
      •  1 full-year EPUB
      • 12 monthly EPUBs
      •  1 EPUB per day (365 or 366 files in a daily/ subfolder)
      •  1 EPUB per liturgical season (days filtered to the target year)
      •  1 liturgical-year EPUB (Advent Sunday of year-1 through the day
         before Advent Sunday of year)

    *package* is "standard", "compact" or "full" (both).  The standard set
    goes into  bcp_daily_office_{year}/  and the compact set into
    bcp_daily_office_{year}_compact/,  each with a  daily/  subfolder.  With
    a reduced set of offices the names carry a suffix such as
    _morning_evening.
    """
    offices   = offices or list(OFFICES)
    editions  = PACKAGE_EDITIONS[package]
    cal_days  = _days_for_year(year)
    lit_days  = _days_for_liturgical_year(year)
    days      = sorted(set(cal_days) | set(lit_days))

    total_pages = len(days) * len(offices)
    cover_found = _read_cover(None)

    print(f"\nBCP Daily Office eBook Generator — Package ({package})")
    print(f"══════════════════════════════════════════════════")
    print(f"Year:     {year}")
    print(f"Days:     {len(days)}  "
          f"({len(cal_days)} calendar + liturgical year {lit_days[0]} to {lit_days[-1]})")
    print(f"Offices:  {len(offices)} per day  ({', '.join(n for _, n in offices)})")
    print(f"Editions: {', '.join('compact' if c else 'standard' for c in editions)}")
    print(f"Pages:    {total_pages} total")
    print(f"Cover:    {cover_found[2] if cover_found else '(none — place cover.jpg next to script)'}")
    print(f"Cache:    {CACHE_DIR.resolve()}")
    for compact in editions:
        print(f"Output:   {_package_dir(year, offices, compact).resolve()}/")
    print()

    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    _report_cache(days, offices)

    written = 0
    for compact in editions:
        if len(editions) > 1:
            # The second edition is built from the pages cached by the first.
            print(f"\n══ {'Compact' if compact else 'Standard'} edition ══")
        written += await _write_package_edition(
            year, days, lit_days, offices, compact, debug, validate,
        )

    # ── Cache cleanup ─────────────────────────────────────────────────────
    missing = _finish_cache(days, offices, keep_cache)

    dirs = ", ".join(f"{_package_dir(year, offices, c)}/" for c in editions)
    status = "Finished with missing pages (see above)." if missing else "Done!"
    print(f"\n{status}  {written} EPUBs written to {dirs}")


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Generate a BCP Daily Office EPUB from venite.app",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "Examples:\n"
            "  %(prog)s --year 2027              # full calendar year 2027\n"
            "  %(prog)s --month 3                # March 2027\n"
            "  %(prog)s --year 2027 --month March\n"
            "  %(prog)s --date 2027-03-15        # single day\n"
            "  %(prog)s --liturgical-year        # Advent 2026 - Nov 2027\n"
            "  %(prog)s --season lent            # Lent 2027\n"
            "  %(prog)s --year 2027 --season advent\n"
            "  %(prog)s --year 2027 --package full  # both editions, complete\n"
            "  %(prog)s --package compact           # compact package only\n"
            "  %(prog)s --month 3 --offices morning,evening   # two offices only\n"
            "  %(prog)s --date 2027-03-15 --compact            # small e-ink readers\n"
            "\n"
            "Liturgical seasons: Advent, Christmas, Epiphany, Lent,\n"
            "  Holy Week, Easter, Pentecost  (case-insensitive)\n"
            "  --year refers to the calendar year in which the season starts.\n"
            "\n"
            "Offices: morning, noonday, evening, compline (default: all four).\n"
        ),
    )
    parser.add_argument(
        "--year",
        type=int,
        default=None,
        help=(
            f"Calendar year (default: {DEFAULT_YEAR}). On its own, generates "
            "the full calendar year; also sets the year for the other options"
        ),
    )

    scope = parser.add_mutually_exclusive_group()
    scope.add_argument(
        "--month",
        type=_parse_month,
        metavar="MONTH",
        help="Generate a single month (number 1-12 or name, e.g. 'March')",
    )
    scope.add_argument(
        "--date",
        type=_parse_date,
        metavar="YYYY-MM-DD",
        help="Generate a single calendar day",
    )
    scope.add_argument(
        "--season",
        type=_parse_season,
        metavar="SEASON",
        help=(
            "Generate a full liturgical season: Advent, Christmas, Epiphany, "
            "Lent, Holy Week, Easter, or Pentecost"
        ),
    )
    scope.add_argument(
        "--liturgical-year",
        action="store_true",
        help=(
            "Generate the liturgical year ending in --year: from the First "
            "Sunday of Advent of the previous year through the day before "
            "the next Advent Sunday (e.g. 2027 = 2026-11-29 to 2027-11-27)"
        ),
    )
    scope.add_argument(
        "--package",
        choices=list(PACKAGE_EDITIONS),
        metavar="TYPE",
        help=(
            "Generate the complete EPUB package for the year: full-year, "
            "12 monthly, all daily, all liturgical season, and "
            "liturgical-year EPUBs. TYPE is 'standard', 'compact' or 'full' "
            "(both editions from one download). Output goes to "
            "bcp_daily_office_{year}/ and bcp_daily_office_{year}_compact/"
        ),
    )

    parser.add_argument(
        "--offices",
        type=_parse_offices,
        default=list(OFFICES),
        metavar="LIST",
        help=(
            "Which offices to include, comma-separated: morning, noonday, "
            "evening, compline, or 'all' (default: all). For example "
            "'--offices morning,evening' skips Noonday Prayer and Compline"
        ),
    )
    parser.add_argument(
        "--compact",
        action="store_true",
        help=(
            "Build the compact edition for small e-ink readers such as the "
            "Xteink X4: verse and half-verse lines are joined (no indents), "
            "hard line breaks flow, the stylesheet is minimal, and the cover "
            "is shrunk to 480x800 grayscale (needs Pillow). Filenames get "
            "a '_compact' suffix"
        ),
    )
    parser.add_argument(
        "--keep-cache",
        action="store_true",
        help=(
            f"Keep the downloaded pages in {CACHE_DIR}/ after a successful "
            "run (they are deleted by default)"
        ),
    )
    parser.add_argument(
        "--validate",
        action="store_true",
        help="Run epubcheck on each EPUB written (if epubcheck is installed)",
    )
    parser.add_argument(
        "--debug-html",
        action="store_true",
        help="Save raw HTML to cache dir when the liturgy section cannot be found",
    )
    args = parser.parse_args()

    # A scope must be chosen explicitly; --year on its own means "full year".
    if not (args.year or args.month or args.date or args.season
            or args.liturgical_year or args.package):
        parser.error(
            "nothing to generate: choose one of --year, --month, --date, "
            "--season, --liturgical-year or --package"
        )
    if args.year is None:
        args.year = DEFAULT_YEAR
    if not args.offices:
        parser.error("--offices selected no offices")

    if args.package and args.compact:
        parser.error(
            "--compact cannot be combined with --package: use '--package "
            "compact' for the compact set, or '--package full' for both"
        )

    offices = args.offices
    # '' when all four offices; '_compact' is added for the compact edition
    suffix  = _offices_suffix(offices) + ("_compact" if args.compact else "")
    id_tail = suffix.replace("_", "-")

    # ---- Full-package mode -----------------------------------------------
    if args.package:
        _run_or_explain(run_package(
            year=args.year, debug=args.debug_html, offices=offices,
            keep_cache=args.keep_cache, validate=args.validate,
            package=args.package,
        ))
        return

    toc_mode = "calendar"

    # ---- Resolve the date list and descriptive labels --------------------
    if args.date:
        d            = args.date
        days         = [d]
        title_label  = day_ordinal(d)
        id_suffix    = d.strftime("%Y-%m-%d")
        output_file  = f"bcp_daily_office_{d.strftime('%Y_%m_%d')}"

    elif args.month:
        month        = args.month
        year         = args.year
        days         = _days_for_month(year, month)
        month_name   = date(year, month, 1).strftime("%B")
        title_label  = f"{month_name} {year}"
        id_suffix    = f"{year}-{month:02d}"
        output_file  = f"bcp_daily_office_{year}_{month_name}"

    elif args.season:
        season       = args.season
        year         = args.year
        days         = _days_for_season(year, season)
        season_slug  = season.replace(" ", "_")
        title_label  = f"{season} {year}"
        id_suffix    = f"{year}-{season_slug}"
        output_file  = f"bcp_daily_office_{year}_{season_slug}"
        toc_mode     = "liturgical"

    elif args.liturgical_year:
        year         = args.year
        days         = _days_for_liturgical_year(year)
        title_label  = f"Liturgical Year {year}"
        id_suffix    = f"{year}-liturgical"
        output_file  = f"bcp_daily_office_{year}_liturgical_year"
        toc_mode     = "liturgical"

    else:
        year         = args.year
        days         = _days_for_year(year)
        title_label  = str(year)
        id_suffix    = str(year)
        output_file  = f"bcp_daily_office_{year}"

    _run_or_explain(
        run(
            days             = days,
            title_label      = title_label,
            identifier_suffix= id_suffix + id_tail,
            output_file      = f"{output_file}{suffix}.epub",
            debug            = args.debug_html,
            offices          = offices,
            keep_cache       = args.keep_cache,
            validate         = args.validate,
            toc_mode         = toc_mode,
            compact          = args.compact,
        )
    )


def _run_or_explain(coro) -> None:
    """Run the async job; on Ctrl-C or a crash, say how to resume."""
    resume = (
        f"Pages already downloaded are kept in {CACHE_DIR}/ — "
        "run the same command again to resume."
    )
    try:
        asyncio.run(coro)
    except KeyboardInterrupt:
        print(f"\nInterrupted. {resume}")
        sys.exit(130)
    except Exception:
        print(f"\nStopped by an error. {resume}", file=sys.stderr)
        raise


if __name__ == "__main__":
    main()
