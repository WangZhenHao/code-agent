# nextjs template

Placeholder — 此目录尚未放入真实模板内容，`codegen init -t nextjs` 会报
"not installed yet"。

放入模板时请遵守以下约定：

- 本目录的内容即生成项目的根目录，会原样复制到 `codegen init <dir>` 的目标位置。
- 文本文件支持占位符：`{{projectName}}`（目标目录名原样）、`{{packageName}}`（规范化后的合法 npm 包名）。
  `package.json` 的 `name` 用 `{{packageName}}`。
- 不要放 `node_modules`、`.next`、`.nuxt`、`dist` 和锁文件（`pnpm-lock.yaml` 等），这些不会被复制。
- 模板里的 `.gitignore` / `.npmignore` 存为 `_gitignore` / `_npmignore`，生成时会自动还原。
- 本文件 `TEMPLATE.md` 只给维护者看，不会复制进生成的项目；目录里除它之外没有文件时视为模板未就绪。
