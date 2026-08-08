from pathlib import Path


def _plugin_source() -> str:
    return (Path(__file__).parents[2] / "remeloc" / "assets" / "remeloc.ts").read_text(
        encoding="utf-8"
    )


def test_opencode_graph_hooks_queue_reconcile_and_flush_before_use() -> None:
    source = _plugin_source()

    assert '"file.watcher.updated"' in source
    assert '"file.edited"' in source
    assert '"session.diff"' in source
    assert '"vcs.branch.updated"' in source
    assert 'const startupGraphSync = syncGraph("plugin_start")' in source
    assert 'const args = ["graph-update", "--reason", reason]' in source
    assert '"graph-sync"' in source

    startup = source.index('const startupGraphSync = syncGraph("plugin_start")')
    registry = source.index("  return {", startup)
    assert startup < registry

    symbol = source.index("remeloc_graph_symbol_search")
    symbol_flush = source.index(
        'flushGraphUpdates("before_graph_symbol_search")',
        symbol,
    )
    symbol_command = source.index('"graph-symbol-search"', symbol)
    assert source.index("await startupGraphSync", symbol) < symbol_flush
    assert symbol_flush < symbol_command

    relation = source.index("remeloc_graph_relation_search")
    relation_flush = source.index(
        'flushGraphUpdates("before_graph_relation_search")',
        relation,
    )
    relation_command = source.index('"graph-relation-search"', relation)
    assert source.index("await startupGraphSync", relation) < relation_flush
    assert relation_flush < relation_command

    idle = source.index('if (value.type === "session.idle"')
    idle_flush = source.index('flushGraphUpdates("session_idle")', idle)
    post_run = source.index("silentPostRun(sessionID)", idle)
    assert idle_flush < post_run


def test_graph_reconciliation_is_serialized() -> None:
    source = _plugin_source()
    sync = source.index("async function syncGraph")
    event = source.index("async function createState", sync)
    block = source[sync:event]

    assert "pendingGraphSyncReason = reason" in block
    assert "while (pendingGraphSyncReason)" in block
    assert "if (graphSyncPromise) return graphSyncPromise" in block
    assert "graphSyncPromise = current" in block
    assert "graphSyncPromise === current" in block
