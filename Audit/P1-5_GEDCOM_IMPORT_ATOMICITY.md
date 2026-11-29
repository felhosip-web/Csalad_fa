# P1-5 – GEDCOM import atomicity audit

## 1. Audit summary

**Verdict: FAIL.** The current import paths are not proven to preserve the previous workspace on every failure, and multiple failures were reproduced:

- The GEDCOM parser accepts an incomplete file with a valid `INDI` record but no `TRLR`; importing it replaces the previous tree with the partial tree.
- A GEDCOM error after the active database has been replaced is returned to the caller without automatic rollback. The previous tree is no longer active.
- `.ftree` rollback snapshots `family.db` by reading the main file directly, then deletes the active WAL/SHM sidecars. A committed row present only in WAL was lost when a later metadata-write failure triggered rollback.
- The `.ftree` database, metadata, and media are swapped using separate filesystem operations. A process exit between media and database replacement leaves the old database pointing to missing media.
- The sample-tree loader clears the existing workspace before inserting sample records; an injected failure leaves a partial sample and the previous tree is gone.
- GEDCOM import retains the prior local `meta.json` checksum map, so the recorded `family.db` checksum can be stale after a successful import.

Pre-validation failures (for example an empty GEDCOM, a detected GEDCOM cycle, or a checksum-invalid `.ftree`) occur before the active workspace is replaced. This protection does not extend to incomplete-but-accepted GEDCOM input or failures during/after replacement.

No source code, configuration, or test file was modified. Only this audit document is being added.

## 2. Repository and audit environment

- Repository: `felhosip-web/Csalad_fa`
- Audit branch: `audit_P1-5_gedcom-import-atomicity`
- Audit start HEAD: `d24425152c9c8a2627942ee42fdfab27adf48317`
- `origin/main` after `git fetch origin`: `d24425152c9c8a2627942ee42fdfab27adf48317`
- `git merge-base HEAD origin/main`: same SHA; `origin/main` is an ancestor of the audit HEAD.
- Initial worktree: clean; the requested audit document and `Audit/` directory did not exist.
- Runtime: Python 3.12; SQLite in WAL mode.

The branch, base, and worktree were rechecked at audit completion. The tested commit remains `d24425152c9c8a2627942ee42fdfab27adf48317`; `origin/main` did not move during the audit.

## 3. Import and workspace-replacement entry points

### User-selected file imports

1. **GEDCOM frontend:** file input accepts `.ged`/`.gedcom` in `src/components/PackagePanel.tsx:299-317`. If the current tree is non-empty, the UI asks for confirmation (`:163-171`, `:418-438`). The API client sends the file as `multipart/form-data` to `/api/gedcom/import` (`src/api/client.ts:385-392`).
2. **GEDCOM backend:** both the stdlib HTTP server (`backend/server.py:411-425`) and optional FastAPI app (`backend/fastapi_app.py:257-266`) call the same `FamilyTreeService.import_gedcom()`.
3. **`.ftree` frontend:** file input accepts `.ftree`/`.zip` (`src/components/PackagePanel.tsx:258-275`); `src/api/client.ts:347-357` sends it to `/api/package/import`.
4. **`.ftree` backend:** both route implementations call `FamilyTreeService.import_package()` (`backend/server.py:391-409`, `backend/fastapi_app.py:232-244`), which delegates to `import_ftree_package_checked()` (`backend/service.py:795-802`).

The stdlib server caps request bodies at 25 MiB (`backend/server.py:31`, `:124-134`). The FastAPI handlers read the full upload into memory (`backend/fastapi_app.py:234`, `:259`) and contain no corresponding application-level size limit in these handlers. This is a resource-handling difference, not itself an atomicity finding.

### Related workspace replacement/loading routes

- `POST /api/package/new` calls `create_new_tree()`; `POST /api/package/seed-sample` calls `seed_sample_family()` (`backend/server.py:377-385`, `backend/fastapi_app.py:269-276`).
- `seed_sample_family()` first resets the current workspace and then creates sample records through repository methods (`backend/service.py:931-1024`). This is a related data-loading path and is audited below.
- GEDCOM export and `.ftree` export are not import paths. One adjacent side effect: `export_ftree_package()` updates local `meta.json` before the output archive is assembled (`backend/package.py:228-244`); an export failure can therefore leave refreshed local metadata even though no archive was returned. It does not replace the active database.

The stdlib HTTP server is threaded (`backend/server.py:57-71`). The FastAPI module is explicitly an optional entry point (`backend/fastapi_app.py:1-5`). Both use the same service-level import implementations.

## 4. GEDCOM import execution chain

1. The frontend submits the selected file. The GEDCOM UI warns that the current tree will be replaced; successful imports refresh the tree, while failures display an error (`src/components/PackagePanel.tsx:141-160`, `:418-438`).
2. The endpoint reads the upload and rejects a zero-byte body. The service receives the complete byte string (`backend/server.py:411-425`, `backend/fastapi_app.py:257-266`).
3. `parse_gedcom_bytes()` decodes and builds the in-memory parsed model before touching the active workspace (`backend/gedcom.py:438-447`).
4. A temporary workspace/database is initialized. Persons, sources, unions, parent-child links, and person-source links are inserted through one temporary `FamilyRepository` connection (`backend/service.py:823-882`). Repository methods commit individual writes when no transaction is active (`backend/repository.py:150-174`; `:402-432`).
5. Each parent-child edge is cycle-checked before insertion. A detected cycle is translated to `PackageError` and occurs while writing the temporary database (`backend/service.py:858-874`).
6. After closing the staging connection, the service removes staging WAL/SHM files and reads the staged main database bytes (`backend/service.py:881-888`).
7. The service snapshots the old active database and referenced avatar bytes into its in-memory undo stack (`backend/service.py:65-96`, `:890-896`).
8. It deletes active database sidecars and replaces `family.db` (`backend/service.py:898-906`).
9. It then deletes unreferenced avatars, updates `meta.json`, and reads a response snapshot (`backend/service.py:908-928`). These operations occur after the database replacement and are not enclosed in a rollback handler.

The temporary database staging protects the active database from failures in parsing and record insertion. It does not make the final database/media/metadata replacement atomic.

## 5. `.ftree` import execution chain and atomicity

`import_ftree_package_checked()` stages the archive in a temporary directory, limits the number and uncompressed size of files, validates archive paths and checksums, and requires `family.db` (`backend/package.py:391-463`). It checks SQLite integrity and foreign keys, applies schema migration to the staged database, and checks the complete parent-child graph for cycles before touching the active workspace (`:464-508`). It prunes unreferenced staged media, snapshots the migrated staged database, and computes final metadata/checksums (`:523-569`).

The active-workspace replacement then:

1. Reads `family.db` and `meta.json` as raw byte strings (`backend/package.py:571-575`).
2. Copies staged media into a temporary directory, renames active `media/` to a backup, then renames staged media into place (`:576-588`).
3. Deletes active `family.db-wal` and `family.db-shm`, replaces `family.db` using a same-directory temporary file and `os.replace`, and atomically writes `meta.json` (`:589-595`; helper in `backend/package.py:65-78`).
4. Deletes the old media backup (`:597-598`).
5. On a Python exception, attempts to restore the prior raw DB bytes, metadata bytes, and media directory (`:599-620`).

This is a best-effort rollback across several files, not a single atomic workspace operation. In particular:

- The old DB snapshot is a raw read of `family.db`, not SQLite's online backup API. In WAL mode it can omit committed rows still present in `family.db-wal`.
- The import deletes active WAL/SHM files before replacing the DB.
- DB and metadata restore `OSError`s are suppressed (`:601-610`), after which the raised error still says the original state was unchanged (`:617-620`).
- A process exit is not caught by the `except Exception` block, and startup contains no recovery routine for `.tmp_media_old_*`.
- `FamilyTreeService.import_package()` clears the in-memory undo stack only after the package helper returns successfully; there is no undo-based rollback for a failed package import (`backend/service.py:795-802`).

## 6. SQLite transaction analysis

### Connection and schema behavior

- `connect_sqlite()` configures every connection with `foreign_keys=ON`, `busy_timeout`, `journal_mode=WAL`, and `synchronous=NORMAL` (`backend/db.py:88-103`).
- SQLite uses its normal transaction mode; the connection is not opened in autocommit mode. There is no encompassing active-database `BEGIN`/`BEGIN IMMEDIATE` transaction for either import.
- `ensure_schema()` applies migrations with `executescript()` and commits each migration (`backend/db.py:38-77`, `:118-138`). For imports, schema initialization/migration is performed on a temporary or staged database, not as a transaction spanning the live workspace swap.
- Repository create methods commit when not already inside a transaction (`backend/repository.py:150-174`; union creation at `:255-277`). `upsert_parent_child()` starts a per-call `BEGIN IMMEDIATE` only when it owns the transaction and commits/rolls back that edge (`:402-432`). In GEDCOM staging, those per-record commits affect only the temporary DB.
- Schema foreign keys cover union partners, parent-child people/union, and person-source links (`backend/schema.sql:31-63`). `.ftree` validates `PRAGMA foreign_key_check` on the staged DB before swap (`backend/package.py:464-479`). GEDCOM staging relies on SQLite constraints while inserting parser-produced references.

### Transaction by route

| Route | Active DB transaction | Active workspace rollback |
|---|---|---|
| GEDCOM | None spanning import. Writes/commits happen in a temporary DB; active DB is replaced as a file. | No rollback after active DB replacement. |
| `.ftree` | None spanning workspace replacement. Staged DB is migrated and backed up before replacement. | Python-exception rollback attempts DB/meta/media restoration, but raw DB backup omits WAL; restoration errors are ignored; no crash recovery. |
| New tree/sample | No transaction spanning reset and sample load. Reset deletes workspace files; repository inserts commit individually. | No rollback or durable backup. |

`BEGIN IMMEDIATE` in relation insertion and graph validation are not workspace-level atomicity mechanisms.

## 7. Filesystem and workspace replacement

- `_atomic_write_bytes()` writes and fsyncs a temporary file in the target directory and uses `os.replace()` for one-file replacement (`backend/media.py:64-84`). It does not make a DB, `meta.json`, and media directory one atomic unit; no parent-directory fsync or crash-recovery journal is present.
- GEDCOM removes live WAL/SHM files before replacing the DB, removes old avatars after the DB replacement, and writes metadata afterward (`backend/service.py:898-918`). Its undo snapshot is process memory, not a durable recovery file (`:65-96`).
- `.ftree` stages incoming content and saves old media by rename, but replaces media, DB, and metadata separately (`backend/package.py:576-598`). Its backup DB is raw bytes, and rollback is exception-driven (`:599-620`).
- A crash-probe terminated a child process immediately after the staged media directory was renamed to `media/`, before the DB replacement. After restart the old DB remained active and still referenced its avatar, but that path no longer existed; the old media was stranded under `.tmp_media_old_*`.
- GEDCOM does not import images/attachments from the parsed records. It clears unreferenced existing avatars after replacing the DB; the prior referenced avatar bytes are in the in-memory undo snapshot. A process crash loses that undo snapshot.
- `create_new_tree()` clears undo history, unlinks the active DB/sidecars/metadata, removes media, and only then initializes the replacement workspace (`backend/service.py:177-190`).

## 8. Failure scenarios and data preservation

| Scenario | Observed/code-supported outcome |
|---|---|
| Empty/whitespace GEDCOM or no `INDI` | Rejected before active DB replacement. Existing tests assert the previous GEDCOM target remains. |
| GEDCOM cycle | Each edge is checked in staging; cycle raises before active replacement. Existing regression asserts old target data remains. |
| Truncated GEDCOM retaining a valid `INDI` | **Reproduced:** file without `TRLR` was accepted; old tree was replaced by the one parsed person. |
| Unknown GEDCOM family person reference | **Reproduced:** unknown `HUSB` reference was ignored; import succeeded with zero relations and replaced old tree. |
| Missing/duplicate GEDCOM xref | No explicit uniqueness/required-xref validation. Persons receive generated IDs; missing xrefs are not mapped, while duplicate xrefs overwrite the mapping to the latest person (`backend/gedcom.py:491-547`). References can consequently be dropped or bind ambiguously. |
| GEDCOM constraint/SQLite error during staging | Occurs before active replacement; temporary workspace is closed and cleaned. No dedicated fault-injection test was found for failure after several staged inserts. |
| GEDCOM error after active DB replacement | **Reproduced:** injected `cleanup_unused_avatars()` error propagated, but the imported DB remained active and the prior tree did not. No automatic rollback is called. |
| `.ftree` bad ZIP/checksum/missing protected media/invalid FK/cycle | Rejected during staging before workspace swap. Existing checksum, v1 migration, and cycle tests cover subsets. |
| `.ftree` write error during replacement | A Python-exception rollback is attempted. **Reproduced with WAL:** an earlier committed row present only in WAL was missing after an injected metadata-write failure and rollback. |
| `.ftree` process interruption during replacement | **Reproduced:** old DB + new media directory after termination; referenced old avatar missing, backup directory stranded. |
| Media/metadata operation after GEDCOM DB replacement | No rollback handler. Caller receives an error, but state may already be replaced; frontend catches and displays an error without refreshing its tree. |
| New tree / sample loader error | **Reproduced:** failure during second sample-person creation left only the first sample person; the old tree and undo history were already cleared. |
| Failure to restore old DB/meta during `.ftree` rollback | Restore `OSError`s are swallowed; the routine can still report “original state unchanged.” No test covers failed restoration itself. |

The endpoint adapters return explicit backend/internal errors rather than a success response (`backend/server.py:148-164`, `backend/fastapi_app.py:38-42`, `:70-80`). This does not ensure the workspace is unchanged when an error is returned.

## 9. Data integrity and related state

- **Persons, unions, parent-child relations, sources:** GEDCOM constructs generated `ged_ind_*`, `ged_uni_*`, and `ged_src_*` IDs in memory (`backend/gedcom.py:472-547`, `:644-658`) and inserts them into the staged DB. Its family-reference resolution silently skips unknown people (`:611-618`, `:660-685`).
- **Cycle protection:** GEDCOM checks each relation while building the staged graph (`backend/service.py:858-874`). `.ftree` checks the entire imported graph before workspace swap (`backend/package.py:480-487`). Existing tests confirm both cycle paths. Neither check provides filesystem atomicity.
- **Foreign keys:** enabled on connections, and `.ftree` checks the staged database. GEDCOM generated links rely on constraints during staging; a constraint error there does not yet touch the active database.
- **Counters and metadata:** `.ftree` constructs fresh counts/checksums from the staged DB before swap (`backend/package.py:547-569`). GEDCOM updates name/counts but does not replace or clear `meta.checksums` (`backend/service.py:910-916`). **Reproduced:** after exporting a baseline package and importing GEDCOM, local `meta.json` still contained the old DB checksum while the actual `family.db` hash differed. The next `.ftree` export recomputes metadata, but the local metadata is stale until then.
- **Undo:** GEDCOM captures DB and referenced avatar bytes in an in-memory stack before replacement, and the existing success test confirms database undo. Undo is not automatic on import failure and is lost on process exit. `undo_last_action()` restores DB/media but not a prior `meta.json` snapshot (`backend/service.py:98-134`).
- **`.ftree` undo:** successful package import clears the stack (`backend/service.py:795-802`); no package-import undo snapshot is retained.
- **New tree/sample:** reset clears undo and deletes files before replacement/sample creation (`backend/service.py:177-190`, `:931-1024`); sample repository inserts commit one-by-one.
- **Cache/derived state:** no separate import cache was found. `get_tree_snapshot()` derives person/union/relation counts from SQLite, overriding counts in the returned metadata object (`backend/service.py:137-160`), but does not itself persist those corrected values.
- **Images:** `.ftree` validates and stages referenced media before swap. GEDCOM does not stage media; cleanup is post-DB replacement. `.ftree` media is physically renamed separately from the database, so crash recovery is not coordinated.

## 10. Existing test coverage

Relevant existing tests in `backend/tests/test_backend.py`:

- `test_ftree_import_rejects_parent_child_cycles_without_changing_workspace` (`:541-573`): cycle rejected before swap; target person remains.
- `test_checksum_mismatch_detection_and_legacy_fallback` (`:575-655`): tampered DB/media and missing protected media rejected; legacy archive loads with a warning.
- `test_sources_crud_ftree_persistence_and_v1_migration` (`:681-801`): `.ftree` source persistence and v1-to-v2 migration.
- `test_gedcom_roundtrip_and_invalid_handling` (`:802-930`): empty/no-person/cycle errors preserve the old target; valid import and DB undo work.
- `test_rest_api_flow_and_hungarian_errors` (`:931-1065`): stdlib HTTP route tests for empty and successful GEDCOM import, and checksum error for `.ftree`.
- `test_package_export_failure_preserves_existing_file_and_cleans_temp` (`:514-539`): tests export failure, not import rollback.

The complete backend suite contains 22 tests and passed. Five import-specific existing tests also passed. Existing tests do not cover a valid-but-truncated GEDCOM, unresolved GEDCOM xrefs, failures after GEDCOM DB replacement, WAL-only committed data during `.ftree` rollback, process death between workspace swaps, failed rollback writes, or partial sample loading. The FastAPI route adapter is inspected but is not exercised by these backend tests.

## 11. Findings

### P1-5-F01 – Incomplete GEDCOM input can replace the current tree

- **Severity:** High
- **Classification:** Confirmed parser/data-loss behavior; reproduced.
- **Affected code:** `backend/gedcom.py:377-414`, `:438-447`, `:491-547`, `:607-685`; `backend/service.py:818-888`, `:898-902`.
- **Flow:** Invalid GEDCOM lines are skipped; parser accepts any recognized root tag and only requires at least one individual. It does not require `TRLR`, validate all xrefs, or reject duplicate individual xrefs. Unknown family references are skipped. The resulting partial model is staged successfully and replaces active `family.db`.
- **Reproduction:** An input containing `HEAD` plus one valid `INDI`, but no `TRLR`, returned success with one person and replaced a target tree that previously contained a different person. A family with an unknown `HUSB` xref also returned success with zero parent-child relations and replaced the old tree.
- **Consequence:** Truncation or reference corruption can silently discard most of the imported genealogy and replace the previous tree with incomplete data.
- **Test evidence:** Manual temporary-workspace probes passed as reproductions. Existing `test_gedcom_roundtrip_and_invalid_handling` covers blank/no-person/cycle input, not incomplete valid input or unresolved references.
- **Why current safeguards do not protect:** Staging and cycle validation operate on the parser's already-reduced model; no transaction can detect that skipped source records were expected.
- **Smallest safe direction:** Make parser input validation strict enough to reject malformed lines, missing terminal structure, and missing/duplicate xrefs or unresolved family/person references before any active-workspace replacement. If permissive parsing must remain, surface dropped-record counts and require explicit acceptance rather than returning an unqualified successful replacement.

### P1-5-F02 – GEDCOM post-replacement failures leave the new tree active

- **Severity:** High
- **Classification:** Confirmed; reproduced by fault injection.
- **Affected code:** `backend/service.py:890-928`, especially `:898-918`.
- **Flow:** After replacing `family.db`, the service cleans avatars, writes `meta.json`, then reads a response snapshot. These steps are not inside a rollback handler. `_push_undo()` stores the previous DB/media in process memory, but it is not invoked automatically if a later step raises.
- **Reproduction:** Injected an `OSError` from `cleanup_unused_avatars()` immediately after the DB replacement. `import_gedcom()` raised the error, but a subsequent tree read showed the new imported person and not the previous person.
- **Consequence:** The HTTP caller gets an error even though the active DB changed. The frontend displays an error and does not refresh; the client may show stale data. A process exit also destroys the in-memory undo snapshot.
- **Test evidence:** Manual fault-injection probe passed. Existing GEDCOM tests check pre-replacement failures and successful undo only.
- **Why current safeguards do not protect:** The staging DB is already installed; no `except` path restores it or the old metadata/media.
- **Smallest safe direction:** Treat DB, metadata, and media replacement as one recoverable workspace operation: retain a durable old-state backup or journal, perform post-swap work before committing the new generation, and restore/verify on every exception. Do not rely solely on an in-memory undo stack.

### P1-5-F03 – `.ftree` rollback can lose committed WAL data

- **Severity:** High
- **Classification:** Confirmed; reproduced with a held SQLite connection and injected metadata-write failure.
- **Affected code:** `backend/package.py:571-575`, `:589-610`; SQLite WAL configuration in `backend/db.py:88-103`.
- **Flow:** The importer snapshots only raw `family.db` bytes, deletes active `family.db-wal`/`family.db-shm`, then replaces the DB. If metadata writing fails, rollback writes the raw DB bytes back, which do not include committed pages that were still in WAL.
- **Reproduction:** A second open connection committed a person while its WAL remained active. Before import, the live connection read two people while copying only `family.db` read one. An injected metadata-write failure made the import return `PACKAGE_IMPORT_ERROR`; afterward the active restored database contained only the original main-file row. The committed WAL-only person was lost.
- **Consequence:** A failed `.ftree` import can erase previously committed data from concurrent/active WAL state while reporting import failure.
- **Test evidence:** Manual WAL fault-injection reproduction passed. Existing checksum/cycle tests do not maintain a live WAL writer or trigger replacement rollback.
- **Why current safeguards do not protect:** Raw file reads are not SQLite-consistent snapshots; deleting sidecars discards WAL state. The rollback path restores the incomplete raw copy.
- **Smallest safe direction:** Quiesce/serialize workspace access during replacement and snapshot the old DB using SQLite's online backup API into a clean standalone DB. Do not unlink live sidecars as a substitute for checkpointing/closing connections.

### P1-5-F04 – `.ftree` replacement is not crash-atomic across media and database

- **Severity:** Medium
- **Classification:** Confirmed; process-termination probe reproduced the mixed state.
- **Affected code:** `backend/package.py:576-598`; workspace initialization at `backend/package.py:126-163`.
- **Flow:** Old media is renamed to `.tmp_media_old_*`, new media renamed to `media/`, then sidecars and DB are replaced, then metadata is written. Recovery exists only in the Python exception handler (`:599-620`); no startup routine restores a stranded media backup.
- **Reproduction:** A child process was terminated immediately after staged media became `media/`, before DB replacement. On restart, the old DB still referenced its previous avatar, the avatar path was absent, and the old media remained stranded under `.tmp_media_old_*`.
- **Consequence:** A process crash can leave a mixed-generation workspace and make existing media unavailable. The DB may still be intact, but the workspace is not.
- **Test evidence:** Manual subprocess crash probe exited at the injected point and verified the restarted state. No existing test covers process interruption.
- **Why current safeguards do not protect:** `except Exception` cannot run after process termination; the filesystem transitions are separate renames/replacements.
- **Smallest safe direction:** Use a durable swap journal or generation-directory strategy with a recoverable active-generation pointer, and perform startup recovery before serving the workspace.

### P1-5-F05 – Sample/new-tree loading clears the old workspace before completion

- **Severity:** Medium
- **Classification:** Confirmed; reproduced by fault injection. Related workspace reset/data-load route.
- **Affected code:** `backend/service.py:177-190`, `:931-1024`; routes `backend/server.py:377-385`, `backend/fastapi_app.py:269-276`.
- **Flow:** `create_new_tree()` clears undo, deletes the current DB/sidecars/meta and removes media before initializing a new DB. `seed_sample_family()` then creates persons/unions/relations through repository calls that commit individually.
- **Reproduction:** Injected failure during the second sample-person creation. The call raised, but the old tree was gone, the workspace contained only the first sample person, and the undo stack was empty.
- **Consequence:** A failed sample load leaves a partial replacement; a failure during new-tree initialization can similarly occur after old files have been removed.
- **Test evidence:** Manual fault-injection probe passed. Existing tests cover successful sample seeding, not partial failures.
- **Why current safeguards do not protect:** There is no staging workspace or rollback; destructive cleanup happens before initialization and later inserts commit independently.
- **Smallest safe direction:** Build/reset in a separate workspace and swap only after the new DB and all sample records validate; otherwise retain a durable backup and restore on failure.

### P1-5-F06 – GEDCOM import leaves a stale local DB checksum

- **Severity:** Low
- **Classification:** Confirmed metadata inconsistency; reproduced.
- **Affected code:** `backend/service.py:910-916`; metadata reader/writer in `backend/package.py:81-123`.
- **Flow:** GEDCOM updates the existing `TreeMeta` name/counts/time but leaves its prior `checksums` dictionary untouched.
- **Reproduction:** Exported a baseline `.ftree` to populate local checksums, imported a different GEDCOM, then compared `meta.json`'s `family.db` checksum to the actual DB hash; they differed.
- **Consequence:** Local metadata returned by the tree API can advertise a checksum for the previous database. `.ftree` export recomputes checksums, so no direct local import rejection was found.
- **Test evidence:** Manual temporary-workspace check passed; no existing test compares local metadata checksums after GEDCOM import or undo.
- **Why current safeguards do not protect:** The import copies metadata from the prior workspace and rewrites only selected fields.
- **Smallest safe direction:** Clear the checksum map when importing GEDCOM, or recompute checksums for the newly installed DB/media before writing metadata. Also decide whether undo must restore prior metadata.

## 12. Suggested fault-injection tests

No test files were changed. Add focused tests in the existing backend test module when implementation work is authorized:

1. **GEDCOM truncation / missing `TRLR`:** Start with a multi-person target, import a valid-prefix truncated file, and assert import rejects it and DB, metadata, avatar files, and undo state are byte/state-equivalent to the prior workspace.
2. **GEDCOM unresolved/duplicate/missing xrefs:** Include unknown family partners/children, duplicate INDI xrefs, and an INDI with no xref. Assert explicit rejection or a surfaced, counted warning; never silently report a complete import. Verify old workspace unchanged on rejection.
3. **GEDCOM staged write errors:** Inject failure after the first person, after multiple records, while inserting a union, relation, and person-source link, and before staging DB close. Assert all target DB rows, metadata, media, and undo stack remain unchanged.
4. **GEDCOM post-swap failure:** Inject errors in avatar cleanup, metadata write, and response-snapshot creation. Assert the API reports failure and that the full old workspace (DB including WAL state, metadata bytes, media tree, undo stack) is restored.
5. **`.ftree` pre-swap filesystem/database errors:** Inject extraction, checksum read, integrity/FK, migration, and staged SQLite backup failures. Assert no target DB/meta/media/undo changes and no leaked staging directories.
6. **`.ftree` mid-swap errors:** Inject failures after old media rename, after new media rename, after sidecar handling, after DB replace, and during metadata write. Compare DB via SQLite backup, raw metadata bytes, every media file, and undo state to the pre-import snapshot.
7. **`.ftree` active WAL:** Keep a second connection open with committed WAL-only data; force a later import failure. Assert the row and all prior workspace files remain available after rollback.
8. **`.ftree` rollback failure:** Fail the new metadata write and separately fail old DB/meta restoration. Assert the operation reports restoration failure distinctly and does not claim that the original state is unchanged.
9. **Process interruption/restart:** Terminate a subprocess at each media/DB/meta swap boundary. On restart, assert recovery selects one complete generation and that all referenced media exist; no `.tmp_media_old_*` artifacts should remain unhandled.
10. **New-tree/sample failure:** Inject failure during initialization and each sample insert. Assert the prior workspace remains intact or the API provides a durable recovery path; never leave an unmarked partial sample.
11. **Metadata and undo:** After GEDCOM import and undo, compare the local `meta.json` checksum/name/counts to the restored DB and verify that old referenced media still exists.

## 13. Smallest safe remediation direction

1. Validate GEDCOM completeness and all identity/family/source references before replacement. Do not silently drop malformed lines or unresolved people while reporting a complete import.
2. Separate “prepare” from “commit”: build a complete new generation (DB, metadata, media) in staging; validate integrity/FKs/cycles and expected references there.
3. Quiesce imports and other DB writers during the active-generation swap. Use SQLite's online backup API for old state; do not copy the main file while WAL may contain committed data or unlink live sidecars.
4. Make filesystem replacement recoverable across process death using a durable journal or generation directory/pointer. Ensure startup recovery happens before API requests.
5. Keep rollback errors visible. Do not suppress restore failures or claim the old state is unchanged unless the DB, metadata, and media restoration was verified.
6. Move GEDCOM cleanup and metadata work before the swap where possible; otherwise include them in the same recoverable swap and restore on exceptions. Refresh/reset metadata checksums after import and undo.
7. Build sample/new-tree content off to the side and swap only after every record succeeds.

## 14. Commands and results

| Command/probe | Result |
|---|---|
| `git fetch origin` | Exit 0; `origin/main` refreshed. |
| Branch/base preflight (`git branch --show-current`, `git rev-parse`, `git merge-base`, ancestor check, `git status --short`) | Exit 0; expected branch, clean worktree, HEAD equals `origin/main`. |
| `python3 -m unittest discover -s backend/tests -v` | Exit 0; **22 tests passed**. |
| Import-specific unittest selection: `test_ftree_import_rejects_parent_child_cycles_without_changing_workspace`, `test_checksum_mismatch_detection_and_legacy_fallback`, `test_sources_crud_ftree_persistence_and_v1_migration`, `test_gedcom_roundtrip_and_invalid_handling`, `test_rest_api_flow_and_hungarian_errors` | Exit 0; **5 tests passed**. |
| Temporary-workspace fault-injection probes: truncated GEDCOM, post-replacement GEDCOM error, and `.ftree` WAL rollback | Exit 0; all assertions reproduced the outcomes described in F01-F03. |
| Temporary-workspace subprocess crash probe for `.ftree` media swap | Exit 0; child intentionally exited with code 77 at the injected point; restart assertions confirmed the mixed workspace described in F04. |
| Temporary-workspace probes for unknown GEDCOM refs, partial sample seeding, and stale checksum | Exit 0; assertions reproduced F01, F05, and F06. |
| Audit document whitespace/ending check (`python3` inline check) | Exit 0; 274 lines, no trailing whitespace, final verdict present. |
| `git diff --check` and final worktree inspection | Exit 0; only this audit document is untracked/added; no source or test files changed. |

No frontend build was run because no frontend code was changed. No CodeRabbit/automated PR review was run; no PR was created.

## 15. Final verdict

**FAIL** – Multiple reproducible paths allow a failed or incomplete import to replace prior data or leave the database and workspace files inconsistent. Staging and the existing cycle/FK checks protect pre-swap validation failures, but they do not prove workspace-wide rollback across post-swap errors, WAL state, or process interruption.
