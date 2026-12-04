import { validateReviewsSearch, type ReviewsSearch } from "./search"

const REPO_STORAGE_KEY = "open-swe.reviews.repo"
const TAB_STORAGE_KEY = "open-swe.reviews.tab"

/** The list filters chosen this session, kept out of the URL so review links stay clean. */
export const reviewFilterMemory = {
  tab(): ReviewsSearch["tab"] {
    return validateReviewsSearch({
      tab: window.sessionStorage.getItem(TAB_STORAGE_KEY),
    }).tab
  },

  repos(): string[] | undefined {
    try {
      return validateReviewsSearch({
        repo: JSON.parse(
          window.sessionStorage.getItem(REPO_STORAGE_KEY) ?? "[]"
        ),
      }).repo
    } catch (error) {
      console.warn("Discarding invalid stored repository filter", error)
      window.sessionStorage.removeItem(REPO_STORAGE_KEY)
      return undefined
    }
  },

  rememberTab(tab: ReviewsSearch["tab"]): void {
    if (tab) window.sessionStorage.setItem(TAB_STORAGE_KEY, tab)
  },

  rememberRepos(repos: string[] | undefined): void {
    if (repos?.length)
      window.sessionStorage.setItem(REPO_STORAGE_KEY, JSON.stringify(repos))
    else window.sessionStorage.removeItem(REPO_STORAGE_KEY)
  },

  /** The URL's filters, with what it leaves out filled from this session's choices. */
  resolve(search: ReviewsSearch): ReviewsSearch {
    const repo = search.repo ?? reviewFilterMemory.repos()
    return {
      ...search,
      tab: search.tab ?? reviewFilterMemory.tab() ?? "mine",
      ...(repo ? { repo } : {}),
    }
  },
}
