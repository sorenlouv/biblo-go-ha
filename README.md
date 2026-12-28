# Biblo GO! til Home Assistant

Biblo GO!-appen understøtter ikke Chromecast. Med Bluetooth skal min telefon
eller computer være i nærheden af højttaleren.

Med denne app kan du caste lydbøger fra Biblo GO! til Chromecast-kompatible højttalere.

## Installation

Kræver Home Assistant OS (amd64, Core 2026.12 eller nyere), Music Assistant og Google Cast.

1. Tilføj apparkivet, og installér **Biblo GO!**. Vent med at starte appen.

   [![Tilføj apparkivet](https://my.home-assistant.io/badges/supervisor_add_addon_repository.svg)](https://my.home-assistant.io/redirect/supervisor_add_addon_repository/?repository_url=https%3A%2F%2Fgithub.com%2Fsorenlouv%2Fbiblo-go-ha)

2. [Konfigurér lydkilden og højttalerne](biblo_player/DOCS.md).
3. Installér [Biblo GO! Sync](https://github.com/sorenlouv/biblo-go-ha-sync) via Marketplace.

   [![Åbn Biblo GO! Sync i Marketplace](https://my.home-assistant.io/badges/marketplace_repository.svg)](https://my.home-assistant.io/redirect/marketplace_repository/?owner=sorenlouv&repository=biblo-go-ha-sync&category=integration)

4. [Tilføj integrationen](https://my.home-assistant.io/redirect/config_flow_start/?domain=biblo_go),
   vælg de samme Music Assistant-afspillere, og start appen.
