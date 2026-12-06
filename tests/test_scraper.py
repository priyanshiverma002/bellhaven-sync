import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from scraper import parse_detail  # noqa: E402


def page(address_html, care_html='<span class="badge">Assisted Living</span>'):
    return f"""<div class="wrap"><h1>Bellhaven of Test</h1><dl class="detail">
    <dt>Address</dt><dd>{address_html}</dd>
    <dt>Care Offerings</dt><dd>{care_html}</dd>
    <dt>Phone</dt><dd>(555) 555-0100</dd></dl></div>"""


def test_standard_address():
    loc = parse_detail(page("210 Orchard Lane<br>Maplewood, OH 44280"), "t", "u")
    assert (loc.street, loc.city, loc.state, loc.zip) == ("210 Orchard Lane", "Maplewood", "OH", "44280")
    assert loc.care_offerings == ["Assisted Living"]
    assert loc.phone == "(555) 555-0100"
    assert loc.warnings == []


def test_suite_line_and_zip_plus_four():
    loc = parse_detail(page("1 Main St<br>Suite 200<br>New Albany, oh 43054-1234"), "t", "u")
    assert loc.street == "1 Main St, Suite 200"
    assert (loc.city, loc.state, loc.zip) == ("New Albany", "OH", "43054")


def test_single_line_address_fallback():
    loc = parse_detail(page("4390 Darrow Rd, Hudson, OH 44236"), "t", "u")
    assert (loc.street, loc.city, loc.state, loc.zip) == ("4390 Darrow Rd", "Hudson", "OH", "44236")


def test_multiple_care_offerings_and_unparseable_address():
    html = page("somewhere vague",
                '<span class="badge">Assisted Living</span><span class="badge">Memory Support</span>')
    loc = parse_detail(html, "t", "u")
    assert loc.care_offerings == ["Assisted Living", "Memory Support"]
    assert any("could not parse" in w for w in loc.warnings)
