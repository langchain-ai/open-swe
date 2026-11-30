Copy one file from the cloud sandbox onto the connected desktop (binary or text, up to 10 MiB).
`sandbox_path` must be an absolute path in the cloud sandbox; `path` is the local destination (absolute or starting with `~/`), whose parent directory must exist.
Use this for binary deliverables (PDFs, decks, spreadsheets, images) or files over 64 KiB instead of `local_write_file`.
Never export credentials or retry denied operations through another tool.
