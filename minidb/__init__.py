"""minidb: a small relational database with paged storage and B+tree indexes."""
from .database import Database, Result
from .errors import DBError

__all__ = ["Database", "Result", "DBError"]
