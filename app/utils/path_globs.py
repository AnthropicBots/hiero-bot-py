from fnmatch import fnmatchcase


def matches_path(filename: str, pattern: str) -> bool:
    """Match POSIX path components, with `**` spanning zero or more components."""
    parts = filename.split("/")
    positions = {0}
    for segment in pattern.split("/"):
        if segment == "**":
            # Every position at or after the earliest match is reachable.
            positions = set(range(min(positions), len(parts) + 1))
        else:
            positions = {
                index + 1 for index in positions
                if index < len(parts) and fnmatchcase(parts[index], segment)
            }
        if not positions:
            return False
    return len(parts) in positions
