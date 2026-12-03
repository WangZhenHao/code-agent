import js from "@eslint/js"
import tseslint from "typescript-eslint"
import prettier from "eslint-config-prettier/flat"

export default tseslint.config(
  { ignores: ["dist", "node_modules", "template"] },
  {
    files: ["**/*.ts"],
    extends: [
      js.configs.recommended,
      ...tseslint.configs.recommendedTypeChecked,
    ],
    languageOptions: {
      parserOptions: {
        projectService: true,
        tsconfigRootDir: import.meta.dirname,
      },
    },
  },
  {
    files: ["src/__tests__/**/*.ts"],
    rules: {
      // node:test registers tests synchronously; the returned promise is the
      // runner's, not one we need to await here.
      "@typescript-eslint/no-floating-promises": "off",
    },
  },
  prettier
)
