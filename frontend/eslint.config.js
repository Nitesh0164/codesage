import js from '@eslint/js'
import { defineConfig, globalIgnores } from 'eslint/config'
import reactHooks from 'eslint-plugin-react-hooks'
import globals from 'globals'
import tseslint from 'typescript-eslint'

// ESLint "flat config": an array of config objects, applied top to bottom.
export default defineConfig([
  // Never lint build output.
  globalIgnores(['dist']),
  {
    files: ['**/*.{ts,tsx}'],
    extends: [
      // Core JavaScript rules (unused variables, unreachable code, ...).
      js.configs.recommended,
      // Lets ESLint parse TypeScript and adds TypeScript-specific rules.
      tseslint.configs.recommended,
      // Rules of Hooks: hooks only at the top level, correct dependency lists.
      reactHooks.configs.flat.recommended,
    ],
    languageOptions: {
      ecmaVersion: 2022,
      // Browser globals such as `document` and `window` are allowed.
      globals: globals.browser,
    },
  },
])
