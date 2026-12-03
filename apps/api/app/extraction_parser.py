import errno
import json
import resource
import signal
import subprocess
import sys
from pathlib import Path

from pypdf import PdfReader
from pypdf.errors import DependencyError, FileNotDecryptedError, LimitReachedError, PyPdfError

from app.extraction_limits import (
    MAX_PAGE_BYTES, MAX_PAGES, MAX_RESULT_BYTES, MAX_TEXT_BYTES, PARSE_SECONDS, ChildExit,
)
from app.extraction_ocr import MAX_OCR_PAGES, OcrLimit, recognize_page


def wall_deadline(_signum, _frame) -> None:
    raise OcrLimit


def apply_limits() -> None:
    signal.signal(signal.SIGALRM, wall_deadline)
    signal.setitimer(signal.ITIMER_REAL, PARSE_SECONDS)
    resource.setrlimit(resource.RLIMIT_CPU, (15, 16))
    resource.setrlimit(resource.RLIMIT_FSIZE, (MAX_RESULT_BYTES, MAX_RESULT_BYTES))
    if sys.platform == "linux":
        memory = 512 * 1024 * 1024
        resource.setrlimit(resource.RLIMIT_AS, (memory, memory))


def extract(source: Path, destination: Path) -> ChildExit:
    try:
        with source.open("rb") as stream, PdfReader(stream, strict=True) as reader:
            if reader.is_encrypted:
                return ChildExit.ENCRYPTED
            count = len(reader.pages)
            if count == 0:
                return ChildExit.INVALID_PDF
            if count > MAX_PAGES:
                return ChildExit.LIMIT
            texts = []
            ocr_pages = []
            total_bytes = 0
            for number, page in enumerate(reader.pages, 1):
                text = (page.extract_text() or "").replace("\x00", "").replace("\r\n", "\n").replace("\r", "\n")
                if not text.strip():
                    text = ""
                    if page.images:
                        ocr_pages.append(number)
                        if len(ocr_pages) > MAX_OCR_PAGES:
                            return ChildExit.LIMIT
                size = len(text.encode("utf-8"))
                total_bytes += size
                if size > MAX_PAGE_BYTES or total_bytes > MAX_TEXT_BYTES:
                    return ChildExit.LIMIT
                texts.append(text)
        for number in ocr_pages:
            text = recognize_page(source, number).replace("\x00", "")
            total_bytes += len(text.encode("utf-8"))
            if total_bytes > MAX_TEXT_BYTES:
                return ChildExit.LIMIT
            texts[number - 1] = text
        with destination.open("x", encoding="utf-8") as output:
            json.dump(texts, output, ensure_ascii=False)
    except (LimitReachedError, MemoryError, RecursionError, OcrLimit, subprocess.TimeoutExpired):
        return ChildExit.LIMIT
    except subprocess.CalledProcessError as error:
        if error.returncode in {-signal.SIGXCPU, -signal.SIGXFSZ}:
            return ChildExit.LIMIT
        raise
    except FileNotDecryptedError:
        return ChildExit.ENCRYPTED
    except (PyPdfError, DependencyError, ValueError, KeyError, IndexError, TypeError, OverflowError):
        return ChildExit.INVALID_PDF
    except OSError as error:
        if error.errno == errno.EFBIG:
            return ChildExit.LIMIT
        raise
    return ChildExit.OK


if __name__ == "__main__":
    apply_limits()
    sys.exit(extract(Path(sys.argv[1]), Path(sys.argv[2])))
