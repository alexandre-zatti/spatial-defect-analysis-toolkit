# Matcher runtime for the matching rules (image scc-match-runner, reused by the other components).
# Python and packages as pinned by X (Python 3.14, numpy 2.5.4, psycopg 3.3.6, scipy 1.18.1,
# shapely 2.2.0).
FROM python:3.14-slim
RUN pip install --no-cache-dir numpy==2.5.4 "psycopg[binary]==3.3.6" scipy==1.18.1 \
        shapely==2.2.0 tzdata==2026.5 \
 && pip freeze > /opt/pip-freeze.txt && python --version > /opt/python-version.txt
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
WORKDIR /match
