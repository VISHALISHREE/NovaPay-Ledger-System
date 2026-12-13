FROM python:3.12.16-slim
WORKDIR /app
ENV PYTHONPATH=/app PYTHONUNBUFFERED=1
COPY backend/requirements.txt backend/requirements-test.txt backend/requirements-parquet.txt ./
RUN pip install --no-cache-dir -r requirements.txt -r requirements-test.txt -r requirements-parquet.txt
COPY backend/app ./app
COPY backend/tests ./tests
COPY migrations ./migrations
COPY seeds ./seeds
COPY scripts ./scripts
# Run as an unprivileged user; /app stays writable for pytest/coverage artefacts.
RUN useradd --system --uid 10001 --home-dir /app novapay && chown -R novapay /app
USER novapay
EXPOSE 8000
HEALTHCHECK --interval=15s --timeout=5s --start-period=20s --retries=3   CMD python -c "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8000/api/v1/health', timeout=4).status == 200 else 1)"
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000"]
