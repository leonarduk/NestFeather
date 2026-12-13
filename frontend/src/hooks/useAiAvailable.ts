import { useEffect, useState } from 'react';
import { getAiConfig } from '../api';

/**
 * Whether the AI the server would use is set up: `true` or `false` once
 * GET /config/ai has answered, `null` while it loads or if it cannot be read.
 *
 * Callers should only block an AI feature on `false`. `null` means "unknown",
 * and a server that cannot say must not switch the feature off.
 *
 * Re-checked each time `enabled` turns true, so a key added in Support is
 * picked up the next time the feature is opened.
 */
export function useAiAvailable(enabled = true): boolean | null {
  const [available, setAvailable] = useState<boolean | null>(null);

  useEffect(() => {
    if (!enabled) return undefined;
    let active = true;
    // Promise.resolve().then so a throw from the call itself is caught too.
    void Promise.resolve()
      .then(() => getAiConfig())
      .then((config) => {
        if (active) setAvailable(config.current.available);
      })
      .catch((err: unknown) => {
        console.warn('Could not check whether an AI is set up', err);
        if (active) setAvailable(null);
      });
    return () => {
      active = false;
    };
  }, [enabled]);

  return available;
}
