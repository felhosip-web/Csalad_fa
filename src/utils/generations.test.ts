import test from 'node:test';
import assert from 'node:assert/strict';
import { computeRelativeGenerations, formatGeneration } from './generations';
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
