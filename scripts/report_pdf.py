"""PDF report: a screenshot of every tab of the standalone HTML report
(share_html.py), each under a short explanation of what the tab shows, laid out
to the Lendable document guide (A4, cover, classification + date header,
"x / y" footer, disclaimer, copyright). The explanations are written by the
AI from each tab's on-page text and never carry a figure it was not given; when
no AI is available fixed standard descriptions are used instead.

Rendering is headless Chromium (Playwright): one pass takes the screenshots,
a second prints the composed pages, and pypdf joins the cover (no header or
footer) to the body.
"""

# ruff: noqa: E501  (verbatim legal text and long descriptions)
from __future__ import annotations

import base64
import datetime
import html
import io
import re

from PIL import Image
from pypdf import PdfReader, PdfWriter
from share_html import TITLES, _fmt_key, _label, _num, build_share_html, report_tabs

CLASSIFICATION = "Confidential"
GREEN, GREY = "#155B54", "#9E9E9E"
SHOT_WIDTH = 1000  # CSS px the report is rendered at
COMPACT_OVER, HEAD_ROWS, TAIL_ROWS = 25, 12, 3  # tables longer than this show first/last rows
MAX_BLOCKS = 12  # blocks (heading + table / chart) shown per tab
TEXT_LIMIT = 6000  # characters of a tab's text sent to the AI
TEXT_ROWS = 8  # rows of each long table listed to the AI

COPYRIGHT = "© 2025, Lendable, Inc., All rights reserved"

# Verbatim from the Lendable docs template.
DISCLAIMER = [
    (
        "Background",
        'This material is provided for information purposes only and is not a recommendation to invest in any products offered by Lendable Inc., or any other entity of the Lendable Inc. group (collectively referred to herein as "Lendable").',
    ),
    (
        "Regulatory Approvals",
        "Dynolabs Asset Management Ltd is authorized and regulated by the Financial Conduct Authority (reference number 925634). Lendable Asset Management LLC is an Exempt Reporting Adviser registered with the U.S. Securities and Exchange Commission (CRD number 309908 / SEC number 802-119775).",
    ),
    (
        "Limitations",
        "This communication is not intended to be, nor should it be construed or used as, investment, tax, accounting, legal or financial advice. Prospective investors should consult their own legal, tax (including, if applicable US federal, state, local and non-US tax consequence), accounting and financial advisors before making any investment decisions. This material is for Professional Investors only and is not suitable for retail investors. Lendable's services may not be suitable for all clients. The Offering Memorandum for a fund contains the investment objective, risks, charges and expenses and other information about a fund. Please read the Offering Memorandum, related subscription documents and all related documentation carefully before making any investment decisions. An investment in a fund entails a high degree of risk, including the risk of loss. There is no assurance that a fund's investment objective will be achieved or that investors will receive a return on their capital.",
    ),
    (
        "Reliance",
        'Past performance is not indicative of future results or a guarantee of future returns and a total loss of principal may occur. Estimated returns are provided for discussion and illustrative purposes only and are not intended to represent, nor should they be construed as representing, predictions of future rates of return. Certain information contained in this document constitutes "forward-looking statements" that are inherently unreliable and actual events or results may differ materially from those reflected or contemplated herein. Lendable does not make any representations as to the accuracy or completeness of those predictions or forward-looking statements. Any information, views and opinions expressed are as of the date hereof and are subject to change based on prevailing market and economic conditions and Lendable expressly disclaims any obligation to update or revise any statements. Performance figures are unaudited.',
    ),
    (
        "Liability",
        "Lendable accepts no liability or responsibility whatsoever for any losses that may occur in a fund (whether in contract, tort or otherwise) is or will be accepted by Lendable or by any of its directors, officers, employees or agents in relation to the accuracy or completeness of this document, any written or oral information provided by Lendable, or any data provided or generated in connection therewith.",
    ),
    (
        "Confidentiality and IP",
        "This presentation constitutes confidential information. You agree that, upon request from Lendable, all copies of the information furnished to you will be promptly returned to Lendable and that any intellectual property rights subsisting in the Information provided do not belong to you.",
    ),
    (
        "External Sources",
        "Certain information contained herein has been obtained from third-party sources. Although Lendable believes the information from such sources to be reliable, Lendable makes no representation as to its accuracy or completeness.",
    ),
    (
        "Distribution",
        "This material is not intended for general distribution and it may not be copied, quoted or referenced without Lendable's prior written consent. Recipients of this material represent that they are lawfully permitted to do so in the jurisdiction in which they are located. The distribution of this document in certain jurisdictions may be restricted by law and, accordingly, recipients of this document represent that they are able to receive this document without contravention of any unfulfilled registration requirements or other legal restrictions in the jurisdiction in which they reside or conduct business.",
    ),
    (
        "Returns",
        "MWR (IRR) is calculated over a one month period on an Actual/365 basis and then geometrically linked to calculate the return for periods greater than one month and annualized for periods greater than one year.",
    ),
    (
        "ESG and Impact disclaimer",
        "ESG and impact investments are investments made with the intention to generate positive, measurable social and environmental impact alongside financial return. Impact investments span multiple asset classes and investment structures. For example, impact investors can invest indirectly into investment funds or directly into companies and/or non-profits. Financial returns can range from below market to the market rate. Lendable makes no representation as to the performance metrics of any third-party organizations or the achievement of underlying impact goals. Where applicable, achievement or compliance with these metrics should be evaluated over the longer-term rather than any shorter time periods indicated. Any references made to ESG or non-ESG professional associations, organizations or industry standards are not an endorsement by any third party to invest with Lendable and are not indicative of future performance. Where Lendable indicates a current or pending status as to membership or signatory status to a particular ESG or Impact association, Lendable does not thereby represent or guarantee such membership or signatory status in the future.",
    ),
]

# Portfolio snapshot (Summary tab) definitions, shown at the foot of the Summary page.
SNAPSHOT_DEFINITIONS = {
    "lending": [
        ("Date Range", "From the first loan in the file to the date the data runs up to."),
        ("Loans", "Number of loans in the file."),
        ("Value of Principal Disbursed", "Total amount lent across all loans."),
        ("Total Collected", "Total cash received from borrowers so far."),
        ("Expected Interest %", "Total expected interest as a share of the total amount lent."),
        ("Expected Fee %", "Total expected fees as a share of the total amount lent."),
        ("Avg Loan Value", "Average amount lent per loan."),
        (
            "Avg Total Revenue",
            "Expected interest and fees together, as a share of the total amount lent.",
        ),
        (
            "PvD",
            "Paid versus due: how much of what was owed has been paid, for loans that have "
            "reached the end of their term.",
        ),
        (
            "Weighted Avg Term (matured)",
            "Average loan length in days, giving larger loans more weight. Loans that have "
            "reached the end of their term only.",
        ),
        (
            "APR Proxy",
            "A simple yearly rate: the product interest rate scaled up to a full year using "
            "the average loan length. No compounding.",
        ),
    ],
    "rental": [
        (
            "Date Range",
            "From the earliest contract start date to the latest one (the date the data runs up to).",
        ),
        ("Contracts", "Number of contract rows in the file."),
        (
            "Total Assets (unique)",
            "Asset records in the file, with the number of distinct assets in brackets.",
        ),
        ("Total Collected", "Total paid across every contract."),
        (
            "Average Cost per Asset",
            "Average acquisition cost of a unique asset, with each asset counted once.",
        ),
        (
            "Average Monthly Collected",
            "Total collected divided by the months from the earliest contract start to the date the data runs up to.",
        ),
        (
            "MRR",
            "Monthly recurring revenue: the monthly expected payment on every open contract.",
        ),
        (
            "Avg MRR per Active Contract",
            "Monthly recurring revenue divided by the number of open contracts.",
        ),
        (
            "Lease Tenor (m)",
            "Contract length in months, giving assets with a higher cost more weight.",
        ),
        (
            "PvD",
            "Total paid divided by the amount expected to date, across all contracts.",
        ),
        ("Utilisation Rate", "Assets with an open contract as a share of all assets."),
        ("Contracts Churned", "Closed contracts as a share of all contracts."),
        (
            "95th %ile Churn",
            "The 95th percentile of monthly cohort churn (contracts that stopped that month "
            "over contracts active that month).",
        ),
        (
            "Asset LTV",
            "Resale value after allowing for losses and currency moves, plus credit for future "
            "rental income, as a share of asset cost. No cap. Detail is on the LTV tab.",
        ),
        (
            "Net UE (Cash Flow)",
            "Return after variable costs and the cost of finance. Detail is on the UE Model tab.",
        ),
    ],
}

# Used when the AI is unavailable.
STANDARD_DESCRIPTIONS = {
    "General Inputs": "This page lists the inputs the analysis was run with, such as the data date and the minimum number of loans for a cohort to count.",
    "Summary": "This page gives the headline figures for the portfolio and a snapshot of its size and performance, with the cohort chart beneath.",
    "Data Checks": "This page lists the data-quality checks run on the uploaded file and any warnings that need a closer look before the figures are relied on.",
    "Cohorts": "This page groups loans by the month they were made and shows size, repayment and loss for each monthly cohort.",
    "LTV Analysis": "This page shows the loan-to-value inputs, the suggested advance rates under each currency scenario and the loss and currency backup behind them.",
    "Unit Economics": "This page shows the average economics of a loan and how loss, term, interest and fees have moved across cohorts.",
    "General Analysis": "This page gives a general description of the data and how it is spread over time.",
    "Performance": "This page shows how the book has performed over time.",
}

PDF_CSS = f"""
@page {{ size: A4; }}
body {{ margin: 0; background: #fff; color: #222; font: 11pt/1.45 "Proxima Nova", "Segoe UI", Arial, sans-serif; }}
h1 {{ color: {GREEN}; font-size: 20pt; margin: 0 0 10pt; page-break-after: avoid; }}
h2 {{ color: {GREEN}; font-size: 11.5pt; margin: 12pt 0 4pt; page-break-after: avoid; }}
p {{ text-align: justify; margin: 0 0 8pt; }}
.src {{ color: #777; font-size: 8.5pt; text-align: left; }}
.page {{ page-break-before: always; }}
.page:first-child {{ page-break-before: auto; }}
img.shot {{ max-height: 225mm; object-fit: contain; object-position: left top; display: block; margin: 0 0 8pt; page-break-inside: avoid; }}
.kpis {{ display: flex; flex-wrap: wrap; gap: 6pt; margin: 0 0 10pt; }}
.kpi {{ flex: 1 1 22%; min-width: 22%; border: 0.5pt solid #d9d9d9; border-top: 3pt solid {GREEN}; padding: 5pt 7pt; }}
.kl {{ font-size: 8pt; color: #666; }}
.kv {{ font-size: 13pt; font-weight: 700; color: {GREEN}; }}
ul {{ margin: 0 0 8pt 16pt; padding: 0; }}
li {{ margin-bottom: 3pt; text-align: justify; }}
.watch {{ background: #f3f3f3; border-left: 3pt solid {GREEN}; padding: 5pt 8pt; margin: 0 0 8pt; text-align: justify; }}
.blocks {{ margin-top: 6pt; }}
.defs {{ page-break-inside: avoid; margin-top: 10pt; }}
table.toc {{ width: 100%; border-collapse: collapse; font-size: 11pt; }}
table.toc td {{ padding: 5pt 4pt; border-bottom: 0.5pt solid #ddd; }}
table.toc td.pg {{ text-align: right; width: 12%; }}
table.def {{ width: 100%; border-collapse: collapse; font-size: 9.5pt; page-break-inside: auto; }}
table.def th {{ background: {GREEN}; color: #fff; text-align: left; padding: 4pt 6pt; }}
table.def td {{ padding: 4pt 6pt; vertical-align: top; border-bottom: 0.5pt solid #ddd; }}
table.def tr:nth-child(even) td {{ background: #f3f3f3; }}
.disc h2 {{ font-size: 9.5pt; margin: 6pt 0 1pt; }}
.disc p {{ font-size: 7pt; line-height: 1.25; margin-bottom: 2pt; }}
.copy {{ margin-top: 8pt; font-size: 8pt; color: #555; text-align: left; }}
"""


def _esc(v) -> str:
    return html.escape(str(v), quote=True)


def _today() -> str:
    return datetime.date.today().strftime("%d %b %y")


def _sentence(name: str) -> str:
    """Sentence case, keeping acronyms (LTV, UE) as written."""
    words = name.split()
    out = []
    for i, w in enumerate(words):
        if sum(c.isupper() for c in w) >= 2:
            out.append(w)
        elif i == 0:
            out.append(w[:1].upper() + w[1:].lower())
        else:
            out.append(w.lower())
    return " ".join(out)


def _cells(row_html: str) -> list[str]:
    return [
        html.unescape(re.sub(r"<[^>]+>", "", c)).strip()
        for c in re.findall(r"(?is)<t[dh][^>]*>(.*?)</t[dh]>", row_html)
    ]


def _as_number(text: str) -> float | None:
    t = text.replace(",", "").replace("%", "").replace(" days", "").strip()
    try:
        return float(t)
    except ValueError:
        return None


def _table_text(table_html: str) -> str:
    """A table as text for the AI. Long tables keep their first rows plus a
    deterministic min / max per numeric column, so the AI never has to guess an
    extreme from a truncated list."""
    rows = [_cells(r) for r in re.findall(r"(?is)<tr[^>]*>.*?</tr>", table_html)]
    if not rows:
        return ""
    head, body = rows[0], rows[1:]
    lines = [" | ".join(head)] + [" | ".join(r) for r in body[:TEXT_ROWS]]
    if len(body) > TEXT_ROWS:
        lines.append(f"({len(body)} rows in total; only the first {TEXT_ROWS} are listed above)")
        for j, col in enumerate(head[1:], start=1):
            vals = [(_as_number(r[j]), r[0]) for r in body if len(r) > j]
            vals = [(v, label) for v, label in vals if v is not None]
            if len(vals) >= 3:
                lo, hi = min(vals), max(vals)
                lines.append(
                    f"{col}: lowest {lo[1]} = {_shown_as(lo[0], col, body, j)}, "
                    f"highest {hi[1]} = {_shown_as(hi[0], col, body, j)}"
                )
    return "\n".join(lines)


def _shown_as(value: float, col: str, body: list[list[str]], j: int) -> str:
    """The extreme's value as the table shows it (same text, not re-formatted)."""
    for r in body:
        if len(r) > j and _as_number(r[j]) == value:
            return r[j]
    return str(value)


def _tab_text(body_html: str) -> str:
    """A tab's on-page text, for the AI: charts and tags dropped, tables
    summarised (see _table_text)."""
    t = re.sub(r"(?is)<(svg|style|script).*?</\1>", " ", body_html)
    t = re.sub(r"(?is)<table.*?</table>", lambda m: "\n" + _table_text(m.group(0)) + "\n", t)
    t = re.sub(r"(?i)</(p|h3|div|figcaption|figure)>|<br\s*/?>", "\n", t)
    t = html.unescape(re.sub(r"<[^>]+>", "", t))
    t = re.sub(r"[ \t]+", " ", t)
    t = re.sub(r"\n\s*\n+", "\n", t).strip()
    return t[:TEXT_LIMIT]


def _definitions_html(model: str) -> str:
    rows = SNAPSHOT_DEFINITIONS.get(model)
    if not rows:
        return ""
    body = "".join(f"<tr><td><b>{_esc(k)}</b></td><td>{_esc(v)}</td></tr>" for k, v in rows)
    return (
        '<div class="defs"><h2>Portfolio snapshot definitions</h2>'
        f'<table class="def"><tr><th style="width:32%">Metric</th><th>What it means</th></tr>{body}</table></div>'
    )


# Runs in the page: keep long tables to their first and last rows, then list the
# page's blocks (heading + table / chart / check + its detail) as rectangles.
_BLOCKS_JS = """
([id, compactOver, headRows, tailRows, maxBlocks]) => {
  const sec = document.getElementById(id);
  sec.querySelectorAll('.tw').forEach(w => {  // a table wider than the page is shrunk to fit
    if (w.scrollWidth > w.clientWidth + 1) w.style.zoom = (w.clientWidth / w.scrollWidth) * 0.98;
  });
  sec.querySelectorAll('tbody').forEach(tb => {
    const rows = [...tb.rows];
    if (rows.length <= compactOver) return;
    const hidden = rows.slice(headRows, rows.length - tailRows);
    hidden.forEach(r => r.style.display = 'none');
    const cols = rows[0].cells.length;
    const note = tb.insertRow(headRows);
    note.innerHTML = '<td colspan="' + cols + '" style="text-align:center;color:#777;font-style:italic">'
      + hidden.length + ' more rows not shown - the Excel export has the full table</td>';
  });
  const kids = [...sec.children];
  const blocks = [];
  for (let i = 0; i < kids.length; i++) {
    const el = kids[i], group = [el];
    const pair = el.tagName === 'H3' || el.classList.contains('chk');
    if (pair && kids[i + 1] && !(kids[i + 1].tagName === 'H3' || kids[i + 1].classList.contains('chk'))) {
      group.push(kids[++i]);
    }
    const rs = group.map(g => g.getBoundingClientRect());
    const x = Math.min(...rs.map(r => r.left)) + scrollX, y = Math.min(...rs.map(r => r.top)) + scrollY;
    const w = Math.max(...rs.map(r => r.right)) + scrollX - x, h = Math.max(...rs.map(r => r.bottom)) + scrollY - y;
    if (w > 0 && h > 0) blocks.push([x, y, w, h]);
  }
  return [blocks.slice(0, maxBlocks), Math.max(0, blocks.length - maxBlocks)];
}
"""


def _screenshots(page_html: str, tab_ids: list[str]) -> list[tuple[list[tuple[bytes, float]], int]]:
    """For each tab: (JPEG bytes of each block - heading + table, chart or check -
    and how many blocks were left out)."""
    from playwright.sync_api import sync_playwright

    shot_css = (
        "header,nav{display:none}main{padding:8px 12px}section>h2{display:none}"
        ".tw{overflow:visible}th,td{white-space:normal}"
        f"th{{position:static;background:{GREEN};color:#fff}}"
        "body{background:#fff}.card,.tw{border-color:#d9d9d9}"
    )
    out = []
    with sync_playwright() as pw:
        browser = pw.chromium.launch()
        try:
            page = browser.new_page(
                viewport={"width": SHOT_WIDTH, "height": 1200}, device_scale_factor=2
            )
            page.set_content(page_html)
            page.add_style_tag(content=shot_css)
            for tid in tab_ids:
                page.evaluate(
                    "id => document.querySelectorAll('section').forEach("
                    "s => s.classList.toggle('on', s.id === id))",
                    tid,
                )
                rects, left_out = page.evaluate(
                    _BLOCKS_JS, [tid, COMPACT_OVER, HEAD_ROWS, TAIL_ROWS, MAX_BLOCKS]
                )
                shots = []
                for x, y, w, h in rects:
                    png = page.screenshot(
                        full_page=True, clip={"x": x, "y": y, "width": w, "height": h}
                    )
                    buf = io.BytesIO()
                    Image.open(io.BytesIO(png)).convert("RGB").save(buf, "JPEG", quality=88)
                    shots.append((buf.getvalue(), min(1.0, w / (SHOT_WIDTH - 24))))
                out.append((shots, left_out))
        finally:
            browser.close()
    return out


def _explanations(model: str, tabs: list[tuple[str, str]]) -> tuple[dict[str, dict], bool]:
    """({tab: {overview, key_points, watch}}, written_by_ai). Falls back to the
    standard descriptions when the AI is unavailable."""
    texts = {name: _tab_text(body) for name, body in tabs}
    found: dict[str, dict] = {}
    try:
        from ai_client import _explain_report_tabs

        found = _explain_report_tabs(TITLES[model], texts)
    except Exception:  # no AI available must never stop the report
        found = {}
    out = {}
    for name, _ in tabs:
        out[name] = found.get(name) or {
            "overview": STANDARD_DESCRIPTIONS.get(
                name, f"This page shows the {_sentence(name)} tab of the analysis."
            ),
            "key_points": [],
            "watch": "",
        }
    return out, bool(found)


_KPIS = {
    "lending": [
        ("loans", "Loans"),
        ("principalDisbursed", "Principal disbursed"),
        ("totalCollected", "Total collected"),
        ("principalOutstanding", "Principal outstanding (assumption)"),
        ("lossRate", "Loss rate"),
        ("pctile95LossRate", "95th percentile loss rate"),
        ("productInterestRate", "Product interest rate"),
        ("pvd", "PvD"),
        ("aprProxy", "APR proxy"),
    ],
    "rental": [
        ("contractRecords", "Contracts"),
        ("uniqueAssets", "Unique assets"),
        ("totalCostOfAssets", "Total cost of assets"),
        ("mrr", "MRR"),
        ("pctile95Churn", "95th percentile churn"),
        ("mrrOverAvgCost", "MRR over average cost"),
        ("pvd", "PvD"),
        ("utilisationRate", "Utilisation rate"),
    ],
}


def _kpi_rows(model: str, response: dict) -> list[tuple[str, str]]:
    """The headline figures for the executive summary, formatted like the tabs."""
    sm = response.get("summaryMetrics") or {}
    spec = (
        _KPIS.get(model)
        or [(k, _label(k)) for k, v in sm.items() if not isinstance(v, (dict, list))][:8]
    )
    return [(name, _fmt_key(k, sm[k], unit=True)) for k, name in spec if sm.get(k) is not None]


def _derived_facts(model: str, response: dict) -> str:
    """Figures worked out here, in code, for the AI to quote (it never does
    arithmetic): how the earliest cohorts compare with the latest and where the
    losses concentrate. Lending only; empty when there are too few cohorts."""
    if model != "lending":
        return ""
    rows = [r for r in response.get("chart") or [] if _num(r.get("Loss Rate")) is not None]
    if len(rows) < 8:
        return ""
    loss = [_num(r["Loss Rate"]) for r in rows]
    first, last = sum(loss[:6]) / 6, sum(loss[-6:]) / 6
    top = sorted(rows, key=lambda r: _num(r["Loss Rate"]), reverse=True)[:3]
    principal = [_num(r.get("Total Principal")) or 0.0 for r in rows]
    share = sum(_num(r.get("Total Principal")) or 0.0 for r in top) / (sum(principal) or 1.0)
    f = lambda k, v: _fmt_key(k, v)  # noqa: E731
    return "\n".join(
        [
            f"Cohorts with a matured loss rate: {len(rows)} "
            f"({f('Cohort', rows[0]['Cohort'])} to {f('Cohort', rows[-1]['Cohort'])}).",
            f"Average loss rate of the first six of them: {f('Loss Rate', first)}; "
            f"of the latest six: {f('Loss Rate', last)}.",
            "The three highest cohort loss rates: "
            + "; ".join(f"{f('Cohort', r['Cohort'])} {f('Loss Rate', r['Loss Rate'])}" for r in top)
            + f". Together they hold {f('Loss Rate', share)} of these cohorts' principal.",
        ]
    )


def _executive(model: str, tabs: list[tuple[str, str]], response: dict) -> dict:
    """The AI's headline / findings / risks, or {} when it is unavailable."""
    texts = {name: _tab_text(body) for name, body in tabs}
    try:
        from ai_client import _executive_summary

        return _executive_summary(TITLES[model], texts, _derived_facts(model, response))
    except Exception:  # no AI available must never stop the report
        return {}


def _cover_facts(response: dict, inputs: dict | None, label: str | None) -> list[tuple[str, str]]:
    sm = response.get("summaryMetrics") or {}
    facts = []
    if label:
        facts.append(("Deal", label))
    as_at = sm.get("dataUpTo") or sm.get("dateRangeEnd")
    if as_at:
        facts.append(("Data as at", _fmt_key("date", as_at)))
    for key, name in (("loans", "Loans"), ("contractRecords", "Contracts")):
        if sm.get(key) is not None:
            facts.append((name, _fmt_key(key, sm[key])))
            break
    if (inputs or {}).get("currency"):
        facts.append(("Currency", str(inputs["currency"])))
    return facts


def _exec_page(kpis: list[tuple[str, str]], summary: dict) -> str:
    cards = "".join(
        f'<div class="kpi"><div class="kl">{_esc(k)}</div><div class="kv">{_esc(v)}</div></div>'
        for k, v in kpis
    )
    kpi_html = f'<h2>Headline figures</h2><div class="kpis">{cards}</div>' if cards else ""
    if summary:
        findings = "".join(f"<li>{_esc(x)}</li>" for x in summary["findings"])
        risks = "".join(f"<li>{_esc(x)}</li>" for x in summary["risks"])
        text = (
            f"<h2>Overview</h2><p>{_esc(summary['headline'])}</p>"
            + (f"<h2>Key findings</h2><ul>{findings}</ul>" if findings else "")
            + (f"<h2>Main risks and caveats</h2><ul>{risks}</ul>" if risks else "")
            + "<p class='src'>Summary drafted by AI from the figures in this report; review before sharing.</p>"
        )
    else:
        text = (
            "<p class='src'>The AI summary was not available for this report. "
            "The headline figures above are taken directly from the analysis.</p>"
        )
    return f'<div class="page"><h1>Executive summary</h1>{kpi_html}{text}</div>'


def _cover_html(title: str, subtitle: str, facts: list[tuple[str, str]] = ()) -> str:
    lines = "".join(f"<p class='m'><b>{_esc(k)}:</b> {_esc(v)}</p>" for k, v in facts)
    return (
        f"<html><head><meta charset='utf-8'><style>{PDF_CSS}"
        "body{padding:0}"
        # Centred on the page both ways (the cover prints with no margins).
        ".cv{box-sizing:border-box;height:290mm;display:flex;flex-direction:column;"
        "align-items:center;justify-content:center;text-align:center}"
        f".bar{{height:8mm;width:60mm;background:{GREEN};margin-bottom:14mm}}"
        f".t{{font-size:30pt;color:{GREEN};font-weight:700;margin:0 0 6mm;text-align:center}}"
        ".s{font-size:15pt;color:#444;margin:0 0 26mm;text-align:center}"
        ".m{font-size:11pt;color:#333;margin:0 0 3mm;text-align:center}"
        "</style></head><body><div class='cv'><div class='bar'></div>"
        f"<p class='t'>{_esc(title)}</p>"
        f"<p class='s'>{_esc(subtitle)}</p>"
        f"{lines}<p class='m'><b>Classification:</b> {CLASSIFICATION}</p>"
        f"<p class='m'><b>Date:</b> {_today()}</p></div></body></html>"
    )


def _toc_html(tabs: list[tuple[str, str]], pages: dict[str, int]) -> str:
    rows = "".join(
        f"<tr><td>{_esc(_sentence(n))}</td><td class='pg'>{pages.get(n, '')}</td></tr>"
        for n in ["Executive summary", *(n for n, _ in tabs)]
    )
    rows += f"<tr><td>Disclaimer</td><td class='pg'>{pages.get('Disclaimer', '')}</td></tr>"
    return (
        '<div class="page"><h1>Contents</h1><table class="toc">' + rows + "</table>"
        "<p class='src' style='margin-top:14pt'>Each page below shows one tab of the analysis as it "
        "appears in the app report, with an explanation above it. Long tables show their first and "
        "last rows only; the Excel export carries the full detail.</p></div>"
    )


def _tab_page(
    name: str, ex: dict, blocks: list[tuple[bytes, float]], left_out: int, defs: str, note: str
) -> str:
    points = "".join(f"<li>{_esc(p)}</li>" for p in ex.get("key_points") or [])
    points_html = f"<h2>Key points</h2><ul>{points}</ul>" if points else ""
    watch = ex.get("watch")
    watch_html = f'<div class="watch"><b>Points to note.</b> {_esc(watch)}</div>' if watch else ""
    imgs = "".join(
        f'<img class="shot" style="width:{ratio * 100:.1f}%" '
        f'src="data:image/jpeg;base64,{base64.b64encode(b).decode()}">'
        for b, ratio in blocks
    )
    more = (
        f'<p class="src">{left_out} further items on this tab are not shown; the Excel export '
        "carries the full detail.</p>"
        if left_out
        else ""
    )
    return (
        f'<div class="page"><h1>{_esc(_sentence(name))}</h1>'
        f"<h2>What this page shows</h2><p>{_esc(ex['overview'])}</p>{points_html}{watch_html}"
        f"<p class='src'>{_esc(note)}</p><div class='blocks'>{imgs}</div>{more}{defs}</div>"
    )


def _body_html(
    model: str,
    tabs: list[tuple[str, str]],
    shots: list[tuple[list[tuple[bytes, float]], int]],
    explain: dict[str, dict],
    by_ai: bool,
    pages: dict[str, int],
    exec_page: str = "",
) -> str:
    note = (
        "Explanation drafted by AI from the figures on this page; review before sharing."
        if by_ai
        else "Standard description (AI explanation was not available for this report)."
    )
    parts = [_toc_html(tabs, pages), exec_page]
    for (name, _), (blocks, left_out) in zip(tabs, shots):
        defs = _definitions_html(model) if name == "Summary" else ""
        parts.append(_tab_page(name, explain[name], blocks, left_out, defs, note))
    disc = "".join(f"<h2>{_esc(k)}</h2><p>{_esc(v)}</p>" for k, v in DISCLAIMER)
    parts.append(
        f'<div class="page disc"><h1>Disclaimer</h1>{disc}<p class="copy">{COPYRIGHT}</p></div>'
    )
    return f"<html><head><meta charset='utf-8'><style>{PDF_CSS}</style></head><body>{''.join(parts)}</body></html>"


def _header_footer() -> tuple[str, str]:
    style = "font-size:8px;color:#555;width:100%;padding:0 18mm;font-family:Arial,sans-serif;"
    header = (
        f'<div style="{style}display:flex;justify-content:space-between">'
        f"<span>{CLASSIFICATION}</span><span>{_today()}</span></div>"
    )
    footer = (
        f'<div style="{style}text-align:center">'
        '<span class="pageNumber"></span> / <span class="totalPages"></span></div>'
    )
    return header, footer


def _page_of_headings(body_pdf: bytes, titles: list[str]) -> dict[str, int]:
    """1-based body page where each heading starts (after the contents page)."""
    texts = [p.extract_text() or "" for p in PdfReader(io.BytesIO(body_pdf)).pages]
    found: dict[str, int] = {}
    for title in titles:
        for i, t in enumerate(texts[1:], start=2):
            if title in [ln.strip() for ln in t.splitlines()]:
                found[title] = i
                break
    return found


def build_report_pdf(
    model: str,
    response: dict,
    inputs: dict | None = None,
    ltv_calc: dict | None = None,
    label: str | None = None,
) -> tuple[bytes, bool]:
    """(pdf bytes, explanations_written_by_ai) for ``model``'s analyse response.

    Playwright starts Chromium as a subprocess, which needs Windows' Proactor
    event loop. Importing streamlit/tornado (this app does) switches the policy
    to the Selector loop, and under uvicorn that made Playwright fail with a
    bare NotImplementedError - so the Proactor policy is set just for this call."""
    import asyncio
    import sys

    if sys.platform != "win32":
        return _build_report_pdf(model, response, inputs, ltv_calc, label)
    previous = asyncio.get_event_loop_policy()
    asyncio.set_event_loop_policy(asyncio.WindowsProactorEventLoopPolicy())
    try:
        return _build_report_pdf(model, response, inputs, ltv_calc, label)
    finally:
        asyncio.set_event_loop_policy(previous)


def _build_report_pdf(
    model: str, response: dict, inputs: dict | None, ltv_calc: dict | None, label: str | None
) -> tuple[bytes, bool]:
    from concurrent.futures import ThreadPoolExecutor

    from playwright.sync_api import sync_playwright

    tabs = report_tabs(model, response, inputs, ltv_calc)
    page_html = build_share_html(model, response, inputs, ltv_calc)
    # The two AI calls run while Chromium takes the screenshots.
    with ThreadPoolExecutor(max_workers=2) as pool:
        tabs_job = pool.submit(_explanations, model, tabs)
        summary_job = pool.submit(_executive, model, tabs, response)
        shots = _screenshots(page_html, [f"t{i}" for i in range(len(tabs))])
        explain, by_ai = tabs_job.result()
        summary = summary_job.result()
    exec_page = _exec_page(_kpi_rows(model, response), summary)
    title = f"SC Analysis - {TITLES[model]}"
    cover = _cover_html(title, "Portfolio screening report", _cover_facts(response, inputs, label))
    header, footer = _header_footer()
    margins = {"top": "20mm", "bottom": "18mm", "left": "18mm", "right": "18mm"}
    headings = ["Executive summary", *(_sentence(n) for n, _ in tabs), "Disclaimer"]
    names = ["Executive summary", *(n for n, _ in tabs), "Disclaimer"]

    def print_body(page, pages: dict[str, int]) -> bytes:
        page.set_content(_body_html(model, tabs, shots, explain, by_ai, pages, exec_page))
        return page.pdf(
            format="A4",
            print_background=True,
            margin=margins,
            display_header_footer=True,
            header_template=header,
            footer_template=footer,
        )

    with sync_playwright() as pw:
        browser = pw.chromium.launch()
        try:
            page = browser.new_page()
            page.set_content(cover)
            cover_pdf = page.pdf(
                format="A4", print_background=True, margin=dict.fromkeys(margins, "0")
            )
            # Two passes: the first finds which page each heading lands on, the
            # second prints the contents page with those numbers (it is one page
            # either way, so nothing moves).
            first = print_body(page, {})
            found = _page_of_headings(first, headings)
            pages = {n: found[h] for n, h in zip(names, headings) if h in found}
            body_pdf = print_body(page, pages)
        finally:
            browser.close()
    writer = PdfWriter()
    for blob in (cover_pdf, body_pdf):
        for pg in PdfReader(io.BytesIO(blob)).pages:
            writer.add_page(pg)
    for n, h in zip(names, headings):
        if n in pages:  # bookmarks; the cover is page 0 so body page p is index p
            writer.add_outline_item(h, pages[n])
    out = io.BytesIO()
    writer.write(out)
    return out.getvalue(), by_ai
