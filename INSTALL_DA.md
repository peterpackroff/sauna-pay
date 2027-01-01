# Sauna Pay – installation (Home Assistant på Pi 5)

Gæsten åbner et link på sin mobil, vælger **tid** og **temperatur** og ser totalprisen.
Kortet **reserveres** for hele beløbet, før varmen tændes.
Når gæsten trykker **SLUK** (eller tiden er gået), trækkes kun de brugte minutter.
Resten frigives.

## Vigtigt: kontakten eller ovnen skal have sin egen timer

Home Assistant kan ikke slukke noget, når den ikke kører.
Ved strømsvigt, nedbrud, opdatering eller en Pi der hænger, er der ingen, der holder øje med tiden.
Derfor skal kontakten (relæet) eller ovnen selv have en **automatisk slukning**, fx en timer i relæet eller ovnens egen maks. tid.
Sæt den lidt over **Maks. tid** i Sauna Pay.
Den timer er den rigtige sikring.
Sauna Pay er det, der gør det nemt oven på.

## Prisen

`pris pr. minut = effekt (kW) × strømpris (kr/kWh inkl. afgifter) × (1 + tillæg) × belastning ÷ 60`

- **Strømpris:** tre kilder, i denne rækkefølge: en prissensor, den **indbyggede elpris** (Energi Data Service, spotpris for DK1 eller DK2, ingen ekstra installation) og til sidst en fast pris.
- **Prissensorens enhed:** kr/kWh bruges direkte, øre/kWh og priser pr. MWh regnes om, og en sensor uden enhed læses som kr/kWh.
- En sensor i en anden valuta (EUR, cent, SEK, NOK, USD) bruges ikke, og så bruges den næste kilde.
- **Moms** og **Fast tillæg pr. kWh** lægges på den indbyggede elpris, som er uden moms, nettarif og afgifter.
- De lægges også oven i prissensorens tal, medmindre du sætter kryds i **Prissensoren er allerede inkl. moms og afgifter**.
- En pris på nul eller under nul bruges ikke, og så bruges den næste kilde.
- **Tillæg:** som standard 25 %.
- **Belastning:** 100 % = graderne ændrer ikke prisen.
- Sæt **forbrug ved laveste temperatur** lavere, hvis en lav temperatur skal være billigere.
- Panelet **Sauna Pay** kan finde tallet ud fra målt forbrug (**Match forbrug**).
- Prisen låses, når gæsten går til betaling.
- Stripe kan ikke trække mindre end 2,50 kr., så en meget kort brug koster 2,50 kr.
- Det står på gæstens side.

## 1. Læg integrationen på Pi'en

Kopiér mappen `custom_components\sauna_pay` til `/config/custom_components/sauna_pay` (File editor, Samba share eller Studio Code Server).
Genstart: **Settings → System → Restart Home Assistant**.
Kræver Home Assistant 2026.12.1 eller nyere.

## 2. Stripe testnøgler

Stripe Dashboard → **Test mode** → **Developers → API keys**: `pk_test_…` og `sk_test_…`.
Indtast dem kun i Home Assistant, aldrig i en chat.

## 3. Tilføj integrationen

**Settings → Devices & services → Add integration → Sauna Pay.**
Første skærm: nøglerne.
Anden skærm:

- **Strømpris:** vælg en sensor (fx Nord Pool eller Energi Data Service), og/eller et **prisområde** (DK1/DK2) for den indbyggede elpris, eller skriv en fast pris pr. kWh.
- **Prissensoren er allerede inkl. moms og afgifter:** sæt kryds, hvis sensoren viser den fulde pris, så der ikke lægges moms og tillæg på to gange.
- **Sauna / Infrarød:** kontakten der tænder og slukker, og effekten i kW.
- Det skal være en `switch`, `input_boolean`, `climate`, `fan` eller `light`.
- Et script kan ikke bruges, fordi det ikke kan slukke varmen igen.
- Sauna og infrarød kan ikke bruge den samme kontakt.
- **Temperatur (valgfri):** en `number` eller `input_number`, hvis ovnen kan få en måltemperatur.
- Er kontakten en `climate`, bruges den automatisk.
- Uden temperatur vises kun tidsvalget.
- **Højeste temperatur gæsten kan vælge (valgfri):** et loft, hvis gæsten ikke må skrue helt op.
- Tom = ovnens egen højeste temperatur.
- **Forbrugssensor (valgfri):** en sensor i kWh eller W.
- Den gemmer det målte forbrug for hver session, så **Match forbrug** kan bruges.
- **Maks. tid:** højst 180 minutter.
- **Sluk varmen, når Home Assistant lukker ned:** se afsnittet om genstart nedenfor.

Ændres senere under **Configure** på integrationen.
Gemmer du indstillingerne midt i en session, kører sessionen videre.

## Sælger, vilkår og kvittering

Udfyld under **Settings → Devices & services → Sauna Pay → Configure**: navn, adresse, e-mail og telefon på sælgeren, og eventuelt CVR-nummer, aldersgrænse og **Momsregistreret**.
Når de fire første er udfyldt, viser gæstesiden et link til vilkår og regler om oplysninger før betaling, og slutsiden viser en kvittering.
Teksterne er eksempler og ikke juridisk rådgivning: læs dem igennem, før rigtige gæster bruger siden.

## Panelet Sauna Pay (kun administratorer)

Sidebaren har panelet **Sauna Pay** med historik over alle sessioner (minutter, grader, målt forbrug, betalt beløb og Stripes nummer på betalingen).
Skal en gæst have penge tilbage, finder du betalingen i Stripe Dashboard ud fra nummeret i kolonnen **Stripe-betaling** og refunderer dér.
Knappen **Match forbrug** foreslår effekt og forbrug ved laveste temperatur ud fra det målte forbrug.
Du ser forslaget, før du trykker **Anvend**.
Sensoren **Strømpris brugt til prisen** viser den pris, gæsteprisen bygger på lige nu, og hvor den kommer fra.

## 4. Linket til gæsterne

Servicen `sauna_pay.show_link` viser linket som en besked i Home Assistant.
Slet beskeden, når du har kopieret linket, for alle brugere kan læse beskeder.
Sensoren **Link til gæster** er slået fra som standard, fordi alle brugere kan læse en sensor, og den gemmes i historikken.
Du kan slå den til under enheden **Sauna Pay**, hvis du vil have den.
Har du installeret før version 2.0, er din sensor stadig slået til: slå den fra, hvis andre end dig logger ind i Home Assistant.
Linket indeholder en lang tilfældig nøgle.
Del det kun med gæster (fx som QR-kode).
Skriv jeres Nabu Casa-adresse i **Adresse gæsterne bruger**.
Med rigtige kort skal linket starte med `https://`, ellers kan indstillingerne ikke gemmes.

Under enheden **Sauna Pay** står også:

- **Nyt gæstelink** (knap): laver et nyt link, og det gamle virker ikke mere.
- Brug den, når en tidligere gæst ikke længere skal kunne betale og tænde.
- En gæst, der sidder i saunaen med det gamle link, kan stadig trykke SLUK.
- Husk at skifte QR-koden.
- **Åben for gæster** (kontakt): slået fra kan ingen reservere eller tænde, og siden viser varmekilderne som ikke tilgængelige.
- En session, der allerede kører, fortsætter.

Kun administratorer kan bruge de to og knapperne **Sluk sauna / Sluk infrarød**.

## 5. Test med Stripes testkort

Kort `4242 4242 4242 4242`, en fremtidig udløbsdato og et vilkårligt CVC.
I Stripe Dashboard (Test mode) → **Payments** står betalingen som **Uncaptured** (reserveret) og efter SLUK som **Succeeded** med det trukne beløb.

## 6. Webhook (valgfri, anbefalet)

Uden webhook starter varmen kun, hvis gæstens browser når at melde tilbage efter betalingen.
Stripe → **Developers → Webhooks → Add endpoint**: `https://<din-adresse>/api/sauna_pay/webhook`.
Vælg de to hændelser `payment_intent.amount_capturable_updated` og `payment_intent.payment_failed`.
Kopiér **Signing secret** (`whsec_…`) ind under **Configure**.
Den første hændelse starter varmen, også hvis gæsten har lukket siden.
Den anden tæller afviste kort: efter 3 afviste kort opgives reservationen, så siden ikke kan bruges til at afprøve stjålne kort.
Har du allerede en webhook fra en tidligere version, så tilføj `payment_intent.payment_failed` til den.

## 7. Gå live

**Settings → Devices & services → Sauna Pay → ⋮ → Reconfigure**: skift til `pk_live_…` og `sk_live_…`.
Linket til gæsterne skal starte med `https://`, før de rigtige nøgler kan gemmes.
Slå **Radar** til i Stripe Dashboard, så Stripe selv afviser stjålne kort.
Nøgler til en anden Stripe-konto kan ikke gemmes, mens en session kører eller mangler at blive betalt: vent, til den er færdig.

## Genstart, strømsvigt og når integrationen slås fra

- En betalt session fortsætter, mens Home Assistant genstarter.
- Så snart Home Assistant er oppe igen, holdes hver session op mod varmekilden: er tiden gået, slukkes der, og er varmekilden slukket, afsluttes sessionen.
- Gæsten betaler ikke for den tid, Home Assistant var væk (over halvandet minut), fordi ingen kunne se, om der var varme.
- Var tiden udløbet, mens Home Assistant var væk, betaler gæsten kun frem til sidste gang, varmekilden blev set tændt.
- Sætter du kryds i **Sluk varmen, når Home Assistant lukker ned**, slukkes varmen ved hver nedlukning og genstart, og gæsten betaler for de brugte minutter.
- Krydset er slået fra som standard.
- Slår du integrationen fra (**Disable**) eller sletter den, stoppes alle sessioner på samme måde, uanset krydset.
- Ved strømsvigt og nedbrud kan Home Assistant ikke nå at slukke: det er derfor, kontakten eller ovnen skal have sin egen timer.

## Sådan opfører det sig

- Hvert påbegyndt minut tæller (mindst 1 minut), aldrig mere end den valgte tid.
- Slukkes varmekilden fra panelet eller Harvia-appen (switch/climate), stopper tiden efter ca. 1–2 minutter.
- Varmen tændes kun, hvis kontakten kan nås, og den regnes først som tændt, når kontakten selv melder det.
- Ellers startes der ikke, og kortet belastes ikke.
- Varmen regnes først som slukket, når kontakten selv melder det.
- Indtil da er varmekilden optaget, der prøves igen hvert 30. sekund, og du får en besked i Home Assistant om at slukke selv.
- Der slukkes altid først, og først bagefter tales der med Stripe: en langsom Stripe forsinker ikke slukningen, heller ikke af den anden varmekilde.
- Bliver en start afbrudt på halvvejen (gæstens telefon mister forbindelsen, eller Home Assistant genstarter), slukkes varmen igen, og reservationen frigives.
- Mister gæstens telefon forbindelsen, eller genindlæses siden, kan gæsten stadig trykke SLUK bagefter.
- Betaling, der fejler, prøves igen med længere og længere mellemrum (30 sekunder, 1 minut, 2 minutter og så videre, højst en time imellem).
- Efter 3 fejl i træk får du en besked i Home Assistant med Stripes nummer på betalingen.
- Stripe holder kun en reservation i ca. 7 dage: træk beløbet i Stripe Dashboard, hvis fejlen bliver ved.
- Ikke-betalte forsøg droppes efter 5 minutter, og reservationen frigives.
- Fra samme adresse kan der kun være ét ikke-betalt forsøg ad gangen.
- Én gæst ad gangen pr. varmekilde.
- Knappen **Sluk sauna / Sluk infrarød** og servicen `sauna_pay.stop` afslutter en session og trækker for de brugte minutter.
- Er der kun et ikke-betalt forsøg, frigives det, så ingen kan holde varmekilden optaget uden at betale.
- Historikken gemmer de seneste 500 sessioner, der har kørt, og ikke-betalte forsøg kan ikke skubbe dem ud.

## Når du opdaterer til version 2.0

- Sørg for, at kontakten eller ovnen har sin egen timer (se øverst).
- Viser din prissensor allerede prisen inkl. moms og afgifter, så sæt kryds i **Prissensoren er allerede inkl. moms og afgifter** under **Configure**.
- Uden krydset regnes prisen som før.
- Står din prissensor i kr. pr. MWh, blev prisen før læst 1000 gange for højt, og nu regnes den om.
- Står den i en anden valuta, bruges den ikke længere: tjek sensoren **Strømpris brugt til prisen**.
- Tilføj hændelsen `payment_intent.payment_failed` til din webhook i Stripe.
- Slå **Radar** til i Stripe.
- Slå sensoren **Link til gæster** fra, hvis andre end dig logger ind i Home Assistant.
- Bruger du rigtige kort, skal linket starte med `https://`: ellers får du en besked i Home Assistant og skal skrive adressen under **Configure**.
