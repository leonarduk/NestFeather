import type { CsvColumnMapping } from '../api';

export type Form = {
  date: string;
  dateFormat: string;
  split: boolean;
  amount: string;
  debit: string;
  credit: string;
  invert: boolean;
  description: string;
  externalId: string;
};

export const EMPTY: Form = {
  date: '',
  dateFormat: '%d/%m/%Y',
  split: false,
  amount: '',
  debit: '',
  credit: '',
  invert: false,
  description: '',
  externalId: '',
};

/** The mapping the form describes, or ``null`` until the required columns are chosen. */
export function toMapping(form: Form): CsvColumnMapping | null {
  const money = form.split ? form.debit || form.credit : form.amount;
  if (!form.date || !money) return null;
  return {
    date: form.date,
    date_format: form.dateFormat,
    ...(form.split
      ? { debit: form.debit || null, credit: form.credit || null }
      : { amount: form.amount }),
    invert: form.invert,
    description: form.description || null,
    external_id: form.externalId || null,
  };
}

export function fromMapping(mapping: CsvColumnMapping): Form {
  return {
    date: mapping.date,
    dateFormat: mapping.date_format,
    split: !mapping.amount,
    amount: mapping.amount ?? '',
    debit: mapping.debit ?? '',
    credit: mapping.credit ?? '',
    invert: Boolean(mapping.invert),
    description: mapping.description ?? '',
    externalId: mapping.external_id ?? '',
  };
}

/** Every column the mapping names exists in the file. */
export function fitsHeaders(
  mapping: CsvColumnMapping,
  headers: string[]
): boolean {
  const named = [
    mapping.date,
    mapping.amount,
    mapping.debit,
    mapping.credit,
    mapping.description,
    mapping.external_id,
  ].filter((name): name is string => Boolean(name));
  return named.every((name) => headers.includes(name));
}
