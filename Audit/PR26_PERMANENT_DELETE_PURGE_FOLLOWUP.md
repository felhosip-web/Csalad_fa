# PR26 follow-up audit – végleges törlés és Lomtár ürítése

**Állapot:** implementáció előtti backend-audit  
**Repository:** felhosip-web/Csalad_fa  
**Audit ág:** `audit/tombstone-trash-undo` (PR #26)  
**Vizsgált alap:** `main`, a PR #30 merge commitja: `16aaf8c942b1d1b0d2005ca9134a84a8b1fbced2`  
**Korábbi specifikáció:** `Audit/TOMBSTONE_TRASH_UNDO_DESIGN_AUDIT.md`  
**Hatókör:** egyetlen Lomtár-bejegyzés végleges törlése, teljes Lomtár ürítése, karantén elkülönítése, médiafelszabadítás, Undo-visszaállítási kockázat, crash recovery, API-szerződés  
**Módosítás:** kizárólag dokumentációs módosítás; alkalmazáskódot nem módosít, tesztet nem futtat.

---

## 1. Vezetői összefoglaló

A PR #30 után a Lomtár frontendje és a személytombstone visszaállítási API már elérhető. A végleges törléshez azonban még nincs backend művelet vagy API-végpont. A jelenlegi állapotban nem biztonságos pusztán frontendgombokat hozzáadni.

A legfontosabb blokkoló kockázat nem maga a SQLite-törlés: a személy a Lomtárba helyezéskor már kikerül az aktív adatbázisból. A valódi veszély az, hogy a jelenlegi Undo teljes, korábbi workspace-snapshotot képes visszatölteni. Egy törlés előtt készült snapshot a személyt és a régi `trash.json`-t is visszahozhatja, így egy végleges törlés után is újra megjelenhetne a személy.

**Következtetés:** a végleges törlés implementációja előtt kötelező egy tartós Undo-invalidation/generációs korlát. Enélkül a purge nem tekinthető véglegesnek.

A következő megállapítások a jelenlegi forráskód statikus vizsgálatából származnak. Nem történt futtatott teszt, crash-injection vagy B2 end-to-end próba ebben az auditban.

## 2. Mi készült el a korábbi audit óta?

| Terület | Jelenlegi állapot |
|---|---|
| Külön `trash.json` és `undo.json` | Létrehozás, verziózott envelope, workspace UUID, revízió |
| Tombstone személytörlés | Implementálva |
| Kapcsolati payload | Személy, uniók, parent-child kapcsolatok, unknown-parent-slotok, személy-forrás kapcsolatok és GEDCOM metaadat |
| Restore | Konfliktusvizsgálat, tranzakció, helyreállítható `restoring` állapot |
| Karantén | Egy hibás tombstone külön karanténba kerül; a többi bejegyzés tovább használható |
| Lomtár frontend | PR #30-ban merge-elve |
| .ftree | A két sidecar export/import és checksum-ellenőrzés része |
| B2 | A backup a .ftree export útvonalát használja, ezért a sidecarok a csomagba kerülnek |
| Végleges törlés | Nincs implementálva |
| Lomtár ürítése | Nincs implementálva |
| Tartós Undo | Nincs implementálva; a tényleges stack továbbra is memóriabeli |

A korábbi PR26 audit azon megállapítása, hogy a .ftree és B2 nem őrzi meg a sidecarokat, a jelenlegi kódra már nem érvényes. A `backend/package.py` exportálja a `trash.json` és `undo.json` fájlokat, ellenőrzi a sidecar checksumokat, és a tombstone által hivatkozott portrékat is becsomagolja. A B2 backup a `export_package()` útvonalat hívja. Ez forráskód-szintű ellenőrzés, nem teljes B2 round-trip teszt.

## 3. Megállapítások

### PD-01 – A végleges törlés hiányzik a backendből

**Súlyosság: P0 – implementációs blokkoló**

A `FamilyTreeService` tartalmazza a `delete_person()`, `list_trash()`, `list_quarantined_trash()` és `restore_person_from_trash()` műveleteket, de nincs purge metódus. Sem a stdlib HTTP szerver, sem a FastAPI alkalmazás nem definiál végleges törlési vagy Lomtárürítési végpontot.

A `workspace_state.py` már ismeri a `permanently_deleted` állapotot, és a validáció ennél az állapotnál nem követeli meg a személy teljes payloadját. Ez alkalmas alap egy minimális, későbbi szinkronizációt védő tombstone-markerhez, de a tényleges törlési folyamat még nincs megírva.

**Követelmény:** a purge kizárólag `deleted` állapotú normál Lomtár-bejegyzéseket célozhat. A `restored`, `pending`, `restoring`, `permanently_deleted` és különösen a `quarantined` állapotú elemek nem kezelhetők normál Lomtár-ürítésként.

### PD-02 – A jelenlegi Undo visszahozhat végleg törölt adatot

**Súlyosság: P0 – végleges törlés előtt kötelező javítani**

A `FamilyTreeService._make_undo_snapshot()` a teljes SQLite-adatbázist, a `meta.json`-t, a `trash.json`-t, az `undo.json`-t és szükség esetén a médiafájlokat menti. Az `undo_last_action()` ezt a teljes snapshotot egy workspace-cserével visszaállítja.

Konkrét veszélyes sorrend:

1. A személy aktív.
2. A személy Lomtárba kerül; az Undo-stack eltárolja a törlés előtti teljes DB- és sidecar-állapotot.
3. A Lomtár-bejegyzés végleges törlése megtörténik.
4. A felhasználó egy régi, még memóriában levő Undo snapshotot visszavon.
5. A teljes korábbi adatbázis és a régi Lomtár-fájl visszaállhat; a személy ismét aktívvá vagy visszaállíthatóvá válhat.

A purge utáni egyszerű `_undo_stack.clear()` csak az aktuális `FamilyTreeService` példányt védené. Másik folyamatban vagy másik service-példányban korábban létrejött stack ettől nem ürül ki.

**Követelmény:** tartós, workspace-szintű Undo-generáció/invalidation marker szükséges. Minden Undo snapshot rögzítse a létrehozásakor érvényes generációt. Az Undo csak akkor hajtható végre, ha a snapshot generációja egyezik az aktuális, tartósan olvasott generációval. Purge esetén a generációt tartósan növelni kell; minden korábbi snapshot automatikusan érvénytelenné válik, minden service-példányban. A régi stack törlése kiegészítő takarítás lehet, nem az egyetlen védelem.

A generációs marker elhelyezhető az `undo.json` envelope-ban, de ehhez a jelenlegi formátumverzió és validáció tudatos bővítése/migrációja szükséges.

### PD-03 – Az `undo.json` jelenleg nem tartós Undo-napló

**Súlyosság: P1**

Az `undo.json` létrejön, validálódik, és a .ftree csomag része, de a tényleges Undo működés továbbra is a `FamilyTreeService._undo_stack` memóriabeli listájára épül. A service a fájlt snapshotként olvassa és visszaállítja, de a jelenlegi módosítások nem írnak valódi Undo-műveleteket az `operations` listába. Újraindítás után a visszavonási stack elveszik.

Az Undo oldalfájl jelenlegi validációja lényegében az egyedi `operation_id` mezőt ellenőrzi; nincs még végrehajtható művelettípus-, állapot-, függőség- vagy payload-séma.

**Követelmény:** a mostani purge ne állítsa azt, hogy a tartós Undo már működik. A purge-invalidationt külön, szűk körű tartós mechanizmusként kell bevezetni, majd a teljes nem-lineáris Undo külön implementációs fázis legyen.

### PD-04 – Az Undo-stack példányonkénti és teljes workspace-snapshotokat használ

**Súlyosság: P1 – adatvesztési kockázat**

A `_undo_stack` a service példányváltozója. A workspace lock a műveleteket sorosítja, de a memóriabeli stackeket nem osztja meg a külön folyamatok vagy service-példányok között. Az Undo nem ellenőrzi, hogy a snapshot készítése óta egy másik példány módosította-e a workspace-et.

Ez nem csak purge-probléma: egy régi snapshot egy másik példány által végrehajtott, későbbi módosításokat is visszatekerhet.

**Követelmény:** a tartós generációellenőrzés legalább a purge utáni visszaállítást akadályozza meg. A teljes Undo újratervezésénél műveletszintű kompenzáció és workspace-revízióhoz kötött konfliktusellenőrzés szükséges; teljes DB snapshot vak visszatöltése nem megfelelő nem-lineáris Undo-hoz.

### PD-05 – A Lomtár API nem adja vissza a sidecar revíziót

**Súlyosság: P1 – biztonságos tömeges művelethez szükséges**

A `GET /api/trash` jelenleg csak `{items: ...}` választ ad. A `trash.json` viszont már tartalmaz monoton `revision` értéket, és a `write_state_file()` támogat expected-revision összehasonlítást.

A frontend ezért jelenleg nem tudja megadni, hogy az ürítési megerősítéskor látott lista melyik revízióhoz tartozott. Egy elavult lista alapján indított tömeges művelet nem köthető egyértelműen a felhasználó által áttekintett állapothoz.

**Követelmény:** a GET válasz tartalmazza a `revision` értéket is. A purge API kötelezően kérje az `expected_revision` mezőt, és eltérés esetén `409 Conflict` választ adjon módosítás nélkül.

### PD-06 – A portrék törlése referenciaellenőrzés nélkül adatvesztést okozhat

**Súlyosság: P1**

A `_avatar_is_referenced()` jelenleg figyelembe veszi:
- az aktív személyek portréit;
- a `pending`, `deleted`, `restoring` és `quarantined` tombstone payloadok portréit;
- a karanténba helyezett bejegyzés eredeti payloadját.

Ez helyes védelmi alap. A .ftree export a tombstone portrékat is kötelező mentési tartalomként kezeli.

Purge során a portré csak akkor törölhető, ha azt egyetlen aktív személy, megmaradó Lomtár-bejegyzés vagy karanténbejegyzés sem használja. Több egyszerre ürített elem ugyanazt a médiaútvonalat is megoszthatja, ezért a törlési csoportot együtt kell értékelni. A karantén payloadját normál ürítés nem módosíthatja.

**Követelmény:** a médiafelszabadítás kapjon explicit kizárt purge-ID halmazt, és az összes többi aktív/karantén hivatkozást ellenőrizze. Ne a fájlnév vagy a törölt személyazonosító alapján töröljön. A törlés kizárólag workspace-en belüli, validált médiaútvonalra korlátozódhat.

### PD-07 – A karantén megőrzése kötelező

**Súlyosság: P1 – adatmegőrzési invariáns**

A karanténba helyezett bejegyzés tartalmazhatja az eredeti, hibás payloadot a `quarantine_original_entry` mezőben. A `list_quarantined_trash()` csak diagnosztikai adatot ad vissza, és a frontend is csak olvashatóként jeleníti meg.

**Követelmény:** a „Lomtár ürítése” kizárólag a normál, `deleted` állapotú bejegyzéseket érintheti. A karantén sem egyedi purge, sem bulk purge útján nem törölhető. Később külön, auditált karantén-helyreállítási/adatmegsemmisítési folyamat tervezhető, de az nem része ennek a funkciónak.

### PD-08 – A purge crash recovery-je még nincs meghatározva

**Súlyosság: P0 – implementációs blokkoló**

A meglévő törlés és visszaállítás már használ `pending` és `restoring` állapotokat. A `_recover_pending_tombstones()` ezeket a SQLite állapotával összevetve helyreállítja. A workspace journal a teljes workspace-cserét védi, nem a normál CRUD- és purge-műveletek több lépését.

A purge visszafordíthatatlan fájltörlést végezhet. Nem szabad olyan sorrendet alkalmazni, amelyben a payload már eltűnt, de egy régi Undo még érvényesnek látszik.

**Követelmény:** bevezetendő egy validált `purging` állapot és determinisztikus, előrefelé befejező recovery:

1. Workspace lock alatt ellenőrizni kell a várt trash-revíziót és az összes célbejegyzés `deleted` állapotát.
2. A célbejegyzések egyetlen sidecar-frissítéssel `purging` állapotba kerülnek, stabil purge operation ID-val.
3. A tartós Undo-generációt növelni kell, mielőtt bármilyen payload vagy médiafájl törlődik.
4. A recovery a `purging` elemeket idempotensen befejezi: referenciaellenőrzés, nem hivatkozott média törlése, érzékeny payload eltávolítása.
5. A végén csak minimális `permanently_deleted` marker maradjon, vagy – ha a későbbi sync-stratégia ezt kifejezetten megengedi – a marker is külön, biztonságos szabály szerint archiválható.
6. Crash esetén a következő service-művelet előtt a recovery fejezze be a purge-ot. A bizonytalan állapot nem jelenhet meg normál Lomtár-bejegyzésként, és nem engedhet Undo-t.

A `workspace_state.py` státuszvalidációját és a `_recover_pending_tombstones()` feldolgozását együtt kell bővíteni; önmagában a státusz felvétele nem elég.

## 4. Javasolt API-szerződés

A jelenlegi API mindkét backendben párhuzamosan van megvalósítva: `backend/server.py` és `backend/fastapi_app.py`. Mindkét útvonalat azonos szerződéssel kell bővíteni.

### 4.1 Lista

`GET /api/trash`

Válasz:

```json
{
  "revision": 12,
  "items": []
}
```

A `revision` a `trash.json` aktuális revíziója. A karantén továbbra is külön végponton marad.

### 4.2 Egyetlen bejegyzés végleges törlése

`POST /api/trash/{trash_item_id}/purge`

Kérés:

```json
{
  "expected_revision": 12,
  "confirmation": "PERMANENTLY_DELETE"
}
```

A backend csak a megadott ID-jú, `deleted` státuszú elemet fogadhatja el. Más státuszra, hiányzó elemre vagy revízióeltérésre nem hajthat végre részleges törlést.

### 4.3 Teljes normál Lomtár ürítése

`POST /api/trash/purge`

Kérés:

```json
{
  "expected_revision": 12,
  "confirmation": "EMPTY_TRASH"
}
```

A backend a művelet kezdetekor aktuálisan `deleted` állapotú normál bejegyzéseket jelöli ki. A karantén és minden más státusz kizárt. Üres Lomtár esetén idempotens, változtatás nélküli választ adjon.

### 4.4 Válasz és hibák

Siker esetén a válasz tartalmazza legalább:
- purge operation ID;
- ténylegesen véglegesített elemek száma/azonosítói;
- törölt médiafájlok száma;
- új trash-revízió;
- új Undo-generáció.

Revízióeltérés: `409 TRASH_REVISION_CONFLICT`.  
Nem törölhető státusz: `409 TRASH_ITEM_NOT_PURGEABLE`.  
Karantén elem: `409 TRASH_ITEM_QUARANTINED`.  
Recovery folyamatban vagy sérült állapot: fail-closed hiba; semmilyen részleges, csendes siker nem jelezhető.

A megerősítő szöveg csak véletlen UI-művelet elleni védőkorlát; az integritást a backend státusz-, revízió- és recovery-ellenőrzése biztosítja.

## 5. Adatmegőrzési és törlési szabályok

1. A purge nem módosíthatja a többi aktív személyt, uniót, parent-child kapcsolatot vagy forrásrekordot.
2. A tombstone payloadból el kell távolítani a személy teljes adatait, kapcsolatait, GEDCOM metaadatait és forrás-hozzárendeléseit.
3. A forrásrekordok önmagukban nem törölhetők: egy személy törlése nem jogosít fel a közös forrás törlésére.
4. A médiafájl csak akkor törölhető, ha nincs aktív vagy megőrzött tombstone/karantén hivatkozása.
5. A normál Lomtárürítés soha nem érinti a karantént.
6. A jövőbeli kétirányú szinkron miatt a minimális `permanently_deleted` tombstone-marker megőrzése az ajánlott alapértelmezés. A marker ne tartalmazzon személynevet, dátumokat, jegyzeteket, kapcsolatokat, portré-útvonalat vagy visszaállítható payloadot. A marker megőrzési/eltávolítási szabálya a sync fázisban külön döntést igényel.
7. Nincs automatikus Lomtár-lejárat vagy automatikus ürítés.

## 6. Kötelező tesztmátrix az implementációs PR-hez

### Egyedi purge
- normál `deleted` bejegyzés véglegesíthető;
- `restored`, `pending`, `restoring`, `permanently_deleted` nem törölhető újra;
- `quarantined` elem elutasított;
- ismételt kérés idempotens, nem állítja vissza a payloadot;
- a payload személyes mezői eltűnnek, a minimális marker valid marad.

### Teljes Lomtár ürítése
- több normál bejegyzést egy művelet kezel;
- üres Lomtár idempotens;
- karanténbejegyzések változatlanok maradnak;
- vegyes állapotú sidecar esetén csak a normál `deleted` elemek érintettek;
- elavult expected revision esetén nincs módosítás.

### Undo-invalidation
- purge után a korábbi törlés előtti snapshot nem hozhatja vissza a személyt;
- egy másik service-példányban vagy folyamatban levő régi stack sem hajtható végre;
- új, purge után keletkezett, független Undo működhet;
- crash a purge marker és Undo-generáció írása közötti minden ponton;
- crash média törlése és végleges marker írása között;
- újraindítás után recovery befejezi a műveletet, és nincs visszaállítható payload.

### Média és mentés
- megosztott portré nem törlődik, ha másik aktív személy hivatkozza;
- másik tombstone vagy karantén által hivatkozott portré megmarad;
- kizárólag a purge által felszabadított portré törlődik;
- purge után .ftree export/import nem tartalmaz visszaállítható payloadot vagy feleslegesen megtartott portrét;
- B2 upload/download round-trip külön ellenőrzendő.

### Platformok és API
- stdlib HTTP és FastAPI azonos eredményt ad;
- Linux és Windows;
- párhuzamos restore/purge és két egyidejű bulk purge;
- workspace lock és revízióütközés;
- hibás JSON, hiányzó média, szimbolikus link és sérült sidecar esetén fail-closed viselkedés.

## 7. Implementációs sorrend

1. **Undo purge-barrier:** tartós Undo-generáció, snapshot-generáció rögzítése és ellenőrzése; régi stackek fail-closed invalidálása.
2. **Purge állapotgép:** `purging` validáció, recovery, idempotens payload-scrub és minimális végleges marker.
3. **Médiafelszabadítás:** csoportos referenciaellenőrzés, karantén megőrzése.
4. **API:** trash revision visszaadása, egyedi purge és bulk purge mindkét backendben.
5. **Tesztelés:** teljes fenti tesztmátrix, külön crash-injection és több service-példányos Undo-teszt.
6. **Frontend:** egyedi végleges törlés és Lomtár ürítése csak a stabil API után; kétlépcsős megerősítés, frissítés revízióütközéskor, karantén változatlanul csak olvasható.

## 8. Auditkorlátozások és döntési pont

Ez a dokumentum forráskód-audit a PR #30 merge utáni `main` állapotról. Nem történt kódmódosítás, futtatott teszt, CI-futtatás, CodeRabbit review vagy B2 end-to-end próba.

**Auditállapot:** a végleges törlés és a Lomtár ürítése jelenleg nem implementálható biztonságosan pusztán frontendoldalon. Az első implementációs egység a tartós Undo-generációs purge-barrier és a crash-recoverable `purging` állapotgép legyen. Ezután következhet a két purge API, majd a frontend.
