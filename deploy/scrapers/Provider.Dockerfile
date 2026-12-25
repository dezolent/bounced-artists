FROM python:3.12-slim-bookworm AS providers
ENV PIP_NO_CACHE_DIR=1 PYTHONDONTWRITEBYTECODE=1
RUN apt-get update && apt-get install -y --no-install-recommends git ca-certificates \
    && rm -rf /var/lib/apt/lists/*
COPY deploy/scrapers/requirements.txt /tmp/provider-requirements.txt
RUN pip install --require-hashes -r /tmp/provider-requirements.txt && pip check
COPY deploy/scrapers/sources.json deploy/scrapers/fetch_sources.py /build/
COPY deploy/scrapers/select_source.py deploy/scrapers/contract.py /build/
ARG SCRAPER_PROVIDER
RUN python /build/select_source.py && python /build/fetch_sources.py /build/selected.json /opt/provider

FROM python:3.12-slim-bookworm
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
COPY --from=providers /usr/local /usr/local
COPY --from=providers /opt/provider /opt/provider
WORKDIR /runtime
COPY deploy/scrapers/serve.py deploy/scrapers/adapters.py deploy/scrapers/contract.py ./
ARG RAILWAY_GIT_COMMIT_SHA
RUN python -c "import os,contract,pathlib; pathlib.Path('build').write_text(contract.revision(os.getenv('RAILWAY_GIT_COMMIT_SHA')))"
USER 10001:10001
CMD ["python", "/runtime/serve.py"]
