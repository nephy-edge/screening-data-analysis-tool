"""Download report: a PDF with a contents page, a screenshot of every tab under an
explanation (overview, key points, points to note), the Summary's snapshot
definitions at its foot, and the Lendable template pieces (cover,
classification/date header, "x / y" footer, disclaimer, copyright)."""

import io
import os
import sys

import pytest
from pypdf import PdfReader
from test_revolving_analysis import _client
from test_share_html import _lending_rows

sys.path.insert(0, "scripts")
import ai_client  # noqa: E402
import report_pdf  # noqa: E402


def _chromium_installed() -> bool:
    try:
        from playwright.sync_api import sync_playwright

        with sync_playwright() as pw:
            return os.path.exists(pw.chromium.executable_path)
    except Exception:
        return False


# The PDF is screenshotted by headless Chromium; CI installs it, a dev machine may not.
pytestmark = pytest.mark.skipif(
    not _chromium_installed(),
    reason="Chromium not installed (python -m playwright install chromium)",
)

BODY = {
    "body": {"rows": _lending_rows(), "generalInputs": {"extractionDate": "2025-06-30"}},
    "ltv": {"country": "Kenya"},
}


def _explain(tabs):
    return {
        n: {
            "overview": f"AI overview of {n}.",
            "key_points": [f"Point one for {n}.", f"Point two for {n}."],
            "watch": f"Check {n} carefully.",
        }
        for n in tabs
    }


def _summary(model, tabs, facts):
    return {
        "headline": "AI headline about the book.",
        "findings": ["Finding one.", "Finding two."],
        "risks": ["Risk one."],
    }


def _pdf(monkeypatch, explain, summary=_summary, label="Deal X"):
    monkeypatch.setattr(ai_client, "_explain_report_tabs", lambda model, tabs: explain(tabs))
    monkeypatch.setattr(ai_client, "_executive_summary", summary)
    res = _client().post(f"/api/export/html/lending?pdf=true&label={label}", json=BODY)
    assert res.status_code == 200, res.text
    assert res.headers["content-type"] == "application/pdf"
    return res, PdfReader(io.BytesIO(res.content))


def test_pdf_follows_the_lendable_template_and_defines_the_snapshot(monkeypatch):
    res, pdf = _pdf(monkeypatch, _explain)
    assert res.headers["X-Report-Explanations"] == "ai"
    pages = [p.extract_text() for p in pdf.pages]
    # cover: title, subtitle, classification, date - and no header/footer on it
    assert "SC Analysis - Lending" in pages[0] and "Classification: Confidential" in pages[0]
    assert "/" not in pages[0].replace("Classification", "").split("Date:")[0]
    body = "\n".join(pages[1:])
    # structured explanation on every tab page
    assert "AI overview of Summary." in body and "Point two for Summary." in body
    assert "Points to note. Check Summary carefully." in body
    assert "Explanation drafted by AI" in body
    # header classification, and the "x / y" footer on a body page
    assert "Confidential" in pages[1] and "1 / " in pages[1]
    # Summary: definitions sit on the Summary page(s), after the screenshot
    assert "Portfolio snapshot definitions" in body
    assert "Paid versus due" in body
    # closing disclaimer + copyright, verbatim
    assert "ESG and Impact disclaimer" in pages[-1]
    assert "© 2025, Lendable, Inc., All rights reserved" in pages[-1]
    assert sum(len(p.images) for p in pdf.pages) >= 5


def test_contents_page_numbers_match_where_each_tab_starts(monkeypatch):
    _, pdf = _pdf(monkeypatch, _explain)
    pages = [p.extract_text() for p in pdf.pages]
    lines = pages[1].splitlines()
    assert lines[0] == "Contents"
    listed = {}
    for ln in lines:
        title, _, number = ln.rpartition(" ")
        if number.isdigit():
            listed[title] = int(number)
    for title in ("Executive summary", "Summary", "Cohorts", "Disclaimer"):
        # body page n is PDF page n (the cover is page 0)
        assert title in [ln.strip() for ln in pages[listed[title]].splitlines()]
    assert {"Executive summary", "Summary", "Cohorts", "Disclaimer"} <= {
        o.title for o in pdf.outline
    }


def test_pdf_falls_back_to_standard_descriptions_without_the_ai(monkeypatch):
    res, pdf = _pdf(monkeypatch, lambda tabs: {})
    assert res.headers["X-Report-Explanations"] == "standard"
    text = "\n".join(p.extract_text() for p in pdf.pages)
    assert "Standard description" in text
    assert "headline figures for the portfolio" in text


def test_tab_text_for_the_ai_drops_charts_and_keeps_rows():
    html = "<h3>T</h3><svg><text>skip</text></svg><table><tr><td>Loans</td><td>40</td></tr></table>"
    text = report_pdf._tab_text(html)
    assert "skip" not in text and "Loans" in text and "40" in text


def test_long_tables_reach_the_ai_with_their_true_lowest_and_highest():
    rows = "".join(f"<tr><td>M{i}</td><td>{i}.0%</td></tr>" for i in range(1, 13))
    html = f"<table><tr><th>Cohort</th><th>Loss Rate</th></tr>{rows}</table>"
    text = report_pdf._tab_text(html)
    assert "12 rows in total" in text
    assert "lowest M1 = 1.0%, highest M12 = 12.0%" in text  # M12 is beyond the rows listed


def test_cover_carries_the_deal_context_and_executive_summary_follows_contents(monkeypatch):
    _, pdf = _pdf(monkeypatch, _explain)
    pages = [p.extract_text() for p in pdf.pages]
    assert "Deal: Deal X" in pages[0] and "Data as at:" in pages[0] and "Loans: 40" in pages[0]
    assert "Executive summary" in pages[1]  # listed in the contents
    exec_page = pages[2]
    assert exec_page.splitlines()[0] == "Executive summary"
    assert "Headline figures" in exec_page and "Loss rate" in exec_page
    assert "AI headline about the book." in exec_page
    assert "Finding two." in exec_page and "Risk one." in exec_page
    assert "Summary drafted by AI" in exec_page


def test_executive_summary_falls_back_to_the_figures_without_the_ai(monkeypatch):
    _, pdf = _pdf(monkeypatch, _explain, summary=lambda m, t, f: {})
    page = pdf.pages[2].extract_text()
    assert "Headline figures" in page and "The AI summary was not available" in page


def test_derived_facts_are_worked_out_in_code_not_by_the_ai():
    chart = [
        {"Cohort": f"2024-{m:02d}-01", "Loss Rate": 0.01 * m, "Total Principal": 1000.0}
        for m in range(1, 11)
    ]
    facts = report_pdf._derived_facts("lending", {"chart": chart})
    assert "Cohorts with a matured loss rate: 10 (Jan 24 to Oct 24)" in facts
    assert "first six of them: 3.5%; of the latest six: 7.5%" in facts
    assert "Oct 24 10.0%" in facts and "30.0% of these cohorts' principal" in facts
    assert report_pdf._derived_facts("lending", {"chart": chart[:3]}) == ""
    assert report_pdf._derived_facts("rental", {"chart": chart}) == ""
