import { render, screen } from '@testing-library/react';
import { describe, expect, it, vi } from 'vitest';
import { CashRegister } from '@/components/CashRegister';
import { getCashRegister } from '@/api';

vi.mock('@/api', () => ({ getCashRegister: vi.fn() }));

describe('CashRegister', () => {
  it('shows the running balance and flags unusable rows', async () => {
    vi.mocked(getCashRegister).mockResolvedValue({
      entries: [
        {
          index: 0,
          id: null,
          date: '2024-01-01',
          type: 'DEPOSIT',
          description: 'Opening',
          change_minor: 100000,
          balance_minor: 100000,
        },
        {
          index: 1,
          id: null,
          date: '2024-02-01',
          type: 'WITHDRAWAL',
          description: '',
          change_minor: -2050,
          balance_minor: 97950,
        },
      ],
      balance_minor: 97950,
      balance_gbp: 979.5,
      skipped: 1,
    });
    render(<CashRegister owner="a" account="cash" onClose={vi.fn()} />);
    expect(await screen.findAllByText('£979.50')).toHaveLength(2);
    expect(screen.getByText('-£20.50')).toBeInTheDocument();
    expect(screen.getByRole('status')).toHaveTextContent(
      '1 cash row has no usable amount'
    );
  });

  it('reports a load failure', async () => {
    vi.mocked(getCashRegister).mockRejectedValue(new Error('boom'));
    render(<CashRegister owner="a" account="cash" onClose={vi.fn()} />);
    expect(await screen.findByRole('alert')).toHaveTextContent('boom');
  });
});
