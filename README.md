# Advertentieportaal (Marktplaats en Vinted)

Lokaal portaal om je eigen Marktplaats-advertenties en Vinted-artikelen te bewaren, te bewerken en met één knop
halfautomatisch te herplaatsen (oude advertentie verwijderen, nieuwe klaarzetten).

- Bewaart titel, beschrijving, prijs, categorie, kenmerken en foto's lokaal in `data/`.
- Importeert bestaande advertenties van je account.
- **Herplaatsen**: één klik. Het portaal verwijdert de oude advertentie, kiest de categorie, vult
  het plaatsformulier in (inclusief gratis pakket en Direct Kopen) en plaatst de advertentie.
- Kiest bij het verwijderen zelf de reden *Niet verkocht via Marktplaats* en zet het pakketformaat
  standaard op *Klein pakket*.
- **Automatisch plaatsen** (optie onderaan het portaal, standaard aan): het portaal klikt zelf op
  *Plaats je advertentie*, zodat je de browser alleen nog nodig hebt om in te loggen of als
  Marktplaats om een extra controle vraagt. Vooraf controleert het portaal of titel, beschrijving en
  aantal foto's in het formulier kloppen; zo niet, dan plaatst het niet automatisch.
- Je logt zelf in bij Marktplaats; het portaal vult geen wachtwoorden in en slaat ze niet op.
- Er is geen omzeiling van botdetectie: bij een captcha of extra controle los je die zelf op.

> **Let op:** Marktplaats kan accounts blokkeren voor het herhaaldelijk verwijderen en opnieuw
> plaatsen van advertenties. Gebruik dit met mate en op eigen risico.

## Vinted

Het portaal heeft een apart tabblad **Vinted**. Daar importeer je de actieve artikelen van je
Vinted-account (titel, beschrijving, prijs, categorie, merk, staat, kleuren, materiaal, pakketformaat
en foto's) en herplaats je ze met één knop: het oude artikel wordt verwijderd en opnieuw geüpload.
Inloggen bij Vinted doe je zelf in de browser van het portaal (tabblad Vinted). Vinted gebruikt
botdetectie; het portaal omzeilt die niet. Krijg je een controle te zien, dan los je die zelf op.
Ook Vinted kan accounts beperken bij het herhaaldelijk verwijderen en opnieuw plaatsen.

## Variant 1: Docker (eigen browser in de container)

De container bevat een eigen Chromium op een virtueel scherm. Je bekijkt en bedient die browser
via een webpagina (noVNC); je eigen browser wordt niet aangestuurd.

### Docker Swarm (stack)

```bash
docker stack deploy -c docker-stack.yml marktplaats
```

- Portaal: `http://<server>:4848`
- Browser in de container: via de knop **Browser bekijken** in het portaal (poort 4849)

**Inloggen regel je in het portaal zelf, niet in het stack-bestand.** Bij het eerste bezoek kies je
een wachtwoord; daarna vraagt het portaal erom. Het wachtwoord wordt versleuteld (PBKDF2) bewaard
in het datavolume. Vergeten? Verwijder `auth.json` uit het datavolume en kies een nieuw wachtwoord.
De meekijkpagina heeft een eigen willekeurig wachtwoord per containerstart, dat het portaal
automatisch meegeeft aan wie is ingelogd.

Open het portaal direct na het uitrollen om het wachtwoord in te stellen: tot dat moment kan
iedereen op het netwerk dat doen. De verbinding is niet versleuteld (HTTP): gebruik dit alleen op
je eigen netwerk of achter een VPN/reverse proxy met HTTPS.

Staat het image op GitHub nog op privé, log dan op de server eerst in met `docker login ghcr.io`
en voeg `--with-registry-auth` toe, of zet het pakket op openbaar via GitHub → Packages →
marktplaats-portaal → Package settings.

### Docker Compose (één machine)

```bash
docker compose up -d --build
```

- Portaal: http://localhost:4848
- Browser in de container: http://localhost:4849/vnc.html?autoconnect=1&resize=scale

Met Compose staan de poorten alleen open op de machine zelf (`127.0.0.1`). Ook hier kies je bij
het eerste bezoek een wachtwoord in het portaal.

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
| `PORTAAL_AUTH` | automatisch | `1` = inloggen in het portaal ook verplicht bij lokaal gebruik (in Docker altijd aan) |
| `PORTAAL_HOST` | `127.0.0.1` | Adres waarop het portaal luistert |
| `PORTAAL_ALLOWED_HOSTS` | leeg | Extra hostnamen/IP-adressen waarop het portaal benaderd mag worden (`*` = alle) |
| `PORTAAL_CHROME` | Google Chrome op macOS | Pad naar Chrome/Chromium |
| `PORTAAL_PROFILE` | `data/chrome-profile` | Map van het browserprofiel |
| `PORTAAL_CHROME_FLAGS` | leeg | Extra opstartopties voor de browser |

## Als Marktplaats de pagina's wijzigt

Het portaal zoekt velden op naam en id. Werkt een stap niet meer, dan meldt het portaal dat in de
voortgangsbalk en wacht het tot je die stap zelf doet. Met **Diagnose van huidige Chrome-pagina
opslaan** wordt de paginastructuur in `data/diagnose.json` gezet om de koppeling bij te werken.
