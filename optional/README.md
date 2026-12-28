# Lydstyrkeknapper på Android

Denne pakke er kun til telefonens fysiske lydstyrkeknapper i Home Assistant Companion.

1. Fjern en eventuel tidligere Biblo GO! Sync-integration.
2. Gem [biblo_volume.yaml](https://raw.githubusercontent.com/sorenlouv/biblo-go-ha/main/optional/biblo_volume.yaml)
   i `/config/packages/`. Aktivér [pakker](https://www.home-assistant.io/docs/configuration/packages/)
   med `packages: !include_dir_named packages` under `homeassistant:`, hvis de ikke allerede er aktiveret.
3. Kontrollér konfigurationen, og genstart Home Assistant.
4. Vælg **Biblo GO!** under **Companion app → Media controls** på telefonen.

Knapperne følger højttaleren, mens boghylden er i forgrunden. Android afgør, hvilken mediesession der modtager trykket.
