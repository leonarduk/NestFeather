import { render, screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import { MappedCsvImport } from '@/components/MappedCsvImport';
import { fitsHeaders, toMapping } from '@/components/mappedCsvForm';
import {
  getCsvHeaders,
  getCsvMappings,
  importMappedTransactionsCsv,
  saveCsvMapping,
} from '@/api';

vi.mock('@/api', () => ({
  getCsvHeaders: vi.fn(),
  getCsvMappings: vi.fn(),
  importMappedTransactionsCsv: vi.fn(),
  saveCsvMapping: vi.fn(),
  deleteCsvMapping: vi.fn(),
}));

const HEADERS = ['Date', 'Details', 'Money out', 'Money in'];
const PREVIEW = {
  dry_run: true,
  counts: { new: 1, duplicate: 0, error: 0 },
  rows: [
    {
      line: 2,
      status: 'new',
      message: null,
      warning: null,
      date: '2024-01-05',
      type: 'DEPOSIT',
      ticker: null,
      units: null,
      price_gbp: null,
      amount_minor: 150050,
    },
  ],
  mapping_errors: [{ line: 4, message: "'31/02/2024' is not a date" }],
};
const file = new File(['x'], 'bank.csv', { type: 'text/csv' });

describe('MappedCsvImport', () => {
  beforeEach(() => {
    vi.mocked(getCsvHeaders).mockResolvedValue({ headers: HEADERS });
    vi.mocked(getCsvMappings).mockResolvedValue({ mappings: {} });
    vi.mocked(importMappedTransactionsCsv).mockResolvedValue(PREVIEW as never);
    vi.mocked(saveCsvMapping).mockResolvedValue({ name: 'My bank' });
  });

  it('maps columns, previews with unreadable rows, and saves the mapping', async () => {
    const user = userEvent.setup();
    render(
      <MappedCsvImport
        owner="a"
        account="isa"
        onImported={vi.fn()}
        onClose={vi.fn()}
      />
    );
    await user.upload(screen.getByLabelText('CSV file'), file);
    await screen.findByLabelText('Date column');

    expect(screen.getByRole('button', { name: 'Preview' })).toBeDisabled();
    await user.selectOptions(screen.getByLabelText('Date column'), 'Date');
    await user.click(screen.getByLabelText(/separate columns/));
    await user.selectOptions(
      screen.getByLabelText('Money out column'),
      'Money out'
    );
    await user.selectOptions(
      screen.getByLabelText('Money in column'),
      'Money in'
    );
    await user.click(screen.getByRole('button', { name: 'Preview' }));

    await screen.findByText(/Line 4: '31\/02\/2024' is not a date/);
    expect(importMappedTransactionsCsv).toHaveBeenCalledWith(
      'a',
      'isa',
      file,
      expect.objectContaining({
        date: 'Date',
        date_format: '%d/%m/%Y',
        debit: 'Money out',
        credit: 'Money in',
      }),
      true
    );

    await user.type(screen.getByLabelText('Save this mapping as'), 'My bank');
    await user.click(screen.getByRole('button', { name: 'Save mapping' }));
    await waitFor(() =>
      expect(saveCsvMapping).toHaveBeenCalledWith('My bank', expect.any(Object))
    );
  });

  it('applies a saved mapping whose columns are in the file', async () => {
    vi.mocked(getCsvMappings).mockResolvedValue({
      mappings: {
        'My bank': {
          date: 'Date',
          date_format: '%d/%m/%Y',
          debit: 'Money out',
          credit: 'Money in',
        },
      },
    });
    const user = userEvent.setup();
    render(
      <MappedCsvImport
        owner="a"
        account="isa"
        onImported={vi.fn()}
        onClose={vi.fn()}
      />
    );
    await waitFor(() => expect(getCsvMappings).toHaveBeenCalled());
    await user.upload(screen.getByLabelText('CSV file'), file);
    await screen.findByLabelText('Date column');
    await waitFor(() =>
      expect(screen.getByRole('button', { name: 'Preview' })).toBeEnabled()
    );
  });

  it('helpers', () => {
    expect(
      fitsHeaders({ date: 'Date', date_format: 'x', amount: 'Nope' }, HEADERS)
    ).toBe(false);
    expect(
      toMapping({
        date: '',
        dateFormat: '',
        split: false,
        amount: '',
        debit: '',
        credit: '',
        invert: false,
        description: '',
        externalId: '',
      })
    ).toBeNull();
  });
});
