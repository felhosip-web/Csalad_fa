import { useCallback, useEffect, useRef, useState } from 'react';
import { AlertTriangle, Archive, RefreshCw, RotateCcw } from 'lucide-react';
import { familyApi } from '../api/client';
import { GENDER_LABELS, type QuarantinedTrashItem, type TrashItem } from '../types/family';
import { formatCardYears, formatTimestampHu, getInitials } from '../utils/hungarian';

function formatDiagnosticValue(value: unknown): string {
  if (typeof value === 'string') return value || '—';
  if (typeof value === 'number' || typeof value === 'boolean') return String(value);
  if (value === null || value === undefined) return 'Ismeretlen';
  try {
    const serialized = JSON.stringify(value);
    const text = serialized ?? '[nem megjeleníthető érték]';
    return text.length > 500 ? `${text.slice(0, 497)}…` : text;
  } catch {
    return '[nem megjeleníthető érték]';
  }
}

interface TrashPanelProps {
  workspaceRevision: string;
  onRestored: (personId: string, message: string) => Promise<void>;
  onError: (err: unknown, options?: { title?: string; fallbackMessage?: string }) => void;
}

export function TrashPanel({ workspaceRevision, onRestored, onError }: TrashPanelProps) {
  const [items, setItems] = useState<TrashItem[]>([]);
  const [quarantined, setQuarantined] = useState<QuarantinedTrashItem[]>([]);
  const [loading, setLoading] = useState(true);
  const [refreshing, setRefreshing] = useState(false);
  const [restoringId, setRestoringId] = useState<string | null>(null);
  const [expandedId, setExpandedId] = useState<string | null>(null);
  const [confirmId, setConfirmId] = useState<string | null>(null);
  const [purgeConfirmId, setPurgeConfirmId] = useState<string | null>(null);
  const [confirmPurgeAll, setConfirmPurgeAll] = useState(false);
  const [purging, setPurging] = useState(false);
  const [trashRevision, setTrashRevision] = useState<number | null>(null);
  const [loadError, setLoadError] = useState<string | null>(null);
  const loadRequestSeqRef = useRef(0);

  const loadTrash = useCallback(async (quiet = false) => {
    const requestId = ++loadRequestSeqRef.current;
    if (quiet) setRefreshing(true);
    else setLoading(true);
    setLoadError(null);
    try {
      const [trashResponse, quarantineResponse] = await Promise.all([
        familyApi.listTrash(),
        familyApi.listQuarantinedTrash(),
      ]);
      if (requestId !== loadRequestSeqRef.current) return;
      setItems(trashResponse.items);
      setTrashRevision(trashResponse.revision);
      setQuarantined(quarantineResponse.items);
    } catch (err) {
      if (requestId !== loadRequestSeqRef.current) return;
      setLoadError(err instanceof Error ? err.message : 'A Lomtár betöltése nem sikerült.');
      onError(err, { title: 'Lomtár betöltési hiba', fallbackMessage: 'Nem sikerült betölteni a Lomtár tartalmát.' });
    } finally {
      if (requestId === loadRequestSeqRef.current) {
        setLoading(false);
        setRefreshing(false);
      }
    }
  }, [onError]);

  useEffect(() => {
    void loadTrash();
  }, [loadTrash, workspaceRevision]);

  async function handleRestore(item: TrashItem) {
    if (confirmId !== item.trash_item_id || restoringId) return;
    setRestoringId(item.trash_item_id);
    ++loadRequestSeqRef.current;
    setRefreshing(false);
    try {
      const result = await familyApi.restoreTrashItem(item.trash_item_id);
      ++loadRequestSeqRef.current;
      setItems((current) => current.filter((entry) => entry.trash_item_id !== item.trash_item_id));
      setExpandedId(null);
      setConfirmId(null);
      await onRestored(result.restored_person_id, `Visszaállítva a Lomtárból: ${item.payload.person.full_name}`);
    } catch (err) {
      onError(err, { title: 'Visszaállítási hiba', fallbackMessage: 'A személy visszaállítása nem sikerült. A Lomtár-bejegyzés megmaradt.' });
      await loadTrash(true);
    } finally {
      setRestoringId(null);
    }
  }

  async function handlePurge(item: TrashItem) {
    if (purgeConfirmId !== item.trash_item_id || trashRevision === null || purging) return;
    setPurging(true);
    ++loadRequestSeqRef.current;
    try {
      await familyApi.permanentlyDeleteTrashItem(item.trash_item_id, trashRevision);
      setPurgeConfirmId(null);
      await loadTrash(true);
    } catch (err) {
      onError(err, { title: 'Végleges törlési hiba', fallbackMessage: 'A törlés nem sikerült. Frissítsd a Lomtárat, és ellenőrizd az állapotot.' });
      await loadTrash(true);
    } finally { setPurging(false); }
  }

  async function handlePurgeAll() {
    if (!confirmPurgeAll || trashRevision === null || purging) return;
    setPurging(true);
    ++loadRequestSeqRef.current;
    try {
      await familyApi.permanentlyDeleteAllTrash(trashRevision);
      setConfirmPurgeAll(false);
      await loadTrash(true);
    } catch (err) {
      onError(err, { title: 'Lomtárürítési hiba', fallbackMessage: 'Az ürítés nem sikerült. Frissítsd a Lomtárat, és ellenőrizd az állapotot.' });
      await loadTrash(true);
    } finally { setPurging(false); }
  }

  return (
    <section className="space-y-5">
      <div className="flex flex-wrap items-center justify-between gap-3">
        <div>
          <h1 className="flex items-center gap-2 text-xl font-semibold text-slate-900">
            <Archive className="h-5 w-5 text-slate-600" />
            Lomtár
          </h1>
          <p className="mt-1 text-sm text-slate-600">
            A törölt személyek és a megőrzött kapcsolataik innen állíthatók vissza.
          </p>
        </div>
        <div className="flex flex-wrap gap-2">
        {items.length > 0 && <button type="button" onClick={() => setConfirmPurgeAll(true)} disabled={purging || Boolean(restoringId)} className="rounded-lg border border-rose-300 px-3 py-2 text-sm font-medium text-rose-700 hover:bg-rose-50 disabled:opacity-50">Lomtár ürítése</button>}
        <button
          type="button"
          onClick={() => void loadTrash(true)}
          disabled={refreshing || loading || Boolean(restoringId) || purging}
          className="inline-flex items-center gap-2 rounded-lg border border-slate-300 bg-white px-3 py-2 text-sm font-medium text-slate-700 hover:bg-slate-50 disabled:opacity-50"
        >
          <RefreshCw className={`h-4 w-4 ${refreshing ? 'animate-spin' : ''}`} />
          Frissítés
        </button>
        </div>
      </div>
      {confirmPurgeAll && <div role="alertdialog" aria-modal="true" className="rounded-lg border border-rose-300 bg-rose-50 p-4">
        <p className="font-semibold text-rose-900">Véglegesen törlöd a Lomtár összes normál bejegyzését?</p>
        <p className="mt-1 text-sm text-rose-800">A művelet nem vonható vissza. A karanténbejegyzések érintetlenek maradnak.</p>
        <div className="mt-3 flex gap-2"><button type="button" disabled={purging} onClick={() => void handlePurgeAll()} className="rounded-lg bg-rose-700 px-3 py-2 text-sm text-white disabled:opacity-50">{purging ? 'Törlés…' : 'Igen, ürítés'}</button><button type="button" disabled={purging} onClick={() => setConfirmPurgeAll(false)} className="rounded-lg border border-slate-300 bg-white px-3 py-2 text-sm">Mégse</button></div>
      </div>}

      {loadError && (
        <div role="alert" className="rounded-lg border border-rose-200 bg-rose-50 p-3 text-sm text-rose-800">
          {loadError}
        </div>
      )}

      {loading ? (
        <div className="rounded-xl border border-slate-200 bg-white p-8 text-center text-sm text-slate-500">
          Lomtár betöltése…
        </div>
      ) : items.length === 0 ? (
        <div className="rounded-xl border border-dashed border-slate-300 bg-white p-10 text-center">
          <Archive className="mx-auto h-8 w-8 text-slate-400" />
          <p className="mt-3 font-medium text-slate-800">A Lomtár üres.</p>
          <p className="mt-1 text-sm text-slate-500">A később törölt személyek itt jelennek majd meg.</p>
        </div>
      ) : (
        <div className="overflow-hidden rounded-xl border border-slate-200 bg-white">
          <div className="border-b border-slate-200 px-4 py-3 text-xs font-medium text-slate-500">
            {items.length} visszaállítható bejegyzés
          </div>
          <ul className="divide-y divide-slate-100">
            {items.map((item) => {
              const person = item.payload.person;
              const expanded = expandedId === item.trash_item_id;
              const confirming = confirmId === item.trash_item_id;
              return (
                <li key={item.trash_item_id} className="p-4">
                  <div className="flex flex-col gap-3 sm:flex-row sm:items-center">
                    <div className="flex min-w-0 flex-1 items-center gap-3">
                      {person.avatar_path ? (
                        <img
                          src={`/${person.avatar_path}?v=${encodeURIComponent(person.updated_at || '')}`}
                          alt={person.full_name}
                          referrerPolicy="no-referrer"
                          className="h-11 w-11 shrink-0 rounded-full border border-slate-200 object-cover"
                        />
                      ) : (
                        <div className="flex h-11 w-11 shrink-0 items-center justify-center rounded-full bg-slate-100 text-sm font-semibold text-slate-700">
                          {getInitials(person.full_name)}
                        </div>
                      )}
                      <div className="min-w-0">
                        <p className="truncate font-medium text-slate-900">{person.full_name}</p>
                        <p className="mt-0.5 text-xs text-slate-500">
                          {GENDER_LABELS[person.gender]} · {formatCardYears(person)}
                        </p>
                        <p className="mt-1 text-xs text-slate-500">
                          Lomtárba helyezve: {formatTimestampHu(item.deleted_at || item.prepared_at || '')}
                        </p>
                      </div>
                    </div>
                    <div className="flex flex-wrap items-center gap-2 sm:justify-end">
                      <button
                        type="button"
                        onClick={() => setExpandedId(expanded ? null : item.trash_item_id)}
                        aria-expanded={expanded}
                        className="rounded-lg border border-slate-300 px-3 py-2 text-xs font-medium text-slate-700 hover:bg-slate-50"
                      >
                        {expanded ? 'Részletek bezárása' : 'Részletek'}
                      </button>
                      <button type="button" onClick={() => setPurgeConfirmId(purgeConfirmId === item.trash_item_id ? null : item.trash_item_id)} disabled={purging || Boolean(restoringId)} className="rounded-lg border border-rose-300 px-3 py-2 text-xs font-medium text-rose-700 hover:bg-rose-50 disabled:opacity-50">Végleges törlés</button>
                      <button
                        type="button"
                        onClick={() => setConfirmId(confirming ? null : item.trash_item_id)}
                        disabled={Boolean(restoringId)}
                        className="inline-flex items-center gap-1.5 rounded-lg bg-emerald-700 px-3 py-2 text-xs font-medium text-white hover:bg-emerald-800 disabled:opacity-50"
                      >
                        <RotateCcw className="h-3.5 w-3.5" />
                        Visszaállítás
                      </button>
                    </div>
                  </div>

                  {purgeConfirmId === item.trash_item_id && <div role="alertdialog" aria-modal="true" className="mt-3 rounded-lg border border-rose-300 bg-rose-50 p-3">
                    <p className="text-sm font-semibold text-rose-900">Véglegesen törlöd {person.full_name} adatait?</p><p className="mt-1 text-xs text-rose-800">A művelet nem vonható vissza, és az Undo-előzmény is érvényét veszti.</p>
                    <div className="mt-3 flex gap-2"><button type="button" disabled={purging} onClick={() => void handlePurge(item)} className="rounded-lg bg-rose-700 px-3 py-2 text-xs text-white disabled:opacity-50">{purging ? 'Törlés…' : 'Igen, végleg törlöm'}</button><button type="button" disabled={purging} onClick={() => setPurgeConfirmId(null)} className="rounded-lg border border-slate-300 bg-white px-3 py-2 text-xs">Mégse</button></div>
                  </div>}
                  {confirming && (
                    <div className="mt-3 rounded-lg border border-amber-200 bg-amber-50 p-3">
                      <p className="text-sm font-medium text-amber-950">
                        Visszaállítod {person.full_name} személyt és a megőrzött kapcsolatait?
                      </p>
                      <p className="mt-1 text-xs text-amber-800">
                        Ha azóta valamelyik kapcsolódó adat megváltozott, a háttérprogram ütközés miatt megtagadhatja a visszaállítást.
                      </p>
                      <div className="mt-3 flex flex-wrap gap-2">
                        <button
                          type="button"
                          onClick={() => void handleRestore(item)}
                          disabled={Boolean(restoringId)}
                          className="rounded-lg bg-emerald-700 px-3 py-2 text-xs font-medium text-white hover:bg-emerald-800 disabled:opacity-50"
                        >
                          {restoringId === item.trash_item_id ? 'Visszaállítás…' : 'Igen, visszaállítom'}
                        </button>
                        <button
                          type="button"
                          onClick={() => setConfirmId(null)}
                          disabled={Boolean(restoringId)}
                          className="rounded-lg border border-slate-300 bg-white px-3 py-2 text-xs font-medium text-slate-700"
                        >
                          Mégse
                        </button>
                      </div>
                    </div>
                  )}

                  {expanded && (
                    <div className="mt-3 grid gap-3 rounded-lg bg-slate-50 p-3 text-sm sm:grid-cols-2">
                      <div>
                        <p className="text-xs font-medium text-slate-500">Születési név</p>
                        <p className="mt-1 text-slate-800">{person.birth_name || '—'}</p>
                      </div>
                      <div>
                        <p className="text-xs font-medium text-slate-500">Születési dátum</p>
                        <p className="mt-1 text-slate-800">{person.birth_date || '—'}</p>
                      </div>
                      <div>
                        <p className="text-xs font-medium text-slate-500">Halálozási dátum</p>
                        <p className="mt-1 text-slate-800">{person.death_date || '—'}</p>
                      </div>
                      <div>
                        <p className="text-xs font-medium text-slate-500">Megőrzött kapcsolatok</p>
                        <p className="mt-1 text-slate-800">
                          {(item.payload.unions_before || []).length} párkapcsolat · {(item.payload.relations || []).length} szülő–gyermek kapcsolat · {(item.payload.person_sources || []).length} forráshivatkozás
                        </p>
                      </div>
                      {person.notes && (
                        <div className="sm:col-span-2">
                          <p className="text-xs font-medium text-slate-500">Megjegyzés</p>
                          <p className="mt-1 whitespace-pre-wrap text-slate-800">{person.notes}</p>
                        </div>
                      )}
                    </div>
                  )}
                </li>
              );
            })}
          </ul>
        </div>
      )}

      {quarantined.length > 0 && (
        <section className="rounded-xl border border-amber-200 bg-amber-50/50 p-4">
          <h2 className="flex items-center gap-2 font-semibold text-amber-950">
            <AlertTriangle className="h-4 w-4" />
            Karantén – kézi ellenőrzést igényel
          </h2>
          <p className="mt-1 text-xs text-amber-800">
            Ezek a bejegyzések adatintegritási okból nem állíthatók vissza ebből a nézetből. Az eredeti adatok megőrzése érdekében itt csak diagnosztikai információ látható.
          </p>
          <ul className="mt-3 divide-y divide-amber-200">
            {quarantined.map((item) => (
              <li key={item.trash_item_id} className="py-2 text-sm">
                <p className="font-medium text-amber-950">Személyazonosító: {formatDiagnosticValue(item.person_id)}</p>
                <p className="mt-0.5 text-xs text-amber-800">{formatDiagnosticValue(item.reason)}</p>
                <p className="mt-0.5 text-xs text-amber-700">
                  Karanténba helyezve: {formatTimestampHu(item.quarantined_at || '')}
                </p>
              </li>
            ))}
          </ul>
        </section>
      )}
    </section>
  );
}
