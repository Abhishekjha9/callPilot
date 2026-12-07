"""Bounded text extraction subprocess for PDF uploads."""
import io
import resource
import sys

from pypdf import PdfReader

MAX_TEXT = 300_000
MAX_PAGES = 120


def extract_pdf(data):
    if not data.startswith(b"%PDF-"):
        raise ValueError("Invalid PDF header.")
    reader = PdfReader(io.BytesIO(data))
    if reader.is_encrypted:
        raise ValueError("Encrypted PDFs are unsupported.")
    if len(reader.pages) > MAX_PAGES:
        raise ValueError(f"PDFs may contain up to {MAX_PAGES} pages.")
    pages = []
    count = 0
    for page in reader.pages:
        text = page.extract_text() or ""
        count += len(text)
        if count > MAX_TEXT:
            raise ValueError("PDF contains too much extracted text.")
        pages.append(text)
    return "\n\n".join(pages)


if __name__ == "__main__":
    resource.setrlimit(resource.RLIMIT_CPU, (9, 10))
    if sys.platform != "darwin":
        resource.setrlimit(resource.RLIMIT_AS, (512 * 1024 * 1024, 512 * 1024 * 1024))
    try:
        sys.stdout.write(extract_pdf(sys.stdin.buffer.read()))
    except ValueError as exc:
        # Only our fixed validation messages are intended for untrusted clients.
        if str(exc) in {"Invalid PDF header.", "Encrypted PDFs are unsupported.",
                        f"PDFs may contain up to {MAX_PAGES} pages.", "PDF contains too much extracted text."}:
            sys.stderr.write(str(exc))
        sys.exit(1)
    except Exception:
        sys.exit(1)
