import type { ParentChild, Person, UnionRecord } from '../types/family';

export interface RelativeGeneration {
  level: number | null;
  conflict: boolean;
}

interface RelationshipEdge {
  id: number;
  from: string;
  to: string;
  delta: number;
}

interface AdjacentEdge {
  id: string;
  delta: number;
  edgeId: number;
}

/**
 * Computes signed generation distance from a selected G0 person.
 * Parents are +1, children are -1; partners remain on the same level (0).
 *
 * A BFS assigns one potential to each reachable person. Tarjan's iterative
 * vertex-biconnected-component algorithm then finds the blocks containing
 * inconsistent weighted cycles. Every person in such a block except its
 * entry articulation has an alternate path with a different generation
 * distance. Ambiguity propagates through the BFS tree to attached branches.
 * The work is O(V + E), independent of the number of repeated graph walks.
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

  const adjacent = new Map<string, AdjacentEdge[]>();
  for (const person of persons) adjacent.set(person.id, []);

  const relationshipEdges: RelationshipEdge[] = [];
  function addEdge(from: string, to: string, delta: number): void {
    if (!adjacent.has(from) || !adjacent.has(to)) return;
    const id = relationshipEdges.length;
    relationshipEdges.push({ id, from, to, delta });
    adjacent.get(from)!.push({ id: to, delta, edgeId: id });
    adjacent.get(to)!.push({ id: from, delta: -delta, edgeId: id });
  }

  for (const relation of relations) {
    addEdge(relation.parent_id, relation.child_id, -1);
  }
  for (const union of unions) {
    if (union.partner2_id) addEdge(union.partner1_id, union.partner2_id, 0);
  }

  const levels = new Map<string, number>();
  const treeChildren = new Map<string, string[]>();
  for (const person of persons) treeChildren.set(person.id, []);
  levels.set(referencePersonId, 0);

  const queue = [referencePersonId];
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

  // Iterative Tarjan traversal avoids call-stack limits on long family trees.
  interface DfsFrame {
    id: string;
    parentId: string | null;
    parentEdgeId: number | null;
    nextEdgeIndex: number;
  }

  const discovery = new Map<string, number>();
  const low = new Map<string, number>();
  const edgeStack: number[] = [];
  const components: number[][] = [];
  const selfLoopConflicts = new Set<string>();
  let clock = 0;

  discovery.set(referencePersonId, ++clock);
  low.set(referencePersonId, clock);
  const dfsStack: DfsFrame[] = [{
    id: referencePersonId,
    parentId: null,
    parentEdgeId: null,
    nextEdgeIndex: 0,
  }];

  while (dfsStack.length > 0) {
    const frame = dfsStack[dfsStack.length - 1];
    const edges = adjacent.get(frame.id) ?? [];

    if (frame.nextEdgeIndex < edges.length) {
      const edge = edges[frame.nextEdgeIndex++];
      if (edge.edgeId === frame.parentEdgeId) continue;

      if (edge.id === frame.id) {
        if (edge.delta !== 0) selfLoopConflicts.add(frame.id);
        continue;
      }

      if (!discovery.has(edge.id)) {
        edgeStack.push(edge.edgeId);
        const childDiscovery = ++clock;
        discovery.set(edge.id, childDiscovery);
        low.set(edge.id, childDiscovery);
        dfsStack.push({
          id: edge.id,
          parentId: frame.id,
          parentEdgeId: edge.edgeId,
          nextEdgeIndex: 0,
        });
      } else if (discovery.get(edge.id)! < discovery.get(frame.id)!) {
        edgeStack.push(edge.edgeId);
        low.set(frame.id, Math.min(low.get(frame.id)!, discovery.get(edge.id)!));
      }
      continue;
    }

    dfsStack.pop();
    if (frame.parentId !== null && frame.parentEdgeId !== null) {
      const parentId = frame.parentId;
      low.set(parentId, Math.min(low.get(parentId)!, low.get(frame.id)!));

      if (low.get(frame.id)! >= discovery.get(parentId)!) {
        const component: number[] = [];
        while (edgeStack.length > 0) {
          const edgeId = edgeStack.pop()!;
          component.push(edgeId);
          if (edgeId === frame.parentEdgeId) break;
        }
        if (component.length > 0) components.push(component);
      }
    }
  }

  const blockVertices: string[][] = [];
  const blocksByVertex = new Map<string, number[]>();
  const inconsistentBlocks = new Set<number>();

  for (let blockId = 0; blockId < components.length; blockId += 1) {
    const vertices = new Set<string>();
    let inconsistent = false;

    for (const edgeId of components[blockId]) {
      const edge = relationshipEdges[edgeId];
      vertices.add(edge.from);
      vertices.add(edge.to);
      if (levels.get(edge.from)! + edge.delta !== levels.get(edge.to)!) {
        inconsistent = true;
      }
    }

    const vertexList = [...vertices];
    blockVertices.push(vertexList);
    if (inconsistent) inconsistentBlocks.add(blockId);

    for (const vertexId of vertexList) {
      const memberships = blocksByVertex.get(vertexId) ?? [];
      memberships.push(blockId);
      blocksByVertex.set(vertexId, memberships);
    }
  }

  // Traverse the block-cut tree from G0. The entry articulation has one
  // unique path from G0 and must not be marked by a cycle below that point.
  type BlockTraversalNode =
    | { kind: 'vertex'; id: string }
    | { kind: 'block'; id: number; entryId: string };

  const blockQueue: BlockTraversalNode[] = [];
  const rootBlocks = blocksByVertex.get(referencePersonId) ?? [];
  if (rootBlocks.length > 1) {
    blockQueue.push({ kind: 'vertex', id: referencePersonId });
  } else if (rootBlocks.length === 1) {
    blockQueue.push({ kind: 'block', id: rootBlocks[0], entryId: referencePersonId });
  }

  const visitedBlocks = new Set<number>();
  const visitedArticulations = new Set<string>();
  const conflicts = new Set<string>(selfLoopConflicts);
  conflicts.delete(referencePersonId);

  for (let cursor = 0; cursor < blockQueue.length; cursor += 1) {
    const current = blockQueue[cursor];

    if (current.kind === 'vertex') {
      if (visitedArticulations.has(current.id)) continue;
      visitedArticulations.add(current.id);
      for (const blockId of blocksByVertex.get(current.id) ?? []) {
        if (!visitedBlocks.has(blockId)) {
          blockQueue.push({ kind: 'block', id: blockId, entryId: current.id });
        }
      }
      continue;
    }

    if (visitedBlocks.has(current.id)) continue;
    visitedBlocks.add(current.id);

    if (inconsistentBlocks.has(current.id)) {
      for (const vertexId of blockVertices[current.id]) {
        if (vertexId !== current.entryId && vertexId !== referencePersonId) {
          conflicts.add(vertexId);
        }
      }
    }

    for (const vertexId of blockVertices[current.id]) {
      if (
        vertexId !== current.entryId &&
        (blocksByVertex.get(vertexId)?.length ?? 0) > 1 &&
        !visitedArticulations.has(vertexId)
      ) {
        blockQueue.push({ kind: 'vertex', id: vertexId });
      }
    }
  }

  // Every branch attached below an ambiguous person inherits the ambiguity.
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
      const topPadding = Math.max(padding, 24);
      segments.push({
        id: `${rowY}:${first.id}:${last.id}`,
        top: rowY - topPadding,
        height: cardHeight + topPadding + padding,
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
