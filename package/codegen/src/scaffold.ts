import { copyFile, mkdir, readFile, readdir, writeFile } from "node:fs/promises"
import { dirname, extname, join } from "node:path"
import { fileURLToPath } from "node:url"

export interface TemplateVars {
  /** Raw directory name the project is generated into. */
  projectName: string
  /** npm-safe name (lowercase, no spaces), used for package.json "name". */
  packageName: string
}

export interface CopyOptions {
  force?: boolean
}

/** Maintainer notes inside a template; never copied into the project. */
const TEMPLATE_META = "TEMPLATE.md"

const SKIP_NAMES = new Set([
  "node_modules",
  ".git",
  ".next",
  ".nuxt",
  ".output",
  "dist",
  ".pnpm-store",
  ".DS_Store",
])

const SKIP_FILES = new Set([
  "pnpm-lock.yaml",
  "package-lock.json",
  "yarn.lock",
  "bun.lock",
  "bun.lockb",
])

// npm drops .gitignore/.npmignore from published tarballs, so templates keep
// them under underscore names and the scaffolder restores them.
const RENAMES: Readonly<Record<string, string>> = {
  _gitignore: ".gitignore",
  _npmignore: ".npmignore",
}

const TEXT_EXTENSIONS = new Set([
  ".json",
  ".jsonc",
  ".ts",
  ".tsx",
  ".mts",
  ".cts",
  ".js",
  ".jsx",
  ".mjs",
  ".cjs",
  ".vue",
  ".svelte",
  ".css",
  ".scss",
  ".html",
  ".md",
  ".mdx",
  ".yaml",
  ".yml",
  ".toml",
  ".txt",
  ".xml",
  ".svg",
  ".env",
])

const TEXT_BASENAMES = new Set([
  ".gitignore",
  ".npmignore",
  ".npmrc",
  ".nvmrc",
  ".prettierrc",
  ".prettierignore",
  ".editorconfig",
  "Dockerfile",
  "Makefile",
  "LICENSE",
])

/** Absolute path of the bundled template directory, resolved from this file. */
export function templateRoot(): string {
  return fileURLToPath(new URL("../template", import.meta.url))
}

export function toPackageName(projectName: string): string {
  const name = projectName
    .trim()
    .toLowerCase()
    .replace(/[^a-z0-9._-]+/g, "-")
    .replace(/^[._-]+|[._-]+$/g, "")
  return name || "app"
}

export function render(text: string, vars: TemplateVars): string {
  return text
    .replaceAll("{{projectName}}", vars.projectName)
    .replaceAll("{{packageName}}", vars.packageName)
}

export async function isTemplateReady(dir: string): Promise<boolean> {
  try {
    const entries = await readdir(dir, { withFileTypes: true })
    return entries.some(
      (entry) => entry.name !== TEMPLATE_META && entry.name !== ".DS_Store"
    )
  } catch {
    return false
  }
}

function isTextFile(name: string): boolean {
  return (
    TEXT_EXTENSIONS.has(extname(name).toLowerCase()) || TEXT_BASENAMES.has(name)
  )
}

/**
 * Recursively copies `srcDir` into `destDir`, rendering placeholders in text
 * files and skipping installed/junk files. Returns paths relative to destDir.
 */
export async function copyTemplate(
  srcDir: string,
  destDir: string,
  vars: TemplateVars,
  options: CopyOptions = {}
): Promise<string[]> {
  const written: string[] = []
  await copyDir(srcDir, destDir, "", vars, options, written)
  return written
}

async function copyDir(
  srcDir: string,
  destDir: string,
  prefix: string,
  vars: TemplateVars,
  options: CopyOptions,
  written: string[]
): Promise<void> {
  const entries = await readdir(srcDir, { withFileTypes: true })
  for (const entry of entries) {
    const rel = prefix ? join(prefix, entry.name) : entry.name

    if (SKIP_NAMES.has(entry.name) || SKIP_FILES.has(entry.name)) continue
    if (!prefix && entry.name === TEMPLATE_META) continue

    const srcPath = join(srcDir, entry.name)
    const targetName = RENAMES[entry.name] ?? entry.name
    const destPath = join(destDir, targetName)

    if (entry.isDirectory()) {
      await mkdir(destPath, { recursive: true })
      await copyDir(srcPath, destPath, rel, vars, options, written)
      continue
    }

    if (entry.isSymbolicLink()) continue

    await mkdir(dirname(destPath), { recursive: true })
    if (!options.force && (await exists(destPath))) {
      throw new Error(
        `Refusing to overwrite "${rel}". Re-run with --force to overwrite.`
      )
    }

    if (isTextFile(entry.name)) {
      const content = render(await readFile(srcPath, "utf8"), vars)
      await writeFile(destPath, content)
    } else {
      await copyFile(srcPath, destPath)
    }
    written.push(rel)
  }
}

async function exists(path: string): Promise<boolean> {
  try {
    await readFile(path).then(() => undefined)
    return true
  } catch {
    return false
  }
}
