# Opsætning af Biblo GO!

Installér Music Assistant under **Indstillinger → Apps** i Home Assistant.
Under **Enheder og tjenester** skal højttaleren findes i både Music Assistant og Google Cast.

## Lydkilde

Du skal være administrator i Home Assistant og Music Assistant.
Opret et langtidstoken under **Profil → Sikkerhed** i Home Assistant.

Kør følgende med Git og [uv](https://docs.astral.sh/uv/). Erstat adressen
og højttalerens to entitets-id'er (Music Assistant først, Google Cast sidst).
Gentag `--speaker` for hver højttaler.

```sh
git clone https://github.com/sorenlouv/biblo-go-ha.git
cd biblo-go-ha
uv run --no-project --python 3.13 --with websocket-client==1.9.0 \
  python setup_music.py https://ha.example.org \
  --speaker media_player.music_a media_player.cast_a
```

Indtast kun tokenet i det skjulte felt. Mangler lydkilden, så gentag
`uv run`-kommandoen med `--apply` til sidst for at oprette den.
Tilbagekald tokenet efter brug.

## Konfiguration

Tilpas eksemplet under **Konfiguration** i appen. Brug kilde-URI'en
og de fire id'er fra kommandoen. Tilføj én post pr. højttaler.

```yaml
users: [demo]                      # Brugernavne i Home Assistant
go_host: www.go.example.dk         # Bibliotekets GO!-adresse uden https:// og sti
source: vban_receiver--Example://audio_source/main
ma_origin: http://192.0.2.10:8097  # Music Assistants streamserver med port
speakers:
  - label: Højttaler A
    player: media_player.music_a
    cast: media_player.cast_a
    ma_id: pl000000000001
    cast_uuid: 00000000-0000-4000-8000-000000000001
```

Gem indstillingerne, og [konfigurér Biblo GO! Sync](https://github.com/sorenlouv/biblo-go-ha-sync#installation).
Start appen, og log ind på GO! via personikonet.

## Adgang og data

Appen bruger værtsnetværket og har administratoradgang til Home Assistants API.
Brug HTTPS, og behold beskyttelsestilstand. Alle godkendte brugere deler
bibliotekskonto, lån og bogmærker. Gem aldrig loginoplysninger i konfigurationen.

Bogtitler kan vises på Cast-enheder og i Home Assistants historik.
Browserprofil og bogmærker indgår ikke i appens backup.
