# SPY3 investor dashboard as a container (Hetzner server, behind the Caddy of the intranet stack).
#   docker build -t spy3-dashboard .
#   docker run -d --name spy3-dashboard -e SPY3_URL_PREFIX=/spy3-app/ -v spy3-data:/app/data spy3-dashboard
# data/ holds the price cache (prices.csv etc.): keep it on a volume, so the frozen history
# survives restarts and updates; on the very first start the full history is loaded from Yahoo.
FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PIP_NO_CACHE_DIR=1 \
    MPLCONFIGDIR=/tmp/matplotlib

WORKDIR /app
COPY requirements.txt .
RUN pip install --upgrade pip && pip install -r requirements.txt

COPY . .
RUN useradd --system --uid 10001 spy3 && mkdir -p data reports && chown -R spy3 data reports
USER spy3

EXPOSE 8050
HEALTHCHECK --interval=60s --timeout=10s --start-period=180s --retries=3 \
  CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8050/_dash-layout', timeout=8)"

# Same as the Procfile: one worker (the backtest lives in memory once), 8 threads, so a slow
# export never blocks the page.
CMD ["gunicorn", "app:server", "--bind", "0.0.0.0:8050", "--workers", "1", "--threads", "8", \
     "--timeout", "120", "--keep-alive", "5"]
