# DuckVault-MCP（日本語版）

[![PyPI version](https://img.shields.io/pypi/v/mcp-duckvault)](https://pypi.org/project/mcp-duckvault/)
[![Python](https://img.shields.io/pypi/pyversions/mcp-duckvault)](https://pypi.org/project/mcp-duckvault/)
[![License: MIT](https://img.shields.io/github/license/caron14/mcp-duckvault)](LICENSE)

DuckVault-MCP は、Obsidian Vault や Markdown ナレッジベース向けのローカル
ベクトル＋グラフ RAG MCP サーバーです。各 Vault ごとに分離された DuckDB
インデックスを持ち、すべての MCP セッションは単一のローカル daemon を共有します。
初回セットアップ時のダウンロードを除き、完全にオフラインで動作します。

英語版 README: [README.md](README.md) / 詳細ドキュメント: [docs/getting-started.md](docs/getting-started.md)

## クイックスタート（5分）

要件: Python 3.11–3.14（`uv` が自動で用意できます）/ macOS・Linux・Windows /
Markdown を含む既存ディレクトリ / 初回 `setup` 時のみネットワーク接続。

```bash
# 前提: uv をインストール（未導入の場合）
#   macOS/Linux: curl -LsSf https://astral.sh/uv/install.sh | sh
#   Windows:     irm https://astral.sh/uv/install.ps1 | iex
uv tool install mcp-duckvault
duckvault setup /あなたの/Vault/への/絶対パス
```

`setup` は、次を一括で行います。

1. インデックス対象を事前にプレビュー表示
2. DuckDB VSS 拡張と埋め込みモデル（`intfloat/multilingual-e5-small`）のダウンロード、Vault 専用 DB 作成、初回同期、オフライン検索スモークテスト
3. 検出された MCP クライアント（Claude Desktop / Claude Code / Cursor / VS Code / Windsurf / Gemini CLI）設定への安全な自動登録（既存エントリを保持し、バックアップを作成。Codex は TOML スニペットを表示）
4. エージェントに投げる最初の一文の提示

生成されるエントリは絶対パス実行ファイルを使います（例）:

```json
{
  "mcpServers": {
    "duckvault-my-vault": {
      "command": "/absolute/path/to/duckvault",
      "args": ["serve", "/absolute/path/to/vault"]
    }
  }
}
```

セットアップ後、AIアシスタントにこう聞くだけです：

> 「私のノートから『…』について探して」

通常の起動と検索はキャッシュ資産のみを使い、拡張のインストールやモデルダウンロードは行いません。

## CLI

```text
duckvault setup [VAULT_PATH] [--client ...] [--db-path FILE] [--print-only|--dry-run] [--non-interactive] [--json]
duckvault init VAULT_PATH [--non-interactive] [--json]
duckvault serve VAULT_PATH
duckvault sync VAULT_PATH [--dry-run] [--json]
duckvault status VAULT_PATH [--json]
duckvault doctor VAULT_PATH [--json] [--fix|--fix-dry-run]
duckvault list [--json]
duckvault remove VAULT_PATH [--delete-db --yes] [--json]
duckvault logs VAULT_PATH [--tail N] [-f]
duckvault config VAULT_PATH --client X [--db-path FILE]
duckvault update [--check|--execute] [--json]
duckvault daemon start|stop|restart|status VAULT_PATH
duckvault migrate-legacy VAULT_PATH [--legacy-db PATH]
duckvault reindex VAULT_PATH [--json]
duckvault explain-ignore VAULT_PATH PATH [--json]
duckvault visualize VAULT_PATH [--output FILE] [--keep-stopped]
duckvault --version
```

`setup` の再実行時にデーモンが起動済みなら、そのデーモンを使って同期します。
`--db-path` を指定すると、生成する MCP 設定にも絶対パスが入ります。
`remove --delete-db` は既定の DB と WAL だけを削除し、バックアップとカスタム DB は残します。

通常は DB パスを指定する必要はありません。Vault パスから
`~/.duckvault/vaults/<vault-id>/` 配下に自動で導出されます。
詳細は英語版 [README.md](README.md) と [docs/](docs/getting-started.md) を参照してください。

## MCP ツール

| ツール | 説明 |
| --- | --- |
| `search_notes(query, tag=None, limit=5)` | ベクトル類似検索 |
| `list_recent_notes(days=7, limit=20)` | 最近更新されたノート |
| `find_related_notes(path, depth=1, limit=10)` | グラフ経由の関連ノート |
| `list_graph_neighbors(path, depth=1, limit=20)` | グラフ近傍ノード |
| `hybrid_search_notes(query, tag=None, limit=5, graph_depth=1)` | ベクトル＋グラフ検索 |
| `search_okf_concepts(okf_type=None, tag=None, limit=20)` | OKF コンセプト検索 |
| `explain_okf_concept(concept_id)` | OKF メタデータと関係 |
| `get_index_status(include_failures=False, failure_limit=100)` | 準備状態・完全性・失敗一覧 |

検索結果には `obsidian://open` リンクが含まれます。`path` 引数は Vault 相対パスが推奨ですが、
Vault 内の絶対パス、一意なファイル名、`doc:` 接頭辞も受け付けます。

## プライバシーとバックアップ

- Vault 内容・チャンク・埋め込み・グラフは平文の DuckDB ファイルに保存されます。DBファイルを読める人は内容を確認できます。
- Vault と `~/.duckvault/vaults/<vault-id>/` は一緒にバックアップしてください。
- 詳細は [docs/privacy-and-backup.md](docs/privacy-and-backup.md) を参照してください。

## 開発

```bash
uv sync --extra dev
uv run pytest
uv run black --check src tests .github/scripts
uv run isort --check-only src tests .github/scripts
```

## ライセンス

MIT。オフライン・ビューアには Cytoscape.js（同梱ライセンス）をバンドルしています。
