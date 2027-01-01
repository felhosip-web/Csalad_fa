import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { Check, LocateFixed, Pencil, Plus, Search, Settings, Undo2 } from 'lucide-react';
import { familyApi } from './api/client';
import { ConfirmDialog } from './components/ConfirmDialog';
import { ErrorModal } from './components/ErrorModal';
import { FamilyTreeCanvas } from './components/FamilyTreeCanvas';
import { FamilyTreePrintDialog } from './components/FamilyTreePrintDialog';
import { Footer, type BackendVersionState } from './components/Footer';
import { PackagePanel } from './components/PackagePanel';
import { PersonEditorDrawer } from './components/PersonEditorDrawer';
import { QuickAddModal, type QuickAddMode } from './components/QuickAddModal';
import { TrashPanel } from './components/TrashPanel';
import { GenerationSettingsDialog } from './components/GenerationSettingsDialog';
import type { AppErrorInfo, PersonBundle, TreeSnapshot } from './types/family';
import { GENDER_LABELS } from './types/family';
import { formatCardYears, getInitials, toAppErrorInfo } from './utils/hungarian';
import { computeRelativeGenerations } from './utils/generations';

type TabView = 'tree' | 'list' | 'trash' | 'package';

type PendingNavigation =
  | { kind: 'tab'; tab: TabView }
  | { kind: 'select'; personId: string | null; openDrawer: boolean; focusTree: boolean };

function isEditableTarget(target: EventTarget | null): boolean {
  if (!(target instanceof HTMLElement)) return false;
  const tag = target.tagName;
  if (tag === 'INPUT' || tag === 'TEXTAREA' || tag === 'SELECT') return true;
  if (target.isContentEditable) return true;
  return Boolean(target.closest('[contenteditable="true"]'));
}

function readPreference(key: string): string | null {
  try {
    return window.localStorage.getItem(key);
  } catch {
    return null;
  }
}

function writePreference(key: string, value: string): void {
  try {
    window.localStorage.setItem(key, value);
  } catch {
    // Display preferences are optional; keep the in-memory state when storage is unavailable.
  }
}

function removePreference(key: string): void {
  try {
    window.localStorage.removeItem(key);
  } catch {
    // A failed preference cleanup must not interrupt family-tree operations.
  }
}

export default function App() {
  const [tab, setTab] = useState<TabView>('tree');
  const [snapshot, setSnapshot] = useState<TreeSnapshot | null>(null);
  const [allPersons, setAllPersons] = useState<TreeSnapshot['persons']>([]);
  const [search, setSearch] = useState('');
  const [selectedId, setSelectedId] = useState<string | null>(null);
  const [settingsOpen, setSettingsOpen] = useState(false);
  const [referencePersonId, setReferencePersonId] = useState<string | null>(() => readPreference('csaladfa:g0-person'));
  const [showGenerationBands, setShowGenerationBands] = useState(() => readPreference('csaladfa:generation-bands') !== 'false');
  const [showBirthGenerationLabels, setShowBirthGenerationLabels] = useState(() => readPreference('csaladfa:birth-generation-labels') !== 'false');
  const [editorOpen, setEditorOpen] = useState(false);
  const [editorDirty, setEditorDirty] = useState(false);
  const [pendingNav, setPendingNav] = useState<PendingNavigation | null>(null);
  const [bundle, setBundle] = useState<PersonBundle | null>(null);
  const [loading, setLoading] = useState(true);
  const [undoBusy, setUndoBusy] = useState(false);
  const [modalError, setModalError] = useState<AppErrorInfo | null>(null);
  const [toast, setToast] = useState<string | null>(null);
  const [quickAdd, setQuickAdd] = useState<QuickAddMode | null>(null);
  const [printDialogOpen, setPrintDialogOpen] = useState(false);
  const [focusTrigger, setFocusTrigger] = useState<{ personId: string; seq: number } | null>(null);
  const [backendVersionState, setBackendVersionState] = useState<BackendVersionState>({
    status: 'loading',
  });
  const relativeGenerations = useMemo(
    () => computeRelativeGenerations(allPersons, snapshot?.parent_child ?? [], snapshot?.unions ?? [], referencePersonId),
    [allPersons, snapshot?.parent_child, snapshot?.unions, referencePersonId],
  );

  useEffect(() => {
    writePreference('csaladfa:generation-bands', String(showGenerationBands));
  }, [showGenerationBands]);

  useEffect(() => {
    writePreference('csaladfa:birth-generation-labels', String(showBirthGenerationLabels));
  }, [showBirthGenerationLabels]);

  useEffect(() => {
    if (!snapshot || search.trim()) return;
    const valid = allPersons.some((person) => person.id === referencePersonId);
    if (!valid) {
      const fallback = selectedId && allPersons.some((person) => person.id === selectedId)
        ? selectedId
        : allPersons[0]?.id ?? null;
      setReferencePersonId(fallback);
    }
  }, [snapshot, allPersons, search, selectedId, referencePersonId]);

  useEffect(() => {
    if (referencePersonId) writePreference('csaladfa:g0-person', referencePersonId);
    else removePreference('csaladfa:g0-person');
  }, [referencePersonId]);

  const focusSeqRef = useRef(0);
  const snapshotRequestSeqRef = useRef(0);
  const snapshotCommitSeqRef = useRef(0);
  const personSelectionSeqRef = useRef(0);
  const editorVisibilitySeqRef = useRef(0);
  const editorDirtyRef = useRef(false);
  const listEditorRef = useRef<HTMLElement | null>(null);

  const handleEditorDirtyChange = useCallback((dirty: boolean) => {
    editorDirtyRef.current = dirty;
    setEditorDirty(dirty);
  }, []);

  const showToast = useCallback((message: string) => {
    setToast(message);
  }, []);

  const closeSettings = useCallback(() => {
    setSettingsOpen(false);
  }, []);

  const showError = useCallback(
    (
      err: unknown,
      options?: {
        title?: string;
        fallbackMessage?: string;
        onRetry?: () => void | Promise<void>;
      },
    ) => {
      setModalError(toAppErrorInfo(err, options));
    },
    [],
  );

  useEffect(() => {
    if (!toast) return;
    const t = setTimeout(() => setToast(null), 4000);
    return () => clearTimeout(t);
  }, [toast]);

  useEffect(() => {
    function isIgnorableNoise(message: string): boolean {
      const lower = message.toLowerCase();
      return (
        lower.includes('resizeobserver loop') ||
        lower.includes('websocket') ||
        lower.includes('vite')
      );
    }

    function onUnhandledRejection(event: PromiseRejectionEvent) {
      const reasonMsg =
        event.reason instanceof Error
          ? event.reason.message
          : typeof event.reason === 'string'
            ? event.reason
            : '';
      if (isIgnorableNoise(reasonMsg)) return;
      event.preventDefault();
      console.error('Kezeletlen aszinkron hiba:', event.reason);
      showError(event.reason, {
        title: 'Váratlan hiba történt',
        fallbackMessage: 'A háttérművelet közben váratlan hiba lépett fel.',
      });
    }

    function onWindowError(event: ErrorEvent) {
      if (isIgnorableNoise(event.message || '')) return;
      console.error('Váratlan felületi hiba:', event.error || event.message);
      showError(event.error || event.message, {
        title: 'Váratlan felületi hiba',
        fallbackMessage: 'A felület működése közben váratlan hiba történt.',
      });
    }

    window.addEventListener('unhandledrejection', onUnhandledRejection);
    window.addEventListener('error', onWindowError);
    return () => {
      window.removeEventListener('unhandledrejection', onUnhandledRejection);
      window.removeEventListener('error', onWindowError);
    };
  }, [showError]);

  const loadBackendVersion = useCallback(async () => {
    setBackendVersionState((prev) =>
      prev.status === 'ready' ? prev : { status: 'loading' },
    );
    try {
      const ver = await familyApi.version();
      if (ver.api_contract_version !== __API_CONTRACT_VERSION__) {
        setBackendVersionState({ status: 'unavailable' });
        return;
      }
      setBackendVersionState({
        status: 'ready',
        version: ver.backend_version,
        schemaVersion: ver.schema_version,
      });
    } catch {
      setBackendVersionState({ status: 'unavailable' });
    }
  }, []);

  const loadSnapshot = useCallback(
    async (preferPersonId?: string, feedbackMessage?: string, query = search, preserveEditorDraft = false) => {
      const requestId = ++snapshotRequestSeqRef.current;
      let versionCheckComplete = false;
      try {
        setModalError(null);
        // Fail closed: never read or mutate a workspace until the running
        // backend confirms the API contract expected by this frontend build.
        const ver = await familyApi.version();
        versionCheckComplete = true;
        if (requestId !== snapshotRequestSeqRef.current) return;
        if (ver.api_contract_version !== __API_CONTRACT_VERSION__) {
          setBackendVersionState({ status: 'unavailable' });
          showError(
            new Error(
              `Nem kompatibilis háttérprogram. A felület API-szerződése: v${__API_CONTRACT_VERSION__}, a háttérprogramé: v${String(ver.api_contract_version)}. Frissítsd a felületet és a háttérprogramot azonos kiadásra.`,
            ),
            { title: 'Nem kompatibilis háttérprogram' },
          );
          return;
        }
        setBackendVersionState({
          status: 'ready',
          version: ver.backend_version,
          schemaVersion: ver.schema_version,
        });
        const [snap, fullSnap] = await Promise.all([
          familyApi.getTree(query),
          query.trim() ? familyApi.getTree('').catch(() => null) : Promise.resolve(null),
        ]);
        if (requestId !== snapshotRequestSeqRef.current) return;

        setSnapshot(snap);
        snapshotCommitSeqRef.current += 1;
        if (!query.trim()) setAllPersons(snap.persons);
        else if (fullSnap) setAllPersons(fullSnap.persons);

        // Slot-only refreshes intentionally update only the tree snapshot.
        // Ordinary refreshes also reload the selected person's non-form data
        // (sources and relationship collections), even while their form is dirty.
        if (!preserveEditorDraft) {
          const peopleForSelection = fullSnap?.persons ?? (query.trim() ? allPersons : snap.persons);
          const draftIsDirty = editorDirtyRef.current;
          const candidateId = draftIsDirty
            ? selectedId && peopleForSelection.some((person) => person.id === selectedId)
              ? selectedId
              : null
            : preferPersonId && peopleForSelection.some((person) => person.id === preferPersonId)
              ? preferPersonId
              : selectedId && peopleForSelection.some((person) => person.id === selectedId)
                ? selectedId
                : snap.persons[0]?.id ?? null;

          if (candidateId) {
            const personBundle = await familyApi.getPersonBundle(candidateId);
            if (requestId !== snapshotRequestSeqRef.current) return;
            if (editorDirtyRef.current) {
              // Keep the existing person object stable so PersonEditorDrawer
              // does not reset unsaved form fields when only bundle data changes.
              setBundle((current) =>
                current?.person.id === candidateId
                  ? { ...personBundle, person: current.person }
                  : current ?? personBundle,
              );
            } else {
              setSelectedId(candidateId);
              setBundle(personBundle);
            }
          } else if (!editorDirtyRef.current) {
            setSelectedId(null);
            setBundle(null);
            setEditorOpen(false);
          }
        }

        if (feedbackMessage) showToast(feedbackMessage);
      } catch (err) {
        if (requestId !== snapshotRequestSeqRef.current) return;
        if (!versionCheckComplete) setBackendVersionState({ status: 'unavailable' });
        showError(err, {
          title: versionCheckComplete ? 'Betöltési hiba' : 'Háttérprogram-verzió nem ellenőrizhető',
          onRetry: () => loadSnapshot(preferPersonId, feedbackMessage, query, preserveEditorDraft),
        });
      } finally {
        if (requestId === snapshotRequestSeqRef.current) setLoading(false);
      }
    },
    [allPersons, search, selectedId, showError, showToast],
  );

  useEffect(() => {
    void loadSnapshot();
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  const performSelectPerson = useCallback(
    async (personId: string | null, openDrawer = false, focusTree = false) => {
      const requestId = ++personSelectionSeqRef.current;
      // Roll back only to the person whose bundle is actually displayed.
      // selectedId may already belong to an earlier, still-pending request.
      const previousBundle = bundle;
      const previousPersonId = previousBundle?.person.id ?? null;
      const previousEditorOpen = editorOpen;
      const snapshotSeqAtSelection = snapshotCommitSeqRef.current;
      if (personId === null) {
        editorVisibilitySeqRef.current += 1;
        setSelectedId(null);
        setBundle(null);
        setEditorOpen(false);
        handleEditorDirtyChange(false);
        return;
      }
      if (openDrawer) {
        editorVisibilitySeqRef.current += 1;
        setEditorOpen(true);
      }
      const visibilityRequestId = editorVisibilitySeqRef.current;
      setSelectedId(personId);
      if (focusTree) {
        setTab('tree');
        focusSeqRef.current += 1;
        setFocusTrigger({ personId, seq: focusSeqRef.current });
      }
      try {
        const personBundle = await familyApi.getPersonBundle(personId);
        if (requestId !== personSelectionSeqRef.current) return;
        setBundle(personBundle);
      } catch (err) {
        if (requestId !== personSelectionSeqRef.current) return;
        // A successful workspace refresh owns newer bundle data. In that
        // case restore only the visible selection; never reinstall the
        // pre-refresh bundle captured when this request started.
        if (snapshotCommitSeqRef.current === snapshotSeqAtSelection) {
          setSelectedId(previousPersonId);
          setBundle(previousBundle);
        } else {
          setSelectedId((current) =>
            current === personId ? previousPersonId : current,
          );
        }
        // A user-initiated close while the request was pending owns the
        // drawer state and must not be undone by this failed request.
        if (editorVisibilitySeqRef.current === visibilityRequestId) {
          setEditorOpen(previousEditorOpen);
        }
        showError(err, { title: 'Adatlap betöltési hiba' });
      }
    },
    [bundle, editorOpen, selectedId, showError],
  );

  const requestSelectPerson = useCallback(
    (personId: string | null, openDrawer = false, focusTree = false) => {
      if (personId === selectedId && !focusTree && !openDrawer) return;
      if (editorDirty && personId !== selectedId && (editorOpen || tab === 'list')) {
        setPendingNav({ kind: 'select', personId, openDrawer, focusTree });
        return;
      }
      void performSelectPerson(personId, openDrawer, focusTree);
    },
    [editorDirty, editorOpen, performSelectPerson, selectedId, tab],
  );

  const requestSwitchTab = useCallback(
    (nextTab: TabView) => {
      if (nextTab === tab) return;
      if (editorDirty && (editorOpen || tab === 'list')) {
        setPendingNav({ kind: 'tab', tab: nextTab });
        return;
      }
      setTab(nextTab);
    },
    [editorDirty, editorOpen, tab],
  );

  async function handleSearchChange(val: string) {
    setSearch(val);
    await loadSnapshot(selectedId ?? undefined, undefined, val);
  }

  const handleUndo = useCallback(async () => {
    setUndoBusy(true);
    setModalError(null);
    try {
      const res = await familyApi.undo();
      handleEditorDirtyChange(false);
      await loadSnapshot(selectedId ?? undefined, `Visszavonva: ${res.undone_label}`);
    } catch (err) {
      showError(err, {
        title: 'Visszavonási hiba',
        onRetry: () => handleUndo(),
      });
    } finally {
      setUndoBusy(false);
    }
  }, [loadSnapshot, selectedId, showError]);

  useEffect(() => {
    function handleKeyDown(e: KeyboardEvent) {
      const isUndoCombo =
        (e.ctrlKey || e.metaKey) &&
        !e.shiftKey &&
        !e.altKey &&
        e.key.toLowerCase() === 'z';
      if (!isUndoCombo) return;
      if (quickAdd || pendingNav || modalError || settingsOpen || printDialogOpen) return;
      if (isEditableTarget(e.target)) return;
      if (!snapshot?.undo?.can_undo || undoBusy) return;

      e.preventDefault();
      void handleUndo();
    }
    window.addEventListener('keydown', handleKeyDown);
    return () => window.removeEventListener('keydown', handleKeyDown);
  }, [handleUndo, modalError, pendingNav, printDialogOpen, quickAdd, settingsOpen, snapshot?.undo?.can_undo, undoBusy]);

  async function handleSeedSample() {
    setModalError(null);
    try {
      await familyApi.seedSample();
      await loadSnapshot(undefined, 'A Kovács–Nagy mintacsaládfa betöltve.');
    } catch (err) {
      showError(err, {
        title: 'Mintacsaládfa betöltési hiba',
        onRetry: () => handleSeedSample(),
      });
    }
  }

  function confirmDiscardNavigation() {
    if (!pendingNav) return;
    const nav = pendingNav;
    setPendingNav(null);
    handleEditorDirtyChange(false);
    if (nav.kind === 'tab') {
      setTab(nav.tab);
    } else {
      void performSelectPerson(nav.personId, nav.openDrawer, nav.focusTree);
    }
  }

  return (
    <div className="flex min-h-screen flex-col bg-slate-50 text-slate-900">
      {/* Háromzónás felső navigációs sáv */}
      <header className="border-b border-slate-200 bg-white">
        <div className="mx-auto flex max-w-[1600px] items-center justify-between gap-6 px-6 py-3">
          <a
            href="/"
            onClick={(e) => {
              e.preventDefault();
              requestSwitchTab('tree');
            }}
            className="text-lg font-bold tracking-tight text-slate-900 whitespace-nowrap shrink-0"
          >
            Családfa
          </a>

          <nav className="flex items-center gap-6 text-sm font-medium">
            <button
              type="button"
              title="Interaktív családfa-gráf megnyitása"
              onClick={() => requestSwitchTab('tree')}
              className={`whitespace-nowrap shrink-0 border-b-2 py-1 transition-colors ${
                tab === 'tree'
                  ? 'border-emerald-700 text-slate-900'
                  : 'border-transparent text-slate-600 hover:text-slate-900'
              }`}
            >
              Családfa nézet
            </button>
            <button
              type="button"
              title="Kereshető névsor és részletes adatlapok megnyitása"
              onClick={() => requestSwitchTab('list')}
              className={`whitespace-nowrap shrink-0 border-b-2 py-1 transition-colors ${
                tab === 'list'
                  ? 'border-emerald-700 text-slate-900'
                  : 'border-transparent text-slate-600 hover:text-slate-900'
              }`}
            >
              Személyek listája
            </button>
            <button
              type="button"
              title="Törölt személyek megtekintése és visszaállítása"
              onClick={() => requestSwitchTab('trash')}
              className={`whitespace-nowrap shrink-0 border-b-2 py-1 transition-colors ${
                tab === 'trash'
                  ? 'border-emerald-700 text-slate-900'
                  : 'border-transparent text-slate-600 hover:text-slate-900'
              }`}
            >
              Lomtár
            </button>
            <button
              type="button"
              title="Családfa mentése .ftree fájlba, vagy korábbi fájl betöltése"
              onClick={() => requestSwitchTab('package')}
              className={`whitespace-nowrap shrink-0 border-b-2 py-1 transition-colors ${
                tab === 'package'
                  ? 'border-emerald-700 text-slate-900'
                  : 'border-transparent text-slate-600 hover:text-slate-900'
              }`}
            >
              Mentés és megnyitás
            </button>
          </nav>

          <div className="flex shrink-0 items-center gap-2">
            <button
              type="button"
              title="Családfa és generációs beállítások"
              onClick={() => setSettingsOpen(true)}
              className="inline-flex items-center gap-1.5 rounded-lg border border-slate-300 bg-white px-3 py-2 text-xs font-medium text-slate-700 hover:bg-slate-50 whitespace-nowrap"
            >
              <Settings className="h-3.5 w-3.5" />
              Beállítások
            </button>
            <button
              type="button"
              title="Új személy felvétele a családfába"
              onClick={() => {
                if (backendVersionState.status === 'ready') setQuickAdd({ type: 'root' });
              }}
              disabled={backendVersionState.status !== 'ready'}
              className="inline-flex items-center gap-1.5 rounded-lg bg-emerald-700 px-4 py-2 text-xs font-medium text-white hover:bg-emerald-800 whitespace-nowrap shrink-0 disabled:cursor-not-allowed disabled:opacity-50"
            >
              <Plus className="h-3.5 w-3.5" />
              Új személy
            </button>
          </div>
        </div>
      </header>

      {/* Visszajelző sáv (összefoglaló + mentési értesítés) */}
      {snapshot && (
        <div className="border-b border-slate-200 bg-white/75">
          <div className="mx-auto flex max-w-[1600px] flex-wrap items-center justify-between gap-4 px-6 py-2 text-xs text-slate-600">
            <div className="flex flex-wrap items-center gap-2">
              <span className="font-semibold text-slate-900">{snapshot.meta.tree_name}</span>
              <span aria-hidden="true">·</span>
              <span className="tabular-nums">{snapshot.meta.person_count} személy</span>
              <span aria-hidden="true">·</span>
              <span className="tabular-nums">{snapshot.meta.union_count} kapcsolat</span>
              <span aria-hidden="true">·</span>
              <span className="tabular-nums">{snapshot.meta.relation_count} szülő–gyermek ág</span>
            </div>

            {toast && (
              <div
                role="status"
                className="inline-flex items-center gap-1.5 font-medium text-emerald-800"
              >
                <Check className="h-3.5 w-3.5" />
                {toast}
              </div>
            )}
          </div>
        </div>
      )}

      {/* Fő tartalom */}
      <main className="mx-auto w-full max-w-[1600px] flex-1 px-4 py-4 sm:px-6">
        {loading ? (
          <div className="h-[72vh] animate-pulse rounded-xl border border-slate-200 bg-white" />
        ) : tab === 'package' && snapshot ? (
          <div className="py-2">
            <PackagePanel
              meta={snapshot.meta}
              workspaceRevision={snapshot.workspace_revision}
              onRefresh={(id, msg) => loadSnapshot(id, msg)}
              onError={showError}
            />
          </div>
        ) : tab === 'trash' && snapshot ? (
          <TrashPanel
            workspaceRevision={snapshot.workspace_revision}
            onRestored={async (personId, message) => {
              await loadSnapshot(personId, message);
            }}
            onError={showError}
          />
        ) : tab === 'tree' && snapshot ? (
          <div className="relative flex gap-4">
            <div className="min-w-0 flex-1">
              <FamilyTreeCanvas
                persons={snapshot.persons}
                relativeGenerations={relativeGenerations}
                showGenerationBands={showGenerationBands}
                showBirthGenerationLabels={showBirthGenerationLabels}
                unions={snapshot.unions}
                relations={snapshot.parent_child}
                unknownParentSlots={snapshot.unknown_parent_slots ?? []}
                onAddUnknownParent={async (childId) => {
                  try {
                    await familyApi.createUnknownParentSlot({ child_id: childId }, snapshot.workspace_revision);
                    // Slot creation only changes snapshot state. Never replace
                    // the selected editor bundle as part of this refresh.
                    await loadSnapshot(childId, 'Ismeretlen szülő rögzítve.', search, true);
                  } catch (err) {
                    showError(err, { title: 'Mentési hiba', fallbackMessage: 'Nem sikerült rögzíteni az ismeretlen szülőt.' });
                  }
                }}
                selectedId={selectedId}
                onPrint={() => setPrintDialogOpen(true)}
                focusTrigger={focusTrigger}
                undoState={snapshot.undo}
                undoBusy={undoBusy}
                onSelectPerson={(id) => requestSelectPerson(id, false, false)}
                onOpenEditor={(id) => requestSelectPerson(id, true, false)}
                onOpenQuickAdd={(mode) => {
                    if (backendVersionState.status === 'ready') setQuickAdd(mode);
                  }}
                onUndo={handleUndo}
                onSeedSample={handleSeedSample}
              />
            </div>

            {editorOpen && bundle && (
              <aside className="fixed inset-y-0 right-0 z-30 w-full max-w-md border-l border-slate-200 bg-white shadow-2xl lg:static lg:z-auto lg:h-[calc(100vh-124px)] lg:w-[410px] lg:shrink-0 lg:overflow-hidden lg:rounded-xl lg:border lg:shadow-sm">
                <PersonEditorDrawer
                  bundle={bundle}
                  existingPersons={allPersons}
                  availableSources={snapshot.sources ?? []}
                  showCloseButton
                  onClose={() => {
                    editorVisibilitySeqRef.current += 1;
                    setEditorOpen(false);
                    handleEditorDirtyChange(false);
                  }}
                  onFocusOnTree={(id) => requestSelectPerson(id, false, true)}
                  onSelectPerson={(id) => void performSelectPerson(id, true, true)}
                  onOpenQuickAdd={(mode) => {
                    if (backendVersionState.status === 'ready') setQuickAdd(mode);
                  }}
                  onDirtyChange={handleEditorDirtyChange}
                  onRefresh={(id, msg) => loadSnapshot(id, msg)}
                  onError={showError}
                />
              </aside>
            )}
          </div>
        ) : snapshot ? (
          <div className="grid grid-cols-1 gap-6 lg:grid-cols-[360px_1fr]">
            {/* Bal oldali személylista */}
            <aside className="rounded-xl border border-slate-200 bg-white">
              <div className="flex items-center justify-between gap-2 border-b border-slate-200 p-3">
                <div className="relative flex-1">
                  <Search className="pointer-events-none absolute left-3 top-2.5 h-4 w-4 text-slate-400" />
                  <input
                    type="search"
                    value={search}
                    onChange={(e) => void handleSearchChange(e.target.value)}
                    placeholder="Keresés név vagy születési név alapján..."
                    title="Szűrés név vagy születési név alapján a személyek listájában"
                    aria-label="Keresés a személyek listájában"
                    className="w-full rounded-lg border border-slate-300 py-1.5 pl-9 pr-3 text-sm text-slate-900 focus:border-emerald-700 focus:outline-none"
                  />
                </div>
                <button
                  type="button"
                  disabled={!snapshot.undo?.can_undo || undoBusy}
                  onClick={() => void handleUndo()}
                  title={
                    snapshot.undo?.can_undo
                      ? `Utolsó lépés visszavonása: ${snapshot.undo.last_label} (Ctrl+Z)`
                      : 'Jelenleg nincs visszavonható lépés'
                  }
                  className="rounded-lg border border-slate-300 p-2 text-slate-700 hover:bg-slate-50 disabled:opacity-40"
                  aria-label="Utolsó lépés visszavonása"
                >
                  <Undo2 className="h-4 w-4" />
                </button>
              </div>
              <ul className="max-h-[70vh] divide-y divide-slate-100 overflow-y-auto">
                {snapshot.persons.length === 0 ? (
                  <li className="p-5 text-center text-xs text-slate-500">
                    {search
                      ? 'Nincs a keresésnek megfelelő személy.'
                      : 'Még nincs felvett személy a családfában.'}
                  </li>
                ) : (
                  snapshot.persons.map((p) => {
                    const active = p.id === selectedId;
                    return (
                      <li
                        key={p.id}
                        className={`flex items-center justify-between gap-2 px-3.5 py-2.5 transition-colors ${
                          active ? 'bg-emerald-50/70' : 'hover:bg-slate-50'
                        }`}
                      >
                        <button
                          type="button"
                          title={`${p.full_name} adatlapjának megnyitása`}
                          onClick={() => requestSelectPerson(p.id, false, false)}
                          className="flex min-w-0 flex-1 items-center gap-3 text-left"
                        >
                          {p.avatar_path ? (
                            <img
                              src={`/${p.avatar_path}?v=${encodeURIComponent(p.updated_at)}`}
                              alt={p.full_name}
                              referrerPolicy="no-referrer"
                              className="h-9 w-9 shrink-0 rounded-full border border-slate-200 object-cover"
                            />
                          ) : (
                            <div className="flex h-9 w-9 shrink-0 items-center justify-center rounded-full bg-slate-100 text-xs font-semibold text-slate-700">
                              {getInitials(p.full_name)}
                            </div>
                          )}
                          <div className="min-w-0">
                            <div className="truncate text-sm font-medium text-slate-900">
                              {p.full_name}
                            </div>
                            <div className="mt-0.5 truncate text-xs text-slate-500">
                              {GENDER_LABELS[p.gender]} ·{' '}
                              <span className="font-mono tabular-nums">{formatCardYears(p)}</span>
                            </div>
                          </div>
                        </button>

                        <div className="flex shrink-0 items-center gap-1.5">
                          <button
                            type="button"
                            onClick={() => {
                              requestSelectPerson(p.id, false, false);
                              setTimeout(() => {
                                listEditorRef.current?.scrollIntoView({
                                  behavior: 'smooth',
                                  block: 'nearest',
                                });
                                const nameInput = document.getElementById('ed-full-name');
                                if (nameInput instanceof HTMLInputElement) {
                                  nameInput.focus();
                                }
                              }, 60);
                            }}
                            title="Személy adatainak gyors szerkesztése"
                            aria-label={`${p.full_name} adatainak szerkesztése`}
                            className="rounded-lg border border-slate-200 bg-white px-2 py-1.5 text-[11px] font-medium text-slate-700 hover:border-slate-300 hover:bg-slate-50 whitespace-nowrap"
                          >
                            <span className="inline-flex items-center gap-1">
                              <Pencil className="h-3 w-3" />
                              Szerkesztés
                            </span>
                          </button>

                          <button
                            type="button"
                            onClick={() => requestSelectPerson(p.id, false, true)}
                            title="Ugrás a személyhez a családfa nézetben"
                            aria-label={`${p.full_name} megmutatása a családfán`}
                            className="rounded-lg border border-slate-200 bg-white px-2 py-1.5 text-[11px] font-medium text-slate-700 hover:border-emerald-700 hover:text-emerald-800 whitespace-nowrap"
                          >
                            <span className="inline-flex items-center gap-1">
                              <LocateFixed className="h-3.5 w-3.5 text-emerald-700" />
                              Fán
                            </span>
                          </button>
                        </div>
                      </li>
                    );
                  })
                )}
              </ul>
            </aside>

            {/* Jobb oldali kártyaszerkesztő */}
            <section
              ref={listEditorRef}
              className="min-w-0 overflow-hidden rounded-xl border border-slate-200 bg-white"
            >
              {bundle ? (
                <PersonEditorDrawer
                  bundle={bundle}
                  existingPersons={allPersons}
                  availableSources={snapshot.sources ?? []}
                  onFocusOnTree={(id) => requestSelectPerson(id, false, true)}
                  onSelectPerson={(id) => void performSelectPerson(id, false, false)}
                  onOpenQuickAdd={(mode) => {
                    if (backendVersionState.status === 'ready') setQuickAdd(mode);
                  }}
                  onDirtyChange={handleEditorDirtyChange}
                  onRefresh={(id, msg) => loadSnapshot(id, msg)}
                  onError={showError}
                />
              ) : (
                <div className="p-10 text-center text-sm text-slate-500">
                  Válassz ki egy személyt a bal oldali listából, vagy vegyél fel egy új családtagot.
                </div>
              )}
            </section>
          </div>
        ) : null}
      </main>

      <Footer
        frontendVersion={__FRONTEND_VERSION__}
        backendState={backendVersionState}
        onRetryBackendVersion={() => void (snapshot ? loadBackendVersion() : loadSnapshot())}
      />

      {settingsOpen && snapshot && (
        <GenerationSettingsDialog
          persons={allPersons}
          isTopmost={!modalError}
          referencePersonId={referencePersonId}
          showBands={showGenerationBands}
          showBirthGenerations={showBirthGenerationLabels}
          onReferenceChange={setReferencePersonId}
          onShowBandsChange={setShowGenerationBands}
          onShowBirthGenerationsChange={setShowBirthGenerationLabels}
          onClose={closeSettings}
        />
      )}

      {quickAdd && backendVersionState.status === 'ready' && (
        <QuickAddModal
          mode={quickAdd}
          existingPersons={allPersons}
          onClose={() => setQuickAdd(null)}
          onCreated={async (createdId, msg) => {
            await loadSnapshot(createdId, msg);
          }}
          onError={showError}
        />
      )}

      {printDialogOpen && snapshot && (
        <FamilyTreePrintDialog
          open={printDialogOpen}
          treeName={snapshot.meta.tree_name}
          persons={allPersons}
          unions={snapshot.unions}
          relations={snapshot.parent_child}
          onClose={() => setPrintDialogOpen(false)}
        />
      )}

      {pendingNav && (
        <ConfirmDialog
          destructive={false}
          title="Mentetlen módosítások"
          description="Vannak még el nem mentett változtatásaid az aktuális adatlapon. Ha továbblépsz, ezek a módosítások elvesznek."
          confirmLabel="Változások elvetése"
          cancelLabel="Maradok az adatlapon"
          onCancel={() => setPendingNav(null)}
          onConfirm={confirmDiscardNavigation}
        />
      )}

      {modalError && (
        <ErrorModal
          error={modalError}
          onClose={() => setModalError(null)}
        />
      )}
    </div>
  );
}
