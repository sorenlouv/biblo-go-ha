# Biblo GO! til Home Assistant

Biblo GO! app'en understøtter ikke Chrome Cast, og bluetooth kræver at min telefon/computer er i nærheden af den højtaler jeg vil afspille på.

Med denne app kan du caste lydbøger fra Biblo GO! til Chrome Cast kompatible højtalere.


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


