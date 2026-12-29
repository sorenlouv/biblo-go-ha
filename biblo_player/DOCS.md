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

## To profiler

Begge profiler kan bruge alle højttalere. Tryk på dit navn øverst på
boghylden, vælg en højttaler, og start en bog. Du kan også vælge bogen
først. Hvis du mangler at vælge en højttaler, åbner appen listen.

Browseren husker den sidst valgte højttaler, også når du skifter profil.
Et profilskift ændrer ikke afspilningen. Hvis højttaleren allerede spiller
noget, spørger appen, før den erstatter det. Overtager du den fra den
anden profil, sættes den profils bog på pause og beholder sit bogmærke og sin kø.

Vælg en anden højttaler, mens du lytter, for at flytte bogen dertil. Den
fortsætter fra samme sted, og køen og appens sovetimer følger med.
En bog på pause venter på den nye højttaler, til du trykker på afspil.

I kan lytte samtidig på hver sin højttaler. Hver profil har egne lån,
bogmærker, kø og sovetimer.

### Tilføj en profil

Brug to forskellige lånerkonti på samme bibliotek. Hvis du åbner en
anden lånt bog med samme login, kan biblioteket afbryde den første.

1. Stop afspilningen på de valgte højttalere.
2. Tryk på personikonet, og vælg **Tilføj bibliotekskonto**. Skriv to kaldenavne.
3. Vælg **Gem og genstart appen**. Log ind med den anden låners oplysninger.

Tryk på personikonet, og vælg et navn for at logge ind eller ud på den
konto. Under **Redigér profiler** kan du ændre navne eller vælge **Brug
kun den første konto igen**. Log først ud af den anden konto, hvis du vil
afslutte dens session. Deaktivering bevarer kontoens profil, bogmærker og lydkilde.

Den anden konto bruger sin egen afspiller og en separat VBAN-modtager
i Music Assistant, **Biblo GO! 2** på lokal UDP-port 6981. Opsætningen
opretter modtageren, hvis den mangler. Den første bruger fortsat port 6980.

## Bibliotekslogin

Tryk på personikonet. Vælg eventuelt en boghylde. Når du er logget ind,
viser appen navnet fra **Min side** på GO!, hvis det er tilgængeligt.
Kaldenavnet på boghylden kan være et andet. Appen viser aldrig dit
lånernummer eller CPR-nummer som navn.

Kontrollér bibliotekets navn, før du logger ind. Indtast lånernummer,
bruger-id eller CPR og pinkode. Appen sender oplysningerne
via Home Assistant til Bibliotekslogin. De gemmes ikke i appens indstillinger.
Login virker både med HTTP og HTTPS. Med HTTP sendes dit bruger-id og din
pinkode ukrypteret fra din enhed til Home Assistant. Forbindelsen videre
til Bibliotekslogin bruger altid HTTPS.
Du forbliver logget ind, når du lukker siden på telefonen.
Biblioteket kan kræve nyt login efter en genstart eller opdatering.

Tryk på personikonet og vælg **Log ud**, også mens du lytter eller har sat
bogen på pause. Menuen i sig selv ændrer ikke afspilningen. Når du logger
ud, gemmer appen din plads, stopper afspilningen og rydder køen og sovetimeren
for alle, der bruger den konto. Hvis appen ikke kan gemme din plads,
får du besked og bliver stadig logget ud.

Hvis appen ikke kan se, om du er logget ind, kan du vælge **Prøv igen**
eller **Log ud** under personikonet.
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

Alle på samme konto deler køen. Pause bevarer den. Køen ryddes, når du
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
Alle med adgang til appen kan bruge begge konti og se deres lån og bogmærker.

Bogtitler kan vises på Cast-enheder og i Home Assistants historik.
Login-sessioner og bogmærker indgår ikke i appens backup.

### Valgfrit login under udvikling

Appen har kun adgang til sin egen konfigurationsmappe under `/app_configs`.
En administrator kan oprette undermappen `login` som root med rettighederne
`0700` inden start for at aktivere en lokal Unix-socket (`biblo.sock`, `0600`).
Den er som standard slået fra og åbner ingen netværksport. Den tilbyder kun
status, kontrol af login og en enkelt loginhandling til en lokal root-proces.
Den lokale funktion gælder kun den første konto og kræver ro på begge hylder.
Når du logger ud af den første konto, sætter appen automatisk login på
pause. Du kan bekræfte dit kontovalg på den
betroede computer for at logge ind én gang. Hvis et automatisk login
bliver afbrudt eller afvist, skal du selv logge ind på boghylden.
Brug kun funktionen, hvis du har tillid til alle apps med root-adgang til mappen.
Fjern mappen, mens appen er stoppet, for at slå funktionen fra.
