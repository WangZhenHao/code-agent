import assert from "node:assert/strict"
import { test } from "node:test"

import { listTemplates, normalizeTemplateName } from "../templates.js"

test("normalizes template names case-insensitively", () => {
  assert.equal(normalizeTemplateName("Vue"), "vue")
  assert.equal(normalizeTemplateName("vue"), "vue")
  assert.equal(normalizeTemplateName("React"), "react")
  assert.equal(normalizeTemplateName("Next.js"), "nextjs")
  assert.equal(normalizeTemplateName("nextjs"), "nextjs")
  assert.equal(normalizeTemplateName("Next"), "nextjs")
  assert.equal(normalizeTemplateName("Nuxt.js"), "nuxt")
  assert.equal(normalizeTemplateName("nuxt"), "nuxt")
  assert.equal(normalizeTemplateName("  VUE  "), "vue")
})

test("rejects unknown template names", () => {
  assert.equal(normalizeTemplateName("angular"), undefined)
  assert.equal(normalizeTemplateName(""), undefined)
  assert.equal(normalizeTemplateName("next.js/../evil"), undefined)
})

test("lists the four supported templates", () => {
  assert.deepEqual(listTemplates(), ["vue", "nextjs", "react", "nuxt"])
})
