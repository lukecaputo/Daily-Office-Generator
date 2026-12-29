"""
Offline regression tests for generate_bcp_ebook.py.

They use venite.app pages saved in tests/fixtures (December 20, 2026, the
Fourth Sunday of Advent), so no network access is needed.

Run from the repository root:

    .venv/bin/python -m unittest discover -s tests -v
"""
import re
import sys
import unittest
import zipfile
from datetime import date
from io import BytesIO
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from bs4 import BeautifulSoup        # noqa: E402
from ebooklib import epub            # noqa: E402
from lxml import etree               # noqa: E402

import generate_bcp_ebook as g       # noqa: E402

FIXTURES = Path(__file__).resolve().parent / "fixtures"
DAY = date(2026, 12, 20)


def _processed(slug: str, name: str) -> str:
    raw = (FIXTURES / f"{DAY.isoformat()}-{slug}.html").read_text(encoding="utf-8")
    return g.process_office_html(raw, DAY, name)


def _headings(html: str):
    soup = BeautifulSoup(html, "lxml")
    return [
        (" ".join(h.get_text().split()), (h.get("class") or [""])[0])
        for h in soup.find_all("h3")
    ]


def _text(html: str) -> str:
    return " ".join(BeautifulSoup(html, "lxml").get_text().split())


class HeadingTests(unittest.TestCase):
    """Section headings: names, order and CSS classes."""

    def test_morning_and_evening_lessons_are_labelled_first_and_second(self):
        # Regression: the first lesson used to be left without its heading
        # because "The Lessons" sat directly in front of it.
        for slug, name in (("morning-prayer", "Morning Prayer"),
                           ("evening-prayer", "Evening Prayer")):
            titles = [t for t, _ in _headings(_processed(slug, name))]
            i = titles.index("The Lessons")
            self.assertEqual(titles[i + 1], "The First Lesson", name)
            self.assertIn("The Second Lesson", titles[i + 2:i + 4], name)

    def test_opening_sentence_and_absolution_are_labelled(self):
        titles = [t for t, _ in _headings(_processed("morning-prayer", "Morning Prayer"))]
        self.assertEqual(titles[0], "Opening Sentence")
        self.assertIn("Absolution", titles)

    def test_venite_has_a_heading(self):
        titles = [t for t, _ in _headings(_processed("morning-prayer", "Morning Prayer"))]
        self.assertIn("Venite", titles)

    def test_compline_headings_are_consistent(self):
        heads = _headings(_processed("compline", "Compline"))
        titles = [t for t, _ in heads]
        classes = dict(heads)
        self.assertEqual(titles.count("The Prayers"), 1)
        self.assertLess(titles.index("Responsory"), titles.index("The Prayers"))
        self.assertNotIn("Kyrie", titles)
        # Canticles use the canticle class in every office.
        self.assertEqual(classes["Nunc Dimittis"], "canticle-heading")
        # Nothing but lessons uses the lesson class.
        for title, cls in heads:
            if cls == "lesson-heading":
                self.fail(f"{title!r} wrongly uses lesson-heading")

    def test_noonday_prayers_begin_at_the_kyrie(self):
        titles = [t for t, _ in _headings(_processed("noonday-prayer", "Noonday Prayer"))]
        self.assertIn("The Prayers", titles)
        self.assertNotIn("Kyrie", titles)


class PrayerHeadingTests(unittest.TestCase):
    """The Lord's Prayer and the Suffrages are named, in the collect style."""

    OFFICES = (("morning-prayer", "Morning Prayer"), ("noonday-prayer", "Noonday Prayer"),
               ("evening-prayer", "Evening Prayer"), ("compline", "Compline"))

    def test_lords_prayer_is_headed_once_in_every_office(self):
        for slug, name in self.OFFICES:
            heads = _headings(_processed(slug, name))
            self.assertEqual([t for t, _ in heads].count("The Lord's Prayer"), 1, name)
            self.assertIn(("The Lord's Prayer", "collect-heading"), heads, name)

    def test_suffrages_only_where_the_office_has_them(self):
        for slug, name in self.OFFICES:
            titles = [t for t, _ in _headings(_processed(slug, name))]
            expected = 1 if slug in ("morning-prayer", "evening-prayer") else 0
            self.assertEqual(titles.count("Suffrages"), expected, name)

    def test_heading_sits_directly_above_the_prayer_text(self):
        for slug, name in self.OFFICES:
            soup = BeautifulSoup(_processed(slug, name), "lxml")
            for h in soup.find_all("h3"):
                if h.get_text() == "The Lord's Prayer":
                    after = " ".join("".join(h.find_all_next(string=True, limit=7)[1:]).split())
                    self.assertTrue(after.startswith("Our Father, who art in heaven"), name)

    def test_compline_collect_heading_is_not_overwritten(self):
        titles = [t for t, _ in _headings(_processed("compline", "Compline"))]
        self.assertIn("The Collects for Compline", titles)
        self.assertEqual(titles.count("The Collects for Compline"), 1)


def _compact(slug: str, name: str) -> str:
    raw = (FIXTURES / f"{DAY.isoformat()}-{slug}.html").read_text(encoding="utf-8")
    return g.process_office_html(raw, DAY, name, compact=True)


def _lines(html: str):
    """Visible text, one entry per paragraph or hard line break."""
    soup = BeautifulSoup(html, "lxml")
    for br in soup.find_all("br"):
        br.replace_with("\n")
    out = []
    for p in soup.find_all("p"):
        out += [" ".join(x.split()) for x in p.get_text().split("\n") if x.strip()]
    return out


class CompactEditionTests(unittest.TestCase):
    def test_nunc_dimittis_flows_into_three_lines(self):
        lines = _lines(_compact("evening-prayer", "Evening Prayer"))
        i = lines.index("Lord, you now have set your servant free to go in peace as you have promised;")
        self.assertEqual(lines[i + 1],
                         "For these eyes of mine have seen the Savior, whom you have "
                         "prepared for all the world to see:")
        self.assertEqual(lines[i + 2],
                         "A Light to enlighten the nations, and the glory of your people Israel.")

    def test_no_indented_verse_lines_remain(self):
        for slug, name in (("morning-prayer", "Morning Prayer"),
                           ("evening-prayer", "Evening Prayer"),
                           ("compline", "Compline")):
            html = _compact(slug, name)
            self.assertNotIn("halfverse", html, name)
            self.assertNotIn('class="verse', html, name)
            self.assertIn("psalm-verse", html, name)

    def test_prayers_break_only_at_sentence_ends(self):
        lines = _lines(_compact("evening-prayer", "Evening Prayer"))
        self.assertIn("I believe in God, the Father almighty, creator of heaven and earth.", lines)
        self.assertIn("He ascended into heaven, and is seated at the right hand of the Father.", lines)
        self.assertIn("And forgive us our trespasses, as we forgive those who trespass against us.", lines)

    def test_no_line_breaks_remain_so_every_line_indents_alike(self):
        for slug, name in (("morning-prayer", "Morning Prayer"),
                           ("evening-prayer", "Evening Prayer"),
                           ("noonday-prayer", "Noonday Prayer"),
                           ("compline", "Compline")):
            self.assertNotIn("<br", _compact(slug, name), name)
        lines = _lines(_compact("morning-prayer", "Morning Prayer"))
        self.assertIn("We are truly sorry and we humbly repent.", lines)

    def test_citations_follow_the_text_on_the_same_line(self):
        morning = _lines(_compact("morning-prayer", "Morning Prayer"))
        self.assertTrue(any(l.endswith("Holy One. Baruch 5:5") for l in morning), morning[:3])
        self.assertTrue(any(l.endswith("for ever and ever. Amen. Ephesians 3:20,21") for l in morning))
        evening = _lines(_compact("evening-prayer", "Evening Prayer"))
        self.assertTrue(any(l.endswith("I shall not fall. Psalm 16:7,8") for l in evening))
        self.assertNotIn("Baruch 5:5", morning)

    def test_compact_office_page_has_date_in_heading_only(self):
        d = date(2026, 12, 20)
        for first in (True, False):
            x = g._make_office_xhtml(d, g.liturgical_day(d), "Morning Prayer", "", first, compact=True)
            self.assertNotIn("Advent", x)
            self.assertIn('<h3 class="office-heading" id="top">Morning Prayer<br/>'
                          'Sunday, December 20</h3>', x)

    def test_compact_headings_use_graded_levels(self):
        soup = BeautifulSoup(_compact("morning-prayer", "Morning Prayer"), "lxml")
        self.assertFalse(soup.find_all(["h1", "h2", "h3"]))
        lessons = soup.find("h4", string="The Lessons")
        self.assertIsNotNone(lessons)
        self.assertEqual(soup.find(string="The First Lesson").parent.name, "h5")

    def test_same_words_as_the_normal_edition(self):
        for slug, name in (("morning-prayer", "Morning Prayer"),
                           ("evening-prayer", "Evening Prayer"),
                           ("noonday-prayer", "Noonday Prayer"),
                           ("compline", "Compline")):
            squash = lambda h: re.sub(r"\s+", "", _text(h))
            self.assertEqual(squash(_compact(slug, name)), squash(_processed(slug, name)), name)

    def test_normal_edition_is_unchanged(self):
        self.assertIn("halfverse", _processed("evening-prayer", "Evening Prayer"))

    def test_compact_stylesheet_avoids_fragile_css(self):
        for bad in ("font-variant", "letter-spacing", "border-bottom", "padding-left",
                    "font-family", "line-height"):
            self.assertNotIn(bad, g.COMPACT_CSS)
        self.assertEqual(g._make_css_item(True).content, g.COMPACT_CSS.encode())
        self.assertEqual(g._make_css_item(False).content, g.EPUB_CSS.encode())

    def test_compact_prefers_its_own_cover(self):
        import tempfile
        from PIL import Image
        with tempfile.TemporaryDirectory() as tmp:
            for name, shade in (("cover.jpg", 200), ("cover_compact.jpeg", 30)):
                Image.new("RGB", (100, 150), (shade,) * 3).save(Path(tmp) / name)
            old, g._SCRIPT_DIR = g._SCRIPT_DIR, Path(tmp)
            g._read_cover.cache_clear()
            try:
                entry = g.build_day_entry(DAY, g.OFFICES, {}, g._make_css_item(True), True)
                self.assertEqual(g._cover_for([entry], True)[2], "cover_compact.jpeg")
                self.assertEqual(g._cover_for([entry], False)[2], "cover.jpg")
            finally:
                g._SCRIPT_DIR = old
                g._read_cover.cache_clear()

    def test_compact_cover_is_small_grayscale_baseline_jpeg(self):
        try:
            from PIL import Image
        except ImportError:
            self.skipTest("Pillow not installed")
        src = (ROOT / "cover.jpg").read_bytes()
        data, mime, _ = g._compact_cover((src, "image/jpeg", "cover.jpg"))
        img = Image.open(BytesIO(data))
        self.assertEqual(mime, "image/jpeg")
        self.assertEqual(img.mode, "L")
        self.assertLessEqual(img.size[0], 480)
        self.assertLessEqual(img.size[1], 800)
        self.assertNotIn("progressive", img.info)

    def test_compact_toc_is_one_flat_list(self):
        css = g._make_css_item(True)
        days = [date(2026, 12, 20), date(2026, 12, 21), date(2026, 12, 22)]
        offices = g._parse_offices("morning,evening")
        entries = [g.build_day_entry(d, offices, {}, css) for d in days]

        def nav_of(compact):
            book = g.build_epub("Test", "t", entries, css, None, offices, "calendar", compact)
            buf = BytesIO()
            epub.write_epub(buf, book)
            return zipfile.ZipFile(buf).read("EPUB/nav.xhtml").decode()

        flat, nested = nav_of(True), nav_of(False)
        self.assertEqual(flat.count("<ol>"), 1)              # no nesting
        self.assertGreater(nested.count("<ol>"), 1)          # normal edition nests
        self.assertEqual(flat.count("<a "), 6)               # 3 days x 2 offices
        self.assertIn(">Sun Dec 20 · Morning Prayer</a>", flat)
        self.assertIn(">Tue Dec 22 · Evening Prayer</a>", flat)

    def test_compact_book_is_marked_and_well_formed(self):
        css = g._make_css_item(True)
        offices = g.OFFICES
        content = {s: _compact(s, n) for s, n in offices}
        entry = g.build_day_entry(DAY, offices, content, css)
        book = g.build_epub("Test", "test-compact", [entry], css, None, offices,
                            "calendar", True)
        buf = BytesIO()
        epub.write_epub(buf, book)
        z = zipfile.ZipFile(buf)
        self.assertIn("Compact edition", z.read("EPUB/title.xhtml").decode())
        self.assertIn(b"psalm-verse", z.read("EPUB/style/main.css") + z.read(
            "EPUB/day_2026_12_20_evening-prayer.xhtml"))
        for n in z.namelist():
            if n.endswith((".xhtml", ".opf", ".ncx")):
                etree.fromstring(z.read(n))


class CleanOutputTests(unittest.TestCase):
    def test_no_framework_markup_left(self):
        for slug, name in (("morning-prayer", "Morning Prayer"),
                           ("compline", "Compline")):
            html = _processed(slug, name)
            self.assertNotIn("<ldf-", html, name)
            self.assertNotIn("<ion-", html, name)
            self.assertNotIn(" id=", html, name)
            self.assertNotIn("sc-ldf-text", html, name)
            self.assertNotIn("<!--", html, name)

    def test_no_space_before_possessive_apostrophe(self):
        # "the Lord ’s" came from unwrapping the divine-name span.
        for slug, name in (("morning-prayer", "Morning Prayer"),
                           ("evening-prayer", "Evening Prayer")):
            self.assertNotIn(" ’s", _text(_processed(slug, name)), name)

    def test_drop_caps_are_plain_text(self):
        html = _processed("evening-prayer", "Evening Prayer")
        self.assertNotIn('class="drop', html)
        self.assertNotIn("firstword", html)


class LessonCitationTests(unittest.TestCase):
    def test_citation_is_on_the_same_line_as_the_lesson_title(self):
        # "A Reading from … (Isa. 42:1-12)" must be one paragraph, not a
        # title followed by a separate line holding the citation.
        for slug, name in (("morning-prayer", "Morning Prayer"),
                           ("evening-prayer", "Evening Prayer")):
            soup = BeautifulSoup(_processed(slug, name), "lxml")
            readings = [
                p for p in soup.find_all("p")
                if " ".join(p.get_text().split()).startswith("A Reading from")
            ]
            self.assertEqual(len(readings), 2, name)
            for p in readings:
                self.assertRegex(" ".join(p.get_text().split()), r"\.\s\([^)]+\)$", name)


class CalendarTests(unittest.TestCase):
    def test_known_days(self):
        cases = {
            date(2026, 11, 29): ("The First Sunday of Advent", "Advent", "Advent 1"),
            date(2026, 12, 20): ("The Fourth Sunday of Advent", "Advent", "Advent 4"),
            date(2026, 12, 25): ("The Nativity of Our Lord: Christmas Day", "Christmas", "Christmas Week"),
            date(2027, 1, 6):   ("The Epiphany of Our Lord", "Epiphany", "The Epiphany"),
            date(2027, 2, 10):  ("Ash Wednesday", "Lent", "Ash Wednesday Week"),
            date(2027, 3, 21):  ("Palm Sunday: The Sunday of the Passion", "Holy Week", "Holy Week"),
            date(2027, 3, 26):  ("Good Friday", "Holy Week", "Holy Week"),
            date(2027, 3, 28):  ("Easter Day: The Sunday of the Resurrection", "Easter", "Easter Week"),
            date(2027, 5, 16):  ("The Day of Pentecost", "Pentecost", "Pentecost"),
            date(2027, 5, 23):  ("Trinity Sunday", "Pentecost", "Trinity"),
            date(2027, 5, 30):  ("Proper 4", "Pentecost", "Proper 4"),
        }
        for d, (name, season, week) in cases.items():
            info = g.liturgical_day(d)
            self.assertEqual((info.name, info.season, info.week), (name, season, week), d)

    def test_liturgical_year_2027(self):
        days = g._days_for_liturgical_year(2027)
        self.assertEqual((days[0], days[-1]), (date(2026, 11, 29), date(2027, 11, 27)))
        self.assertEqual(len(days), 364)
        # Consecutive, and the next day is the next First Sunday of Advent.
        self.assertTrue(all((b - a).days == 1 for a, b in zip(days, days[1:])))
        self.assertEqual(g.liturgical_day(date(2027, 11, 28)).week, "Advent 1")

    def test_weekday_labels(self):
        self.assertEqual(g.liturgical_day(date(2026, 12, 21)).name,
                         "Monday, Week of Advent 4")


class OfficeOptionTests(unittest.TestCase):
    def test_parse_offices(self):
        slugs = lambda v: [s for s, _ in g._parse_offices(v)]
        self.assertEqual(slugs("morning,evening"), ["morning-prayer", "evening-prayer"])
        self.assertEqual(slugs("EP, MP"), ["morning-prayer", "evening-prayer"])
        self.assertEqual(slugs("all"), [s for s, _ in g.OFFICES])
        with self.assertRaises(Exception):
            g._parse_offices("vespers")

    def test_suffix_only_for_a_subset(self):
        self.assertEqual(g._offices_suffix(g.OFFICES), "")
        self.assertEqual(g._offices_suffix(g._parse_offices("morning,evening")),
                         "_morning_evening")


class EpubStructureTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.css = g._make_css_item()

    def _entry(self, offices):
        content = {slug: _processed(slug, name) for slug, name in offices}
        return g.build_day_entry(DAY, offices, content, self.css)

    def _book(self, entries, offices, mode="calendar"):
        book = g.build_epub("Test", "test", entries, self.css, None, offices, mode)
        buf = BytesIO()
        epub.write_epub(buf, book)
        return zipfile.ZipFile(buf)

    def test_one_chapter_file_per_office(self):
        z = self._book([self._entry(g.OFFICES)], g.OFFICES)
        chapters = [n for n in z.namelist() if n.startswith("EPUB/day_")]
        self.assertEqual(len(chapters), 4)
        for n in z.namelist():
            if n.endswith((".xhtml", ".opf", ".ncx")):
                etree.fromstring(z.read(n))          # well-formed XML

    def test_morning_evening_only_leaves_out_noonday_and_compline(self):
        offices = g._parse_offices("morning,evening")
        z = self._book([self._entry(offices)], offices)
        names = " ".join(z.namelist())
        self.assertIn("morning-prayer", names)
        self.assertIn("evening-prayer", names)
        self.assertNotIn("noonday", names)
        self.assertNotIn("compline", names)

    def test_single_day_toc_lists_only_the_offices(self):
        z = self._book([self._entry(g.OFFICES)], g.OFFICES)
        nav = z.read("EPUB/nav.xhtml").decode()
        for name in ("Morning Prayer", "Noonday Prayer", "Evening Prayer", "Compline"):
            self.assertIn(f">{name}</a>", nav)
        self.assertEqual(nav.count("<a "), 4)          # no per-section entries
        for n in z.namelist():
            if n.startswith("EPUB/day_"):
                self.assertNotIn("Jump to", z.read(n).decode())

    def test_first_office_carries_the_orientation_line(self):
        z = self._book([self._entry(g.OFFICES)], g.OFFICES)
        first = z.read("EPUB/day_2026_12_20_morning-prayer.xhtml").decode()
        later = z.read("EPUB/day_2026_12_20_evening-prayer.xhtml").decode()
        self.assertIn("The Fourth Sunday of Advent", first)
        self.assertIn("Customary colour: Blue or purple", first)
        self.assertIn('class="office-date"', later)

    def test_liturgical_year_toc_is_season_then_week(self):
        css = self.css
        entries = [g.build_day_entry(d, g.OFFICES, {}, css)
                   for d in g._days_for_liturgical_year(2027)]
        z = self._book(entries, g.OFFICES, "liturgical")
        nav = z.read("EPUB/nav.xhtml").decode()
        for label in ("Advent", "Lent", "Easter", "Season after Pentecost"):
            self.assertRegex(nav, rf"<span>{label}</span>|>{label}</a>")
        self.assertIn("Advent 1 · Nov 29–Dec 5", nav)
        self.assertIn("seasons.xhtml", " ".join(z.namelist()))

    def test_page_ids_stay_unique_when_chapters_are_reused(self):
        entries = [g.build_day_entry(d, g.OFFICES, {}, self.css)
                   for d in (date(2026, 12, 31), date(2027, 1, 1))]
        self._book(entries[1:], g.OFFICES)     # e.g. the calendar-year book
        z = self._book(entries, g.OFFICES)     # then the liturgical-year book
        opf = etree.fromstring(z.read("EPUB/content.opf"))
        ids = opf.xpath("//*[local-name()='item']/@id")
        self.assertEqual(len(ids), len(set(ids)))

    def test_seasonal_cover_selection(self):
        old_dir = g._SCRIPT_DIR
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            (tmp / "cover.jpg").write_bytes(b"generic")
            (tmp / "cover_advent.jpg").write_bytes(b"advent")
            g._SCRIPT_DIR = tmp
            g._read_cover.cache_clear()
            try:
                advent = [g.build_day_entry(DAY, g.OFFICES, {}, self.css)]
                lent   = [g.build_day_entry(date(2027, 3, 1), g.OFFICES, {}, self.css)]
                self.assertEqual(g._cover_for(advent)[0], b"advent")
                self.assertEqual(g._cover_for(lent)[0], b"generic")
                self.assertEqual(g._cover_for(advent + lent)[0], b"generic")
            finally:
                g._SCRIPT_DIR = old_dir
                g._read_cover.cache_clear()


if __name__ == "__main__":
    unittest.main()
