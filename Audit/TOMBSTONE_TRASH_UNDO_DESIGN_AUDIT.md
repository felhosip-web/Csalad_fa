# Tombstone, Lomtár és tartós Undo – előzetes műszaki audit

**Állapot:** audit / implementáció előtti specifikáció  
**Repository:** felhosip-web/Csalad_fa  
**Base branch:** main  
**Base commit:** `a3b13a85f1467037771beaa57d9e822e1480ecfd`  
**Audit tárgya:** személytörlés, kapcsolati mellékhatások, jelenlegi Undo, workspace-helyreállítás, .ftree és B2 backup  
**Implementáció:** ebben a PR-ben nincs

## 1. Vezetői összefoglaló

A jelenlegi törlési és Undo-mechanizmus nem alkalmas a kért, tartós és nem-lineáris visszaállításra.

- A személytörlés fizikailag törli a személyt; a SQLite FK-k kaszkádja eltávolítja a hozzá kapcsolt parent-child és person-source rekordokat, a GEDCOM-trigger pedig törli a személy GEDCOM metaadatait.
- A személytörlés külön átalakítja az érintett uniókat: ha a törölt személy az első partner, a második partnert első partnerként tartja meg; üres, egyszemélyes uniókat töröl. Ezeket a változásokat a jelenlegi törlési válasz nem részletezi.
- Az Undo teljes SQLite-adatbázis snapshotot tart memóriában, legfeljebb 25 elemmel. Újraindításkor elveszik, a 26. művelet a legrégebbi snapshotot csendben eldobja, és csak a legutolsó művelet állítható vissza.
- A snapshot visszatöltése a későbbi, egymástól független adatváltozásokat is visszatekerheti; ezért nem használható a kívánt tetszőleges, régebbi művelet visszavonására.
- A .ftree és a B2 backup jelenleg a family.db-t, meta.json-t és hivatkozott médiát csomagolja. A külön Lomtár- és Undo-fájlok nincsenek benne.
- A service több módosításnál a DB-commit előtt készít snapshotot, más műveleteknél külön transactiont használ; a snapshot közzététele és a DB-módosítás tartós, közös tranzakciója nincs általánosan biztosítva.

**Következtetés:** külön, verziózott `trash.json` és `undo.json` szükséges, de ezeket a family.db-vel és a médiával közös, helyreállítható workspace-műveletként kell kezelni. A két JSON-fájl egyszerű, egymástól független írása nem elegendő.

## 2. A vizsgált jelenlegi architektúra

### 2.1 Workspace és SQLite

- A workspace alapvetően `family.db`, `meta.json` és `media/` állományokból áll.
- A workspace műveletek folyamatok között zároltak; a `.workspace-journal.json` és a tranzakciós könyvtár a workspace-cserék crash recovery-jét kezeli.
- Az SQLite minden kapcsolaton bekapcsolja a foreign key ellenőrzést, WAL módot és `synchronous=NORMAL` beállítást.
- A jelenlegi schema verzió 5. A migrációk append-only módon, verzió szerint futnak.
- A DB schema több helyen `ON DELETE CASCADE` és `ON DELETE SET NULL` szabályokat használ. A személy/union/source GEDCOM-metaadat törlését adatbázis-trigger végzi.

### 2.2 Törlési útvonalak

Az API külön útvonalakon kezeli:
- személy törlése;
- unió törlése;
- szülő–gyermek kapcsolat törlése;
- ismeretlen szülői hely törlése;
- forrás törlése;
- személy és forrás közötti hivatkozás törlése;
- portré eltávolítása.

A portré eltávolítása nem személytörlés, ezért a Lomtár személytörlési szabályaival nem szabad összemosni.

A repository személytörlése a következő mellékhatásokat okozza:
1. az érintett, második partner nélküli uniók törlése;
2. az érintett uniók partner-sorrendjének átalakítása;
3. a személy törlése;
4. FK cascade miatt parent-child, unknown-parent-slot és person-source kapcsolatok törlése;
5. GEDCOM-trigger miatt a személy GEDCOM-metaadatának törlése.

A személy avatarfájlját a service a DB-törlés után külön törli. Ez külön fájlrendszeri mellékhatás, tehát jelenleg nem egyetlen atomikus művelet.

Az unió- és forrástörlés szintén fizikai törlés. A forrás törlése a hozzá kapcsolt személy-forrás rekordokat és GEDCOM metaadatot is érinti. A parent-child kapcsolat törlése és az unknown-parent-slot törlése külön útvonalon fut.

### 2.3 Jelenlegi Undo

- `MAX_UNDO_STEPS = 25`.
- A `FamilyTreeService` példányon belüli `_undo_stack` memóriában tárolja a teljes DB snapshotot, meta.json bájtjait és opcionális média-backupokat.
- A snapshot SQLite backup API-val készül.
- Az Undo a korábbi DB snapshotot és metaadatot staged workspace-be írja, majd a workspace-csere mechanizmussal visszaállítja.
- A stack a backend processz újraindításakor elveszik.
- A stack 25 elem felett a legrégebbi elemet automatikusan eltávolítja.
- A végpont csak az utolsó elemet vonja vissza; nincs műveletazonosító szerinti kiválasztás vagy függőségvizsgálat.
- A sikeres .ftree import és új családfa létrehozása üríti a memóriabeli stack-et.

Ez a modell a korábbi teljes állapot visszatöltése miatt nem biztonságos nem-lineáris Undo-hoz: egy korábbi művelet kiválasztása a később, függetlenül módosított rekordokat is elveszítheti.

## 3. Fő auditmegállapítások

### F01 – Fizikai személytörlés adatvesztést okoz
**Súlyosság: P0 – a Lomtár előtt blokkoló**

A személytörlés után a kapcsolatok, forrás-hozzárendelések, GEDCOM metaadatok és egyes unióállapotok már nem állíthatók vissza a DB-ből. A jelenlegi Undo csak az adott processz memóriájában lévő teljes snapshotra támaszkodik.

**Követelmény:** a személytörlés elsődleges művelete soft-delete/tombstone legyen. A teljes törölt állapot kerüljön a Lomtárba, mielőtt az aktív nézetből eltűnik.

### F02 – A személytörlés kapcsolati mellékhatásai nem reprezentáltak
**Súlyosság: P0**

A személytörlés az uniókat átalakíthatja vagy eltávolíthatja, továbbá FK cascade több kapcsolati táblát módosít. Egy egyszerű, csak személyt tároló Lomtár-rekord nem elegendő.

**Követelmény:** a törlési csomag rögzítse a törölt személy teljes rekordját, az érintett uniók eredeti állapotát, parent-child kapcsolatokat, unknown-parent-slotokat, person-source kapcsolatokat, GEDCOM metaadatokat és avatarhivatkozást. A visszaállítás ezeket validált, függőségérzékeny sorrendben állítsa helyre.

### F03 – Az Undo csak memóriában él, és lineáris
**Súlyosság: P0**

A jelenlegi stack processz-újraindításkor elveszik; csak a legutolsó műveletet támogatja; 25 fölött csendben eldobja a legrégebbi elemet.

**Követelmény:** a tartós Undo napló `undo.json` fájlban legyen, egyedi műveletazonosítókkal, időbélyegekkel, művelettípussal, érintett rekordazonosítókkal, előtte/utána állapottal vagy visszafordító műveleti adatokkal, valamint explicit függőségi hivatkozásokkal.

### F04 – A teljes DB snapshot visszatöltése nem biztonságos szelektív Undo
**Súlyosság: P0**

Egy régi snapshot visszaállítása az azóta történt, más rekordokat érintő módosításokat is felülírhatja.

**Követelmény:** az új Undo rekord- és műveletszintű kompenzáló művelet legyen. A visszavonás új naplóbejegyzést hozzon létre; az eredeti művelet maradjon meg. Ha egy későbbi művelet függ az eredetitől, az Undo vagy:
- biztonságosan visszafordítja a teljes függőségi csoportot, előzetes összegzéssel és megerősítéssel; vagy
- blokkolja a műveletet, és pontosan megmutatja, miért nem állítható vissza.

A rendszer soha ne töröljön csendben későbbi, független adatot.

### F05 – A DB és a külön JSON-fájlok közötti közös commit hiányzik
**Súlyosság: P0**

A workspace lock és a workspace-csere journal jó alap, de a jelenlegi journal a workspace-csere folyamatára készült. A napi CRUD-műveletek nem hajtanak végre általános, DB + több JSON + média atomikus commitot.

**Követelmény:** bevezetés előtt tervezni kell egy workspace-műveleti journal/transaction réteget, amely:
- előkészíti és validálja az új DB- és JSON-állapotot;
- tartósan rögzíti a commit szándékát és az érintett fájlok hashét;
- crash esetén determinisztikusan befejezi vagy visszagörgeti a műveletet;
- csak a teljes állapot konzisztenciájának ellenőrzése után teszi láthatóvá a műveletet.

A `trash.json` és `undo.json` külön fájl marad, de nem külön tranzakció.

### F06 – .ftree és B2 backup jelenleg nem őrzi meg a külön fájlokat
**Súlyosság: P0**

A .ftree export whitelistje jelenleg `meta.json`, `family.db` és `media/`; importja ugyanezeket fogadja el. A B2 backup a .ftree archívumot tölti fel, tehát automatikusan ugyanaz a korlátozás érvényes.

**Követelmény:** új .ftree formátumverzió vagy kompatibilis opcionális archívumbejegyzések:
- `trash.json`
- `undo.json`

Mindkettő SHA-256 ellenőrzéssel és belső verzióvalidációval kerüljön be. Régi .ftree fájl importja esetén hiányzó fájlokhoz valid, üres kezdeti állapotot kell létrehozni; ez nem jelentheti a már létező workspace Lomtár/Undo adatainak véletlen eldobását. Import előtt és után külön szabály kell az aktív workspace előzményeinek megőrzésére vagy tudatos cseréjére.

### F07 – A GEDCOM export/import nem alkalmas a teljes Lomtár/Undo megőrzésére
**Súlyosság: P1**

A GEDCOM formátum nem a Családfa belső Lomtár- és Undo-naplójának hordozója. A GEDCOM export nem helyettesítheti a .ftree teljes mentést. Importkor az új műveletet naplózni kell, de a régi GEDCOM állományból nem lehet a törölt állapotokat visszanyerni.

**Követelmény:** GEDCOM import legyen egyértelműen naplózott workspace-művelet; a Lomtár és Undo megőrzése/ürítése az importstratégia része legyen. GEDCOM export ne tartalmazzon belső Undo/Lomtár-adatot.

### F08 – A műveletek naplózása jelenleg nem egységes tranzakciós mintát követ
**Súlyosság: P1**

A service-ben több CRUD útvonal a snapshotot a repository-módosítás előtt készíti és publikálja; más útvonalak explicit `BEGIN IMMEDIATE` tranzakciót használnak, és a snapshotot csak commit után teszik elérhetővé. A repository metódusok egy része saját maga commitol, ami nehezíti a service-szintű egységes tranzakciós határt.

**Követelmény:** a műveleti napló bejegyzése és az üzleti változás egyetlen, workspace-szinten koordinált commit része legyen. A repository metódusok ne commitoljanak önállóan, ha a service tranzakciót birtokol.

### F09 – A 25 elem UI-limit és az előzmény-megőrzés külön fogalom
**Súlyosság: P1**

A felhasználói követelmény legfeljebb 25 megjelenített tétel, nem a teljes napló körkörös, 25 elemű tárolása.

**Követelmény:**
- a modal legfeljebb 25 aktív, visszavonható műveletet jelenítsen meg;
- a teljes napló ne dobjon el csendben függőségben lévő műveletet;
- a régebbi vagy már nem visszavonható műveletek archiválhatók, de a napló megőrzési szabálya legyen explicit;
- a függőség miatt nem visszavonható tétel magyarázattal jelenjen meg, ne tűnjön el.

### F10 – A végleges törlés és a Lomtár ürítése külön adatmegsemmisítési művelet
**Súlyosság: P1**

A Lomtár megőrzési ideje alapértelmezés szerint korlátlan; automatikus lejárat nem javasolt. A végleges törlésnek explicit, megerősített műveletnek kell lennie, és a hozzá kapcsolódó Undo-bejegyzést is kezelnie kell, nehogy a végleg törölt rekord egy régi Undo-ból visszakerüljön.

**Követelmény:** a végleges törlés naplózott, nem visszavonható adatmegsemmisítési esemény legyen. Az érintett Undo-rekordokat lezárja/érvényteleníti, de az esemény auditnyoma megmaradjon. A későbbi szinkronizációhoz a tombstone eltávolítása csak külön, minden ismert példányra vonatkozó biztonságos szabály szerint történhet.

## 4. Elfogadott termékviselkedés

1. **Lomtár:** törölt személyek és a törléskor érintett kapcsolataik visszaállítható csomagban kerülnek ide.
2. **Undo:** külön modal, legfeljebb 25 tétellel; bármelyik megjelenített művelet kiválasztható.
3. **Nem-lineáris Undo:** nem állít vissza teljes régi DB snapshotot; kompenzáló műveletet hajt végre, és ellenőrzi a későbbi függőségeket.
4. **Tartósság:** `trash.json` és `undo.json` külön fájl, processz-újraindításon át megmarad.
5. **Lomtár megőrzés:** nincs automatikus lejárat; végleges törlés csak explicit művelettel.
6. **25-ös limit:** a felületen látható aktív lista korlátja 25; nem ring buffer.
7. **Mentés:** mindkét fájl része a .ftree teljes mentésnek és így a B2 backupnak is.
8. **Helyreállítás:** fájlsérülés vagy részleges írás nem eredményezhet csendes adatvesztést.
9. **Szinkron-előkészítés:** stabil UUID-k, monoton műveleti revíziók, időbélyegek, eszköz-/példányazonosítók és tombstone állapotok szükségesek; a jelenlegi B2 backup nem kétirányú szinkron.

## 5. Javasolt fájlformátumok

### trash.json – vázlat

```json
{
  "format": "csaladfa-trash",
  "format_version": 1,
  "workspace_id": "stable-workspace-uuid",
  "revision": 0,
  "items": []
}
```

Minden elem javasolt mezői:
- `trash_item_id`: stabil UUID;
- `entity_type`, `entity_id`;
- `deleted_at`, `deleted_by_operation_id`;
- `payload`: a törölt entitás teljes, validált állapota;
- `dependencies`: kapcsolódó rekordok és eredeti állapotuk;
- `media`: megőrzött fájlútvonalak, méret és SHA-256;
- `state`: `trashed`, `restored` vagy `purged`;
- `restored_at`, `purged_at` opcionális.

### undo.json – vázlat

```json
{
  "format": "csaladfa-undo",
  "format_version": 1,
  "workspace_id": "stable-workspace-uuid",
  "revision": 0,
  "operations": []
}
```

Minden művelet javasolt mezői:
- `operation_id`: stabil UUID;
- `sequence`: monoton, workspace-szintű sorszám;
- `created_at`, `operation_type`, `label`;
- `affected_entities`: típus + stabil rekordazonosító;
- `before` / `after` vagy biztonságos kompenzáló payload;
- `depends_on` és `superseded_by`;
- `undo_state`: `available`, `blocked`, `undone`, `expired`, `purged`;
- `undo_block_reason` és függőségi összegzés.

A két fájlban nem kell teljes, ismétlődő DB-tárolatot fenntartani minden művelethez. A cél a minimális, ellenőrizhető, kompenzálható műveleti payload, amelyhez a médiafájlok tartós referenciái társulnak.

## 6. Visszaállítási és függőségi szabályok

- Törölt személy visszaállításakor először ellenőrizni kell az eredeti ID-k ütközését, az érintett személyek/uniók meglétét, az FK-kat, a szülő–gyermek ciklusmentességet és az uniótagságot.
- Ha egy kapcsolódó személy azóta végleg törlésre került, a visszaállítás nem hozhat létre árva kapcsolatot. A felület mutassa meg a hiányzó függőséget, és csak egyértelmű, jóváhagyott részleges visszaállítás engedhető.
- Ha egy kapcsolat időközben más állapotba került, az eredeti állapotot nem szabad vakon felülírni.
- A visszaállítás ne használja újra más rekord ID-ját; az eredeti ID megőrzése az elsődleges, ütközés esetén explicit konfliktus szükséges.
- A végleges törlés érvénytelenítse az összes olyan visszaállítási lehetőséget, amely a megsemmisített payloadot vissza tudná hozni.

## 7. Implementációs sorrend

1. **Workspace fájlkezelési alap:** verziózott JSON codec, validáció, hash, atomic write, backup/restore és crash recovery a workspace journal kiterjesztésével.
2. **Lomtár adatmodell:** személytörlés soft-delete, teljes függőségi csomag mentése, avatar megőrzése; restore/purge API és tesztek.
3. **Tartós Undo napló:** egységes service transaction boundary; minden módosító művelethez operation ID, érintett rekordok és kompenzáló payload.
4. **Nem-lineáris Undo backend:** függőségvizsgálat, blokkolt állapot, kompenzáló művelet, idempotencia.
5. **Frontend modal:** maximum 25 elem, kiválasztás, következmény-összegzés, visszaállítás megerősítése.
6. **.ftree + B2:** fájlok becsomagolása, checksum, régi csomagok kompatibilitása, import/export tesztek.
7. **Szinkron-előkészítés:** tombstone retention és konfliktuskezelés; tényleges kétirányú szinkron külön projektfázis.

## 8. Kötelező tesztmátrix

- Törlés után személy, uniók, parent-child, unknown-parent-slot, person-source, GEDCOM metadata és avatar visszaállítható.
- Személytörlés crash-pontjai: Lomtár írása előtt/közben/után, DB commit előtt/után, média mozgatása előtt/után.
- Fájlhiány, hibás JSON, rossz verzió, hibás hash és félbemaradt journal.
- Backend restart után Lomtár és Undo elérhető.
- 25-nél több művelet: UI legfeljebb 25 elemet mutat, függőségben lévő előzmény nem veszik el.
- Nem-lineáris Undo megőrzi a későbbi független módosításokat.
- Függő művelet esetén blokkolás vagy teljes függőségi visszavonás, pontos figyelmeztetéssel.
- Ismételt Undo/restore/purge idempotens; nem hoz létre duplikált rekordokat.
- Régi és új .ftree export/import; checksum és migráció.
- B2 upload/download round-trip megőrzi a két JSON-fájlt.
- GEDCOM import után a Lomtár/Undo szabályai determinisztikusak.
- Windows és Linux tesztek; fájlzárolás, fsync és replace viselkedés.

## 9. Kockázatok és nyitott implementációs döntések

- **Többfájlos atomikusság:** a fájlrendszer nem biztosít általános tranzakciót három külön fájlra. Journal-alapú, crash-recoverable commit szükséges.
- **Undo payload mérete:** nagy médiafájlokat nem célszerű base64-ként JSON-ba írni; a JSON stabil fájlreferenciákat és hash-eket tartalmazzon, a média a workspace médiatárában maradjon.
- **Megőrzési politika:** Lomtár automatikus ürítés nincs. Az Undo archívum megőrzési időtartamát külön kell majd meghatározni; a 25-ös megjelenítési limit nem jelent automatikus adattörlést.
- **Workspace csere:** új családfa és .ftree import esetén a Lomtár/Undo állapotának cseréje vagy megőrzése explicit policy legyen, ne mellékhatás.
- **Több példány / szinkron:** jelenleg nincs kétirányú B2 sync; az offline példányokból érkező régi rekordok tombstone-felülírását a jövőbeli sync rétegnek kell megakadályoznia.

## 10. Auditkorlátozások

Ez forráskód- és architektúra-audit a main ágon. Nem történt kódmódosítás, futtatott teszt vagy reprodukciós próba ebben az audit-PR-ben. A tesztfájlok célzott keresése megerősítette a jelenlegi 25-ös Undo stack limit és az Undo API meglétét; a teljes tesztcsomag futtatása az implementációs PR-ek feladata.

**Auditállapot:** a jelenlegi implementáció a kívánt funkciókhoz nem merge-kész; a fenti architekturális alapelvek elfogadása után külön implementációs PR-ek szükségesek.
