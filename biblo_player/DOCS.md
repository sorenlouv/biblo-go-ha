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
