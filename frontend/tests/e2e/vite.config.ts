import {defineConfig} from 'vite';
import react from '@vitejs/plugin-react';

// The same build as production, served with the proxy that nginx.conf does there.
export default defineConfig({
  plugins:[react()],
  build:{outDir:process.env.E2E_DIST,emptyOutDir:true},
  preview:{proxy:{'/api':{target:process.env.E2E_API,rewrite:path=>path.replace(/^\/api/,'')}}},
});
