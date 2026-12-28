# Biblo GO! til Home Assistant

Den officielle Biblo GO!-app understøtter ikke Chromecast. Det efterlader brugere med Bluetooth streaming hvor deres devices skal være i nærheden af højttaleren de vil afspille fra.
Med denne Home Assistant app kan du caste lydbøger fra Biblo GO! til Chromecast-kompatible højttalere.

## Installation

Kræver Home Assistant OS (Core 2026.12 eller nyere), Music Assistant 2.11 eller nyere som app
og samme højttaler i integrationerne Music Assistant og Google Cast.

1. Tilføj apparkivet, og installér **Biblo GO!** under **Indstillinger → Apps**.

   [![Tilføj apparkivet](https://my.home-assistant.io/badges/supervisor_add_addon_repository.svg)](https://my.home-assistant.io/redirect/supervisor_add_addon_repository/?repository_url=https%3A%2F%2Fgithub.com%2Fsorenlouv%2Fbiblo-go-ha)

2. Vælg din kommune på [biblogo.dk](https://biblogo.dk/), og kopiér adressen på bibliotekets GO!-side.
   Start Biblo GO! i Home Assistant, indsæt adressen, og vælg højttalere.
3. Vælg **Gem og genstart appen**. Log ind på GO! via personikonet.

[Opsætning, adgang og opdatering fra 1.0](biblo_player/DOCS.md)
