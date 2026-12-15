import { useTranslation } from 'react-i18next';
import { FIELD_CLASS } from './accountFormFields';
import {
  TIERS_MAX,
  TIERS_MIN,
  draftValidity,
  tiersValidity,
  type InterestDraft,
  type InterestMode,
  type TierBasis,
  type TierRow,
} from './interestModel';

type Props = {
  idPrefix: string;
  draft: InterestDraft;
  onChange: (draft: InterestDraft) => void;
};

/**
 * The interest inputs shared by the add and edit forms: a simple rate, or tiers
 * whose rate depends on the balance, and the day interest is booked.
 */
export function InterestFields({ idPrefix, draft, onChange }: Props) {
  const { t } = useTranslation();
  const validity = draftValidity(draft);
  const set = (patch: Partial<InterestDraft>) => onChange({ ...draft, ...patch });
  return (
    <>
      <fieldset className="space-y-2">
        <legend className="mb-1 block text-sm text-gray-300">{t('editAccountForm.interestType')}</legend>
        <div className="flex gap-4 text-sm text-gray-200">
          {(['simple', 'tiered'] as InterestMode[]).map((mode) => (
            <label key={mode} className="flex items-center gap-1">
              <input
                type="radio"
                name={`${idPrefix}-interest-mode`}
                checked={draft.mode === mode}
                onChange={() => set({ mode })}
              />
              {t(`editAccountForm.interestMode_${mode}`)}
            </label>
          ))}
        </div>
      </fieldset>
      <div className="grid gap-3 sm:grid-cols-2">
        {draft.mode === 'simple' ? (
          <div>
            <label htmlFor={`${idPrefix}-interest-rate`} className="mb-1 block text-sm text-gray-300">
              {t('editAccountForm.interestRate')}
            </label>
            <input
              id={`${idPrefix}-interest-rate`}
              type="number"
              inputMode="decimal"
              min={0}
              max={25}
              step="0.01"
              value={draft.rate}
              onChange={(e) => set({ rate: e.target.value })}
              aria-invalid={validity.rateInvalid}
              placeholder="0.00"
              className={FIELD_CLASS}
            />
            <p className="mt-1 text-xs text-gray-400">{t('editAccountForm.interestRateHint')}</p>
          </div>
        ) : (
          <div>
            <label htmlFor={`${idPrefix}-tier-basis`} className="mb-1 block text-sm text-gray-300">
              {t('editAccountForm.tierBasis')}
            </label>
            <select
              id={`${idPrefix}-tier-basis`}
              value={draft.basis}
              onChange={(e) => set({ basis: e.target.value as TierBasis })}
              className={FIELD_CLASS}
            >
              <option value="banded">{t('editAccountForm.tierBasis_banded')}</option>
              <option value="whole">{t('editAccountForm.tierBasis_whole')}</option>
            </select>
            <p className="mt-1 text-xs text-gray-400">{t(`editAccountForm.tierBasisHint_${draft.basis}`)}</p>
          </div>
        )}
        <div>
          <label htmlFor={`${idPrefix}-interest-day`} className="mb-1 block text-sm text-gray-300">
            {t('editAccountForm.interestDay')}
          </label>
          <input
            id={`${idPrefix}-interest-day`}
            type="number"
            inputMode="numeric"
            min={1}
            max={28}
            step={1}
            value={draft.day}
            onChange={(e) => set({ day: e.target.value })}
            aria-invalid={validity.dayInvalid}
            placeholder="1"
            className={FIELD_CLASS}
          />
          <p className="mt-1 text-xs text-gray-400">{t('editAccountForm.interestDayHint')}</p>
        </div>
      </div>
      {draft.mode === 'tiered' && (
        <TierEditor idPrefix={idPrefix} tiers={draft.tiers} onChange={(tiers) => set({ tiers })} />
      )}
      {validity.invalid && (
        <p role="alert" className="text-sm text-red-500">
          {draft.mode === 'tiered' && validity.tiersInvalid
            ? t('editAccountForm.tiersInvalid')
            : t('editAccountForm.interestInvalid')}
        </p>
      )}
    </>
  );
}

function TierEditor({
  idPrefix,
  tiers,
  onChange,
}: {
  idPrefix: string;
  tiers: TierRow[];
  onChange: (tiers: TierRow[]) => void;
}) {
  const { t } = useTranslation();
  const { rateInvalid, upToInvalid } = tiersValidity(tiers);
  const last = tiers.length - 1;
  const update = (index: number, patch: Partial<TierRow>) =>
    onChange(tiers.map((row, i) => (i === index ? { ...row, ...patch } : row)));
  // A new tier goes before the open-ended last one, which always stays last.
  const add = () => onChange([...tiers.slice(0, last), { upTo: '', rate: '' }, tiers[last]]);
  const remove = (index: number) => onChange(tiers.filter((_, i) => i !== index));
  return (
    <div className="space-y-2" role="group" aria-label={t('editAccountForm.tiers')}>
      <p className="text-sm text-gray-300">{t('editAccountForm.tiers')}</p>
      {tiers.map((row, index) => (
        <div key={index} className="grid grid-cols-[1fr_1fr_auto] items-end gap-2">
          <div>
            <label htmlFor={`${idPrefix}-tier-${index}-upto`} className="mb-1 block text-xs text-gray-400">
              {index === last
                ? t('editAccountForm.tierAbove', { amount: tiers[index - 1]?.upTo || '…' })
                : t('editAccountForm.tierUpTo')}
            </label>
            <input
              id={`${idPrefix}-tier-${index}-upto`}
              type="number"
              inputMode="decimal"
              min={0}
              step="0.01"
              value={index === last ? '' : row.upTo}
              disabled={index === last}
              placeholder={index === last ? '∞' : '5000'}
              onChange={(e) => update(index, { upTo: e.target.value })}
              aria-invalid={upToInvalid[index]}
              className={FIELD_CLASS}
            />
          </div>
          <div>
            <label htmlFor={`${idPrefix}-tier-${index}-rate`} className="mb-1 block text-xs text-gray-400">
              {t('editAccountForm.tierRate')}
            </label>
            <input
              id={`${idPrefix}-tier-${index}-rate`}
              type="number"
              inputMode="decimal"
              min={0}
              max={25}
              step="0.01"
              value={row.rate}
              placeholder="0.00"
              onChange={(e) => update(index, { rate: e.target.value })}
              aria-invalid={rateInvalid[index]}
              className={FIELD_CLASS}
            />
          </div>
          <button
            type="button"
            onClick={() => remove(index)}
            disabled={tiers.length <= TIERS_MIN}
            aria-label={t('editAccountForm.tierRemove', { n: index + 1 })}
            className="rounded border border-gray-700 px-2 py-2 text-gray-300 disabled:opacity-40"
          >
            ×
          </button>
        </div>
      ))}
      <button
        type="button"
        onClick={add}
        disabled={tiers.length >= TIERS_MAX}
        className="rounded border border-gray-700 px-3 py-1 text-sm text-gray-200 disabled:opacity-40"
      >
        {t('editAccountForm.tierAdd')}
      </button>
    </div>
  );
}
