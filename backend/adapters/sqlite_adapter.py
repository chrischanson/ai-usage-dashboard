import sqlite3
from typing import Any, Dict, Optional
from adapters.base import Adapter, AdapterError

class SqliteAdapter(Adapter):
    def __init__(self, db_path: str, overview_query: str, models_query: Optional[str] = None):
        segments = db_path.replace("\\", "/").split("/")
        if ".." in segments:
            raise ValueError("Path traversal not allowed in db_path")
        self.db_path = db_path
        self.overview_query = overview_query
        self.models_query = models_query

    def fetch(self) -> Dict[str, Any]:
        uri = f"file:{self.db_path}?mode=ro"
        conn = None
        try:
            conn = sqlite3.connect(uri, uri=True)
            conn.row_factory = sqlite3.Row
            cursor = conn.cursor()

            result = {}
            cursor.execute(self.overview_query)
            row = cursor.fetchone()
            result["overview"] = dict(row) if row else {}

            if self.models_query:
                cursor.execute(self.models_query)
                result["models"] = [dict(r) for r in cursor.fetchall()]
            else:
                result["models"] = []

            return result
        except sqlite3.Error as e:
            raise AdapterError(f"SQLite error: {e}")
        except Exception as e:
            raise AdapterError(f"Failed to query database: {e}")
        finally:
            if conn is not None:
                conn.close()
