import assert from "node:assert/strict"
import { mkdir, mkdtemp, readFile, rm, writeFile } from "node:fs/promises"
import { tmpdir } from "node:os"
import { join } from "node:path"
import { afterEach, beforeEach, test } from "node:test"

import {
  copyTemplate,
  isTemplateReady,
  render,
  templateRoot,
  toPackageName,
} from "../scaffold.js"

let work: string

beforeEach(async () => {
  work = await mkdtemp(join(tmpdir(), "codegen-test-"))
})

afterEach(async () => {
  await rm(work, { recursive: true, force: true })
})

async function makeTemplate(name: string): Promise<string> {
  const dir = join(work, "tpl", name)
  await mkdir(join(dir, "src"), { recursive: true })
  await writeFile(join(dir, "TEMPLATE.md"), "# maintainer notes")
  await writeFile(
    join(dir, "package.json"),
    '{"name":"{{packageName}}","title":"{{projectName}}"}\n'
  )
  await writeFile(join(dir, "src", "main.ts"), "// {{projectName}}\n")
  await writeFile(join(dir, "_gitignore"), "node_modules\n")
  return dir
}

test("toPackageName produces a valid npm name", () => {
  assert.equal(toPackageName("my-app"), "my-app")
  assert.equal(toPackageName("My App"), "my-app")
  assert.equal(toPackageName("My_App"), "my_app")
  assert.equal(toPackageName("  hello.world  "), "hello.world")
  assert.equal(toPackageName("中文项目"), "app")
  assert.equal(toPackageName("---"), "app")
  assert.equal(toPackageName("a b/c"), "a-b-c")
})

test("render replaces both placeholders", () => {
  assert.equal(
    render("{{packageName}} / {{projectName}}", {
      packageName: "my-app",
      projectName: "My App",
    }),
    "my-app / My App"
  )
})

test("copyTemplate renders text, renames _gitignore, skips junk", async () => {
  const src = await makeTemplate("vue")
  await mkdir(join(src, "node_modules", "x"), { recursive: true })
  await writeFile(join(src, "node_modules", "x", "index.js"), "x")
  await writeFile(join(src, "pnpm-lock.yaml"), "lockfileVersion: 9")
  await writeFile(join(src, "logo.bin"), Buffer.from([0, 1, 2, 255]))
  await writeFile(join(src, ".DS_Store"), "junk")

  const dest = join(work, "out")
  await copyTemplate(src, dest, {
    packageName: "my-app",
    projectName: "My App",
  })

  assert.deepEqual(
    JSON.parse(await readFile(join(dest, "package.json"), "utf8")),
    { name: "my-app", title: "My App" }
  )
  assert.equal(
    await readFile(join(dest, "src", "main.ts"), "utf8"),
    "// My App\n"
  )
  assert.equal(
    await readFile(join(dest, ".gitignore"), "utf8"),
    "node_modules\n"
  )
  assert.deepEqual(
    [...new Uint8Array(await readFile(join(dest, "logo.bin")))],
    [0, 1, 2, 255]
  )

  for (const skipped of [
    "TEMPLATE.md",
    "node_modules",
    "pnpm-lock.yaml",
    ".DS_Store",
  ]) {
    await assert.rejects(readFile(join(dest, skipped)))
  }
})

test("copyTemplate refuses to overwrite without force", async () => {
  const src = await makeTemplate("react")
  const dest = join(work, "out")
  await mkdir(dest, { recursive: true })
  await writeFile(join(dest, "package.json"), "existing")

  await assert.rejects(
    copyTemplate(src, dest, { packageName: "app", projectName: "app" }),
    /Refusing to overwrite/
  )
  assert.equal(await readFile(join(dest, "package.json"), "utf8"), "existing")

  await copyTemplate(
    src,
    dest,
    { packageName: "app", projectName: "app" },
    { force: true }
  )
  assert.equal(
    (
      JSON.parse(await readFile(join(dest, "package.json"), "utf8")) as {
        name?: string
      }
    ).name,
    "app"
  )
})

test("isTemplateReady needs more than the maintainer TEMPLATE.md", async () => {
  const empty = join(work, "tpl", "empty")
  await mkdir(empty, { recursive: true })
  await writeFile(join(empty, "TEMPLATE.md"), "notes")
  assert.equal(await isTemplateReady(empty), false)

  const ready = await makeTemplate("nextjs")
  assert.equal(await isTemplateReady(ready), true)
  assert.equal(await isTemplateReady(join(work, "tpl", "missing")), false)
})

test("templateRoot points at the package template/ directory", () => {
  assert.match(templateRoot(), /[\\/]template$/)
})
