# REST API Szerződés

Alapértelmezett helyi cím: `http://127.0.0.1:8001` (vagy a Vite/Express proxy-n keresztül `/api/*`). A fejlesztői proxy és a desktop indító alapértelmezetten kizárólag `127.0.0.1` címen figyel; távoli interfész csak a Python/desktop indító explicit `--host` argumentumával kérhető.

## Rendszer és Csomagkezelés

- `GET /api/health` — Szerver állapot, SQLite motor és `pillow_available` jelző.
- `GET /api/version` — `backend_version`, `schema_version` és `api_contract_version`. A frontend az első adatlekérés előtt ellenőrzi az API-szerződés verzióját. Ezen felül a kliens minden módosító HTTP-kérés előtt frissen ellenőrzi a verziót. Az ismeretlen szülői helyek módosítása kötelező `expected_workspace_revision` értékkel, a workspace lock alatt végzett compare-and-swap ellenőrzéssel védett; elavult nézet esetén HTTP 409 érkezik, írás nélkül. eltérés, hiányzó vagy elérhetetlen verzió-végpont esetén a kérés elküldése előtt leállítja a módosítást.
- A backend és a frontend külön SemVer-verziót kap (`backend/version.py`, illetve `package.json`); a jelenlegi kiadás mindkettőnél `0.3.0`. A futásidejű kompatibilitást az `api_contract_version=3` határozza meg. A v1-es frontend és backend nem használhatja ezt a munkakönyvtárat, mert nem ismeri az ismeretlen szülői helyek adatmodelljét és kezelőfelületét. API- vagy adatmodell-kompatibilitást érintő változáskor a szerződésverziót növelni kell.
- Egy munkakönyvtárat egyszerre csak egy backend-folyamat használhat. Backend-frissítéskor a régi folyamatot le kell állítani, majd az új backendet tisztán újraindítani; a frontend verzióellenőrzése nem képes egy már futó, régi backend-folyamatot leállítani vagy annak korábbi B2/undo műveleteit visszavonni. Ha a régi backend a migráció után mégis futott, az átfedési időszakban készült B2-mentéseket nem szabad ellenőrzés nélkül visszaállítani: előbb igazolni kell, hogy a mentés a teljes, aktuális workspace-revíziót tartalmazza.
- `GET /api/tree?search=...` — Teljes családfa pillanatkép (`meta`, `persons`, `unions`, `parent_child`, `unknown_parent_slots`). Az utóbbiak név nélküli, explicit ismeretlen szülői helyek, nem személyrekordok.
- `PATCH /api/tree/meta` — `{ "tree_name": "..." }` — Családfa nevének módosítása.
- `GET /api/package/export` — Aktív munkakönyvtár letöltése egyetlen `.ftree` ZIP fájlként.
- `POST /api/package/import` — `.ftree` fájl feltöltése (`multipart/form-data` vagy bináris törzs), validálása és betöltése.
- `POST /api/package/new` — `{ "tree_name": "..." }` — Üres családfa létrehozása.
- `POST /api/package/seed-sample` — Több házasságot és féltestvért bemutató minta családfa betöltése.
- `POST /api/gedcom/import` — GEDCOM 5.5/5.5.1, LINEAGE-LINKED, UTF-8 fájl feltöltése. A kötelező `HEAD`/`SOUR`/`GEDC`/`CHAR` és `TRLR` szerkezet, az egyedi INDI/FAM/SOUR/SUBM XREF-ek és a feloldható személy-, család-, forrás- és opcionális beküldőhivatkozások szükségesek. A beküldőadatok nem részei a családfa-adatmodellnek. Az import ellenőrzi a kölcsönös családi tagságot, a dátumokat és a támogatott kapcsolati értékeket; hibás sorokat és a nem támogatott felső vagy beágyazott rekordokat (például médiaobjektumokat, hivatkozott NOTE rekordokat, valamint a személyhez közvetlenül nem kapcsolt SOUR citationöket) elutasítja. Az inline NOTE mező `@` karakterei szövegként kezelendők, nem pusztán a pointeralak alapján.

A GEDCOM, `.ftree`, üresfa- és mintaadat-csere teljes DB/metaadat/média-generációt készít elő és ellenőriz, mielőtt aktiválja. A hiányzó szülő explicit állapotát a GEDCOM export/import a családi rekordban külön `_UNKPS Y` kiterjesztéssel őrzi meg; ezen belül a beágyazott `CHIL` a gyermek XREF-jét, a `_UNKR` pedig a slot rokonsági típusát hordozza. A régi `_UNKP` mezőket a rendszer átlátszatlan metaadatként őrzi meg, így a korábbi fájlokban szereplő azonos nevű, nem a családfa-slot funkcióhoz tartozó mezők nem hoznak létre hamis ismeretlen szülői helyeket. Ez a jelölés nem szabványos `CHIL` kapcsolat, ezért nem állítja, hogy a családi rekord valamennyi partnere ismert szülő. A szabványos `CHIL`/`FAMC` csak a ténylegesen ismert szülő-gyermek kapcsolatokat viszi, a `_PEDI` pedig ezek típusát jelöli. Az exportált, önálló szülőkapcsolatokat a `_FTREE_LINK_ONLY 2` jelöli; importkor ezek nem hoznak létre mesterséges uniórekordot. A korábbi `_FTREE_LINK_ONLY Y` érték átlátszatlan családi metaadat marad, és a régi importjelentés szerint továbbra is uniót képezhet. Ha az önálló kapcsolat eredetileg mégis egy létező unióhoz tartozott, a gyermek alatti `_FTREE_UNION` pointer megőrzi ezt a hivatkozást, és az import ellenőrzi a szülő tagságát a célunióban. Két szülő csak akkor kerül közös GEDCOM családi rekordba, ha mindkét kapcsolat ugyanahhoz az unióhoz és azonos rokonsági típushoz van rendelve. Így egy gyermek egyetlen ismert szülője és egy unióhoz kötött ismeretlen szülői helye külön, adatvesztés és hamis rokonsági kapcsolat nélkül állítható vissza. Több különböző típusú ismeretlen szülői hely is visszaállítható ugyanahhoz a gyermekhez és unionhoz. A régi, családi szintű `_UNKP Y` mező partneres családi rekordban, beágyazott gyermekhivatkozás nélkül átlátszatlan metaadatként megmarad, és nem hoz létre automatikusan ismeretlen szülői helyet; parentless családi rekordban a gyermekhivatkozás nélküli jelölést az import elutasítja, mert a gyermekhez rendelés nem egyértelmű. A nem `Y` értékű korábbi `_UNKP` mezők partneres családi rekordokban szintén megmaradnak metaadatként. A parentless rekordok nem támogatott metaadatait az import elutasítja, nem dobja el. A csere root journalja mellett a tranzakció saját tartós journal-másolata is megmarad addig, amíg a root journal eltávolítása és annak könyvtárszinkronizálása tartósan nem rögzült. Induláskor a recovery a teljes régi generációt állítja vissza vagy a már ellenőrzött új generációt tartja meg; a helyreállítási hiba nem engedi a workspace használatát.

## Személyek (`persons`)

- `GET /api/persons?search=...` — Személyek listázása / keresése névre és születési névre.
- `POST /api/persons` — Új személy létrehozása (`full_name` kötelező; részleges dátumok pl. `"1954"`, `"1954-06"`, `"kb. 1920"` elfogadottak).
- `GET /api/persons/{id}` — Személy részletes csomagja: `person`, `parents`, `unions` (partnerrel és közös gyerekekkel), `children`, `siblings` (`full` / `half`).
- `PATCH /api/persons/{id}` — Részleges adatmódosítás.
- `DELETE /api/persons/{id}` — Személy és kapcsolódó relációk Lomtárba helyezése tartós tombstone-bejegyzéssel; a személy és kapcsolatai később visszaállíthatók.
- `GET /api/trash` — A visszaállítható Lomtár-bejegyzések listája.
- `POST /api/trash/{trash_item_id}/restore` — A kiválasztott személy és a megőrzött kapcsolatai visszaállítása; ütközés vagy megváltozott függőség esetén HTTP 409.
- `POST /api/persons/{id}/avatar` — Portrékép feltöltése és optimalizálása.
- `DELETE /api/persons/{id}/avatar` — Portrékép eltávolítása.

## Gyors kapcsolathozzáadás (kevésbé technikai felhasználóknak)

- `POST /api/persons/{id}/quick-parent` — Új szülő létrehozása és összekapcsolása (`relation_type`). A `union_id` elhagyható vagy `null`; nem null érték nem adható meg, mert az új személy a meglévő unionok egyikének sem tagja. Meglévő szülő unionhoz kötéséhez a `POST /api/relations` útvonal használható.
- `POST /api/persons/{id}/quick-child` — Új gyermek létrehozása és összekapcsolása (`union_id`, `link_both_partners: true`).
- `POST /api/persons/{id}/quick-partner` — Új partner létrehozása és `union` rekord felvétele (`status`, `start_date`, `end_date`).

## Párkapcsolatok (`unions`) és Szülő-gyermek linkek (`parent_child`)

- `POST /api/unions` — Kapcsolat létrehozása két meglévő személy között (vagy egy ismert partnerrel).
- `PATCH /api/unions/{id}` — Állapot (`married`, `divorced`, `partner`, `widowed`, `separated`, `unknown`) és dátumok frissítése.
- `DELETE /api/unions/{id}` — Kapcsolat törlése (a gyerekek `union_id`-ja biztonságosan `NULL`-ra áll).
- `POST /api/relations` — `{ "child_id", "parent_id", "union_id", "relation_type" }` — Meglévő személyek összekötése ciklusellenőrzéssel.
- \`DELETE /api/relations/{child_id}/{parent_id}\` — Szülő-gyermek kapcsolat bontása.
- \`POST /api/unknown-parent-slots\` — \`{ "child_id", "union_id": null, "relation_type": "biological" }\` — Explicit ismeretlen szülői hely rögzítése, fiktív személy létrehozása nélkül.
- `DELETE /api/unknown-parent-slots/{slot_id}` — Ismeretlen szülői hely törlése; JSON-törzsben kötelező az `expected_workspace_revision`.
- `POST /api/unknown-parent-slots/{slot_id}/resolve` — `{ "parent_id", "union_id": null, "expected_workspace_revision": "..." }` — Revízióval védett feloldás; az ellenőrzés és a tranzakció ugyanazon workspace lock alatt fut.


### Tombstone quarantine diagnostics

- `GET /api/trash` returns only restorable deleted entries. Quarantined entries are never included in the normal restore list.
- `GET /api/trash/quarantine` returns diagnostic summaries with the tombstone ID, person ID when available, quarantine reason, timestamp, and previous state.
- Quarantined tombstones remain persisted with their original entry payload. They are excluded from automatic recovery and require a future explicit repair workflow.
- Item-level tombstone validation failures are quarantined independently. Workspace envelope corruption and SQLite, filesystem, or sidecar I/O failures remain fail-closed.
