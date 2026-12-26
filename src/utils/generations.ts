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
 * Non-tree edges are then checked for inconsistent alternate paths. Conflicts
 * propagate only down the spanning tree, so a cycle cannot be walked repeatedly
 * to manufacture new levels for otherwise separate branches.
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
  const treeChildren = new Map<string, string[]>();
  for (const person of persons) treeChildren.set(person.id, []);

  // Assign exactly one level to each person; never revisit a node at another level.
  const queue = [referencePersonId];
  levels.set(referencePersonId, 0);
  for (let cursor = 0; cursor < queue.length; cursor += 1) {
    const currentId = queue[cursor];
    const currentLevel = levels.get(currentId)!;
    for (const edge of adjacent.get(currentId) ?? []) {
      if (levels.has(edge.id)) continue;
      levels.set(edge.id, currentLevel + edge.delta);
      treeChildren.get(currentId)!.push(edge.id);
      queue.push(edge.id);
    }
  }

  // Any inconsistent non-tree edge closes a cycle with a different signed
  // distance. G0 is always authoritative and is never marked as conflicted.
  const conflicts = new Set<string>();
  for (const [personId, edges] of adjacent) {
    const personLevel = levels.get(personId);
    if (personLevel === undefined) continue;
    for (const edge of edges) {
      const neighborLevel = levels.get(edge.id);
      if (neighborLevel === undefined || personLevel + edge.delta === neighborLevel) continue;
      if (personId !== referencePersonId) conflicts.add(personId);
      if (edge.id !== referencePersonId) conflicts.add(edge.id);
    }
  }

  // If a person has two valid levels, every branch attached below that person
  // through the spanning tree inherits the same ambiguity. Other G0 branches
  // remain untouched.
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
