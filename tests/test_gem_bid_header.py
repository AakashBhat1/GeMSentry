"""GeM bid-document header parsing for manual PDF import."""

from gemsentry.dateparse import parse_gem_date
from gemsentry.parsing.gem_bid_header import parse_gem_bid_header

# Layout as pypdf extracts a real GeM bid document: bilingual labels, the
# Hindi script interleaved with the English label it translates.
SAMPLE = (
    "बड बड ववरण ववरण / / Bid Details बड बड बंद बंद होने होने क क तारख तारख / / "
    "समय समय /Bid End Date/Time 16-09-2026 13:00:00 बड बड खुलने खुलने /Bid Opening "
    "Date/Time 16-09-2026 13:30:00 मं ालय मं ालय /Ministry/State Name Ministry Of "
    "Petroleum And Natural Gas वभाग वभाग का का नाम नाम /Department Name Oil India "
    "Limited संगठन संगठन का का नाम नाम /Organisation Name Oil India Limited काया%लय "
    "/Office Name Oil India Limited कुल कुल मा ा मा ा /Total Quantity 3 व'तु व'तु "
    "(ेणी (ेणी /Item Category Reservoir Monitoring and Surveillance Software "
    "GeMARPTS म* म* खोजी खोजी गई गई ... Bid Number : GEM/2026/B/7928171 "
    ">दनांक / Dated : 18-08-2026 \x01बड \x01बड द'तावेज़ द'तावेज़ / Bid Document"
)


def test_parses_identity_fields_from_real_layout():
    header = parse_gem_bid_header(SAMPLE)

    assert header is not None
    assert header.bid_no == "GEM/2026/B/7928171"
    assert header.dated == "18-08-2026"
    assert header.end_date == "16-09-2026 13:00:00"
    assert header.item_category == "Reservoir Monitoring and Surveillance Software"
    assert header.ministry == "Ministry Of Petroleum And Natural Gas"
    assert header.department == "Oil India Limited"
    assert header.organisation == "Oil India Limited"
    assert header.total_quantity == 3


def test_dates_are_in_a_format_the_scoring_layer_reads():
    header = parse_gem_bid_header(SAMPLE)

    assert parse_gem_date(header.end_date) is not None
    assert parse_gem_date(header.dated) is not None


def test_department_line_matches_listing_card_format():
    header = parse_gem_bid_header(SAMPLE)

    assert header.department_line == (
        "Ministry Of Petroleum And Natural Gas | Oil India Limited | Oil India Limited"
    )


def test_text_without_bid_number_is_not_a_bid_document():
    assert parse_gem_bid_header("Annexure A: technical specification of the UPS") is None
    assert parse_gem_bid_header("") is None
    assert parse_gem_bid_header(None) is None


def test_bid_number_without_label_falls_back_to_first_gem_number():
    header = parse_gem_bid_header("Some header GEM/2026/R/123456 more text")

    assert header is not None
    assert header.bid_no == "GEM/2026/R/123456"
    assert header.end_date is None
    assert header.item_category is None


def test_masked_and_missing_fields_are_none():
    text = (
        "/Ministry/State Name *********** /Department Name N/A "
        "Bid Number : GEM/2026/B/1 Dated : 99-99-2026"
    )
    header = parse_gem_bid_header(text)

    assert header.ministry is None
    assert header.department is None
    assert header.dated is None
    assert header.department_line is None
