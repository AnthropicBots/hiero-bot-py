from typing import Protocol, runtime_checkable


@runtime_checkable
class VCSClient(Protocol):
    async def get_file_content(
        self,
        owner: str,
        repo: str,
        path: str,
        installation_id: int = 0,
        ref: str | None = None,
    ) -> str | None: ...
