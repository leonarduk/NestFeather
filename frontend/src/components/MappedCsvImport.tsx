import { useEffect, useState, type ChangeEvent } from 'react';
import { useTranslation } from 'react-i18next';

import {
  deleteCsvMapping,
  getCsvHeaders,
  getCsvMappings,
  importMappedTransactionsCsv,
  saveCsvMapping,
  type CsvColumnMapping,
  type MappedCsvImportResponse,
} from '../api';
import { useDemoReadOnly } from '../hooks/useDemoReadOnly';
import {
  EMPTY,
  fitsHeaders,
  fromMapping,
  toMapping,
  type Form,
} from './mappedCsvForm';
import { PreviewTable } from './TransactionCsvImport';

const BUTTON =
  'rounded btn-outline px-3 py-1 text-sm disabled:cursor-not-allowed disabled:opacity-50';
const FIELD = 'block text-sm text-gray-300';
const SELECT = 'mt-1 block rounded border bg-transparent px-2 py-1 text-sm';
const DATE_FORMATS = [
  ['%d/%m/%Y', 'DD/MM/YYYY'],
  ['%d/%m/%y', 'DD/MM/YY'],
  ['%Y-%m-%d', 'YYYY-MM-DD'],
  ['%d-%m-%Y', 'DD-MM-YYYY'],
  ['%d %b %Y', 'DD Mon YYYY'],
] as const;

function ColumnSelect(props: {
  label: string;
  value: string;
  headers: string[];
  optional?: boolean;
  onChange: (value: string) => void;
}) {
  const { t } = useTranslation();
  return (
    <label className={FIELD}>
      {props.label}
      <select
        className={SELECT}
        value={props.value}
        onChange={(e) => props.onChange(e.target.value)}
      >
        <option value="">
          {props.optional
            ? t('accountManagement.csv.map.none')
            : t('accountManagement.csv.map.choose')}
        </option>
        {props.headers.map((header) => (
          <option key={header} value={header}>
            {header}
          </option>
        ))}
      </select>
    </label>
  );
}

type Props = {
  owner: string;
  account: string;
  onImported: () => void;
  onClose: () => void;
};

/**
 * Import a CSV from any bank or broker by choosing which column is which,
 * preview it, then confirm. A mapping can be saved per provider (#12332).
 */
export function MappedCsvImport({
  owner,
  account,
  onImported,
  onClose,
}: Props) {
  const { t } = useTranslation();
  const { demoReadOnly, reason: disabledReason } = useDemoReadOnly();
  const [file, setFile] = useState<File | null>(null);
  const [headers, setHeaders] = useState<string[]>([]);
  const [form, setForm] = useState<Form>(EMPTY);
  const [saved, setSaved] = useState<Record<string, CsvColumnMapping>>({});
  const [saveName, setSaveName] = useState('');
  const [result, setResult] = useState<MappedCsvImportResponse | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);

  useEffect(() => {
    let live = true;
    getCsvMappings()
      .then((r) => live && setSaved(r.mappings))
      .catch(() => undefined); // Saved mappings are a convenience; the form works without them.
    return () => {
      live = false;
    };
  }, []);

  const set = (patch: Partial<Form>) => {
    setForm((f) => ({ ...f, ...patch }));
    setResult(null);
  };
  const mapping = toMapping(form);
  const newRows = result?.counts.new ?? 0;

  async function run(action: () => Promise<void>) {
    setBusy(true);
    setError(null);
    try {
      await action();
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    } finally {
      setBusy(false);
    }
  }

  function choose(event: ChangeEvent<HTMLInputElement>) {
    const input = event.currentTarget;
    const chosen = input.files?.[0];
    input.value = '';
    if (!chosen) return;
    setFile(chosen);
    setResult(null);
    void run(async () => {
      const { headers: found } = await getCsvHeaders(chosen);
      setHeaders(found);
      // A saved mapping whose columns are all in this file is applied for the user.
      const match = Object.entries(saved).find(([, m]) =>
        fitsHeaders(m, found)
      );
      setForm(match ? fromMapping(match[1]) : EMPTY);
      setSaveName(match ? match[0] : '');
    });
  }

  const send = (dryRun: boolean) =>
    file &&
    mapping &&
    run(async () => {
      const response = await importMappedTransactionsCsv(
        owner,
        account,
        file,
        mapping,
        dryRun
      );
      setResult(response);
      if (!dryRun) {
        setFile(null);
        onImported();
      }
    });

  const save = () =>
    mapping &&
    saveName.trim() &&
    run(async () => {
      await saveCsvMapping(saveName.trim(), mapping);
      setSaved((s) => ({ ...s, [saveName.trim()]: mapping }));
    });

  const remove = () =>
    saved[saveName] &&
    run(async () => {
      await deleteCsvMapping(saveName);
      setSaved(({ [saveName]: _gone, ...rest }) => rest);
      setSaveName('');
    });

  const savedNames = Object.keys(saved);

  return (
    <div className="space-y-3 rounded-lg border border-[var(--surface-card-border)] bg-black/20 p-4">
      <p className="text-sm text-gray-400">
        {t('accountManagement.csv.map.help')}
      </p>
      <label className={FIELD}>
        {t('accountManagement.csv.file')}
        <input
          type="file"
          accept=".csv,text/csv"
          disabled={busy || demoReadOnly}
          onChange={choose}
          className="mt-1 block"
        />
      </label>
      {headers.length > 0 && (
        <div className="space-y-3">
          {savedNames.length > 0 && (
            <label className={FIELD}>
              {t('accountManagement.csv.map.saved')}
              <select
                className={SELECT}
                value={saved[saveName] ? saveName : ''}
                onChange={(e) => {
                  const name = e.target.value;
                  setSaveName(name);
                  if (saved[name]) set(fromMapping(saved[name]));
                }}
              >
                <option value="">{t('accountManagement.csv.map.none')}</option>
                {savedNames.map((name) => (
                  <option key={name} value={name}>
                    {name}
                  </option>
                ))}
              </select>
            </label>
          )}
          <div className="grid gap-3 sm:grid-cols-2">
            <ColumnSelect
              label={t('accountManagement.csv.map.date')}
              value={form.date}
              headers={headers}
              onChange={(date) => set({ date })}
            />
            <label className={FIELD}>
              {t('accountManagement.csv.map.dateFormat')}
              <select
                className={SELECT}
                value={form.dateFormat}
                onChange={(e) => set({ dateFormat: e.target.value })}
              >
                {DATE_FORMATS.map(([value, label]) => (
                  <option key={value} value={value}>
                    {label}
                  </option>
                ))}
              </select>
            </label>
            <label className={`${FIELD} sm:col-span-2`}>
              <input
                type="checkbox"
                checked={form.split}
                onChange={(e) => set({ split: e.target.checked })}
                className="mr-2"
              />
              {t('accountManagement.csv.map.split')}
            </label>
            {form.split ? (
              <>
                <ColumnSelect
                  label={t('accountManagement.csv.map.debit')}
                  value={form.debit}
                  headers={headers}
                  optional
                  onChange={(debit) => set({ debit })}
                />
                <ColumnSelect
                  label={t('accountManagement.csv.map.credit')}
                  value={form.credit}
                  headers={headers}
                  optional
                  onChange={(credit) => set({ credit })}
                />
              </>
            ) : (
              <ColumnSelect
                label={t('accountManagement.csv.map.amount')}
                value={form.amount}
                headers={headers}
                onChange={(amount) => set({ amount })}
              />
            )}
            <ColumnSelect
              label={t('accountManagement.csv.map.description')}
              value={form.description}
              headers={headers}
              optional
              onChange={(description) => set({ description })}
            />
            <ColumnSelect
              label={t('accountManagement.csv.map.externalId')}
              value={form.externalId}
              headers={headers}
              optional
              onChange={(externalId) => set({ externalId })}
            />
            <label className={`${FIELD} sm:col-span-2`}>
              <input
                type="checkbox"
                checked={form.invert}
                onChange={(e) => set({ invert: e.target.checked })}
                className="mr-2"
              />
              {t('accountManagement.csv.map.invert')}
            </label>
          </div>
          <div className="flex flex-wrap items-end gap-2">
            <label className={FIELD}>
              {t('accountManagement.csv.map.saveAs')}
              <input
                type="text"
                maxLength={80}
                value={saveName}
                onChange={(e) => setSaveName(e.target.value)}
                className={SELECT}
              />
            </label>
            <button
              type="button"
              className={BUTTON}
              disabled={busy || demoReadOnly || !mapping || !saveName.trim()}
              title={disabledReason()}
              onClick={() => void save()}
            >
              {t('accountManagement.csv.map.save')}
            </button>
            {saved[saveName] && (
              <button
                type="button"
                className={BUTTON}
                disabled={busy || demoReadOnly}
                title={disabledReason()}
                onClick={() => void remove()}
              >
                {t('accountManagement.csv.map.delete')}
              </button>
            )}
          </div>
        </div>
      )}
      {busy && (
        <p role="status" className="text-sm text-gray-400">
          {t('accountManagement.csv.checking')}
        </p>
      )}
      {error && (
        <p role="alert" className="text-sm text-red-500">
          {t('accountManagement.csv.failed', { error })}
        </p>
      )}
      {result && (
        <>
          <p role="status" className="text-sm text-gray-200">
            {result.dry_run
              ? t('accountManagement.csv.summary', result.counts)
              : t('accountManagement.csv.done', { count: newRows })}
          </p>
          {result.mapping_errors.length > 0 && (
            <div className="text-sm text-red-400">
              <p>
                {t('accountManagement.csv.map.unreadable', {
                  count: result.mapping_errors.length,
                })}
              </p>
              <ul className="max-h-32 overflow-auto">
                {result.mapping_errors.slice(0, 50).map((problem) => (
                  <li key={problem.line}>
                    {t('accountManagement.csv.map.problem', problem)}
                  </li>
                ))}
              </ul>
            </div>
          )}
          <PreviewTable rows={result.rows} />
        </>
      )}
      <div className="flex gap-2">
        {file && (
          <button
            type="button"
            className={BUTTON}
            disabled={busy || demoReadOnly || !mapping}
            title={disabledReason()}
            onClick={() => void send(true)}
          >
            {t('accountManagement.csv.map.preview')}
          </button>
        )}
        {result?.dry_run && newRows > 0 && (
          <button
            type="button"
            className={BUTTON}
            disabled={busy || demoReadOnly}
            title={disabledReason()}
            onClick={() => void send(false)}
          >
            {t('accountManagement.csv.confirm', { count: newRows })}
          </button>
        )}
        <button type="button" className={BUTTON} onClick={onClose}>
          {result && !result.dry_run
            ? t('accountManagement.csv.close')
            : t('common.cancel')}
        </button>
      </div>
    </div>
  );
}
