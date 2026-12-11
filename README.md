# Advertentieportaal (Marktplaats, Vinted en Tweakers)

Lokaal portaal om je eigen Marktplaats-advertenties, Vinted-artikelen en advertenties in Vraag & Aanbod van
Tweakers te bewaren, te bewerken en met één knop te (her)plaatsen (oude advertentie verwijderen, nieuwe
plaatsen) zonder dat je verder iets hoeft te doen.

- Bewaart titel, beschrijving, prijs, categorie, kenmerken en foto's lokaal in `data/`.
- Importeert bestaande advertenties van je account.
- **Kopieer naar…**: zet een advertentie van de ene site als concept klaar voor een andere (Marktplaats, Vinted
  en Tweakers, in elke richting). Zie [Kopiëren tussen de sites](#kopiëren-tussen-de-sites).
- **Herplaatsen**: één klik. Het portaal verwijdert de oude advertentie, kiest de categorie, vult
  het plaatsformulier in (inclusief gratis pakket en Direct Kopen) en plaatst de advertentie.
- Kiest bij het verwijderen zelf de reden *Niet verkocht via Marktplaats* en zet het pakketformaat
  standaard op *Klein pakket*.
- **Kenmerken zoals in het portaal.** Marktplaats vult bij het plaatsen zelf kenmerken in op basis van de titel
  (bijvoorbeeld *Besturingssysteem: iOS* bij een Apple Watch-bandje). Wat jij hebt ingevuld gaat voor. Tekstvelden
  en vinkjes die niet in je advertentie staan, maakt het portaal weer leeg; een keuzelijst kan op Marktplaats niet
  terug naar leeg, dus dat meldt het portaal alleen in het logboek. Kies bij *Bewerken* zelf een waarde als je iets
  anders wilt.
- **Automatisch plaatsen** (optie onderaan het portaal, standaard aan): het portaal klikt zelf op
  *Plaats je advertentie*, zodat je de browser alleen nog nodig hebt om in te loggen of als
  Marktplaats om een extra controle vraagt. Vooraf controleert het portaal of titel, beschrijving en
  aantal foto's in het formulier kloppen; zo niet, dan plaatst het niet automatisch.
- **Geen bevestigingsvenster**: na de klik op *Herplaatsen* telt het portaal 5 seconden af (in die tijd
  kun je nog op *Annuleren* klikken) en doet daarna alles zelf.
- **Geen dubbele advertenties**: het portaal leest de lijst van je account uit. Het plaatst pas als de
  oude advertentie daar echt uit verdwenen is en meldt *Geplaatst* pas als de nieuwe erin staat. Is een
  advertentie ergens anders al opnieuw geplaatst (ander nummer, zelfde titel), dan wordt die vervangen.
- **Logboek** (knop onderaan): alle stappen van eerdere taken, ook na een herstart. Daarnaast staat het
  versienummer van het portaal.
- Je logt zelf in bij Marktplaats; het portaal vult geen wachtwoorden in en slaat ze niet op.
- Er is geen omzeiling van botdetectie: bij een captcha of extra controle los je die zelf op.

Het portaal wacht alleen nog op jou als het niet anders kan:

- je bent uitgelogd bij Marktplaats, Vinted of Tweakers (inloggen doe je zelf);
- Tweakers stuurt een activatiecode per e-mail (zie hieronder);
- de site vraagt om een captcha of een andere controle;
- Marktplaats meldt bij het verwijderen dat er via Marktplaats voor de advertentie is betaald, of dat er een
  betaald abonnement op loopt: die keuze maakt het portaal niet voor je;
- de site weigert het formulier (het portaal toont dan de melding van de site).

In die gevallen staat er in het portaal **Wacht op jou** met wat er nodig is. Lukt het verwijderen niet,
dan stopt de taak zonder iets te plaatsen.

> **Let op:** Marktplaats kan accounts blokkeren voor het herhaaldelijk verwijderen en opnieuw
> plaatsen van advertenties. Gebruik dit met mate en op eigen risico.

## Kopiëren tussen de sites

Bij elke advertentie staat **Kopieer naar…** met de twee andere sites. Daarmee maak je op het andere tabblad een
*concept*: er wordt op dat moment nog niets geplaatst. Het concept opent meteen, zodat je het kunt nalopen. Na
*Opslaan* zet je het met *Plaatsen* op de andere site.

Wat er meegaat:

- titel (ingekort op een woordgrens als de andere site minder tekens toelaat: Marktplaats 60, Vinted en Tweakers
  100), beschrijving, prijs en foto's;
- de **staat**, vertaald naar wat de andere site kent (bijvoorbeeld *Zo goed als nieuw* op Marktplaats wordt
  *Very good* op Vinted en *Goed* op Tweakers; *Nieuw* wordt op Vinted *nieuw met prijskaartje* als de tekst iets
  noemt als *sealed*, *geseald*, *verzegeld* of *nieuw in doos*, en anders *nieuw zonder prijskaartje*);
- **merk**, **kleur** en **maat**, voor zover de categorie op de andere site die velden en waarden heeft;
- het **prijstype** tussen Marktplaats en Tweakers (bieden wordt n.o.t.k., gratis blijft gratis).

De categorie verschilt per site:

- **Marktplaats** stelt zelf een categorie voor bij de titel. Dat voorstel staat in het concept, maar je moet het
  eerst bevestigen (openen en *Opslaan*, of een andere categorie kiezen). Tot die tijd staat er *nog te doen:
  categorie controleren* en is *Plaatsen* uitgeschakeld.
- **Vinted** stelt niets voor. Je zoekt de categorie in het formulier (in de taal van je Vinted-account); het
  portaal toont categorieën waarvan de naam woorden uit je titel bevat. Daarna haalt het portaal bij Vinted op
  welke velden die categorie heeft (staat, maat, materiaal, merk, kleur) en welke verplicht zijn.
- **Tweakers**: je kiest een categorie of product met het zoekveld.

Het portaal **onthoudt je keuze**: kopieer je later nog iets uit dezelfde categorie naar dezelfde site, dan staat
de categorie er meteen in en hoef je niets meer te bevestigen. Die koppelingen staan in `data/category-map.json`.

Verder:

- Een concept waar nog iets aan ontbreekt, toont *nog te doen: …*; *Plaatsen* werkt pas als het compleet is.
- **Geen dubbele advertenties.** Staat de advertentie al op het andere tabblad, dan opent *Kopieer naar…* die in
  plaats van een tweede te maken. En staat er op de site zelf al een actieve advertentie met dezelfde titel, dan
  koppelt *Plaatsen* het concept daaraan zonder iets nieuws te plaatsen.
- De beschrijving wordt niet vertaald of aangepast. Tweakers wil een Nederlandse tekst en alleen de productnaam
  in de titel; pas dat zo nodig zelf aan in het concept.
- Het opzoeken van categorieën en velden gaat via de browser van het portaal, met je eigen ingelogde sessie.
  Loopt daar net een taak, of ben je uitgelogd, dan meldt het formulier dat en probeer je het daarna opnieuw.

Op de tabbladen Marktplaats en Vinted kun je met **Nieuwe advertentie** op dezelfde manier een advertentie vanaf
nul maken: categorie zoeken, kenmerken invullen, plaatsen.

## Vinted

Het portaal heeft een apart tabblad **Vinted**. Daar importeer je de actieve artikelen van je
Vinted-account (titel, beschrijving, prijs, categorie, merk, staat, kleuren, materiaal, pakketformaat
en foto's) en herplaats je ze met één knop: het oude artikel wordt verwijderd en opnieuw geüpload.
Inloggen bij Vinted doe je zelf in de browser van het portaal (tabblad Vinted). Vinted gebruikt
botdetectie; het portaal omzeilt die niet. Krijg je een controle te zien, dan los je die zelf op.
Ook Vinted kan accounts beperken bij het herhaaldelijk verwijderen en opnieuw plaatsen.
Vinted vult op het formulier soms zelf kenmerken in (bijvoorbeeld *materiaal*, op basis van foto's en titel).
Wat niet in je oorspronkelijke artikel stond, haalt het portaal bij aanbevolen velden weer weg en meldt het in
het logboek, zodat het nieuwe artikel gelijk is aan het oude.
Met **Nieuwe advertentie** of **Kopieer naar… → Vinted** maak je een nieuw artikel: je kiest de categorie, en het
formulier toont de velden die Vinted daar vraagt (staat, maat, merk, kleur, materiaal) en het pakketformaat
(standaard *Klein*). Staat de sessie van de Vinted-pagina al een tijd open en is die verlopen, dan laadt het
portaal de pagina eerst opnieuw voordat het je vraagt om in te loggen.

## Tweakers (Vraag & Aanbod)

Het tabblad **Tweakers** werkt met advertenties in Vraag & Aanbod:

- **Nieuwe advertentie**: titel, omschrijving, prijs (vraagprijs, n.o.t.k., ruilen of gratis), staat, leeftijd,
  garantie, verzendkosten en foto's. Categorie en (optioneel) het product uit de Pricewatch kies je met een
  zoekveld dat rechtstreeks in Tweakers zoekt. Verzending en betaling volgen je voorkeuren op Tweakers.
- **Kopieer naar… → Tweakers** (bij elke advertentie op de tabbladen Marktplaats en Vinted): maakt een concept
  voor Tweakers met dezelfde titel, tekst, prijs, foto's en staat. Kies daarna een categorie of product en klik op
  *Plaatsen*. Zie [Kopiëren tussen de sites](#kopiëren-tussen-de-sites).
- **Importeren**: alle actieve advertenties van je account, of één advertentie via zijn link. Dat laatste werkt
  ook voor een verlopen advertentie; die komt dan als concept in het portaal.
- **Plaatsen / Herplaatsen**: het portaal vult het formulier in, klikt op *Advertentie opslaan* en meldt
  *Geplaatst* pas als de advertentie bij je actieve advertenties staat.
- **Geen dubbele advertenties**: staat er al een actieve advertentie met dezelfde titel op je account, dan
  koppelt *Plaatsen* die alleen aan het concept. Er komt geen tweede naast te staan en er wordt niets weggehaald.

Tweakers heeft eigen regels, en het portaal houdt zich daaraan:

- **Eén week wachten.** De voorwaarden van Vraag & Aanbod verbieden om binnen een week na plaatsing dezelfde
  advertentie opnieuw te plaatsen. Het portaal weigert dat en noemt de datum vanaf wanneer het mag. Is alleen
  de dag van plaatsing bekend, dan telt het portaal een dag extra. De regel telt ook voor een advertentie met
  dezelfde titel die kort geleden is geplaatst en inmiddels is verkocht, verlopen of weggehaald, en voor een
  advertentie die het portaal heeft ingestuurd maar die nog op activatie wacht.
- **Activatiecode.** Tweakers kan per advertentie een activatiecode naar je e-mailadres sturen. Het portaal
  wacht dan een half uur tot je de code hebt ingevuld (in de browser van het portaal, of via de link in de
  e-mail). Activeer je later, klik dan nog een keer op *Plaatsen*: het portaal koppelt de advertentie dan.
  Volgens Tweakers vervalt deze stap als je tweestapsverificatie op je account aanzet.
- **Titel en tekst.** Tweakers wil alleen de productnaam in de titel (geen *nieuw*, *sealed*, *te koop*) en een
  Nederlandse tekst. Het portaal waarschuwt bij zulke woorden in de titel, maar past je tekst niet aan.
- Bij herplaatsen meldt het portaal de oude advertentie af via *Advertentiebeheer*. Vindt het de knop daarvoor
  niet, dan vraagt het je om de advertentie zelf weg te halen en plaatst het tot die tijd niets. Het portaal
  klikt nooit op *Verkocht*.

## Variant 1: Docker (eigen browser in de container)

De container bevat een eigen Chromium op een virtueel scherm. Je bekijkt en bedient die browser
via een webpagina (noVNC); je eigen browser wordt niet aangestuurd.

### Docker Swarm (stack)

```bash
docker stack deploy -c docker-stack.yml marktplaats
```

Bijwerken naar een nieuwe versie: voer hetzelfde commando nog een keer uit (het haalt dan het nieuwste
image op). Welke versie draait, zie je onderaan in het portaal.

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

Eerste keer (beide varianten): klik in het portaal op **Browser openen / inloggen**, open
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
voortgangsbalk en wacht het tot je die stap zelf doet. Met **Diagnose van huidige browserpagina
opslaan** wordt de paginastructuur in `data/diagnose.json` gezet om de koppeling bij te werken.

## Testen

```bash
python3 tests/test_herplaatsen.py
```

Dit speelt het herplaatsen en kopiëren na met een nep-browser (geen echte site, geen account nodig) en
controleert onder meer dat er niets wordt geplaatst als het verwijderen mislukt, dat de weekregel van Tweakers
wordt gevolgd, dat een kopie de juiste staat, kleur, merk en maat meekrijgt en dat een voorgestelde categorie
eerst bevestigd moet worden.
