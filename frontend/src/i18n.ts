import i18n from 'i18next';
import { initReactI18next } from 'react-i18next';

import en from './locales/en/translation.json';

// NestFeather ships in English only.
i18n
  .use(initReactI18next)
  .init({
    resources: {
      en: { translation: en },
    },
    // en-GB resolves to the 'en' resources and drives Intl date/number/currency formatting.
    lng: 'en-GB',
    fallbackLng: 'en',
    interpolation: { escapeValue: false },
  });

export default i18n;
