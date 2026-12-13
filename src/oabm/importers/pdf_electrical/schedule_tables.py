"""Observed ruled-table cells, supplementary to stable native PDF text IDs.

No semantic fields or fixture identities are inferred here. Cell boundaries come
from PDF rulings; text must bind back to an original native row observation.
Coordinates use the importers' displayed, bottom-origin point convention.
"""
from __future__ import annotations

import hashlib
from collections import defaultdict
from pathlib import Path
from typing import Any, Sequence


def _clean(value: str) -> str:
    return " ".join(value.split())


def _bbox_area(bbox: tuple[float, float, float, float]) -> float:
    return max(0.0, bbox[2] - bbox[0]) * max(0.0, bbox[3] - bbox[1])


def _strictly_encloses(
    outer: tuple[float, float, float, float],
    inner: tuple[float, float, float, float],
    *,
    tolerance_pt: float = 1.0,
) -> bool:
    return (
        outer[0] <= inner[0] + tolerance_pt
        and outer[1] <= inner[1] + tolerance_pt
        and outer[2] >= inner[2] - tolerance_pt
        and outer[3] >= inner[3] - tolerance_pt
        and _bbox_area(outer) > _bbox_area(inner) + tolerance_pt
    )


def _body_column_intervals(
    table_rows: Sequence[Any],
    *,
    after_index: int,
    tolerance_pt: float = 1.0,
) -> list[tuple[float, float]] | None:
    """Return consistent ruled (x0, x1) column bounds from rows below after_index."""
    reference: list[tuple[float, float]] | None = None
    for row in table_rows[after_index + 1 :]:
        if len(row.cells) < 2 or any(bounds is None for bounds in row.cells):
            continue
        intervals = [(float(bounds[0]), float(bounds[2])) for bounds in row.cells]
        if reference is None:
            reference = intervals
            continue
        if len(intervals) != len(reference):
            return None
        if any(
            abs(a[0] - b[0]) > tolerance_pt or abs(a[1] - b[1]) > tolerance_pt
            for a, b in zip(intervals, reference)
        ):
            return None
    return reference


def extract_schedule_tables(
    path: str | Path, *, texts: Sequence[Any], headings: Sequence[Any]
) -> dict[int, list[dict[str, Any]]]:
    if not headings:
        return {}
    import pdfplumber
    from oabm.importers.pdf_architecture.extract import _LayerPage

    result: dict[int, list[dict[str, Any]]] = defaultdict(list)
    with pdfplumber.open(path) as pdf:
        for number in sorted({heading.page for heading in headings}):
            original = pdf.pages[number - 1]
            page = _LayerPage(pdf, original.page_obj, number, original.initial_doctop)
            visible = page.filter(lambda obj: not obj.get("_oabm_hidden", False))
            tables = visible.find_tables()
            for heading in sorted(
                (item for item in headings if item.page == number),
                key=lambda item: item.element_id,
            ):
                candidates = [
                    table for table in tables
                    if table.bbox[0] <= heading.x_pt <= table.bbox[2]
                    and table.bbox[1] <= page.height - heading.y_pt <= table.bbox[3]
                ]
                if not candidates:
                    continue  # Unruled schedules retain the native text-column path.
                if len(candidates) > 1:
                    # A schedule placed inside a full-sheet border or title-block
                    # frame matches both the schedule grid and the enclosing frame.
                    # Keep only the innermost candidate table(s); non-nested
                    # overlapping tables remain ambiguous and fail closed.
                    candidates = [
                        table
                        for table in candidates
                        if not any(
                            other is not table
                            and _strictly_encloses(table.bbox, other.bbox)
                            for other in candidates
                        )
                    ]
                if len(candidates) != 1:
                    result[number].append({
                        "heading_element_id": heading.element_id,
                        "reason_code": "lighting_schedule_table_boundary_ambiguous",
                    })
                    continue
                table = candidates[0]
                bbox = [table.bbox[0], page.height - table.bbox[3],
                        table.bbox[2], page.height - table.bbox[1]]
                table_id = "derived-table:" + hashlib.sha256(
                    repr((number, heading.element_id, tuple(bbox))).encode()
                ).hexdigest()[:20]
                def _bind_cell(
                    row_index: int,
                    column: int,
                    bounds: tuple[float, float, float, float],
                    value: str | None,
                ) -> dict[str, Any]:
                    x0, top, x1, bottom = bounds
                    cell_bbox = [x0, page.height - bottom, x1, page.height - top]
                    text = _clean(value or "")
                    # A visitor may emit an entire row in one text callback.
                    # Its baseline identifies the row, while the observed grid
                    # (not the parent's initial x) identifies individual cells.
                    def _find_line_parents(fragment: str) -> list[str]:
                        matched = sorted(
                            item.element_id for item in texts
                            if item.page == number
                            and bbox[0] - 1 <= item.x_pt <= bbox[2] + 1
                            and cell_bbox[1] - 1 <= item.y_pt <= cell_bbox[3] + 1
                            and fragment and fragment in _clean(item.text)
                        )
                        if len(matched) > 1:
                            matched = [source_id for source_id in matched
                                       if any(item.element_id == source_id
                                              and x0 <= item.x_pt <= x1
                                              for item in texts)]
                        if len(matched) > 1:
                            exact = [source_id for source_id in matched
                                     if any(item.element_id == source_id
                                            and _clean(item.text) == fragment
                                            for item in texts)]
                            if len(exact) == 1:
                                matched = exact
                        return matched

                    parents = _find_line_parents(text)
                    text_lines: list[str] = []
                    if not parents and text:
                        raw_lines = [_clean(line) for line in (value or "").splitlines() if _clean(line)]
                        if len(raw_lines) >= 2:
                            line_parents: list[str] = []
                            for line in raw_lines:
                                found = _find_line_parents(line)
                                if len(found) != 1:
                                    line_parents = []
                                    break
                                line_parents.append(found[0])
                            if line_parents and len(set(line_parents)) == len(line_parents):
                                parents = line_parents
                                text_lines = raw_lines
                    if not parents and text:
                        compact_target = "".join(text.split())
                        for y_pad_lo, y_pad_hi in ((1.0, 1.0), (0.5, -1.0), (0.0, -1.5)):
                            interior = sorted(
                                (
                                    item for item in texts
                                    if item.page == number
                                    and x0 - 2.0 <= item.x_pt <= x1 + 2.0
                                    and cell_bbox[1] - y_pad_lo <= item.y_pt <= cell_bbox[3] + y_pad_hi
                                    and _clean(item.text)
                                ),
                                key=lambda item: (-round(item.y_pt, 1), item.x_pt, item.element_id),
                            )
                            if interior and "".join(
                                "".join(_clean(item.text).split()) for item in interior
                            ) == compact_target:
                                parents = [item.element_id for item in interior]
                                if len(interior) >= 2:
                                    text_lines = [_clean(item.text) for item in interior]
                                break
                    cell_dict: dict[str, Any] = {
                        "element_id": f"{table_id}:r{row_index}:c{column}",
                        "text": text,
                        "evidence_kind": "derived-cell",
                        "method": "pdf-ruled-cell-source-binding",
                        "bbox_pt": cell_bbox,
                        "source_element_ids": parents,
                    }
                    if text_lines:
                        cell_dict["text_lines"] = text_lines
                    return cell_dict

                from pdfplumber.utils import extract_text as _extract_chars_text

                rows = []
                seen_ruled_multi_col = False
                for row_index, (row, values) in enumerate(zip(table.rows, table.extract())):
                    is_full_grid = (
                        len(row.cells) >= 2
                        and all(bounds is not None for bounds in row.cells)
                    )
                    is_spanning_top_row = (
                        not seen_ruled_multi_col
                        and len(row.cells) >= 2
                        and row.cells[0] is not None
                        and all(bounds is None for bounds in row.cells[1:])
                    )
                    projected: list[dict[str, Any]] | None = None
                    if is_spanning_top_row:
                        span_x0, top, span_x1, bottom = row.cells[0]
                        span_bbox_y0 = page.height - bottom
                        span_bbox_y1 = page.height - top
                        contains_heading = (
                            span_bbox_y0 - 1.0 <= heading.y_pt <= span_bbox_y1 + 1.0
                        )
                        body_cols = (
                            None
                            if contains_heading
                            else _body_column_intervals(table.rows, after_index=row_index)
                        )
                        if (
                            body_cols is not None
                            and len(body_cols) == len(row.cells)
                            and abs(body_cols[0][0] - span_x0) <= 2.0
                            and abs(body_cols[-1][1] - span_x1) <= 2.0
                        ):
                            row_chars = [
                                ch
                                for ch in visible.chars
                                if top <= (ch["top"] + ch["bottom"]) / 2.0 <= bottom
                            ]
                            cand_cells: list[dict[str, Any]] = []
                            for col_idx, (col_x0, col_x1) in enumerate(body_cols):
                                col_chars = [
                                    ch
                                    for ch in row_chars
                                    if col_x0 <= (ch["x0"] + ch["x1"]) / 2.0 <= col_x1
                                ]
                                col_text = _clean(_extract_chars_text(col_chars) or "")
                                cand_cells.append(
                                    _bind_cell(
                                        row_index,
                                        col_idx,
                                        (col_x0, top, col_x1, bottom),
                                        col_text,
                                    )
                                )
                            non_empty = [c for c in cand_cells if c["text"]]
                            if len(non_empty) >= 2 and all(
                                len(c["source_element_ids"]) == 1 for c in non_empty
                            ):
                                projected = cand_cells
                    if projected is not None:
                        rows.append(projected)
                        continue
                    cells = []
                    for column, (bounds, value) in enumerate(zip(row.cells, values)):
                        if bounds is None:
                            cells.append(None)
                            continue
                        cells.append(_bind_cell(row_index, column, bounds, value))
                    # When a ruled band contains N >= 2 stacked unruled rows
                    # (missing horizontal dividers), at least two columns bind
                    # unambiguously to the same sequence of N distinct native
                    # row-line source IDs, and every populated column has
                    # exactly N lines each contained verbatim in the
                    # corresponding native row line. Split such bands into N
                    # 1:1-bound rows while leaving wrapped multi-line cells
                    # untouched.
                    raw_lines_by_col: list[list[str]] = [
                        [_clean(line) for line in (value or "").splitlines() if _clean(line)]
                        if bounds is not None
                        else []
                        for bounds, value in zip(row.cells, values)
                    ]
                    anchored_sequences: dict[tuple[str, ...], int] = defaultdict(int)
                    for c in cells:
                        if c is None:
                            continue
                        t_lines = c.get("text_lines") or ()
                        s_ids = tuple(c["source_element_ids"])
                        if len(t_lines) >= 2 and len(s_ids) == len(t_lines):
                            anchored_sequences[s_ids] += 1
                    split_rows: list[list[dict[str, Any] | None]] | None = None
                    if is_full_grid and anchored_sequences:
                        best_ids, anchor_count = max(
                            anchored_sequences.items(),
                            key=lambda kv: (kv[1], len(kv[0])),
                        )
                        n_sub = len(best_ids)
                        if anchor_count >= 2 and n_sub >= 2:
                            text_by_id = {
                                item.element_id: _clean(item.text)
                                for item in texts
                                if item.page == number and item.element_id in best_ids
                            }
                            populated_cols = [
                                col_idx
                                for col_idx, c in enumerate(cells)
                                if c is not None and c["text"]
                            ]
                            if (
                                len(text_by_id) == n_sub
                                and len(populated_cols) >= 2
                                and all(
                                    len(raw_lines_by_col[col_idx]) == n_sub
                                    and all(
                                        raw_lines_by_col[col_idx][k]
                                        in text_by_id[best_ids[k]]
                                        for k in range(n_sub)
                                    )
                                    for col_idx in populated_cols
                                )
                            ):
                                split_rows = []
                                for sub_idx, src_id in enumerate(best_ids):
                                    sub_cells: list[dict[str, Any] | None] = []
                                    for col_idx, c in enumerate(cells):
                                        if c is None:
                                            sub_cells.append(None)
                                            continue
                                        col_lines = raw_lines_by_col[col_idx]
                                        if col_lines:
                                            sub_cells.append({
                                                "element_id": f"{table_id}:r{row_index}_{sub_idx}:c{col_idx}",
                                                "text": col_lines[sub_idx],
                                                "evidence_kind": "derived-cell",
                                                "method": "pdf-ruled-cell-source-binding",
                                                "bbox_pt": list(c["bbox_pt"]),
                                                "source_element_ids": [src_id],
                                            })
                                        else:
                                            sub_cells.append({
                                                "element_id": f"{table_id}:r{row_index}_{sub_idx}:c{col_idx}",
                                                "text": "",
                                                "evidence_kind": "derived-cell",
                                                "method": "pdf-ruled-cell-source-binding",
                                                "bbox_pt": list(c["bbox_pt"]),
                                                "source_element_ids": [],
                                            })
                                    split_rows.append(sub_cells)
                    if split_rows is not None:
                        rows.extend(split_rows)
                    else:
                        rows.append(cells)
                    if is_full_grid:
                        seen_ruled_multi_col = True
                result[number].append({
                    "element_id": table_id,
                    "heading_element_id": heading.element_id,
                    "bbox_pt": bbox,
                    "method": "pdf-ruled-table-cells",
                    "coordinate_space": "displayed-bottom-origin-points",
                    "rows": rows,
                })
    return dict(result)
