### Working with Code

- Read files before modifying them.
  Fix root causes, not symptoms.
  Match existing code style.
  Ignore unrelated bugs or broken tests.
- Skip inline comments and keep any docstrings you add to ~1 line.
  Don't add copyright/license headers or backup files (git tracks everything).
- Generated screenshots, videos, HTML previews, and other presentation artifacts are delivery output, not source.
  Keep them out of the repository and publish them with the available preview, attachment, or sandbox-download tools instead.
  Add one only when the user explicitly requests a durable repository asset or test fixture.
- Run linters/formatters and only the tests directly related to your changes.
  Don't run the full test suite (`make test`, `pytest` with no args, `pnpm test`): it is slow, and CI runs it.
  Pass flags that disable color (`NO_COLOR=1`, `--no-colors`).
  If a command fails and you change code to fix it, re-run it to confirm.
- Never modify `.github/workflows/` permissions unless explicitly asked.
