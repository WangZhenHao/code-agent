export const TEMPLATES = ["vue", "nextjs", "react", "nuxt"] as const

export type TemplateName = (typeof TEMPLATES)[number]

// Aliases are matched after lowercasing and trimming, so "Next.js" and
// "NUXTJS" both resolve.
const ALIASES: Readonly<Record<string, TemplateName>> = {
  vue: "vue",
  react: "react",
  next: "nextjs",
  nextjs: "nextjs",
  "next.js": "nextjs",
  nuxt: "nuxt",
  nuxtjs: "nuxt",
  "nuxt.js": "nuxt",
}

export function normalizeTemplateName(input: string): TemplateName | undefined {
  return ALIASES[input.trim().toLowerCase()]
}

export function listTemplates(): readonly string[] {
  return TEMPLATES
}
