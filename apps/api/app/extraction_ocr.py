import os
import shutil
import subprocess
from pathlib import Path
from tempfile import TemporaryDirectory

from app.extraction_limits import MAX_PAGE_BYTES

MAX_OCR_PAGES = 8
MAX_RENDER_PIXELS = 2400
OCR_COMMAND_SECONDS = 8


class OcrLimit(Exception):
    pass


def ocr_environment() -> dict[str, str]:
    binaries = {}
    for name in ("pdftoppm", "tesseract"):
        executable = shutil.which(name)
        if executable is None:
            raise ValueError(f"Install {name} to run the PDF extraction worker")
        binaries[name.upper()] = str(Path(executable).resolve())
    return {**binaries, "OMP_THREAD_LIMIT": "1"}


def recognize_page(pdf: Path, number: int) -> str:
    with TemporaryDirectory(prefix="ocr-", dir=pdf.parent) as directory:
        image = Path(directory) / "page"
        subprocess.run(
            [os.environ["PDFTOPPM"], "-f", str(number), "-l", str(number), "-singlefile",
             "-cropbox", "-gray", "-scale-to", str(MAX_RENDER_PIXELS), str(pdf), str(image)],
            check=True, timeout=OCR_COMMAND_SECONDS, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
        )
        output = image.with_suffix(".txt")
        with output.open("xb") as stream:
            subprocess.run(
                [os.environ["TESSERACT"], str(image.with_suffix(".pgm")), "stdout", "-l", "eng", "--dpi", "300"],
                check=True, timeout=OCR_COMMAND_SECONDS, stdin=subprocess.DEVNULL, stdout=stream,
            )
        with output.open("rb") as stream:
            data = stream.read(MAX_PAGE_BYTES + 1)
        if len(data) > MAX_PAGE_BYTES:
            raise OcrLimit
        return data.decode("utf-8").strip()
