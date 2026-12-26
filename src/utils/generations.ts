import type { ParentChild, Person, UnionRecord } from '../types/family';

export interface RelativeGeneration {
  level: number | null;
  conflict: boolean;
}

/**
 * Computes signed generation distance from a selected G0 person.
 * Parents are +1, children are -1; partners remain on the same level (0).
 * Every reachable path is considered (bounded by the number of people) so
 * pedigree collapse / inconsistent paths are surfaced instead of guessed.
 */
export function computeRelativeGenerations(
  persons: Person[],
  relations: ParentChild[],
  unions: UnionRecord[],
  referencePersonId: string | null,
): Record<string, RelativeGeneration> {
  const result: Record<string, RelativeGeneration> = {};
  for (const person of persons) result[person.id] = { level: null, conflict: false };
  if (!referencePersonId || !result[referencePersonId]) return result;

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

  const levels = new Map<string, Set<number>>();
  for (const person of persons) levels.set(person.id, new Set());
  const queue: Array<{ id: string; level: number }> = [{ id: referencePersonId, level: 0 }];
  const visited = new Set<string>();
  const limit = Math.max(1, persons.length);

  while (queue.length) {
    const current = queue.shift()!;
    const stateKey = current.id + ':' + current.level;
    if (visited.has(stateKey) || Math.abs(current.level) > limit) continue;
    visited.add(stateKey);
    levels.get(current.id)!.add(current.level);
    for (const edge of adjacent.get(current.id) ?? []) {
      const next = current.level + edge.delta;
      if (Math.abs(next) <= limit) queue.push({ id: edge.id, level: next });
    }
  }

  for (const person of persons) {
    const found = levels.get(person.id)!;
    result[person.id] = found.size === 1
      ? { level: [...found][0], conflict: false }
      : { level: null, conflict: found.size > 1 };
  }
  return result;
}

export function formatGeneration(level: number): string {
  return level > 0 ? `G+${level}` : level < 0 ? `G${level}` : 'G0';
}
