import test from 'node:test';
import assert from 'node:assert/strict';
import { computeGenerationBandSegments, computeRelativeGenerations, formatGeneration } from './generations';
import { classifyBirthGeneration } from './birthGenerations';

const person = (id: string) => ({ id } as never);
const relation = (parent_id: string, child_id: string) => ({ parent_id, child_id } as never);
const union = (partner1_id: string, partner2_id: string) => ({ partner1_id, partner2_id } as never);

test('computes ancestor/descendant levels and keeps partners on the same level', () => {
  const result = computeRelativeGenerations(
    ['grandparent', 'parent', 'root', 'child', 'spouse'].map(person),
    [relation('grandparent', 'parent'), relation('parent', 'root'), relation('root', 'child')],
    [union('root', 'spouse')],
    'root',
  );
  assert.equal(result.grandparent.level, 2);
  assert.equal(result.parent.level, 1);
  assert.equal(result.root.level, 0);
  assert.equal(result.child.level, -1);
  assert.equal(result.spouse.level, 0);
  assert.equal(result.grandparent.conflict, false);
});

test('marks different valid relationship paths as a conflict', () => {
  const result = computeRelativeGenerations(
    ['g0', 'a', 'b', 'x'].map(person),
    [relation('g0', 'a'), relation('a', 'x'), relation('g0', 'b'), relation('b', 'x'), relation('g0', 'x')],
    [],
    'g0',
  );
  assert.equal(result.x.conflict, true);
  assert.equal(result.x.level, null);
});

test('formats signed levels', () => {
  assert.equal(formatGeneration(0), 'G0');
  assert.equal(formatGeneration(2), 'G+2');
  assert.equal(formatGeneration(-3), 'G-3');
});

test('keeps G0 and an attached branch stable when another branch forms a cycle', () => {
  const result = computeRelativeGenerations(
    ['root', 'a', 'x', 'leaf', 'below-x'].map(person),
    [
      relation('root', 'a'),
      relation('a', 'x'),
      relation('root', 'x'),
      relation('root', 'leaf'),
      relation('x', 'below-x'),
    ],
    [],
    'root',
  );

  assert.deepEqual(result.root, { level: 0, conflict: false });
  assert.equal(result.a.conflict, true);
  assert.equal(result.x.conflict, true);
  assert.equal(result['below-x'].conflict, true);
  assert.deepEqual(result.leaf, { level: -1, conflict: false });
});

test('marks every person on an unequal-length alternate-path cycle', () => {
  const result = computeRelativeGenerations(
    ['root', 'a', 'b', 'x', 'c', 'leaf'].map(person),
    [
      relation('root', 'a'),
      relation('a', 'b'),
      relation('b', 'x'),
      relation('root', 'c'),
      relation('c', 'x'),
      relation('root', 'leaf'),
    ],
    [],
    'root',
  );

  for (const id of ['a', 'b', 'c', 'x']) {
    assert.equal(result[id].conflict, true, id);
    assert.equal(result[id].level, null, id);
  }
  assert.deepEqual(result.root, { level: 0, conflict: false });
  assert.deepEqual(result.leaf, { level: -1, conflict: false });
});

test('does not mark the LCA or its unrelated descendants when a lower branch forms a cycle', () => {
  const result = computeRelativeGenerations(
    ['root', 'a', 'b', 'c', 'd', 'leaf'].map(person),
    [
      relation('root', 'a'),
      relation('a', 'b'),
      relation('a', 'c'),
      relation('b', 'c'),
      relation('a', 'd'),
      relation('b', 'leaf'),
    ],
    [],
    'root',
  );

  assert.deepEqual(result.root, { level: 0, conflict: false });
  assert.deepEqual(result.a, { level: -1, conflict: false });
  assert.equal(result.b.conflict, true);
  assert.equal(result.c.conflict, true);
  assert.equal(result.leaf.conflict, true);
  assert.deepEqual(result.d, { level: -2, conflict: false });
});

test('builds generation bands from relative levels and splits mixed visual rows', () => {
  const nodes = [
    { person: { id: 'g0' }, x: 100, y: 100 },
    { person: { id: 'spouse' }, x: 350, y: 100 },
    { person: { id: 'ancestor' }, x: 600, y: 100 },
    { person: { id: 'child' }, x: 900, y: 100 },
    { person: { id: 'grandchild' }, x: 100, y: 312 },
  ];
  const relative = {
    g0: { level: 0, conflict: false },
    spouse: { level: 0, conflict: false },
    ancestor: { level: 1, conflict: false },
    child: { level: -1, conflict: false },
    grandchild: { level: -2, conflict: false },
  };

  const bands = computeGenerationBandSegments(nodes, relative, 228, 112);
  assert.equal(bands.length, 4);
  assert.deepEqual(
    bands.map((band) => ({ label: band.label, left: band.left, width: band.width, top: band.top })),
    [
      { label: 'G0', left: 86, width: 506, top: 76 },
      { label: 'G+1', left: 586, width: 256, top: 76 },
      { label: 'G-1', left: 886, width: 256, top: 76 },
      { label: 'G-2', left: 86, width: 256, top: 288 },
    ],
  );
});

test('handles prototype-like person IDs without inherited object-key collisions', () => {
  const result = computeRelativeGenerations(
    ['root', 'constructor', '__proto__'].map(person),
    [relation('root', 'constructor'), relation('root', '__proto__')],
    [],
    'root',
  );

  assert.equal(Object.getPrototypeOf(result), null);
  assert.deepEqual(result.constructor, { level: -1, conflict: false });
  assert.deepEqual(result['__proto__'], { level: -1, conflict: false });

  const unknownReference = computeRelativeGenerations(
    ['root'].map(person),
    [],
    [],
    'constructor',
  );
  assert.deepEqual(unknownReference.root, { level: null, conflict: false });
});

test('traverses a long family line with bounded linear graph work', () => {
  const ids = Array.from({ length: 1500 }, (_, index) => `person-${index}`);
  const relations = ids.slice(1).map((id, index) => relation(ids[index], id));
  const result = computeRelativeGenerations(ids.map(person), relations, [], ids[0]);

  assert.equal(result[ids[0]].level, 0);
  assert.equal(result[ids[ids.length - 1]].level, -(ids.length - 1));
  assert.equal(result[ids[ids.length - 1]].conflict, false);
});


test('classifies historical birth years and every modern generation boundary', () => {
  const cases: Array<[string, string | null]> = [
    ['1799', 'pre-1800'],
    ['1800', 'early-19th'],
    ['1829', 'early-19th'],
    ['1830', 'mid-late-19th'],
    ['1889', 'mid-late-19th'],
    ['1890', 'lost'],
    ['1900', 'lost'],
    ['1901', 'greatest'],
    ['1927', 'greatest'],
    ['1928', 'silent'],
    ['1945', 'silent'],
    ['1946', 'boomer'],
    ['1964', 'boomer'],
    ['1965', 'x'],
    ['1980', 'x'],
    ['1981', 'y'],
    ['1996', 'y'],
    ['1997', 'z'],
    ['2012', 'z'],
    ['2013', 'alpha'],
    ['2024', 'alpha'],
    ['2025', 'beta'],
    ['2039', 'beta'],
    ['2040', null],
  ];

  for (const [birthDate, expectedId] of cases) {
    assert.equal(classifyBirthGeneration(birthDate)?.id ?? null, expectedId, birthDate);
  }
});

test('accepts year and month precision but does not guess approximate or invalid dates', () => {
  assert.equal(classifyBirthGeneration('1872-05')?.id, 'mid-late-19th');
  assert.equal(classifyBirthGeneration('1872-05-14')?.id, 'mid-late-19th');
  assert.equal(classifyBirthGeneration('~1872'), null);
  assert.equal(classifyBirthGeneration('~1872-05-14'), null);
  assert.equal(classifyBirthGeneration(''), null);
  assert.equal(classifyBirthGeneration('not-a-date'), null);
  assert.equal(classifyBirthGeneration('1872-13'), null);
  assert.equal(classifyBirthGeneration('1872-02-30'), null);
  assert.equal(classifyBirthGeneration('1900-02-29'), null);
  assert.equal(classifyBirthGeneration('2000-02-29')?.id, 'z');
  assert.equal(classifyBirthGeneration('0000'), null);
});

test('marks every ambiguous member of an overlapping cycle block independent of edge order', () => {
  const ids = ['root', 'a', 'b', 'x', 'c', 'leaf', 'below-x'];
  const edges = [
    relation('root', 'a'),
    relation('root', 'b'),
    relation('a', 'x'),
    relation('b', 'x'),
    relation('a', 'c'),
    relation('c', 'x'),
    relation('root', 'leaf'),
    relation('x', 'below-x'),
  ];
  const permutations = [
    edges,
    [...edges].reverse(),
    [edges[3], edges[5], edges[0], edges[6], edges[2], edges[7], edges[1], edges[4]],
  ];

  for (const orderedEdges of permutations) {
    const result = computeRelativeGenerations(ids.map(person), orderedEdges, [], 'root');
    assert.deepEqual(result.root, { level: 0, conflict: false });
    for (const id of ['a', 'b', 'c', 'x', 'below-x']) {
      assert.equal(result[id].conflict, true, id);
      assert.equal(result[id].level, null, id);
    }
    assert.deepEqual(result.leaf, { level: -1, conflict: false });
  }
});

test('preserves the entry articulation and unrelated branches below an inconsistent block', () => {
  const result = computeRelativeGenerations(
    ['root', 'entry', 'b', 'c', 'unrelated', 'attached'].map(person),
    [
      relation('root', 'entry'),
      relation('entry', 'b'),
      relation('entry', 'c'),
      relation('b', 'c'),
      relation('entry', 'unrelated'),
      relation('b', 'attached'),
    ],
    [],
    'root',
  );

  assert.deepEqual(result.root, { level: 0, conflict: false });
  assert.deepEqual(result.entry, { level: -1, conflict: false });
  assert.equal(result.b.conflict, true);
  assert.equal(result.c.conflict, true);
  assert.equal(result.attached.conflict, true);
  assert.deepEqual(result.unrelated, { level: -2, conflict: false });
});


test('handles a large reconvergent family graph without repeated-path expansion', () => {
  const branchCount = 400;
  const branchIds = Array.from({ length: branchCount }, (_, index) => `branch-${index}`);
  const persons = ['root', 'join', ...branchIds].map(person);
  const relations = [
    relation('root', 'join'),
    ...branchIds.flatMap((id) => [
      relation('root', id),
      relation(id, 'join'),
    ]),
  ];

  const result = computeRelativeGenerations(persons, relations, [], 'root');
  assert.deepEqual(result.root, { level: 0, conflict: false });
  assert.equal(result.join.conflict, true);
  for (const id of branchIds) assert.equal(result[id].conflict, true, id);
});
