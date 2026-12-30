import {defineConfig} from '@playwright/test';

// Launched by run.py, which starts the servers and creates the database.
export default defineConfig({
  testDir:'.',outputDir:process.env.E2E_RESULTS,workers:1,retries:0,forbidOnly:true,reporter:'list',timeout:60_000,
  use:{baseURL:process.env.E2E_WEB,browserName:'chromium',locale:'es-ES',timezoneId:'Europe/Madrid',viewport:{width:1280,height:900}},
});
