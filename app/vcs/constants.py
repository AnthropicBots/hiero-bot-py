"""Shared constants for VCS provider infrastructure."""

# Safety limit for paginated endpoints.
# At 100 items per page, this caps a single traversal at 5,000 items.
MAX_PAGES = 50
