/**
 * Frontend plugin fixture that lives OUTSIDE frontend/ on purpose (#6836,
 * the plugin-packaging ADR §4.5). CI builds the
 * frontend with NESTFEATHER_PLUGIN_ENTRIES pointing here
 * (frontend/scripts/verify-plugin-build.mjs) to prove that an entry in
 * another directory resolves `@nestfeather/host` and bare imports such as
 * `react` against the host's node_modules, and that the public build never
 * contains this fixture's marker string.
 *
 * This directory deliberately has no package.json or node_modules.
 */
import { lazy } from 'react';
import {
  HOST_API_VERSION,
  type NestFeatherFrontendPlugin,
} from '@nestfeather/host';

const fixturePlugin: NestFeatherFrontendPlugin = {
  id: 'build-fixture',
  hostApiVersion: HOST_API_VERSION,
  pages: [
    {
      mode: 'plugin-build-fixture',
      routeSegment: 'plugin-build-fixture',
      section: 'standalone',
      priority: 900,
      defaultPath: () => '/plugin-build-fixture',
      routePath: '/plugin-build-fixture',
      lazyComponent: lazy(() => import('./FixturePage')),
    },
  ],
  configDefaults: { tabs: { 'plugin-build-fixture': true } },
};

export default fixturePlugin;
