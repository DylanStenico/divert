FROM python:3.11-slim

WORKDIR /app

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PLAYWRIGHT_BROWSERS_PATH=/opt/pw-browsers

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt \
    && patchright install --with-deps chromium

COPY . .

# Sostituisci con lo stesso Start Command che usi già su Render
# (es. gunicorn app:app ... oppure python app.py)
CMD ["sh", "-c", "gunicorn --workers 1 --threads 16 --timeout 120 app:app"]
