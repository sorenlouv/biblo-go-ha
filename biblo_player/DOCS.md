# Opsætning af Biblo GO!

Brug en administratorkonto i Home Assistant og Music Assistant.
Installér den stabile Music Assistant-app (2.11 eller nyere) på samme Home Assistant OS-installation.
Tilføj højttaleren i både Music Assistant (Chromecast) og Google Cast.

## Første start

1. Vælg din kommune på [biblogo.dk](https://biblogo.dk/), og kopiér adressen på bibliotekets GO!-side.
2. Indsæt adressen i Biblo GO! i Home Assistant, og vælg højttalere.
3. Vælg **Gem og genstart appen**.
4. Log ind på GO! via personikonet, og vælg **Til boghylden**.

Slå **Vis opsætning** (`setup`) til under **Konfiguration**, og genstart appen for at ændre opsætningen.

## Afspil flere lydbøger i træk

Tryk på en anden lånt bog, mens du lytter. **Føj til kø** lægger den sidst i køen.
**Afspil nu** skifter straks til bogen og bevarer resten af rækkefølgen.
Åbn **Kø** for at flytte en bog med pilene eller fjerne den med krydset.

Når bogen slutter, fortsætter den næste på samme højttaler fra sit gemte sted,
også når telefonen er væk. Har GO! gemt et sted i de sidste seks sekunder,
starter bogen forfra, medmindre du har et bogmærke på hylden.

Sovetimeren gælder for hele køen. Hvis du ser
**Tjek køen**, kan du åbne **Kø** og trykke på **Afspil næste bog**.
Du kan først fjerne en bog eller ændre rækkefølgen. Når du opdaterer dine lån,
forsvinder afleverede og udløbne lån fra køen.

Alle brugere deler køen. Pause bevarer den. Stop, genstart af appen og åbning
af GO! via personikonet rydder den.

## Lydstyrke på Android

Skyderen virker uden tilvalg. Til telefonens lydstyrkeknapper findes
[en valgfri Home Assistant-pakke](https://github.com/sorenlouv/biblo-go-ha/tree/main/optional).

## Adgang og data

Appen bruger værtsnetværket og har administratoradgang til Home Assistants API.
Brug HTTPS, og behold beskyttelsestilstand. Første opsætning giver din bruger adgang.
Tilføj andre administratorers Home Assistant-brugernavne under **Konfiguration → Brugere** (`users`).
Alle brugere deler bibliotekskonto, lån og bogmærker.

Bogtitler kan vises på Cast-enheder og i Home Assistants historik.
Browserprofil og bogmærker indgår ikke i appens backup.
