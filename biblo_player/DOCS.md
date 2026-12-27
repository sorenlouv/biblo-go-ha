# Opsætning af Biblo GO!

Start med [krav og installation](https://github.com/sorenlouv/biblo-go-ha#installation).
Brug app-arkivets nøjagtige adresse. Home Assistant beregner appens id ud fra
adressen, og Biblo GO! Sync sender kun til det id.

## Adgang og data

- Behold beskyttelsestilstand, og brug HTTPS. Boghylden bruger Home Assistants
  ingress og en liste med tilladte brugernavne. Giv kun adgang til personer,
  der må bruge hele bibliotekskontoen. Alle ser samme lån og bogmærker.
- Appen bruger værtsnetværket til Cast og lyd på samme maskine. Processen,
  der overvåger højttalerne, får administratoradgang til Home Assistants API.
  Den kan genoprette en afbrudt lydkilde på den valgte højttaler. Firefox
  kører under en anden bruger uden Home Assistant-tokenet.
- Når du logger ind, sendes dine tastetryk til Firefox i appen. Angiv aldrig
  lånernummer, pinkode eller token i appens konfiguration. Kontrollér selv
  bibliotekets adresse, før du indtaster noget. Appen henter omslag hos DBC.
- Firefox-profilen og de lokale bogmærker ligger under `/data/home` og er
  undtaget fra appens backup. Bogmærker udløber efter 90 dage. Bogtitler
  kan ses af andre Cast-brugere og i Home Assistants historik. Log ud af
  GO!, inden du skifter konto eller fjerner appen.

## 1. Opret lydkilden

Brug den stabile Music Assistant-app på samme Home Assistant OS-installation.
Kilden skal hedde **Biblo GO!** og bruge [VBAN Receiver](https://www.music-assistant.io/plugins/vban-receiver/)
på loopback. Hjælperen nedenfor kan angive loopback direkte, også når
Music Assistants liste over netværkskort ikke viser den.

Find først den samme fysiske højttaler i de to integrationer under
**Indstillinger → Enheder og tjenester**. Notér entitets-id'et fra Music
Assistant og derefter id'et fra Google Cast.

På din egen computer med [uv](https://docs.astral.sh/uv/) og Git kan du
køre følgende. Udskift adressen og begge entitets-id'er med dine egne.
Du kan gentage `--speaker` med et nyt par for hver højttaler.

```sh
git clone https://github.com/sorenlouv/biblo-go-ha.git
cd biblo-go-ha
uv run --no-project --python 3.13 --with websocket-client==1.9.0 python setup_music.py https://ha.example.org --speaker media_player.music_a media_player.cast_a
```

Hjælperen beder om et Home Assistant-administratortoken i et skjult felt.
Brug et særskilt langtidstoken fra din Home Assistant-profil under **Sikkerhed**.
Indtast det kun i det skjulte felt. Hjælperen gemmer det ikke. Tilbagekald
det efter opsætningen. Du skal også være administrator i Music Assistant.

- Første kørsel læser opsætningen. Den viser højttalerens id'er og fortæller,
  om den vil oprette en modtager. Gentag kommandoen med `--apply` til sidst
  for at oprette den. Hjælperen starter ingen afspilning.
- Den opretter kun en manglende modtager. Hvis du har en i forvejen, skal du
  selv kontrollere indstillingerne i Music Assistant. Vælg både lytteadresse
  og afsender `127.0.0.1`, UDP-port `6980`, streamnavn `Biblo`, stereo
  `S16LE` og `44100` Hz. Slå lydanalyse fra. Undgå at åbne modtageren på
  alle netværkskort.
- Gem den viste kilde-URI og højttalerens id'er lokalt til næste trin.

## 2. Indstil appen

Åbn **Konfiguration** i appen. Eksemplet viser formatet med opdigtede værdier.
Erstat alle værdier. Brug en separat post under `speakers` for hver højttaler.

```yaml
users:
  - demo
go_host: www.go.example.dk
source: vban_receiver--Example://audio_source/main
ma_origin: http://192.0.2.10:8097
speakers:
  - label: Højttaler A
    player: media_player.music_a
    cast: media_player.cast_a
    ma_id: pl000000000001
    cast_uuid: 00000000-0000-4000-8000-000000000001
```

- `users` er brugernavne til Home Assistant. Brug en administratorkonto,
  og skriv brugernavnet præcis som ved login.
- `go_host` er værtsnavnet på bibliotekets egen GO!-forside. Kopiér det
  fra adresselinjen efter en eventuel omdirigering. Brug kun værtsnavnet
  uden `https://` og sti. Appen understøtter adresser af formen
  `go.…dk` og `www.go.…dk`. Andre loginforløb kan kræve tilpasning.
- `source` er hele den viste kilde-URI. `ma_origin` er den adresse og port,
  som Music Assistants streamserver annoncerer til højttaleren, normalt
  `http://` efterfulgt af maskinens lokale IP-adresse og `:8097`. Brug
  streamserverens indstillinger. Undlad sti, afsluttende skråstreg og
  afspilningslinks. En forkert adresse kan forhindre pause og genoprettelse.
- `label` er navnet i boghylden. De fire øvrige felter kommer fra
  `--speaker`. Kontrollér, at begge entiteter tilhører samme højttaler.
  Gentag opsætningen efter en omdøbning eller udskiftning.
- Valgfrit kan du angive `timer: timer.min_timer` for en højttaler, hvor en
  eksisterende HA-timer styrer sengetid. Den begrænser genoprettelse. Du skal
  selv have en automation, der stopper almindelig afspilning ved udløb.
- På én højttaler med ukomprimeret WAV og uden ekstern timer kan du prøve
  `fast: true`. Det gør en kort pause i den nye, tavse Cast-forbindelse
  og kan reducere ventetiden på Nest Audio. Lad det være slået fra først.

Gem, og installér [Biblo GO! Sync](https://github.com/sorenlouv/biblo-go-ha-sync).
Vælg de samme Music Assistant-enheder i integrationen. Start derefter appen.
Du kan slå automatisk start til, når opsætningen virker.

## Lyt til en bog

1. Vælg en højttaler. Sæt lydstyrken lavt, og afprøv **Søg → Prøvelyt**.
   Pause på højttaleren skal også sætte tiden i boghylden på pause.
2. Åbn personikonet, vælg login i GO!, og følg bibliotekets vejledning.
   Tryk **Tastatur** efter valg af et felt, hvis det er nødvendigt.
   Vælg **Til boghylden**, og opdatér **Mine lån**.
3. Tryk på et omslag. **Venter på lyd…** betyder, at bogen er i gang i
   Firefox, mens højttaleren stadig kan afspille stilhed. Når lyden er
   startet, kan du lukke boghylden.
4. Flyt skyderen for at spole. **Pause** gemmer din plads. Ved en længere
   pause spoler appen fem sekunder tilbage. Månen sætter en sovetimer på
   15, 30, 45 eller 60 minutter. **Stop** afbryder også lydforbindelsen.
   Brug Stop før skift af højttaler, og sæt timeren igen.
5. For at låne en ny bog kan du vælge **Se på GO!**. Du skal muligvis
   logge ind igen i browseren på telefonen. Opdatér derefter boghylden.

## Hvis noget går galt

- **Ingen adgang** – kontrollér HA-brugernavnet, administratorrettigheder
  og at du åbnede appen via Home Assistant. En genstart af appen kan
  kræve nyt bibliotekslogin.
- **Ingen lyd** – kontrollér højttalerens lydstyrke og at du kan se livekilden
  **Biblo GO!** i Music Assistant. Kontrollér receiverens IP-adresser, navn
  og port. Ved udfald på Nest Mini kan du prøve komprimeret lyd til livekilder.
- **Bogen stopper efter cirka 50 sekunder** – kontrollér valgte afspillere
  i Sync og at du bruger appens oprindelige arkivadresse. Hvis appen
  mister kontakten til højttaleren, sætter den bogen på pause.
- **Afbrudt afspilning** – appen forsøger kun automatisk genoprettelse ved
  en bekræftet Cast-fejl eller en fastlåst afspiller. Kontrollér højttaleren,
  inden du prøver igen. Vælg samme omslag for at genoptage et lån.
- **Afinstallation** – stop afspilning, log ud, og fjern Sync og appen.
  Appens lokale profil og bogmærker går tabt. Fjern kun den VBAN-modtager,
  du har oprettet til Biblo GO!.
