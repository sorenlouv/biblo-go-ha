# Opsætning af Biblo GO!

Brug en administratorkonto i Home Assistant og Music Assistant.
Installér den stabile Music Assistant-app (2.11 eller nyere) på samme Home Assistant OS-installation.
Tilføj højttaleren i både Music Assistant (Chromecast) og Google Cast.

## Første start

1. Vælg din kommune på [biblogo.dk](https://biblogo.dk/), og kopiér adressen på bibliotekets GO!-side.
2. Indsæt adressen i Biblo GO! i Home Assistant, og vælg højttalere.
3. Vælg **Gem og genstart appen**.
4. Vælg **Log ind** på boghylden.

Slå **Vis opsætning** (`setup`) til under **Konfiguration**, og genstart appen for at ændre opsætningen.

## Profiler

Appen starter med én profil. Du kan have op til ti. Hver profil har sit eget
bibliotekslogin og sine egne lån, bogmærker, kø og sovetimer. Alle profiler
kan bruge alle højttalere, og I kan lytte samtidig på hver sin højttaler.

Tryk på dit navn øverst på boghylden, vælg en højttaler, og start en bog.
Du kan også vælge bogen først. Hvis du mangler at vælge en højttaler, åbner
appen listen.

Browseren husker den sidst valgte højttaler, også når du skifter profil.
Et profilskift ændrer ikke afspilningen. Hvis højttaleren allerede spiller
noget, spørger appen, før den erstatter det. Overtager du den fra en
anden profil, sættes den profils bog på pause og beholder sit bogmærke og sin kø.

Vælg en anden højttaler, mens du lytter, for at flytte bogen dertil. Den
fortsætter fra samme sted, og køen og appens sovetimer følger med.
En bog på pause venter på den nye højttaler, til du trykker på afspil.

Appen lukker GO!s afspiller, når ingen har brugt en profil i ti minutter, og
starter den igen, når du åbner boghylden. Vælger du en bog i de første
sekunder derefter, er den lidt længere om at starte.

### Tilføj, omdøb eller fjern en profil

1. Stop afspilningen på de valgte højttalere.
2. Tryk på personikonet, og vælg **Tilføj eller redigér profiler**.
3. Vælg **Tilføj profil**, ret et navn, eller vælg **Fjern**.
4. Vælg **Gem og genstart appen**. Log derefter ind på den nye boghylde.

Når du fjerner en profil, sletter appen dens login og bogmærker.

Brug en lånerkonto til hver profil. Er to profiler logget ind med samme konto,
kan biblioteket afbryde den ene bog, når I åbner den anden.

Hver profil har sin egen VBAN-modtager i Music Assistant. **Biblo GO!** bruger
lokal UDP-port 6980, **Biblo GO! 2** bruger 6981 og så videre. Opsætningen
opretter de modtagere, der mangler.

## Bibliotekslogin

Tryk på personikonet. Under hver profil står navnet på den konto, der er
logget ind. Vælg **Log ind** eller **Log ud** ud for profilen. Oplyser
biblioteket ikke et navn, står der **Logget ind**.

Kontrollér bibliotekets navn, før du logger ind. Indtast lånernummer,
bruger-id eller CPR og pinkode. Appen sender oplysningerne
via Home Assistant til Bibliotekslogin.
Login virker både med HTTP og HTTPS. Med HTTP sendes dit bruger-id og din
pinkode ukrypteret fra din enhed til Home Assistant. Forbindelsen videre
til Bibliotekslogin bruger altid HTTPS.

Du forbliver logget ind, til du vælger **Log ud**, også når appen genstarter
eller opdateres. Biblioteket afslutter ethvert login efter et stykke tid. I vores
test var det 34 timer. Appen gemmer derfor det, du logger ind med, og logger selv
ind igen. Dit lånernummer, bruger-id eller CPR og din pinkode ligger ukrypteret i
appens egen mappe på Home Assistant, hvor en administrator af serveren kan læse
dem. De indgår ikke i appens backup, og **Log ud** sletter dem.

Afviser biblioteket dem, for eksempel fordi du har skiftet pinkode, prøver appen
én gang til senere og sletter dem så. Log derefter ind igen på boghylden.

Når du logger ud, gemmer appen din plads, stopper afspilningen og rydder
køen og sovetimeren for profilen. Hvis appen ikke kan gemme din plads,
får du besked og bliver stadig logget ud.

Hvis biblioteket kræver en ekstra bekræftelse, kan du ikke give den på
boghylden. Kontakt biblioteket, hvis du har brug for hjælp.

## Hop i bogen

Tryk på **15** til venstre eller højre for afspilningsknappen for at hoppe
15 sekunder tilbage eller frem. Træk i tidslinjen for at hoppe længere.
En bog på pause bliver på pause, og sovetimeren fortsætter som før.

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

Alle, der bruger profilen, deler køen. Pause bevarer den. Køen ryddes, når du
trykker på **Stop**, logger ud eller genstarter appen.

## Lydstyrke

På telefonen kan du se lydstyrken ved siden af månen, når en bog er åben.
Tryk på højttalerikonet for at vise skyderen. Før du åbner en bog, kan du
justere lydstyrken, så snart du har valgt en højttaler.

Skyderen virker uden tilvalg. Til lydstyrkeknapperne på Android findes
[en valgfri Home Assistant-pakke](https://github.com/sorenlouv/biblo-go-ha/tree/main/optional).

## Adgang og data

Appen bruger værtsnetværket og har administratoradgang til Home Assistants API.
Vi anbefaler HTTPS. Behold beskyttelsestilstand. Første opsætning giver din bruger adgang.
Tilføj andre administratorers Home Assistant-brugernavne under **Konfiguration → Brugere** (`users`).
Alle med adgang til appen kan bruge alle profiler og se deres lån og bogmærker.

Bogtitler kan vises på Cast-enheder og i Home Assistants historik.
Login og bogmærker ligger på Home Assistant, men indgår ikke i appens backup.

### Valgfrit login under udvikling

Appen har kun adgang til sin egen konfigurationsmappe under `/app_configs`.
En administrator kan oprette undermappen `login` som root med rettighederne
`0700` inden start for at aktivere en lokal Unix-socket (`biblo.sock`, `0600`).
Den er som standard slået fra og åbner ingen netværksport. Den tilbyder kun
status, kontrol af login og login på én profil ad gangen til en lokal root-proces.
Den viser kontonavnene og kræver, at profilen ikke er i brug. Hvis et sådant login
bliver afbrudt eller afvist, skal du selv logge ind på boghylden.
Brug kun funktionen, hvis du har tillid til alle apps med root-adgang til mappen.
Fjern mappen, mens appen er stoppet, for at slå funktionen fra.
