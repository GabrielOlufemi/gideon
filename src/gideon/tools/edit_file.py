from gideon.tools.pathsafe import BASE_PATH, is_safe_path

EDIT_FILE_SCHEMA = {
    "type": "function",
    "function": {
        "name": "edit_file",
        "description": (
            "Replaces an exact snippet of text in an existing file with new text. "
            "old_string must match the file's content exactly (including whitespace) "
            "and must be unique within the file — include enough surrounding context "
            "to guarantee that. Use this for targeted changes instead of write_file, "
            "which would destroy the rest of the file's content."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "path": {
                    "type": "string",
                    "description": "Relative or absolute path to the file to edit"
                },
                "old_string": {
                    "type": "string",
                    "description": "The exact, unique text to find and replace"
                },
                "new_string": {
                    "type": "string",
                    "description": "The text to replace old_string with"
                },
                "replace_all": {
                    "type": "boolean",
                    "description": "If true, replace every occurrence instead of requiring old_string to be unique. Defaults to false."
                }
            },
            "required": ["path", "old_string", "new_string"]
        }
    }
}


def read_exact(target) -> str:
    """Read text without translating line endings."""
    with open(target, "r", encoding="utf-8", newline="") as f:
        return f.read()


def write_exact(target, content: str) -> None:
    with open(target, "w", encoding="utf-8", newline="") as f:
        f.write(content)


def is_crlf(content: str) -> bool:
    """True if every line ending is a Windows one."""
    return "\r\n" in content and content.count("\n") == content.count("\r\n")


def apply_edit(content: str, old_string: str, new_string: str, replace_all: bool = False) -> tuple[str, int]:
    """Return (new content, number of matches), keeping the file's line endings."""
    crlf = is_crlf(content)
    if crlf:
        # Models write \n, so match on that and convert back afterwards
        content, old_string, new_string = (
            s.replace("\r\n", "\n") for s in (content, old_string, new_string)
        )
    count = content.count(old_string)
    result = content.replace(old_string, new_string, -1 if replace_all else 1)
    return (result.replace("\n", "\r\n") if crlf else result), count


def edit_file(path: str, old_string: str, new_string: str, replace_all: bool = False) -> str:
    if not is_safe_path(path):
        return f"Error: '{path}' is outside the allowed directory"

    target = (BASE_PATH / path).resolve()

    if not target.exists():
        return f"Error: {path} does not exist"

    if not target.is_file():
        return f"Error: {path} is not a file"

    if not old_string:
        return "Error: old_string is empty"

    if old_string == new_string:
        return "Error: old_string and new_string are identical, nothing to change"

    try:
        content = read_exact(target)
    except Exception as e:
        return f"Error reading '{path}': {e}"

    new_content, count = apply_edit(content, old_string, new_string, replace_all)

    if count == 0:
        return f"Error: old_string not found in '{path}'"

    if count > 1 and not replace_all:
        return (
            f"Error: old_string appears {count} times in '{path}', "
            "not unique. Add more surrounding context, or pass replace_all=true"
        )

    try:
        write_exact(target, new_content)
    except Exception as e:
        return f"Error writing to '{path}': {e}"

    return f"Successfully edited '{path}'"
