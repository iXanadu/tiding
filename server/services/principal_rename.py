"""Principal rename remains closed until the guarded writer is ready."""

RENAME_UNAVAILABLE = "rename_unavailable"


class Conflict(Exception):
    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


async def rename(old, new, *, dry_run, keep_alias, actor, authorize):
    raise Conflict(RENAME_UNAVAILABLE)
