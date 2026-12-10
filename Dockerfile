# Marktplaats-portaal met een eigen browser in de container.
# De browser draait op een virtueel scherm en is te bekijken/bedienen via noVNC (poort 6080).
FROM debian:bookworm-slim

RUN apt-get update && apt-get install -y --no-install-recommends \
      python3 chromium xvfb x11vnc novnc websockify openbox \
      fonts-liberation fonts-noto-color-emoji ca-certificates tini \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY portaal.py /app/portaal.py
COPY static /app/static
COPY docker-entrypoint.sh /app/docker-entrypoint.sh
RUN chmod +x /app/docker-entrypoint.sh

ENV DISPLAY=:99 \
    PORTAAL_HOST=0.0.0.0 \
    PORTAAL_PORT=8765 \
    PORTAAL_VNC_PORT=6080 \
    PORTAAL_CHROME=/usr/bin/chromium \
    PORTAAL_PROFILE=/app/data/chromium-profile-docker \
    PORTAAL_CHROME_FLAGS="--no-sandbox --disable-dev-shm-usage --window-position=0,0 --window-size=1280,900 --lang=nl"

VOLUME /app/data
EXPOSE 8765 6080
ENTRYPOINT ["/usr/bin/tini", "--", "/app/docker-entrypoint.sh"]
