
import os
import fnmatch

# Directories that should never be traversed
EXCLUDE_FOLDERS = {
    ".git",
    "__pycache__",
    ".pytest_cache",
    ".mypy_cache",
    ".ruff_cache",
    "Scripts",
    "Lib",
    "venv",
    ".venv",
    "build",
    "dist",
    "node_modules",
    "other codes",
    "typings",
    "logs",
    "test_reports",
}

# Only show relevant source/configuration file types
INCLUDE_EXTENSIONS = {
    ".py",
    ".pyi",
    ".spec",
    ".md",
    ".toml",
    ".ini",
    ".cfg",
    ".json",
    ".yaml",
    ".yml",
    ".bat",
    ".ps1",
    ".iss",
    ".xml",
}

# Important files to retain regardless of extension
INCLUDE_FILES = {
    "requirements.txt",
    "README.md",
    ".gitignore",
    ".gitmodules",
    "pyproject.toml",
    "pytest.ini",
    "setup.cfg",
}

# Skip logs, databases, generated reports and binary assets
EXCLUDE_FILE_PATTERNS = {
    "*.log",
    "*.db",
    "*.sqlite",
    "*.sqlite3",
    "*.pyc",
    "*.pyd",
    "*.dll",
    "*.exe",
    "*.zip",
    "*.7z",
    "*.pdf",
    "*.xlsx",
    "*.xls",
    "*.png",
    "*.jpg",
    "*.jpeg",
    "*.ico",
    "*.bmp",
    "*.gif",
    "*.webp",
    "*.mp4",
    "*.wav",
    "*.mp3",
    "unit-suite-*",
    "session.txt",
}

MAX_DEPTH = 5


def should_include_file(filename):
    if any(fnmatch.fnmatch(filename.lower(), p.lower())
           for p in EXCLUDE_FILE_PATTERNS):
        return False

    if filename in INCLUDE_FILES:
        return True

    if filename.lower().startswith("requirements") and filename.endswith(".txt"):
        return True

    return os.path.splitext(filename)[1].lower() in INCLUDE_EXTENSIONS


def print_tree(folder=".", indent="", depth=0):
    if depth > MAX_DEPTH:
        return

    try:
        items = sorted(os.listdir(folder), key=str.lower)
    except (PermissionError, FileNotFoundError, OSError):
        return

    visible_items = []

    for item in items:
        path = os.path.join(folder, item)

        if os.path.isdir(path):
            if item not in EXCLUDE_FOLDERS:
                visible_items.append((item, path, True))

        elif should_include_file(item):
            visible_items.append((item, path, False))

    for index, (item, path, is_directory) in enumerate(visible_items):
        is_last = index == len(visible_items) - 1

        connector = "`-- " if is_last else "|-- "
        print(indent + connector + item)

        if is_directory:
            extension = "    " if is_last else "|   "
            print_tree(path, indent + extension, depth + 1)


if __name__ == "__main__":
    print("PROJECT STRUCTURE")
    print("=" * 60)
    print_tree(".")
