"""Side-by-side text and link diff utilities for silent-edit detection."""

from __future__ import annotations

from difflib import SequenceMatcher
from textwrap import wrap
from typing import Any

from .text_utils import split_sentences


def compute_sentence_diff(
    old_text: str,
    new_text: str,
    revision_prefix: str = "REV",
) -> list[dict[str, str]]:
    """Compare old vs. new text sentence-by-sentence and return change entries."""
    old_sentences = split_sentences(old_text)
    new_sentences = split_sentences(new_text)

    matcher = SequenceMatcher(None, old_sentences, new_sentences)
    changes: list[dict[str, str]] = []
    change_idx = 0

    for tag, i1, i2, j1, j2 in matcher.get_opcodes():
        if tag == "equal":
            continue

        old_slice = old_sentences[i1:i2]
        new_slice = new_sentences[j1:j2]
        pair_count = max(len(old_slice), len(new_slice))

        for k in range(pair_count):
            change_idx += 1
            old_s = old_slice[k] if k < len(old_slice) else ""
            new_s = new_slice[k] if k < len(new_slice) else ""
            op = (
                "replace"
                if old_s and new_s
                else ("delete" if old_s else "insert")
            )
            changes.append(
                {
                    "op": op,
                    "old_id": f"{revision_prefix}-OLD-{i1 + k + 1}" if old_s else "",
                    "old_text": old_s,
                    "new_id": f"{revision_prefix}-NEW-{j1 + k + 1}" if new_s else "",
                    "new_text": new_s,
                }
            )

    return changes


def compute_link_diff(
    old_links: list[str],
    new_links: list[str],
) -> tuple[list[str], list[str]]:
    """Return (removed_links, added_links) sorted deterministically."""
    old_set = {link for link in old_links if link}
    new_set = {link for link in new_links if link}
    return sorted(old_set - new_set), sorted(new_set - old_set)


def _wrap_cell(text: str, width: int) -> list[str]:
    if not text:
        return [""]
    lines: list[str] = []
    for raw_line in text.splitlines() or [""]:
        wrapped = wrap(raw_line, width=width, break_long_words=True, break_on_hyphens=False)
        lines.extend(wrapped or [""])
    return lines


def format_side_by_side_diff(
    old_label: str,
    new_label: str,
    old_title: str,
    new_title: str,
    sentence_changes: list[dict[str, Any]],
    removed_links: list[str],
    added_links: list[str],
    col_width: int = 46,
) -> str:
    """Format old vs. new headline, text sentences, and links side-by-side."""
    divider = f"+-{'-' * col_width}-+-{'-' * col_width}-+"
    lines: list[str] = [
        divider,
        f"| {old_label[:col_width]:<{col_width}} | {new_label[:col_width]:<{col_width}} |",
        divider,
    ]

    def add_pair(left: str, right: str) -> None:
        left_lines = _wrap_cell(left, col_width)
        right_lines = _wrap_cell(right, col_width)
        rows = max(len(left_lines), len(right_lines))
        for idx in range(rows):
            l_val = left_lines[idx] if idx < len(left_lines) else ""
            r_val = right_lines[idx] if idx < len(right_lines) else ""
            lines.append(f"| {l_val:<{col_width}} | {r_val:<{col_width}} |")

    if old_title.strip() != new_title.strip():
        add_pair(f"[TITLE OLD] {old_title}", f"[TITLE NEW] {new_title}")
        lines.append(divider)

    for item in sentence_changes:
        old_id = item.get("old_id", "")
        new_id = item.get("new_id", "")
        old_txt = item.get("old_text", "")
        new_txt = item.get("new_text", "")
        left = f"[{old_id}] {old_txt}" if old_txt else "(none)"
        right = f"[{new_id}] {new_txt}" if new_txt else "(removed)"
        add_pair(left, right)
        lines.append(divider)

    if removed_links or added_links:
        link_rows = max(len(removed_links), len(added_links))
        for idx in range(link_rows):
            l_link = f"- LINK: {removed_links[idx]}" if idx < len(removed_links) else ""
            r_link = f"+ LINK: {added_links[idx]}" if idx < len(added_links) else ""
            add_pair(l_link, r_link)
        lines.append(divider)

    return "\n".join(lines)
