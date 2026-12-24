FROM python:3.11-slim
WORKDIR /worker
RUN pip install --no-cache-dir playwright==1.63.0 \
 && python -m playwright install --with-deps chromium \
 && apt-get update && apt-get install -y --no-install-recommends xvfb xauth \
 && useradd --create-home --uid 10001 browser \
 && mkdir -p /opt/browser-runtime \
 && mkdir -p /tmp/.X11-unix && chmod 1777 /tmp/.X11-unix \
 && cp -a /root/.cache/ms-playwright/. /opt/browser-runtime/ \
 && chmod -R a+rX /opt/browser-runtime \
 && rm -rf /var/lib/apt/lists/* /root/.cache
ENV PLAYWRIGHT_BROWSERS_PATH=/opt/browser-runtime PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
COPY offer_browser_service/server.py ./server.py
USER browser
CMD ["xvfb-run", "-a", "-e", "/dev/stderr", "-s", "-screen 0 1280x900x24 -nolisten tcp", "python", "server.py"]
