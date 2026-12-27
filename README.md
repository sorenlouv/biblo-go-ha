# Biblo GO! til Home Assistant

Start en lydbog fra biblioteket, og tag telefonen med dig. Historien
fortsætter på højttaleren. Når du sætter den på pause, gemmer boghylden
din plads på Home Assistant.

**Mine lån** viser dine lånte lydbøger. Du kan søge, prøvelytte, spole,
starte forfra og sætte en sovetimer. Nye lån og reservationer klarer du
hos biblioteket. Appen bruger GO!s egen webafspiller i Firefox og sender
lyden til Music Assistant. Der er én fælles boghylde og én afspilning ad
gangen.

Dette er et uofficielt projekt. Det er uafhængigt af bibliotekerne, Home
Assistant og Music Assistant.

## Det skal du bruge

- Home Assistant OS på **amd64** (Intel eller AMD), Core 2026.12 eller nyere,
  HTTPS og en administratorkonto. Første installation bygger et image med Firefox.
- [Music Assistant](https://www.music-assistant.io/) som app på samme maskine
  og integrationen [Music Assistant](https://www.home-assistant.io/integrations/music_assistant/).
  Afspilleren er udviklet til Music Assistant 2.11.x.
- En individuel Google Cast-højttaler, som findes både i Music Assistant og
  [Google Cast](https://www.home-assistant.io/integrations/cast/). Appen er
  målrettet Nest Audio og Nest Mini. Højttalergrupper understøttes ikke.
- Adgang til dit biblioteks GO!-side. Tjek, at du kan logge ind og lytte i en
  almindelig browser. Bibliotekernes adresser og loginforløb kan variere.

## Installation

1. **Tilføj appen i Apps** med knappen nedenfor. Du kan også vælge
   **Indstillinger → Apps → Installér app → ⋮ → Arkiver** og tilføje
   `https://github.com/sorenlouv/biblo-go-ha` præcis som vist. Installér
   **Biblo GO!**. Vent med at starte den.

   [![Tilføj app-arkivet](https://my.home-assistant.io/badges/supervisor_add_addon_repository.svg)](https://my.home-assistant.io/redirect/supervisor_add_addon_repository/?repository_url=https%3A%2F%2Fgithub.com%2Fsorenlouv%2Fbiblo-go-ha)

2. **Opret lydkilden og udfyld appens indstillinger.** Følg
   [opsætningen trin for trin](biblo_player/DOCS.md). Du skal kende
   GO!-adressen, dit Home Assistant-brugernavn og de to entiteter for hver
   højttaler. En lokal hjælper kan oprette lydkilden og vise de nødvendige id'er.

3. **Installér [Biblo GO! Sync](https://github.com/sorenlouv/biblo-go-ha-sync) i Marketplace.**
   Vælg derefter **Indstillinger → Enheder og tjenester → Tilføj integration → Biblo GO! Sync**.
   Vælg de samme Music Assistant-afspillere som i appen. Sync sørger for, at
   højttalerens pauseknap også sætter bogen på pause, når telefonen er væk.

   [![Åbn Biblo GO! Sync i Marketplace](https://my.home-assistant.io/badges/marketplace_repository.svg)](https://my.home-assistant.io/redirect/marketplace_repository/?owner=sorenlouv&repository=biblo-go-ha-sync&category=integration)

4. **Start appen**, og åbn boghylden. Prøv først **Søg → Prøvelyt** med
   lydstyrken sat lavt. Log derefter ind via personikonet. Der er flere
   [tips til afspilning og fejlfinding](biblo_player/DOCS.md#lyt-til-en-bog).

## Privatliv

Appen bruger værtsnetværket og har administratoradgang til Home Assistant
via Supervisor. Den åbner bibliotekets afspiller på din maskine. Alle, du
giver adgang til boghylden, kan se og betjene den samme bibliotekskonto.
Læs om [adgang, lagring og sikkerhed](biblo_player/DOCS.md#adgang-og-data)
før installation. Del aldrig låneoplysninger, tokens eller rå logfiler i en fejlrapport.

## Udvikling

Testene bruger kunstige lån, en lokal testdatabase og simulerede højttalere.
Brug [uv](https://docs.astral.sh/uv/) og Node.js 24 eller nyere.

```sh
uv run --no-project --python 3.13 --with-requirements requirements-test.txt playwright install firefox chromium
uv run --no-project --python 3.13 --with-requirements requirements-test.txt sh tests/check.sh
docker build -t biblo-player:test ./biblo_player
```

[MIT-licens](LICENSE) for kildekoden. Der følger ingen bøger, omslag, optagelser
eller biblioteksadgang med projektet.
