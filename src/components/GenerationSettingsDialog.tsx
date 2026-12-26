import { useEffect, useRef } from 'react';
import type { Person } from '../types/family';

interface GenerationSettingsDialogProps {
  persons: Person[];
  isTopmost: boolean;
  referencePersonId: string | null;
  showBands: boolean;
  showBirthGenerations: boolean;
  onReferenceChange: (id: string) => void;
  onShowBandsChange: (show: boolean) => void;
  onShowBirthGenerationsChange: (show: boolean) => void;
  onClose: () => void;
}

const FOCUSABLE_SELECTOR = [
  'a[href]',
  'button:not([disabled])',
  'input:not([disabled])',
  'select:not([disabled])',
  'textarea:not([disabled])',
  '[tabindex]:not([tabindex="-1"])',
].join(',');

export function GenerationSettingsDialog({
  persons,
  isTopmost,
  referencePersonId,
  showBands,
  showBirthGenerations,
  onReferenceChange,
  onShowBandsChange,
  onShowBirthGenerationsChange,
  onClose,
}: GenerationSettingsDialogProps) {
  const dialogRef = useRef<HTMLElement | null>(null);
  const isTopmostRef = useRef(isTopmost);
  const onCloseRef = useRef(onClose);

  useEffect(() => {
    isTopmostRef.current = isTopmost;
    onCloseRef.current = onClose;
  }, [isTopmost, onClose]);

  useEffect(() => {
    const dialog = dialogRef.current;
    if (!dialog) return;
    const activeDialog = dialog;
    const previouslyFocused = document.activeElement instanceof HTMLElement
      ? document.activeElement
      : null;
    const getFocusable = () => Array.from(
      activeDialog.querySelectorAll<HTMLElement>(FOCUSABLE_SELECTOR),
    ).filter((element) => element.getAttribute('aria-hidden') !== 'true');

    function handleKeyDown(event: KeyboardEvent) {
      if (!isTopmostRef.current) return;
      if (event.key === 'Escape') {
        event.preventDefault();
        onCloseRef.current();
        return;
      }
      if (event.key !== 'Tab') return;

      const focusable = getFocusable();
      if (focusable.length === 0) {
        event.preventDefault();
        activeDialog.focus();
        return;
      }
      const first = focusable[0];
      const last = focusable[focusable.length - 1];
      const active = document.activeElement;
      if (event.shiftKey && (active === first || !activeDialog.contains(active))) {
        event.preventDefault();
        last.focus();
      } else if (!event.shiftKey && (active === last || !activeDialog.contains(active))) {
        event.preventDefault();
        first.focus();
      }
    }

    document.addEventListener('keydown', handleKeyDown);
    return () => {
      document.removeEventListener('keydown', handleKeyDown);
      previouslyFocused?.focus();
    };
  }, []);

  useEffect(() => {
    if (!isTopmost) return;
    const dialog = dialogRef.current;
    if (!dialog) return;
    const firstFocusable = dialog.querySelector<HTMLElement>(FOCUSABLE_SELECTOR);
    (firstFocusable ?? dialog).focus();
  }, [isTopmost]);

  return (
    <div className="fixed inset-0 z-50 flex items-center justify-center bg-slate-950/40 p-4" role="presentation" onMouseDown={(event) => {
      if (event.target === event.currentTarget && isTopmost) onClose();
    }}>
      <section ref={dialogRef} tabIndex={-1} role="dialog" aria-modal="true" aria-labelledby="generation-settings-title" className="max-h-[90vh] w-full max-w-lg overflow-y-auto rounded-xl border border-slate-200 bg-white p-5 shadow-2xl">
        <div className="flex items-start justify-between gap-4">
          <div>
            <h2 id="generation-settings-title" className="text-lg font-semibold text-slate-900">Családfa beállításai</h2>
            <p className="mt-1 text-sm text-slate-600">A rokonsági G-szint címkéi mindig láthatók; a születési generáció külön kapcsolható.</p>
          </div>
          <button type="button" onClick={onClose} aria-label="Bezárás" className="rounded-lg px-2 py-1 text-slate-500 hover:bg-slate-100">✕</button>
        </div>
        <div className="mt-5 space-y-5">
          <label className="block">
            <span className="mb-1.5 block text-sm font-medium text-slate-800">G0 – referencia-személy</span>
            <select value={referencePersonId ?? ''} onChange={(event) => onReferenceChange(event.target.value)} className="w-full rounded-lg border border-slate-300 bg-white px-3 py-2 text-sm text-slate-900 focus:border-emerald-700 focus:outline-none">
              <option value="" disabled>Válassz személyt</option>
              {persons.map((person) => <option key={person.id} value={person.id}>{person.full_name}</option>)}
            </select>
            <span className="mt-1 block text-xs text-slate-500">A rokonsági szintek ehhez a személyhez képest számolódnak újra.</span>
          </label>
          <label className="flex items-start gap-3 rounded-lg border border-slate-200 p-3">
            <input type="checkbox" checked={showBands} onChange={(event) => onShowBandsChange(event.target.checked)} className="mt-0.5 h-4 w-4 accent-emerald-700" />
            <span>
              <span className="block text-sm font-medium text-slate-800">Generációs sávok megjelenítése</span>
              <span className="mt-0.5 block text-xs text-slate-500">A családfa sorai mögötti színezett sávok ki- és bekapcsolása.</span>
            </span>
          </label>
          <label className="flex items-start gap-3 rounded-lg border border-slate-200 p-3">
            <input type="checkbox" checked={showBirthGenerations} onChange={(event) => onShowBirthGenerationsChange(event.target.checked)} className="mt-0.5 h-4 w-4 accent-emerald-700" />
            <span>
              <span className="block text-sm font-medium text-slate-800">Születési év szerinti generációs címkék</span>
              <span className="mt-0.5 block text-xs text-slate-500">Történelmi korszakok, Baby Boomer, X/Y/Z, Alfa és Béta. A címke a személy születési évéből készül, nem a rokonsági szintből.</span>
            </span>
          </label>
          <div className="rounded-lg bg-slate-50 p-3 text-xs text-slate-600">A G+ / G0 / G− rokonsági címkék mindig láthatók. Születési generáció csak pontos, érvényes évből készül; hozzávetőleges vagy hiányzó dátumnál nem jelenik meg. 2040-től egyelőre nincs előre meghatározott besorolás.</div>
        </div>
        <div className="mt-6 flex justify-end">
          <button type="button" onClick={onClose} className="rounded-lg bg-emerald-700 px-4 py-2 text-sm font-medium text-white hover:bg-emerald-800">Kész</button>
        </div>
      </section>
    </div>
  );
}
