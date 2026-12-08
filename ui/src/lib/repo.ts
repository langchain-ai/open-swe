import { FuzzySearch } from "@/lib/fuzzySearch"
export class RepositoryLabels {
  private readonly owner: string | null

  constructor(fullNames: ReadonlyArray<string>) {
    const owners = new Set(
      fullNames.map((name) => name.split("/")[0]?.toLowerCase())
    )
    this.owner =
      owners.size === 1 ? (owners.values().next().value ?? null) : null
  }

  matches(fullName: string, query: string): boolean {
    return this.score(fullName, query) > 0
  }

  /** Keeps matching items, best first: the repository name, then the owner, then typos; shorter names win ties. */
  rank<T>(
    items: ReadonlyArray<T>,
    query: string,
    fullName: (item: T) => string
  ): Array<T> {
    return FuzzySearch.rankBy(
      items,
      (item) => this.score(fullName(item), query),
      (left, right) =>
        this.nameOf(fullName(left)).length - this.nameOf(fullName(right)).length
    )
  }

  /** Scores the repository name ignoring punctuation; `owner/` in the query narrows to that owner. */
  private score(fullName: string, query: string): number {
    const [owner = "", name = fullName] = fullName.split("/")
    const slash = query.indexOf("/")
    const qualified =
      slash >= 0 &&
      RepositoryLabels.key(owner).startsWith(
        RepositoryLabels.key(query.slice(0, slash))
      )
    const named = new FuzzySearch(
      RepositoryLabels.key(qualified ? query.slice(slash + 1) : query)
    ).score(RepositoryLabels.key(name))
    const anywhere = RepositoryLabels.key(fullName).includes(
      RepositoryLabels.key(query)
    )
    return Math.max(named, anywhere ? 150 : 0)
  }

  private static key(value: string): string {
    return value.toLowerCase().replace(/[^\p{L}\p{N}]/gu, "")
  }

  label(fullName: string): string {
    const owner = this.ownerOf(fullName)
    return owner ? fullName : this.nameOf(fullName)
  }

  /** The owner to show beside the name, or null when every repository shares it. */
  ownerOf(fullName: string): string | null {
    const [owner, name] = fullName.split("/")
    return name && owner && owner.toLowerCase() !== this.owner ? owner : null
  }

  nameOf(fullName: string): string {
    return fullName.split("/")[1] || fullName
  }
}

/** Normalize GitHub repo input to `owner/name`. */
export function normalizeRepoFullName(raw: string): string | null {
  let v = raw.trim()
  for (const prefix of [
    "https://github.com/",
    "http://github.com/",
    "github.com/",
  ]) {
    if (v.toLowerCase().startsWith(prefix)) {
      v = v.slice(prefix.length)
    }
  }
  v = v.replace(/\/$/, "").replace(/\.git$/, "")
  const parts = v.split("/").filter(Boolean)
  if (parts.length !== 2) return null
  return `${parts[0]}/${parts[1]}`
}
