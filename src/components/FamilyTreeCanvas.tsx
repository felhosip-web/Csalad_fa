import {
  useCallback,
  useEffect,
  useLayoutEffect,
  useMemo,
  useRef,
  useState,
  type MouseEvent as ReactMouseEvent,
  type WheelEvent as ReactWheelEvent,
} from 'react';
import {
  Maximize2,
  Minus,
  Pencil,
  Plus,
  Printer,
  Search,
  Sparkles,
  Undo2,
  UserPlus,
} from 'lucide-react';
import type { ParentChild, Person, UndoState, UnionRecord, UnknownParentSlot } from '../types/family';
import type { RelativeGeneration } from '../utils/generations';
import { computeGenerationBandSegments, formatGeneration } from '../utils/generations';
import { classifyBirthGeneration, type BirthGenerationTone } from '../utils/birthGenerations';
import { GENDER_LABELS } from '../types/family';
import { formatCardYears, formatHungarianDate, getInitials } from '../utils/hungarian';
import {
  CARD_HEIGHT,
  CARD_WIDTH,
  computeFamilyTreeLayout,
  getDirectFocusSet,
  getPedigreeCollapseSet,
} from '../utils/treeLayout';
import type { QuickAddMode } from './QuickAddModal';

interface FamilyTreeCanvasProps {
  persons: Person[];
  unions: UnionRecord[];
  relations: ParentChild[];
  unknownParentSlots: UnknownParentSlot[];
  onAddUnknownParent: (childId: string) => void | Promise<void>;
  relativeGenerations: Record<string, RelativeGeneration>;
  showGenerationBands: boolean;
  showBirthGenerationLabels: boolean;
  selectedId: string | null;
  onPrint: () => void;
  focusTrigger?: { personId: string; seq: number } | null;
  undoState?: UndoState;
  undoBusy?: boolean;
  onSelectPerson: (personId: string | null) => void;
  onOpenEditor: (personId: string) => void;
  onOpenQuickAdd: (mode: QuickAddMode) => void;
  onUndo: () => Promise<void>;
  onSeedSample: () => Promise<void>;
}

const BIRTH_GENERATION_BADGE_CLASSES: Record<BirthGenerationTone, string> = {
  historical: 'bg-stone-100 text-stone-700',
  nineteenth: 'bg-amber-100 text-amber-800',
  'early-twentieth': 'bg-sky-100 text-sky-800',
  postwar: 'bg-emerald-100 text-emerald-800',
  modern: 'bg-violet-100 text-violet-800',
  future: 'bg-cyan-100 text-cyan-800',
};

const MIN_SCALE = 0.35;
const MAX_SCALE = 1.75;
const VIEWPORT_OVERSCAN = 240;

interface ViewportBounds {
  left: number;
  top: number;
  right: number;
  bottom: number;
}

function overlapsViewport(
  left: number,
  top: number,
  right: number,
  bottom: number,
  bounds: ViewportBounds,
): boolean {
  return (
    right >= bounds.left &&
    left <= bounds.right &&
    bottom >= bounds.top &&
    top <= bounds.bottom
  );
}

function genderAvatarClasses(gender: Person['gender']): string {
  if (gender === 'female') {
    return 'bg-rose-50 text-rose-800 ring-1 ring-rose-200';
  }
  if (gender === 'male') {
    return 'bg-sky-50 text-sky-800 ring-1 ring-sky-200';
  }
  return 'bg-slate-100 text-slate-700 ring-1 ring-slate-200';
}

function genderCardAccent(
  gender: Person['gender'],
  selected: boolean,
  isDirectNeighbor: boolean,
): string {
  if (selected) {
    return 'border-emerald-700 bg-white ring-2 ring-emerald-700/20 shadow-md';
  }
  if (isDirectNeighbor) {
    if (gender === 'female') {
      return 'border-emerald-600/50 bg-rose-50/35 ring-1 ring-emerald-600/15 shadow-sm';
    }
    if (gender === 'male') {
      return 'border-emerald-600/50 bg-sky-50/35 ring-1 ring-emerald-600/15 shadow-sm';
    }
    return 'border-emerald-600/50 bg-stone-50/50 ring-1 ring-emerald-600/15 shadow-sm';
  }
  if (gender === 'female') {
    return 'border-rose-200/80 bg-rose-50/40 hover:border-rose-300/90 shadow-xs';
  }
  if (gender === 'male') {
    return 'border-sky-200/80 bg-sky-50/40 hover:border-sky-300/90 shadow-xs';
  }
  return 'border-slate-200/90 bg-stone-50/55 hover:border-slate-300 shadow-xs';
}

export function FamilyTreeCanvas({
  persons,
  unions,
  relations,
  unknownParentSlots,
  onAddUnknownParent,
  relativeGenerations,
  showGenerationBands,
  showBirthGenerationLabels,
  selectedId,
  onPrint,
  focusTrigger,
  undoState,
  undoBusy = false,
  onSelectPerson,
  onOpenEditor,
  onOpenQuickAdd,
  onUndo,
  onSeedSample,
}: FamilyTreeCanvasProps) {
  const viewportRef = useRef<HTMLDivElement | null>(null);
  const [transform, setTransform] = useState({ x: 40, y: 40, scale: 1 });
  const [viewportSize, setViewportSize] = useState({ width: 0, height: 0 });
  const [isDragging, setIsDragging] = useState(false);
  const dragOriginRef = useRef<{
    startX: number;
    startY: number;
    origX: number;
    origY: number;
    moved: boolean;
  } | null>(null);
  const didFitInitialRef = useRef(false);

  const [searchQuery, setSearchQuery] = useState('');
  const [searchOpen, setSearchOpen] = useState(false);
  const [hoveredId, setHoveredId] = useState<string | null>(null);

  const layout = useMemo(
    () => computeFamilyTreeLayout(persons, unions, relations),
    [persons, unions, relations],
  );

  const generationBands = useMemo(
    () => computeGenerationBandSegments(layout.nodes, relativeGenerations, CARD_WIDTH, CARD_HEIGHT),
    [layout.nodes, relativeGenerations],
  );

  const activeFocusId = hoveredId ?? selectedId;

  const pedigreeCollapse = useMemo(
    () => getPedigreeCollapseSet(selectedId, relations, layout),
    [selectedId, relations, layout],
  );

  const focusSet = useMemo(
    () => {
      const directFocus = getDirectFocusSet(activeFocusId, layout);
      if (!directFocus || pedigreeCollapse.personIds.size === 0) return directFocus;
      return {
        personIds: new Set([...directFocus.personIds, ...pedigreeCollapse.personIds]),
        unionIds: new Set([...directFocus.unionIds, ...pedigreeCollapse.unionIds]),
        edgeIds: new Set([...directFocus.edgeIds, ...pedigreeCollapse.edgeIds]),
        busIds: new Set([...directFocus.busIds, ...pedigreeCollapse.busIds]),
      };
    },
    [activeFocusId, layout, pedigreeCollapse],
  );

  useLayoutEffect(() => {
    const element = viewportRef.current;
    if (!element) return;

    const updateSize = () => {
      setViewportSize({ width: element.clientWidth, height: element.clientHeight });
    };
    updateSize();
    const observer = new ResizeObserver(updateSize);
    observer.observe(element);
    return () => observer.disconnect();
  }, [persons.length]);

  const viewportBounds = useMemo<ViewportBounds | null>(() => {
    if (viewportSize.width <= 0 || viewportSize.height <= 0) return null;
    const overscan = VIEWPORT_OVERSCAN / transform.scale;
    return {
      left: -transform.x / transform.scale - overscan,
      top: -transform.y / transform.scale - overscan,
      right: (viewportSize.width - transform.x) / transform.scale + overscan,
      bottom: (viewportSize.height - transform.y) / transform.scale + overscan,
    };
  }, [transform, viewportSize]);

  const visibleNodes = useMemo(
    () =>
      viewportBounds
        ? layout.nodes.filter((node) =>
            overlapsViewport(
              node.x,
              node.y,
              node.x + CARD_WIDTH,
              node.y + CARD_HEIGHT + (node.person.id === selectedId ? 52 : 0),
              viewportBounds,
            ),
          )
        : [],
    [layout.nodes, selectedId, viewportBounds],
  );

  const visibleBuses = useMemo(
    () =>
      viewportBounds
        ? layout.buses.filter((bus) => {
            const top = bus.children.reduce(
              (minY, edge) => Math.min(minY, edge.arrowY),
              Math.min(bus.anchorY, bus.busY),
            );
            const bottom = bus.children.reduce(
              (maxY, edge) => Math.max(maxY, edge.arrowY),
              Math.max(bus.anchorY, bus.busY),
            );
            return overlapsViewport(
              bus.minX,
              top,
              bus.maxX,
              bottom,
              viewportBounds,
            );
          })
        : [],
    [layout.buses, viewportBounds],
  );

  const visibleUnions = useMemo(
    () =>
      viewportBounds
        ? layout.unions.filter((union) => {
            if (!union.p2 || !union.svgPath) return false;
            const x1 = union.p1.x + CARD_WIDTH / 2;
            const x2 = union.p2.x + CARD_WIDTH / 2;
            const y1 = union.p1.y + CARD_HEIGHT;
            const y2 = union.p2.y + CARD_HEIGHT;
            return overlapsViewport(
              Math.min(x1, x2),
              Math.min(y1, y2, union.anchorY) - 24,
              Math.max(x1, x2),
              Math.max(y1, y2, union.anchorY) + 24,
              viewportBounds,
            );
          })
        : [],
    [layout.unions, viewportBounds],
  );

  const fitToView = useCallback(() => {
    const el = viewportRef.current;
    if (!el || layout.nodes.length === 0) return;

    const rect = el.getBoundingClientRect();
    const minX = Math.min(...layout.nodes.map((n) => n.x));
    const maxX = Math.max(...layout.nodes.map((n) => n.x + CARD_WIDTH));
    const minY = Math.min(...layout.nodes.map((n) => n.y));
    const maxY = Math.max(...layout.nodes.map((n) => n.y + CARD_HEIGHT + 52));

    const contentW = Math.max(260, maxX - minX);
    const contentH = Math.max(180, maxY - minY);
    const pad = 64;

    const scaleX = (rect.width - pad * 2) / contentW;
    const scaleY = (rect.height - pad * 2) / contentH;
    const nextScale = Math.max(MIN_SCALE, Math.min(1.05, Math.min(scaleX, scaleY)));

    const centerX = minX + contentW / 2;
    const centerY = minY + contentH / 2;

    setTransform({
      scale: nextScale,
      x: rect.width / 2 - centerX * nextScale,
      y: rect.height / 2 - centerY * nextScale,
    });
  }, [layout.nodes]);

  const focusPersonOnCanvas = useCallback(
    (personId: string) => {
      const node = layout.nodeById.get(personId);
      const el = viewportRef.current;
      if (!node || !el) return;
      const rect = el.getBoundingClientRect();
      setTransform((prev) => {
        const targetScale = Math.max(prev.scale, 0.95);
        const cx = node.x + CARD_WIDTH / 2;
        const cy = node.y + CARD_HEIGHT / 2;
        return {
          scale: targetScale,
          x: rect.width / 2 - cx * targetScale,
          y: rect.height / 2 - cy * targetScale,
        };
      });
    },
    [layout.nodeById],
  );

  useEffect(() => {
    if (layout.nodes.length > 0 && !didFitInitialRef.current) {
      didFitInitialRef.current = true;
      fitToView();
    }
    if (layout.nodes.length === 0) {
      didFitInitialRef.current = false;
    }
  }, [layout.nodes.length, fitToView]);

  useEffect(() => {
    if (!focusTrigger) return;
    didFitInitialRef.current = true;
    focusPersonOnCanvas(focusTrigger.personId);
  }, [focusTrigger, focusPersonOnCanvas]);

  const zoomAtCenter = (factor: number) => {
    const el = viewportRef.current;
    if (!el) return;
    const rect = el.getBoundingClientRect();
    const cx = rect.width / 2;
    const cy = rect.height / 2;
    setTransform((prev) => {
      const nextScale = Math.max(MIN_SCALE, Math.min(MAX_SCALE, prev.scale * factor));
      const ratio = nextScale / prev.scale;
      return {
        scale: nextScale,
        x: cx - (cx - prev.x) * ratio,
        y: cy - (cy - prev.y) * ratio,
      };
    });
  };

  const handleWheel = (e: ReactWheelEvent<HTMLDivElement>) => {
    e.preventDefault();
    const el = viewportRef.current;
    if (!el) return;
    const rect = el.getBoundingClientRect();
    const mx = e.clientX - rect.left;
    const my = e.clientY - rect.top;
    const factor = e.deltaY < 0 ? 1.1 : 0.9;

    setTransform((prev) => {
      const nextScale = Math.max(MIN_SCALE, Math.min(MAX_SCALE, prev.scale * factor));
      const ratio = nextScale / prev.scale;
      return {
        scale: nextScale,
        x: mx - (mx - prev.x) * ratio,
        y: my - (my - prev.y) * ratio,
      };
    });
  };

  const handleMouseDown = (e: ReactMouseEvent<HTMLDivElement>) => {
    if (e.button !== 0) return;
    const target = e.target as HTMLElement;
    if (target.closest('[data-person-card="true"]') || target.closest('[data-canvas-ui="true"]')) {
      return;
    }
    setIsDragging(true);
    dragOriginRef.current = {
      startX: e.clientX,
      startY: e.clientY,
      origX: transform.x,
      origY: transform.y,
      moved: false,
    };
  };

  const handleMouseMove = (e: ReactMouseEvent<HTMLDivElement>) => {
    if (!isDragging || !dragOriginRef.current) return;
    const dx = e.clientX - dragOriginRef.current.startX;
    const dy = e.clientY - dragOriginRef.current.startY;
    if (Math.abs(dx) > 4 || Math.abs(dy) > 4) {
      dragOriginRef.current.moved = true;
    }
    setTransform((prev) => ({
      ...prev,
      x: dragOriginRef.current!.origX + dx,
      y: dragOriginRef.current!.origY + dy,
    }));
  };

  const handleMouseUp = () => {
    if (isDragging && dragOriginRef.current && !dragOriginRef.current.moved) {
      onSelectPerson(null);
    }
    setIsDragging(false);
    dragOriginRef.current = null;
  };

  const handleMouseLeave = () => {
    setIsDragging(false);
    dragOriginRef.current = null;
  };

  const searchResults = useMemo(() => {
    const q = searchQuery.trim().toLowerCase();
    if (!q) return [];
    return persons
      .filter(
        (p) =>
          p.full_name.toLowerCase().includes(q) ||
          p.birth_name.toLowerCase().includes(q),
      )
      .slice(0, 8);
  }, [persons, searchQuery]);

  const personById = useMemo(() => new Map(persons.map((p) => [p.id, p])), [persons]);

  const unionsByPerson = useMemo(() => {
    const byPerson = new Map<string, Array<UnionRecord & { partnerName: string | null }>>();
    for (const union of unions) {
      const partner1 = personById.get(union.partner1_id);
      if (partner1) {
        const partner = union.partner2_id ? personById.get(union.partner2_id) : undefined;
        const items = byPerson.get(partner1.id) ?? [];
        items.push({ ...union, partnerName: partner?.full_name ?? null });
        byPerson.set(partner1.id, items);
      }

      const partner2 = union.partner2_id ? personById.get(union.partner2_id) : undefined;
      if (partner2) {
        const partner = personById.get(union.partner1_id);
        const items = byPerson.get(partner2.id) ?? [];
        items.push({ ...union, partnerName: partner?.full_name ?? null });
        byPerson.set(partner2.id, items);
      }
    }
    return byPerson;
  }, [personById, unions]);

  if (persons.length === 0) {
    return (
      <div className="flex h-[calc(100vh-124px)] min-h-[460px] items-center justify-center rounded-xl border border-slate-200 bg-white p-8">
        <div className="max-w-lg text-center">
          <h1 className="text-xl font-semibold text-slate-900">
            Még üres ez a családfa
          </h1>
          <p className="mt-2 text-sm leading-relaxed text-slate-600">
            Kezdd el az építést az első családtag felvételével, vagy töltsd be a több házasságot és féltestvéreket bemutató Kovács–Nagy mintacsaládot.
          </p>
          <div className="mt-6 flex flex-wrap items-center justify-center gap-3">
            <button
              type="button"
              onClick={() => void onSeedSample()}
              title="Betölti a több házasságot és féltestvéreket bemutató magyar mintacsaládfát"
              className="inline-flex items-center gap-2 rounded-lg border border-slate-300 bg-white px-4 py-2.5 text-sm font-medium text-slate-800 hover:bg-slate-50"
            >
              <Sparkles className="h-4 w-4" />
              Minta családfa betöltése
            </button>
            <button
              type="button"
              onClick={() => onOpenQuickAdd({ type: 'root' })}
              title="Első családtag felvétele egy új családfához"
              className="inline-flex items-center gap-2 rounded-lg bg-emerald-700 px-4 py-2.5 text-sm font-medium text-white hover:bg-emerald-800"
            >
              <UserPlus className="h-4 w-4" />
              Első személy felvétele
            </button>
          </div>
        </div>
      </div>
    );
  }

  return (
    <div
      ref={viewportRef}
      onWheel={handleWheel}
      onMouseDown={handleMouseDown}
      onMouseMove={handleMouseMove}
      onMouseUp={handleMouseUp}
      onMouseLeave={handleMouseLeave}
      className={`relative h-[calc(100vh-124px)] min-h-[520px] w-full overflow-hidden rounded-xl border border-slate-200 bg-slate-50 select-none ${
        isDragging ? 'cursor-grabbing' : 'cursor-grab'
      }`}
      style={{
        backgroundImage:
          'radial-gradient(circle, rgba(148, 163, 184, 0.28) 1px, transparent 1px)',
        backgroundSize: '24px 24px',
      }}
    >
      {/* Bal felső vezérlősáv: Keresés és ugrás */}
      <div
        data-canvas-ui="true"
        className="absolute left-4 top-4 z-20 flex flex-wrap items-center gap-2"
      >
        <div className="relative">
          <div className="flex items-center rounded-lg border border-slate-200 bg-white shadow-sm">
            <Search className="ml-3 h-4 w-4 shrink-0 text-slate-400" />
            <input
              type="search"
              value={searchQuery}
              onFocus={() => setSearchOpen(true)}
              onBlur={() => {
                setTimeout(() => setSearchOpen(false), 160);
              }}
              onChange={(e) => {
                setSearchQuery(e.target.value);
                setSearchOpen(true);
              }}
              placeholder="Keresés név alapján a fán..."
              title="Írd be egy családtag nevét vagy születési nevét, majd kattints a találatra"
              aria-label="Keresés név alapján a családfán"
              className="w-56 rounded-lg bg-transparent py-2 pl-2.5 pr-3 text-xs text-slate-900 placeholder:text-slate-400 focus:outline-none sm:w-64"
            />
          </div>

          {searchOpen && searchQuery.trim() !== '' && (
            <div className="absolute left-0 right-0 top-full mt-1.5 overflow-hidden rounded-lg border border-slate-200 bg-white shadow-lg">
              {searchResults.length === 0 ? (
                <div className="px-3.5 py-2.5 text-xs text-slate-500">
                  Nincs ilyen nevű személy a családfában.
                </div>
              ) : (
                <ul className="divide-y divide-slate-100">
                  {searchResults.map((p) => (
                    <li key={p.id}>
                      <button
                        type="button"
                        onMouseDown={(e) => e.preventDefault()}
                        onClick={() => {
                          onSelectPerson(p.id);
                          focusPersonOnCanvas(p.id);
                          setSearchQuery('');
                          setSearchOpen(false);
                        }}
                        className="flex w-full items-center justify-between px-3.5 py-2 text-left text-xs hover:bg-emerald-50"
                      >
                        <span className="font-medium text-slate-900">{p.full_name}</span>
                        <span className="font-mono text-slate-500 tabular-nums">
                          {formatCardYears(p)}
                        </span>
                      </button>
                    </li>
                  ))}
                </ul>
              )}
            </div>
          )}
        </div>
      </div>

      {/* Jobb felső vezérlősáv: visszavonás, nagyítás, nyomtatás és teljes fa nézet */}
      <div
        data-canvas-ui="true"
        className="absolute right-4 top-4 z-20 flex flex-wrap items-center gap-2"
      >
        <button
          type="button"
          disabled={!undoState?.can_undo || undoBusy}
          onClick={() => void onUndo()}
          title={
            undoState?.can_undo && undoState.last_label
              ? `Utolsó lépés visszavonása: ${undoState.last_label} (Ctrl+Z)`
              : 'Jelenleg nincs visszavonható lépés'
          }
          aria-label="Utolsó lépés visszavonása"
          className="inline-flex items-center gap-1.5 rounded-lg border border-slate-200 bg-white px-3 py-2 text-xs font-medium text-slate-700 shadow-sm hover:bg-slate-50 disabled:cursor-not-allowed disabled:opacity-45 whitespace-nowrap shrink-0"
        >
          <Undo2 className="h-3.5 w-3.5" />
          Visszavonás
        </button>

        <div className="flex items-center overflow-hidden rounded-lg border border-slate-200 bg-white shadow-sm">
          <button
            type="button"
            onClick={() => zoomAtCenter(0.85)}
            title="Kicsinyítés (vagy görgess lefelé az egérrel)"
            aria-label="Kicsinyítés"
            className="px-2.5 py-2 text-slate-700 hover:bg-slate-50"
          >
            <Minus className="h-3.5 w-3.5" />
          </button>
          <span
            title="Aktuális nagyítás mértéke"
            className="border-x border-slate-200 px-2.5 py-2 font-mono text-xs text-slate-600 tabular-nums"
          >
            {Math.round(transform.scale * 100)}%
          </span>
          <button
            type="button"
            onClick={() => zoomAtCenter(1.18)}
            title="Nagyítás (vagy görgess felfelé az egérrel)"
            aria-label="Nagyítás"
            className="px-2.5 py-2 text-slate-700 hover:bg-slate-50"
          >
            <Plus className="h-3.5 w-3.5" />
          </button>
        </div>

        <button
          type="button"
          onClick={onPrint}
          title="A teljes családfa nyomtatása vagy PDF-be mentése"
          aria-label="Nyomtatás vagy PDF mentése"
          className="inline-flex items-center gap-1.5 rounded-lg border border-slate-200 bg-white px-3 py-2 text-xs font-medium text-slate-700 shadow-sm hover:bg-slate-50 whitespace-nowrap shrink-0"
        >
          <Printer className="h-3.5 w-3.5" />
          Nyomtatás
        </button>

        <button
          type="button"
          onClick={fitToView}
          title="Teljes családfa középre igazítása és áttekintése"
          aria-label="Teljes fa nézet"
          className="inline-flex items-center gap-1.5 rounded-lg border border-slate-200 bg-white px-3 py-2 text-xs font-medium text-slate-700 shadow-sm hover:bg-slate-50 whitespace-nowrap shrink-0"
        >
          <Maximize2 className="h-3.5 w-3.5" />
          Teljes fa nézet
        </button>
      </div>

      {/* Transzformált vászonréteg */}
      <div
        className="origin-top-left will-change-transform"
        style={{
          transform: `translate(${transform.x}px, ${transform.y}px) scale(${transform.scale})`,
          width: layout.width,
          height: layout.height,
        }}
      >
        {showGenerationBands && generationBands.map((band) => {
          const bandClass = band.kind === 'reference'
            ? 'bg-slate-200/45 border-slate-300/50'
            : band.kind === 'ancestor'
              ? 'bg-sky-100/45 border-sky-200/50'
              : band.kind === 'descendant'
                ? 'bg-emerald-100/40 border-emerald-200/50'
                : band.kind === 'conflict'
                  ? 'bg-amber-100/35 border-amber-200/50'
                  : 'bg-slate-100/30 border-slate-200/40';
          return (
            <div
              key={band.id}
              aria-hidden="true"
              className={`pointer-events-none absolute rounded-xl border ${bandClass}`}
              style={{ left: band.left, top: band.top, height: band.height, width: band.width }}
            >
              <span className="absolute left-2 top-1 rounded bg-white/80 px-1.5 py-0.5 text-[10px] font-medium text-slate-500">
                {band.label}
              </span>
            </div>
          );
        })}

        {/* Kapcsolati SVG réteg (gyűjtősínes vonalvezetés és kapcsolati középpontok) */}
        <svg
          width={layout.width}
          height={layout.height}
          className="pointer-events-none absolute inset-0 overflow-visible"
        >
          {/* 1. Leszármazási gyűjtősínek (gerinc + vízszintes gyűjtősín + gyermek ágak és nyilak) */}
          {[...visibleBuses]
            .sort(
              (a, b) =>
                Number(Boolean(!focusSet || focusSet.busIds.has(a.id))) -
                Number(Boolean(!focusSet || focusSet.busIds.has(b.id))),
            )
            .map((bus) => {
            const isStemHighlighted = !focusSet || focusSet.busIds.has(bus.id);
            const isStemVisible =
              !viewportBounds ||
              overlapsViewport(
                bus.anchorX,
                Math.min(bus.anchorY, bus.busY),
                bus.anchorX,
                Math.max(bus.anchorY, bus.busY),
                viewportBounds,
              );
            const stemColor =
              focusSet && isStemHighlighted
                ? '#0f766e'
                : bus.stemIsBiological
                  ? '#64748b'
                  : '#94a3b8';
            const stemOpacity = isStemHighlighted ? 1 : 0.22;

            return (
              <g key={bus.id}>
                {/* Kapcsolati középpont jelölő egyedülálló szülői ágnál (ha nincs párkapcsolati kör) */}
                {!bus.unionId && isStemVisible && (
                  <circle
                    cx={bus.anchorX}
                    cy={bus.anchorY}
                    r={3.5}
                    fill={stemColor}
                    fillOpacity={stemOpacity}
                    stroke="#ffffff"
                    strokeWidth={1.25}
                    style={{ pointerEvents: 'all' }}
                    className="transition-opacity duration-150"
                  >
                    <title>{bus.stemTooltip}</title>
                  </circle>
                )}

                {/* Közös függőleges leszármazási gerinc a középponttól a gyűjtősínig */}
                {isStemVisible && (
                  <>
                    <path
                      d={bus.stemPath}
                      fill="none"
                      stroke={stemColor}
                      strokeWidth={focusSet && isStemHighlighted ? 2.2 : 1.75}
                      strokeOpacity={stemOpacity}
                      strokeDasharray={bus.stemIsBiological ? undefined : '6 4'}
                      strokeLinecap="round"
                      className="transition-opacity duration-150"
                    />
                    <path
                      d={bus.stemPath}
                      fill="none"
                      stroke="transparent"
                      strokeWidth={14}
                      style={{ pointerEvents: 'stroke' }}
                    >
                      <title>{bus.stemTooltip}</title>
                    </path>
                  </>
                )}

                {/* Vízszintes gyűjtősín szakaszai a gyermekek felé */}
                {bus.segments
                  .filter(
                    (seg) =>
                      !viewportBounds ||
                      overlapsViewport(seg.x1, seg.y, seg.x2, seg.y, viewportBounds),
                  )
                  .map((seg) => {
                  const isSegHighlighted =
                    !focusSet || seg.edgeIds.some((eid) => focusSet.edgeIds.has(eid));
                  const segColor =
                    focusSet && isSegHighlighted
                      ? '#0f766e'
                      : seg.isBiological
                        ? '#64748b'
                        : '#94a3b8';
                  const segOpacity = isSegHighlighted ? 1 : 0.22;

                  return (
                    <g key={seg.id} className="transition-opacity duration-150">
                      <path
                        d={seg.svgPath}
                        fill="none"
                        stroke={segColor}
                        strokeWidth={focusSet && isSegHighlighted ? 2.2 : 1.75}
                        strokeOpacity={segOpacity}
                        strokeDasharray={seg.isBiological ? undefined : '6 4'}
                        strokeLinecap="round"
                      />
                      <path
                        d={seg.svgPath}
                        fill="none"
                        stroke="transparent"
                        strokeWidth={14}
                        style={{ pointerEvents: 'stroke' }}
                      >
                        <title>{bus.busTooltip}</title>
                      </path>
                    </g>
                  );
                })}

                {/* Elágazási csomópont a gerinc és a vízszintes gyűjtősín találkozásánál */}
                {bus.segments.length > 0 &&
                  (!viewportBounds ||
                    overlapsViewport(
                      bus.anchorX,
                      bus.busY,
                      bus.anchorX,
                      bus.busY,
                      viewportBounds,
                    )) && (
                  <circle
                    cx={bus.anchorX}
                    cy={bus.busY}
                    r={2.8}
                    fill={stemColor}
                    fillOpacity={stemOpacity}
                    style={{ pointerEvents: 'all' }}
                    className="transition-opacity duration-150"
                  >
                    <title>{bus.busTooltip}</title>
                  </circle>
                )}

                {/* Gyermekekhez leágazó függőleges vonalak és nyílhegyek */}
                {bus.children
                  .filter(
                    (edge) =>
                      !viewportBounds ||
                      overlapsViewport(
                        edge.arrowX,
                        Math.min(bus.busY, edge.arrowY),
                        edge.arrowX,
                        Math.max(bus.busY, edge.arrowY),
                        viewportBounds,
                      ),
                  )
                  .map((edge) => {
                  const isHighlighted = !focusSet || focusSet.edgeIds.has(edge.id);
                  const edgeColor =
                    focusSet && isHighlighted
                      ? '#0f766e'
                      : edge.isBiological
                        ? '#64748b'
                        : '#94a3b8';
                  const edgeOpacity = isHighlighted ? 1 : 0.22;

                  return (
                    <g key={edge.id} className="transition-opacity duration-150">
                      <path
                        d={edge.svgPath}
                        fill="none"
                        stroke={edgeColor}
                        strokeWidth={focusSet && isHighlighted ? 2.2 : 1.75}
                        strokeOpacity={edgeOpacity}
                        strokeDasharray={edge.isBiological ? undefined : '6 4'}
                        strokeLinecap="round"
                        strokeLinejoin="round"
                      />
                      {/* Lefelé, a gyermek kártyája felé mutató iránymutató nyílhegy */}
                      <path
                        d={`M ${edge.arrowX - 4.5} ${edge.arrowY - 8} L ${edge.arrowX} ${edge.arrowY - 1} L ${edge.arrowX + 4.5} ${edge.arrowY - 8} Z`}
                        fill={edgeColor}
                        fillOpacity={edgeOpacity}
                      />
                      <path
                        d={edge.svgPath}
                        fill="none"
                        stroke="transparent"
                        strokeWidth={14}
                        style={{ pointerEvents: 'stroke' }}
                      >
                        <title>{edge.tooltip}</title>
                      </path>
                    </g>
                  );
                })}
              </g>
            );
          })}

          {/* 2. Házastársi / élettársi kapcsolatok és kapcsolati középpontok */}
          {[...visibleUnions]
            .sort(
              (a, b) =>
                Number(Boolean(!focusSet || focusSet.unionIds.has(a.union.id))) -
                Number(Boolean(!focusSet || focusSet.unionIds.has(b.union.id))),
            )
            .map((lu) => {
            if (!lu.svgPath) return null;
            const isHighlighted = !focusSet || focusSet.unionIds.has(lu.union.id);
            const isBroken = lu.status === 'divorced' || lu.status === 'separated';
            const isPartner = lu.status === 'partner';
            return (
              <g
                key={lu.union.id}
                opacity={isHighlighted ? 1 : 0.25}
                className="transition-opacity duration-150"
              >
                <path
                  d={lu.svgPath}
                  fill="none"
                  stroke={isBroken ? '#b45309' : '#0f766e'}
                  strokeWidth={focusSet && isHighlighted ? 2.4 : 2}
                  strokeDasharray={isBroken ? '5 4' : isPartner ? '2 4' : undefined}
                  style={{ pointerEvents: 'stroke' }}
                >
                  <title>{lu.tooltip}</title>
                </path>
                <circle
                  cx={lu.anchorX}
                  cy={lu.anchorY}
                  r={4.5}
                  fill={isBroken ? '#fffbeb' : '#0f766e'}
                  stroke={isBroken ? '#b45309' : '#ffffff'}
                  strokeWidth={1.6}
                  style={{ pointerEvents: 'all' }}
                >
                  <title>{lu.tooltip}</title>
                </circle>
              </g>
            );
          })}
        </svg>

        {/* Kapcsolati állapotfeliratok (pl. Elváltak, Házasok) */}
        {visibleUnions.map((lu) => {
          if (!lu.p2 || !lu.label) return null;
          const isHighlighted = !focusSet || focusSet.unionIds.has(lu.union.id);
          const isBroken = lu.status === 'divorced' || lu.status === 'separated';
          return (
            <div
              key={`lbl-${lu.union.id}`}
              title={lu.tooltip}
              style={{
                left: lu.labelX,
                top: lu.labelY,
                transform: 'translateX(-50%)',
              }}
              className={`pointer-events-auto cursor-help absolute whitespace-nowrap rounded px-1.5 py-0.5 text-[11px] font-medium transition-opacity duration-150 ${
                isHighlighted ? 'opacity-100' : 'opacity-25'
              } ${
                isBroken
                  ? 'border border-amber-200/80 bg-amber-50/95 text-amber-800'
                  : 'border border-slate-200/70 bg-white/95 text-slate-600'
              }`}
            >
              {lu.label}
            </div>
          );
        })}

        {/* Személykártyák */}
        {visibleNodes.map((node) => {
          const { person } = node;
          const isSelected = person.id === selectedId;
          const isFocusedTarget = person.id === activeFocusId;
          const isInFocus = !focusSet || focusSet.personIds.has(person.id);
          const isDirectNeighbor = Boolean(focusSet && isInFocus && !isFocusedTarget);
          const pedigreePathCount = pedigreeCollapse.pathCounts.get(person.id) ?? 0;
          const isCollapsedAncestor = pedigreePathCount > 1;
          const pedigreePathLabel =
            pedigreePathCount >= 1000 ? '1000+ út' : `${pedigreePathCount} út`;
          const years = formatCardYears(person);
          const birthGeneration = classifyBirthGeneration(person.birth_date);
          const personUnions = unions
            .filter((u) => u.partner1_id === person.id || u.partner2_id === person.id)
            .map((u) => {
              const partnerId =
                u.partner1_id === person.id ? u.partner2_id : u.partner1_id;
              const partner = partnerId ? personById.get(partnerId) : undefined;
              return {
                ...u,
                partnerName: partner ? partner.full_name : null,
              };
            });

          return (
            <div
              key={person.id}
              data-person-card="true"
              onMouseEnter={() => setHoveredId(person.id)}
              onMouseLeave={() => setHoveredId((cur) => (cur === person.id ? null : cur))}
              style={{
                left: node.x,
                top: node.y,
                width: CARD_WIDTH,
              }}
              className={`absolute transition-opacity duration-150 ${
                isInFocus ? 'opacity-100' : 'opacity-40 hover:opacity-85'
              }`}
            >
              {unknownParentSlots.some((slot) => slot.child_id === person.id) && (
                <>
                  <div
                    title="A gyermek egyik szülője ismeretlenként van rögzítve."
                    className="absolute -top-[52px] left-1/2 z-10 -translate-x-1/2 whitespace-nowrap rounded-lg border-2 border-dashed border-slate-400 bg-slate-100 px-3 py-1.5 text-[11px] font-semibold text-slate-700 shadow-sm"
                  >
                    Ismeretlen szülő
                  </div>
                  <div
                    aria-hidden="true"
                    className="absolute -top-6 left-1/2 z-0 h-6 border-l-2 border-dashed border-slate-400"
                  />
                </>
              )}
              {isCollapsedAncestor && (
                <span
                  title={`Közös vér szerinti ős: legalább ${pedigreePathLabel} vezet hozzá a kijelölt személytől.`}
                  className="absolute -top-2 right-2 z-10 rounded-full border border-amber-300 bg-amber-100 px-2 py-0.5 text-[10px] font-semibold leading-4 text-amber-900 shadow-sm"
                >
                  Közös ős · {pedigreePathLabel}
                </span>
              )}
              <div
                role="button"
                tabIndex={0}
                title="Kattints a kijelöléshez és a gyorsgombokhoz, vagy kattints duplán az adatlap megnyitásához"
                onClick={(e) => {
                  e.stopPropagation();
                  onSelectPerson(person.id);
                }}
                onDoubleClick={(e) => {
                  e.stopPropagation();
                  onSelectPerson(person.id);
                  onOpenEditor(person.id);
                }}
                onKeyDown={(e) => {
                  if (e.key === 'Enter' || e.key === ' ') {
                    e.preventDefault();
                    onSelectPerson(person.id);
                  }
                }}
                className={`group flex h-[112px] w-full cursor-pointer items-center gap-3 rounded-xl border px-3.5 py-2.5 text-left transition-all ${genderCardAccent(
                  person.gender,
                  isFocusedTarget,
                  isDirectNeighbor,
                )}`}
              >
                {person.avatar_path ? (
                  <img
                    src={`/${person.avatar_path}?v=${encodeURIComponent(person.updated_at)}`}
                    alt={person.full_name}
                    referrerPolicy="no-referrer"
                    className={`h-12 w-12 shrink-0 rounded-full object-cover ${
                      person.gender === 'female'
                        ? 'ring-2 ring-rose-200'
                        : person.gender === 'male'
                          ? 'ring-2 ring-sky-200'
                          : 'ring-2 ring-slate-200'
                    }`}
                  />
                ) : (
                  <div
                    className={`flex h-12 w-12 shrink-0 items-center justify-center rounded-full text-sm font-semibold ${genderAvatarClasses(
                      person.gender,
                    )}`}
                  >
                    {getInitials(person.full_name)}
                  </div>
                )}

                <div className="min-w-0 flex-1">
                  <div className="flex min-w-0 items-center gap-1.5">
                    <div className="min-w-0 flex-1 truncate text-sm font-semibold text-slate-900">
                      {person.full_name}
                    </div>
                    {relativeGenerations[person.id]?.conflict ? (
                      <span title="A személy több, eltérő generációs távolságú rokonsági útvonalon is elérhető G0-ból." className="shrink-0 rounded bg-amber-100 px-1.5 py-0.5 text-[10px] font-semibold text-amber-800">G!</span>
                    ) : relativeGenerations[person.id]?.level !== null && relativeGenerations[person.id]?.level !== undefined ? (
                      <span title="Generációs szint a beállított G0 referencia-személyhez képest." className="shrink-0 rounded bg-slate-100 px-1.5 py-0.5 font-mono text-[10px] font-semibold text-slate-700">{formatGeneration(relativeGenerations[person.id].level!)}</span>
                    ) : (
                      <span title="Ehhez a személyhez nem vezet rokonsági útvonal a G0 referencia-személytől." className="shrink-0 rounded bg-slate-100 px-1.5 py-0.5 font-mono text-[10px] font-semibold text-slate-500">G?</span>
                    )}
                  </div>
                  {person.birth_name && person.birth_name !== person.full_name && (
                    <div className="truncate text-[11px] text-slate-500">
                      szül. {person.birth_name}
                    </div>
                  )}
                  <div className="mt-1 flex min-w-0 items-center gap-1.5 text-xs text-slate-500">
                    <span className="shrink-0 font-mono tabular-nums">{years}</span>
                    <span aria-hidden="true">·</span>
                    <span className="truncate">{GENDER_LABELS[person.gender]}</span>
                  </div>
                  {showBirthGenerationLabels && birthGeneration && (
                    <div className="mt-1 flex min-w-0">
                      <span
                        title={`${birthGeneration.label} (${birthGeneration.range})`}
                        className={`max-w-full truncate rounded px-1.5 py-0.5 text-[10px] font-semibold ${BIRTH_GENERATION_BADGE_CLASSES[birthGeneration.tone]}`}
                      >
                        {birthGeneration.shortLabel}
                      </span>
                    </div>
                  )}
                </div>
              </div>

              {/* Kijelölt kártya gyorsműveletei */}
              {isSelected && (
                <div
                  data-canvas-ui="true"
                  className="mt-2 flex flex-wrap items-center justify-center gap-1 rounded-xl border border-slate-200 bg-white p-1.5 shadow-lg"
                >
                  <button
                    type="button"
                    title="Új vagy meglévő szülő hozzáadása ehhez a személyhez"
                    onClick={(e) => {
                      e.stopPropagation();
                      onOpenQuickAdd({
                        type: 'parent',
                        targetId: person.id,
                        targetName: person.full_name,
                      });
                    }}
                    className="inline-flex items-center gap-1 rounded-lg px-2 py-1 text-[11px] font-medium text-slate-700 hover:bg-slate-100 whitespace-nowrap"
                  >
                    <Plus className="h-3 w-3 text-emerald-700" />
                    Szülő
                  </button>
                  <button
                    type="button"
                    title="Ismeretlen szülői hely rögzítése ehhez a gyermekhez"
                    onClick={(e) => {
                      e.stopPropagation();
                      void onAddUnknownParent(person.id);
                    }}
                    className="inline-flex items-center gap-1 rounded-lg px-2 py-1 text-[11px] font-medium text-slate-700 hover:bg-slate-100 whitespace-nowrap"
                  >
                    <Plus className="h-3 w-3 text-slate-500" />
                    Ismeretlen szülő
                  </button>
                  <button
                    type="button"
                    title="Gyermek hozzáadása ehhez a személyhez (választható párkapcsolathoz is)"
                    onClick={(e) => {
                      e.stopPropagation();
                      onOpenQuickAdd({
                        type: 'child',
                        targetId: person.id,
                        targetName: person.full_name,
                        unions: personUnions,
                      });
                    }}
                    className="inline-flex items-center gap-1 rounded-lg px-2 py-1 text-[11px] font-medium text-slate-700 hover:bg-slate-100 whitespace-nowrap"
                  >
                    <Plus className="h-3 w-3 text-emerald-700" />
                    Gyermek
                  </button>
                  <button
                    type="button"
                    title="Házastárs vagy élettárs hozzáadása ehhez a személyhez"
                    onClick={(e) => {
                      e.stopPropagation();
                      onOpenQuickAdd({
                        type: 'partner',
                        targetId: person.id,
                        targetName: person.full_name,
                      });
                    }}
                    className="inline-flex items-center gap-1 rounded-lg px-2 py-1 text-[11px] font-medium text-slate-700 hover:bg-slate-100 whitespace-nowrap"
                  >
                    <Plus className="h-3 w-3 text-emerald-700" />
                    Társ
                  </button>
                  <button
                    type="button"
                    title="Személy adatainak, portréképének és kapcsolatainak szerkesztése"
                    onClick={(e) => {
                      e.stopPropagation();
                      onOpenEditor(person.id);
                    }}
                    className="inline-flex items-center gap-1 rounded-lg bg-emerald-700 px-2.5 py-1 text-[11px] font-medium text-white hover:bg-emerald-800 whitespace-nowrap"
                  >
                    <Pencil className="h-3 w-3" />
                    Szerkesztés
                  </button>
                </div>
              )}
            </div>
          );
        })}
      </div>

      {/* Barátságos kezdő tipp 1 fős fánál, illetve alsó jelmagyarázat */}
      {persons.length === 1 ? (
        <div
          data-canvas-ui="true"
          className="pointer-events-none absolute bottom-4 left-1/2 z-10 w-[min(92%,560px)] -translate-x-1/2 rounded-xl border border-emerald-200 bg-white/95 px-4 py-2.5 text-center text-xs text-slate-700 shadow-sm"
        >
          <span className="font-semibold text-emerald-800">Tipp a kezdéshez:</span>{' '}
          kattints a kártyára, majd az alatta megjelenő <span className="font-semibold">+ Szülő</span>,{' '}
          <span className="font-semibold">+ Gyermek</span> vagy{' '}
          <span className="font-semibold">+ Társ</span> gombokkal egyszerűen bővítheted a családfát.
        </div>
      ) : (
        <div
          data-canvas-ui="true"
          className="pointer-events-none absolute bottom-3 left-4 z-10 hidden flex-wrap items-center gap-3 rounded-lg border border-slate-200/80 bg-white/95 px-3 py-1.5 text-[11px] text-slate-600 shadow-xs sm:flex"
        >
          <span className="inline-flex items-center gap-1.5">
            <span className="inline-block h-0.5 w-4 bg-slate-500" aria-hidden="true" />
            <span>Nyíl: szülőtől a gyermek felé (vér szerinti)</span>
          </span>
          <span aria-hidden="true">·</span>
          <span className="inline-flex items-center gap-1.5">
            <span
              className="inline-block w-4 border-t-2 border-dashed border-slate-400"
              aria-hidden="true"
            />
            <span>Szaggatott ág: nem vérszerinti</span>
          </span>
          <span aria-hidden="true">·</span>
          <span>Rámutatással vagy kattintással kiemeled a közvetlen kapcsolatokat</span>
          <span aria-hidden="true">·</span>
          <span className="inline-flex items-center gap-1.5">
            <span className="rounded-full border border-amber-300 bg-amber-100 px-1.5 py-0.5 text-[10px] font-semibold text-amber-900">
              Közös ős
            </span>
            <span>Több vér szerinti útvonal</span>
          </span>
        </div>
      )}
    </div>
  );
}
