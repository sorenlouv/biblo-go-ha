# Opsætning af Biblo GO!

Brug en administratorkonto i Home Assistant og Music Assistant.
Installér den stabile Music Assistant-app (2.11 eller nyere) på samme Home Assistant OS-installation.
Tilføj højttaleren i både Music Assistant (Chromecast) og Google Cast.

## Første start

1. Vælg din kommune på [biblogo.dk](https://biblogo.dk/), og kopiér adressen på bibliotekets GO!-side.
2. Indsæt adressen i Biblo GO! i Home Assistant, og vælg højttalere.
3. Vælg **Gem og genstart appen**.
4. Vælg **Log ind i GO!** på boghylden.

Slå **Vis opsætning** (`setup`) til under **Konfiguration**, og genstart appen for at ændre opsætningen.

## Bibliotekslogin

Tryk på personikonet for at åbne login med det samme. Kontrollér bibliotekets navn,
og indtast lånernummer, bruger-id eller CPR og pinkode. Appen sender oplysningerne
via Home Assistant til Bibliotekslogin. De gemmes ikke i appens indstillinger.
Login virker både med HTTP og HTTPS. Med HTTP sendes dit bruger-id og din
pinkode ukrypteret fra din enhed til Home Assistant. Forbindelsen videre
til Bibliotekslogin bruger altid HTTPS.
Firefox på Home Assistant beholder din session, når du lukker siden på telefonen.
Biblioteket kan kræve nyt login efter en genstart eller opdatering.

Tryk på personikonet og vælg **Log ud**, også mens du lytter eller har sat
bogen på pause. Menuen i sig selv ændrer ikke afspilningen. Når du logger
ud, gemmer appen din plads, stopper afspilningen og rydder køen og sovetimeren
for alle, der bruger boghylden. Hvis appen ikke kan gemme din plads,
får du besked og bliver stadig logget ud.

Vælg **Åbn GO! i browseren** under personikonet for at håndtere
beskeder fra biblioteket. Vend tilbage med **Til boghylden**.
Hvis du skal skrive i selve GO!-browseren, kræver det HTTPS.
Åbning af browseren rydder køen. Det gør personikonet alene ikke.

## Afspil flere lydbøger i træk

Tryk på en anden lånt bog, mens du lytter. **Føj til kø** lægger den sidst i køen.
**Afspil nu** skifter straks til bogen og bevarer resten af rækkefølgen.
Åbn **Kø**, og træk i de seks prikker til venstre for at flytte en bog.
Med tastatur kan du bruge piletasterne, når håndtaget er i fokus.
Tryk på krydset for at fjerne bogen.

Når bogen slutter, fortsætter den næste på samme højttaler fra sit gemte sted,
også når telefonen er væk. Har GO! gemt et sted i de sidste seks sekunder,
starter bogen forfra, medmindre du har et bogmærke på hylden.

Sovetimeren gælder for hele køen. Hvis du ser
**Tjek køen**, kan du åbne **Kø** og trykke på **Afspil næste bog**.
Du kan først fjerne en bog eller ændre rækkefølgen. Når du opdaterer dine lån,
forsvinder afleverede og udløbne lån fra køen.

Alle brugere deler køen. Pause bevarer den. Stop, genstart af appen og åbning
af GO! i browseren rydder den.

## Lydstyrke på Android

Skyderen virker uden tilvalg. Til telefonens lydstyrkeknapper findes
[en valgfri Home Assistant-pakke](https://github.com/sorenlouv/biblo-go-ha/tree/main/optional).

## Adgang og data

Appen bruger værtsnetværket og har administratoradgang til Home Assistants API.
Vi anbefaler HTTPS. Behold beskyttelsestilstand. Første opsætning giver din bruger adgang.
Tilføj andre administratorers Home Assistant-brugernavne under **Konfiguration → Brugere** (`users`).
Alle brugere deler bibliotekskonto, lån og bogmærker.

Bogtitler kan vises på Cast-enheder og i Home Assistants historik.
Browserprofil og bogmærker indgår ikke i appens backup.

### Valgfrit login under udvikling

Appen har kun adgang til sin egen konfigurationsmappe under `/app_configs`.
En administrator kan oprette undermappen `login` som root med rettighederne
`0700` inden start for at aktivere en lokal Unix-socket (`biblo.sock`, `0600`).
Den er som standard slået fra og åbner ingen netværksport. Den tilbyder kun
status, kontrol af login og en enkelt loginhandling til en lokal root-proces.
Når du logger ud eller åbner GO! i browseren, sætter appen automatisk login
på pause. Du kan bekræfte dit kontovalg på den
betroede computer for at logge ind én gang. Hvis et automatisk login
bliver afbrudt eller afvist, skal du selv logge ind på boghylden.
Brug kun funktionen, hvis du har tillid til alle apps med root-adgang til mappen.
Fjern mappen, mens appen er stoppet, for at slå funktionen fra.
