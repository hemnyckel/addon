# Ändringar

## 0.10.50

- Ägaren kan ange maskinens anslutning till L1–L3 separat från den observerade
  lastökningen. En avvikelse pausar start- och fasflyttsråd; efter ett ändrat
  fasval lär sig profilen från nya körningar. Historiken finns kvar.

## 0.10.49

- Ägaren kan lägga till, redigera och arkivera maskiner i appen utan att
  förlora körningar. Spishällens två faser och laddboxens tre behandlas som
  flerfaslaster. Dammsugare, torkskåp och Wall Connector ingår i grundlistan.
- Visa kabelstatus, aktiv laddning, effekt och A/B/C från Wall Connector i HA.
  Automatisk loggning av laddpass kan slås på separat.

## 0.10.48

- Frivillig delad maskinhistorik i Energi: markera starter, jämför körningar och
  lär av lastens fasström. Diskmaskinslogg från en separat effektgivare och
  fasavisering per telefon kan slås på i appen.

## 0.10.47

- Hemnyckels Energi-flik kan läsa fasström och toppar från elmätarens tre
  Home Assistant-sensorer. Visa aktuell huvudsäkring och ett eget mål per fas.
  Aktiveras genom att ange tre sensor-id:n i L1, L2, L3-ordning; gäster får
  varken livevärden eller historik.

## 0.10.46

- Ägare får en garageavisering när en ändlägesgivare förblir otillgänglig,
  när givarna motsäger varandra eller när en påbörjad körning inte når ett
  bekräftat ändläge. Aviseringen öppnar portkortet. Ett fel aviseras en gång
  och återställningen får ett eget tyst besked.
- Kör vidare kräver ett bekräftat stillastående mellanläge även i reläet.

## 0.10.45

- De trådlösa portgivarna journalför när porten börjar öppnas eller stängas
  och när den når ett ändläge, även om den återvänder till samma ändläge.
  Utan ett matchande appkommando märks körningen ”Fysisk knapp (antagen)”
  utan personnamn. Pushnotiser skickas fortfarande vid bekräftade ändlägen.

## 0.10.44

- Ägare tilldelar garageporten per person. Familj och gäster får portåtkomst
  först när den tilldelas; gästens tidsschema och slutdatum gäller även porten.
  Tilldelningen omfattar portkortet, kameran och styrningen. Befintliga
  parkopplingar, låskoder och fingeravtryck finns kvar.

## 0.10.43

- Garageporten kan öppnas och stängas från ett bekräftat trådlöst ändläge
  via ESPHomes spärrade pulsknapp. Journal, push och Live Activity följer
  ändlägena.
- En öppen port påminner efter tio minuters inaktivitet när garagekamerornas
  aktivitetsgivare har konfigurerats och kamerorna fungerar.

## 0.10.42

- Garageportens läge kan visas med två trådlösa ändlägeskontakter. Motorns
  styrning fortsätter använda ESPHome och dess lokala spärrar.

## 0.10.41

- När den sista telefonen tas bort spärras den direkt. Låskoder som inte
  kunnat tas bort ligger kvar i en kö och försöks igen, även efter omstart.
  Appen får veta vilka dörrar som väntar på besked.
- Uppdatera Hemnyckel-integrationen till minst 2.5.1 först, så att en fördröjd
  återkallelse inte kan radera en ny gästs kod på samma plats.

## 0.10.40

- **Frigate-vägen är borttagen.** Den gav en snabbare start (0,13 s mot 8,7 s)
  men gick inte att spela: go2rtc levererar bara fMP4, och AVPlayer visar en
  bildruta och lämnar sedan bilden stående. Att ha kvar en väg som ser ut att
  fungera men inte gör det är värre än att inte ha den. Koden finns i
  historiken (0.10.34–0.10.39) om den blir aktuell igen.
- Sonden `GET /camera/<dörr>/probe` och `camera_sources` i `/health` försvinner
  med den — de fanns bara för att utreda Frigate.

## 0.10.39

- **Strömmen hålls varm i fem minuter i stället för trettio sekunder.** En port
  tittas på i skurar — gå ut, kom tillbaka, titta igen — och Home Assistant
  behöver flera sekunder för att starta en egen ström. Kameran spelas redan in
  dygnet runt, så en längre varm period kostar bara en remux.

## 0.10.38

- **Fönstret förfylls direkt.** go2rtc visar bara två segment i spellistan men
  behåller flera sekunder bakåt. När en session öppnas hämtas de äldre
  segmenten in på en gång, så spelaren har djup nog att starta utan att vänta
  på att fönstret ska växa fram.
- **`/health` säger vilken kameraväg som användes** (`camera_sources`), så det
  går att se om bilden kom från Frigate eller Home Assistant utan att gissa.

## 0.10.37

- **Värmaren rör inte sessionen medan någon tittar.** Den pollade playlisten
  och nyaste bildrutan varannan sekund även när appen spelade samma ström —
  och appens AVPlayer stannade då efter första bildrutan. Nu börjar värmaren
  först efter 2,5 sekunders tystnad, alltså när bladet stängts, och håller
  sedan strömmen varm som förut.

## 0.10.36

- **Home Assistant är standardvägen igen.** Frigates ström visade sig inte
  gå att spela i appen (go2rtc håller bara två segment, och AVPlayer vägrar
  starta en så tunn live-ström — fönstret i 0.10.35 räcker inte hela vägen).
  Appen ska visa det som går att lita på, så standard är nu Home Assistants
  HLS, precis som när livebilden bevisades fungera. Frigates väg finns kvar
  bakom `?source=frigate` för den som vill fortsätta prova.

## 0.10.35

- **Reläet håller ett riktigt HLS-fönster framför go2rtc.** go2rtc har
  alltid exakt två segment i sin spellista — en sekund — och producerar bara
  medan någon hämtar bildrutor. hls.js startar på ett fragment, men AVPlayer
  vägrar börja en live-ström som är så tunn, så appen blev stående på sin
  stillbild med en fullt frisk ström bakom. Reläet följer nu go2rtc:s
  rullande lista, minns de senaste åtta segmenten och serverar en spellista
  som är djup nog för en försiktig spelare. Bildrutorna hämtas fortfarande
  direkt från go2rtc — det är det som får den att producera.
- `/camera/<dörr>/stream?source=homeassistant` tvingar Home Assistants väg,
  användbart när en klient inte klarar Frigates ström.
- Proxyn löser om Frigate-adressen när minnescachen gått ut, i stället för
  att svara 404 mitt i en titt.

## 0.10.34

- **Livebilden kan komma från Frigate.** Finns Frigate med go2rtc i
  add-onnätet används dess ström först: kameran går redan där, så bilden är
  framme på en gång i stället för att Home Assistant ska starta en egen ström
  på flera sekunder. Svarar den inte faller reläet tillbaka på Home
  Assistant precis som förut, och ett hem utan Frigate betalar bara en kort
  sökning som sedan minns svaret i fem minuter.
- Sökvägarna speglas rakt av (`/api/camera/<dörr>/f/<ström>/…`), så go2rtc:s
  relativa URI:er och dess `id`-parameter fortsätter fungera, med
  enhetstoken på varje URI precis som för Home Assistants HLS.

## 0.10.33

- **Sond för Frigate/go2rtc.** Frigate håller kamerorna igång dygnet runt och
  kan därför ge en levande ström direkt, där Home Assistant behöver flera
  sekunder för att starta en egen. Frigates portar är normalt inte
  publicerade på värden — bara nåbara inifrån add-onnätet — så reläet provar
  de vanliga adresserna och rapporterar vad som svarar:
  `GET /api/camera/<dörr>/probe`. Ingen ström används än; sonden finns för att
  veta vilken väg som fungerar i det här hemmet innan något kopplas om.

## 0.10.32

- **En tittad kameraström hålls varm i 30 sekunder.** Att starta strömmen i
  Home Assistant tar flera sekunder, och garagebladet öppnas två gånger i rad
  — titta, tryck, titta igen. Efter sista förfrågan pollar reläet därför
  variantplaylisten och den nyaste bildrutan varannan sekund, så nästa blick
  är omedelbar. Playlisten ensam räcker inte: Home Assistant slutar producera
  när ingen ber om bilderna och släpper sessionen inom ett par tio sekunder.
  Mätt mot en skarp kamera: kall öppning 8,7 s, återöppning efter 45–75 s
  0,3–0,9 s med samma session.

## 0.10.31

- **Spelarens LL-HLS-fråga går vidare till Home Assistant.** En lågLatens-
  spelare ber om en *blockerande* omladdning (`_HLS_msn`/`_HLS_part`) och
  förväntar sig att servern håller svaret tills sekvensen finns. Proxyn
  svalde parametrarna och svarade "inget nytt" direkt — spelaren blev stående
  på sin sista bildruta medan tidslinjen stod still. Nu följer `_HLS_*` med
  oförändrade till Home Assistant, och en blockerande läsning får längre
  tidsgräns (40 s) än ett segment (15 s).

## 0.10.30

- **Kameraströmmen går över den anslutning vi redan har.** `camera/stream`
  finns bara som websocket-kommando, och att öppna en *andra* websocket till
  Home Assistant för varje blick på garaget var både långsammare och ömtåligare
  — särskilt genom supervisor-proxyn, där en extra anslutning kan nekas. Nu
  skickas kommandot på den befintliga händelseanslutningen och svaret plockas
  upp av samma läsloop (id → väntande framtid, med timeout).
- Ett misslyckat kommando loggas med orsak, så ett garageblad som faller tillbaka
  på stillbilden går att förklara i add-onens logg.

## 0.10.29

- **Levande kamera i garagebladet.** `GET /api/camera/<dörr>/stream` frågar
  Home Assistant efter en HLS-ström (`camera/stream`, som bara finns över
  websocket) och svarar med den sökväg appen ska spela. `GET
  /api/camera/<dörr>/hls/...` proxar sedan Home Assistants HLS oförändrad i
  form — playlist och segment — så att relativa URI:er fortsätter att fungera.
- **Token i URL:en, för spelarens skull.** AVPlayer hämtar både playlist och
  segment själv och skickar inga egna huvuden, så varje URI i playlisten får
  `?token=<enhetstoken>` på vägen genom proxyn. Gäster ser fortfarande bara
  sina egna dörrar.
- Bilden finns kvar som fallback: kan kameran inte strömma får appen en still.

## 0.10.28

- **Port utan givare.** En garageport kan köras innan ändlägesgivarna är
  monterade: ge den bara `moving_sensor` och `pulse_button`. Reläet rapporterar
  då `tracking: false` i `/state`, läget förblir okänt (aldrig "stängd" på en
  gissning) och `pulse` är den åtgärd som går igenom. Då vet appen att den ska
  erbjuda **Aktivera porten** i stället för att låtsas känna portens läge.
- Påminnelsen om öppen port kräver givare och uteblir därför automatiskt tills
  de är på plats.

## 0.10.21

- **Påminnelse när garageporten stått öppen för länge.** Reläet håller reda på
  sedan när en port står öppet och skickar **en** notis per öppning när gränsen
  passerats (`open_alert_minutes`, 10 minuter som standard, `0` stänger av,
  och varje dörr kan sätta sitt eget värde). Frågan är ärlig: *"Öppen i 12 min —
  ska den vara öppen?"* Tysta timmar hoppas med flit över; en port som står
  öppen klockan tre på natten är precis den nyhet man vill ha då.
- **Bilden med i notisen.** Har dörren en `snapshot_entity` (en `camera.*`)
  skickas ingen bild i pushen — den kan APNs inte bära — utan en *relativ*
  adress i nyttolasten. Appens notistjänst hämtar `GET /api/snapshot/<dörr>`
  med sitt eget enhetstoken och bifogar den, så reläet aldrig behöver veta sin
  egen publika adress och bilden är den kameran ser **när notisen kommer**.
- Snapshot-endpointen är autentiserad som resten av API:t: gäster ser bara
  sina egna dörrar, en dörr utan kamera svarar 404 och en tyst kamera 502.

## 0.10.20

- **Garageporten.** En motoriserad port är inte ett lås: den är öppen, stängd
  eller på väg mellan två ändlägen, och den styrs med impulser. En dörr med
  `kind: "garage"` läser läget ur två ändlägesgivare (`closed_sensor`,
  `open_sensor`) plus en rörelseflagga (`moving_sensor`) och styr genom att
  trycka på ESPHome-enhetens knappar (`open_button`, `close_button`,
  `stop_button`, `pulse_button`) — enheten äger spärrarna, så en impuls kan
  aldrig skickas i ett läge där den gör motsatsen.
- **Fyra åtgärder:** `open`, `close`, `stop` och `pulse`, med ärliga avslag i
  stället för tyst framgång: `already open`, `already closed`, `not moving`,
  `not between`. `confirmed` betyder att porten *lämnade* läget den stod i —
  aldrig att den hunnit fram — och är `null` när givarna saknas.
- **Läget är aldrig gissat.** `open` är sant bara när öppengivaren säger det och
  falskt bara när stängdgivaren gör det; allt annat är okänt. En port
  rapporteras aldrig som stängd av misstag.
- **Händelser när porten når ett ändläge** (bara den positiva flanken, annars
  hade varje resa blivit två rader), krediterade personen som tryckte i appen,
  och notisen säger "Öppnades" i stället för "Låstes upp". En port som stängs
  klassas aldrig som automatisk återlåsning, och portar har ingen Live Activity
  — kortet visar ett lås, vilket skulle ljuga.

## 0.10.19

- **Hemmanätet som extra hemma-bekräftelse.** Reläet läser telefonernas
  nätverksavläsningar ur Home Assistant — en routers `device_tracker`
  (`source_type: router`) och companion-appens `SSID`/`BSSID`-sensor — och en
  telefon som huset ser är hemma. Avläsningen räknas i fem minuter
  (`wifi_window`), så en telefon som rapporterar i skurar inte flimrar mellan
  källor.
- **Bara åt ett håll.** På hemmanätet ⇒ hemma; inget hemmanät ⇒ ingen slutsats.
  Reläet sparar aldrig ett "inte på WiFi", så en telefon med radiosläckt WiFi är
  tyst — inte borta. Geofencen avgör allt nätet inte kan.
- **Syns i `/state`** som `source: "wifi"` med `evidence` (`router` eller
  `wifi`), och kontrolleras före geofencen: en GPS som fladdrar i kanten av zonen
  förlorar mot en router som ser telefonen. `wifi_enabled: false` stänger av
  hela modulen.
- **Personer matchas mot sina egna entiteter** (`device_tracker.claes_iphone_unifi`
  → Claes). `wifi_people` pekar en person på en entitet som inte bär deras namn,
  och `home_ssids`/`home_bssids` behövs för att SSID/BSSID-sensorer ska räknas.

## 0.10.16

- **`POST /people` — en person innan första fingret.** En person kan skapas utan
  app och utan kod, så ett finger kan läggas till i en ledig plats. Personen syns
  i Personer direkt, får identitet och ikon och kan senare bjudas in till appen.
- **Borttagning rensar hela platsen.** `DELETE /people/{person}` rensar PIN,
  finger och RFID per namngiven plats — inte bara koden — och fungerar även för
  en person som bara har finger. En borttagen persons finger kan därför inte
  återuppstå som en namnlös åtkomst.

## 0.10.15

- **Återförsök med samma kod även för en befintlig person.**
  `POST /people/{person}/code` tar emot en valfri `code` (4–8 siffror), så en
  dörr som inte svarade kan skrivas om utan att koden på de andra dörrarna
  roteras.

## 0.10.14

- **`POST /people/{person}/code` — en ny kod för en befintlig person.** Gamla
  kodplatser rensas först; kan en dörr inte rensas vägrar bytet, så två koder
  aldrig lever samtidigt. Samma siffror skrivs till alla personens dörrar, och
  en gäst **behåller sitt liv** — dörrar, dagar, tider och slutdatum ändras
  aldrig av en kodrotation.

## 0.10.13

- **Åtkomstpersoner får en identitet första gången Personer läses**, så en
  person som bara finns som finger-/kodplats kan ges en ikon redan innan någon
  inbjudan har skapats. Identiteten skapas en gång; listan skriver aldrig om en
  person som redan finns.

## 0.10.12

- **Personer visar även den som bara har åtkomst i låset.** Ett namn på en
  finger-, PIN- eller RFID-plats är en person, även utan app. Reläet läser
  slot-tabellen och visar dem som *Ingen app* med dörrar och typ av åtkomst —
  de rör inte låset och behöver ingen inbjudan för att finnas.
- **`POST /people/{person}/invite` — ren parningskod till en befintlig person.**
  Inga låskoder skapas eller roteras. En gäst ärver sitt liv (dörrar, dagar,
  tider, slutdatum) och en familjemedlem blir `user` när telefonen parkopplas.
  Personen behåller finger, kod, historik och ikon. Bara en levande
  parningskod per person; en ny ogiltigförklarar den gamla.

## 0.10.11

- **En gäst får en identitet när livet skrivs.** Gästen får därmed ett stabilt
  id och kan ges en ikon redan innan någon telefon har parkopplats — annars
  svarade ikonväljaren "okänd person" för en gäst som bara fanns som inbjudan
  eller kod.

## 0.10.10

- **Gäster är personer i Personer.** En gäst finns från det att livet skrivs —
  även om ingen telefon någonsin parkopplas. Tidigare byggdes Personer bara av
  parkopplade enheter, så en inbjuden gäst utan telefon försvann ur listan och
  gick inte att redigera, trots att koden fanns i låset. Nu visas gästen med
  rollen **Gäst**, sin dörr, dag, tid och sitt slutdatum — och kan redigeras där.
- **En kod under Nycklar blir också en gäst.** `POST /guest-codes` sparar
  gästens liv och platser, så städfirman dyker upp i Personer och schemat kan
  ändras i efterhand.
- **Ta bort en gäst utan telefon:** `DELETE /people/{person}` rensar låskoderna
  först och vägrar om en dörr inte svarar. En gäst med telefon tas bort via sin
  enhet, som förut.

## 0.10.9

- **En misslyckad dörr kan skrivas om med samma kod.** `POST /guest-codes` tar
  emot en valfri `code` (4–8 siffror). Appen behåller koden den visade en gång
  och skickar tillbaka den tillsammans med bara de dörrar som inte svarade —
  annars skulle en ny kod ogiltigförklara siffrorna som redan getts till
  personen.

## 0.10.8

- **En kod till alla dörrar.** En gäst har nu en enda kod, som skrivs identiskt
  till varje vald dörr — även när en redigering tvingar fram en ny kod byts den
  på alla dörrar samtidigt. Städfirman behöver aldrig hålla reda på olika koder
  per dörr.
- **Nytt `POST /guest-codes`** — en kod till flera dörrar utan inbjudan och utan
  app: namn, dörrar, valfria dagar/tider och slutdatum. Svaret är ett resultat
  per dörr, så appen kan visa exakt vilka dörrar som fick koden och vilka som
  inte gjorde det.

## 0.10.7

- **Lås: en långsam låsoperation kraschar inte längre reläet.** Ett anrop till
  `hemnyckel.clear_slot` rensar PIN och fingeravtryck, och Nimly-låset är
  batteridrivet och måste väckas mellan försöken — det kan ta längre tid än
  HTTP-klientens 15 sekunder. Timeouten blev då ett ospårat 500-svar och appen
  visade *"Reläet svarade inte som väntat"*, medan Home Assistant fortsatte och
  ofta hann bli klar. Tjänsteanrop får nu 45 sekunder, och en timeout rapporteras
  som ett avslag (502) i stället för ett kraschat anrop.

## 0.10.6

- **Parningskoden finns nu i Home Assistant** — som sensorn *Parningskod* på
  reläets enhet, med en knapp *Ny parningskod* bredvid. Ingen behöver längre
  öppna en logg för att komma igång med en ny telefon.
  - Koden ligger på en **egen MQTT-topic**, aldrig i `/health` — den dokumentet
    är öppet för alla som kan nå reläet, och en parningskod är en nyckel.
  - Koden gäller i tio minuter; därefter visar sensorn *Utgången* och knappen
    skapar en ny. Knappen är medvetet ingen automatisk förnyelse: en kod som
    alltid är giltig är en dörr som alltid står öppen.
  - Knappen och sensorn kommer via MQTT discovery, så de dyker upp av sig själva
    på reläets enhet i Home Assistant.

## 0.10.5

- **Lås:** reläet hittar en dörrs nycklar och låsdata även när dörren heter något
  annat än låset. Integrationen kortade låsets etikett — sensorerna säger
  "Källardörr" medan låset och appen säger "Källardörren" — och en dörr som var
  konfigurerad med den längre formen tappade därför sina nycklar, inklusive
  fingeravtrycksmappningen. Händelser fortsatte fungera, eftersom de matchas på
  `lock_entity`; bara nycklarna försvann, vilket gjorde felet lätt att missa.
  Matchningen går nu **först** på dörrens eget `lock_entity` — entity-id:t, som
  skapas en gång och aldrig byts — och därefter på namn, etikett och entry-id som
  förut. Ingen ändring behövs i konfigurationen.

## 0.10.4

- **Lås:** reläet hittar en dörrs nycklar och låsdata även när sensorerna är
  namngivna på svenska (`_nycklar` och `_lasdata`, i stället för `_slots` och
  `_lock_facts`). Namnbytet skedde i integrationen, men ett entity-id skapas en
  gång och byts aldrig — så ett äldre lås bär fortfarande de engelska namnen och
  ett nyare de svenska. Båda läses nu.
  Utan det fick ett nyare lås inga nycklar, och inget **live entry-id** — vilket
  också är vad en lås-/upplåsning från appen behöver.

## 0.10.3

- **Sophämtning:** kvällsnotisens klockslag och nedräkningens försprung är nu
  husets egna inställningar i appen (18:00 respektive 2 timmar som standard).
  Ett sparande som inte nämner dem behåller det huset redan valt.

## 0.10.2

- **Sophämtning:** påminnelsen och nedräkningen ankras nu vid husets egen frist i
  stället för elprisets morgontid. Med standardfristen 06:45 hade morgonnotisen
  annars kommit *efter* att tunnorna skulle stått ute, och nedräkningen hade
  aldrig startat eftersom dess fönster var tomt.
- **Sophämtning:** `DELETE /api/live/activity` känner igen `kind: "waste"`, så en
  avslutad aktivitet städas i stället för att lämna en rad kvar.

## 0.10.1

- **Sophämtning:** en Live Activity som startas på hämtningsmorgonen med
  nedräkning mot fristen, och som avslutas när fristen har passerat. Den bär
  fristen som `stale-date`, så kortet grånar i tid även om reläet inte hinner
  stänga det.

## 0.10.0

- **Sophämtning:** hushållets hämtningsdagar som en lista — namn, veckodag och
  paritet (varje / jämna / udda veckor) — plus "senast ute".
  `GET /api/waste` svarar vad som hämtas i dag, i morgon och nästa gång;
  `POST /api/waste/settings` låter en ägare skriva schemat.
- **Sophämtning:** en notis kvällen innan ("ut med tunnorna i kväll") och en på
  hämtningsmorgonen, med fristen. Varje telefon bestämmer själv om den vill bli
  påmind, och dess tysta timmar gäller fortfarande.

## 0.9.3

- Elpriset, låsen och MQTT-bryggan som förut.
