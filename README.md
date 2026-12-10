# Marktplaats-portaal

Lokaal portaal om je eigen Marktplaats-advertenties te bewaren, te bewerken en met één knop
halfautomatisch te herplaatsen (oude advertentie verwijderen, nieuwe klaarzetten).

- Bewaart titel, beschrijving, prijs, categorie, kenmerken en foto's lokaal in `data/`.
- Importeert bestaande advertenties van je account.
- **Herplaatsen**: het portaal zet het verwijderen in gang, kiest de categorie en vult het
  plaatsformulier in (inclusief gratis pakket en Direct Kopen). Het bevestigen van het
  verwijderen en de klik op *Plaats je advertentie* doe je zelf.
- Je logt zelf in bij Marktplaats; het portaal vult geen wachtwoorden in en slaat ze niet op.
- Er is geen omzeiling van botdetectie: bij een captcha of extra controle los je die zelf op.

> **Let op:** Marktplaats kan accounts blokkeren voor het herhaaldelijk verwijderen en opnieuw
> plaatsen van advertenties. Gebruik dit met mate en op eigen risico.

## Variant 1: Docker (eigen browser in de container)

De container bevat een eigen Chromium op een virtueel scherm. Je bekijkt en bedient die browser
via een webpagina (noVNC); je eigen browser wordt niet aangestuurd.

```bash
docker compose up -d --build
```

- Portaal: http://localhost:8765
- Browser in de container: http://localhost:6080/vnc.html?autoconnect=1&resize=scale
  (ook via de knop **Browser bekijken** in het portaal)

Eerste keer: klik in het portaal op **Chrome openen / inloggen**, open **Browser bekijken** en log
daar in bij Marktplaats. De login blijft bewaard in `data/chromium-profile-docker`.

Kant-en-klaar image (wordt bij elke release gebouwd):

```bash
docker pull ghcr.io/richrdj/marktplaats-portaal:latest
```

Het portaal heeft geen eigen login. De poorten staan daarom standaard alleen open op de machine
zelf (`127.0.0.1`). Wil je het vanaf een ander apparaat benaderen, pas dan de poorten in
`docker-compose.yml` aan, zet `PORTAAL_ALLOWED_HOSTS` en zorg zelf voor afscherming
(bijvoorbeeld een VPN of reverse proxy met login).

## Variant 2: direct op macOS (Google Chrome)

Vereist alleen Python 3 en Google Chrome. Dubbelklik op `start.command`, of:

```bash
python3 portaal.py --open
```

Het portaal opent een apart Chrome-venster met een eigen profiel (`data/chrome-profile`).

## Instellingen (omgevingsvariabelen)

| Variabele | Standaard | Betekenis |
| --- | --- | --- |
| `PORTAAL_PORT` | `8765` | Poort van het portaal |
| `PORTAAL_HOST` | `127.0.0.1` | Adres waarop het portaal luistert |
| `PORTAAL_ALLOWED_HOSTS` | leeg | Extra hostnamen/IP-adressen waarop het portaal benaderd mag worden |
| `PORTAAL_CHROME` | Google Chrome op macOS | Pad naar Chrome/Chromium |
| `PORTAAL_PROFILE` | `data/chrome-profile` | Map van het browserprofiel |
| `PORTAAL_CHROME_FLAGS` | leeg | Extra opstartopties voor de browser |

## Als Marktplaats de pagina's wijzigt

Het portaal zoekt velden op naam en id. Werkt een stap niet meer, dan meldt het portaal dat in de
voortgangsbalk en wacht het tot je die stap zelf doet. Met **Diagnose van huidige Chrome-pagina
opslaan** wordt de paginastructuur in `data/diagnose.json` gezet om de koppeling bij te werken.
