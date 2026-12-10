#!/usr/bin/env python3
"""
splitmarks - Split PDF files at top-level bookmarks into separate files.
"""

import argparse
import re
import shutil
import subprocess
import sys
import unicodedata
from dataclasses import dataclass, field
from pathlib import Path

try:
    import pypdf
except ImportError:
    print("Error: pypdf is required. Install with: pip install pypdf", file=sys.stderr)
    sys.exit(1)

# Optional. jetredline ships textquality.py beside this script; when present,
# --check-text can distinguish a text layer that is missing from one that is
# present but corrupt, which take different ocrmypdf flags. Standalone
# installs simply keep the older density-only behaviour.
try:
    import textquality as _TEXTQUALITY
except ImportError:
    _TEXTQUALITY = None

__version__ = "2.2.1"


@dataclass
class Bookmark:
    """Represents a bookmark with its children."""

    title: str
    page_num: int
    children: list["Bookmark"] = field(default_factory=list)


def extract_case_number(text: str) -> str | None:
    """Extract an 8-digit case number from text."""
    match = re.search(r"(?<!\d)(\d{8})(?!\d)", text)
    return match.group(1) if match else None


def contains_case_number(text: str) -> bool:
    """Check if text contains an 8-digit number."""
    return bool(re.search(r"(?<!\d)\d{8}(?!\d)", text))


def sanitize_filename(title: str, max_length: int = 200) -> str:
    """
    Sanitize a bookmark title for use as a filename.

    - Replaces unsafe characters with hyphens
    - Normalizes unicode
    - Collapses whitespace to hyphens
    - Truncates at word boundary
    """
    # Normalize unicode to composed form
    title = unicodedata.normalize("NFC", title)

    # Replace unsafe filesystem characters with hyphens
    unsafe_chars = r'/\:*?"<>|'
    for char in unsafe_chars:
        title = title.replace(char, "-")

    # Collapse multiple whitespace/underscores/hyphens into single hyphen
    title = re.sub(r"[\s_-]+", "-", title)
    title = title.strip("-")

    # Truncate at word boundary if too long
    if len(title) > max_length:
        truncated = title[:max_length]
        # Find last hyphen to avoid cutting words
        last_hyphen = truncated.rfind("-")
        if last_hyphen > max_length // 2:
            title = truncated[:last_hyphen]
        else:
            title = truncated

    return title.strip("-") or "untitled"


def get_unique_filename(output_dir: Path, base_name: str, used_names: set) -> Path:
    """
    Generate a unique filename, adding counter for duplicates.

    Returns paths like: title.pdf, title-1.pdf, title-2.pdf
    """
    candidate = base_name
    counter = 0

    while candidate.lower() in used_names:
        counter += 1
        candidate = f"{base_name}-{counter}"

    used_names.add(candidate.lower())
    return output_dir / f"{candidate}.pdf"


def _parse_outline_items(reader: pypdf.PdfReader, items) -> list[Bookmark]:
    """Recursively parse outline items into Bookmark objects."""
    bookmarks = []
    pending_parent: Bookmark | None = None

    for item in items:
        if isinstance(item, list):
            # Sub-list represents children of the previous bookmark
            if pending_parent is not None:
                pending_parent.children = _parse_outline_items(reader, item)
        else:
            # Destination object
            try:
                page_num = reader.get_destination_page_number(item)
            except Exception:
                continue
            pending_parent = Bookmark(
                title=str(item.title), page_num=page_num, children=[]
            )
            bookmarks.append(pending_parent)

    return bookmarks


def parse_outline_tree(reader: pypdf.PdfReader) -> list[Bookmark]:
    """
    Parse the PDF outline into a tree of Bookmark objects.

    Returns list of top-level Bookmark objects, each with nested children.
    """
    try:
        outline = reader.outline
        if not outline:
            return []
        return _parse_outline_items(reader, outline)
    except Exception:
        return []


def get_top_level_bookmarks(bookmarks: list[Bookmark]) -> list[tuple[str, int]]:
    """
    Extract just the top-level bookmark info for splitting.

    Returns list of (title, page_number) tuples, sorted by page number.
    """
    result = [(b.title, b.page_num) for b in bookmarks]
    result.sort(key=lambda x: x[1])
    return result


def print_bookmark_tree(bookmark: Bookmark, indent: int = 0) -> None:
    """Print a bookmark and its children with indentation."""
    prefix = "  " * indent + ("- " if indent > 0 else "")
    print(f"    {prefix}{bookmark.title}")
    for child in bookmark.children:
        print_bookmark_tree(child, indent + 1)


def _add_outline_recursive(
    writer: pypdf.PdfWriter,
    children: list[Bookmark],
    parent_ref,
    start_page: int,
    end_page: int,
) -> None:
    """Recursively add child bookmarks to the writer."""
    for child in children:
        if start_page <= child.page_num <= end_page:
            adjusted = child.page_num - start_page
            ref = writer.add_outline_item(child.title, adjusted, parent=parent_ref)
            _add_outline_recursive(
                writer, child.children, ref, start_page, end_page
            )


def add_bookmarks_to_writer(
    writer: pypdf.PdfWriter,
    bookmark: Bookmark,
    start_page: int,
    end_page: int,
    parent_ref=None,
) -> None:
    """
    Recursively add a bookmark and its children to the output PDF.

    Only includes bookmarks whose pages fall within the given range.
    Page numbers are adjusted relative to start_page.
    """
    if start_page <= bookmark.page_num <= end_page:
        adjusted_page = bookmark.page_num - start_page
        ref = writer.add_outline_item(
            bookmark.title, adjusted_page, parent=parent_ref
        )
        _add_outline_recursive(
            writer, bookmark.children, ref, start_page, end_page
        )


def calculate_page_ranges(
    bookmarks: list[tuple[str, int]], total_pages: int
) -> list[tuple[str, int, int]]:
    """
    Calculate page ranges for each bookmark section.

    Returns list of (title, start_page, end_page) tuples.
    end_page is inclusive.
    """
    ranges = []

    for i, (title, start_page) in enumerate(bookmarks):
        if i + 1 < len(bookmarks):
            # End at page before next bookmark
            end_page = bookmarks[i + 1][1] - 1
        else:
            # Last bookmark goes to end of document
            end_page = total_pages - 1

        # Ensure valid range
        if end_page >= start_page:
            ranges.append((title, start_page, end_page))

    return ranges


def calculate_child_page_ranges(
    parent: Bookmark, parent_end_page: int
) -> list[tuple[str, int, int, Bookmark]]:
    """
    Calculate page ranges for each child bookmark within a parent's span.

    Returns list of (child_title, start_page, end_page, child_bookmark) tuples.
    end_page is inclusive.
    """
    if not parent.children:
        return []

    children_sorted = sorted(parent.children, key=lambda b: b.page_num)
    ranges = []

    for i, child in enumerate(children_sorted):
        start_page = child.page_num
        if i + 1 < len(children_sorted):
            end_page = children_sorted[i + 1].page_num - 1
        else:
            end_page = parent_end_page

        if end_page >= start_page:
            ranges.append((child.title, start_page, end_page, child))

    return ranges


def split_pdf(
    input_path: Path,
    output_dir: Path,
    verbose: int = 0,
    dry_run: bool = False,
    match: str | None = None,
    no_clobber: bool = False,
    created: list[Path] | None = None,
) -> int:
    """
    Split a PDF at top-level bookmarks into separate files.

    Args:
        verbose: Verbosity level (0=quiet, 1=progress, 2=include bookmark tree).
        match: If provided, only extract bookmarks containing this string (case-insensitive).
        no_clobber: If True, prepend 8-digit case number to output files that don't
            already contain one. Uses number from input filename, or starts at 00000000
            and increments until finding an unused filename.
        created: If given, the path of each file actually written is appended
            to it (nothing is appended in dry-run mode). Lets the caller act
            on this run's output without re-reading the output directory,
            which may hold other PDFs.

    Returns the number of files created (or would be created in dry-run mode).
    """
    # Read the input PDF
    try:
        reader = pypdf.PdfReader(input_path)
    except pypdf.errors.PdfReadError as e:
        print(f"Error: Cannot read PDF file: {e}", file=sys.stderr)
        sys.exit(1)
    except Exception as e:
        print(f"Error: Failed to open PDF: {e}", file=sys.stderr)
        sys.exit(1)

    total_pages = len(reader.pages)
    if verbose >= 1:
        print(f"Opened {input_path.name} ({total_pages} pages)")

    # Parse full bookmark tree
    bookmark_tree = parse_outline_tree(reader)

    if not bookmark_tree:
        print("Error: No top-level bookmarks found in PDF", file=sys.stderr)
        sys.exit(1)

    # Get top-level bookmarks for splitting
    top_level = get_top_level_bookmarks(bookmark_tree)

    if verbose >= 1:
        print(f"Found {len(top_level)} top-level bookmark(s)")

    # Calculate page ranges
    ranges = calculate_page_ranges(top_level, total_pages)

    # Filter by match string if provided
    # ranges_ext carries (title, start_page, end_page, child_bookmark_or_none)
    ranges_ext: list[tuple[str, int, int, Bookmark | None]] = [
        (t, s, e, None) for t, s, e in ranges
    ]
    if match:
        match_lower = match.lower()
        # Try top-level first
        filtered = [r for r in ranges_ext if match_lower in r[0].lower()]
        if filtered:
            if verbose >= 1:
                print(f"Filtered to {len(filtered)} top-level bookmark(s) matching '{match}'")
            ranges_ext = filtered
        else:
            # Fall back to second-level (child) bookmarks
            child_matches: list[tuple[str, int, int, Bookmark | None]] = []
            bookmark_by_title_tmp = {b.title: b for b in bookmark_tree}
            for title, start_page, end_page in ranges:
                parent_bm = bookmark_by_title_tmp.get(title)
                if not parent_bm or not parent_bm.children:
                    continue
                child_ranges = calculate_child_page_ranges(parent_bm, end_page)
                for child_title, cs, ce, child_bm in child_ranges:
                    if match_lower in child_title.lower():
                        if verbose >= 1:
                            print(f"Matched child bookmark '{child_title}' under '{title}'")
                        child_matches.append((child_title, cs, ce, child_bm))
            if not child_matches:
                print(f"Error: No bookmarks matching '{match}'", file=sys.stderr)
                sys.exit(1)
            if verbose >= 1:
                print(f"Filtered to {len(child_matches)} child bookmark(s) matching '{match}'")
            ranges_ext = child_matches

    # Create output directory if needed (unless dry-run)
    if not dry_run:
        output_dir.mkdir(parents=True, exist_ok=True)

    # Extract case number from input filename if using no-clobber
    base_case_number = None
    if no_clobber:
        base_case_number = extract_case_number(input_path.name)
        if base_case_number:
            if verbose >= 1:
                print(f"Using case number {base_case_number} from input filename")
        else:
            if verbose >= 1:
                print("No case number in input filename, will auto-generate if needed")

    # Track used filenames to handle duplicates
    used_names: set[str] = set()
    files_created = 0

    # Create a mapping from top-level title to its Bookmark object
    bookmark_by_title = {b.title: b for b in bookmark_tree}

    for title, start_page, end_page, child_bookmark in ranges_ext:
        # Generate safe filename
        safe_name = sanitize_filename(title)

        # Handle no-clobber: prepend case number if needed, check for existing files
        if no_clobber and not contains_case_number(safe_name):
            if base_case_number:
                # Use case number from input filename
                candidate_name = f"{base_case_number}_{safe_name}"
                output_path = get_unique_filename(output_dir, candidate_name, used_names)
            else:
                # No case number in input, find an unused number
                case_num = 0
                while True:
                    candidate_name = f"{case_num:08d}_{safe_name}"
                    output_path = output_dir / f"{candidate_name}.pdf"
                    if not output_path.exists() and candidate_name.lower() not in used_names:
                        used_names.add(candidate_name.lower())
                        break
                    case_num += 1
        else:
            output_path = get_unique_filename(output_dir, safe_name, used_names)

        page_count = end_page - start_page + 1

        if dry_run:
            print(f"Would create: {output_path.name}")
            print(f"  Pages {start_page + 1}-{end_page + 1} ({page_count} page(s))")
            print(f"  Bookmark: {title}")
            if verbose >= 2:
                if child_bookmark and child_bookmark.children:
                    print("  Bookmarks:")
                    for sub in child_bookmark.children:
                        print_bookmark_tree(sub, indent=1)
                elif title in bookmark_by_title:
                    print("  Bookmarks:")
                    print_bookmark_tree(bookmark_by_title[title])
        else:
            if verbose >= 1:
                print(f"Creating: {output_path.name}")
                print(f"  Pages {start_page + 1}-{end_page + 1} ({page_count} page(s))")
                if verbose >= 2:
                    if child_bookmark and child_bookmark.children:
                        print("  Bookmarks:")
                        for sub in child_bookmark.children:
                            print_bookmark_tree(sub, indent=1)
                    elif title in bookmark_by_title:
                        print("  Bookmarks:")
                        print_bookmark_tree(bookmark_by_title[title])

            # Create new PDF with the page range.
            # Use .append() rather than .add_page(): pypdf rebuilds /Resources
            # from only what the included pages reference. add_page() inherits
            # the source page's full /Resources, so every split would carry the
            # entire source PDF's resource pool (3x+ output bloat on large
            # packets). import_outline=False because bookmarks are added
            # manually below via add_bookmarks_to_writer.
            writer = pypdf.PdfWriter()
            writer.append(
                reader,
                pages=(start_page, end_page + 1),
                import_outline=False,
            )

            # Add bookmarks to output
            if child_bookmark:
                # Child match: add the child's sub-children as top-level bookmarks
                for sub in child_bookmark.children:
                    add_bookmarks_to_writer(
                        writer, sub, start_page, end_page
                    )
            elif title in bookmark_by_title:
                # Top-level match: promote children to top level as before
                top_bookmark = bookmark_by_title[title]
                for child in top_bookmark.children:
                    add_bookmarks_to_writer(
                        writer, child, start_page, end_page
                    )

            # Remove unreferenced objects (images/fonts from other sections).
            # compress_identical_objects was added in pypdf 4.0; skip it on
            # older versions rather than crashing. Called with no arguments:
            # both removals are on by default in every version that has the
            # method, and pypdf 7.0 renamed the keywords (remove_identicals
            # -> remove_duplicates, remove_orphans -> remove_unreferenced)
            # and raises DeprecationError on the old names.
            if hasattr(writer, "compress_identical_objects"):
                writer.compress_identical_objects()

            try:
                with open(output_path, "wb") as f:
                    writer.write(f)
            except PermissionError:
                print(
                    f"Error: Permission denied writing to {output_path}",
                    file=sys.stderr,
                )
                sys.exit(1)
            except OSError as e:
                print(f"Error: Failed to write {output_path}: {e}", file=sys.stderr)
                sys.exit(1)

            if created is not None:
                created.append(output_path)

        files_created += 1

    return files_created


def check_text_layer(
    pdf_path: Path,
    min_chars_per_page: int = 50,
) -> dict:
    """Check whether a PDF has extractable text or appears image-scanned.

    Uses ``pdftotext`` (poppler) for extraction — the same tool subagents
    use — so the check reflects what they will actually get.  Degrades to
    "can't check, assume OK" if pdftotext is unavailable or the page count
    can't be read.

    Density alone cannot see a text layer that is present but *garbage* —
    the Acrobat "Paper Capture" and Google Books cases, where a scan yields
    plenty of characters of confident nonsense.  That distinction matters
    because ``ocrmypdf --skip-text`` is a silent no-op on such a file.  When
    the optional ``textquality`` module is importable (jetredline ships it
    alongside this script), it is consulted for that second judgment and the
    remedy is reported accordingly.  Without it, behaviour is unchanged.

    Returns a dict::

        {
            "path": str,
            "total_pages": int,
            "total_chars": int,
            "avg_chars": float,
            "has_text": bool,
            "quality_state": str | None,   # textquality state, if available
            "ocr_args": list[str] | None,  # flags for ocrmypdf, if needed
        }
    """
    # Page count via pypdf. A file we just wrote should always open, but a
    # failure here means "unknown", not "image-scanned" — never warn on it.
    try:
        total_pages = len(pypdf.PdfReader(pdf_path).pages)
    except Exception:
        total_pages = 0

    pdftotext_bin = shutil.which("pdftotext")
    if not pdftotext_bin or not total_pages:
        return {
            "path": str(pdf_path),
            "total_pages": total_pages,
            "total_chars": -1,
            "avg_chars": -1,
            "has_text": True,  # can't check — assume OK
            "quality_state": None,
            "ocr_args": None,
        }

    # Run pdftotext to stdout
    try:
        result = subprocess.run(
            [pdftotext_bin, str(pdf_path), "-"],
            capture_output=True,
            timeout=30,
        )
        text = result.stdout.decode("utf-8", errors="replace").strip()
    except (subprocess.TimeoutExpired, OSError):
        text = ""

    total_chars = len(text)
    avg_chars = total_chars / total_pages if total_pages else 0
    dense_enough = avg_chars >= min_chars_per_page

    quality_state = None
    ocr_args = None
    if dense_enough:
        scored = _score_quality(text, total_pages, min_chars_per_page)
        if scored:
            quality_state = scored["state"]
            ocr_args = scored["ocr_args"]
    elif _TEXTQUALITY:
        ocr_args = ["--skip-text"]
        quality_state = "no-text-layer"

    return {
        "path": str(pdf_path),
        "total_pages": total_pages,
        "total_chars": total_chars,
        "avg_chars": round(avg_chars, 1),
        # A dense but corrupt layer is NOT usable text, so it fails this
        # check the same way an image-only file does.
        "has_text": dense_enough and quality_state != "text-layer-corrupt",
        "quality_state": quality_state,
        "ocr_args": ocr_args,
    }


def _score_quality(text: str, pages: int, min_chars: int):
    """Consult the optional ``textquality`` module; return None if absent."""
    if not _TEXTQUALITY:
        return None
    try:
        return _TEXTQUALITY.score_text(text, page_count=pages,
                                       min_chars_per_page=min_chars)
    except Exception:
        return None


def check_text_layers(
    directory: Path,
    min_chars_per_page: int = 50,
    verbose: bool = False,
    paths: list[Path] | None = None,
) -> list[dict]:
    """Check PDFs for extractable text layers.

    With ``paths``, checks exactly those files: the ones a split just wrote.
    Without it, checks every PDF in ``directory``, which with ``-o .`` (or any
    directory that already held PDFs) includes files the run did not create.

    Returns a list of result dicts (see :func:`check_text_layer`).
    Prints warnings to stderr for files that appear image-scanned.
    """
    results = []
    targets = directory.glob("*.pdf") if paths is None else paths
    for pdf_path in sorted(targets):
        result = check_text_layer(pdf_path, min_chars_per_page)
        results.append(result)
        if not result["has_text"]:
            name = pdf_path.name
            avg = result["avg_chars"]
            pages = result["total_pages"]
            out = f"{Path(name).stem}.ocr.pdf"
            if result.get("quality_state") == "text-layer-corrupt":
                # The dangerous case: plenty of text, none of it trustworthy.
                # --skip-text would skip every page and report success.
                print(
                    f"WARNING: {name} ({pages} pages) has a text layer that "
                    f"is present but CORRUPT (avg {avg} chars/page of "
                    f"unreliable OCR). --skip-text would be a no-op here. "
                    f"Run: ocrmypdf --force-ocr '{name}' '{out}'",
                    file=sys.stderr,
                )
            else:
                flags = " ".join(result.get("ocr_args") or ["--skip-text"])
                print(
                    f"WARNING: {name} ({pages} pages) appears image-scanned "
                    f"(avg {avg} chars/page). Text extraction will be "
                    f"unreliable. Run: ocrmypdf {flags} '{name}' '{out}'",
                    file=sys.stderr,
                )
        elif verbose:
            name = pdf_path.name
            avg = result["avg_chars"]
            print(f"  {name}: text OK (avg {avg} chars/page)", file=sys.stderr)
    return results


def main() -> None:
    """CLI entry point."""
    parser = argparse.ArgumentParser(
        prog="splitmarks",
        description="Split a PDF file at top-level bookmarks into separate files.",
    )
    parser.add_argument(
        "--version",
        action="version",
        version=f"%(prog)s {__version__}",
    )
    parser.add_argument(
        "input_pdf",
        type=Path,
        help="PDF file to split",
    )
    parser.add_argument(
        "-o",
        "--output-dir",
        type=Path,
        default=Path.cwd(),
        help="Output directory (default: current directory)",
    )
    parser.add_argument(
        "-v",
        "--verbose",
        action="count",
        default=0,
        help="Increase verbosity (-v for progress, -vv for bookmark tree)",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Preview splits without creating files",
    )
    parser.add_argument(
        "-m",
        "--match",
        type=str,
        help="Only extract bookmarks containing this string (case-insensitive)",
    )
    parser.add_argument(
        "--no-clobber",
        action="store_true",
        help="Avoid filename collisions by prepending case number from input filename, or auto-incrementing from 00000000",
    )
    parser.add_argument(
        "--check-text",
        action="store_true",
        help="After splitting, check each output PDF for extractable text and warn about image-scanned files",
    )

    args = parser.parse_args()

    # Validate input file
    if not args.input_pdf.exists():
        print(f"Error: File not found: {args.input_pdf}", file=sys.stderr)
        sys.exit(1)

    if not args.input_pdf.is_file():
        print(f"Error: Not a file: {args.input_pdf}", file=sys.stderr)
        sys.exit(1)

    # Run the split
    created: list[Path] = []
    count = split_pdf(
        input_path=args.input_pdf,
        output_dir=args.output_dir,
        verbose=args.verbose,
        dry_run=args.dry_run,
        match=args.match,
        no_clobber=args.no_clobber,
        created=created,
    )

    # Summary
    action = "Would create" if args.dry_run else "Created"
    print(f"\n{action} {count} file(s)")

    # Text layer check on output files
    if args.check_text and not args.dry_run and count > 0:
        print()
        results = check_text_layers(
            args.output_dir, verbose=args.verbose >= 1, paths=created
        )
        scanned = [r for r in results if not r["has_text"]]
        if scanned:
            print(
                f"\n{len(scanned)} of {len(results)} file(s) appear image-scanned.",
                file=sys.stderr,
            )


if __name__ == "__main__":
    main()
