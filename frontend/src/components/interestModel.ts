/**
 * The interest part of the add/edit account forms: one flat rate, or tiers whose
 * rate depends on the balance. Mirrors backend interest/accrual.py (parse_tiers).
 */
import { interestValidity, numberOrNull } from './interestValidation';

export type InterestMode = 'simple' | 'tiered';
export type TierBasis = 'banded' | 'whole';
/** One band as typed: balances up to `upTo` pounds earn `rate` %. The last has no `upTo`. */
export type TierRow = { upTo: string; rate: string };

export type InterestDraft = {
  mode: InterestMode;
  rate: string;
  day: string;
  tiers: TierRow[];
  basis: TierBasis;
};

export type StoredInterest = {
  interest_rate?: string | null;
  interest_day?: string | null;
  interest_tiers?: string | null;
  interest_tier_basis?: string | null;
};

export type TierPayload = { up_to: number | null; rate: number };

export const TIERS_MIN = 2;
export const TIERS_MAX = 10;
const RATE_MAX = 25;
const UP_TO_MAX = 1_000_000_000;

export const blankTiers = (): TierRow[] => [
  { upTo: '', rate: '' },
  { upTo: '', rate: '' },
];

/** The tiers the API publishes (JSON text), as rows; anything unreadable gives none. */
export function parseStoredTiers(text: string | null | undefined): TierRow[] {
  if (!text) return [];
  try {
    const parsed: unknown = JSON.parse(text);
    if (!Array.isArray(parsed)) return [];
    return parsed.map((item: { up_to?: number | null; rate?: number }) => ({
      upTo: item.up_to == null ? '' : String(item.up_to),
      rate: item.rate == null ? '' : String(item.rate),
    }));
  } catch {
    return [];
  }
}

export function draftFromAccount(account: StoredInterest): InterestDraft {
  const tiers = parseStoredTiers(account.interest_tiers);
  const tiered = tiers.length >= TIERS_MIN;
  return {
    mode: tiered ? 'tiered' : 'simple',
    rate: account.interest_rate ?? '',
    day: account.interest_day ?? '',
    tiers: tiered ? tiers : blankTiers(),
    basis: account.interest_tier_basis === 'whole' ? 'whole' : 'banded',
  };
}

const positive = (text: string, max: number): boolean => {
  const value = Number(text);
  return text.trim() !== '' && Number.isFinite(value) && value > 0 && value <= max;
};

/** Which tier rows are unusable, by index, and whether the tier set as a whole is. */
export function tiersValidity(tiers: TierRow[]) {
  const last = tiers.length - 1;
  let previous = 0;
  const rateInvalid = tiers.map((row) => !positive(row.rate, RATE_MAX));
  const upToInvalid = tiers.map((row, index) => {
    if (index === last) return false;
    const bad = !positive(row.upTo, UP_TO_MAX) || Number(row.upTo) <= previous;
    if (!bad) previous = Number(row.upTo);
    return bad;
  });
  const countInvalid = tiers.length < TIERS_MIN || tiers.length > TIERS_MAX;
  const invalid = countInvalid || rateInvalid.some(Boolean) || upToInvalid.some(Boolean);
  return { rateInvalid, upToInvalid, invalid };
}

export function draftValidity(draft: InterestDraft) {
  const day = interestValidity('', draft.day);
  if (draft.mode === 'simple') {
    const simple = interestValidity(draft.rate, draft.day);
    return { ...simple, tiersInvalid: false };
  }
  const tiersInvalid = tiersValidity(draft.tiers).invalid;
  return { rateInvalid: false, dayInvalid: day.dayInvalid, tiersInvalid, invalid: day.dayInvalid || tiersInvalid };
}

export function tiersPayload(tiers: TierRow[]): TierPayload[] {
  const last = tiers.length - 1;
  return tiers.map((row, index) => ({
    up_to: index === last ? null : Number(row.upTo),
    rate: Number(row.rate),
  }));
}

const sameTiers = (a: TierRow[], b: TierRow[]): boolean =>
  a.length === b.length && a.every((row, i) => row.upTo.trim() === b[i].upTo.trim() && row.rate.trim() === b[i].rate.trim());

/**
 * The interest fields of an update: only what changed. Moving to tiers sends them
 * (the API drops the single rate); moving back to one rate also clears the tiers.
 */
export function updatePayload(draft: InterestDraft, original: InterestDraft) {
  const payload: Record<string, unknown> = {};
  if (draft.day.trim() !== original.day.trim()) payload.interest_day = numberOrNull(draft.day);
  if (draft.mode === 'tiered') {
    const changed =
      original.mode !== 'tiered' || draft.basis !== original.basis || !sameTiers(draft.tiers, original.tiers);
    if (changed) {
      payload.interest_tiers = tiersPayload(draft.tiers);
      payload.interest_tier_basis = draft.basis;
    }
    return payload;
  }
  if (original.mode === 'tiered') payload.interest_tiers = null;
  if (original.mode === 'tiered' || draft.rate.trim() !== original.rate.trim()) {
    payload.interest_rate = numberOrNull(draft.rate);
  }
  return payload;
}

/** The interest fields of a new account; unset ones are left out. */
export function createPayload(draft: InterestDraft) {
  const payload: Record<string, unknown> = {};
  if (draft.day.trim() !== '') payload.interest_day = numberOrNull(draft.day);
  if (draft.mode === 'tiered') {
    payload.interest_tiers = tiersPayload(draft.tiers);
    payload.interest_tier_basis = draft.basis;
  } else if (draft.rate.trim() !== '') {
    payload.interest_rate = numberOrNull(draft.rate);
  }
  return payload;
}

export const draftChanged = (draft: InterestDraft, original: InterestDraft): boolean =>
  Object.keys(updatePayload(draft, original)).length > 0;

/** "1.5% to 4.5%" style bounds of a stored tier set, for read-only display; null when untiered. */
export function tierRateRange(text: string | null | undefined): { low: string; high: string } | null {
  const rates = parseStoredTiers(text).map((row) => Number(row.rate)).filter(Number.isFinite);
  if (rates.length < TIERS_MIN) return null;
  return { low: String(Math.min(...rates)), high: String(Math.max(...rates)) };
}
