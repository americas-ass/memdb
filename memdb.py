#!/usr/bin/env python3
"""
MemDB — In-memory document database with FTS and persistence
UNIQUE: Zero-dep Python document store with full-text search, indexes,
TTL, JSON persistence, and SQL-like queries. Replaces SQLite for
simple apps. One file, import and go.
"""
import json, sys, time, re, hashlib, bisect
from pathlib import Path
from dataclasses import dataclass, field
from typing import Any, Optional, Callable

__version__ = "1.0.0"


class Index:
    """Sorted index for fast lookups."""
    def __init__(self, field_name: str, unique: bool = False):
        self.field = field_name
        self.unique = unique
        self._data: dict[Any, list[str]] = {}  # value -> [doc_ids]

    def add(self, doc_id: str, value: Any):
        if self.unique and value in self._data:
            raise ValueError(f"Unique constraint: '{self.field}' = '{value}' already exists")
        self._data.setdefault(value, []).append(doc_id)

    def remove(self, doc_id: str, value: Any):
        if value in self._data:
            self._data[value] = [d for d in self._data[value] if d != doc_id]
            if not self._data[value]:
                del self._data[value]

    def find(self, value: Any) -> list[str]:
        return self._data.get(value, [])

    def range(self, min_val: Any, max_val: Any) -> list[str]:
        result = []
        for val, ids in self._data.items():
            if min_val <= val <= max_val:
                result.extend(ids)
        return result


class FTSIndex:
    """Simple inverted index for full-text search."""
    def __init__(self, fields: list[str]):
        self.fields = fields
        self._index: dict[str, set[str]] = {}  # token -> {doc_ids}
        self._stop_words = {"the", "a", "an", "is", "are", "was", "were", "in", "on", "at",
                           "to", "for", "of", "and", "or", "not", "it", "this", "that"}

    def _tokenize(self, text: str) -> set[str]:
        words = re.findall(r'\w+', text.lower())
        return {w for w in words if w not in self._stop_words and len(w) > 1}

    def add(self, doc_id: str, doc: dict):
        for f in self.fields:
            val = doc.get(f, "")
            if isinstance(val, str):
                for token in self._tokenize(val):
                    self._index.setdefault(token, set()).add(doc_id)

    def remove(self, doc_id: str, doc: dict):
        for f in self.fields:
            val = doc.get(f, "")
            if isinstance(val, str):
                for token in self._tokenize(val):
                    if token in self._index:
                        self._index[token].discard(doc_id)

    def search(self, query: str) -> list[tuple[str, int]]:
        tokens = self._tokenize(query)
        if not tokens:
            return []
        scores: dict[str, int] = {}
        for token in tokens:
            for doc_id in self._index.get(token, set()):
                scores[doc_id] = scores.get(doc_id, 0) + 1
        return sorted(scores.items(), key=lambda x: x[1], reverse=True)


class Collection:
    """A collection of documents."""

    def __init__(self, name: str):
        self.name = name
        self._docs: dict[str, dict] = {}
        self._indexes: dict[str, Index] = {}
        self._fts: Optional[FTSIndex] = None
        self._ttl: dict[str, float] = {}
        self._counter = 0

    def _gen_id(self) -> str:
        self._counter += 1
        return hashlib.md5(f"{self.name}:{self._counter}:{time.time()}".encode()).hexdigest()[:12]

    def create_index(self, field: str, unique: bool = False):
        idx = Index(field, unique)
        for doc_id, doc in self._docs.items():
            if field in doc:
                idx.add(doc_id, doc[field])
        self._indexes[field] = idx

    def enable_fts(self, fields: list[str]):
        self._fts = FTSIndex(fields)
        for doc_id, doc in self._docs.items():
            self._fts.add(doc_id, doc)

    def insert(self, doc: dict, ttl: float = 0) -> str:
        doc_id = doc.get("_id") or self._gen_id()
        doc["_id"] = doc_id
        doc["_created"] = time.time()
        doc["_updated"] = doc["_created"]

        for fname, idx in self._indexes.items():
            if fname in doc:
                idx.add(doc_id, doc[fname])

        if self._fts:
            self._fts.add(doc_id, doc)

        self._docs[doc_id] = doc
        if ttl > 0:
            self._ttl[doc_id] = time.time() + ttl

        return doc_id

    def insert_many(self, docs: list[dict]) -> list[str]:
        return [self.insert(d) for d in docs]

    def get(self, doc_id: str) -> Optional[dict]:
        self._cleanup_expired()
        return self._docs.get(doc_id)

    def find(self, query: dict = None, sort: str = None, limit: int = 0, skip: int = 0) -> list[dict]:
        self._cleanup_expired()
        results = []

        if query and len(query) == 1:
            field, value = next(iter(query.items()))
            if field in self._indexes and not isinstance(value, dict):
                ids = self._indexes[field].find(value)
                results = [self._docs[i] for i in ids if i in self._docs]
                return self._apply_sort_limit(results, sort, limit, skip)

        for doc in self._docs.values():
            if query is None or self._match(doc, query):
                results.append(doc)

        return self._apply_sort_limit(results, sort, limit, skip)

    def find_one(self, query: dict) -> Optional[dict]:
        results = self.find(query, limit=1)
        return results[0] if results else None

    def search(self, query: str, limit: int = 10) -> list[dict]:
        if not self._fts:
            raise RuntimeError("FTS not enabled. Call collection.enable_fts(['field1', ...])")
        results = self._fts.search(query)
        return [self._docs[doc_id] for doc_id, _ in results[:limit] if doc_id in self._docs]

    def update(self, query: dict, updates: dict) -> int:
        count = 0
        for doc in self.find(query):
            doc_id = doc["_id"]
            for fname, idx in self._indexes.items():
                if fname in doc:
                    idx.remove(doc_id, doc[fname])

            if self._fts:
                self._fts.remove(doc_id, doc)

            for key, value in updates.items():
                if key.startswith("_"):
                    continue
                doc[key] = value
            doc["_updated"] = time.time()

            for fname, idx in self._indexes.items():
                if fname in doc:
                    idx.add(doc_id, doc[fname])
            if self._fts:
                self._fts.add(doc_id, doc)

            count += 1
        return count

    def delete(self, query: dict) -> int:
        to_delete = self.find(query)
        for doc in to_delete:
            doc_id = doc["_id"]
            for fname, idx in self._indexes.items():
                if fname in doc:
                    idx.remove(doc_id, doc[fname])
            if self._fts:
                self._fts.remove(doc_id, doc)
            del self._docs[doc_id]
            self._ttl.pop(doc_id, None)
        return len(to_delete)

    def count(self, query: dict = None) -> int:
        if query is None:
            return len(self._docs)
        return len(self.find(query))

    def _match(self, doc: dict, query: dict) -> bool:
        for key, value in query.items():
            doc_val = doc.get(key)
            if isinstance(value, dict):
                for op, op_val in value.items():
                    if op == "$gt" and not (doc_val is not None and doc_val > op_val): return False
                    elif op == "$gte" and not (doc_val is not None and doc_val >= op_val): return False
                    elif op == "$lt" and not (doc_val is not None and doc_val < op_val): return False
                    elif op == "$lte" and not (doc_val is not None and doc_val <= op_val): return False
                    elif op == "$ne" and doc_val == op_val: return False
                    elif op == "$in" and doc_val not in op_val: return False
                    elif op == "$regex" and not re.search(op_val, str(doc_val or "")): return False
                    elif op == "$exists" and (key in doc) != op_val: return False
            elif doc_val != value:
                return False
        return True

    def _apply_sort_limit(self, results, sort, limit, skip):
        if sort:
            reverse = sort.startswith("-")
            field = sort.lstrip("-")
            results.sort(key=lambda d: d.get(field, ""), reverse=reverse)
        if skip:
            results = results[skip:]
        if limit:
            results = results[:limit]
        return results

    def _cleanup_expired(self):
        now = time.time()
        expired = [k for k, v in self._ttl.items() if v <= now]
        for doc_id in expired:
            if doc_id in self._docs:
                doc = self._docs[doc_id]
                for fname, idx in self._indexes.items():
                    if fname in doc:
                        idx.remove(doc_id, doc[fname])
                del self._docs[doc_id]
            del self._ttl[doc_id]


class MemDB:
    """In-memory document database with persistence."""

    def __init__(self, path: str = None):
        self.path = Path(path) if path else None
        self.collections: dict[str, Collection] = {}
        if self.path and self.path.exists():
            self._load()

    def collection(self, name: str) -> Collection:
        if name not in self.collections:
            self.collections[name] = Collection(name)
        return self.collections[name]

    def drop(self, name: str):
        self.collections.pop(name, None)

    def save(self):
        if not self.path:
            raise RuntimeError("No path set. Create MemDB with a path argument.")
        data = {}
        for name, col in self.collections.items():
            data[name] = {
                "docs": col._docs,
                "counter": col._counter,
            }
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text(json.dumps(data, default=str, indent=2))

    def _load(self):
        data = json.loads(self.path.read_text())
        for name, col_data in data.items():
            col = self.collection(name)
            col._docs = col_data.get("docs", {})
            col._counter = col_data.get("counter", 0)

    def __enter__(self):
        return self

    def __exit__(self, *args):
        if self.path:
            self.save()


def main():
    print(f"📦 MemDB v{__version__} — In-Memory Document Database")
    print("=" * 50)

    db = MemDB()
    users = db.collection("users")
    users.create_index("email", unique=True)
    users.enable_fts(["name", "bio"])

    # Insert
    users.insert({"name": "Alice", "email": "alice@example.com", "age": 30, "bio": "Python developer"})
    users.insert({"name": "Bob", "email": "bob@example.com", "age": 25, "bio": "JavaScript enthusiast"})
    users.insert({"name": "Charlie", "email": "charlie@example.com", "age": 35, "bio": "Senior Python architect"})

    print(f"\nInserted {users.count()} documents")

    # Query
    print(f"\nFind age > 28:")
    for doc in users.find({"age": {"$gt": 28}}):
        print(f"  {doc['name']} ({doc['age']})")

    # FTS
    print(f"\nSearch 'python':")
    for doc in users.search("python"):
        print(f"  {doc['name']}: {doc['bio']}")

    # Index lookup
    print(f"\nIndex lookup email=bob@example.com:")
    result = users.find_one({"email": "bob@example.com"})
    print(f"  {result['name']}" if result else "  Not found")

    print(f"\n✅ MemDB works! Use: from memdb import MemDB")

if __name__ == "__main__":
    main()
