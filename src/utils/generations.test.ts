import test from 'node:test';
import assert from 'node:assert/strict';
import { computeRelativeGenerations, formatGeneration } from './generations';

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
