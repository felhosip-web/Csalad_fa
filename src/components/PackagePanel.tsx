import { useCallback, useEffect, useRef, useState, type ChangeEvent, type FormEvent } from 'react';
import {
  AlertTriangle,
  CheckCircle2,
  Cloud,
  CloudDownload,
  CloudUpload,
  Download,
  FileDown,
  FilePlus2,
  FileUp,
  KeyRound,
  Link2,
  LoaderCircle,
  ShieldCheck,
  Sparkles,
  Upload,
} from 'lucide-react';
import { familyApi, type B2Backup, type B2Settings } from '../api/client';
import type { TreeMeta } from '../types/family';
import { formatTimestampHu } from '../utils/hungarian';
import { ConfirmDialog } from './ConfirmDialog';

interface PackagePanelProps {
  meta: TreeMeta;
  workspaceRevision: string;
  onRefresh: (selectId?: string, feedbackMessage?: string) => Promise<void>;
  onError: (
    err: unknown,
    options?: {
      title?: string;
      fallbackMessage?: string;
      onRetry?: () => void | Promise<void>;
    },
  ) => void;
}

type ConfirmActionState =
  | { kind: 'seed' }
  | { kind: 'new' }
  | { kind: 'import_gedcom'; file: File }
  | { kind: 'restore_b2'; backup: B2Backup }
  | { kind: 'disconnect_b2' };

interface B2FormState {
  enabled: boolean;
  bucket_name: string;
  prefix: string;
  key_id: string;
  application_key: string;
}

const EMPTY_B2_FORM: B2FormState = {
  enabled: false,
  bucket_name: '',
  prefix: 'csaladfa',
  key_id: '',
  application_key: '',
};

export function PackagePanel({ meta, workspaceRevision, onRefresh, onError }: PackagePanelProps) {
  const [treeName, setTreeName] = useState(meta.tree_name);
  const [busy, setBusy] = useState(false);
  const [importWarning, setImportWarning] = useState<string | null>(null);
  const [confirmAction, setConfirmAction] = useState<ConfirmActionState | null>(null);
  const [b2Settings, setB2Settings] = useState<B2Settings | null>(null);
  const [b2Form, setB2Form] = useState<B2FormState>(EMPTY_B2_FORM);
  const [b2Backups, setB2Backups] = useState<B2Backup[]>([]);
  const [b2BackupsLoaded, setB2BackupsLoaded] = useState(false);
  const [b2Loading, setB2Loading] = useState(true);
  const [b2LoadError, setB2LoadError] = useState(false);
  const panelActiveRef = useRef(false);
  const backupListRequestSeqRef = useRef(0);

  useEffect(() => {
    setTreeName(meta.tree_name);
  }, [meta.tree_name]);

  const loadB2Settings = useCallback(async () => {
    const isActive = () => panelActiveRef.current;
    if (!isActive()) return;
    setB2Loading(true);
    setB2LoadError(false);
    try {
      const settings = await familyApi.getB2Settings();
      if (!isActive()) return;
      setB2Settings(settings);
      setB2Form({
        enabled: settings.enabled,
        bucket_name: settings.bucket_name,
        prefix: settings.prefix,
        key_id: settings.key_id,
        application_key: '',
      });
      if (settings.connected) {
        const backupRequestId = ++backupListRequestSeqRef.current;
        try {
          const result = await familyApi.listB2Backups();
          if (!isActive() || backupRequestId !== backupListRequestSeqRef.current) return;
          setB2Backups(result.backups);
          setB2BackupsLoaded(true);
        } catch (err) {
          if (isActive() && backupRequestId === backupListRequestSeqRef.current) {
            setB2Backups([]);
            setB2BackupsLoaded(false);
            onError(err, { title: 'B2-mentések betöltési hiba' });
          }
        }
      } else {
        setB2Backups([]);
        setB2BackupsLoaded(false);
      }
    } catch (err) {
      if (isActive()) {
        setB2Settings(null);
        setB2LoadError(true);
        onError(err, {
          title: 'B2 beállítások betöltési hiba',
          onRetry: () => loadB2Settings(),
        });
      }
    } finally {
      if (isActive()) setB2Loading(false);
    }
  }, [onError]);

  useEffect(() => {
    panelActiveRef.current = true;
    void loadB2Settings();
    return () => { panelActiveRef.current = false; };
  }, [loadB2Settings]);

  const safeFilename =
    (meta.tree_name || 'csaladfa')
      .toLowerCase()
      .replace(/[^a-z0-9áéíóöőúüű_-]+/gi, '_')
      .replace(/^_+|_+$/g, '') || 'csaladfa';

  async function handleExport() {
    setBusy(true);
    try {
      const blob = await familyApi.exportPackageBlob();
      const url = URL.createObjectURL(blob);
      const anchor = document.createElement('a');
      anchor.href = url;
      anchor.download = `${safeFilename}.ftree`;
      document.body.appendChild(anchor);
      anchor.click();
      anchor.remove();
      setTimeout(() => URL.revokeObjectURL(url), 1000);
    } catch (err) {
      onError(err, {
        title: 'Mentési hiba',
        fallbackMessage: 'Nem sikerült letölteni a .ftree mentési fájlt.',
        onRetry: () => handleExport(),
      });
    } finally {
      setBusy(false);
    }
  }

  async function handleExportGedcom() {
    setBusy(true);
    try {
      const blob = await familyApi.exportGedcomBlob();
      const url = URL.createObjectURL(blob);
      const anchor = document.createElement('a');
      anchor.href = url;
      anchor.download = `${safeFilename}.ged`;
      document.body.appendChild(anchor);
      anchor.click();
      anchor.remove();
      setTimeout(() => URL.revokeObjectURL(url), 1000);
    } catch (err) {
      onError(err, {
        title: 'GEDCOM exportálási hiba',
        fallbackMessage: 'Nem sikerült exportálni a családfát .ged formátumba.',
        onRetry: () => handleExportGedcom(),
      });
    } finally {
      setBusy(false);
    }
  }

  async function handleRename(e: FormEvent) {
    e.preventDefault();
    setBusy(true);
    try {
      await familyApi.renameTree(treeName);
      await onRefresh(undefined, 'A családfa neve elmentve.');
    } catch (err) {
      onError(err, {
        title: 'Átnevezési hiba',
        fallbackMessage: 'Nem sikerült módosítani a családfa nevét.',
      });
    } finally {
      setBusy(false);
    }
  }

  async function handleImport(e: ChangeEvent<HTMLInputElement>) {
    const file = e.target.files?.[0];
    if (!file) return;
    setBusy(true);
    setImportWarning(null);
    try {
      const res = await familyApi.importPackage(file);
      setTreeName(res.meta.tree_name);
      if (res.warning) {
        setImportWarning(res.warning);
      }
      await onRefresh(
        undefined,
        res.warning
          ? `Családfa betöltve (ellenőrzőösszeg nélkül): ${res.meta.tree_name}.`
          : `Családfa betöltve: ${res.meta.tree_name} (${res.meta.person_count} személy).`,
      );
    } catch (err) {
      onError(err, {
        title: 'Fájlbetöltési hiba',
        fallbackMessage: 'A kiválasztott .ftree csomag betöltése nem sikerült.',
      });
    } finally {
      setBusy(false);
      e.target.value = '';
    }
  }

  async function executeGedcomImport(file: File) {
    setBusy(true);
    setImportWarning(null);
    try {
      const res = await familyApi.importGedcom(file);
      setTreeName(res.meta.tree_name);
      setConfirmAction(null);
      await onRefresh(
        undefined,
        `GEDCOM betöltve: ${res.meta.tree_name} (${res.imported.person_count} személy, ${res.imported.union_count} kapcsolat, ${res.imported.source_count} forrás).`,
      );
    } catch (err) {
      setConfirmAction(null);
      onError(err, {
        title: 'GEDCOM betöltési hiba',
        fallbackMessage: 'A kiválasztott .ged fájl feldolgozása nem sikerült.',
      });
    } finally {
      setBusy(false);
    }
  }

  function handleGedcomSelect(e: ChangeEvent<HTMLInputElement>) {
    const file = e.target.files?.[0];
    e.target.value = '';
    if (!file) return;
    if (meta.person_count > 0) {
      setConfirmAction({ kind: 'import_gedcom', file });
    } else {
      void executeGedcomImport(file);
    }
  }

  async function runDirectReset(kind: 'seed' | 'new') {
    setBusy(true);
    setImportWarning(null);
    try {
      if (kind === 'seed') {
        const snap = await familyApi.seedSample();
        setTreeName(snap.meta.tree_name);
        setConfirmAction(null);
        await onRefresh(undefined, 'A Kovács–Nagy mintacsaládfa betöltve.');
      } else {
        const snap = await familyApi.createNewTree('Új családfa');
        setTreeName(snap.meta.tree_name);
        setConfirmAction(null);
        await onRefresh(undefined, 'Új, üres családfa létrehozva.');
      }
    } catch (err) {
      setConfirmAction(null);
      onError(err, {
        title: kind === 'seed' ? 'Mintacsaládfa betöltési hiba' : 'Új családfa létrehozási hiba',
        fallbackMessage: 'A művelet végrehajtása sikertelen.',
      });
    } finally {
      setBusy(false);
    }
  }

  async function handleSaveB2Settings(e: FormEvent) {
    e.preventDefault();
    if (b2Loading || b2LoadError || !b2Settings) return;
    setBusy(true);
    try {
      const saved = await familyApi.saveB2Settings(b2Form);
      setB2Settings(saved);
      setB2Form({
        enabled: saved.enabled,
        bucket_name: saved.bucket_name,
        prefix: saved.prefix,
        key_id: saved.key_id,
        application_key: '',
      });
      setB2Backups([]);
      setB2BackupsLoaded(false);
      if (saved.enabled) {
        try {
          const tested = await familyApi.testB2Connection();
          setB2Settings(tested);
          const result = await familyApi.listB2Backups();
          setB2Backups(result.backups);
          setB2BackupsLoaded(true);
        } catch (err) {
          await refreshB2SettingsAfterError();
          onError(err, {
            title: 'B2-kapcsolat tesztelési hiba',
            fallbackMessage: 'A beállítások elmentődtek, de a kapcsolat ellenőrzése sikertelen.',
          });
        }
      }
    } catch (err) {
      await refreshB2SettingsAfterError();
      onError(err, {
        title: 'B2 beállítási hiba',
        fallbackMessage: 'Nem sikerült elmenteni a Backblaze B2 beállításait.',
      });
    } finally {
      setBusy(false);
    }
  }

  async function handleTestB2Connection() {
    setBusy(true);
    try {
      const tested = await familyApi.testB2Connection();
      setB2Settings(tested);
      const result = await familyApi.listB2Backups();
      setB2Backups(result.backups);
      setB2BackupsLoaded(true);
    } catch (err) {
      await refreshB2SettingsAfterError();
      onError(err, {
        title: 'B2-kapcsolati hiba',
        fallbackMessage: 'Nem sikerült csatlakozni a Backblaze B2-tárhelyhez.',
      });
    } finally {
      setBusy(false);
    }
  }

  async function handleRefreshB2Backups() {
    setBusy(true);
    const backupRequestId = ++backupListRequestSeqRef.current;
    try {
      const result = await familyApi.listB2Backups();
      if (backupRequestId !== backupListRequestSeqRef.current) return;
      setB2Backups(result.backups);
      setB2BackupsLoaded(true);
    } catch (err) {
      if (backupRequestId !== backupListRequestSeqRef.current) return;
      await refreshB2SettingsAfterError();
      onError(err, {
        title: 'B2-mentések betöltési hiba',
        fallbackMessage: 'Nem sikerült lekérni a Backblaze B2-ben tárolt mentéseket.',
      });
    } finally {
      setBusy(false);
    }
  }

  async function handleCreateB2Backup() {
    setBusy(true);
    try {
      if (!b2Settings) throw new Error('A B2-beállítások nem érhetők el. Töltsd újra a panelt.');
      const { backup } = await familyApi.createB2Backup(b2Settings, workspaceRevision);
      await onRefresh(undefined, `A családfa mentése elkészült a Backblaze B2-ben: ${backup.file_name}.`);
      try {
        const result = await familyApi.listB2Backups();
        setB2Backups(result.backups);
        setB2BackupsLoaded(true);
      } catch (refreshError) {
        await refreshB2SettingsAfterError();
        onError(refreshError, {
          title: "B2-mentéslista frissítési hiba",
          fallbackMessage: `A mentés sikeresen feltöltődött (${backup.file_name}), de a mentéslista frissítése nem sikerült.`,
        });
      }
    } catch (err) {
      await refreshB2SettingsAfterError();
      try {
        await onRefresh();
      } catch {
        // Refresh the displayed workspace after a stale-context rejection when possible.
      }
      onError(err, {
        title: 'B2-mentési hiba',
        fallbackMessage: 'Nem sikerült feltölteni a családfa mentését a Backblaze B2-be.',
      });
    } finally {
      setBusy(false);
    }
  }

  async function refreshB2SettingsAfterError() {
    try {
      const settings = await familyApi.getB2Settings();
      setB2Settings(settings);
      setB2Form({
        enabled: settings.enabled,
        bucket_name: settings.bucket_name,
        prefix: settings.prefix,
        key_id: settings.key_id,
        application_key: '',
      });
    } catch {
      // Retain the original operation error and the last known form state.
    }
  }

  async function executeB2Restore(backup: B2Backup) {
    setBusy(true);
    try {
      const result = await familyApi.restoreB2Backup(backup);
      setTreeName(result.meta.tree_name);
      setImportWarning(result.warning ?? null);
      setConfirmAction(null);
      await onRefresh(undefined, `Családfa betöltve a B2-mentésből: ${result.meta.tree_name}.`);
    } catch (err) {
      await refreshB2SettingsAfterError();
      setConfirmAction(null);
      try {
        await onRefresh();
      } catch {
        // Keep the original restore error; refresh is best-effort.
      }
      onError(err, {
        title: 'B2-mentés megnyitási hiba',
        fallbackMessage: 'Nem sikerült megnyitni a kiválasztott B2-mentést.',
      });
    } finally {
      setBusy(false);
    }
  }

  async function executeB2Disconnect() {
    setBusy(true);
    try {
      await familyApi.disconnectB2();
      setB2Settings({
        enabled: false,
        bucket_name: '',
        prefix: 'csaladfa',
        key_id: '',
        application_key_set: false,
        configured: false,
        connected: false,
        workspace_revision: '',
        credential_cleanup_pending: false,
      });
      setB2Form(EMPTY_B2_FORM);
      setB2Backups([]);
      setConfirmAction(null);
    } catch (err) {
      await refreshB2SettingsAfterError();
      setConfirmAction(null);
      onError(err, {
        title: 'B2-kapcsolat bontási hiba',
        fallbackMessage: 'Nem sikerült eltávolítani a mentett B2-kapcsolatot.',
      });
    } finally {
      setBusy(false);
    }
  }

  async function executeResetConfirm() {
    if (!confirmAction) return;
    if (confirmAction.kind === 'import_gedcom') {
      await executeGedcomImport(confirmAction.file);
      return;
    }
    if (confirmAction.kind === 'restore_b2') {
      await executeB2Restore(confirmAction.backup);
      return;
    }
    if (confirmAction.kind === 'disconnect_b2') {
      await executeB2Disconnect();
      return;
    }
    await runDirectReset(confirmAction.kind);
  }

  function formatB2UploadTime(timestamp: number): string {
    if (!Number.isFinite(timestamp) || timestamp <= 0) return 'Ismeretlen dátum';
    return formatTimestampHu(new Date(timestamp).toISOString());
  }

  function formatB2Size(size: number): string {
    if (size >= 1024 * 1024) return `${(size / (1024 * 1024)).toFixed(1)} MB`;
    if (size >= 1024) return `${(size / 1024).toFixed(0)} kB`;
    return `${size} B`;
  }

  return (
    <div className="mx-auto max-w-4xl space-y-6">
      <div>
        <h1 className="text-xl font-semibold text-slate-900">
          Családfa mentése és megnyitása
        </h1>
        <p className="mt-1 text-sm text-slate-600">
          A teljes családfát minden fényképpel és jegyzettel együtt egyetlen hordozható{' '}
          <span className="font-mono text-xs text-slate-800">.ftree</span> fájlba mentheted, így bármikor könnyedén folytathatod a szerkesztést, vagy elküldheted a családtagoknak.
        </p>
      </div>

      {importWarning && (
        <div
          role="status"
          className="flex items-start justify-between gap-3 rounded-xl border border-amber-200 bg-amber-50 px-4 py-3 text-sm text-amber-900"
        >
          <div className="flex items-start gap-2.5">
            <AlertTriangle className="mt-0.5 h-4 w-4 shrink-0 text-amber-700" />
            <span>{importWarning}</span>
          </div>
          <button
            type="button"
            onClick={() => setImportWarning(null)}
            className="text-xs font-medium underline shrink-0"
          >
            Rendben
          </button>
        </div>
      )}

      <div className="grid grid-cols-1 gap-4 md:grid-cols-2">
        <div className="space-y-3 rounded-xl border border-slate-200 bg-white p-5">
          <h2 className="text-sm font-semibold text-slate-900">Mentés fájlba</h2>
          <p className="text-xs leading-relaxed text-slate-600">
            Letölti a jelenlegi családfát az összes feltöltött portréképpel és forrással együtt egyetlen hordozható csomagfájlként. A mentés SHA-256 ellenőrzőösszeggel védi a fájl épségét.
          </p>
          <button
            type="button"
            disabled={busy}
            onClick={() => void handleExport()}
            title="Letölti a teljes családfát és minden portréképet egyetlen hordozható .ftree fájlban"
            className="inline-flex items-center gap-2 rounded-lg bg-emerald-700 px-4 py-2 text-xs font-medium text-white hover:bg-emerald-800 disabled:opacity-50 whitespace-nowrap"
          >
            <Download className="h-4 w-4" />
            Családfa mentése (.ftree)
          </button>
        </div>

        <div className="space-y-3 rounded-xl border border-slate-200 bg-white p-5">
          <h2 className="text-sm font-semibold text-slate-900">Korábbi fájl megnyitása</h2>
          <p className="text-xs leading-relaxed text-slate-600">
            Válassz ki egy korábban elmentett <span className="font-mono">.ftree</span> fájlt a számítógépről a családfa folytatásához.
          </p>
          <label
            title="Korábban elmentett családfa csomag (.ftree) betöltése a számítógépről"
            className="inline-flex cursor-pointer items-center gap-2 rounded-lg border border-slate-300 bg-white px-4 py-2 text-xs font-medium text-slate-700 hover:bg-slate-50 whitespace-nowrap"
          >
            <Upload className="h-4 w-4" />
            Családfa megnyitása fájlból
            <input
              type="file"
              accept=".ftree,.zip"
              disabled={busy}
              onChange={handleImport}
              className="hidden"
            />
          </label>
        </div>
      </div>

      <section className="space-y-5 rounded-xl border border-slate-200 bg-white p-5">
        <div className="flex flex-wrap items-start justify-between gap-3">
          <div className="flex items-start gap-3">
            <Cloud className="mt-0.5 h-5 w-5 text-emerald-700" />
            <div>
              <h2 className="text-sm font-semibold text-slate-900">Backblaze B2 felhőmentés</h2>
              {b2Settings?.credential_cleanup_pending && (
                <p role="status" className="mt-2 text-xs text-amber-800">
                  A régi B2-kulcs törlése még függőben van. A távoli mentés le van tiltva, a helyreállítási napló megmaradt; próbáld később újra eltávolítani a kapcsolatot.
                </p>
              )}
              <p className="mt-1 max-w-2xl text-xs leading-relaxed text-slate-600">
                Kézi mentést készíthetsz a B2-tárhelyre, és onnan vissza is töltheted a családfát.
                A mentés csak a gomb megnyomásakor kerül fel; automatikus szinkronizálás nincs.
                Egy mentés legfeljebb 250 MB lehet.
              </p>
            </div>
          </div>
          <span
            className={`inline-flex items-center gap-1.5 rounded-full px-2.5 py-1 text-xs font-medium ${
              b2Settings?.connected
                ? 'bg-emerald-50 text-emerald-800'
                : b2Settings?.enabled
                  ? 'bg-amber-50 text-amber-800'
                  : 'bg-slate-100 text-slate-600'
            }`}
          >
            {b2Settings?.connected ? (
              <CheckCircle2 className="h-3.5 w-3.5" />
            ) : (
              <Link2 className="h-3.5 w-3.5" />
            )}
            {b2Settings?.connected
              ? 'Kapcsolat ellenőrizve'
              : b2Settings?.enabled
                ? 'Nincs csatlakoztatva'
                : 'Kikapcsolva'}
          </span>
        </div>

        {b2LoadError && (
          <div role="alert" className="flex flex-wrap items-center justify-between gap-3 rounded-lg border border-amber-200 bg-amber-50 px-3 py-2 text-xs text-amber-900">
            <span>A B2-beállításokat nem sikerült betölteni. A mentés le van tiltva, amíg az aktuális beállítások nem ellenőrizhetők.</span>
            <button type="button" onClick={() => void loadB2Settings()} disabled={b2Loading || busy} className="rounded-md border border-amber-300 bg-white px-3 py-1.5 font-medium disabled:opacity-50">Újrapróbálás</button>
          </div>
        )}
        <form onSubmit={handleSaveB2Settings} className="space-y-4">
          <label className="flex items-center gap-2 text-sm font-medium text-slate-800">
            <input
              type="checkbox"
              checked={b2Form.enabled}
              onChange={(event) =>
                setB2Form((current) => ({ ...current, enabled: event.target.checked }))
              }
              disabled={busy || b2Loading}
              className="h-4 w-4 accent-emerald-700"
            />
            Backblaze B2 használata
          </label>

          <div className="grid grid-cols-1 gap-3 md:grid-cols-2">
            <label className="text-xs font-medium text-slate-700">
              Bucket neve
              <input
                type="text"
                required={b2Form.enabled}
                value={b2Form.bucket_name}
                onChange={(event) =>
                  setB2Form((current) => ({ ...current, bucket_name: event.target.value }))
                }
                disabled={busy || b2Loading}
                autoComplete="off"
                placeholder="pl. csaladfa-mentes"
                className="mt-1.5 w-full rounded-lg border border-slate-300 px-3 py-2 text-sm text-slate-900 disabled:bg-slate-50"
              />
            </label>
            <label className="text-xs font-medium text-slate-700">
              Mentési útvonal az objektumtárhelyen
              <input
                type="text"
                value={b2Form.prefix}
                onChange={(event) =>
                  setB2Form((current) => ({ ...current, prefix: event.target.value }))
                }
                disabled={busy || b2Loading}
                autoComplete="off"
                placeholder="csaladfa"
                className="mt-1.5 w-full rounded-lg border border-slate-300 px-3 py-2 text-sm text-slate-900 disabled:bg-slate-50"
              />
            </label>
            <label className="text-xs font-medium text-slate-700">
              Alkalmazáskulcs-azonosító
              <input
                type="text"
                required={b2Form.enabled}
                value={b2Form.key_id}
                onChange={(event) =>
                  setB2Form((current) => ({ ...current, key_id: event.target.value }))
                }
                disabled={busy || b2Loading}
                autoComplete="off"
                className="mt-1.5 w-full rounded-lg border border-slate-300 px-3 py-2 text-sm text-slate-900 disabled:bg-slate-50"
              />
            </label>
            <label className="text-xs font-medium text-slate-700">
              Alkalmazáskulcs
              <input
                type="password"
                required={
                  b2Form.enabled &&
                  (!b2Settings?.application_key_set || b2Form.key_id !== b2Settings.key_id)
                }
                value={b2Form.application_key}
                onChange={(event) =>
                  setB2Form((current) => ({ ...current, application_key: event.target.value }))
                }
                disabled={busy || b2Loading}
                autoComplete="new-password"
                placeholder={
                  b2Settings?.application_key_set
                    ? 'A kulcs biztonságosan el van mentve'
                    : 'B2 alkalmazáskulcs'
                }
                className="mt-1.5 w-full rounded-lg border border-slate-300 px-3 py-2 text-sm text-slate-900 disabled:bg-slate-50"
              />
            </label>
          </div>

          <div className="flex flex-wrap items-center gap-2">
            <button
              type="submit"
              disabled={busy || b2Loading || b2LoadError || !b2Settings}
              className="inline-flex items-center gap-2 rounded-lg bg-emerald-700 px-4 py-2 text-xs font-medium text-white hover:bg-emerald-800 disabled:opacity-50"
            >
              {busy ? <LoaderCircle className="h-4 w-4 animate-spin" /> : <KeyRound className="h-4 w-4" />}
              {b2Form.enabled ? 'Mentés és csatlakozás tesztelése' : 'Beállítások mentése'}
            </button>
            {b2Settings?.enabled && b2Settings.configured && !b2Settings.connected && (
              <button
                type="button"
                onClick={() => void handleTestB2Connection()}
                disabled={busy || b2Loading}
                className="inline-flex items-center gap-2 rounded-lg border border-slate-300 px-4 py-2 text-xs font-medium text-slate-700 hover:bg-slate-50 disabled:opacity-50"
              >
                <Link2 className="h-4 w-4" />
                Kapcsolat tesztelése
              </button>
            )}
            {(b2Settings?.configured || b2Settings?.application_key_set) && (
              <button
                type="button"
                onClick={() => setConfirmAction({ kind: 'disconnect_b2' })}
                disabled={busy || b2Loading}
                className="ml-auto rounded-lg px-3 py-2 text-xs font-medium text-red-700 hover:bg-red-50 disabled:opacity-50"
              >
                Kapcsolat eltávolítása
              </button>
            )}
          </div>

          <p className="flex items-start gap-2 text-xs leading-relaxed text-slate-500">
            <ShieldCheck className="mt-0.5 h-4 w-4 shrink-0 text-emerald-700" />
            Az alkalmazáskulcs az operációs rendszer hitelesítőadat-tárában marad; a beállításfájl
            nem tartalmazza. A biztonságos kapcsolathoz buckethez korlátozott kulcsot használj
            listFiles, readFiles és writeFiles jogosultsággal. A feltöltés HTTPS-en történik, de az
            alkalmazás nem titkosítja külön a mentési csomagot, ezért privát bucketet használj.
          </p>
        </form>

        {b2Form.enabled && b2Settings?.configured && b2Settings.connected && (
          <div className="space-y-3 border-t border-slate-100 pt-4">
            <div className="flex flex-wrap items-center justify-between gap-2">
              <h3 className="text-xs font-semibold text-slate-800">
                B2-ben tárolt mentések
              </h3>
              <div className="flex flex-wrap gap-2">
                <button
                  type="button"
                  onClick={() => void handleRefreshB2Backups()}
                  disabled={busy}
                  className="inline-flex items-center gap-1.5 rounded-lg border border-slate-300 px-3 py-2 text-xs font-medium text-slate-700 hover:bg-slate-50 disabled:opacity-50"
                >
                  <CloudDownload className="h-4 w-4" />
                  Mentések frissítése
                </button>
                <button
                  type="button"
                  onClick={() => void handleCreateB2Backup()}
                  disabled={busy}
                  className="inline-flex items-center gap-1.5 rounded-lg bg-emerald-700 px-3 py-2 text-xs font-medium text-white hover:bg-emerald-800 disabled:opacity-50"
                >
                  <CloudUpload className="h-4 w-4" />
                  Mentés a B2-be
                </button>
              </div>
            </div>
            {!b2BackupsLoaded ? (
              <p className="text-xs text-slate-500">A mentések betöltése még nem fejeződött be.</p>
            ) : b2Backups.length === 0 ? (
              <p className="text-xs text-slate-500">Még nincs mentés a megadott útvonalon.</p>
            ) : (
              <ul className="divide-y divide-slate-100 rounded-lg border border-slate-200">
                {b2Backups.map((backup) => (
                  <li
                    key={backup.file_name}
                    className="flex flex-wrap items-center justify-between gap-3 px-3 py-2.5"
                  >
                    <div className="min-w-0">
                      <p className="truncate text-xs font-medium text-slate-800">
                        {backup.file_name}
                      </p>
                      <p className="mt-0.5 text-[11px] text-slate-500">
                        {formatB2UploadTime(backup.uploaded_at)} · {formatB2Size(backup.size)}
                      </p>
                    </div>
                    <button
                      type="button"
                      onClick={() => setConfirmAction({ kind: 'restore_b2', backup })}
                      disabled={busy}
                      className="inline-flex shrink-0 items-center gap-1.5 rounded-lg border border-slate-300 px-3 py-1.5 text-xs font-medium text-slate-700 hover:bg-slate-50 disabled:opacity-50"
                    >
                      <CloudDownload className="h-3.5 w-3.5" />
                      Megnyitás
                    </button>
                  </li>
                ))}
              </ul>
            )}
          </div>
        )}
      </section>

      {/* GEDCOM átjárhatóság */}
      <div className="grid grid-cols-1 gap-4 md:grid-cols-2">
        <div className="space-y-3 rounded-xl border border-slate-200 bg-white p-5">
          <h2 className="text-sm font-semibold text-slate-900">Exportálás GEDCOM (.ged) formátumba</h2>
          <p className="text-xs leading-relaxed text-slate-600">
            GEDCOM 7.0 szabványú, UTF-8 kódolású <span className="font-mono">.ged</span> fájlt készít. A megőrizhető extra GEDCOM-adatok is bekerülnek az exportba.
          </p>
          <button
            type="button"
            disabled={busy}
            onClick={() => void handleExportGedcom()}
            title="Letölti a családfa szöveges adatait és forrásait szabványos .ged fájlként"
            className="inline-flex items-center gap-2 rounded-lg border border-slate-300 bg-white px-4 py-2 text-xs font-medium text-slate-700 hover:bg-slate-50 disabled:opacity-50 whitespace-nowrap"
          >
            <FileDown className="h-4 w-4 text-emerald-700" />
            Exportálás GEDCOM fájlba (.ged)
          </button>
        </div>

        <div className="space-y-3 rounded-xl border border-slate-200 bg-white p-5">
          <h2 className="text-sm font-semibold text-slate-900">Importálás GEDCOM (.ged) fájlból</h2>
          <p className="text-xs leading-relaxed text-slate-600">
            GEDCOM 7.0 és 5.5.1 fájlokból olvas be személyeket, családokat és forrásokat; a régi ANSI kódolású 5.5.1 fájlokat is kezeli. A betöltés után a Visszavonás gombbal visszaállíthatod az előző állapotot.
          </p>
          <label
            title="Szabványos GEDCOM (.ged) fájl kiválasztása és betöltése"
            className="inline-flex cursor-pointer items-center gap-2 rounded-lg border border-slate-300 bg-white px-4 py-2 text-xs font-medium text-slate-700 hover:bg-slate-50 whitespace-nowrap"
          >
            <FileUp className="h-4 w-4 text-emerald-700" />
            GEDCOM fájl megnyitása (.ged)
            <input
              type="file"
              accept=".ged,.gedcom"
              disabled={busy}
              onChange={handleGedcomSelect}
              className="hidden"
            />
          </label>
        </div>
      </div>

      {/* Családfa összegzés */}
      <div className="space-y-4 rounded-xl border border-slate-200 bg-white p-5">
        <div className="flex items-center justify-between gap-2">
          <h2 className="text-sm font-semibold text-slate-900">Aktív családfa adatai</h2>
          <span className="inline-flex items-center gap-1.5 text-xs text-emerald-800">
            <ShieldCheck className="h-3.5 w-3.5" />
            Helyi tárolás · SHA-256 védelem
          </span>
        </div>
        <dl className="grid grid-cols-2 gap-4 border-b border-slate-100 pb-4 text-sm sm:grid-cols-4">
          <div>
            <dt className="text-xs text-slate-500">Személyek</dt>
            <dd className="mt-0.5 font-semibold text-slate-900 tabular-nums">
              {meta.person_count} fő
            </dd>
          </div>
          <div>
            <dt className="text-xs text-slate-500">Párkapcsolatok</dt>
            <dd className="mt-0.5 font-semibold text-slate-900 tabular-nums">
              {meta.union_count} db
            </dd>
          </div>
          <div>
            <dt className="text-xs text-slate-500">Szülő–gyermek ágak</dt>
            <dd className="mt-0.5 font-semibold text-slate-900 tabular-nums">
              {meta.relation_count} db
            </dd>
          </div>
          <div>
            <dt className="text-xs text-slate-500">Utolsó mentés</dt>
            <dd className="mt-0.5 text-xs font-medium text-slate-800 tabular-nums">
              {formatTimestampHu(meta.updated_at)}
            </dd>
          </div>
        </dl>

        <form onSubmit={handleRename} className="flex flex-wrap items-end gap-3">
          <div className="min-w-[220px] flex-1">
            <label className="block text-xs font-medium text-slate-700" htmlFor="tree-name-input">
              Családfa megnevezése
            </label>
            <input
              id="tree-name-input"
              type="text"
              required
              title="Add meg a családfa nevét (ez jelenik meg a fejlécben és a mentett fájl nevében is)"
              value={treeName}
              onChange={(e) => setTreeName(e.target.value)}
              className="mt-1 w-full rounded-lg border border-slate-300 px-3 py-2 text-sm text-slate-900 focus:border-emerald-700 focus:outline-none"
            />
          </div>
          <button
            type="submit"
            title="A családfa új nevének elmentése"
            disabled={busy}
            className="rounded-lg bg-slate-900 px-4 py-2 text-xs font-medium text-white hover:bg-slate-800 disabled:opacity-50"
          >
            Név mentése
          </button>
        </form>

        <div className="flex flex-wrap items-center gap-3 border-t border-slate-100 pt-4">
          <button
            type="button"
            title="Betölti a több házasságot és féltestvéreket bemutató magyar mintacsaládfát"
            disabled={busy}
            onClick={() => {
              if (meta.person_count > 0) {
                setConfirmAction({ kind: 'seed' });
              } else {
                void runDirectReset('seed');
              }
            }}
            className="inline-flex items-center gap-2 rounded-lg border border-slate-300 bg-white px-3.5 py-2 text-xs font-medium text-slate-700 hover:bg-slate-50 disabled:opacity-50"
          >
            <Sparkles className="h-3.5 w-3.5" />
            Minta családfa betöltése (Kovács–Nagy)
          </button>
          <button
            type="button"
            title="Létrehoz egy teljesen üres, új családfát"
            disabled={busy}
            onClick={() => {
              if (meta.person_count > 0) {
                setConfirmAction({ kind: 'new' });
              } else {
                void runDirectReset('new');
              }
            }}
            className="inline-flex items-center gap-2 rounded-lg border border-slate-300 bg-white px-3.5 py-2 text-xs font-medium text-slate-700 hover:bg-slate-50 disabled:opacity-50"
          >
            <FilePlus2 className="h-3.5 w-3.5" />
            Új üres családfa kezdése
          </button>
        </div>
      </div>

      {confirmAction && (
        <ConfirmDialog
          busy={busy}
          destructive={false}
          title={
            confirmAction.kind === 'seed'
              ? 'Minta családfa betöltése'
              : confirmAction.kind === 'new'
                ? 'Új üres családfa kezdése'
                : confirmAction.kind === 'import_gedcom'
                  ? 'GEDCOM (.ged) fájl betöltése'
                  : confirmAction.kind === 'restore_b2'
                    ? 'B2-mentés megnyitása'
                    : 'B2-kapcsolat eltávolítása'
          }
          description={
            confirmAction.kind === 'import_gedcom'
              ? `A kiválasztott fájl (${confirmAction.file.name}) betöltésével a jelenlegi családfa tartalma lecserélődik. Ha szeretnéd megőrizni a mostani képeket és adatokat, előtte mentsd el .ftree fájlba (a Visszavonás gombbal is visszaléphetsz).`
              : confirmAction.kind === 'restore_b2'
                ? `A kiválasztott mentés (${confirmAction.backup.file_name}) lecseréli a jelenleg megnyitott családfát. Ha meg szeretnéd őrizni a mostani munkádat, előtte mentsd el.`
                : confirmAction.kind === 'disconnect_b2'
                  ? 'A B2 alkalmazáskulcs törlődik az operációs rendszer hitelesítőadat-tárából. A Backblaze-ben tárolt mentések nem törlődnek.'
                  : 'A jelenleg megnyitott családfa adatai lecserélődnek. Ha meg szeretnéd őrizni a mostani munkádat, előtte mentsd el .ftree fájlba.'
          }
          confirmLabel={confirmAction.kind === 'disconnect_b2' ? 'Kapcsolat eltávolítása' : 'Igen, folytatom'}
          cancelLabel="Mégse"
          onCancel={() => setConfirmAction(null)}
          onConfirm={executeResetConfirm}
        />
      )}
    </div>
  );
}
