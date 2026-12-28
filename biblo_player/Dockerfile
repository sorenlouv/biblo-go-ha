FROM python:3.13-slim-trixie
ENV PLAYWRIGHT_BROWSERS_PATH=/opt/browsers
RUN apt-get update && apt-get install -y --no-install-recommends \
    pulseaudio pulseaudio-utils fonts-dejavu-core libavcodec-extra util-linux \
    && pip install --no-cache-dir playwright==1.66.1 aiohttp==3.14.5 pychromecast==14.1.1 \
    && playwright install --with-deps firefox \
    && apt-get purge -y xvfb && ! command -v Xvfb \
    && rm -rf /var/lib/apt/lists/* \
    && useradd --uid 10002 --no-create-home observer \
    && useradd --uid 10001 --home-dir /data/home --no-create-home biblo
WORKDIR /app
COPY --chmod=0644 *.py *.html *.js *.css run.sh ./
RUN setpriv --reuid=observer --regid=observer --init-groups --no-new-privs \
        python3 -B -c 'import guard' \
    && setpriv --reuid=biblo --regid=biblo --init-groups --no-new-privs \
        python3 -B -c 'import main, onboarding, pathlib; [p.read_bytes() for p in pathlib.Path(".").iterdir() if p.is_file()]'
CMD ["/bin/sh", "/app/run.sh"]
