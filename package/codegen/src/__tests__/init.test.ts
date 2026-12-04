import assert from "node:assert/strict"
import {
  mkdir,
  mkdtemp,
  readFile,
  readdir,
  realpath,
  rm,
  writeFile,
} from "node:fs/promises"
import { tmpdir } from "node:os"
import { join } from "node:path"
import { afterEach, beforeEach, test } from "node:test"

import { runInit } from "../commands/init.js"

let work: string
let templates: string
let cwd: string

beforeEach(async () => {
  work = await mkdtemp(join(tmpdir(), "codegen-init-"))
  templates = join(work, "template")
  cwd = join(work, "cwd")
  await mkdir(cwd, { recursive: true })
  for (const name of ["vue", "nextjs", "react", "nuxt"]) {
    const dir = join(templates, name)
    await mkdir(dir, { recursive: true })
    await writeFile(join(dir, "TEMPLATE.md"), "notes")
    await writeFile(join(dir, "package.json"), '{"name":"{{packageName}}"}')
    await writeFile(join(dir, "_gitignore"), "node_modules\n")
  }
  process.chdir(cwd)
})

afterEach(async () => {
  process.chdir(join(work, ".."))
  await rm(work, { recursive: true, force: true })
})

test("runInit scaffolds into a nested directory and renders the name", async () => {
  const result = await runInit("nested/my-app", {
    template: "Vue",
    templateRoot: templates,
  })

  assert.equal(result.template, "vue")
  assert.equal(
    await realpath(result.directory),
    await realpath(join(cwd, "nested", "my-app"))
  )
  assert.deepEqual(
    JSON.parse(await readFile(join(result.directory, "package.json"), "utf8")),
    { name: "my-app" }
  )
  assert.equal(
    await readFile(join(result.directory, ".gitignore"), "utf8"),
    "node_modules\n"
  )
  assert.deepEqual((await readdir(result.directory)).sort(), [
    ".gitignore",
    "package.json",
  ])
})

test("runInit rejects missing, unknown and uninstalled templates", async () => {
  await assert.rejects(
    runInit("a", { templateRoot: templates }),
    /Missing required option/
  )

  await assert.rejects(
    runInit("a", { template: "angular", templateRoot: templates }),
    /Unknown template "angular". Available: vue, nextjs, react, nuxt/
  )

  await rm(join(templates, "nuxt"), { recursive: true, force: true })
  await mkdir(join(templates, "nuxt"), { recursive: true })
  await assert.rejects(
    runInit("a", { template: "Nuxt.js", templateRoot: templates }),
    /not installed yet/
  )
})

test("runInit refuses a non-empty target unless forced", async () => {
  const dest = join(cwd, "existing")
  await mkdir(dest, { recursive: true })
  await writeFile(join(dest, "keep.txt"), "keep")

  await assert.rejects(
    runInit("existing", { template: "react", templateRoot: templates }),
    /not empty/
  )

  const result = await runInit("existing", {
    template: "react",
    templateRoot: templates,
    force: true,
  })
  assert.ok(result.files.includes("package.json"))
  assert.equal(await readFile(join(dest, "keep.txt"), "utf8"), "keep")
})

test("runInit --force overwrites files that already exist", async () => {
  const dest = join(cwd, "stale")
  await mkdir(dest, { recursive: true })
  await writeFile(join(dest, "package.json"), "stale content")
  await writeFile(join(dest, ".gitignore"), "stale ignore")

  const result = await runInit("stale", {
    template: "vue",
    templateRoot: templates,
    force: true,
  })

  assert.deepEqual(
    JSON.parse(await readFile(join(dest, "package.json"), "utf8")),
    { name: "stale" }
  )
  assert.equal(
    await readFile(join(dest, ".gitignore"), "utf8"),
    "node_modules\n"
  )
  assert.ok(result.files.includes("package.json"))
})

test("runInit accepts an empty existing directory", async () => {
  await mkdir(join(cwd, "empty"), { recursive: true })
  const result = await runInit("empty", {
    template: "nextjs",
    templateRoot: templates,
  })
  assert.ok(result.files.length > 0)
})
