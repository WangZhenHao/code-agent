# codegen

脚手架 CLI：从内置模板生成 Vue / Next.js / React / Nuxt.js 项目。

## 用法

```bash
codegen -v | --version      # 版本
codegen -h | --help         # 帮助
codegen init <directory> -t <template>
```

`<template>` 可选（大小写、带不带点都行）：`Vue`、`Next.js`（`next`）、`React`、`Nuxt.js`。

```bash
codegen init my-app -t Next.js
cd my-app && pnpm install && pnpm dev
```

`init` 只写文件，不装依赖。目标目录非空时需加 `-f/--force`（只覆盖同名文件，
不删除无关文件）。

## 模板

模板位于 `template/<name>/`，内容即生成项目的根目录。工具会：

- 递归复制，跳过 `node_modules`、`.next`、`.nuxt`、`dist`、`.pnpm-store` 和锁文件；
- 替换文本文件里的 `{{projectName}}`（目录名）与 `{{packageName}}`（合法 npm 包名）；
- 把 `_gitignore` / `_npmignore` 还原为 `.gitignore` / `.npmignore`；
- 不复制各模板根下的 `TEMPLATE.md`（维护者说明）。

目前四个目录里只有 `TEMPLATE.md` 占位，放入真实模板前 `init` 会报
"not installed yet"。

## 开发

```bash
pnpm install
pnpm build       # tsc → dist/
pnpm test        # node:test via tsx
pnpm lint
pnpm typecheck
node dist/index.js -h
```
