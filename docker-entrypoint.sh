#!/bin/sh
set -e
mkdir -p "$PORTAAL_PROFILE"
# Vergrendeling van een vorige containerstart opruimen, anders weigert de browser het profiel.
rm -f "$PORTAAL_PROFILE"/Singleton*

Xvfb :99 -screen 0 1280x900x24 -nolisten tcp &
sleep 1
openbox &
# VNC luistert alleen binnen de container; alleen de noVNC-webpagina wordt naar buiten doorgegeven.
# De meekijkpagina krijgt bij elke start een willekeurig wachtwoord. Het portaal geeft dat alleen
# door aan wie daar is ingelogd (knop "Browser bekijken"), dus je hoeft het nooit zelf in te typen.
PORTAAL_VNC_PASSWORD="$(head -c 32 /dev/urandom | base64 | tr -dc 'A-Za-z0-9' | head -c 8)"
export PORTAAL_VNC_PASSWORD
x11vnc -display :99 -forever -shared -passwd "$PORTAAL_VNC_PASSWORD" -localhost -rfbport 5900 -quiet &
websockify --web /usr/share/novnc "$PORTAAL_VNC_PORT" localhost:5900 &

exec python3 /app/portaal.py
