FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1

WORKDIR /app

COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt gunicorn

COPY . .

EXPOSE 8080

# One worker only. Run state (STATE, RESULTS in app.py) lives in process
# memory, so a second worker would serve a dashboard that cannot see runs
# started by the first. Threads let /api/state keep answering polls while
# the pipeline thread works.
CMD ["gunicorn", \
     "--workers", "1", \
     "--threads", "8", \
     "--timeout", "120", \
     "--bind", "0.0.0.0:8080", \
     "--access-logfile", "-", \
     "app:app"]
