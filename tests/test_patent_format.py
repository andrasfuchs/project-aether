from project_aether.ui.patent_format import (
    claims_plain_text,
    document_links,
    format_kilobytes,
    parse_claims,
    render_claims_html,
    render_document_links_html,
    replace_link,
)

LENS_CLAIMS = [
    {
        "lang": "en",
        "claims": [
            {
                "claim_text": [
                    "1. A rotary kiln system for inducing hydrogen dissociation comprising:",
                    "means for thermally stimulating the feedstock;",
                    "means for localizing the cloud.",
                ]
            },
            {
                "claim_text": [
                    "2. The apparatus of claim 1 wherein the means for electrically stimulating the localized cloud includes at least one pair of electrodes."
                ]
            },
        ],
    }
]


def test_parse_lens_claims_splits_preamble_and_elements():
    claims = parse_claims(LENS_CLAIMS)
    assert [c.number for c in claims] == ["1", "2"]
    assert claims[0].kind_label == "Independent"
    assert claims[0].preamble.startswith("A rotary kiln")
    assert claims[0].elements == [
        "means for thermally stimulating the feedstock;",
        "means for localizing the cloud.",
    ]
    assert claims[1].kind_label == "Depends on claim 1"
    assert "claim_text" not in claims_plain_text(LENS_CLAIMS)
    html = render_claims_html(LENS_CLAIMS)
    assert "aether-claim--independent" in html
    assert "aether-claim--dependent" in html
    assert "{'claims'" not in html


def test_parse_stringified_claim_dump():
    claims = parse_claims(str(LENS_CLAIMS[0]))
    assert claims[0].number == "1"
    assert "rotary kiln" in claims[0].preamble


def test_prose_claims_keep_numbers():
    prose = "1. A method comprising a step.\n\n2. The method of claim 1, wherein the step is heated."
    claims = parse_claims(prose)
    assert [c.number for c in claims] == ["1", "2"]
    assert claims[1].kind_label == "Depends on claim 1"


def test_us_links_prefer_direct_pdf_and_include_landing_pages():
    links = document_links(
        jurisdiction="US",
        doc_number="4808286",
        kind="A",
        lens_id="008-751-760-304-807",
        provider_record_url="https://www.lens.org/lens/patent/008-751-760-304-807/frontpage",
    )
    by_label = {link.label: link for link in links}
    assert by_label["USPTO"].direct_pdf is True
    assert by_label["USPTO"].url.endswith("/downloadPdf/4808286")
    assert by_label["Google Patents"].direct_pdf is False
    assert "patents.google.com/patent/US4808286A/en" in by_label["Google Patents"].url
    assert by_label["Espacenet"].url.startswith("https://worldwide.espacenet.com/")
    assert by_label["Lens.org"].url.endswith("/008-751-760-304-807/frontpage")
    assert len([link for link in links if link.label == "Lens.org"]) == 1
    html = render_document_links_html(links)
    assert html.count("aether-doc-badge") >= 4
    assert ">PDF<" in html
    assert ">Page<" in html


def test_wo_record_uses_landing_pages_and_skips_api_urls():
    links = document_links(
        jurisdiction="WO",
        doc_number="2026048213",
        kind="A1",
        provider_record_url="https://ops.epo.org/3.2/rest-services/published-data/publication/epodoc/WO2026048213A1",
    )
    labels = [link.label for link in links]
    assert "USPTO" not in labels
    assert "Provider record" not in labels
    assert "Patentscope" in labels
    assert all(not link.direct_pdf for link in links)


def test_google_pdf_replacement_shows_size():
    links = replace_link(
        document_links(jurisdiction="US", doc_number="4808286", kind="A"),
        "Google Patents",
        url="https://patentimages.storage.googleapis.com/ab/cd.pdf",
        direct_pdf=True,
        size_bytes=1536,
    )
    google = next(link for link in links if link.label == "Google Patents")
    assert google.direct_pdf is True
    assert google.url.endswith("/cd.pdf")
    html = render_document_links_html(links)
    assert "1.5 kB" in html
    assert format_kilobytes(512) == "0.5 kB"
    assert format_kilobytes(20480) == "20 kB"


def test_short_us_grant_is_zero_padded():
    links = document_links(jurisdiction="US", doc_number="12345")
    uspto = next(link for link in links if link.label == "USPTO")
    assert uspto.url.endswith("/downloadPdf/0012345")
