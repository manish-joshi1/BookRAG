import json
import logging
import os
import subprocess
import tempfile

from langchain_community.document_loaders import PyPDFLoader
from langchain_core.documents import Document

logger = logging.getLogger(__name__)

# Docling lives in its own virtualenv so it cannot clash with the app's packages
DOCLING_PYTHON = os.getenv("DOCLING_PYTHON", "/opt/docling/bin/python")
DOCLING_SCRIPT = os.getenv("DOCLING_SCRIPT", "/app/parser/run_docling.py")


def load_image(path):
    result = subprocess.run(["tesseract", path, "stdout", "-l", "eng"],
                            check=True, capture_output=True, text=True, timeout=600)
    if not result.stdout.strip():
        raise ValueError("No readable text in image")
    logger.info("Read image with Tesseract")
    return [Document(page_content=result.stdout, metadata={"source": path, "page": 0})]


def load_pdf(path):
    """Parse with Docling (layout + OCR); fall back to PyPDF if that fails"""
    if path.lower().endswith((".jpg", ".jpeg", ".png")):
        return load_image(path)
    try:
        with tempfile.TemporaryDirectory() as folder:
            out = os.path.join(folder, "pages.json")
            subprocess.run([DOCLING_PYTHON, DOCLING_SCRIPT, path, out],
                           check=True, capture_output=True, text=True, timeout=3600)
            with open(out) as f:
                pages = json.load(f)
        docs = [Document(page_content=p["text"], metadata={"source": path, "page": p["page"]})
                for p in pages if p["text"].strip()]
        if docs:
            logger.info(f"Parsed with Docling: {len(docs)} pages")
            return docs
        logger.warning("Docling found no text, using PyPDF")
    except subprocess.CalledProcessError as e:
        logger.warning(f"Docling failed, using PyPDF: {e.stderr[-500:]}")
    except Exception as e:
        logger.warning(f"Docling failed, using PyPDF: {e}")
    return PyPDFLoader(path).load()
