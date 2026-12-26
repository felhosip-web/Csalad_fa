import type { ParentChild, Person, UnionRecord } from '../types/family';

export interface RelativeGeneration {
  level: number | null;
  conflict: boolean;
}

/**
 * Computes signed generation distance from a selected G0 person.
 * Parents are +1, children are -1; partners remain on the same level (0).
 *
 * A breadth-first spanning tree assigns one stable level per reachable person.
 * Inconsistent non-tree edges identify alternate paths with different levels.
 * Binary-lifting LCA lookup and ancestor skipping mark each affected tree path
 * at most once, avoiding repeated walks around relationship cycles.
 */
export function computeRelativeGenerations(
  persons: Person[],
  relations: ParentChild[],
  unions: UnionRecord[],
  referencePersonId: string | null,
): Record<string, RelativeGeneration> {
  const result = Object.create(null) as Record<string, RelativeGeneration>;
  for (const person of persons) result[person.id] = { level: null, conflict: false };
  if (
    !referencePersonId ||
    !Object.prototype.hasOwnProperty.call(result, referencePersonId)
  ) {
    return result;
  }

  const adjacent = new Map<string, Array<{ id: string; delta: number }>>();
  for (const person of persons) adjacent.set(person.id, []);
  for (const relation of relations) {
    if (!adjacent.has(relation.parent_id) || !adjacent.has(relation.child_id)) continue;
    adjacent.get(relation.parent_id)!.push({ id: relation.child_id, delta: -1 });
    adjacent.get(relation.child_id)!.push({ id: relation.parent_id, delta: 1 });
  }

  for (const union of unions) {
    if (!union.partner2_id || !adjacent.has(union.partner1_id) || !adjacent.has(union.partner2_id)) continue;
    adjacent.get(union.partner1_id)!.push({ id: union.partner2_id, delta: 0 });
    adjacent.get(union.partner2_id)!.push({ id: union.partner1_id, delta: 0 });
  }

  const levels = new Map<string, number>();
  const parents = new Map<string, string>();
  const depths = new Map<string, number>();
  const treeChildren = new Map<string, string[]>();
  const maxBits = Math.ceil(Math.log2(Math.max(1, persons.length))) + 1;
  const ancestors = new Map<string, string[]>();

  for (const person of persons) treeChildren.set(person.id, []);
  levels.set(referencePersonId, 0);
  parents.set(referencePersonId, referencePersonId);
  depths.set(referencePersonId, 0);
  ancestors.set(referencePersonId, Array(maxBits).fill(referencePersonId));

  // Assign exactly one level to each person; never revisit a node at another level.
  const queue = [referencePersonId];
  for (let cursor = 0; cursor < queue.length; cursor += 1) {
    const currentId = queue[cursor];
    const currentLevel = levels.get(currentId)!;
    for (const edge of adjacent.get(currentId) ?? []) {
      if (levels.has(edge.id)) continue;

      levels.set(edge.id, currentLevel + edge.delta);
      parents.set(edge.id, currentId);
      depths.set(edge.id, depths.get(currentId)! + 1);
      treeChildren.get(currentId)!.push(edge.id);

      const jumps = [currentId];
      for (let bit = 1; bit < maxBits; bit += 1) {
        const previous = jumps[bit - 1];
        jumps.push(ancestors.get(previous)?.[bit - 1] ?? referencePersonId);
      }
      ancestors.set(edge.id, jumps);
      queue.push(edge.id);
    }
  }

  function lowestCommonAncestor(firstId: string, secondId: string): string {
    let first = firstId;
    let second = secondId;
    let firstDepth = depths.get(first)!;
    let secondDepth = depths.get(second)!;

    if (firstDepth < secondDepth) {
      [first, second] = [second, first];
      [firstDepth, secondDepth] = [secondDepth, firstDepth];
    }

    let difference = firstDepth - secondDepth;
    for (let bit = 0; difference > 0; bit += 1) {
      if (difference % 2 === 1) first = ancestors.get(first)![bit];
      difference = Math.floor(difference / 2);
    }
    if (first === second) return first;

    for (let bit = maxBits - 1; bit >= 0; bit -= 1) {
      const firstAncestor = ancestors.get(first)![bit];
      const secondAncestor = ancestors.get(second)![bit];
      if (firstAncestor !== secondAncestor) {
        first = firstAncestor;
        second = secondAncestor;
      }
    }
    return parents.get(first)!;
  }

  // Skip already marked ancestors so all cycle paths together require at most
  // linear marking work, even when many non-tree edges share the same path.
  const skipParent = new Map<string, string>();
  for (const id of levels.keys()) skipParent.set(id, id);

  function findUnmarked(startId: string): string {
    let current = startId;
    while (skipParent.get(current)! !== current) {
      current = skipParent.get(current)!;
    }
    const root = current;

    current = startId;
    while (skipParent.get(current)! !== current) {
      const next = skipParent.get(current)!;
      skipParent.set(current, root);
      current = next;
    }
    return root;
  }

  const conflicts = new Set<string>();

  function markPathToAncestor(startId: string, ancestorId: string): void {
    let current = findUnmarked(startId);
    const ancestorDepth = depths.get(ancestorId)!;
    while (depths.get(current)! > ancestorDepth) {
      conflicts.add(current);
      skipParent.set(current, parents.get(current)!);
      current = findUnmarked(current);
    }
  }

  // An inconsistent edge closes a non-zero-weight cycle. Mark only the
  // spanning-tree path below its LCA: the LCA itself still has its unique
  // simple path from G0, and unrelated branches below it stay unambiguous.
  for (const [personId, edges] of adjacent) {
    const personLevel = levels.get(personId);
    if (personLevel === undefined) continue;
    for (const edge of edges) {
      const neighborLevel = levels.get(edge.id);
      if (neighborLevel === undefined || personLevel + edge.delta === neighborLevel) continue;

      const lca = lowestCommonAncestor(personId, edge.id);
      markPathToAncestor(personId, lca);
      markPathToAncestor(edge.id, lca);
    }
  }

  // Descendants attached below an ambiguous path inherit that ambiguity;
  // unrelated branches from G0 remain unambiguous.
  const conflictQueue = [...conflicts];
  for (let cursor = 0; cursor < conflictQueue.length; cursor += 1) {
    const currentId = conflictQueue[cursor];
    for (const childId of treeChildren.get(currentId) ?? []) {
      if (childId === referencePersonId || conflicts.has(childId)) continue;
      conflicts.add(childId);
      conflictQueue.push(childId);
    }
  }

  for (const person of persons) {
    const level = levels.get(person.id);
    result[person.id] = conflicts.has(person.id)
      ? { level: null, conflict: true }
      : { level: level ?? null, conflict: false };
  }
  return result;
}

export function formatGeneration(level: number): string {
  return level > 0 ? `G+${level}` : level < 0 ? `G${level}` : 'G0';
}


export interface GenerationBandSegment {
  id: string;
  top: number;
  height: number;
  left: number;
  width: number;
  label: string;
  kind: 'reference' | 'ancestor' | 'descendant' | 'conflict' | 'unknown';
}

/**
 * Builds background segments from computed relative generations rather than
 * the layout engine's independent row-generation numbers. Mixed visual rows
 * are split into adjacent segments so one level never paints over another.
 */
export function computeGenerationBandSegments(
  nodes: Array<{ person: { id: string }; x: number; y: number }>,
  relativeGenerations: Record<string, RelativeGeneration>,
  cardWidth: number,
  cardHeight: number,
  padding = 14,
): GenerationBandSegment[] {
  const rows = new Map<number, Array<{ id: string; x: number; kind: GenerationBandSegment['kind']; key: string; label: string }>>();

  for (const node of nodes) {
    const item = relativeGenerations[node.person.id];
    let kind: GenerationBandSegment['kind'];
    let key: string;
    let label: string;

    if (item?.conflict) {
      kind = 'conflict';
      key = 'conflict';
      label = 'Eltérő útvonalak';
    } else if (item?.level === null || item?.level === undefined) {
      kind = 'unknown';
      key = 'unknown';
      label = 'Nem kapcsolódik G0-hoz';
    } else {
      kind = item.level === 0 ? 'reference' : item.level > 0 ? 'ancestor' : 'descendant';
      key = `level:${item.level}`;
      label = formatGeneration(item.level);
    }

    const row = rows.get(node.y) ?? [];
    row.push({ id: node.person.id, x: node.x, kind, key, label });
    rows.set(node.y, row);
  }

  const segments: GenerationBandSegment[] = [];
  for (const [rowY, rowNodes] of rows) {
    rowNodes.sort((a, b) => a.x - b.x);
    let group: typeof rowNodes = [];

    const flush = () => {
      if (group.length === 0) return;
      const first = group[0];
      const last = group[group.length - 1];
      const left = Math.max(0, first.x - padding);
      const right = last.x + cardWidth + padding;
      segments.push({
        id: `${rowY}:${first.id}:${last.id}`,
        top: rowY - padding,
        height: cardHeight + padding * 2,
        left,
        width: right - left,
        label: first.label,
        kind: first.kind,
      });
      group = [];
    };

    for (const node of rowNodes) {
      if (group.length > 0 && group[group.length - 1].key !== node.key) flush();
      group.push(node);
    }
    flush();
  }

  return segments;
}
