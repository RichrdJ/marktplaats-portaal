#!/bin/zsh
# Dubbelklik om het Marktplaats-portaal te starten.
cd "$(dirname "$0")"
exec /usr/bin/python3 portaal.py --open
