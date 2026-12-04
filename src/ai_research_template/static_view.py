"""Offline, read-only, strict-CSP static HTML view generator.

Guarantees:
- Calls ``check_corpus_admission`` BEFORE rendering any candidate.
- Excludes Sandbox records, raw logs/outputs, fixtures, and unapproved items.
- Explicitly separates Confirmation (and legacy ``unknown``) views from approved
  Exploration views.
- Zero external network dependencies, zero JavaScript, zero forms/execution endpoints,
  strict Content-Security-Policy, and full HTML escaping.
"""

from __future__ import annotations

import html
from pathlib import Path
from typing import Any

from ai_research_template.integrations import (
    IntegrationContractError,
    check_corpus_admission,
)

STATIC_VIEW_CSP = (
    "default-src 'none'; style-src 'unsafe-inline'; img-src 'none'; "
    "script-src 'none'; connect-src 'none'; form-action 'none'; base-uri 'none'"
)

_STYLE_CSS = """
  body { font-family: system-ui, sans-serif; margin: 2rem; color: #1b2430;
         background: #f8fafc; }
  h1, h2 { color: #0f172a; }
  .notice { background: #eef2ff; border-left: 4px solid #4338ca;
            padding: 0.75rem 1rem; margin-bottom: 1.5rem; }
  .section { background: #ffffff; border: 1px solid #cbd5e1;
             border-radius: 6px; padding: 1rem 1.25rem; margin-bottom: 1.5rem; }
  table { width: 100%; border-collapse: collapse; font-size: 0.92rem; }
  th, td { border-bottom: 1px solid #e2e8f0; padding: 0.5rem; text-align: left; }
  th { background: #f1f5f9; }
  .badge { display: inline-block; padding: 0.15rem 0.45rem;
           border-radius: 4px; background: #e2e8f0; font-family: monospace; }
  .empty { color: #64748b; text-align: center; }
"""


def _escape(value: Any) -> str:
    return html.escape("" if value is None else str(value), quote=True)


def _render_rows(items: list[dict[str, Any]]) -> str:
    if not items:
        return (
            "<tr><td colspan='6' class='empty'>"
            "該当する承認済み記録はありません。"
            "</td></tr>"
        )
    rows: list[str] = []
    for item in items:
        path_esc = _escape(item.get("path"))
        title_esc = _escape(item.get("title") or item.get("summary") or "")
        mode_esc = _escape(item.get("run_mode", "unknown"))
        ev_esc = _escape(item.get("evidence_class", "unspecified"))
        sha_esc = _escape(item.get("commit_sha") or item.get("source_sha") or "")[:12]
        blob_raw = item.get("blob_sha256") or item.get("expected_blob_sha256") or ""
        blob_esc = _escape(blob_raw)[:12]
        rows.append(
            "<tr>"
            f"<td><code>{path_esc}</code></td>"
            f"<td>{title_esc}</td>"
            f"<td><span class='badge'>{mode_esc}</span></td>"
            f"<td>{ev_esc}</td>"
            f"<td><code>{sha_esc}</code></td>"
            f"<td><code>{blob_esc}</code></td>"
            "</tr>"
        )
    return "\n".join(rows)


def _admit_items(
    items: list[dict[str, Any]], *, target_corpus: str
) -> list[dict[str, Any]]:
    admitted: list[dict[str, Any]] = []
    for item in items:
        decision = check_corpus_admission(
            {
                **item,
                "record_category": item.get("record_category", "research"),
            },
            target_corpus=target_corpus,
            allow_legacy_unknown=(target_corpus == "confirmation"),
            require_blob_hash=True,
            require_commit_sha=True,
        )
        if not decision.admitted:
            joined = "; ".join(decision.errors)
            raise IntegrationContractError(
                f"Static view {target_corpus} admission failed: {joined}"
            )
        admitted.append({**item, "run_mode": decision.resolved_run_mode})
    return admitted


def render_offline_static_view(
    *,
    title: str,
    confirmation_records: list[dict[str, Any]],
    exploration_records: list[dict[str, Any]] | None = None,
    output_path: Path | None = None,
) -> str:
    """Render a safe, offline, read-only HTML summary after admission validation."""
    admitted_confirmation = _admit_items(
        confirmation_records, target_corpus="confirmation"
    )
    admitted_exploration = _admit_items(
        exploration_records or [], target_corpus="exploration"
    )
    table_head = (
        "<thead><tr>"
        "<th>パス</th><th>タイトル</th><th>run_mode</th>"
        "<th>evidence_class</th><th>commit_sha</th><th>blob_sha256</th>"
        "</tr></thead>"
    )

    page = (
        "<!DOCTYPE html>\n"
        '<html lang="ja">\n'
        "<head>\n"
        '<meta charset="utf-8">\n'
        '<meta name="viewport" content="width=device-width, initial-scale=1">\n'
        f'<meta http-equiv="Content-Security-Policy" content="{STATIC_VIEW_CSP}">\n'
        f"<title>{_escape(title)}</title>\n"
        f"<style>{_STYLE_CSS}</style>\n"
        "</head>\n"
        "<body>\n"
        f"<h1>{_escape(title)}</h1>\n"
        '<div class="notice">\n'
        "  <strong>オフライン読み取り専用派生成果物</strong>"
        "（正本は Git 管理下の Markdown / JSON / CSV）。\n"
        "  Sandbox・生ログ・生出力・フィクスチャ・未承認記録は"
        "共通受入判定により除外されています。\n"
        "</div>\n"
        '<section class="section" data-tier="confirmation">\n'
        "  <h2>Confirmation（および旧記録 unknown）</h2>\n"
        f"  <table>{table_head}"
        f"<tbody>{_render_rows(admitted_confirmation)}</tbody></table>\n"
        "</section>\n"
        '<section class="section" data-tier="exploration">\n'
        "  <h2>承認済み Exploration（分離ビュー）</h2>\n"
        f"  <table>{table_head}"
        f"<tbody>{_render_rows(admitted_exploration)}</tbody></table>\n"
        "</section>\n"
        "</body>\n"
        "</html>\n"
    )
    if output_path is not None:
        output_path.parent.mkdir(parents=True, exist_ok=True)
        output_path.write_text(page, encoding="utf-8")
    return page
