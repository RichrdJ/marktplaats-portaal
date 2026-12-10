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

### Docker Swarm (stack)

```bash
PORTAAL_PASSWORD='kies-een-wachtwoord' docker stack deploy -c docker-stack.yml --with-registry-auth marktplaats
```

- Portaal: `http://<server>:4848`
- Browser in de container: `http://<server>:4849/vnc.html?autoconnect=1&resize=scale`
  (ook via de knop **Browser bekijken** in het portaal)

In een stack zijn de poorten vanaf het hele netwerk bereikbaar, daarom is `PORTAAL_PASSWORD`
verplicht. Het portaal vraagt om dat wachtwoord (gebruikersnaam maakt niet uit) en de meekijkpagina
ook (VNC gebruikt alleen de eerste 8 tekens). De verbinding is niet versleuteld: gebruik dit alleen
op je eigen netwerk of achter een VPN/reverse proxy met HTTPS.

Staat het image op GitHub nog op privé, log dan op de server eerst in met `docker login ghcr.io`
(GitHub-gebruikersnaam en een token met `read:packages`), of zet het pakket op openbaar via
GitHub → Packages → marktplaats-portaal → Package settings.

### Docker Compose (één machine)

```bash
docker compose up -d --build
```

- Portaal: http://localhost:4848
- Browser in de container: http://localhost:4849/vnc.html?autoconnect=1&resize=scale

Met Compose staan de poorten alleen open op de machine zelf (`127.0.0.1`).

Eerste keer (beide varianten): klik in het portaal op **Chrome openen / inloggen**, open
**Browser bekijken** en log daar in bij Marktplaats. De login blijft bewaard in het datavolume.

## Variant 2: direct op macOS (Google Chrome)

Vereist alleen Python 3 en Google Chrome. Dubbelklik op `start.command`, of:

```bash
python3 portaal.py --open
```

Het portaal opent een apart Chrome-venster met een eigen profiel (`data/chrome-profile`).

## Instellingen (omgevingsvariabelen)

| Variabele | Standaard | Betekenis |
| --- | --- | --- |
| `PORTAAL_PORT` | `8765` (Docker: `4848`) | Poort van het portaal |
| `PORTAAL_VNC_PORT` | Docker: `4849` | Poort van de meekijkpagina |
| `PORTAAL_PASSWORD` | leeg | Wachtwoord voor portaal en meekijkpagina |
| `PORTAAL_HOST` | `127.0.0.1` | Adres waarop het portaal luistert |
| `PORTAAL_ALLOWED_HOSTS` | leeg | Extra hostnamen/IP-adressen waarop het portaal benaderd mag worden (`*` = alle) |
| `PORTAAL_CHROME` | Google Chrome op macOS | Pad naar Chrome/Chromium |
| `PORTAAL_PROFILE` | `data/chrome-profile` | Map van het browserprofiel |
| `PORTAAL_CHROME_FLAGS` | leeg | Extra opstartopties voor de browser |

## Als Marktplaats de pagina's wijzigt

Het portaal zoekt velden op naam en id. Werkt een stap niet meer, dan meldt het portaal dat in de
voortgangsbalk en wacht het tot je die stap zelf doet. Met **Diagnose van huidige Chrome-pagina
opslaan** wordt de paginastructuur in `data/diagnose.json` gezet om de koppeling bij te werken.
