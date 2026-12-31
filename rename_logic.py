"""
Rename logic for Kavita-compatible comic filenames.

Pure filesystem renaming (os.rename). Does NOT open or modify CBZ archives.

Kavita naming rules (from wiki):
- Series name first, then volume marker (v<#>), then issue marker (# or c<#>)
- Year in () or {} separates runs
- Metadata (ComicInfo.xml) beats filename, but filename is the fallback
- Kavita doesn't care about # before issue numbers
- SP<#> marks specials (capital SP only)
- 

"""

import os
import re
import logging
from typing import Optional, Tuple, List, Dict, NamedTuple


class ParseResult(NamedTuple):
    """Result of parsing a comic filename."""
    series: Optional[str]
    volume: Optional[str]
    issue: Optional[str]
    year: Optional[str]
    is_special: bool
    confidence: float
    raw_issue: Optional[str]
    skip_reason: Optional[str]


def parse_messy_filename(filename: str) -> ParseResult:
    """
    Parse a messy .cbz filename into series, volume, issue, year.
    """
    if not filename.lower().endswith(('.cbz', '.cbr')):
        return ParseResult(None, None, None, None, False, 0.0, None,
                           "Not a .cbz or .cbr file")

    name = filename[:-4]
    is_special = False
    skip_reason: Optional[str] = None

    # --- 0. Strip Windows copy suffixes: " - Copy", " - Copy (2)", etc. ---
    name = re.sub(r'\s*-\s*Copy(\s*\(\d+\))?$', '', name, flags=re.IGNORECASE)

    # --- 1. Extract year from {YYYY}, {YYYY extra}, (YYYY), or (YYYY extra) ---
    year: Optional[str] = None
    year_pattern = re.compile(r'[\(\{].*?(19\d{2}|20\d{2}).*?[\)\}]')
    year_match = year_pattern.search(name)
    if year_match:
        year = year_match.group(1)
        name = name.replace(year_match.group(0), ' ')

    # --- 2. Strip remaining parenthetical junk tags ---
    name = re.sub(r'[\(\{][^\)\}]*[\)\}]', ' ', name)

    # --- 3. Strip (of N) markers ---
    name = re.sub(r'\bof\s+\d+\b', ' ', name, flags=re.IGNORECASE)

    # --- 4. Detect SP special marker ---
    sp_match = re.search(r'\bSP(\d+)', name, re.IGNORECASE)
    if sp_match:
        is_special = True
        issue = sp_match.group(1)
        raw_issue = issue
        name = name.replace(sp_match.group(0), ' ')
    else:
        issue = None
        raw_issue = None

    # --- 5. Detect volume marker v<#> ---
    volume: Optional[str] = None
    vol_match = re.search(r'\bv(\d+)', name, re.IGNORECASE)
    if vol_match:
        volume = vol_match.group(1)
        name = name.replace(vol_match.group(0), ' ')

    # --- 6. Detect issue number ---
    if issue is None:
        hash_match = re.search(r'#\s*(\d+(?:\.\w+)?)', name)
        if hash_match:
            issue = hash_match.group(1)
            raw_issue = issue
            name = name.replace(hash_match.group(0), ' ')

    if issue is None:
        tokens = name.split()
        for i in range(len(tokens) - 1, -1, -1):
            tok = tokens[i]
            if re.match(r'^\d+(?:\.\w+)?$', tok):
                issue = tok
                raw_issue = issue
                tokens.pop(i)
                name = ' '.join(tokens)
                break

    # --- 7. Clean up series name ---
    series = name.strip()
    series = re.sub(r'\s+', ' ', series)
    series = series.strip(' -_.')

    # --- Confidence scoring ---
    confidence = 0.0
    if series:
        confidence += 0.4
    if issue:
        confidence += 0.4
    if volume:
        confidence += 0.1
    if year:
        confidence += 0.1

    # --- Skip reasons ---
    if not issue:
        skip_reason = "No issue number found"
    elif not series:
        skip_reason = "No series name found"

    return ParseResult(
        series=series or None,
        volume=volume,
        issue=issue,
        year=year,
        is_special=is_special,
        confidence=round(confidence, 2),
        raw_issue=raw_issue,
        skip_reason=skip_reason,
    )


def build_kavita_name(
    series: str,
    volume: Optional[str],
    issue: str,
    year: Optional[str],
    *,
    include_volume: bool = True,
    include_hash: bool = True,
    zero_pad_issue: bool = True,
    include_year: bool = True,
    ext: str = '.cbz',
) -> str:
    """
    Build a Kavita-friendly filename from parsed parts.
    """
    parts = [series.strip()]

    if include_volume and volume:
        parts.append(f"v{volume}")

    issue_str = issue
    if zero_pad_issue and issue_str:
        if re.match(r'^\d+$', issue_str):
            issue_str = issue_str.zfill(3)

    if include_hash:
        parts.append(f"#{issue_str}")
    else:
        parts.append(issue_str)

    if include_year and year:
        parts.append(f"({year})")

    return ' '.join(parts) + ext


def preview_renames(
    directory: str,
    *,
    include_volume: bool = True,
    include_hash: bool = True,
    zero_pad_issue: bool = True,
    include_year: bool = True,
) -> List[Dict]:
    """
    Scan a directory for .cbz files and preview what they would be renamed to.

    Does NOT rename any files.
    """
    results: List[Dict] = []

    if not os.path.isdir(directory):
        return results

    comic_files = []
    for dirpath, _, filenames in os.walk(directory):
        for fn in filenames:
            if fn.lower().endswith(('.cbz', '.cbr')):
                comic_files.append(os.path.join(dirpath, fn))

    comic_files.sort()

    for old_path in comic_files:
        old_name = os.path.basename(old_path)
        parse_result = parse_messy_filename(old_name)

        entry: Dict = {
            'old_path': old_path,
            'old_name': old_name,
            'new_name': None,
            'new_path': None,
            'parse_result': parse_result,
            'skip_reason': parse_result.skip_reason,
            'would_change': False,
        }

        if parse_result.skip_reason:
            results.append(entry)
            continue

        _, ext = os.path.splitext(old_name)
        new_name = build_kavita_name(
            series=parse_result.series or '',
            volume=parse_result.volume,
            issue=parse_result.issue or '',
            year=parse_result.year,
            include_volume=include_volume,
            include_hash=include_hash,
            zero_pad_issue=zero_pad_issue,
            include_year=include_year,
            ext=ext,
        )

        if new_name == old_name:
            entry['new_name'] = new_name
            entry['new_path'] = old_path
            entry['would_change'] = False
        else:
            new_path = os.path.join(os.path.dirname(old_path), new_name)
            collision = os.path.exists(new_path) and new_path != old_path
            if collision:
                entry['skip_reason'] = f"Target already exists: {new_name}"
                entry['new_name'] = new_name
                entry['new_path'] = new_path
                entry['would_change'] = False
            else:
                entry['new_name'] = new_name
                entry['new_path'] = new_path
                entry['would_change'] = True

        results.append(entry)

    return results


def apply_renames(
    entries: List[Dict],
    cancel_check=None,
) -> Tuple[int, int, List[str]]:
    """
    Apply renames from a preview list.
    """
    renamed = 0
    skipped = 0
    messages: List[str] = []

    for entry in entries:
        if cancel_check and cancel_check():
            messages.append("Cancelled by user.")
            break

        if not entry['would_change']:
            skipped += 1
            if entry['skip_reason']:
                messages.append(f"SKIP {entry['old_name']}: {entry['skip_reason']}")
            else:
                messages.append(f"UNCHANGED {entry['old_name']}")
            continue

        old_path = entry['old_path']
        new_path = entry['new_path']

        try:
            os.rename(old_path, new_path)
            renamed += 1
            messages.append(f"RENAMED {entry['old_name']} -> {entry['new_name']}")
            logging.info(f"Renamed '{entry['old_name']}' to '{entry['new_name']}'")
        except OSError as e:
            skipped += 1
            msg = f"FAILED {entry['old_name']}: {e}"
            messages.append(msg)
            logging.error(msg)

    return renamed, skipped, messages