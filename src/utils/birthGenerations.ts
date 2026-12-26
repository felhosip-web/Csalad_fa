export type BirthGenerationTone = 'historical' | 'nineteenth' | 'early-twentieth' | 'postwar' | 'modern' | 'future';

export interface BirthGeneration {
  id: string;
  label: string;
  shortLabel: string;
  range: string;
  tone: BirthGenerationTone;
}

const GENERATIONS: Array<BirthGeneration & { start: number; end: number }> = [
  { id: 'pre-1800', label: '1800 előtti történelmi korszak', shortLabel: '1800 előtti', range: '1800 előtt', start: 1, end: 1799, tone: 'historical' },
  { id: 'early-19th', label: '19. század eleje', shortLabel: '19. sz. eleje', range: '1800–1829', start: 1800, end: 1829, tone: 'historical' },
  { id: 'mid-late-19th', label: '19. század közepe és második fele', shortLabel: '19. sz. közepe/vége', range: '1830–1889', start: 1830, end: 1889, tone: 'nineteenth' },
  { id: 'lost', label: 'Elveszett generáció', shortLabel: 'Elveszett', range: '1890–1900', start: 1890, end: 1900, tone: 'early-twentieth' },
  { id: 'greatest', label: 'Legnagyobb generáció', shortLabel: 'Legnagyobb', range: '1901–1927', start: 1901, end: 1927, tone: 'early-twentieth' },
  { id: 'silent', label: 'Csendes generáció', shortLabel: 'Csendes', range: '1928–1945', start: 1928, end: 1945, tone: 'early-twentieth' },
  { id: 'boomer', label: 'Baby Boomer generáció', shortLabel: 'Boomer', range: '1946–1964', start: 1946, end: 1964, tone: 'postwar' },
  { id: 'x', label: 'X generáció', shortLabel: 'X generáció', range: '1965–1980', start: 1965, end: 1980, tone: 'postwar' },
  { id: 'y', label: 'Y generáció (millenniumi)', shortLabel: 'Y generáció', range: '1981–1996', start: 1981, end: 1996, tone: 'modern' },
  { id: 'z', label: 'Z generáció', shortLabel: 'Z generáció', range: '1997–2012', start: 1997, end: 2012, tone: 'modern' },
  { id: 'alpha', label: 'Alfa generáció', shortLabel: 'Alfa', range: '2013–2024', start: 2013, end: 2024, tone: 'future' },
  { id: 'beta', label: 'Béta generáció', shortLabel: 'Béta', range: '2025–2039', start: 2025, end: 2039, tone: 'future' },
];

/**
 * Classifies a person by a known, non-approximate birth year.
 * Supported date precision: YYYY, YYYY-MM, YYYY-MM-DD.
 * Approximate or malformed dates are intentionally left unclassified.
 */
export function classifyBirthGeneration(birthDate: string): BirthGeneration | null {
  const raw = (birthDate || '').trim();
  if (!raw || raw.startsWith('~')) return null;

  const match = raw.match(/^(\d{4})(?:-(\d{2})(?:-(\d{2}))?)?$/);
  if (!match) return null;

  const year = Number(match[1]);
  if (!Number.isInteger(year) || year < 1 || year > 9999) return null;

  if (match[2]) {
    const month = Number(match[2]);
    if (month < 1 || month > 12) return null;
    if (match[3]) {
      const day = Number(match[3]);
      const leapYear = year % 4 === 0 && (year % 100 !== 0 || year % 400 === 0);
      const daysInMonth = [31, leapYear ? 29 : 28, 31, 30, 31, 30, 31, 31, 30, 31, 30, 31][month - 1];
      if (!daysInMonth || day < 1 || day > daysInMonth) return null;
    }
  }

  const generation = GENERATIONS.find((item) => year >= item.start && year <= item.end);
  if (!generation) return null;

  return {
    id: generation.id,
    label: generation.label,
    shortLabel: generation.shortLabel,
    range: generation.range,
    tone: generation.tone,
  };
}
