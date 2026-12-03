#!/usr/bin/env node

import { createRequire } from "node:module"

import { Command } from "commander"

import { runInit } from "./commands/init.js"
import { listTemplates } from "./templates.js"

const require = createRequire(import.meta.url)
const pkg = require("../package.json") as { version: string }

const program = new Command()
  .name("codegen")
  .description("Scaffold a project from a built-in template")
  .version(pkg.version, "-v, --version")
  .showHelpAfterError()

program
  .command("init")
  .description("Generate a new project in <directory>")
  .argument("<directory>", "target directory")
  .option(
    "-t, --template <name>",
    `template name (${listTemplates().join(", ")})`
  )
  .option("-f, --force", "overwrite files in a non-empty directory")
  .action(
    async (
      directory: string,
      options: { template?: string; force?: boolean }
    ) => {
      try {
        const result = await runInit(directory, options)
        console.log(
          `\nCreated ${result.directory} from template "${result.template}" (${result.files.length} files).\n`
        )
        console.log("Next steps:")
        console.log(`  cd ${directory}`)
        console.log("  pnpm install")
        console.log("  pnpm dev\n")
      } catch (error) {
        console.error(
          `error: ${error instanceof Error ? error.message : String(error)}`
        )
        process.exitCode = 1
      }
    }
  )

program.action(() => {
  program.outputHelp()
  process.exitCode = 1
})

await program.parseAsync()
