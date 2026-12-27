import { useEffect, useRef } from 'react';
import { AlertTriangle, X } from 'lucide-react';
import type { PotentialDuplicate } from '../utils/personDuplicates';
import { formatHungarianDate } from '../utils/hungarian';

interface DuplicateWarningDialogProps {
  matches: PotentialDuplicate[];
  onCancel: () => void;
  onConfirm: () => void;
  confirmLabel?: string;
}

export function DuplicateWarningDialog({
  matches,
  onCancel,
  onConfirm,
  confirmLabel = 'Mentés új személyként',
}: DuplicateWarningDialogProps) {
  const dialogRef = useRef<HTMLDivElement | null>(null);
  const onCancelRef = useRef(onCancel);
  useEffect(() => { onCancelRef.current = onCancel; }, [onCancel]);
  useEffect(() => {
    const previousFocus = document.activeElement instanceof HTMLElement ? document.activeElement : null;
    const dialog = dialogRef.current;
    dialog?.querySelector<HTMLElement>('button')?.focus();
    function handleKeyDown(e: KeyboardEvent) {
      if (e.key === 'Escape') {
        e.stopPropagation();
        onCancelRef.current();
      } else if (e.key === 'Tab' && dialog) {
        const controls = [...dialog.querySelectorAll<HTMLElement>('button:not([disabled]), [href], input:not([disabled]), select:not([disabled]), textarea:not([disabled]), [tabindex]:not([tabindex="-1"])')];
        if (controls.length === 0) return;
        const first = controls[0], last = controls[controls.length - 1];
        if (e.shiftKey && document.activeElement === first) { e.preventDefault(); last.focus(); }
        else if (!e.shiftKey && document.activeElement === last) { e.preventDefault(); first.focus(); }
      }
    }
    window.addEventListener('keydown', handleKeyDown, true);
    return () => {
      window.removeEventListener('keydown', handleKeyDown, true);
      if (previousFocus?.isConnected) previousFocus.focus();
    };
  }, []);

  return (
    <div
      className="fixed inset-0 z-[60] flex items-center justify-center bg-slate-900/50 p-4"
      role="dialog"
      aria-modal="true"
      aria-labelledby="duplicate-warning-title"
    >
      <div ref={dialogRef} className="w-full max-w-lg rounded-xl border border-amber-200 bg-white p-6 shadow-2xl">
        <div className="flex items-start justify-between gap-3">
          <div className="flex items-start gap-3">
            <div className="mt-0.5 flex h-9 w-9 shrink-0 items-center justify-center rounded-lg bg-amber-50 text-amber-700">
              <AlertTriangle className="h-5 w-5" />
            </div>
            <div>
              <h2
                id="duplicate-warning-title"
                className="text-base font-semibold text-slate-900"
              >
                Hasonló személy már szerepel a családfában
              </h2>
              <p className="mt-1.5 text-sm leading-relaxed text-slate-600">
                A név hasonlít, és a születési év is közel van. Ellenőrizd, hogy nem
                ugyanarról a személyről van-e szó.
              </p>
            </div>
          </div>
          <button
            type="button"
            onClick={onCancel}
            aria-label="Ablak bezárása"
            title="Bezárás (Esc)"
            className="rounded-lg p-1.5 text-slate-400 hover:bg-slate-100 hover:text-slate-700"
          >
            <X className="h-4 w-4" />
          </button>
        </div>

        <ul className="mt-4 max-h-56 divide-y divide-amber-100 overflow-y-auto rounded-lg border border-amber-100 bg-amber-50/50">
          {matches.map(({ person, birthYearDifference }) => (
            <li
              key={person.id}
              className="flex items-center justify-between gap-3 px-3.5 py-2.5"
            >
              <div className="min-w-0">
                <div className="truncate text-sm font-medium text-slate-900">
                  {person.full_name}
                </div>
                {person.birth_name && person.birth_name !== person.full_name && (
                  <div className="truncate text-xs text-slate-500">
                    Születési név: {person.birth_name}
                  </div>
                )}
              </div>
              <div className="shrink-0 text-right">
                <div className="font-mono text-xs text-slate-700 tabular-nums">
                  {formatHungarianDate(person.birth_date)}
                </div>
                <div className="text-[10px] text-slate-500">
                  {birthYearDifference === 0
                    ? 'azonos születési év'
                    : `${birthYearDifference} év eltérés`}
                </div>
              </div>
            </li>
          ))}
        </ul>

        <div className="mt-5 flex flex-wrap items-center justify-end gap-2">
          <button
            type="button"
            onClick={onCancel}
            className="rounded-lg border border-slate-300 bg-white px-4 py-2 text-sm font-medium text-slate-700 hover:bg-slate-50"
          >
            Adatok ellenőrzése
          </button>
          <button
            type="button"
            onClick={onConfirm}
            className="rounded-lg bg-amber-700 px-4 py-2 text-sm font-medium text-white hover:bg-amber-800"
          >
            {confirmLabel}
          </button>
        </div>
      </div>
    </div>
  );
}
