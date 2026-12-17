FROM python:3.11-slim
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
WORKDIR /app
RUN apt-get update && apt-get install -y --no-install-recommends libpq5 libgl1 libglib2.0-0 tesseract-ocr tesseract-ocr-eng && rm -rf /var/lib/apt/lists/*
RUN python -m venv /opt/docling \
 && /opt/docling/bin/pip install --no-cache-dir torch torchvision --index-url https://download.pytorch.org/whl/cpu \
 && /opt/docling/bin/pip install --no-cache-dir docling==2.158.0 rapidocr==3.10.1 onnxruntime
RUN /opt/docling/bin/docling-tools models download -o /opt/docling-models layout tableformer
COPY requirements.txt .
RUN grep -vi '^docling' requirements.txt > /tmp/requirements-api.txt \
 && pip install --no-cache-dir -r /tmp/requirements-api.txt "psycopg[binary]>=3.1"
COPY parser ./parser
COPY app ./app
COPY workers ./workers
EXPOSE 8000
CMD ["python", "-m", "app.main"]