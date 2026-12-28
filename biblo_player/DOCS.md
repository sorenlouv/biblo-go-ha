# Opsætning af Biblo GO!

Brug en administratorkonto i Home Assistant og Music Assistant.
Installér den stabile Music Assistant-app på samme Home Assistant OS-installation.
Vælg Chromecast i Music Assistant. Højttaleren skal også findes i Google Cast.

## Første start

1. Åbn Biblo GO! i Home Assistant. Indsæt adressen fra bibliotekets GO!-side.
2. Vælg de ønskede højttalere. Appen viser kun entydige match mellem Music Assistant og Google Cast.
3. Vælg **Gem og genstart appen**. Appen opretter lydkilden **Biblo GO!** med VBAN Receiver, hvis den mangler.
4. Log ind via personikonet, og vælg **Mine lån**.

Slå **Vis opsætning** (`setup`) til under **Konfiguration**, og genstart appen for at ændre opsætningen.

## Opdatering fra 1.0

Behold indstillingerne. Opdatér appen, og fjern derefter Biblo GO! Sync under
**Enheder og tjenester** og i Marketplace. Synkronisering er nu indbygget.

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
