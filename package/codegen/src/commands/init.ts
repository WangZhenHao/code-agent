import { readdir, stat } from "node:fs/promises"
import { basename, join, resolve } from "node:path"

import {
  copyTemplate,
  isTemplateReady,
  templateRoot,
  toPackageName,
} from "../scaffold.js"
import { listTemplates, normalizeTemplateName } from "../templates.js"

export interface InitOptions {
  template?: string
  force?: boolean
  /** Override the bundled template directory (used by tests). */
  templateRoot?: string
}

export interface InitResult {
  directory: string
  template: string
  files: string[]
}

export async function runInit(
  directory: string,
  options: InitOptions
): Promise<InitResult> {
  const available = listTemplates().join(", ")

  if (!options.template) {
    throw new Error(
      `Missing required option "-t, --template". Available: ${available}`
    )
  }

  const template = normalizeTemplateName(options.template)
  if (!template) {
    throw new Error(
      `Unknown template "${options.template}". Available: ${available}`
    )
  }

  const root = options.templateRoot ?? templateRoot()
  const srcDir = join(root, template)
  if (!(await isTemplateReady(srcDir))) {
    throw new Error(
      `Template "${template}" is not installed yet (expected files in ${srcDir}).`
    )
  }

  const destDir = resolve(process.cwd(), directory)
  if (await pathExists(destDir)) {
    if (!(await stat(destDir)).isDirectory()) {
      throw new Error(`"${destDir}" exists and is not a directory.`)
    }
    const entries = await readdir(destDir)
    if (entries.length > 0 && !options.force) {
      throw new Error(
        `Target directory "${destDir}" is not empty. Re-run with --force to overwrite files.`
      )
    }
  }

  const projectName = basename(destDir)
  const files = await copyTemplate(
    srcDir,
    destDir,
    {
      projectName,
      packageName: toPackageName(projectName),
    },
    { force: options.force }
  )

  return { directory: destDir, template, files }
}

async function pathExists(path: string): Promise<boolean> {
  try {
    await stat(path)
    return true
  } catch {
    return false
  }
}
