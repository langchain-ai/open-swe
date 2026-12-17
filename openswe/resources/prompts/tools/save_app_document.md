Save a document, with files from the sandbox as its attachments, to an app this review works for.

Writes go to the app's storage shared for this pull request's repository, only into collections the app's review step names, and only under keys starting `pulls/<this pull request's number>/`.
A key ending in `/` gets a time-ordered id appended, so the newest of a prefix reads first; the result returns the full key.
Saving the same key again replaces the document and any file of the same name.
For apps using `plan_app_comparisons`, give a key ending in `/` and omit `files`, `report.scenarios` and `report.coverage`: the save reads them from this run's checklist and screenshot directory.

Args:
- app: The app's id, as this review's instructions give it.
- collection: One of the collections the app's review step names.
- key: Where the document goes, starting `pulls/<number>/`.
- document: The JSON object the app's instructions describe, at most 256 kB.
- files: Optional attachments, as `{name: path}`: each name of letters, digits, `.`, `_` and `-`, and each path an absolute path under `/workspace/` of a PNG, JPEG, WebP or GIF image, or a WebM or MP4 video, at most 8 MiB.
  At most 72.

Returns: `{success: True, key, url?}`, or `{success: False, error}`.
When the approved app declares `review.path`, `url` is its authenticated dashboard result page, not an attachment download.
Keep this returned URL for a genuine saved result; after recording `complete`, `publish_review` can include it without exposing private attachments.
