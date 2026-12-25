-- Offline Merge Auditor audit ledger schema (SQLite)
-- Core tables follow the published v1 contract; extra columns are additive
-- and backwards-compatible for reporting, rollback safety and follow-up work.

CREATE TABLE IF NOT EXISTS schema_meta (
  key TEXT PRIMARY KEY,
  value TEXT
);

CREATE TABLE IF NOT EXISTS merge_sessions (
  id TEXT PRIMARY KEY,
  started_at TEXT,
  finished_at TEXT,
  operator TEXT,
  base_fingerprint TEXT,
  merge_mode TEXT,                       -- 'two_way' | 'three_way' | 'deferred_resolution'
  master_backup_path TEXT,
  session_status TEXT DEFAULT 'applied', -- 'applied' | 'rolled_back' | 'failed_constraint' | 'failed' | 'invalidated'
  rollback_reason TEXT,
  -- additive columns (v1.0 plugin) --
  master_path TEXT,
  master_fingerprint_after TEXT,
  master_backup_sha256 TEXT,
  applied_count INTEGER DEFAULT 0,
  auto_count INTEGER DEFAULT 0,
  adjudicated_count INTEGER DEFAULT 0,
  deferred_count INTEGER DEFAULT 0,
  changeset_count INTEGER DEFAULT 0,
  parent_session_id TEXT
);

CREATE TABLE IF NOT EXISTS changesets_consumed (
  session_id TEXT,
  changeset_file TEXT,
  source_id TEXT,
  operation_count INTEGER,
  fingerprint_matched INTEGER,           -- 0/1
  -- additive --
  meta_path TEXT,
  merge_mode TEXT,
  source_label TEXT
);

CREATE TABLE IF NOT EXISTS conflicts (
  session_id TEXT,
  conflict_id TEXT,
  layer_name TEXT,
  fid INTEGER,
  conflict_type TEXT,                    -- attr / geom / delete_edit / concurrent_insert / silent_break
  severity TEXT,                         -- high / medium
  base_value_json TEXT,
  ours_value_json TEXT,
  theirs_value_json TEXT,
  resolution TEXT,                       -- adopt_ours / adopt_theirs / manual / deferred / rule:<id> / superseded
  resolved_by TEXT,
  resolved_at TEXT,
  note TEXT,
  -- additive --
  fields_json TEXT,
  details_json TEXT,
  source_label TEXT,
  action TEXT                            -- effective data action (differs from resolution for rule:<id>)
);

CREATE TABLE IF NOT EXISTS applied_operations (
  session_id TEXT,
  layer_name TEXT,
  fid INTEGER,
  op_type TEXT,
  applied_at TEXT
);

CREATE TABLE IF NOT EXISTS deferred_items (
  session_id TEXT,
  conflict_id TEXT,
  reason TEXT,
  revisit_note TEXT,
  resolved_in_session TEXT,
  picked_up_at TEXT,
  -- additive --
  changeset_archive_path TEXT
);

CREATE TABLE IF NOT EXISTS batch_rules (
  rule_id TEXT PRIMARY KEY,
  session_id TEXT,
  conflict_type TEXT,
  field_name TEXT,
  condition_json TEXT,
  action TEXT,
  matched_count INTEGER,
  applied_at TEXT
);

CREATE TABLE IF NOT EXISTS canvas_adjudications (
  session_id TEXT,
  conflict_id TEXT,
  method TEXT,                           -- 'mini_card' | 'detail_dialog' | 'batch_rule' | 'deferred_pickup'
  adjudicated_at TEXT
);

CREATE INDEX IF NOT EXISTS idx_sessions_started ON merge_sessions(started_at);
CREATE INDEX IF NOT EXISTS idx_conflicts_session ON conflicts(session_id);
CREATE INDEX IF NOT EXISTS idx_deferred_conflict ON deferred_items(session_id, conflict_id);
CREATE INDEX IF NOT EXISTS idx_ops_session ON applied_operations(session_id);

INSERT OR IGNORE INTO schema_meta(key, value) VALUES ('schema_version', '1.0');
INSERT OR IGNORE INTO schema_meta(key, value) VALUES ('plugin', 'Offline Merge Auditor');
