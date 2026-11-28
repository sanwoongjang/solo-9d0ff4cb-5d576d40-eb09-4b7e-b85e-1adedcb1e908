FROM python:3.11-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PORT=8000

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY app/ ./app/
COPY samples/ ./samples/
COPY tools/ ./tools/

EXPOSE 8000

# container-level health check uses the stdlib only (no curl needed);
# /api/runtime is O(1) even for a 10,000-step record
HEALTHCHECK --interval=15s --timeout=5s --start-period=5s --retries=5 \
  CMD python -c "import os,urllib.request;urllib.request.urlopen('http://127.0.0.1:%d/api/runtime' % int(os.environ.get('PORT','8000')), timeout=4)" || exit 1

# VXLAB_SCENARIO may point at any local JSON with the built-in sample's shape;
# it defaults to the shipped 10,000-step record.
ENV VXLAB_SCENARIO=/app/samples/scenario_10000.json

CMD ["python", "app/app.py"]
