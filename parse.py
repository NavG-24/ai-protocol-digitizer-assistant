"""Page-level PDF parsing with PyMuPDF: text per page, page images, and highlights.
Page numbers are 1-based PDF page numbers (the first page of the file is 1),
which is what every citation in the app refers to."""

import pymupdf


def page_texts(pdf_bytes):
    """List of page texts; index 0 is PDF page 1."""
    with pymupdf.open(stream=pdf_bytes, filetype="pdf") as doc:
        return [page.get_text() for page in doc]


def render(pdf_bytes, page, highlight=None, zoom=1.6):
    """PNG of one page. highlight is text to mark in yellow if it is found on the page
    (long text is matched on its first words, since PDF line breaks split it)."""
    with pymupdf.open(stream=pdf_bytes, filetype="pdf") as doc:
        p = doc[page - 1]
        if highlight:
            words = " ".join(str(highlight).split())
            hits = p.search_for(words)
            if not hits and len(words) > 60:
                hits = p.search_for(" ".join(words.split()[:8]))
            for rect in hits:
                p.add_highlight_annot(rect)
        return p.get_pixmap(matrix=pymupdf.Matrix(zoom, zoom)).tobytes("png")


class BadPDF(ValueError):
    """A file the app cannot read as a protocol, with a message meant for the user."""


SCANNED_CHARS_PER_PAGE = 200   # below this on average, the PDF is almost certainly scanned images


def inspect(pdf_bytes):
    """Basic facts about an uploaded file, checked before anything else runs:
    {"pages": n, "chars": total text characters, "scanned": bool, "megabytes": size}.
    Raises BadPDF with a plain reason when the file cannot be used."""
    if not pdf_bytes:
        raise BadPDF("The file is empty.")
    try:
        doc = pymupdf.open(stream=pdf_bytes, filetype="pdf")
    except Exception as e:
        raise BadPDF("This file could not be opened as a PDF. Check that it is a protocol PDF "
                     "and not another kind of file renamed to .pdf.") from e
    with doc:
        if doc.needs_pass:
            raise BadPDF("This PDF is password-protected. Remove the password (or download an "
                         "unprotected copy), then upload it again.")
        if doc.page_count == 0:
            raise BadPDF("This PDF has no pages.")
        try:
            chars = sum(len(page.get_text().strip()) for page in doc)
        except Exception as e:
            raise BadPDF("The text of this PDF could not be read; the file may be damaged.") from e
        n = doc.page_count
    return {"pages": n, "chars": chars, "scanned": chars / n < SCANNED_CHARS_PER_PAGE,
            "megabytes": round(len(pdf_bytes) / 1_048_576, 1)}
