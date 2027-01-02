import { defineConfig } from 'vitest/config';

export default defineConfig({
  test: {
    environment: 'node',
    include: ['src/**/*.test.ts'],
    // Keep the suite out of the user's conditional-request cache; the cache
    // tests opt back in with a temporary directory.
    env: { ACTIVELOOM_GH_CACHE: 'off' },
  },
});
