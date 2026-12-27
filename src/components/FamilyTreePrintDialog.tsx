import { useEffect, useMemo, useRef, useState } from 'react';
import { Printer, X } from 'lucide-react';
import type { ParentChild, Person, UnionRecord } from '../types/family';
import { GENDER_LABELS } from '../types/family';
import { formatCardYears, formatHungarianDate, getInitials } from '../utils/hungarian';
import {
  CARD_HEIGHT,
  CARD_WIDTH,
  computeFamilyTreeLayout,
} from '../utils/treeLayout';

type PaperSize = 'A4' | 'A3';
type Orientation = 'landscape' | 'portrait';

interface FamilyTreePrintDialogProps {
  open: boolean;
  treeName: string;
  persons: Person[];
  unions: UnionRecord[];
  relations: ParentChild[];
  onClose: () => void;
}

export function FamilyTreePrintDialog({
  open,
  treeName,
  persons,
  unions,
  relations,
  onClose,
}: FamilyTreePrintDialogProps) {
  const [paperSize, setPaperSize] = useState<PaperSize>('A3');
  const [orientation, setOrientation] = useState<Orientation>('landscape');
  const [includePhotos, setIncludePhotos] = useState(true);
  const [includeBirthNames, setIncludeBirthNames] = useState(true);
  const [includeExactDates, setIncludeExactDates] = useState(true);
  const [includeTitle, setIncludeTitle] = useState(true);
  const [printActive, setPrintActive] = useState(false);
  const dialogRef = useRef<HTMLElement | null>(null);
  const previousFocusRef = useRef<HTMLElement | null>(null);

  const layout = useMemo(
    () => computeFamilyTreeLayout(persons, unions, relations),
    [persons, relations, unions],
  );
  const pageDimensions = paperSize === 'A4' ? [297, 210] : [420, 297];
  const [pageWidthMm, pageHeightMm] =
    orientation === 'landscape'
      ? pageDimensions
      : [pageDimensions[1], pageDimensions[0]];
  const pageWidthPx = (pageWidthMm - 20) * (96 / 25.4);
  const pageHeightPx = (pageHeightMm - 20) * (96 / 25.4) - (includeTitle ? 42 : 8);
  const scale = Math.min(
    1,
    pageWidthPx / Math.max(1, layout.width),
    pageHeightPx / Math.max(1, layout.height),
  );
  const chartWidth = layout.width * scale;
  const chartHeight = layout.height * scale;

  useEffect(() => {
    if (!open) return;
    previousFocusRef.current = document.activeElement instanceof HTMLElement ? document.activeElement : null;
    const dialog = dialogRef.current;
    dialog?.querySelector<HTMLElement>('button')?.focus();
    function trapFocus(event: KeyboardEvent) {
      if (event.key !== 'Tab' || !dialog) return;
      const controls = [...dialog.querySelectorAll<HTMLElement>('button:not([disabled]), input:not([disabled]), select:not([disabled]), [tabindex]:not([tabindex="-1"])')];
      if (controls.length === 0) return;
      const first = controls[0], last = controls[controls.length - 1];
      if (event.shiftKey && document.activeElement === first) { event.preventDefault(); last.focus(); }
      else if (!event.shiftKey && document.activeElement === last) { event.preventDefault(); first.focus(); }
    }
    window.addEventListener('keydown', trapFocus, true);
    return () => {
      window.removeEventListener('keydown', trapFocus, true);
      if (previousFocusRef.current?.isConnected) previousFocusRef.current.focus();
      previousFocusRef.current = null;
    };
  }, [open]);

  useEffect(() => {
    if (!printActive) return;
    document.body.classList.add('family-tree-print-active');
    const timer = window.setTimeout(() => window.print(), 100);
    const finishPrint = () => {
      document.body.classList.remove('family-tree-print-active');
      setPrintActive(false);
      onClose();
    };
    window.addEventListener('afterprint', finishPrint);
    return () => {
      window.clearTimeout(timer);
      window.removeEventListener('afterprint', finishPrint);
      document.body.classList.remove('family-tree-print-active');
    };
  }, [onClose, printActive]);

  if (!open && !printActive) return null;

  return (
    <>
      {open && !printActive && (
        <div className="family-tree-print-settings fixed inset-0 z-[70] flex items-center justify-center bg-slate-950/45 p-4">
          <section
            ref={dialogRef}
            role="dialog"
            aria-modal="true"
            aria-labelledby="tree-print-title"
            className="w-full max-w-lg rounded-2xl bg-white p-5 shadow-2xl"
          >
            <div className="flex items-start justify-between gap-4">
              <div>
                <h2 id="tree-print-title" className="text-lg font-semibold text-slate-900">
                  Nyomtatás és PDF mentése
                </h2>
                <p className="mt-1 text-sm leading-relaxed text-slate-600">
                  A teljes családfa egy oldalra illesztve nyílik meg a böngésző nyomtatási ablakában.
                  Ott válaszd a „Mentés PDF-ként” lehetőséget vagy a nyomtatót.
                </p>
              </div>
              <button
                type="button"
                onClick={onClose}
                aria-label="Bezárás"
                className="rounded-lg p-2 text-slate-500 hover:bg-slate-100 hover:text-slate-800"
              >
                <X className="h-4 w-4" />
              </button>
            </div>

            <div className="mt-5 grid grid-cols-2 gap-3">
              <label className="text-sm font-medium text-slate-700">
                Papírméret
                <select
                  value={paperSize}
                  onChange={(event) => setPaperSize(event.target.value as PaperSize)}
                  className="mt-1.5 w-full rounded-lg border border-slate-300 bg-white px-3 py-2 text-sm"
                >
                  <option value="A4">A4</option>
                  <option value="A3">A3 – nagyobb fához</option>
                </select>
              </label>
              <label className="text-sm font-medium text-slate-700">
                Tájolás
                <select
                  value={orientation}
                  onChange={(event) => setOrientation(event.target.value as Orientation)}
                  className="mt-1.5 w-full rounded-lg border border-slate-300 bg-white px-3 py-2 text-sm"
                >
                  <option value="landscape">Fekvő</option>
                  <option value="portrait">Álló</option>
                </select>
              </label>
            </div>

            <fieldset className="mt-5 space-y-3">
              <legend className="text-sm font-semibold text-slate-800">Tartalom</legend>
              <label className="flex items-center gap-2 text-sm text-slate-700">
                <input
                  type="checkbox"
                  checked={includeTitle}
                  onChange={(event) => setIncludeTitle(event.target.checked)}
                  className="h-4 w-4 accent-emerald-700"
                />
                Családfa neve és személyszám
              </label>
              <label className="flex items-center gap-2 text-sm text-slate-700">
                <input
                  type="checkbox"
                  checked={includePhotos}
                  onChange={(event) => setIncludePhotos(event.target.checked)}
                  className="h-4 w-4 accent-emerald-700"
                />
                Portréképek
              </label>
              <label className="flex items-center gap-2 text-sm text-slate-700">
                <input
                  type="checkbox"
                  checked={includeBirthNames}
                  onChange={(event) => setIncludeBirthNames(event.target.checked)}
                  className="h-4 w-4 accent-emerald-700"
                />
                Születési nevek
              </label>
              <label className="flex items-center gap-2 text-sm text-slate-700">
                <input
                  type="checkbox"
                  checked={includeExactDates}
                  onChange={(event) => setIncludeExactDates(event.target.checked)}
                  className="h-4 w-4 accent-emerald-700"
                />
                Születési és halálozási dátumok
              </label>
            </fieldset>

            <div className="mt-6 flex justify-end gap-2">
              <button
                type="button"
                onClick={onClose}
                className="rounded-lg border border-slate-300 px-4 py-2 text-sm font-medium text-slate-700 hover:bg-slate-50"
              >
                Mégse
              </button>
              <button
                type="button"
                onClick={() => setPrintActive(true)}
                className="inline-flex items-center gap-2 rounded-lg bg-emerald-700 px-4 py-2 text-sm font-medium text-white hover:bg-emerald-800"
              >
                <Printer className="h-4 w-4" />
                Nyomtatás / PDF
              </button>
            </div>
          </section>
        </div>
      )}

      {printActive && (
        <div className="family-tree-print-document">
          <style>{`@page { size: ${paperSize} ${orientation}; margin: 10mm; }`}</style>
          {includeTitle && (
            <header className="family-tree-print-heading">
              <h1>{treeName}</h1>
              <p>
                {persons.length} személy · Folytonos vonal: vér szerinti · Szaggatott: nem vér
                szerinti · † elhunyt
              </p>
            </header>
          )}
          <div
            className="family-tree-print-chart"
            style={{ width: chartWidth, height: chartHeight }}
          >
            <div
              className="family-tree-print-layer"
              style={{
                width: layout.width,
                height: layout.height,
                transform: `scale(${scale})`,
              }}
            >
              <svg
                className="family-tree-print-lines"
                width={layout.width}
                height={layout.height}
                aria-hidden="true"
              >
                {layout.buses.map((bus) => (
                  <g key={bus.id}>
                    <path
                      d={bus.stemPath}
                      fill="none"
                      stroke={bus.stemIsBiological ? '#64748b' : '#94a3b8'}
                      strokeWidth="1.75"
                      strokeDasharray={bus.stemIsBiological ? undefined : '6 4'}
                    />
                    {bus.segments.map((segment) => (
                      <path
                        key={segment.id}
                        d={segment.svgPath}
                        fill="none"
                        stroke={segment.isBiological ? '#64748b' : '#94a3b8'}
                        strokeWidth="1.75"
                        strokeDasharray={segment.isBiological ? undefined : '6 4'}
                      />
                    ))}
                    {bus.children.map((edge) => (
                      <path
                        key={edge.id}
                        d={edge.svgPath}
                        fill="none"
                        stroke={edge.isBiological ? '#64748b' : '#94a3b8'}
                        strokeWidth="1.75"
                        strokeDasharray={edge.isBiological ? undefined : '6 4'}
                      />
                    ))}
                  </g>
                ))}
                {layout.unions.map((union) =>
                  union.svgPath ? (
                    <g key={union.union.id}>
                      <path
                        d={union.svgPath}
                        fill="none"
                        stroke={
                          union.status === 'divorced' || union.status === 'separated'
                            ? '#b45309'
                            : '#0f766e'
                        }
                        strokeWidth="2"
                        strokeDasharray={
                          union.status === 'divorced' || union.status === 'separated'
                            ? '5 4'
                            : union.status === 'partner'
                              ? '2 4'
                              : undefined
                        }
                      />
                      <circle
                        cx={union.anchorX}
                        cy={union.anchorY}
                        r="4"
                        fill="#fff"
                        stroke="#0f766e"
                        strokeWidth="1.5"
                      />
                    </g>
                  ) : null,
                )}
              </svg>

              {layout.unions.map((union) =>
                union.p2 && union.label ? (
                  <div
                    key={`label-${union.union.id}`}
                    className="family-tree-print-union-label"
                    style={{
                      left: union.labelX,
                      top: union.labelY,
                    }}
                  >
                    {union.label}
                  </div>
                ) : null,
              )}

              {layout.nodes.map((node) => {
                const person = node.person;
                const hasDied = !person.is_living || Boolean(person.death_date);
                const deathDate = formatHungarianDate(person.death_date);
                return (
                  <article
                    key={person.id}
                    className={`family-tree-print-person family-tree-print-${person.gender}`}
                    style={{
                      left: node.x,
                      top: node.y,
                      width: CARD_WIDTH,
                      height: CARD_HEIGHT,
                    }}
                  >
                    {includePhotos && person.avatar_path ? (
                      <img
                        src={`/${person.avatar_path}?v=${encodeURIComponent(person.updated_at)}`}
                        alt=""
                        className="family-tree-print-avatar"
                      />
                    ) : (
                      <span className="family-tree-print-avatar family-tree-print-initials">
                        {getInitials(person.full_name)}
                      </span>
                    )}
                    <div className="family-tree-print-person-text">
                      <strong>
                        {person.full_name}
                        {hasDied && (
                          <span title={deathDate ? `Elhunyt: ${deathDate}` : 'Elhunyt'}> †</span>
                        )}
                      </strong>
                      {includeBirthNames &&
                        person.birth_name &&
                        person.birth_name !== person.full_name && (
                          <span className="family-tree-print-birth-name">
                            szül. {person.birth_name}
                          </span>
                        )}
                      <span className="family-tree-print-dates">
                        {includeExactDates
                          ? [
                              person.birth_date
                                ? `sz. ${formatHungarianDate(person.birth_date)}`
                                : '',
                              person.death_date
                                ? `† ${formatHungarianDate(person.death_date)}`
                                : !person.is_living
                                  ? '†'
                                  : '',
                            ]
                                .filter(Boolean)
                                .join(' · ') || formatCardYears(person)
                          : formatCardYears(person)}
                      </span>
                      <span className="family-tree-print-gender-label">
                        {GENDER_LABELS[person.gender]}
                      </span>
                    </div>
                  </article>
                );
              })}
            </div>
          </div>
        </div>
      )}
    </>
  );
}
