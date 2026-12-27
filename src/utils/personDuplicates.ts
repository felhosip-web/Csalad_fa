import type { Person } from '../types/family';

export interface PotentialDuplicate {
  person: Person;
  nameSimilarity: number;
  birthYearDifference: number;
}

const MIN_NAME_SIMILARITY = 0.78;
const MAX_BIRTH_YEAR_DIFFERENCE = 2;

function normalizeName(value: string): string {
  return value
    .normalize('NFD')
    .replace(/\p{M}/gu, '')
    .toLocaleLowerCase('hu-HU')
    .replace(/[^\p{L}\p{N}]+/gu, ' ')
    .trim()
    .replace(/\s+/g, ' ');
}

function levenshteinSimilarity(left: string, right: string): number {
  if (left === right) return 1;
  if (!left || !right) return 0;

  let previous = Array.from({ length: right.length + 1 }, (_, index) => index);
  for (let leftIndex = 1; leftIndex <= left.length; leftIndex++) {
    const current = [leftIndex];
    for (let rightIndex = 1; rightIndex <= right.length; rightIndex++) {
      current[rightIndex] = Math.min(
        current[rightIndex - 1] + 1,
        previous[rightIndex] + 1,
        previous[rightIndex - 1] +
          (left[leftIndex - 1] === right[rightIndex - 1] ? 0 : 1),
      );
    }
    previous = current;
  }
  return 1 - previous[right.length] / Math.max(left.length, right.length);
}

function nameSimilarity(left: string, right: string): number {
  const normalizedLeft = normalizeName(left);
  const normalizedRight = normalizeName(right);
  if (!normalizedLeft || !normalizedRight) return 0;

  const sortedLeft = normalizedLeft.split(' ').sort().join(' ');
  const sortedRight = normalizedRight.split(' ').sort().join(' ');
  const leftTokens = new Set(normalizedLeft.split(' '));
  const rightTokens = new Set(normalizedRight.split(' '));
  const sharedTokens = [...leftTokens].filter((token) => rightTokens.has(token)).length;
  const tokenDice =
    (2 * sharedTokens) / (leftTokens.size + rightTokens.size);

  return Math.max(
    levenshteinSimilarity(normalizedLeft, normalizedRight),
    levenshteinSimilarity(sortedLeft, sortedRight),
    tokenDice,
  );
}

function birthYear(value: string): number | null {
  const match = value.match(/\d{4}/);
  return match ? Number(match[0]) : null;
}

export function findPotentialDuplicates(
  persons: Person[],
  fullName: string,
  birthName: string,
  birthDate: string,
  excludePersonId?: string,
): PotentialDuplicate[] {
  const newNames = [fullName, birthName].filter((name) => normalizeName(name));
  const newBirthYear = birthYear(birthDate);
  if (newNames.length === 0 || newBirthYear === null) return [];

  return persons
    .filter((person) => person.id !== excludePersonId)
    .map((person) => {
      const personNames = [person.full_name, person.birth_name].filter((name) =>
        normalizeName(name),
      );
      const year = birthYear(person.birth_date);
      const similarity = Math.max(
        0,
        ...newNames.flatMap((newName) =>
          personNames.map((personName) => nameSimilarity(newName, personName)),
        ),
      );
      return {
        person,
        nameSimilarity: similarity,
        birthYearDifference: year === null ? Infinity : Math.abs(newBirthYear - year),
      };
    })
    .filter(
      (match) =>
        match.nameSimilarity >= MIN_NAME_SIMILARITY &&
        match.birthYearDifference <= MAX_BIRTH_YEAR_DIFFERENCE,
    )
    .sort(
      (a, b) =>
        b.nameSimilarity - a.nameSimilarity ||
        a.birthYearDifference - b.birthYearDifference,
    );
}
