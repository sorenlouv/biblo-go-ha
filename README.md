# Biblo GO! til Home Assistant

Den officielle Biblo GO!-app understøtter ikke Chromecast. Med Bluetooth skal din telefon eller computer være i nærheden af højttaleren.

Med denne Home Assistant-app kan du caste lydbøger fra Biblo GO! til Chromecast-kompatible højttalere.

## Installation

Kræver Home Assistant OS (Core 2026.12 eller nyere), den stabile Music Assistant-app (2.11 eller nyere)
og samme højttaler i integrationerne Music Assistant og Google Cast.

1. Tilføj apparkivet, og installér **Biblo GO!** under **Indstillinger → Apps**.

   [![Tilføj apparkivet](https://my.home-assistant.io/badges/supervisor_add_addon_repository.svg)](https://my.home-assistant.io/redirect/supervisor_add_addon_repository/?repository_url=https%3A%2F%2Fgithub.com%2Fsorenlouv%2Fbiblo-go-ha)

2. Vælg din kommune på [biblogo.dk](https://biblogo.dk/), og kopiér adressen på bibliotekets GO!-side.
   Start Biblo GO! i Home Assistant, indsæt adressen, og vælg højttalere.
3. Vælg **Gem og genstart appen**. Brug **Log ind** på boghylden. Vi anbefaler HTTPS.

Med [flere profiler](biblo_player/DOCS.md#profiler) kan I skiftes til at bruge samme højttaler eller lytte til hver sin bog på hver sin højttaler.

[Opsætning og adgang](biblo_player/DOCS.md)
