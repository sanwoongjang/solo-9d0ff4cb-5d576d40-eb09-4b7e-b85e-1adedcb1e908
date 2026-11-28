FROM python:3.11-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PORT=8000

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY app/ ./app/

EXPOSE 8000

# container-level health check uses the stdlib only (no curl needed)
HEALTHCHECK --interval=15s --timeout=5s --start-period=5s --retries=5 \
  CMD python -c "import os,urllib.request;urllib.request.urlopen('http://127.0.0.1:%d/api/scenario' % int(os.environ.get('PORT','8000')), timeout=4)" || exit 1

CMD ["python", "app/app.py"]
