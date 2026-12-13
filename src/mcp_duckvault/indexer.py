import fnmatch
import hashlib
import json
import logging
import os
import re
import uuid
from datetime import date, datetime
from typing import Any, Dict, List, Optional

import yaml
from huggingface_hub import snapshot_download
from sentence_transformers import SentenceTransformer
from tqdm import tqdm
from watchdog.events import FileSystemEventHandler
from watchdog.observers import Observer

from .db_manager import DatabaseManager
from .errors import DuckVaultError
from .graph_extractor import GraphExtractor
from .graph_repository import GraphRepository
from .sync_status import IndexResult, IndexStatus, SyncPlan, SyncSummary, utc_now

logger = logging.getLogger(__name__)
DEFAULT_MAX_MARKDOWN_BYTES = 10 * 1024 * 1024


def _json_default(obj):
    if isinstance(obj, (date, datetime)):
        return obj.isoformat()
    raise TypeError(f"Object of type {type(obj).__name__} is NOT JSON serializable")


class EmbeddingModel:
    """Wrapper for the sentence-transformers model to generate text embeddings.

    This class handles the loading of the embedding model and provides a
    consistent interface for encoding text into vectors with the appropriate
    prefixes required by the E5 model family.

    Attributes:
        model (SentenceTransformer): The underlying sentence-transformers model.
        model_name (str): The name/ID of the model being used.
    """

    def __init__(
        self,
        model_name: str = "intfloat/multilingual-e5-small",
        *,
        allow_download: bool = True,
        backend: str | None = None,
    ):
        """Initializes the EmbeddingModel with a specific pre-trained model.

        Args:
            model_name (str): The name of the model to load from HuggingFace
                or a local path. Defaults to "intfloat/multilingual-e5-small".
        """
        self.repo_id = model_name
        chosen = (backend or os.environ.get("DUCKVAULT_EMBEDDING_BACKEND") or "torch").casefold()
        if chosen not in {"torch", "onnx", "openvino"}:
            raise ValueError(f"Unsupported embedding backend: {chosen!r}")
        self.backend = chosen
        # Non-default backends get a distinct model id so the index
        # signature changes and a reindex is triggered instead of silently
        # mixing vectors produced by a different runtime.
        self.model_name = model_name if chosen == "torch" else f"{model_name}#{chosen}"
        self.allow_download = allow_download
        self._model = None
        # Default dimension for the e5-small model family to allow lazy loading
        self._dimension = 384 if model_name == "intfloat/multilingual-e5-small" else None

    @property
    def model(self) -> SentenceTransformer:
        """Lazily loads and returns the SentenceTransformer model.

        Note: Lazy loading is CRITICAL for MCP servers. Loading the model during
        startup can take >10 seconds due to network checks or heavy weights,
        causing MCP clients (like Claude Code) to timeout and fail to connect.
        """
        if self._model is None:
            logger.info(f"Loading embedding model: {self.model_name}")
            cache_folder = os.environ.get("SENTENCE_TRANSFORMERS_HOME")
            try:
                local_model = (
                    self.repo_id
                    if os.path.isdir(self.repo_id)
                    else snapshot_download(
                        repo_id=self.repo_id,
                        cache_dir=cache_folder,
                        local_files_only=True,
                    )
                )
                # Loading by resolved snapshot path avoids model-card/API checks that
                # some sentence-transformers versions perform for a Hub ID.
                self._model = SentenceTransformer(local_model, local_files_only=True, backend=self.backend)  # type: ignore[arg-type]
                logger.info(f"Loaded {self.model_name} from local cache.")
            except Exception:
                if not self.allow_download:
                    raise
                # Fallback: download if not present
                logger.info(
                    f"Model not found locally. Downloading {self.model_name} from HuggingFace..."
                )
                self._model = SentenceTransformer(self.repo_id, cache_folder=cache_folder, backend=self.backend)  # type: ignore[arg-type]
        return self._model

    @property
    def dimension(self) -> int:
        """Gets the embedding dimension of the model.

        Returns:
            int: The size of the vector produced by the model.
        """
        if self._dimension:
            return self._dimension
        return self.model.get_embedding_dimension()

    def encode(self, texts: List[str], is_query: bool = False) -> List[List[float]]:
        """Encodes a list of strings into a list of vector embeddings.

        Adds 'query: ' prefix for search queries or 'passage: ' prefix for
        documents being indexed, as required by E5-style models.

        Args:
            texts (List[str]): A list of text strings to encode.
            is_query (bool): Whether the text is a search query. If False,
                it's treated as a passage for indexing. Defaults to False.

        Returns:
            List[List[float]]: A list of embeddings, where each embedding
                is a list of floats.
        """
        prefix = "query: " if is_query else "passage: "
        prefixed_texts = [prefix + text for text in texts]
        embeddings = self.model.encode(prefixed_texts)
        return embeddings.tolist()


class MarkdownParser:
    """Utility class for parsing Markdown content.

    Provides static methods for extracting metadata (YAML frontmatter) and
    splitting content into logical chunks based on headers.
    """

    @staticmethod
    def extract_metadata(content: str) -> tuple[Dict[str, Any], str]:
        """Extracts YAML frontmatter and returns it along with the remaining body.

        Args:
            content (str): The full content of a Markdown file.

        Returns:
            tuple[Dict[str, Any], str]: A tuple containing:
                - A dictionary of extracted metadata.
                - The remaining content after the frontmatter.
        """
        frontmatter = {}
        remaining_content = content

        match = re.match(r"^---\s*\n(.*?)\n---\s*\n", content, re.DOTALL)
        if match:
            try:
                frontmatter = yaml.safe_load(match.group(1)) or {}
                remaining_content = content[match.end() :]
            except Exception as exc:
                logger.warning("Failed to parse YAML frontmatter (%s)", type(exc).__name__)

        return frontmatter, remaining_content

    @staticmethod
    def chunk_by_headers(content: str) -> List[str]:
        """Chunks Markdown content based on H1, H2, or H3 headers.

        Each chunk starts with a header and includes all text until the
        next header of the same or higher level is encountered.

        Args:
            content (str): The Markdown body content to chunk.

        Returns:
            List[str]: A list of text chunks.
        """
        # Split by H1-H3: lines starting with #, ##, or ###
        # We keep the header in the chunk
        chunks = []
        lines = content.split("\n")
        current_chunk = []

        header_pattern = re.compile(r"^#{1,3}\s+")

        for line in lines:
            if header_pattern.match(line) and current_chunk:
                # New header found, save current chunk
                chunks.append("\n".join(current_chunk).strip())
                current_chunk = [line]
            else:
                current_chunk.append(line)

        if current_chunk:
            chunks.append("\n".join(current_chunk).strip())

        # Filter out empty chunks
        return [c for c in chunks if c]


class VaultIndexer:
    """Orchestrates the indexing of an Obsidian Vault into DuckDB.

    This class handles file discovery, change detection using MD5 hashes,
    parsing, embedding generation, and database updates for a vault.

    Attributes:
        vault_path (str): Absolute path to the Obsidian Vault.
        db (DatabaseManager): The database manager instance.
        model (EmbeddingModel): The embedding model instance.
        parser (MarkdownParser): The Markdown parser instance.
        exclude_patterns (List[str]): List of glob patterns to exclude from indexing.
    """

    def __init__(
        self,
        vault_path: str,
        db_manager: DatabaseManager,
        model: Optional[EmbeddingModel] = None,
        *,
        max_file_size: int | None = None,
    ):
        """Initializes the VaultIndexer.

        Args:
            vault_path (str): The path to the Obsidian Vault.
            db_manager (DatabaseManager): An initialized DatabaseManager.
            model (Optional[EmbeddingModel]): An EmbeddingModel instance.
                If not provided, a default one will be created.
        """
        self.vault_path = os.path.abspath(vault_path)
        self.db = db_manager
        self.model = model or EmbeddingModel()
        self.parser = MarkdownParser()
        self.graph_extractor = GraphExtractor(self.vault_path)
        self.graph_repository = GraphRepository(db_manager)
        self.exclude_patterns = self._load_exclude_patterns()
        configured_limit = os.environ.get("DUCKVAULT_MAX_MARKDOWN_BYTES")
        self.max_file_size = (
            max_file_size
            if max_file_size is not None
            else int(configured_limit or DEFAULT_MAX_MARKDOWN_BYTES)
        )
        if self.max_file_size < 1:
            raise ValueError("max_file_size must be positive")

    def _load_exclude_patterns(self) -> List[str]:
        """Loads exclusion patterns from .vaultignore or uses defaults.

        Returns:
            List[str]: A list of glob patterns to ignore.
        """
        ignore_file = os.path.join(self.vault_path, ".vaultignore")
        patterns = [".obsidian", ".trash"]  # Default exclusions

        if os.path.exists(ignore_file):
            try:
                with open(ignore_file, "r", encoding="utf-8") as f:
                    for line in f:
                        line = line.strip()
                        if line and not line.startswith("#"):
                            patterns.append(line)
                logger.info(f"Loaded {len(patterns) - 2} patterns from .vaultignore")
            except Exception as exc:
                logger.error("Failed to load .vaultignore (%s)", type(exc).__name__)

        return list(set(patterns))

    def exclusion_reason(self, rel_path: str) -> str | None:
        """Return the matching ignore rule for a relative path, if any."""
        """Checks if a given relative path matches any exclusion patterns.

        Args:
            rel_path (str): The relative path of the file or directory.

        Returns:
            bool: True if the path should be excluded, False otherwise.
        """
        # Normalize slashes for matching
        norm_path = rel_path.replace(os.sep, "/")
        path_parts = norm_path.split("/")

        for pattern in self.exclude_patterns:
            # Handle patterns like "private/" by stripping trailing slash
            clean_pattern = pattern.replace(os.sep, "/").rstrip("/")

            # 1. Match against full relative path
            if fnmatch.fnmatch(norm_path, clean_pattern) or fnmatch.fnmatch(
                norm_path, f"{clean_pattern}/*"
            ):
                return f"pattern:{pattern}"

            # 2. Match against each part of the path (for simple patterns like ".obsidian")
            for part in path_parts:
                if fnmatch.fnmatch(part, clean_pattern):
                    return f"pattern:{pattern}"
        return None

    def _is_excluded(self, rel_path: str) -> bool:
        return self.exclusion_reason(rel_path) is not None

    def _path_safety_reason(self, file_path: str) -> str | None:
        path = os.path.abspath(file_path)
        try:
            common = os.path.commonpath([self.vault_path, path])
        except ValueError:
            return "outside_vault"
        if common != self.vault_path:
            return "outside_vault"
        if os.path.islink(path):
            return "symlink_not_allowed"
        try:
            resolved = os.path.realpath(path)
            if os.path.commonpath([self.vault_path, resolved]) != self.vault_path:
                return "outside_vault"
        except ValueError:
            return "outside_vault"
        return None

    def _discover_files(self) -> tuple[list[tuple[str, str]], dict[str, str]]:
        current_files: list[tuple[str, str]] = []
        excluded: dict[str, str] = {}
        for root, dirs, files in os.walk(self.vault_path, followlinks=False):
            retained_dirs = []
            for directory in dirs:
                full_directory = os.path.join(root, directory)
                relative_directory = os.path.relpath(full_directory, self.vault_path).replace(
                    os.sep, "/"
                )
                reason = self.exclusion_reason(relative_directory)
                if os.path.islink(full_directory):
                    reason = "symlink_not_allowed"
                if reason:
                    excluded[relative_directory] = reason
                else:
                    retained_dirs.append(directory)
            dirs[:] = retained_dirs
            for filename in files:
                if not filename.endswith(".md"):
                    continue
                full_path = os.path.join(root, filename)
                rel_path = os.path.relpath(full_path, self.vault_path).replace(os.sep, "/")
                reason = self.exclusion_reason(rel_path) or self._path_safety_reason(full_path)
                if reason:
                    excluded[rel_path] = reason
                else:
                    current_files.append((full_path, rel_path))
        return current_files, excluded

    def plan_sync(self) -> SyncPlan:
        """Calculate a synchronization plan without modifying the database."""
        plan = SyncPlan()
        current_files, exclusions = self._discover_files()
        plan.excluded = len(exclusions)
        plan.paths["excluded"] = sorted(exclusions)
        plan.reasons.update(exclusions)
        existing: dict[str, tuple[str, str | None]] = {}
        if self.db.conn is not None and self.db._table_exists("documents"):
            existing = {
                row[0]: (row[1], row[2])
                for row in self.db.conn.execute(
                    "SELECT path, md5, index_signature FROM documents"
                ).fetchall()
            }
        signature = self.db._config("index_signature") if self.db.conn is not None else None
        current_paths: set[str] = set()
        for full_path, rel_path in current_files:
            current_paths.add(rel_path)
            plan.scanned += 1
            try:
                size = os.path.getsize(full_path)
                plan.total_bytes += size
                if size > self.max_file_size:
                    plan.failed += 1
                    plan.paths["failed"].append(rel_path)
                    plan.reasons[rel_path] = f"file_too_large:{size}>{self.max_file_size}"
                    continue
                digest = self.get_file_hash(full_path)
            except OSError as exc:
                plan.failed += 1
                plan.paths["failed"].append(rel_path)
                plan.reasons[rel_path] = f"unreadable:{type(exc).__name__}"
                continue
            previous = existing.get(rel_path)
            if previous and previous == (digest, signature):
                plan.skipped += 1
                plan.paths["skipped"].append(rel_path)
            else:
                plan.indexed += 1
                plan.paths["indexed"].append(rel_path)
        deleted = sorted(set(existing) - current_paths)
        plan.deleted = len(deleted)
        plan.paths["deleted"] = deleted
        return plan

    def get_file_hash(self, file_path: str) -> str:
        """Calculates the MD5 hash of a file's content.

        Args:
            file_path (str): The full path to the file.

        Returns:
            str: The MD5 hex digest.
        """
        hasher = hashlib.md5()
        with open(file_path, "rb") as f:
            buf = f.read()
            hasher.update(buf)
        return hasher.hexdigest()

    def index_file(self, file_path: str, show_log: bool = True) -> IndexResult:
        """Indexes a single Markdown file into the database.

        Checks if the file is a Markdown file, if it's excluded, and if
        it has changed since the last indexing. If changed, it parses
        the file, generates embeddings for its chunks, and updates the database.

        Args:
            file_path (str): The full path to the Markdown file.
            show_log (bool): Whether to log the indexing progress. Defaults to True.
        """
        rel_path = os.path.relpath(file_path, self.vault_path).replace(os.sep, "/")
        if not file_path.endswith(".md"):
            return IndexResult(rel_path, IndexStatus.SKIPPED)
        if self._is_excluded(rel_path):
            return IndexResult(rel_path, IndexStatus.SKIPPED)

        safety_reason = self._path_safety_reason(file_path)
        if safety_reason:
            return IndexResult(
                rel_path,
                IndexStatus.FAILED,
                error_code="UNSAFE_PATH",
                error_type=safety_reason,
                occurred_at=utc_now(),
            )

        if show_log:
            logger.info(f"Indexing file: {rel_path}")

        try:
            size = os.path.getsize(file_path)
            if size > self.max_file_size:
                raise DuckVaultError(
                    "FILE_TOO_LARGE",
                    f"Markdown file exceeds {self.max_file_size} bytes.",
                )
            with open(file_path, "r", encoding="utf-8") as f:
                content = f.read()

            file_hash = hashlib.md5(content.encode("utf-8")).hexdigest()

            # Check if file has changed
            existing = self.db.conn.execute(
                "SELECT md5, index_signature FROM documents WHERE path = ?", (rel_path,)
            ).fetchone()

            graph_exists = (
                self.db.conn.execute(
                    "SELECT 1 FROM nodes WHERE node_id = ?",
                    (f"doc:{rel_path}",),
                ).fetchone()
                if existing
                else None
            )
            current_signature = self.db._config("index_signature")
            if (
                existing
                and existing[0] == file_hash
                and existing[1] == current_signature
                and graph_exists
            ):
                if show_log:
                    logger.debug(f"File unchanged: {rel_path}")
                result = IndexResult(rel_path, IndexStatus.SKIPPED)
                self.db.record_index_result(result)
                return result

            # File changed or new, proceed to index
            metadata, body = self.parser.extract_metadata(content)
            chunks = self.parser.chunk_by_headers(body)
            embeddings = self.model.encode(chunks) if chunks else []
            graph_data = self.graph_extractor.extract(rel_path, metadata, body)

            # Use a transaction for the update
            self.db.conn.execute("BEGIN TRANSACTION")
            try:
                # 1. Update/Insert document (Manually handle cleanup)
                self.db.conn.execute("DELETE FROM chunks WHERE document_path = ?", (rel_path,))
                self.db.conn.execute("DELETE FROM documents WHERE path = ?", (rel_path,))
                self.graph_repository.delete_document_graph(rel_path)
                self.db.conn.execute(
                    "INSERT INTO documents "
                    "(path, md5, metadata, source_modified_at, index_signature) "
                    "VALUES (?, ?, ?, ?, ?)",
                    (
                        rel_path,
                        file_hash,
                        json.dumps(metadata, default=_json_default),
                        datetime.fromtimestamp(os.path.getmtime(file_path)),
                        current_signature,
                    ),
                )

                # 2. Generate embeddings for chunks and insert
                for i, (chunk_text, vec) in enumerate(zip(chunks, embeddings)):
                    chunk_id = hashlib.sha1(f"{rel_path}\0{i}".encode()).hexdigest()
                    self.db.conn.execute(
                        "INSERT INTO chunks (chunk_id, document_path, content, embedding, metadata) VALUES (?, ?, ?, ?, ?)",
                        (
                            chunk_id,
                            rel_path,
                            chunk_text,
                            vec,
                            json.dumps({"index": i}, default=_json_default),
                        ),
                    )

                self.graph_repository.upsert_document_graph(rel_path, graph_data)
                self.db.conn.execute("COMMIT")
                try:
                    self.graph_repository.collect_garbage()
                except Exception as exc:
                    logger.warning("Graph garbage collection failed (%s)", type(exc).__name__)
                if show_log:
                    logger.info(f"Successfully indexed {rel_path} ({len(chunks)} chunks)")
                result = IndexResult(rel_path, IndexStatus.INDEXED)
                self.db.record_index_result(result)
                return result
            except Exception:
                self.db.conn.execute("ROLLBACK")
                raise

        except Exception as exc:
            result = IndexResult(
                rel_path,
                IndexStatus.FAILED,
                error_code=exc.code if isinstance(exc, DuckVaultError) else "INDEX_FILE_FAILED",
                error_type=type(exc).__name__,
                occurred_at=utc_now(),
            )
            logger.error("Failed to index file %s (%s)", rel_path, type(exc).__name__)
            try:
                self.db.record_index_result(result)
            except Exception as record_exc:
                logger.error("Failed to persist indexing failure (%s)", type(record_exc).__name__)
            return result

    def delete_file(self, file_path: str) -> IndexResult:
        """Removes a file and its chunks from the index.

        Args:
            file_path (str): The full path to the file to be removed.
        """
        rel_path = os.path.relpath(file_path, self.vault_path).replace(os.sep, "/")
        if self._is_excluded(rel_path):
            return

        logger.info(f"Deleting file from index: {rel_path}")
        self.db.conn.execute("BEGIN TRANSACTION")
        try:
            self.db.conn.execute("DELETE FROM chunks WHERE document_path = ?", (rel_path,))
            self.db.conn.execute("DELETE FROM documents WHERE path = ?", (rel_path,))
            self.graph_repository.delete_document_graph(rel_path)
            self.db.conn.execute("COMMIT")
        except Exception as exc:
            self.db.conn.execute("ROLLBACK")
            self.db.record_index_result(
                IndexResult(
                    rel_path,
                    IndexStatus.FAILED,
                    error_code="DELETE_INDEX_FAILED",
                    error_type=type(exc).__name__,
                    occurred_at=utc_now(),
                )
            )
            raise
        self.graph_repository.collect_garbage()
        result = IndexResult(rel_path, IndexStatus.SKIPPED)
        self.db.record_index_result(result)
        return result

    def full_sync(self) -> SyncSummary:
        """Performs a full synchronization of the vault.

        Scans all Markdown files in the vault, indexes new or modified ones,
        and removes entries for files that no longer exist on disk.
        """
        logger.info("Starting full sync...")
        summary = SyncSummary()

        # Get all files in DB to find deletions
        db_files = set(
            row[0] for row in self.db.conn.execute("SELECT path FROM documents").fetchall()
        )
        current_files, exclusions = self._discover_files()
        summary.excluded = len(exclusions)

        summary.scanned = len(current_files)

        # Second pass: index files with progress bar
        if current_files:
            logger.info(f"Found {len(current_files)} markdown files. Syncing...")
            for full_path, rel_path in tqdm(current_files, desc="Syncing Vault", unit="file"):
                result = self.index_file(full_path, show_log=False)
                if result.status == IndexStatus.INDEXED:
                    summary.indexed += 1
                elif result.status == IndexStatus.SKIPPED:
                    summary.skipped += 1
                else:
                    summary.failed += 1
                    summary.failures.append(result)

        # Remove files that no longer exist
        current_rel_paths = set(p for _, p in current_files)
        deleted_files = db_files - current_rel_paths
        for rel_path in deleted_files:
            logger.info(f"Removing deleted file: {rel_path}")
            try:
                self.delete_file(os.path.join(self.vault_path, *rel_path.split("/")))
                summary.deleted += 1
            except Exception as exc:
                result = IndexResult(
                    rel_path,
                    IndexStatus.FAILED,
                    error_code="DELETE_INDEX_FAILED",
                    error_type=type(exc).__name__,
                    occurred_at=utc_now(),
                )
                self.db.record_index_result(result)
                summary.failed += 1
                summary.failures.append(result)

        # Failures for files that disappeared before they were ever indexed are
        # no longer current and must not keep the Vault degraded forever.
        failed_paths = {
            row[0] for row in self.db.conn.execute("SELECT path FROM sync_failures").fetchall()
        }
        for stale_failure in failed_paths - current_rel_paths:
            self.db.conn.execute("DELETE FROM sync_failures WHERE path = ?", [stale_failure])

        summary.finish()
        self.db.record_sync(uuid.uuid4().hex, summary)
        logger.info("Full sync complete (%s)", summary.status)
        return summary


class VaultWatchdogHandler(FileSystemEventHandler):
    """Event handler for monitoring filesystem changes in the vault.

    Dispatches modified, created, deleted, and moved events to the
    VaultIndexer for real-time incremental updates.

    Attributes:
        indexer (VaultIndexer): The indexer instance to handle changes.
    """

    def __init__(self, indexer: VaultIndexer):
        """Initializes the VaultWatchdogHandler.

        Args:
            indexer (VaultIndexer): The indexer to use for incremental updates.
        """
        self.indexer = indexer

    def on_modified(self, event):
        """Called when a file or directory is modified."""
        if not event.is_directory and event.src_path.endswith(".md"):
            self.indexer.index_file(event.src_path)

    def on_created(self, event):
        """Called when a file or directory is created."""
        if not event.is_directory and event.src_path.endswith(".md"):
            self.indexer.index_file(event.src_path)

    def on_deleted(self, event):
        """Called when a file or directory is deleted."""
        if not event.is_directory and event.src_path.endswith(".md"):
            self.indexer.delete_file(event.src_path)

    def on_moved(self, event):
        """Called when a file or directory is moved or renamed."""
        if not event.is_directory:
            if event.src_path.endswith(".md"):
                self.indexer.delete_file(event.src_path)
            if event.dest_path.endswith(".md"):
                self.indexer.index_file(event.dest_path)


def start_watcher(vault_path: str, indexer: VaultIndexer):
    """Starts the watchdog observer to monitor the vault for changes.

    Args:
        vault_path (str): The path to the vault to monitor.
        indexer (VaultIndexer): The indexer to handle filesystem events.

    Returns:
        Observer: The started watchdog observer instance.
    """
    event_handler = VaultWatchdogHandler(indexer)
    observer = Observer()
    observer.schedule(event_handler, vault_path, recursive=True)
    observer.start()
    logger.info(f"Started monitoring vault at: {vault_path}")
    return observer
