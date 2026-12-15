"""One immutable, process-local corpus snapshot for a serialized inject worker.

The worker holds a read-only SQLite connection. PRAGMA data_version is only
comparable on that SAME connection and detects other writers, including WAL
commits. File identity also guards against replacement of the database. Check
valid(snapshot) again before delivering a result. Never reuse a failed build.

Only unrestricted corpus requests may use this snapshot. A domain changes the
population and therefore its document frequencies. The caller still performs
per-query scoring, evidence aging, deduplication and selection. No queries or
results are cached. No extra database, embedding index or text file is written.
"""
from collections import Counter
from dataclasses import dataclass
import math
from pathlib import Path
import sqlite3
import struct
from types import MappingProxyType

from gaius.embed import _EMBED_DIM
from gaius.extract import has_credential
from gaius.scoring import SEMANTIC_COSINE_FLOOR, compute_entry_tfidf_score
from gaius.search import open_search_db

_VECTOR = struct.Struct(f"{_EMBED_DIM}f")
_DOT = getattr(math, "sumprod", None)
_BATCH = 1024


def _vectors(conn, keys):
    """Keep only complete vectors for admitted rows. Bound temporary copies."""
    if not keys or not conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='fact_embeddings'"
    ).fetchone():
        return
    batch, blobs = [], []
    for ident, blob in conn.execute("SELECT fact_id, embedding FROM fact_embeddings"):
        if ident not in keys or not isinstance(blob, bytes) or len(blob) != _VECTOR.size:
            continue
        batch.append(keys[ident])
        blobs.append(blob)
        if len(batch) == _BATCH:
            yield tuple(batch), b"".join(blobs)
            batch, blobs = [], []
    if batch:
        yield tuple(batch), b"".join(blobs)


def _approximate(raw, query):
    """Use NumPy only as an optional prefilter for known below-floor chunks."""
    try:
        import numpy as np
    except (ImportError, OSError):
        return None
    matrix = np.frombuffer(raw, dtype=np.float32).reshape(-1, _EMBED_DIM)
    # The daemon and stored vectors are normalized. Unbounded or invalid
    # components require exact scalar handling, including corrupt chunks.
    if not (-1 <= matrix.min() and matrix.max() <= 1):
        return None
    return np.einsum("ij,j->i", matrix, query, dtype=np.float64)


@dataclass(frozen=True, slots=True, eq=False, repr=False)
class CorpusSnapshot:
    entries: tuple
    doc_freq: MappingProxyType
    avg_len: float
    screened: int
    tfidf: MappingProxyType
    _batches: tuple

    def similarities(self, query):
        """Return one maximum per fact. A measured zero differs from a miss.

        Never approximate a ranking score. For 384 bounded components the
        double-precision summation error is below 384² * 2**-52. Recompute
        around the abstention and zero boundaries with inject's exact scalar
        math. Values safely below the floor are used only to abstain.
        """
        if query is None or len(query) != _EMBED_DIM:
            return {}
        scores = {}
        bounded = all(-1 <= v <= 1 for v in query)
        margin = 1e-9
        for keys, raw in self._batches:
            rough = _approximate(raw, query) if bounded else None
            for i, key in enumerate(keys):
                sim = float(rough[i]) if rough is not None else 0.0
                if abs(sim) < margin or sim >= SEMANTIC_COSINE_FLOOR - margin:
                    vec = _VECTOR.unpack_from(raw, i * _VECTOR.size)
                    sim = _DOT(query, vec) if _DOT else sum(a * b for a, b in zip(query, vec))
                if math.isfinite(sim) and (key not in scores or sim > scores[key]):
                    scores[key] = sim
        return scores


def _build(conn):
    from gaius.landscape import HAS_SQLITE_VEC, _corpus_entries

    # Use the same eligibility and full-text credential gate as direct inject.
    # It already reads the exhaustive pool. The optional per-query graph marker
    # has no effect on the ranking, so never mutate shared rows to set it.
    stats = {}
    rows = _corpus_entries(conn, None, None, stats=stats)
    freq, words, keys = Counter(), 0, {}
    for i, row in enumerate(rows):
        fact = row["fact"]
        # Direct inject filters display fields after scoring. Removing a row
        # here would change IDF for every other fact. Refuse to retain the
        # snapshot instead and let the caller run direct inject.
        metadata = "\n".join(v for k, v in zip(fact.keys(), fact)
                             if k != "fact_text" and isinstance(v, str))
        if has_credential(metadata) or any(isinstance(v, bytes) for v in fact):
            raise sqlite3.OperationalError("uncacheable corpus metadata")
        # Facts have a single key_concepts section. Match the scoring
        # tokenizer exactly, including punctuation and unique words per doc.
        tokens = row["sections"]["key_concepts"].lower().split()
        freq.update(set(tokens))
        words += len(tokens)
        keys[row["fact_id"]] = row["uuid"]
        row["sections"] = MappingProxyType(row["sections"])
        # sqlite3.Row and the remaining scalar values are already immutable.
        rows[i] = MappingProxyType(row)
    # Reuse the production scorer. This term alone is independent of both
    # the request and the current evidence clock.
    tfidf = {row["fact_id"]: compute_entry_tfidf_score(row, freq, len(rows)) for row in rows}
    return CorpusSnapshot(entries=tuple(rows), doc_freq=MappingProxyType(freq),
                          avg_len=words / len(rows) if rows else 1.0,
                          screened=stats.get("screened", 0), tfidf=MappingProxyType(tfidf),
                          _batches=tuple(_vectors(conn, keys)) if HAS_SQLITE_VEC else ())


def _identity(path):
    try:
        stat = path.stat()
    except OSError:
        raise sqlite3.OperationalError("corpus database unavailable") from None
    return stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns


class CorpusCache:
    """Single-worker cache. Construct, read, validate and close on one thread."""

    def __init__(self, db_path=None):
        from gaius import _core

        self._path = Path(_core.DB_PATH if db_path is None else db_path)
        self._conn = self._snapshot = self._stamp = None
        self.hits = self.misses = 0

    def close(self):
        conn = self._conn
        self._conn = self._snapshot = self._stamp = None
        if conn is not None:
            conn.close()

    def _version(self):
        return self._conn.execute("PRAGMA data_version").fetchone()[0]

    def valid(self, snap):
        if snap is None or snap is not self._snapshot:
            return False
        try:
            if (_identity(self._path), self._version()) == self._stamp:
                return True
        except sqlite3.Error:
            pass
        self.close()
        return False

    def get(self):
        if self.valid(self._snapshot):
            self.hits += 1
            return self._snapshot
        self.misses += 1
        identity = _identity(self._path)
        self._conn = open_search_db(self._path)
        try:
            self._stamp = identity, self._version()
            # Read facts and all their vectors within one transaction. Release
            # the read lock promptly so the worker cannot pin a WAL checkpoint.
            with self._conn:
                self._conn.execute("BEGIN")
                snap = _build(self._conn)
            self._snapshot = snap
            if not self.valid(snap):
                raise sqlite3.OperationalError("corpus changed while building snapshot")
            return snap
        except Exception:
            self.close()
            raise

    def warm(self):
        return self.get()
