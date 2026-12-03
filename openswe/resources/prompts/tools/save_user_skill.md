Create or update a skill owned by the triggering user.

Call this when the user asks to create or modify a reusable skill.
The name must use lowercase letters, numbers, and single hyphens.
`files` adds text files beside the skill's `SKILL.md`, such as scripts, references or templates, keyed by path relative to the skill's folder (`scripts/check.sh`); a file with the same path is replaced and other files are kept.
Runs read them at `/my-skills/<name>/<path>`.
Changes apply to future runs and cannot affect another user's or a bundled skill.
