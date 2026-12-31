# Sauna Pay – installation (Home Assistant på Pi 5)

Gæsten åbner et link på sin mobil, vælger **tid** og **temperatur** og ser totalprisen.
Kortet **reserveres** for hele beløbet, før varmen tændes.
Når gæsten trykker **SLUK** (eller tiden er gået), trækkes kun de brugte minutter. Resten frigives.

## Prisen

`pris pr. minut = effekt (kW) × strømpris (kr/kWh inkl. afgifter) × (1 + tillæg) × belastning ÷ 60`

- **Strømpris:** tre kilder, i denne rækkefølge: en prissensor (kr/kWh eller øre/kWh), den **indbyggede elpris** (Energi Data Service, spotpris for DK1 eller DK2, ingen ekstra installation) og til sidst en fast pris. Spotprisen er uden moms, nettarif og afgifter: læg dem på med **Moms** og **Fast tillæg pr. kWh**.
- **Tillæg:** som standard 25 %.
- **Belastning:** 100 % = graderne ændrer ikke prisen. Sæt **forbrug ved laveste temperatur** lavere, hvis en lav temperatur skal være billigere. Panelet **Sauna Pay** kan finde tallet ud fra målt forbrug (**Match forbrug**).
- Prisen låses, når gæsten går til betaling.

## 1. Læg integrationen på Pi'en

Kopiér mappen `custom_components\sauna_pay` til `/config/custom_components/sauna_pay` (File editor, Samba share eller Studio Code Server).
Genstart: **Settings → System → Restart Home Assistant**.

## 2. Stripe testnøgler

Stripe Dashboard → **Test mode** → **Developers → API keys**: `pk_test_…` og `sk_test_…`.
Indtast dem kun i Home Assistant, aldrig i en chat.

## 3. Tilføj integrationen

**Settings → Devices & services → Add integration → Sauna Pay.**
Første skærm: nøglerne. Anden skærm:

- **Strømpris:** vælg en sensor (fx Nord Pool eller Energi Data Service), og/eller et **prisområde** (DK1/DK2) for den indbyggede elpris, eller skriv en fast pris pr. kWh. Moms og fast tillæg pr. kWh lægges oven i sensor-/spotprisen. Tillæg: 25.
- **Sauna / Infrarød:** kontakten der tænder og slukker, og effekten i kW. Det skal være en `switch`, `input_boolean`, `climate`, `fan` eller `light`. Et script kan ikke bruges, fordi det ikke kan slukke varmen igen.
- **Temperatur (valgfri):** en `number` eller `input_number`, hvis ovnen kan få en måltemperatur. Er kontakten en `climate`, bruges den automatisk. Uden temperatur vises kun tidsvalget.
- **Forbrugssensor (valgfri):** en sensor i kWh eller W. Den gemmer det målte forbrug for hver session, så **Match forbrug** kan bruges.
- **Maks. tid:** højst 180 minutter.

Ændres senere under **Configure** på integrationen.

## Panelet Sauna Pay (kun administratorer)

Sidebaren har panelet **Sauna Pay** med historik over alle sessioner (minutter, grader, målt forbrug, betalt beløb) og knappen **Match forbrug**, som ud fra det målte forbrug foreslår effekt og forbrug ved laveste temperatur. Du ser forslaget, før du trykker **Anvend**.
Sensoren **Strømpris brugt til prisen** viser den pris, gæsteprisen bygger på lige nu, og hvor den kommer fra.

## 4. Linket til gæsterne

Under enheden **Sauna Pay** står sensoren **Link til gæster**. Servicen `sauna_pay.show_link` viser det også som besked.
Linket indeholder en lang tilfældig nøgle. Del det kun med gæster (fx som QR-kode).
Skriv jeres Nabu Casa-adresse i **Adresse gæsterne bruger** (Stripe kræver `https`, når I bruger rigtige kort).

## 5. Test med Stripes testkort

Kort `4242 4242 4242 4242`, en fremtidig udløbsdato og et vilkårligt CVC.
I Stripe Dashboard (Test mode) → **Payments** står betalingen som **Uncaptured** (reserveret) og efter SLUK som **Succeeded** med det trukne beløb.

## 6. Webhook (valgfri, anbefalet)

Uden webhook starter varmen kun, hvis gæstens browser når at melde tilbage efter betalingen.
Stripe → **Developers → Webhooks → Add endpoint**: `https://<din-adresse>/api/sauna_pay/webhook`, hændelsen `payment_intent.amount_capturable_updated`.
Kopiér **Signing secret** (`whsec_…`) ind under **Configure**.

## 7. Gå live

**Settings → Devices & services → Sauna Pay → ⋮ → Reconfigure**: skift til `pk_live_…` og `sk_live_…`.

## Sådan opfører det sig

- Hvert påbegyndt minut tæller (mindst 1 minut), aldrig mere end den valgte tid.
- Slukkes varmekilden fra panelet eller Harvia-appen (switch/climate), stopper tiden efter ca. 1–2 minutter.
- Genstart af Home Assistant midt i en session er sikker: timeren genoptages.
- Varmen tændes kun, hvis kontakten kan nås, og den regnes først som tændt, når kontakten selv melder det. Ellers startes der ikke, og kortet belastes ikke.
- Varmen regnes først som slukket, når kontakten selv melder det. Indtil da er varmekilden optaget, der prøves igen hvert 30. sekund, og du får en besked i Home Assistant om at slukke selv.
- Bliver en start afbrudt på halvvejen (gæstens telefon mister forbindelsen, eller Home Assistant genstarter), slukkes varmen igen, og reservationen frigives.
- Betaling, der fejler (fx ingen internet), prøves igen hvert 30. sekund.
- Ikke-betalte forsøg droppes efter 10 minutter, og reservationen frigives.
- Én gæst ad gangen pr. varmekilde.
- Knappen **Sluk sauna / Sluk infrarød** i Home Assistant afslutter en session og trækker for de brugte minutter.
