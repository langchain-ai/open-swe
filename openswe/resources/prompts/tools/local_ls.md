List entries in one explicitly requested local directory on the connected desktop; `path` is absolute or starts with `~/`.
Returns up to 500 sorted entries with each entry's name and type (`file`, `dir`, `symlink`, `other`).
Prefer this over `local_execute` (`ls` / `find`) when inspecting a local folder the user named.
Do not enumerate the machine outside folders the user asked about, and do not list credential directories.
