import { describe, expect, it } from 'vitest';
import {
  blankTiers,
  createPayload,
  draftChanged,
  draftFromAccount,
  draftValidity,
  parseStoredTiers,
  tierRateRange,
  tiersValidity,
  updatePayload,
  type InterestDraft,
} from './interestModel';

const STORED = JSON.stringify([
  { up_to: 5000, rate: 1.5 },
  { up_to: 20000, rate: 3 },
  { up_to: null, rate: 4.5 },
]);

const tieredDraft = (patch: Partial<InterestDraft> = {}): InterestDraft => ({
  ...draftFromAccount({ interest_tiers: STORED, interest_tier_basis: 'whole', interest_day: '5' }),
  ...patch,
});

describe('draftFromAccount', () => {
  it('reads a simple account', () => {
    const draft = draftFromAccount({ interest_rate: '4.25', interest_day: '5' });
    expect(draft).toMatchObject({ mode: 'simple', rate: '4.25', day: '5', basis: 'banded' });
  });

  it('reads a tiered account, the open last tier as blank', () => {
    const draft = tieredDraft();
    expect(draft.mode).toBe('tiered');
    expect(draft.basis).toBe('whole');
    expect(draft.tiers).toEqual([
      { upTo: '5000', rate: '1.5' },
      { upTo: '20000', rate: '3' },
      { upTo: '', rate: '4.5' },
    ]);
  });

  it('treats unreadable tiers as simple', () => {
    expect(draftFromAccount({ interest_tiers: 'nope' }).mode).toBe('simple');
    expect(parseStoredTiers('{"a":1}')).toEqual([]);
  });
});

describe('validity', () => {
  it('needs rising limits and rates in range', () => {
    expect(tiersValidity(tieredDraft().tiers).invalid).toBe(false);
    expect(tiersValidity([{ upTo: '5000', rate: '1' }, { upTo: '4000', rate: '2' }, { upTo: '', rate: '3' }]).invalid).toBe(true);
    expect(tiersValidity([{ upTo: '5000', rate: '30' }, { upTo: '', rate: '3' }]).invalid).toBe(true);
    expect(tiersValidity([{ upTo: '', rate: '' }, { upTo: '', rate: '' }]).invalid).toBe(true);
    expect(tiersValidity([{ upTo: '', rate: '3' }]).invalid).toBe(true);
  });

  it('a new tiered draft is incomplete until filled in, a blank simple one is fine', () => {
    const blank: InterestDraft = { mode: 'simple', rate: '', day: '', tiers: blankTiers(), basis: 'banded' };
    expect(draftValidity(blank).invalid).toBe(false);
    expect(draftValidity({ ...blank, mode: 'tiered' }).invalid).toBe(true);
  });

  it('checks the day in either mode', () => {
    expect(draftValidity(tieredDraft({ day: '31' })).invalid).toBe(true);
  });
});

describe('payloads', () => {
  it('creates a tiered account with its tiers and basis', () => {
    expect(createPayload(tieredDraft())).toEqual({
      interest_day: 5,
      interest_tiers: [
        { up_to: 5000, rate: 1.5 },
        { up_to: 20000, rate: 3 },
        { up_to: null, rate: 4.5 },
      ],
      interest_tier_basis: 'whole',
    });
  });

  it('creates a simple account with only what was typed', () => {
    const blank: InterestDraft = { mode: 'simple', rate: '', day: '', tiers: blankTiers(), basis: 'banded' };
    expect(createPayload(blank)).toEqual({});
    expect(createPayload({ ...blank, rate: '4' })).toEqual({ interest_rate: 4 });
  });

  it('sends nothing when nothing changed', () => {
    const original = tieredDraft();
    expect(updatePayload(tieredDraft(), original)).toEqual({});
    expect(draftChanged(tieredDraft(), original)).toBe(false);
  });

  it('moving simple to tiered sends the tiers only', () => {
    const original = draftFromAccount({ interest_rate: '4' });
    const draft = { ...tieredDraft({ day: '' }) };
    const payload = updatePayload(draft, original);
    expect(payload).toHaveProperty('interest_tiers');
    expect(payload).not.toHaveProperty('interest_rate');
  });

  it('moving tiered to simple clears the tiers and sets the rate', () => {
    const payload = updatePayload({ ...tieredDraft(), mode: 'simple', rate: '3.5' }, tieredDraft());
    expect(payload).toEqual({ interest_tiers: null, interest_rate: 3.5 });
  });

  it('moving tiered to simple with no rate clears both', () => {
    const payload = updatePayload({ ...tieredDraft(), mode: 'simple', rate: '' }, tieredDraft());
    expect(payload).toEqual({ interest_tiers: null, interest_rate: null });
  });

  it('changing only the basis resends the tiers', () => {
    const payload = updatePayload(tieredDraft({ basis: 'banded' }), tieredDraft());
    expect(payload).toMatchObject({ interest_tier_basis: 'banded' });
  });
});

describe('tierRateRange', () => {
  it('gives the lowest and highest rate', () => {
    expect(tierRateRange(STORED)).toEqual({ low: '1.5', high: '4.5' });
    expect(tierRateRange(null)).toBeNull();
  });
});
