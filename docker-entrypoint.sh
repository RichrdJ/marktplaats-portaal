#!/bin/sh
set -e
mkdir -p "$PORTAAL_PROFILE"
# Vergrendeling van een vorige containerstart opruimen, anders weigert de browser het profiel.
rm -f "$PORTAAL_PROFILE"/Singleton*

Xvfb :99 -screen 0 1280x900x24 -nolisten tcp &
sleep 1
openbox &
# VNC luistert alleen binnen de container; alleen de noVNC-webpagina wordt naar buiten doorgegeven.
if [ -n "$PORTAAL_PASSWORD" ]; then
  # Hetzelfde wachtwoord beveiligt de meekijkpagina (VNC gebruikt alleen de eerste 8 tekens).
  x11vnc -display :99 -forever -shared -passwd "$PORTAAL_PASSWORD" -localhost -rfbport 5900 -quiet &
else
  x11vnc -display :99 -forever -shared -nopw -localhost -rfbport 5900 -quiet &
fi
websockify --web /usr/share/novnc "$PORTAAL_VNC_PORT" localhost:5900 &

exec python3 /app/portaal.py
