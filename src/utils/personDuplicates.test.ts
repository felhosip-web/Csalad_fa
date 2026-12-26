import assert from 'node:assert/strict';
import test from 'node:test';
import type { Person } from '../types/family';
import { findPotentialDuplicates } from './personDuplicates';

const makePerson = (id: string, full_name: string, birth_date: string): Person => ({
  id,
  full_name,
  birth_name: '',
  gender: 'unknown',
  birth_date,
  death_date: '',
  is_living: false,
  avatar_path: '',
  notes: '',
  created_at: '',
  updated_at: '',
});

test('finds accent- and order-insensitive names with nearby birth years', () => {
  const person = makePerson('existing', 'Kovács Anna', '1954-06');

  const matches = findPotentialDuplicates([person], 'Anna Kovacs', '', '1956');

  assert.equal(matches.length, 1);
  assert.equal(matches[0].person.id, 'existing');
  assert.equal(matches[0].birthYearDifference, 2);
});

test('requires a similar name and a known nearby birth year', () => {
  const persons = [
    makePerson('unknown-date', 'Kovács Anna', ''),
    makePerson('different-era', 'Kovács Anna', '1920'),
    makePerson('different-name', 'Nagy Anna', '1954'),
  ];

  assert.deepEqual(findPotentialDuplicates(persons, 'Anna Kovacs', '', '1954'), []);
});

test('does not report the person currently being edited', () => {
  const person = makePerson('same-person', 'Kovács Anna', '1954');

  assert.deepEqual(
    findPotentialDuplicates([person], person.full_name, '', person.birth_date, person.id),
    [],
  );
});
