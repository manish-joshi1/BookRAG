import json
import sys

from docling.datamodel.base_models import InputFormat
from docling.datamodel.pipeline_options import PdfPipelineOptions, TesseractCliOcrOptions
from docling.document_converter import DocumentConverter, PdfFormatOption

options = PdfPipelineOptions(artifacts_path="/opt/docling-models")
options.do_ocr = True
options.do_table_structure = True
options.ocr_options = TesseractCliOcrOptions(lang=["eng"])
converter = DocumentConverter(format_options={InputFormat.PDF: PdfFormatOption(pipeline_options=options)})

document = converter.convert(sys.argv[1]).document
pages = [{"page": n - 1, "text": document.export_to_markdown(page_no=n, traverse_pictures=True)} for n in sorted(document.pages)]
with open(sys.argv[2], "w") as f:
    json.dump(pages, f)
