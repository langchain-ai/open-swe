export function safeModelLabel(model: string): string {
  const sanitized = model.replace(/[^A-Za-z0-9._:/+-]/g, "-")
  const separator = sanitized.indexOf(":")
  const prefix = separator === -1 ? "" : sanitized.slice(0, separator + 1)
  const path = separator === -1 ? sanitized : sanitized.slice(separator + 1)
  const name = path.split("/").at(-1) ?? ""
  return `${prefix}${name}`.slice(0, 48).replace(/^-+|-+$/g, "")
}

/** A model's catalog label, or its sanitized id when the catalog does not list it. */
export function modelDisplayLabel(
  models: ReadonlyArray<{ id: string; label: string }>,
  id: string
): string {
  return models.find((model) => model.id === id)?.label ?? safeModelLabel(id)
}

/** The note on a turn whose call the fallback model answered. */
export function modelFallbackNote(
  models: ReadonlyArray<{ id: string; label: string }>,
  fallback: { planned: string; answered: string }
): string {
  return `Answered by ${modelDisplayLabel(models, fallback.answered)} instead of ${modelDisplayLabel(models, fallback.planned)}`
}
