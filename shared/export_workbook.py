"""Builds the downloadable Excel workbook for both models, mirroring each
model's own Excel template's sheet layout so the export can be re-uploaded
and auto-detected (see app.py's session-restore flow) or compared directly
against a client's original file."""

# Like app.py, this file has long lines of Excel-formula strings and
# human-readable sheet labels that can't be reflowed without changing the
# delivered content. See app.py's own top-of-file E501 note.
# ruff: noqa: E501

import io
import json
import re
from copy import copy
from datetime import datetime
from typing import Any

import pandas as pd
from openpyxl import Workbook, load_workbook
from openpyxl.chart import AreaChart, BarChart, LineChart, Reference, ScatterChart, Series
from openpyxl.chart.shapes import GraphicalProperties
from openpyxl.chart.text import RichText
from openpyxl.drawing.line import LineProperties
from openpyxl.drawing.text import (
    CharacterProperties,
    Paragraph,
    ParagraphProperties,
    RichTextProperties,
)
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter
from openpyxl.worksheet.properties import PageSetupProperties
from rental_analysis.data_input import OPTIONAL_COLUMNS, REQUIRED_COLUMNS
from template_analysis.data_questionnaire import QUESTIONS as LENDING_QUESTIONS
from template_analysis.general_analysis import describe as lending_general_analysis

EXCEL_MAX_ROWS = 1_048_576  # xlsx hard limit, rows per sheet (incl. header)


def _write_data_input_sheet(writer, data_frame, sheet_name="Data Input"):
    """Write `data_frame` to `sheet_name`, guarding against Excel's
    1,048,576-row-per-sheet limit. Real portfolios can exceed this (a
    4M-row lending tape triggered `ValueError: This sheet is too large`
    from pandas' to_excel) - when that happens, embed a note instead of the
    raw rows rather than crashing the whole export, since the aggregated
    analysis sheets (LTV/UE/Cohorts/General Analysis) are computed from the
    full dataset regardless and stay well within the limit. Returns the
    number of data rows written, or None if the sheet was too large and a
    note was written instead."""
    max_data_rows = EXCEL_MAX_ROWS - 1  # header takes row 1
    if len(data_frame) > max_data_rows:
        note_df = pd.DataFrame(
            {
                "Note": [
                    f"Data Input omitted: this dataset has {len(data_frame):,} rows, "
                    f"which exceeds Excel's {EXCEL_MAX_ROWS:,}-row-per-sheet limit. "
                    "The analysis sheets in this workbook were computed from the full "
                    "dataset; refer to the source file for the raw row-level data."
                ]
            }
        )
        note_df.to_excel(writer, sheet_name=sheet_name, index=False, header=False)
        return None
    data_frame.to_excel(writer, sheet_name=sheet_name, index=False, header=True)
    return len(data_frame)


def _write_custom_charts_sheet(writer, export_charts):
    """Shared by both export functions - identical chart-embedding logic,
    independent of which model produced the queued chart definitions."""
    if not export_charts:
        return
    cc_ws = writer.book.create_sheet("Custom Charts")
    row = 1
    for ec in export_charts:
        if ec["color_col"]:
            wide = (
                ec["data"]
                .pivot_table(
                    index=ec["x_col"], columns=ec["color_col"], values=ec["y_col"], aggfunc="first"
                )
                .reset_index()
            )
        else:
            wide = ec["data"][[ec["x_col"], ec["y_col"]]]
        header_row = row
        wide.to_excel(writer, sheet_name="Custom Charts", startrow=row - 1, index=False)
        data_start = header_row + 1
        data_end = header_row + len(wide)
        n_series_cols = len(wide.columns) - 1
        chart_map = {"Line": LineChart, "Bar": BarChart, "Area": AreaChart}
        if ec["kind"] in chart_map:
            c = chart_map[ec["kind"]]()
            c.title = ec["title"]
            c.height, c.width = 10, 20
            c.x_axis.delete = False
            c.y_axis.delete = False
            c.legend.position = "b"
            data = Reference(
                cc_ws, min_col=2, min_row=header_row, max_col=1 + n_series_cols, max_row=data_end
            )
            cats = Reference(cc_ws, min_col=1, min_row=data_start, max_row=data_end)
            c.add_data(data, titles_from_data=True)
            c.set_categories(cats)
            cc_ws.add_chart(c, f"{get_column_letter(n_series_cols + 4)}{header_row}")
        else:
            sc = ScatterChart()
            sc.title = ec["title"]
            sc.height, sc.width = 10, 20
            sc.x_axis.delete = False
            sc.y_axis.delete = False
            sc.legend.position = "b"
            sc.x_axis.title = ec["x_col"]
            sc.y_axis.title = ec["y_title"]
            xvalues = Reference(cc_ws, min_col=1, min_row=data_start, max_row=data_end)
            for col_idx in range(2, 2 + n_series_cols):
                yvalues = Reference(cc_ws, min_col=col_idx, min_row=header_row, max_row=data_end)
                series = Series(yvalues, xvalues, title_from_data=True)
                series.marker.symbol = "circle"
                series.graphicalProperties.line.noFill = True
                sc.series.append(series)
            cc_ws.add_chart(sc, f"{get_column_letter(n_series_cols + 4)}{header_row}")
        row = data_end + 3


def _write_summary_sheet(writer, rows, sheet_name="Summary"):
    """Write the app's Summary tab (both models) as a Metric/Value/How it is
    calculated sheet, mirroring app.py's Summary tab so the workbook carries
    the same headline figures the React Summary screen shows.

    `rows` is an ordered list of (label, value, note, formula). When `formula`
    is provided AND `value` is None, the metric is a derived figure whose
    arithmetic relationship to other cells in THIS workbook is exact, so a real
    Excel formula is written instead of a hardcoded number - the reviewer can
    click the cell and see how it was computed. When `value` is given it is
    written literally (engine output that isn't reproduced cell-by-cell in the
    workbook) and any `formula` text is recorded in the how-calculated column
    as documentation rather than as a live formula.

    The two are split deliberately: only emit a live formula where its
    referenced rows provably exist in the sheet, so the workbook never shows a
    #REF!/#VALUE! error next to a real metric."""
    ws = writer.book.create_sheet(sheet_name)
    ws.cell(row=1, column=1, value="Metric")
    ws.cell(row=1, column=2, value="Value")
    ws.cell(row=1, column=3, value="How it is calculated")
    r = 2
    for label, value, note, formula in rows:
        ws.cell(row=r, column=1, value=label)
        cell = ws.cell(row=r, column=2)
        if value is None and formula:
            cell.value = formula
        else:
            cell.value = value
        ws.cell(row=r, column=3, value=note or formula)
        r += 1


def _write_checks_sheet(writer, checks, sheet_name="Data Checks"):
    """Write the app's Data Checks findings (scripts/quality_checks.py output)
    as one row per check, followed by each finding's `detail` table - so the
    workbook carries the same data-quality warnings the Data Checks tab shows.
    A no-op when there are no findings (nothing useful to write)."""
    if not checks:
        return
    ws = writer.book.create_sheet(sheet_name)
    ws.cell(row=1, column=1, value="Level")
    ws.cell(row=1, column=2, value="Check ID")
    ws.cell(row=1, column=3, value="Message")
    r = 2
    for chk in checks:
        ws.cell(row=r, column=1, value=chk.get("level", ""))
        ws.cell(row=r, column=2, value=chk.get("check_id", ""))
        ws.cell(row=r, column=3, value=chk.get("message", ""))
        r += 1
        detail = chk.get("detail")
        if detail is not None and len(detail):
            if chk.get("detail_expander"):
                ws.cell(row=r, column=3, value=chk["detail_expander"])
                r += 1
            # detail rows are all dicts with the same keys - write a header
            # from the first row's keys, then one row per record.
            detail_df = detail if isinstance(detail, pd.DataFrame) else pd.DataFrame(list(detail))
            for c_idx, col in enumerate(detail_df.columns, 1):
                ws.cell(row=r, column=c_idx, value=col).font = Font(bold=True)
            r += 1
            for _, row in detail_df.iterrows():
                for c_idx, col in enumerate(detail_df.columns, 1):
                    ws.cell(row=r, column=c_idx, value=row[col])
                r += 1
            r += 1


_PCT_RE = re.compile(
    r"%|rate|loss|margin|ltv|ltgbv|deval|slippage|haircut|ratio|pvd|irr|apr|advance|finance", re.I
)
_MONEY_RE = re.compile(r"principal|interest|fee|paid|due|gbv|amount|revenue|value|size", re.I)
_TERM_RE = re.compile(r"term|days", re.I)
_MAX_FORMAT_ROWS = 250_000  # beyond this only headers/widths are styled
_FAST_STYLE_ROWS = 2_000  # beyond this, rows copy the first data row's style

# Lendable style guide (template-guide skill): green header #155B54, dark-grey
# accent #9E9E9E, Proxima Nova, 1dp numbers (interest rates 2dp), dd mon yy dates.
_GREEN, _GREY, _DARK_GREY, _FONT = "155B54", "9E9E9E", "6B6B6B", "Proxima Nova"


def _style_workbook(wb, skip=("_App Session", "Chart Data", "General Inputs")):
    """Make every sheet readable and on-brand: green header rows, grey sub-headers,
    tinted section bands, fitted widths, frozen header, consistent alignment,
    number formats chosen from the row/column label, A4 print setup with
    classification + date header and 'x / y' footer. Presentation only - no
    value is changed (empty metric values read 'n.a.')."""
    base = Font(name=_FONT, size=11)
    head_font = Font(name=_FONT, size=11, bold=True, color="FFFFFF")
    head_fill = PatternFill("solid", fgColor=_GREEN)
    sub_fill = PatternFill("solid", fgColor=_GREY)
    band_fill = PatternFill("solid", fgColor="E3EEEC")
    band_font = Font(name=_FONT, size=11, bold=True, color=_GREEN)
    note_font = Font(name=_FONT, size=10, italic=True, color="595959")
    for ws in wb.worksheets:
        if ws.title in skip or ws.max_row < 1:
            continue
        big = ws.max_row > _MAX_FORMAT_ROWS
        # A long table (Data Input: ~1M cells on a 100k-loan tape) styles its
        # first data row the normal way, then copies that row's style to every
        # row below - building a style per cell took ~80% of the export time.
        fast = not big and ws.max_row > _FAST_STYLE_ROWS
        row_style: dict[int, Any] = {}
        headers: dict[int, str] = {}
        widths: dict[int, int] = {}
        checks_sheet = ws.title == "Data Checks"
        for row in ws.iter_rows(min_row=1, max_row=ws.max_row):
            r = row[0].row
            if fast and r > 2:
                for c in row:
                    if c.value is None:
                        continue
                    if r <= 120:
                        v = c.value
                        n = 12 if (isinstance(v, str) and v.startswith("=")) else len(str(v)) + 2
                        widths[c.column] = max(widths.get(c.column, 8), min(n, 60))
                    style = row_style.get(c.column)
                    if style is not None:
                        c._style = copy(style)
                continue
            filled = [c for c in row if c.value is not None]
            if not filled:
                continue
            sub_head = (
                r > 1
                and len(filled) > 1
                and all(isinstance(c.value, str) and c.font and c.font.b for c in filled)
            )
            is_head = (
                sub_head
                or r == 1
                or (
                    len(filled) > 1
                    and all(isinstance(c.value, str) for c in filled)
                    and r < ws.max_row
                    and isinstance(
                        ws.cell(row=r + 1, column=filled[0].column).value, (int, float, datetime)
                    )
                )
            )
            metric_row = (
                not is_head
                and ws.cell(row=r, column=1).value is not None
                and ws.cell(row=r, column=2).value is None
                and ws.cell(row=r, column=3).value is not None
                and headers.get(2) == "Value"
            )
            if metric_row:  # a metric with no value (engine returned nothing)
                ws.cell(row=r, column=2, value="n.a.")
                filled = [c for c in row if c.value is not None]
            if is_head:
                headers = {c.column: str(c.value) for c in filled}
                for c in filled:
                    c.font = head_font
                    c.fill = sub_fill if sub_head else head_fill
                    c.alignment = Alignment(
                        wrap_text=True,
                        vertical="center",
                        horizontal="right" if str(c.value) == "Value" else "left",
                    )
                ws.row_dimensions[r].height = 20
            elif (
                r > 1
                and len(filled) == 1
                and filled[0].column == 1
                and isinstance(filled[0].value, str)
                and not filled[0].value.startswith("=")
            ):
                for col in range(1, 4):
                    ws.cell(row=r, column=col).fill = band_fill
                filled[0].font = band_font
                filled[0].alignment = Alignment(vertical="center")
                ws.row_dimensions[r].height = 20
            for c in filled:
                v = c.value
                if r <= 120:
                    n = 12 if (isinstance(v, str) and v.startswith("=")) else len(str(v)) + 2
                    widths[c.column] = max(widths.get(c.column, 8), min(n, 60))
                if is_head or (big and r > 1) or (c.fill.fgColor.rgb or "").endswith("E3EEEC"):
                    continue
                label = headers.get(c.column, "")
                if label == "Value" and isinstance(ws.cell(row=r, column=1).value, str):
                    label = ws.cell(row=r, column=1).value
                c.font = base
                horiz = "right" if label == "Value" or headers.get(c.column) == "Value" else None
                if checks_sheet and isinstance(v, (int, float)):
                    horiz = "left"
                c.alignment = Alignment(vertical="center", horizontal=horiz)
                if isinstance(v, bool):
                    continue
                if isinstance(v, datetime):
                    c.number_format = "mmm yy" if "cohort" in label.lower() else "dd mmm yy"
                elif isinstance(v, (int, float)):
                    if _PCT_RE.search(label) and abs(v) <= 10:
                        c.number_format = "0.00%" if "interest" in label.lower() else "0.0%"
                    elif _TERM_RE.search(label):
                        c.number_format = "#,##0.0"
                    elif isinstance(v, int) and not _MONEY_RE.search(label):
                        c.number_format = "#,##0"
                    else:
                        c.number_format = "#,##0.0"
                elif isinstance(v, str) and headers.get(c.column) == "How it is calculated":
                    c.font = note_font
                    c.alignment = Alignment(wrap_text=True, vertical="center")
                elif isinstance(v, str) and len(v) > 60 and not v.startswith("="):
                    c.alignment = Alignment(wrap_text=True, vertical="center")
            if fast and r == 2:
                row_style = {c.column: c._style for c in row if c.value is not None}
        for col, w in widths.items():
            ws.column_dimensions[get_column_letter(col)].width = w
        ws.freeze_panes = "A2"
        ws.sheet_properties.tabColor = _GREEN
        ws.page_setup.paperSize = 9  # A4
        ws.page_setup.orientation = "landscape"
        ws.page_setup.fitToWidth, ws.page_setup.fitToHeight = 1, 0
        ws.sheet_properties.pageSetUpPr = PageSetupProperties(fitToPage=True)
        ws.oddHeader.left.text = "Confidential"
        ws.oddHeader.right.text = "&D"
        ws.oddFooter.center.text = "&P / &N"


_APP_ORDER = [
    "Summary",
    "Data Checks",
    "Data Input",
    "Cohorts",
    "LTV Analysis",
    "Unit Economics",
    "UE Model",
    "Custom Visualizations",
    "AskAI Chat History",
    "General Inputs",
    "_App Session",
]
# The Unit Economics Overview cards: (app label, ue_data key, kind, hint)
_UE_CARDS = [
    (
        "Average Expected Term (days)",
        "Average Expected Term",
        "term",
        "Principal-weighted average loan term, in days.",
    ),
    (
        "Average Loss",
        "Average Loss",
        "pct",
        "The average share of the money owed that was not repaid, across cohorts whose loans have reached the end of their term.",
    ),
    (
        "Loss Rate Proxy (1-PvD)",
        "Loss Rate Proxy (1-PvD)",
        "pct",
        "The share of money owed that was not paid, taken from the paid-versus-due ratio.",
    ),
    (
        "Average Principal Amount",
        "Average Principal Amount",
        "num",
        "Average principal loaned per loan record.",
    ),
    ("Average Fee %", "Average Fee %", "pct", "Expected fees as a share of total principal."),
    (
        "Average Product Interest Rate",
        "Average Interest %",
        "pct",
        "Expected interest as a share of total principal.",
    ),
    (
        "Sense-check Margin",
        "Sense-check Margin",
        "pct",
        "Fees and interest together, used as a sanity check on the product economics.",
    ),
]
_CHART_GREY = "6B6B6B"
_LEGEND = {
    "Loss Rate": "Loss rate",
    "Weighted Avg Term": "Average term (days)",
    "Interest %": "Interest rate",
    "Fee %": "Fee rate",
}


def _light_grid(axis):
    axis.majorGridlines.spPr = GraphicalProperties(ln=LineProperties(solidFill="E3E6EA", w=6350))


def _polish(chart, x_title, y_title, y_fmt, n_cats):
    """openpyxl >= 3.1 writes axes hidden unless told otherwise (the reason
    earlier exports showed bare lines). Show both axes, light grid, number
    formats, rotated + thinned cohort labels, legend underneath. Axis titles
    are left off on purpose - units live in the chart title / number format and
    the titles collided with the tick labels."""
    chart.x_axis.delete = False
    chart.y_axis.delete = False
    chart.y_axis.numFmt = y_fmt
    chart.y_axis.number_format = y_fmt
    _light_grid(chart.y_axis)
    chart.x_axis.tickLblPos = "low"  # keep labels under the plot when values go negative
    chart.x_axis.tickLblSkip = max(1, n_cats // 14)
    chart.x_axis.txPr = RichText(
        bodyPr=RichTextProperties(rot=-2700000, vert="horz"),
        p=[
            Paragraph(
                pPr=ParagraphProperties(defRPr=CharacterProperties(sz=800)),
                endParaRPr=CharacterProperties(),
            )
        ],
    )
    chart.title.overlay = False
    chart.legend.position = "t"
    chart.legend.overlay = False
    chart.varyColors = False
    chart.roundedCorners = False


def _cohort_chart(
    ws, title, cat_col, series, first, last, hdr, anchor, pct=True, data_ws=None, y_title=None
):
    """Native line chart over a cohort table (on `data_ws`, default `ws`),
    placed on `ws`. `series` is [(column, hex colour, dashed)]; the dashed grey
    ones are the app's flat Avg / 95th %ile reference lines."""
    src = data_ws or ws
    chart = LineChart()
    chart.title = title
    chart.height, chart.width = 9.5, 18
    for col, colour, dashed in series:
        chart.add_data(
            Reference(src, min_col=col, min_row=hdr, max_row=last), titles_from_data=True
        )
        sr = chart.series[-1]
        sr.graphicalProperties.line.solidFill = colour
        sr.smooth = False
        if dashed:
            sr.marker.symbol = "none"
            sr.graphicalProperties.line.dashStyle = "dash"
            sr.graphicalProperties.line.width = 15000
        else:
            sr.marker.symbol = "circle"
            sr.marker.size = 4
            sr.marker.graphicalProperties.solidFill = colour
            sr.marker.graphicalProperties.line.solidFill = colour
            sr.graphicalProperties.line.width = 22000
    chart.set_categories(Reference(src, min_col=cat_col, min_row=first, max_row=last))
    _polish(chart, "Cohort", y_title or title, "0.0%" if pct else "#,##0", last - first + 1)
    ws.add_chart(chart, anchor)


def _chart_data_sheet(wb):
    """Hidden sheet that holds the numbers behind the charts, so they don't
    clutter the app-style tabs."""
    return wb["Chart Data"] if "Chart Data" in wb.sheetnames else wb.create_sheet("Chart Data")


def _label(cohort):
    # Loans with a blank disbursement date form a NaT cohort; NaT has a
    # strftime that raises, which crashed the whole export.
    if pd.isna(cohort):
        return "No date"
    return cohort.strftime("%b %y") if hasattr(cohort, "strftime") else str(cohort)[:7]


def _num_or_none(v):
    return None if v is None or pd.isna(v) else float(v)


def _write_app_ue_sheet(wb, ue_data, chart_df):
    """'Unit Economics' sheet laid out like the app's Overview sub-tab: the
    metric cards, then the four per-cohort charts (2x2) with their Avg lines.
    The cohort numbers the charts plot live on the hidden 'Chart Data' sheet."""
    ws = wb.create_sheet("Unit Economics")
    for i, h in enumerate(["Metric", "Value", "How it is calculated"], 1):
        ws.cell(row=1, column=i, value=h)
    for r, (label, key, kind, hint) in enumerate(_UE_CARDS, start=2):
        ws.cell(row=r, column=1, value=label)
        c = ws.cell(row=r, column=2, value=_num_or_none(ue_data.get(key)))
        c.number_format = {"pct": "0.0%", "term": "#,##0.0", "num": "#,##0"}[kind]
        ws.cell(row=r, column=3, value=hint)
    if chart_df is None or chart_df.empty:
        return
    cd = _chart_data_sheet(wb)
    c0 = 8  # Summary's chart data takes columns A-E
    cd.cell(row=1, column=c0, value="Cohort")
    n = len(chart_df)
    for i, cohort in enumerate(chart_df["Cohort"], start=1):
        cd.cell(row=1 + i, column=c0, value=_label(cohort))
    specs = [
        ("Loss per Cohort", "Loss Rate", "Average Loss", "155B54", True, "Loss rate"),
        (
            "Average Term per Cohort (days)",
            "Weighted Avg Term",
            "Average Expected Term",
            "3A9D8F",
            False,
            "Days",
        ),
        (
            "Average Product Interest Rate per Cohort",
            "Interest %",
            "Average Interest %",
            "E9A23B",
            True,
            "Interest % of principal",
        ),
        (
            "Average Fee Percent per Cohort",
            "Fee %",
            "Average Fee %",
            "4A6572",
            True,
            "Fee % of principal",
        ),
    ]
    top = 2 + len(_UE_CARDS) + 1
    for j, (title, col, avg_key, colour, pct, y_title) in enumerate(specs):
        vc, ac = c0 + 1 + 2 * j, c0 + 2 + 2 * j
        cd.cell(row=1, column=vc, value=_LEGEND.get(col, col))
        cd.cell(
            row=1, column=ac, value=f"Portfolio average: {_num_label(ue_data.get(avg_key), pct)}"
        )
        avg = _num_or_none(ue_data.get(avg_key))
        for i, v in enumerate(chart_df[col], start=1):
            cd.cell(row=1 + i, column=vc, value=_num_or_none(v))
            cd.cell(row=1 + i, column=ac, value=avg)
        anchor = f"{'A' if j % 2 == 0 else 'H'}{top + (j // 2) * 21}"
        _cohort_chart(
            ws,
            title,
            c0,
            [(vc, colour, False), (ac, _CHART_GREY, True)],
            2,
            1 + n,
            1,
            anchor,
            pct=pct,
            data_ws=cd,
            y_title=y_title,
        )


def _num_label(v, pct):
    v = _num_or_none(v)
    if v is None:
        return ""
    return f"{v * 100:.1f}%" if pct else f"{v:,.0f}"


def _to_app_layout(wb, ue_data, chart_df, cohorts):
    """Reshape the lending workbook to the app's tabs: one sheet per tab and
    sub-tab (Summary, Data Checks, Data Input, Cohorts, LTV Analysis, Unit
    Economics, UE Model, Custom Visualizations). Engine-only sheets are
    dropped; 'General Inputs' stays but hidden because Data Input's formulas
    read it."""
    names = wb.sheetnames
    for n in (
        "Data Questionnaire",
        "Cohorts for X or more loans",
        "General Analysis",
        "Unit Economics Analysis",
    ):
        if n in names:
            del wb[n]
    if "LTV Calculator" in names:  # the app's LTV Analysis tab IS the calculator
        if "LTV Analysis" in names:
            del wb["LTV Analysis"]
        wb["LTV Calculator"].title = "LTV Analysis"
    if "Custom Charts" in names:
        wb["Custom Charts"].title = "Custom Visualizations"
    _write_app_ue_sheet(wb, ue_data, chart_df)
    if "Cohorts" in wb.sheetnames and "Loss Rate" in cohorts.columns and len(cohorts):
        col = list(cohorts.columns).index("Loss Rate") + 1
        _cohort_chart(
            wb["Cohorts"],
            "Loss Rate by Cohort",
            1,
            [(col, "155B54", False)],
            2,
            len(cohorts) + 1,
            1,
            f"{get_column_letter(len(cohorts.columns) + 2)}2",
        )
    for n in ("General Inputs", "Chart Data"):
        if n in wb.sheetnames:
            wb[n].sheet_state = "hidden"
    for n in ("Summary", "LTV Analysis", "Unit Economics", "UE Model"):
        if n in wb.sheetnames:
            wb[n].sheet_view.showGridLines = False


def _write_derived_data_input(dws, derived_data, n_rows):
    """Put AI/user-derived columns on 'Data Input' as live Excel formulas.

    ``derived_data`` = {"frame": source columns (computed values, one row per
    Data Input row), "columns": [{"name", "formula", "fields"}], "field_of_src":
    {source column: template field}}. A derived column mapped to a template
    field overwrites that field's column; an unmapped one is appended. Source
    columns the formula needs that aren't already on the sheet are appended as
    values. A formula Excel can't mirror falls back to static computed values."""
    from web_api.derive_columns import FormulaError, _collect_cols, _parse_formula, excel_formula

    frame = derived_data["frame"]
    cols = {dws.cell(row=1, column=c).value: c for c in range(1, dws.max_column + 1)}
    letters = {}  # name a formula can use -> column letter

    def add_column(header, values):
        c = dws.max_column + 1
        dws.cell(row=1, column=c, value=header)
        for r, v in enumerate(values, start=2):
            dws.cell(row=r, column=c, value=None if pd.isna(v) else v)
        cols[header] = c
        return c

    for src, field in derived_data["field_of_src"].items():
        if field in cols:
            letters[src] = get_column_letter(cols[field])
    for d in derived_data["columns"]:
        name = d["name"]
        try:
            for ref in _collect_cols(_parse_formula(d["formula"])):
                if ref not in letters and ref in frame.columns:
                    header = f"{ref} (source)" if ref in cols else ref
                    letters[ref] = get_column_letter(add_column(header, frame[ref].tolist()))
            template, is_date = excel_formula(
                d["formula"],
                lambda n: f"{letters[n]}{{r}}",
                lambda n: f"${letters[n]}:${letters[n]}",
            )
        except (FormulaError, KeyError):
            template = None
        targets = [cols[f] for f in d["fields"] if f in cols]
        if not targets:
            targets = [
                add_column(name if name not in cols else f"{name} (derived)", [None] * n_rows)
            ]
        for c in targets:
            for r in range(2, n_rows + 2):
                cell = dws.cell(row=r, column=c)
                if template is None:
                    v = frame[name].iloc[r - 2]
                    cell.value = None if pd.isna(v) else v
                else:
                    cell.value = template.replace("{r}", str(r))
                    if is_date:
                        cell.number_format = "yyyy-mm-dd"
        letters[name] = get_column_letter(targets[0])


_UE_SEG_INPUTS = "UE Inputs by Country"
_UE_SEG_SUMMARY = "UE by Country-Product"
# (header, payload key for the large-tape value fallback, number format)
_UE_SEG_AGG = [
    ("Loans", "nTotal", "#,##0"),
    ("Matured loans", "nMatured", "#,##0"),
    ("Principal", "principal", "#,##0"),
    ("Expected interest", "revenue", "#,##0"),
    ("Total due", "totalDue", "#,##0"),
    ("Total paid", "totalPaid", "#,##0"),
    ("Matured principal", "maturedPrincipal", "#,##0"),
    ("Matured interest", "maturedRevenue", "#,##0"),
    ("Matured fee", "maturedOriginationIncome", "#,##0"),
    ("Matured paid", "maturedPaid", "#,##0"),
    ("Principal outstanding", "principalOutstanding", "#,##0"),
]


def _ue_segment_key(s: pd.Series) -> pd.Series:
    """Country/Product as _ue_by_segment groups them (stripped, blank shown
    as '(blank)'), so a SUMIFS criterion matches the app's group exactly."""
    return s.astype("string").str.strip().fillna("(blank)")


def _ue_segment_total(segments) -> dict:
    """Every group added up into one 'Total' row: sums, with the averaged
    figures re-weighted (term by principal, matured term by matured principal)."""

    def tot(k):
        return sum(x.get(k) or 0 for x in segments)

    def wavg(k, w):
        den = tot(w)
        return sum((x.get(k) or 0) * (x.get(w) or 0) for x in segments) / den if den else None

    return {
        "country": "Total",
        "product": "All products",
        **{k: tot(k) for _, k, _ in _UE_SEG_AGG},
        "averageExpectedTerm": wavg("averageExpectedTerm", "principal"),
        "maturedTermM": wavg("maturedTermM", "maturedPrincipal"),
    }


def _write_ue_segment_sheets(wb, segments, seg_inputs, di) -> list[str]:
    """UE by Country & Product, all formulas: an inputs tab (the only typed
    values), one 'UE - <country>' tab per country with a row per product
    (totals by SUMIFS over Data Input, then the UE Model's maths and an IRR()
    cash-flow block, ported from web_api.core._ue_model_metrics), a one-row
    'UE - Total' tab for the whole book (costs weighted by matured principal)
    and a summary tab linking to them, Total last.
    `di` = Data Input column letters + last row, or None when Data Input was
    too large to write (totals then go in as values). Returns the sheet names."""
    seg_inputs = seg_inputs or {}
    countries = list(dict.fromkeys(s["country"] for s in segments))
    per = seg_inputs.get("countries") or {}
    pct = "0.00%"

    # ---- Inputs ----
    ws_in = wb.create_sheet(_UE_SEG_INPUTS)
    heads = [
        "Country",
        "Upfront variable costs (% of matured GBV)",
        "Ongoing variable costs (% of matured GBV)",
        "Financing cost (% p.a.)",
        "Facility fee (% p.a.)",
        "Hedge cost (% p.a.)",
        "Cost of Finance (% p.a.)",
    ]
    for j, h in enumerate(heads, 1):
        ws_in.cell(row=1, column=j, value=h)
    keys = [
        "upfrontCostPct",
        "ongoingCostPct",
        "financingCostPct",
        "facilityFeePct",
        "hedgeCostPct",
    ]
    ws_in.cell(row=1, column=8, value="Matured principal (Total weight)")
    for i, c in enumerate(countries, 2):
        vals = per.get(c) or {}
        ws_in.cell(row=i, column=1, value=c)
        for j, k in enumerate(keys, 2):
            ws_in.cell(row=i, column=j, value=float(vals.get(k) or 0)).number_format = pct
        ws_in.cell(row=i, column=7, value=f"=D{i}+E{i}+F{i}").number_format = pct
        if di:
            n = di["last"]
            ws_in.cell(
                row=i,
                column=8,
                value=f"=SUMIFS('Data Input'!${di['principal']}$2:${di['principal']}${n},"
                f"'Data Input'!${di['country']}$2:${di['country']}${n},A{i},"
                f"'Data Input'!${di['matured']}$2:${di['matured']}${n},TRUE)",
            )
        else:
            ws_in.cell(
                row=i,
                column=8,
                value=sum(x.get("maturedPrincipal") or 0 for x in segments if x["country"] == c),
            )
        ws_in.cell(row=i, column=8).number_format = "#,##0"
    # The Total row's costs: each country's, weighted by its matured principal
    # (the base the costs are charged on).
    tot_in = len(countries) + 2
    ws_in.cell(row=tot_in, column=1, value="Total")
    w = f"$H$2:$H${tot_in - 1}"
    for j in range(2, 7):
        lt = get_column_letter(j)
        ws_in.cell(
            row=tot_in,
            column=j,
            value=f"=IFERROR(SUMPRODUCT({lt}2:{lt}{tot_in - 1},{w})/SUM({w}),0)",
        ).number_format = pct
    ws_in.cell(row=tot_in, column=7, value=f"=D{tot_in}+E{tot_in}+F{tot_in}").number_format = pct
    ws_in.cell(row=tot_in, column=8, value=f"=SUM({w})").number_format = "#,##0"
    last_in = tot_in
    s = last_in + 2
    ws_in.cell(row=s, column=1, value="Settings (apply to every group)")
    ws_in.cell(row=s + 1, column=1, value="Loss rate used (Actual / Proxy / Input)")
    ws_in.cell(row=s + 1, column=2, value=seg_inputs.get("lossChoice") or "Actual")
    ws_in.cell(row=s + 2, column=1, value="Loss rate input (used when Input)")
    ws_in.cell(
        row=s + 2, column=2, value=float(seg_inputs.get("lossInputPct") or 0) / 100
    ).number_format = pct
    ws_in.cell(row=s + 3, column=1, value="Minimum matured loans per group")
    ws_in.cell(row=s + 3, column=2, value=int(seg_inputs.get("minMatured") or 50))
    from openpyxl.worksheet.datavalidation import DataValidation

    dv = DataValidation(type="list", formula1='"Actual,Proxy,Input"', allow_blank=False)
    ws_in.add_data_validation(dv)
    dv.add(f"B{s + 1}")
    choice, loss_in, min_m = (f"'{_UE_SEG_INPUTS}'!$B${s + k}" for k in (1, 2, 3))
    rng = f"'{_UE_SEG_INPUTS}'!$A$2:$A${last_in}"

    def inp(col: str, r: int) -> str:
        return f"INDEX('{_UE_SEG_INPUTS}'!${col}$2:${col}${last_in},MATCH($A{r},{rng},0))"

    # ---- One tab per country ----
    max_n = max([round(x["maturedTermM"]) for x in segments if x.get("maturedTermM")] or [0]) + 3
    n_cf = max(24, max_n + 6)
    heads = (
        ["Country", "Product"]
        + [h for h, _, _ in _UE_SEG_AGG]
        + [
            "Matured owed",
            "Avg term (months)",
            "Matured term (months)",
            "Actual loss rate",
            "Loss rate used",
            "Loss % (of principal)",
            "Product interest rate",
            "Estimated APR",
            "Income (net losses)",
            "Variable costs",
            "Product contribution",
            "Cost of Finance (% p.a.)",
            "Cost of Finance (over loan life)",
            "Periods (months)",
            "Gross IRR",
            "Net IRR",
            "Flag",
        ]
        + [f"CF {k}" for k in range(n_cf + 1)]
    )
    col = {h: get_column_letter(j) for j, h in enumerate(heads, 1)}
    names, links = [], []
    total = _ue_segment_total(segments)
    groups = [(c, [x for x in segments if x["country"] == c]) for c in countries]
    for c, rows in [*groups, ("Total", [total])]:
        name = f"UE - {c}"[:31]
        for bad in "[]:*?/\\":
            name = name.replace(bad, "-")
        names.append(name)
        ws = wb.create_sheet(name)
        for j, h in enumerate(heads, 1):
            ws.cell(row=1, column=j, value=h)
        for r, x in enumerate(rows, 2):
            links.append((name, r))
            ws.cell(row=r, column=1, value=c)
            ws.cell(row=r, column=2, value=x["product"] or "All products")
            if di:
                d, n = "'Data Input'", di["last"]

                def rg(letter):
                    return f"{d}!${letter}$2:${letter}${n}"

                # The Total row counts every loan (each has a Country value).
                crit = (
                    f'{rg(di["country"])},"<>"'
                    if c == "Total"
                    else f"{rg(di['country'])},$A{r},{rg(di['product'])},$B{r}"
                )
                mat = f",{rg(di['matured'])},TRUE"
                aggs = [
                    f"=COUNTIFS({crit})",
                    f"=COUNTIFS({crit}{mat})",
                    f"=SUMIFS({rg(di['principal'])},{crit})",
                    f"=SUMIFS({rg(di['interest'])},{crit})",
                    f"=SUMIFS({rg(di['due'])},{crit})",
                    f"=SUMIFS({rg(di['paid'])},{crit})",
                    f"=SUMIFS({rg(di['principal'])},{crit}{mat})",
                    f"=SUMIFS({rg(di['interest'])},{crit}{mat})",
                    f"=SUMIFS({rg(di['fee'])},{crit}{mat})",
                    f"=SUMIFS({rg(di['paid'])},{crit}{mat})",
                    f"=SUMIFS({rg(di['po'])},{crit})",
                ]
                term_all = (
                    f'=IFERROR(SUMIFS({rg(di["tp"])},{crit})/{col["Principal"]}{r}/30.4375,"")'
                )
                term_mat = f'=IFERROR(SUMIFS({rg(di["tp"])},{crit}{mat})/{col["Matured principal"]}{r}/30.4375,"")'
            else:
                aggs = [x.get(k) for _, k, _ in _UE_SEG_AGG]
                term_all = (
                    (x.get("averageExpectedTerm") or 0) / 30.4375
                    if x.get("averageExpectedTerm")
                    else None
                )
                term_mat = x.get("maturedTermM")
            for (h, _, fmt), v in zip(_UE_SEG_AGG, aggs):
                ws[f"{col[h]}{r}"] = v
                ws[f"{col[h]}{r}"].number_format = fmt
            ref = {h: f"{col[h]}{r}" for h in col}
            f = {
                "Matured owed": f"={ref['Matured principal']}+{ref['Matured interest']}+{ref['Matured fee']}",
                "Avg term (months)": term_all,
                "Matured term (months)": term_mat,
                "Actual loss rate": f'=IFERROR(({ref["Matured owed"]}-{ref["Matured paid"]})/{ref["Matured owed"]},"")',
                "Loss rate used": f'=IF({choice}="Proxy",IFERROR(1-{ref["Total paid"]}/{ref["Total due"]},""),IF({choice}="Input",{loss_in},{ref["Actual loss rate"]}))',
                "Loss % (of principal)": f'=IFERROR({ref["Loss rate used"]}*{ref["Matured owed"]}/{ref["Principal"]},"")',
                "Product interest rate": f'=IFERROR({ref["Expected interest"]}/{ref["Principal"]},"")',
                "Estimated APR": f'=IFERROR({ref["Product interest rate"]}/{ref["Avg term (months)"]}*12*2,"")',
                "Income (net losses)": f'=IFERROR(({ref["Matured interest"]}+{ref["Matured fee"]}-{ref["Loss rate used"]}*{ref["Matured owed"]})/{ref["Matured principal"]},"")',
                "Variable costs": f"={inp('B', r)}+{inp('C', r)}",
                "Product contribution": f'=IFERROR({ref["Income (net losses)"]}-{ref["Variable costs"]},"")',
                "Cost of Finance (% p.a.)": f"={inp('G', r)}",
                "Cost of Finance (over loan life)": f'=IFERROR({ref["Cost of Finance (% p.a.)"]}*{ref["Matured term (months)"]}/12,"")',
                "Periods (months)": f'=IFERROR(ROUND({ref["Matured term (months)"]},0)+3,"")',
            }
            cf0, cfl = col["CF 0"], col[f"CF {n_cf}"]
            f["Gross IRR"] = (
                f'=IF({ref["Matured loans"]}<{min_m},"—",IFERROR((1+IRR({cf0}{r}:{cfl}{r}))^12-1,"n/a"))'
            )
            f["Net IRR"] = (
                f"=IF(ISNUMBER({ref['Gross IRR']}),{ref['Gross IRR']}-{ref['Cost of Finance (% p.a.)']},{ref['Gross IRR']})"
            )
            f["Flag"] = f'=IF({ref["Matured loans"]}<{min_m},"Too few matured loans","")'
            for h, v in f.items():
                ws[ref[h]] = v
                ws[ref[h]].number_format = (
                    "#,##0" if h == "Matured owed" else ("#,##0.0" if "months" in h else pct)
                )
            # Cash flows of one average matured loan, as the UE Model: month 0
            # = -principal + fee - upfront cost; months 1..N = owed/N x (1 - loss)
            # - ongoing cost/N; months past N blank so IRR() skips them.
            p = f"({ref['Matured principal']}/{ref['Matured loans']})"
            fee = f"({ref['Matured fee']}/{ref['Matured loans']})"
            gbv = f"({ref['Matured owed']}/{ref['Matured loans']})"
            per_n = ref["Periods (months)"]
            ws[f"{cf0}{r}"] = f'=IFERROR(-{p}+{fee}-{inp("B", r)}*{p},"")'
            for k in range(1, n_cf + 1):
                ws[f"{col[f'CF {k}']}{r}"] = (
                    f'=IFERROR(IF({k}<={per_n},{gbv}/{per_n}*(1-{ref["Loss rate used"]})-{inp("C", r)}*{p}/{per_n},""),"")'
                )
        if not di:
            ws.cell(
                row=len(rows) + 3,
                column=1,
                value="Data Input was too large for Excel, so the totals (Loans to Principal outstanding) are values; everything after them is a formula.",
            )

    # ---- Summary ----
    ws_s = wb.create_sheet(_UE_SEG_SUMMARY)
    show = [
        "Country",
        "Product",
        "Loans",
        "Matured loans",
        "Loss % (of principal)",
        "Income (net losses)",
        "Variable costs",
        "Principal outstanding",
        "Cost of Finance (% p.a.)",
        "Gross IRR",
        "Net IRR",
        "Flag",
    ]
    for j, h in enumerate(show, 1):
        ws_s.cell(row=1, column=j, value=h)
    for i, (name, r) in enumerate(links, 2):
        for j, h in enumerate(show, 1):
            cell = ws_s.cell(row=i, column=j, value=f"='{name}'!{col[h]}{r}")
            cell.number_format = (
                "#,##0" if h in ("Loans", "Matured loans", "Principal outstanding") else pct
            )
    return [_UE_SEG_INPUTS, _UE_SEG_SUMMARY, *names]


def _build_lending_export_workbook(
    df,
    cohorts,
    filtered,
    days_after_term,
    min_loans_per_cohort,
    ltv_data,
    ue_data,
    lending_chart_data,
    export_charts,
    term_supplied=False,
    mapping=None,
    currency=None,
    extraction_date=None,
    exclude_rule=None,
    active_status_values=None,
    summary_metrics=None,
    ltv_calculator=None,
    ue_model=None,
    checks=None,
    derived_data=None,
    summary_cohorts=None,
    app_layout=False,
    ue_segments=None,
    ue_segment_inputs=None,
):
    """Cached on its inputs so it's only rebuilt when the analysis or queued
    custom charts actually change, rather than on every Streamlit rerun (e.g.
    toggling an unrelated checkbox) -- at scale (hundreds of thousands of
    rows) rebuilding this from scratch every rerun took 45-60+ seconds."""
    raw_cols = [
        "Loan ID",
        "Disbursement Date",
        "Expected Completion Date",
        "Principal Value",
        "Expected Interest",
        "Expected Fee",
        "Total Due",
        "Total Paid",
    ]
    if term_supplied:
        raw_cols.append("Term (days)")
    # Positional, not index-aligned: a Country/Product-filtered df keeps gaps in
    # its index, and aligning it with the [None]*n filler for a missing column
    # stretched Data Input with a blank row per filtered-out loan.
    data_frame = pd.DataFrame(
        {col: df[col].to_numpy() if col in df else [None] * len(df) for col in raw_cols}
    )
    orig_source = cohorts[["Cohort", "Total Principal"]].dropna()

    buf = io.BytesIO()
    with pd.ExcelWriter(buf, engine="openpyxl") as writer:
        gs = writer.book.create_sheet("General Inputs", 0)
        for r, label, val, note in [
            (2, "Inputs", None, None),
            (
                3,
                "Date of extraction",
                "=MAX('Data Input'!B:B)",
                "Defaults to most recent disbursement date",
            ),
            (
                4,
                "Days after term",
                days_after_term,
                "Ignore any loans for loss rates that are less than this number of days after term",
            ),
            (
                5,
                "Minimum loans per cohort",
                min_loans_per_cohort,
                "Ignore any cohorts for loss rates that are less than this number of loans",
            ),
        ]:
            if label:
                gs.cell(row=r, column=2, value=label)
            if val is not None:
                gs.cell(row=r, column=3, value=val)
            if note:
                gs.cell(row=r, column=4, value=note)

        q_df = pd.DataFrame(
            [(i, q) for i, q in enumerate(LENDING_QUESTIONS, 1)], columns=["#", "Question"]
        )
        q_df.to_excel(writer, sheet_name="Data Questionnaire", index=False)

        written_rows = _write_data_input_sheet(writer, data_frame)
        dws = writer.sheets["Data Input"]
        seg_di = None  # Data Input columns for the UE by Country & Product SUMIFS
        if written_rows is not None:
            # "Term (days)" is column 9 (real supplied values, already written by
            # to_excel above) when term_supplied, otherwise it's derived here as a
            # formula in column 11 same as the other computed columns - shift
            # Reached T+3?/Cohort's column to match.
            matured_col, cohort_col = (10, 11) if term_supplied else (9, 10)
            dws.cell(row=1, column=matured_col, value="Reached T+3?")
            dws.cell(row=1, column=cohort_col, value="Cohort")
            if not term_supplied:
                dws.cell(row=1, column=11, value="Term (days)")
            for r in range(2, max(written_rows, 1) + 2):
                dws.cell(
                    row=r, column=matured_col
                ).value = (
                    f"=IF(ISBLANK(C{r}),\"\",(C{r}+'General Inputs'!$C$4)<='General Inputs'!$C$3)"
                )
                dws.cell(
                    row=r, column=cohort_col
                ).value = f'=IF(ISBLANK(B{r}),"",DATE(YEAR(B{r}),MONTH(B{r}),1))'
                if not term_supplied:
                    dws.cell(
                        row=r, column=11
                    ).value = f'=IF(OR(ISBLANK(B{r}),ISBLANK(C{r})),"",C{r}-B{r})'
            if derived_data:
                _write_derived_data_input(dws, derived_data, written_rows)
            if ue_segments:
                # Country / Product (grouped as the app groups them) and term x
                # principal, so the UE by Country & Product tabs can SUMIFS.
                term_col = 9 if term_supplied else 11
                first = dws.max_column + 1
                seg_di = {
                    "last": written_rows + 1,
                    "principal": "D",
                    "interest": "E",
                    "fee": "F",
                    "due": "G",
                    "paid": "H",
                    "matured": get_column_letter(matured_col),
                    "country": get_column_letter(first),
                    "product": get_column_letter(first + 1),
                    "tp": get_column_letter(first + 2),
                    "po": get_column_letter(first + 3),
                }
                for j, (head, s) in enumerate((("Country", "Country"), ("Product", "Product"))):
                    dws.cell(row=1, column=first + j, value=head)
                    vals = (
                        _ue_segment_key(df[s])
                        if s in df.columns
                        else pd.Series("All", index=df.index)
                    ).tolist()
                    for r, v in enumerate(vals, 2):
                        dws.cell(row=r, column=first + j, value=v)
                dws.cell(row=1, column=first + 2, value="Term x Principal")
                t = get_column_letter(term_col)
                for r in range(2, written_rows + 2):
                    dws.cell(row=r, column=first + 2, value=f"=IFERROR({t}{r}*D{r},0)")
                # Principal outstanding per loan, as the Summary page (values:
                # the pro-rata estimate or the tape's own balance; 0 once matured).
                from summary_metrics import principal_outstanding_by_loan

                po = principal_outstanding_by_loan(df).where(~df["Reached T+3?"], 0).fillna(0)
                dws.cell(row=1, column=first + 3, value="Principal outstanding")
                for r, v in enumerate(po.tolist(), 2):
                    dws.cell(row=r, column=first + 3, value=float(v)).number_format = "#,##0"

        if summary_metrics:
            sm = summary_metrics
            _write_summary_sheet(
                writer,
                [
                    (
                        "Data up to",
                        sm.get("dataUpTo"),
                        "The date of the most recent loan in the file. Everything is measured up to this date.",
                        None,
                    ),
                    (
                        "Outstanding GBV",
                        sm.get("outstandingGbv"),
                        "What borrowers still owe on loans that have not yet reached the end of their term: principal, interest and fees, less what has already been paid.",
                        None,
                    ),
                    (
                        "Principal Outstanding",
                        sm.get("principalOutstanding"),
                        "From the tape's mapped Principal Outstanding column, for loans that have not yet reached the end of their term (a blank balance falls back to the pro-rata estimate)."
                        if sm.get("principalOutstandingFromTape")
                        else "ASSUMPTION: an estimate, not on the loan tape. The principal still owed on loans that have not yet reached the end of their term, assuming each payment is split pro rata between principal and interest/fees (other companies may allocate payments differently).",
                        None,
                    ),
                    (
                        "Principal Outstanding",
                        sm.get("principalOutstanding"),
                        "From the tape's mapped Principal Outstanding column, for loans that have not yet reached the end of their term (a blank balance falls back to the pro-rata estimate)."
                        if sm.get("principalOutstandingFromTape")
                        else "ASSUMPTION: an estimate, not on the loan tape. Per loan where Reached T+3? is FALSE: Principal - Total Paid x Principal / (Principal + Expected Interest + Expected Fee), floored at 0. Assumes each payment is split pro rata between principal and interest/fees; other companies may allocate payments differently.",
                        None,
                    ),
                    (
                        "Loss Rate",
                        sm.get("lossRate"),
                        "The average share of the money owed that was not repaid, across cohorts whose loans have reached the end of their term.",
                        None,
                    ),
                    (
                        "95th %ile Loss Rate",
                        sm.get("pctile95LossRate"),
                        "A cautious loss level: only 1 in 20 cohorts lost more than this.",
                        None,
                    ),
                    (
                        "Product Interest Rate",
                        sm.get("productInterestRate"),
                        "Total interest the loans are expected to earn, as a share of the total amount lent. Not annualised.",
                        None,
                    ),
                    ("", None, "", None),
                    ("Portfolio Snapshot", None, "", None),
                    (
                        "Date Range",
                        f"{sm.get('dateRangeStart')} to {sm.get('dateRangeEnd')}",
                        "From the first loan in the file to the date the data runs up to.",
                        None,
                    ),
                    ("Loans", sm.get("loans"), "Number of loans in the file.", None),
                    (
                        "Value of Principal Disbursed",
                        None,
                        "Total amount lent across all loans.",
                        "=SUM('Data Input'!D:D)",
                    ),
                    (
                        "Total Collected",
                        sm.get("totalCollected"),
                        "Total cash received from borrowers so far.",
                        "=SUM('Data Input'!H:H)",
                    ),
                    (
                        "Expected Interest %",
                        sm.get("expectedInterestPct"),
                        "Total expected interest as a share of the total amount lent.",
                        None,
                    ),
                    (
                        "Expected Fee %",
                        sm.get("expectedFeePct"),
                        "Total expected fees as a share of the total amount lent.",
                        None,
                    ),
                    (
                        "Avg Loan Value",
                        sm.get("avgLoanValue"),
                        "Average amount lent per loan.",
                        None,
                    ),
                    (
                        "Avg Total Revenue",
                        sm.get("avgTotalRevenuePct"),
                        "Expected interest and fees together, as a share of the total amount lent.",
                        None,
                    ),
                    (
                        "PvD",
                        sm.get("pvd"),
                        "Paid versus due: how much of what was owed has been paid, for loans that have reached the end of their term.",
                        None,
                    ),
                    (
                        "Weighted Avg Term (matured)",
                        sm.get("weightedAvgTermMatured"),
                        "Average loan length in days, giving larger loans more weight. Loans that have reached the end of their term only.",
                        None,
                    ),
                    (
                        "APR Proxy",
                        sm.get("aprProxy"),
                        "A simple yearly rate: the product interest rate scaled up to a full year using the average loan length. No compounding.",
                        None,
                    ),
                ],
            )

        ltv_df = pd.DataFrame(list(ltv_data.items()), columns=["Metric", "Value"])
        ltv_df.to_excel(writer, sheet_name="LTV Analysis", index=False)
        ltv_ws = writer.sheets["LTV Analysis"]
        if not lending_chart_data.empty:
            lending_chart_data[["Cohort", "Loss Rate"]].to_excel(
                writer, sheet_name="LTV Analysis", startrow=6, index=False
            )
            c = LineChart()
            c.title = "Loss per Cohort"
            c.y_axis.numFmt = "0.00%"
            c.height, c.width = 14, 24
            data = Reference(
                ltv_ws, min_col=1, min_row=7, max_col=2, max_row=7 + len(lending_chart_data)
            )
            cats = Reference(ltv_ws, min_col=1, min_row=8, max_row=7 + len(lending_chart_data))
            c.add_data(data, titles_from_data=True)
            c.set_categories(cats)
            ltv_ws.add_chart(c, "D2")

        ue_df = pd.DataFrame(list(ue_data.items()), columns=["Metric", "Value"])
        ue_df.to_excel(writer, sheet_name="Unit Economics Analysis", index=False)
        ue_ws = writer.sheets["Unit Economics Analysis"]
        if not lending_chart_data.empty:
            lending_chart_data[["Cohort", "Loss Rate"]].to_excel(
                writer, sheet_name="Unit Economics Analysis", startrow=10, index=False
            )
            lending_chart_data[["Cohort", "Weighted Avg Term"]].to_excel(
                writer, sheet_name="Unit Economics Analysis", startrow=10, startcol=4, index=False
            )
            lending_chart_data[["Cohort", "Fee %"]].to_excel(
                writer, sheet_name="Unit Economics Analysis", startrow=10, startcol=8, index=False
            )
            lending_chart_data[["Cohort", "Interest %"]].to_excel(
                writer, sheet_name="Unit Economics Analysis", startrow=10, startcol=11, index=False
            )
            sr = 11
            lr = sr + len(lending_chart_data) - 1
            for title, col, anchor in [
                ("Loss per Cohort", (1, 2), "O2"),
                ("Average Term per Cohort (days)", (5, 6), "O32"),
                ("Average Fee Percent per Cohort", (9, 10), "O62"),
                ("Average Product Interest Percent per Cohort", (12, 13), "O92"),
            ]:
                c = LineChart()
                c.title = title
                c.height, c.width = 14, 24
                if col[1] - col[0] == 1:
                    c.y_axis.numFmt = "0.00%" if "Loss" in title or "Percent" in title else "0"
                data = Reference(ue_ws, min_col=col[0], min_row=sr - 1, max_col=col[1], max_row=lr)
                cats = Reference(ue_ws, min_col=col[0], min_row=sr, max_row=lr)
                c.add_data(data, titles_from_data=True)
                c.set_categories(cats)
                ue_ws.add_chart(c, anchor)

        # ---- LTV Calculator (app's lending "LTV Analysis" tab) ----
        # The app computes this client-side via /api/ltv-calculator; the API
        # passes the same result dict here so the workbook carries the matrix
        # and both backup tables the analyst sees on screen.
        if ltv_calculator and ltv_calculator.get("ok") and ltv_calculator.get("result"):
            calc = ltv_calculator["result"]
            lc_rows = [
                ("Inputs", None, None),
                ("Data Input Source", ltv_calculator.get("dataSource"), None),
                ("Alt Lender Country", ltv_calculator.get("country"), None),
                ("Macro FX Risk Rating", ltv_calculator.get("macroFxRisk"), None),
                ("Segmentation", ltv_calculator.get("segmentation"), None),
                (
                    "Term bucket (months)",
                    ltv_calculator.get("greenTermBucket"),
                    "Average loan length in months, rounded to the nearest standard tenor.",
                ),
                (
                    "Product Interest Rate",
                    ltv_calculator.get("greenInterest"),
                    "Average interest rate on the loans in this analysis.",
                ),
                (
                    "95th %ile Loss",
                    ltv_calculator.get("greenLoss"),
                    "A cautious loss level at the end of term. The sector minimum is used if there is too little history.",
                ),
                ("", None, None),
                ("Suggested LTV", None, None),
                (
                    "FX High - Advance on Principal",
                    calc.get("ltv_high"),
                    "Headline case, assuming a large currency fall. Share of principal that can be advanced.",
                ),
                (
                    "FX High - Advance on GBV",
                    calc.get("ltgbv_high"),
                    "Same case, as a share of gross loan value (principal plus interest and fees).",
                ),
                (
                    "No FX - Advance on Principal",
                    calc.get("ltv_no_fx"),
                    "Case with no currency fall. Share of principal that can be advanced.",
                ),
                (
                    "No FX - Advance on GBV",
                    calc.get("ltgbv_no_fx"),
                    "Same case, as a share of gross loan value.",
                ),
                (
                    "FX Low - Advance on Principal",
                    calc.get("ltv_low"),
                    "Case with a smaller currency fall. Share of principal that can be advanced.",
                ),
                (
                    "FX Low - Advance on GBV",
                    calc.get("ltgbv_low"),
                    "Same case, as a share of gross loan value.",
                ),
                ("", None, None),
                ("FX Backup", None, None),
                (
                    "Historical Devaluation",
                    calc.get("historical_fx_deval"),
                    "How far the local currency fell against the dollar in the worst 1% of past periods, for this country and loan length.",
                ),
                (
                    "Utilized Historical FX Deval",
                    calc.get("utilized_fx_deval"),
                    "Uses the 6-month figure when the loan is 6 months or shorter.",
                ),
                (
                    "Stress FX Devaluation",
                    calc.get("stress_fx_deval"),
                    "The historical fall, made more severe by the FX stress factor.",
                ),
                (
                    "Base FX Deval",
                    calc.get("base_fx_deval"),
                    "The stressed fall, capped at the hedge level when the deal is hedged.",
                ),
                (
                    "FX Slippage Stress",
                    calc.get("fx_slippage"),
                    "An extra allowance for the gap between the quoted currency rate and what can actually be achieved in this country.",
                ),
                (
                    "Selected FX Deval (High)",
                    calc.get("selected_fx_deval_high"),
                    "Base fall plus slippage plus the upper allowance for roll risk.",
                ),
                (
                    "Selected FX Deval (Low)",
                    calc.get("selected_fx_deval_low"),
                    "Base fall plus slippage plus the lower allowance for roll risk.",
                ),
                ("", None, None),
                ("Credit Stress Backup", None, None),
                (
                    "Stress Loss",
                    calc.get("stress_loss_rate"),
                    "The loss rate, made more severe by the credit stress factor.",
                ),
                (
                    "Min Sector Loss Rate",
                    calc.get("minimum_stress_loss"),
                    "The lowest loss rate allowed for this sector.",
                ),
                (
                    "Selected Stress Loss",
                    calc.get("selected_stress_loss"),
                    "The higher of the stressed loss rate and the sector minimum.",
                ),
            ]
            _write_summary_sheet(
                writer, [(lbl, val, note, None) for lbl, val, note in lc_rows], "LTV Calculator"
            )
            lc_ws = writer.sheets["LTV Calculator"]
            for note in ltv_calculator.get("lossRateFallbackNotes") or []:
                lc_ws.cell(row=lc_ws.max_row + 1, column=1, value=note)
            if ltv_calculator.get("byCountry"):
                lc_ws.cell(
                    row=lc_ws.max_row + 1,
                    column=1,
                    value="Figures are blended across countries, weighted by principal outstanding.",
                )
                by_country = pd.DataFrame(
                    {
                        c["country"]: {"Weight": c.get("weight"), "Loans": c.get("loans")}
                        | {
                            k: v
                            for k, v in (c.get("result") or {}).items()
                            if isinstance(v, (int, float)) and not isinstance(v, bool)
                        }
                        for c in ltv_calculator["byCountry"]
                    }
                )
                by_country.index.name = "Metric"
                by_country.to_excel(writer, sheet_name="LTV by Country")

        # ---- UE Model (app's lending Unit Economics > UE Model sub-tab) ----
        if ue_model:
            _write_summary_sheet(
                writer,
                [
                    (
                        "Gross IRR",
                        ue_model.get("Gross IRR"),
                        "Yearly return on an average matured loan before funding costs, using the default cost assumptions.",
                        None,
                    ),
                    (
                        "Cost of Finance (% p.a.)",
                        ue_model.get("Cost of Finance (% p.a.)"),
                        "Funding cost, facility fee and hedging cost added together, per year.",
                        None,
                    ),
                    (
                        "Net IRR",
                        ue_model.get("Net IRR"),
                        "Gross return after taking off the cost of finance.",
                        None,
                    ),
                    ("", None, "", None),
                    (
                        "Loss Rate used (Actual)",
                        ue_model.get("Loss Rate used (Actual)"),
                        "The share of the money owed on matured loans that was not paid.",
                        None,
                    ),
                    (
                        "Loss % of GBV",
                        ue_model.get("Loss % of GBV"),
                        "Losses in money terms, as a share of the total amount lent.",
                        None,
                    ),
                    (
                        "Estimated APR",
                        ue_model.get("Estimated APR"),
                        "A simple yearly interest rate worked out from the average interest and loan length. No compounding.",
                        None,
                    ),
                    (
                        "Implied Monthly Interest %",
                        ue_model.get("Implied Monthly Interest %"),
                        "The estimated yearly rate spread over 12 months.",
                        None,
                    ),
                    (
                        "Cost of Finance (over loan life)",
                        ue_model.get("Cost of Finance (over loan life)"),
                        "The yearly cost of finance, scaled to the average length of a matured loan.",
                        None,
                    ),
                    ("", None, "", None),
                    (
                        "Income (net of losses)",
                        ue_model.get("Income (net of losses)"),
                        "Interest and fees earned on matured loans, less losses.",
                        None,
                    ),
                    (
                        "Income (net of losses) margin",
                        ue_model.get("Income (net of losses) margin"),
                        "Income net of losses, as a share of the amount lent on matured loans.",
                        None,
                    ),
                    (
                        "Variable costs",
                        ue_model.get("Variable costs"),
                        "Upfront and ongoing costs on matured loans, based on the amount lent.",
                        None,
                    ),
                    (
                        "Product contribution",
                        ue_model.get("Product contribution"),
                        "Income net of losses, after variable costs.",
                        None,
                    ),
                    (
                        "Product contribution margin",
                        ue_model.get("Product contribution margin"),
                        "Product contribution as a share of the amount lent on matured loans.",
                        None,
                    ),
                    ("", None, "", None),
                    (
                        "Upfront cost (% of principal)",
                        ue_model.get("Upfront cost (% of principal)"),
                        "Upfront cost assumed in this analysis (the default).",
                        None,
                    ),
                    (
                        "Ongoing cost (% of principal)",
                        ue_model.get("Ongoing cost (% of principal)"),
                        "Ongoing cost assumed in this analysis (the default).",
                        None,
                    ),
                    (
                        "Financing cost (% p.a.)",
                        ue_model.get("Financing cost (% p.a.)"),
                        "Financing cost assumed in this analysis (the default).",
                        None,
                    ),
                    (
                        "Facility fee (% p.a.)",
                        ue_model.get("Facility fee (% p.a.)"),
                        "Facility fee assumed in this analysis (the default).",
                        None,
                    ),
                    (
                        "Hedge cost (% p.a.)",
                        ue_model.get("Hedge cost (% p.a.)"),
                        "Hedging cost assumed in this analysis (the default).",
                        None,
                    ),
                ],
                "UE Model",
            )

        # ---- UE by Country & Product (app's UE sub-tab of the same name) ----
        seg_sheets = (
            _write_ue_segment_sheets(writer.book, ue_segments, ue_segment_inputs, seg_di)
            if ue_segments
            else []
        )

        # ---- Data Checks (app's Data Checks tab) ----
        _write_checks_sheet(writer, checks)

        # Summary tab's chart: principal disbursed per cohort (all loans) as
        # bars, the matured-only loss rate as a line on a second axis, plus
        # the portfolio average and 95th %ile as flat reference lines.
        if (
            summary_cohorts is not None
            and not summary_cohorts.empty
            and "Summary" in writer.book.sheetnames
        ):
            sum_ws = writer.book["Summary"]
            # Undated loans have no cohort month to plot (the app's chart skips them too).
            summary_cohorts = summary_cohorts[summary_cohorts["Cohort"].notna()]
            cd = _chart_data_sheet(writer.book)
            sm_ = summary_metrics or {}
            avg_loss, p95 = (
                _num_or_none(sm_.get("lossRate")),
                _num_or_none(sm_.get("pctile95LossRate")),
            )
            heads = [
                "Cohort",
                "Principal disbursed",
                "Loss rate (matured loans)",
                f"Portfolio average: {_num_label(avg_loss, True)}",
                f"95th percentile: {_num_label(p95, True)}",
            ]
            for k, h in enumerate(heads, start=1):
                cd.cell(row=1, column=k, value=h)
            for i, (cohort, principal, loss) in enumerate(
                zip(
                    summary_cohorts["Cohort"],
                    summary_cohorts["Total Principal"],
                    summary_cohorts["Loss Rate"],
                ),
                start=2,
            ):
                cd.cell(row=i, column=1, value=_label(cohort))
                cd.cell(row=i, column=2, value=_num_or_none(principal))
                cd.cell(row=i, column=3, value=_num_or_none(loss))
                cd.cell(row=i, column=4, value=avg_loss)
                cd.cell(row=i, column=5, value=p95)
            last = 1 + len(summary_cohorts)
            bars = BarChart()
            bars.title = "Principal disbursed (bars, $M) and loss rate (line, %) per cohort"
            bars.height, bars.width = 11, 24
            bars.add_data(Reference(cd, min_col=2, min_row=1, max_row=last), titles_from_data=True)
            bars.set_categories(Reference(cd, min_col=1, min_row=2, max_row=last))
            bars.series[0].graphicalProperties.solidFill = _GREY
            bars.gapWidth = 40
            _polish(bars, "Cohort", "Principal disbursed", '#,##0.0,,"M"', len(summary_cohorts))
            line = LineChart()
            for col_, colour_, dashed_ in [
                (3, _GREEN, False),
                (4, _CHART_GREY, True),
                (5, "B23B3B", True),
            ]:
                line.add_data(
                    Reference(cd, min_col=col_, min_row=1, max_row=last), titles_from_data=True
                )
                sr_ = line.series[-1]
                sr_.graphicalProperties.line.solidFill = colour_
                sr_.smooth = False
                if dashed_:
                    sr_.marker.symbol = "none"
                    sr_.graphicalProperties.line.dashStyle = "dash"
                    sr_.graphicalProperties.line.width = 15000
                else:
                    sr_.marker.symbol = "circle"
                    sr_.marker.size = 5
                    sr_.marker.graphicalProperties.solidFill = colour_
                    sr_.graphicalProperties.line.width = 28000
            line.set_categories(Reference(cd, min_col=1, min_row=2, max_row=last))
            line.y_axis.axId = 200
            line.y_axis.delete = False
            line.y_axis.majorGridlines = None
            line.y_axis.numFmt = "0%"
            line.y_axis.number_format = "0%"
            line.y_axis.crosses = "max"
            bars += line
            sum_ws.add_chart(bars, "E2")

        ga_summary = lending_general_analysis(df)
        ga_df = pd.DataFrame(
            [
                ("Shape", f"{ga_summary['shape'][0]:,} rows x {ga_summary['shape'][1]} cols"),
                ("Columns", ", ".join(ga_summary["columns"])),
            ],
            columns=["Property", "Value"],
        )
        ga_df.to_excel(writer, sheet_name="General Analysis", index=False)
        ga_ws = writer.sheets["General Analysis"]
        if not orig_source.empty:
            orig_source.to_excel(writer, sheet_name="General Analysis", startrow=4, index=False)
            c = BarChart()
            c.title = "Originations per month"
            c.height, c.width = 14, 24
            data = Reference(ga_ws, min_col=1, min_row=5, max_col=2, max_row=4 + len(orig_source))
            cats = Reference(ga_ws, min_col=1, min_row=6, max_row=4 + len(orig_source))
            c.add_data(data, titles_from_data=True)
            c.set_categories(cats)
            ga_ws.add_chart(c, "D5")

        _write_custom_charts_sheet(writer, export_charts)

        cohorts.to_excel(writer, sheet_name="Cohorts", index=False)
        filtered.to_excel(writer, sheet_name="Cohorts for X or more loans", index=False)

        # Embed the session config (mapping/currency/GI overrides) as a
        # hidden sheet so re-uploading this same file lets the app detect it
        # and pre-fill the mapping form to reproduce this exact run, instead
        # of the recipient re-mapping/re-tuning from scratch.
        if mapping is not None:
            session_cfg = {
                "schema": 1,
                "mapping": mapping,
                "currency": currency,
                "gi_overrides": {
                    "extraction_date": extraction_date.isoformat()
                    if extraction_date is not None
                    else None,
                    "days_after_term": days_after_term,
                    "min_loans_per_cohort": min_loans_per_cohort,
                },
                "exclude_rule": exclude_rule,
                "active_status_values": active_status_values,
            }
            cfg_ws = writer.book.create_sheet("_App Session")
            cfg_ws["A1"] = json.dumps(session_cfg)
            cfg_ws.sheet_state = "hidden"

        # Same order as the app's tabs / the agreed sheet list; anything else
        # (LTV Calculator, UE Model, hidden session config) follows.
        order = [
            "General Inputs",
            "Summary",
            "Data Checks",
            "Data Input",
            "Data Questionnaire",
            "Cohorts",
            "Cohorts for X or more loans",
            "General Analysis",
            "LTV Analysis",
            "LTV Calculator",
            "Unit Economics Analysis",
            "UE Model",
            "Custom Charts",
        ]
        if app_layout:
            _to_app_layout(writer.book, ue_data, lending_chart_data, cohorts)
            order = _APP_ORDER
        if seg_sheets:
            at = order.index("UE Model") + 1
            order = order[:at] + seg_sheets + order[at:]
        _style_workbook(writer.book)
        writer.book._sheets.sort(
            key=lambda ws: order.index(ws.title) if ws.title in order else len(order)
        )

    buf.seek(0)
    return buf.getvalue()


def _add_chat_history_sheet(workbook_bytes: bytes, history: list) -> bytes:
    """Append an 'AskAI Chat History' sheet (Role/Message columns, one row per turn) to an
    already-built workbook's raw bytes. Deliberately NOT part of _build_lending_export_workbook
    (which is expensive to rebuild, and would otherwise need to be rebuilt from scratch on
    every single new chat message) - appending a sheet is a
    cheap, purely programmatic post-process with no LLM call, so it stays outside that cache
    and only runs when the user actually opts in via the checkbox at download time."""
    wb = load_workbook(io.BytesIO(workbook_bytes))
    ws = wb.create_sheet("Ask AI")
    ws.append(["Role", "Message"])
    for msg in history:
        ws.append([msg.get("role", ""), msg.get("content", "")])
    out = io.BytesIO()
    wb.save(out)
    return out.getvalue()


# Rental Unit Economics -> Overview sub-tab fields; everything else in the UE
# dict belongs to the UE Model sub-tab.
UE_OVERVIEW_KEYS = {
    "avg_original_asset_value",
    "downpayment_pct",
    "lease_tenor_m",
    "monthly_avg_contractual_payment",
    "avg_total_gbv_leased",
    "margin",
    "pvd",
    "utilisation_rate",
    "pct_collected_historical",
    "resale_pct_of_cost",
    "resale_rate",
    "pct_collected_estimate",
    "monthly_observed_repayment",
    "pct_collected_estimate_ii",
    "pct_collected_estimate_iii",
    "historical_pct_collected_on_principal",
    "pct_collected_source",
    "avg_days_to_recovery",
    "n_first_leases_at_term",
}
# First column (0-based) of the churn back-up on the rental LTV Analysis sheet.
CHURN_COL = 12


def _write_views_sheet(writer, views):
    """The React rental Views tab: monthly series, recovery by default month,
    product features (last 6 months) and DSLP30+ at the extraction date."""
    if not views:
        return
    months = views.get("months")
    if months is None or len(months) == 0:
        months = pd.DataFrame({"report_month": []})
    months.to_excel(writer, sheet_name="Views", startrow=1, index=False)
    ws = writer.sheets["Views"]
    ws.cell(row=1, column=1, value="Monthly series")
    col = len(months.columns) + 2
    recovery = views.get("recovery")
    if recovery is not None and len(recovery):
        ws.cell(row=1, column=col, value="Recovery rate by default month")
        recovery.to_excel(writer, sheet_name="Views", startrow=1, startcol=col - 1, index=False)
        col += len(recovery.columns) + 1
    r = 1
    ws.cell(row=r, column=col, value="Product features (last 6 months)")
    for k, v in (views.get("features") or {}).items():
        r += 1
        ws.cell(row=r, column=col, value=k)
        ws.cell(row=r, column=col + 1, value=v)
    r += 2
    ws.cell(row=r, column=col, value="% asset value DSLP30+ (extraction date)")
    for k, v in (views.get("dslp30") or {}).items():
        r += 1
        ws.cell(row=r, column=col, value=k)
        ws.cell(row=r, column=col + 1, value=v)
    r += 2
    ws.cell(row=r, column=col, value="Not available from a snapshot tape")
    for item in views.get("unavailable") or []:
        r += 1
        ws.cell(row=r, column=col, value=item)


def _build_rental_export_workbook(
    gi,
    df,
    av,
    curve,
    cohorts,
    filtered,
    ue_data,
    ltv_data,
    ca_data,
    ts,
    export_charts,
    mapping=None,
    currency=None,
    exclude_rule=None,
    status_map=None,
    summary_metrics=None,
    ltv_asset_analysis=None,
    checks=None,
    views=None,
    ue_cohorts=None,
    cashflows=None,
    tamper=None,
):
    """Build the Rental & Subscription Excel export. Sheets mirror the React
    app's rental tabs and sub-tabs, in order: General Inputs (the setup
    screen), Summary, Data Input, Asset View, Checks, Tamper Checks (Data
    Checks sub-tabs), UE Overview, Repayment Curve, UE Model (Unit Economics
    sub-tabs), LTV Analysis (with its MRR and churn back-up), Views, Custom
    Charts (Custom Visualizations) and Ask AI (added by the caller)."""
    export_col_order = REQUIRED_COLUMNS + OPTIONAL_COLUMNS
    data_input_export = df[export_col_order + [c for c in df.columns if c not in export_col_order]]

    buf = io.BytesIO()
    with pd.ExcelWriter(buf, engine="openpyxl") as writer:
        gs = writer.book.create_sheet("General Inputs", 0)
        for r, label, val, note in [
            (2, "Inputs", None, None),
            (
                3,
                "Date of extraction",
                "=MAX('Data Input'!C:C)",
                "Defaults to most recent contract start date",
            ),
            (
                4,
                "Days after term",
                gi.days_after_term,
                "Ignore any contracts for loss rates that are less than this number of days after term",
            ),
            (
                5,
                "Months since default",
                gi.months_since_default,
                "Includes only contracts that defaulted over this many months ago",
            ),
            (
                6,
                "Minimum loans per cohort",
                gi.min_loans_per_cohort,
                "Ignore any cohorts for loss rates that are less than this number of contracts",
            ),
            (
                7,
                "Useful life of asset (years)",
                gi.useful_life_years,
                "Assumed Useful Life of Asset",
            ),
            (
                8,
                "Finance cost (% p.a.)",
                gi.funding_cost_pct,
                "UE Model: annual interest rate of the Lendable facility",
            ),
            (
                9,
                "Variable costs (% of asset cost)",
                gi.upfront_cost_pct + gi.ongoing_cost_pct + gi.end_cost_pct,
                "UE Model: upfront + ongoing + end costs over the life of the asset",
            ),
            (
                10,
                "FX devaluation (95th %ile, %)",
                gi.fx_deval_pct,
                "FX risk typed in (blank = built up from the FX country)",
            ),
            (
                11,
                "FX discount (blank = by rating)",
                gi.fx_discount_pct,
                "LTV Calculator v3: Green/Orange 50%, Red 25%; analyst value max 50%",
            ),
            (
                12,
                "Debt service due over 180d",
                gi.debt_service_180d,
                "Facility debt service input for the Receivables Coverage Ratio",
            ),
        ]:
            if label:
                gs.cell(row=r, column=2, value=label)
            if val is not None:
                gs.cell(row=r, column=3, value=val)
            if note:
                gs.cell(row=r, column=4, value=note)

        if summary_metrics:
            sm = summary_metrics
            # Rental 'Data Input' export column order is REQUIRED_COLUMNS +
            # OPTIONAL_COLUMNS, so total_paid is column G and cost_of_asset H.
            _write_summary_sheet(
                writer,
                [
                    (
                        "Contracts",
                        sm.get("contracts"),
                        "Number of unique assets (Asset View row count).",
                        None,
                    ),
                    (
                        "MRR",
                        sm.get("mrr"),
                        "Monthly recurring revenue from active contracts (engine LTV 'mrr').",
                        None,
                    ),
                    (
                        "Avg MRR per Active Contract",
                        sm.get("avgMrrPerActiveContract"),
                        "MRR divided by the number of open (active) contracts.",
                        None,
                    ),
                    (
                        "Average Useful Life (m)",
                        sm.get("avgUsefulLifeM"),
                        "Principal-weighted average useful asset life, in months.",
                        None,
                    ),
                    (
                        "95th %ile Churn",
                        sm.get("pctile95Churn"),
                        "The churn level only 5% of cohorts exceed.",
                        None,
                    ),
                    (
                        "Stressed Churn",
                        sm.get("stressedChurn"),
                        "Churn under the stress multiplier.",
                        None,
                    ),
                    (
                        "Contracts Churned",
                        sm.get("contractsChurned"),
                        "Closed contracts / total contract records.",
                        None,
                    ),
                    (
                        "Defaulted contracts > 3mo",
                        sm.get("defaultedGt3m"),
                        "Contracts in default for more than 3 months.",
                        None,
                    ),
                    (
                        "% recovered",
                        sm.get("pctRecovered"),
                        "Share of defaulted value recovered.",
                        None,
                    ),
                    (
                        "Loss (non-recoverability)",
                        sm.get("lossNonRecoverability"),
                        "Expected loss from defaulted value that is not recoverable.",
                        None,
                    ),
                    (
                        "MRR / average cost",
                        sm.get("mrrOverAvgCost"),
                        "Monthly recurring revenue relative to average asset cost.",
                        None,
                    ),
                    (
                        "Average Collection Rate",
                        sm.get("avgCollectionRate"),
                        "Share of expected payments actually collected.",
                        None,
                    ),
                    ("", None, "", None),
                    ("LTV & UE highlights", None, "", None),
                    (
                        "Asset LTV",
                        sm.get("assetLtv"),
                        "Resale value / (1 + FX devaluation) x (1 + subscription support). No cap.",
                        None,
                    ),
                    (
                        "Net UE (product margin)",
                        sm.get("netUeMargin"),
                        "UE Model: annualised product margin - cost of finance.",
                        None,
                    ),
                    (
                        "Asset DSLP30",
                        sm.get("assetDslp30"),
                        "Asset-level days-sales-late over the last 30 days exposure.",
                        None,
                    ),
                    (
                        "Receivables Coverage (180d)",
                        sm.get("receivablesCoverage180d"),
                        "Coverage of expected receivables over a 180-day horizon (TS covenants).",
                        None,
                    ),
                    ("", None, "", None),
                    ("Portfolio Snapshot", None, "", None),
                    (
                        "Date Range",
                        f"{sm.get('dateRangeStart')} to {sm.get('dateRangeEnd')}",
                        "Earliest contract start date to the tape as-of (extraction) date.",
                        None,
                    ),
                    (
                        "Contracts",
                        sm.get("contractRecords"),
                        "Total contract records in the tape.",
                        None,
                    ),
                    (
                        "Unique Assets",
                        sm.get("uniqueAssets"),
                        "Distinct assets (Asset View row count).",
                        None,
                    ),
                    (
                        "Total Collected",
                        sm.get("totalCollected"),
                        "SUM('Data Input'!G:G) - total cash collected to date.",
                        "=SUM('Data Input'!G:G)",
                    ),
                    (
                        "Average Monthly Collected",
                        sm.get("avgMonthlyCollected"),
                        "Total collected / months from the earliest contract start to the tape as-of date.",
                        None,
                    ),
                    (
                        "Total Cost of Assets",
                        sm.get("totalCostOfAssets"),
                        "SUM('Data Input'!H:H) - total acquisition cost of the assets.",
                        "=SUM('Data Input'!H:H)",
                    ),
                    (
                        "Average Cost per Asset",
                        sm.get("avgCostPerAsset"),
                        "Mean cost per unique asset (each asset counted once).",
                        None,
                    ),
                    (
                        "Downpayment %",
                        sm.get("downpaymentPct"),
                        "Engine UE 'downpayment_pct' - downpayments as a share of asset cost.",
                        None,
                    ),
                    (
                        "Lease Tenor (m)",
                        sm.get("leaseTenorM"),
                        "Engine UE 'lease_tenor_m' - cost-weighted average lease term in months.",
                        None,
                    ),
                    (
                        "Margin",
                        sm.get("margin"),
                        "Engine UE 'margin' - scheduled payments over asset cost minus 1.",
                        None,
                    ),
                    (
                        "PvD",
                        sm.get("pvd"),
                        "Engine UE 'pvd' - total paid over total expected to date.",
                        None,
                    ),
                    (
                        "Utilisation Rate",
                        sm.get("utilisationRate"),
                        "Engine UE 'utilisation_rate' - share of assets on an open contract.",
                        None,
                    ),
                    (
                        "Historical % Collected on Principal",
                        sm.get("historicalPctCollectedOnPrincipal"),
                        "Collections (incl. recovery) over initial asset cost for assets that reached term.",
                        None,
                    ),
                ],
            )

        # ---- Data Checks tab: Data Input, Asset View, Checks, Tamper Checks ----
        _write_data_input_sheet(writer, data_input_export)
        av.to_excel(writer, sheet_name="Asset View", index=False)
        _write_checks_sheet(writer, checks, sheet_name="Checks")
        if tamper:
            pd.DataFrame(tamper).to_excel(writer, sheet_name="Tamper Checks", index=False)

        # ---- Unit Economics tab: Overview, Repayment Curve, UE Model ----
        overview = [(k, v) for k, v in ue_data.items() if k in UE_OVERVIEW_KEYS]
        model = [
            (k, v)
            for k, v in ue_data.items()
            if k not in UE_OVERVIEW_KEYS and not isinstance(v, (list, dict))
        ]
        pd.DataFrame(overview, columns=["Metric", "Value"]).to_excel(
            writer, sheet_name="UE Overview", index=False
        )
        if ue_cohorts is not None and not ue_cohorts.empty:
            per_cohort = ue_cohorts.copy()
            if cohorts is not None and not cohorts.empty:
                cols = [
                    c
                    for c in ("cohort", "pvd", "churn_rate", "active_leases_in_month")
                    if c in cohorts.columns
                ]
                extra = cohorts[cols].rename(columns={"cohort": "cohort_month"})
                per_cohort = per_cohort.merge(
                    extra, left_on="cohort", right_on="cohort_month", how="left"
                ).drop(columns="cohort_month")
            per_cohort.to_excel(writer, sheet_name="UE Overview", startcol=4, index=False)

        plotted = curve.reset_index(drop=True)
        plotted.to_excel(writer, sheet_name="Repayment Curve", index=False)
        rc_ws = writer.sheets["Repayment Curve"]
        if "pct_avg_collection" in plotted and plotted["pct_avg_collection"].notna().any():
            col = list(plotted.columns).index("pct_avg_collection") + 1
            mob_col = list(plotted.columns).index("mob") + 1
            last = len(plotted) + 1
            c = LineChart()
            c.title = "Repayment curve: average monthly collection by month on book"
            c.y_axis.numFmt = "0.00%"
            c.height, c.width = 14, 24
            c.add_data(
                Reference(rc_ws, min_col=col, min_row=1, max_row=last), titles_from_data=True
            )
            c.set_categories(Reference(rc_ws, min_col=mob_col, min_row=2, max_row=last))
            rc_ws.add_chart(c, f"{get_column_letter(len(plotted.columns) + 2)}2")

        pd.DataFrame(model, columns=["Metric", "Value"]).to_excel(
            writer, sheet_name="UE Model", index=False
        )
        if cashflows is not None and not cashflows.empty:
            md_ws = writer.sheets["UE Model"]
            md_ws.cell(row=1, column=4, value="Monthly cash flows (average asset)")
            cashflows.to_excel(writer, sheet_name="UE Model", startrow=1, startcol=3, index=False)

        # Nested outputs (FX steps, matrix, cohort losses) get their own blocks.
        ltv_df = pd.DataFrame(
            [(k, v) for k, v in ltv_data.items() if not isinstance(v, (dict, list))],
            columns=["Metric", "Value"],
        )
        ltv_df.to_excel(writer, sheet_name="LTV Analysis", index=False)
        ltv_ws = writer.sheets["LTV Analysis"]
        # Suggested-LTV matrix (same layout as the app and the lending tab).
        mcol = 6
        ltv_ws.cell(row=1, column=mcol, value="Suggested LTV")
        heads = [
            ("Scenario", "scenario"),
            ("FX deval", "fx_deval"),
            ("Advance on asset value", "advance_asset_value"),
            ("LTV with future cash flows", "ltv_with_cash_flows"),
        ]
        for j, (h, _) in enumerate(heads):
            ltv_ws.cell(row=2, column=mcol + j, value=h)
        for i, m in enumerate(ltv_data.get("ltv_matrix") or []):
            for j, (_, k) in enumerate(heads):
                ltv_ws.cell(row=3 + i, column=mcol + j, value=m.get(k))
        # The app's rental LTV tab shows the Asset-value LTV waterfall below the
        # flat metric list. Append it, with Asset LTV written as a live formula
        # over the three waterfall inputs so the reader can see the arithmetic
        # (the app states: LTV = resale / (1 + FX) x (1 + support), no cap).
        waterfall_start = len(ltv_df) + 3
        ltv_ws.cell(row=waterfall_start, column=1, value="Asset-value LTV waterfall (Guide)")
        waterfall = [
            (
                "Expected resale value",
                ltv_data.get("expected_resale_value"),
                "1 - max(sector min, (95th %ile cohort loss + adjustment) x 1.7).",
            ),
            (
                "Subscription support",
                ltv_data.get("subscription_support"),
                "Subscription revenue supporting the asset value.",
            ),
            (
                "FX devaluation used",
                ltv_data.get("fx_deval_used"),
                "Devaluation applied to the asset value in the LTV calculation.",
            ),
        ]
        r = waterfall_start + 1
        rec_row = sup_row = fx_row = None
        for label, value, note in waterfall:
            ltv_ws.cell(row=r, column=1, value=label)
            ltv_ws.cell(row=r, column=2, value=value)
            ltv_ws.cell(row=r, column=3, value=note)
            if label.startswith("Expected resale"):
                rec_row = r
            elif label.startswith("Subscription"):
                sup_row = r
            elif label.startswith("FX devaluation"):
                fx_row = r
            r += 1
        ltv_ws.cell(row=r, column=1, value="Asset LTV")
        # Only a live formula when all three inputs are actually present - a
        # blank cell would be read as 0 by Excel, silently producing a wrong
        # (too low) LTV rather than the honest engine value.
        _wf_inputs = (
            ltv_data.get("expected_resale_value"),
            ltv_data.get("subscription_support"),
            ltv_data.get("fx_deval_used"),
        )
        if rec_row and sup_row and fx_row and all(v is not None for v in _wf_inputs):
            ltv_ws.cell(
                row=r,
                column=2,
                value=f"=B{rec_row}/(1+B{fx_row})*(1+B{sup_row})",
            )
        else:
            ltv_ws.cell(row=r, column=2, value=ltv_data.get("ltv_asset_value"))
        ltv_ws.cell(
            row=r,
            column=3,
            value="= resale value / (1 + FX devaluation) x (1 + subscription support). No cap.",
        )
        for label, value, note in (
            (
                "FX build-up (before discount)",
                ltv_data.get("fx_build_up"),
                f"Over the {ltv_data.get('fx_tenor_bucket')}m tenor bucket ({ltv_data.get('fx_tenor_basis')}).",
            ),
            ("FX discount", ltv_data.get("fx_discount"), str(ltv_data.get("fx_discount_source"))),
            (
                "Roll risk",
                ltv_data.get("roll_risk"),
                ltv_data.get("roll_risk_note") or "Deal's own FX rating and tenor.",
            ),
        ):
            r += 1
            ltv_ws.cell(row=r, column=1, value=label)
            ltv_ws.cell(row=r, column=2, value=value)
            ltv_ws.cell(row=r, column=3, value=note)

        # MRR and churn back-up, right of the LTV blocks (the React LTV tab's
        # Subscription (MRR) Backup).
        ltv_ws.cell(row=1, column=CHURN_COL + 1, value="Subscription (MRR) back-up: churn")
        ca_export = {k: v for k, v in ca_data.items() if k != "residual_curve"}
        ca_df = pd.DataFrame(list(ca_export.items()), columns=["Metric", "Value"])
        ca_df.to_excel(
            writer, sheet_name="LTV Analysis", startrow=1, startcol=CHURN_COL, index=False
        )
        ca_ws = writer.sheets["LTV Analysis"]
        # Active contracts per month (the churn denominator), to the right of
        # the metrics and the residual chart.
        if cohorts is not None and not cohorts.empty:
            per_month = cohorts[
                ["cohort", "active_leases_in_month", "defaulted_leases_in_month", "churn_rate"]
            ].rename(
                columns={
                    "cohort": "Month",
                    "active_leases_in_month": "Active contracts",
                    "defaulted_leases_in_month": "Stopped in month",
                    "churn_rate": "Churn",
                }
            )
            per_month.to_excel(
                writer, sheet_name="LTV Analysis", startrow=1, startcol=CHURN_COL + 3, index=False
            )
            for r in range(3, len(per_month) + 3):
                ca_ws.cell(row=r, column=CHURN_COL + 4).number_format = "mmm yy"
                ca_ws.cell(row=r, column=CHURN_COL + 7).number_format = "0.00%"
        residual = ca_data.get("residual_curve")
        if residual is not None and not residual.empty:
            residual.to_excel(
                writer,
                sheet_name="LTV Analysis",
                startrow=len(ca_df) + 3,
                startcol=CHURN_COL,
                index=False,
            )
            sr = len(ca_df) + 4
            lr = sr + len(residual) - 1
            c = LineChart()
            c.title = "Expected residual portfolio by month"
            c.height, c.width = 14, 24
            data = Reference(
                ca_ws, min_col=CHURN_COL + 1, min_row=sr - 1, max_col=CHURN_COL + 2, max_row=lr
            )
            cats = Reference(ca_ws, min_col=CHURN_COL + 1, min_row=sr, max_row=lr)
            c.add_data(data, titles_from_data=True)
            c.set_categories(cats)
            ca_ws.add_chart(c, f"{get_column_letter(CHURN_COL + 12)}{sr - 1}")

        # ---- Views tab ----
        _write_views_sheet(writer, views)

        _write_custom_charts_sheet(writer, export_charts)

        # Embed the session config so re-uploading this file pre-fills the
        # mapping/inputs to reproduce this exact run (mirrors the lending export).
        if mapping is not None:
            session_cfg = {
                "schema": 1,
                "mapping": mapping,
                "currency": currency,
                "gi_overrides": {
                    "extraction_date": gi.extraction_date.isoformat(),
                    "days_after_term": gi.days_after_term,
                    "months_since_default": gi.months_since_default,
                    "min_loans_per_cohort": gi.min_loans_per_cohort,
                    "useful_life_years": gi.useful_life_years,
                    "churn_stress_multiplier": gi.churn_stress_multiplier,
                    "open_label": gi.open_label,
                    "closed_label": gi.closed_label,
                    "paidoff_label": gi.paidoff_label,
                    "funding_cost_pct": gi.funding_cost_pct,
                    "facility_fee_pct": gi.facility_fee_pct,
                    "hedge_cost_pct": gi.hedge_cost_pct,
                    "upfront_cost_pct": gi.upfront_cost_pct,
                    "ongoing_cost_pct": gi.ongoing_cost_pct,
                    "end_cost_pct": gi.end_cost_pct,
                    "fx_deval_pct": gi.fx_deval_pct,
                    "fx_discount_pct": gi.fx_discount_pct,
                    "fx_tenor_basis": gi.fx_tenor_basis,
                    "mrr_over_cost_override": gi.mrr_over_cost_override,
                    "mrr_multiplier_override": gi.mrr_multiplier_override,
                    "debt_service_180d": gi.debt_service_180d,
                },
                "exclude_rule": exclude_rule,
                "status_map": status_map,
            }
            cfg_ws = writer.book.create_sheet("_App Session")
            cfg_ws["A1"] = json.dumps(session_cfg)
            cfg_ws.sheet_state = "hidden"

    buf.seek(0)
    return buf.getvalue()


def _write_frame(ws, df, row, title=None, index=True):
    """Write `df` (with its index as the first column) starting at `row`, under
    an optional section title; returns the next free row after a blank gap."""
    if title:
        ws.cell(row=row, column=1, value=title)
        row += 1
    frame = df.reset_index() if index else df
    for c, name in enumerate(frame.columns, start=1):
        ws.cell(row=row, column=c, value=str(name))
    for r, values in enumerate(frame.itertuples(index=False), start=row + 1):
        for c, v in enumerate(values, start=1):
            ws.cell(row=r, column=c, value=None if pd.isna(v) else v)
    return row + len(frame) + 2


def _build_revolving_export_workbook(c, general_inputs):
    """Revolving Lending export: the template's Outputs tab (fact block A:K,
    then the UE / LTV ratio block five rows below it, as in the template) with
    every ratio the fact block can express written as a live formula, plus the
    Transition Matrices sheet and the inputs the run used."""
    facts = c["facts"]
    wb = Workbook()
    ws = wb.active
    ws.title = "Outputs"
    for col, name in enumerate(facts.columns, start=1):
        ws.cell(row=1, column=col, value=name)
    for r, values in enumerate(facts.itertuples(index=False), start=2):
        for col, v in enumerate(values, start=1):
            if col == 1:
                v = pd.Timestamp(v).to_pydatetime()
            ws.cell(row=r, column=col, value=None if pd.isna(v) else v)

    a = len(facts) + 1  # as-of row (the last fact row)
    w0 = max(2, a - int(general_inputs["ratioWindowMonths"]) + 1)
    base = a + 5  # template: last fact row 3, "UE / LTV" header row 8

    def at(template_row):
        return base + template_row - 8

    ws.cell(row=base, column=1, value="UE / LTV")
    formulas = {
        9: f'=IFERROR(1/((E{a}+D{a}-F{a})/AVERAGE(G{w0}:G{a})),"")',
        10: f'=IFERROR(SUM(D{w0}:D{a})/SUM(G{w0}:G{a}),"")',
        11: f'=IFERROR(B{at(10)}*B{at(9)},"")',
        15: f'=IFERROR(H{a}/G{a},"")',
        16: f'=IFERROR(I{a}/G{a},"")',
        17: f'=IFERROR(J{a}/H{a},"")',
        18: f'=IFERROR(J{a}/G{a},"")',
        19: f'=IFERROR(K{a}/AVERAGE(G{w0}:G{a}),"")',
        21: f'=IFERROR(B{at(20)}/G{a},"")',
        22: f"=G{a}",
        23: f"=B{a}",
        24: f'=IFERROR(G{a}/C{a},"")',
    }
    for item in c["ratios"]:
        r = at(item["row"])
        ws.cell(row=r, column=1, value=item["label"])
        ws.cell(row=r, column=2, value=formulas.get(item["row"], item["value"]))
        if item["annotation"]:
            ws.cell(row=r, column=3, value=item["annotation"])
    ws.cell(row=at(12), column=4, value="Rollrate analysis use the monthly data > ")
    ws.cell(row=at(12), column=5, value="rcl_rollrate_ecl_3.xlsx")
    row = at(24) + 3
    for note in c["warnings"]:
        ws.cell(row=row, column=1, value=note)
        row += 1

    tm = wb.create_sheet("Transition Matrices")
    row = _write_frame(tm, c["balances"], 1, "1. Balances by bucket")
    row = _write_frame(tm, c["rollRates"], row, "2. Roll rates")
    row = _write_frame(tm, c["lossFactors"], row, "3. Cumulative loss factor")
    row = _write_frame(tm, c["ecl"], row, "4. Expected credit loss", index=False)
    summary = pd.Series(c["eclSummary"], name="Value").to_frame()
    summary.index.name = "Measure"
    row = _write_frame(tm, summary, row)
    row = _write_frame(tm, c["checks"], row, "5. Data quality")
    row = _write_frame(tm, c["distribution"], row, "6. Point-in-time loss rate - distribution")
    _write_frame(tm, c["pit"], row, "7. Point-in-time loss rate - by month", index=False)

    sm = wb.create_sheet("Standard Metrics")
    std = pd.DataFrame(c["standardMetrics"])[["label", "value", "formula", "note"]]
    row = _write_frame(sm, std, 1, "1. Standard-definition metrics at the as-of month", index=False)
    row = _write_frame(
        sm, pd.DataFrame(c["unitEconomics"]), row, "2. Unit economics after costs", index=False
    )
    ew = pd.DataFrame(c["earlyWarnings"])
    if not ew.empty:
        ew = ew[["label", "now", "prior", "change", "flag"]]
    row = _write_frame(sm, ew, row, "3. Early warnings (vs lookback average)", index=False)
    _write_frame(sm, c["overTime"], row, "4. Metrics over time")

    bs = wb.create_sheet("Backtest & Stress")
    summary = pd.Series(c["backtestSummary"], name="Value").to_frame()
    summary.index.name = "Backtest summary"
    row = _write_frame(bs, summary, 1, "1. Backtest - forecast vs actual write-offs")
    row = _write_frame(bs, c["backtest"], row, index=False)
    _write_frame(bs, pd.DataFrame(c["stress"]), row, "2. Stress scenarios", index=False)

    fac = wb.create_sheet("Facility")
    adv = pd.Series(c["advance"], name="Value").to_frame()
    adv.index.name = "Advance rate"
    row = _write_frame(fac, adv, 1, "1. Advance rate = MAX(0, 1 - stress loss rate - haircut)")
    _write_frame(fac, pd.DataFrame(c["covenants"]), row, "2. Covenant tests", index=False)

    inputs_ws = wb.create_sheet("Inputs")
    inputs = pd.Series(
        {k: json.dumps(v) if isinstance(v, (list, dict)) else v for k, v in general_inputs.items()},
        name="Value",
    ).to_frame()
    inputs.index.name = "Input"
    _write_frame(inputs_ws, inputs, 1)

    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()
