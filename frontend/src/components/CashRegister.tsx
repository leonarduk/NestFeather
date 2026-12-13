import { useEffect, useState } from 'react';
import { useTranslation } from 'react-i18next';

import { getCashRegister, type CashRegister as Register } from '../api';

const penceToPounds = (minor: number) =>
  (minor / 100).toLocaleString('en-GB', {
    style: 'currency',
    currency: 'GBP',
  });

type Props = {
  owner: string;
  account: string;
  /** Changes when the ledger does, so the register reloads. */
  version?: unknown;
  onClose: () => void;
};

/** One account's cash movements with a running balance, newest last (#12331). */
export function CashRegister({ owner, account, version, onClose }: Props) {
  const { t } = useTranslation();
  const [register, setRegister] = useState<Register | null>(null);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    let live = true;
    setError(null);
    getCashRegister(owner, account)
      .then((r) => live && setRegister(r))
      .catch((err) => live && setError(String(err?.message ?? err)));
    return () => {
      live = false;
    };
  }, [owner, account, version]);

  return (
    <div className="space-y-3 rounded-lg border border-[var(--surface-card-border)] bg-black/20 p-4">
      {error && (
        <p role="alert" className="text-sm text-red-500">
          {t('accountManagement.cashRegister.failed', { error })}
        </p>
      )}
      {register && (
        <>
          <p className="text-sm text-gray-200">
            {t('accountManagement.cashRegister.balance')}:{' '}
            <strong>{penceToPounds(register.balance_minor)}</strong>
          </p>
          {register.skipped > 0 && (
            <p role="status" className="text-sm text-amber-400">
              {t('accountManagement.cashRegister.skipped', {
                count: register.skipped,
              })}
            </p>
          )}
          {register.entries.length === 0 ? (
            <p className="text-sm text-gray-400">
              {t('accountManagement.cashRegister.empty')}
            </p>
          ) : (
            <div className="max-h-80 overflow-auto">
              <table className="w-full text-left text-sm text-gray-200">
                <thead className="text-gray-400">
                  <tr>
                    {(['date', 'type', 'description'] as const).map((h) => (
                      <th key={h} scope="col" className="py-1 pr-2">
                        {t(`accountManagement.cashRegister.${h}`)}
                      </th>
                    ))}
                    {(['change', 'running'] as const).map((h) => (
                      <th key={h} scope="col" className="py-1 pl-2 text-right">
                        {t(`accountManagement.cashRegister.${h}`)}
                      </th>
                    ))}
                  </tr>
                </thead>
                <tbody>
                  {register.entries.map((entry) => (
                    <tr key={entry.index}>
                      <td className="py-1 pr-2">{entry.date ?? ''}</td>
                      <td className="py-1 pr-2">{entry.type}</td>
                      <td className="py-1 pr-2">{entry.description}</td>
                      <td
                        className={`py-1 pl-2 text-right ${entry.change_minor < 0 ? 'text-red-400' : 'text-green-400'}`}
                      >
                        {penceToPounds(entry.change_minor)}
                      </td>
                      <td className="py-1 pl-2 text-right">
                        {penceToPounds(entry.balance_minor)}
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          )}
        </>
      )}
      <button
        type="button"
        onClick={onClose}
        className="rounded btn-outline px-3 py-1 text-sm"
      >
        {t('accountManagement.csv.close')}
      </button>
    </div>
  );
}
