import {defineConfig} from 'vitest/config';
import react from '@vitejs/plugin-react';

// The tests live outside src/, so the production build neither compiles nor ships them.
export default defineConfig({
  plugins:[react()],
  test:{environment:'jsdom',include:['tests/unit/**/*.test.{ts,tsx}'],setupFiles:['tests/unit/setup.ts'],restoreMocks:true,unstubGlobals:true},
});
