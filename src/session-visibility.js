import fs from 'node:fs/promises';
import path from 'node:path';
import { DatabaseSync } from 'node:sqlite';
import { codexHome } from './account.js';
import { nowMs } from './utils.js';

const DEFAULT_PROVIDER_ID = 'openai';
const CONFIG_FILE = 'config.toml';
const STATE_DB_FILE = 'state_5.sqlite';
const SQLITE_DIR_NAME = 'sqlite';
const PREFERRED_SQLITE_DB_FILE = 'codex-dev.db';
const SESSION_INDEX_FILE = 'session_index.jsonl';
const SESSION_DIRS = ['sessions', 'archived_sessions'];
const BACKUP_ROOT_DIR = path.join('backups', 'session-visibility-repair');
const BACKUP_KEEP_COUNT = 10;

async function exists(file) {
  try {
    await fs.access(file);
    return true;
  } catch {
    return false;
  }
}

function sqliteSidecarPaths(dbPath) {
  return [`${dbPath}-wal`, `${dbPath}-shm`];
}

function sqliteRelativePath(dataDir, dbPath) {
  return path.relative(dataDir, dbPath);
}

function isSqliteCandidateName(name) {
  return ['.db', '.sqlite', '.sqlite3'].includes(path.extname(String(name || '')).toLowerCase());
}

function tableColumnNames(db, tableName) {
  try {
    return new Set(db.prepare(`PRAGMA table_info(${tableName})`).all().map((row) => String(row?.name || '')));
  } catch {
    return new Set();
  }
}

function isCodexSessionDb(dbPath) {
  let db = null;
  try {
    db = new DatabaseSync(dbPath, { readOnly: true });
    const hasThreads = Boolean(db.prepare("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'threads' LIMIT 1").get());
    if (!hasThreads) return false;
    return tableColumnNames(db, 'threads').has('model_provider');
  } catch {
    return false;
  } finally {
    try { db?.close(); } catch {}
  }
}

async function codexSessionDbPaths(dataDir) {
  const candidates = [];
  const sqliteDir = path.join(dataDir, SQLITE_DIR_NAME);
  const entries = await fs.readdir(sqliteDir, { withFileTypes: true }).catch(() => []);
  for (const entry of entries) {
    if (!entry.isFile() || !isSqliteCandidateName(entry.name)) continue;
    const dbPath = path.join(sqliteDir, entry.name);
    if (isCodexSessionDb(dbPath)) candidates.push(dbPath);
  }
  candidates.sort((a, b) => {
    const aPreferred = path.basename(a).toLowerCase() === PREFERRED_SQLITE_DB_FILE;
    const bPreferred = path.basename(b).toLowerCase() === PREFERRED_SQLITE_DB_FILE;
    if (aPreferred !== bPreferred) return aPreferred ? -1 : 1;
    return a.localeCompare(b);
  });

  const legacy = path.join(dataDir, STATE_DB_FILE);
  if (await exists(legacy) && isCodexSessionDb(legacy)) candidates.push(legacy);
  return [...new Set(candidates)];
}

function timestampForPath() {
  const d = new Date();
  const pad = (n) => String(n).padStart(2, '0');
  return [
    d.getFullYear(),
    pad(d.getMonth() + 1),
    pad(d.getDate()),
    '-',
    pad(d.getHours()),
    pad(d.getMinutes()),
    pad(d.getSeconds()),
  ].join('');
}

function readTopLevelTomlString(toml, key) {
  const text = String(toml || '');
  const match = /^\s*\[[^\]]+\]/m.exec(text);
  const head = match ? text.slice(0, match.index) : text;
  const re = new RegExp(`^\\s*${key}\\s*=\\s*["']([^"']+)["']\\s*$`, 'm');
  return head.match(re)?.[1] || null;
}

async function readTargetProvider(dataDir) {
  const configPath = path.join(dataDir, CONFIG_FILE);
  if (!(await exists(configPath))) return DEFAULT_PROVIDER_ID;
  const content = await fs.readFile(configPath, 'utf8').catch(() => '');
  return readTopLevelTomlString(content, 'model_provider') || DEFAULT_PROVIDER_ID;
}

async function listRolloutFiles(rootDir) {
  const result = [];
  if (!(await exists(rootDir))) return result;
  const entries = await fs.readdir(rootDir, { withFileTypes: true });
  for (const entry of entries) {
    const full = path.join(rootDir, entry.name);
    if (entry.isDirectory()) {
      result.push(...await listRolloutFiles(full));
    } else if (entry.isFile() && entry.name.startsWith('rollout-') && entry.name.endsWith('.jsonl')) {
      result.push(full);
    }
  }
  return result.sort();
}

function firstLineBoundary(buffer) {
  for (let i = 0; i < buffer.length; i += 1) {
    if (buffer[i] === 10) {
      const crlf = i > 0 && buffer[i - 1] === 13;
      return {
        lineEnd: crlf ? i - 1 : i,
        nextOffset: i + 1,
        separator: crlf ? '\r\n' : '\n',
      };
    }
  }
  return { lineEnd: buffer.length, nextOffset: buffer.length, separator: '' };
}

async function collectRolloutProviderChanges(dataDir, targetProvider) {
  const changes = [];
  for (const dirName of SESSION_DIRS) {
    const root = path.join(dataDir, dirName);
    const files = await listRolloutFiles(root);
    for (const file of files) {
      const buffer = await fs.readFile(file);
      if (!buffer.length) continue;
      const boundary = firstLineBoundary(buffer);
      const firstLine = buffer.subarray(0, boundary.lineEnd).toString('utf8');
      if (!firstLine.trim()) continue;

      let parsed;
      try {
        parsed = JSON.parse(firstLine);
      } catch {
        continue;
      }
      if (parsed?.type !== 'session_meta' || !parsed?.payload || typeof parsed.payload !== 'object') {
        continue;
      }
      if ((parsed.payload.model_provider || '') === targetProvider) continue;

      const originalFirstLine = JSON.stringify(parsed);
      parsed.payload.model_provider = targetProvider;
      changes.push({
        absolutePath: file,
        relativePath: path.relative(dataDir, file),
        originalFirstLine,
        updatedFirstLine: JSON.stringify(parsed),
        nextOffset: boundary.nextOffset,
        separator: boundary.separator,
      });
    }
  }
  return changes;
}

async function copyIfExists(source, target) {
  if (!(await exists(source))) return false;
  await fs.mkdir(path.dirname(target), { recursive: true });
  await fs.copyFile(source, target);
  return true;
}

async function createBackupDir(dataDir) {
  const backupRoot = path.join(dataDir, BACKUP_ROOT_DIR);
  await fs.mkdir(backupRoot, { recursive: true });
  const baseName = `backup-${timestampForPath()}`;
  let backupDir = path.join(backupRoot, baseName);
  let suffix = 1;
  while (await exists(backupDir)) {
    backupDir = path.join(backupRoot, `${baseName}-${suffix}`);
    suffix += 1;
  }
  await fs.mkdir(backupDir, { recursive: true });
  return { backupRoot, backupDir };
}

async function pruneBackupDirs(backupRoot, keepCount = BACKUP_KEEP_COUNT) {
  if (!(await exists(backupRoot))) return [];
  const entries = await fs.readdir(backupRoot, { withFileTypes: true }).catch(() => []);
  const backups = [];
  for (const entry of entries) {
    if (!entry.isDirectory() || !entry.name.startsWith('backup-')) continue;
    const full = path.join(backupRoot, entry.name);
    const stat = await fs.stat(full).catch(() => null);
    backups.push({
      name: entry.name,
      full,
      mtimeMs: Number(stat?.mtimeMs || 0),
    });
  }
  backups.sort((a, b) => (
    b.name.localeCompare(a.name) || b.mtimeMs - a.mtimeMs
  ));
  const stale = backups.slice(Math.max(0, keepCount));
  const pruned = [];
  for (const item of stale) {
    await fs.rm(item.full, { recursive: true, force: true });
    pruned.push(item.full);
  }
  return pruned;
}

async function backupFiles(dataDir, rolloutChanges, includeSqlite, includeSessionIndex, targetProvider) {
  const { backupRoot, backupDir } = await createBackupDir(dataDir);
  const files = [];

  for (const change of rolloutChanges) {
    files.push(change.relativePath);
  }

  const sqliteBackups = [];
  if (includeSqlite) {
    for (const dbPath of await codexSessionDbPaths(dataDir)) {
      const relative = sqliteRelativePath(dataDir, dbPath);
      if (await copyIfExists(dbPath, path.join(backupDir, relative))) sqliteBackups.push(relative);
      for (const sidecar of sqliteSidecarPaths(dbPath)) {
        const sidecarRelative = sqliteRelativePath(dataDir, sidecar);
        if (await copyIfExists(sidecar, path.join(backupDir, sidecarRelative))) {
          sqliteBackups.push(sidecarRelative);
        }
      }
    }
  }

  const sessionIndexBackedUp = includeSessionIndex
    ? await copyIfExists(path.join(dataDir, SESSION_INDEX_FILE), path.join(backupDir, SESSION_INDEX_FILE))
    : false;

  await fs.writeFile(path.join(backupDir, 'manifest.json'), `${JSON.stringify({
    instanceRoot: dataDir,
    targetProvider,
    createdAt: new Date().toISOString(),
    backupRoot,
    keepCount: BACKUP_KEEP_COUNT,
    note: 'Rollout files are not copied. Only the original first JSONL line is stored because this repair only changes session_meta.payload.model_provider.',
    rolloutFiles: files,
    rolloutLineBackups: rolloutChanges.map((change) => ({
      relativePath: change.relativePath,
      originalFirstLine: change.originalFirstLine,
      updatedFirstLine: change.updatedFirstLine,
    })),
    sqliteBackups,
    sessionIndexBackedUp,
  }, null, 2)}\n`, 'utf8');

  const prunedBackupDirs = await pruneBackupDirs(backupRoot, BACKUP_KEEP_COUNT);
  return { backupDir, backupRoot, prunedBackupDirs };
}

async function rewriteRolloutProvider(change) {
  const buffer = await fs.readFile(change.absolutePath);
  const next = Buffer.concat([
    Buffer.from(change.updatedFirstLine, 'utf8'),
    Buffer.from(change.separator, 'utf8'),
    buffer.subarray(change.nextOffset),
  ]);
  const dir = path.dirname(change.absolutePath);
  const temp = path.join(dir, `.${path.basename(change.absolutePath)}.provider-repair.${process.pid}.${Date.now()}`);
  await fs.writeFile(temp, next);
  await fs.rename(temp, change.absolutePath);
}

function sqliteCount(dbPath, targetProvider) {
  const db = new DatabaseSync(dbPath);
  try {
    db.exec('PRAGMA busy_timeout = 3000');
    const row = db.prepare("SELECT COUNT(*) AS c FROM threads WHERE COALESCE(model_provider, '') <> ?").get(targetProvider);
    return Number(row?.c || 0);
  } finally {
    db.close();
  }
}

async function sqliteCounts(dataDir, targetProvider) {
  const databases = [];
  let total = 0;
  for (const dbPath of await codexSessionDbPaths(dataDir)) {
    const count = sqliteCount(dbPath, targetProvider);
    total += count;
    databases.push({
      database: sqliteRelativePath(dataDir, dbPath),
      count,
    });
  }
  return { total, databases };
}

function updateOneSqliteProvider(dbPath, targetProvider) {
  const db = new DatabaseSync(dbPath);
  try {
    db.exec('PRAGMA busy_timeout = 3000');
    const stmt = db.prepare("UPDATE threads SET model_provider = ? WHERE COALESCE(model_provider, '') <> ?");
    const info = stmt.run(targetProvider, targetProvider);
    return Number(info.changes || 0);
  } finally {
    db.close();
  }
}

async function updateSqliteProvider(dataDir, targetProvider) {
  const databases = [];
  let total = 0;
  for (const dbPath of await codexSessionDbPaths(dataDir)) {
    const updated = updateOneSqliteProvider(dbPath, targetProvider);
    total += updated;
    databases.push({
      database: sqliteRelativePath(dataDir, dbPath),
      updated,
    });
  }
  return { total, databases };
}

function sessionIndexProvider(row) {
  return row?.model_provider || row?.modelProvider || row?.provider || '';
}

async function countSessionIndexProviderMismatches(dataDir, targetProvider) {
  const indexPath = path.join(dataDir, SESSION_INDEX_FILE);
  if (!(await exists(indexPath))) return 0;
  const content = await fs.readFile(indexPath, 'utf8').catch(() => '');
  let count = 0;
  for (const line of content.split(/\r?\n/)) {
    if (!line.trim()) continue;
    try {
      const parsed = JSON.parse(line);
      if (parsed && typeof parsed === 'object' && !Array.isArray(parsed) && sessionIndexProvider(parsed) !== targetProvider) {
        count += 1;
      }
    } catch {
      // Ignore malformed rows; do not expose their content.
    }
  }
  return count;
}

async function updateSessionIndexProvider(dataDir, targetProvider) {
  const indexPath = path.join(dataDir, SESSION_INDEX_FILE);
  if (!(await exists(indexPath))) return { updated: 0, malformed: 0, exists: false };
  const content = await fs.readFile(indexPath, 'utf8').catch(() => '');
  const lines = [];
  let updated = 0;
  let malformed = 0;

  for (const line of content.split(/\r?\n/)) {
    if (!line.trim()) continue;
    try {
      const parsed = JSON.parse(line);
      if (!parsed || typeof parsed !== 'object' || Array.isArray(parsed)) {
        lines.push(line);
        continue;
      }
      const previous = sessionIndexProvider(parsed);
      if (previous !== targetProvider) {
        parsed.model_provider = targetProvider;
        if (Object.prototype.hasOwnProperty.call(parsed, 'modelProvider')) parsed.modelProvider = targetProvider;
        if (Object.prototype.hasOwnProperty.call(parsed, 'provider')) parsed.provider = targetProvider;
        updated += 1;
      }
      lines.push(JSON.stringify(parsed));
    } catch {
      malformed += 1;
      lines.push(line);
    }
  }

  if (updated > 0) await fs.writeFile(indexPath, `${lines.join('\n')}${lines.length ? '\n' : ''}`, 'utf8');
  return { updated, malformed, exists: true };
}

export async function repairSessionVisibility({
  dataDir = codexHome(),
  targetProvider = null,
  rewriteRollouts = false,
} = {}) {
  const startedAt = nowMs();
  const resolvedDataDir = path.resolve(dataDir);
  const provider = targetProvider || await readTargetProvider(resolvedDataDir);
  const rolloutChanges = rewriteRollouts ? await collectRolloutProviderChanges(resolvedDataDir, provider) : [];
  const sqliteRowsToUpdate = await sqliteCounts(resolvedDataDir, provider);
  const sessionIndexRowsToUpdate = await countSessionIndexProviderMismatches(resolvedDataDir, provider);

  if (!rolloutChanges.length && sqliteRowsToUpdate.total === 0 && sessionIndexRowsToUpdate === 0) {
    return {
      ok: true,
      changed: false,
      dataDir: resolvedDataDir,
      targetProvider: provider,
      changedRolloutFileCount: 0,
      updatedSqliteRowCount: 0,
      sqliteDatabases: sqliteRowsToUpdate.databases,
      updatedSessionIndexRowCount: 0,
      rewriteRollouts,
      rolloutRewriteSkipped: !rewriteRollouts,
      backupDir: null,
      startedAt,
      finishedAt: nowMs(),
      message: 'session visibility metadata already matches current provider',
    };
  }

  const backup = await backupFiles(
    resolvedDataDir,
    rolloutChanges,
    sqliteRowsToUpdate.total > 0,
    sessionIndexRowsToUpdate > 0,
    provider,
  );
  const backupDir = backup.backupDir;
  let sqliteUpdate = { total: 0, databases: [] };
  let sessionIndexUpdate = { updated: 0, malformed: 0, exists: false };
  try {
    if (sqliteRowsToUpdate.total > 0) {
      sqliteUpdate = await updateSqliteProvider(resolvedDataDir, provider);
    }
    for (const change of rolloutChanges) {
      await rewriteRolloutProvider(change);
    }
    if (sessionIndexRowsToUpdate > 0) {
      sessionIndexUpdate = await updateSessionIndexProvider(resolvedDataDir, provider);
    }
  } catch (err) {
    throw new Error(`repair failed after backup=${backupDir}: ${err?.message || err}`);
  }

  return {
    ok: true,
    changed: true,
    dataDir: resolvedDataDir,
    targetProvider: provider,
    changedRolloutFileCount: rolloutChanges.length,
    updatedSqliteRowCount: sqliteUpdate.total,
    sqliteDatabases: sqliteUpdate.databases,
    updatedSessionIndexRowCount: sessionIndexUpdate.updated,
    malformedSessionIndexRowCount: sessionIndexUpdate.malformed,
    rewriteRollouts,
    rolloutRewriteSkipped: !rewriteRollouts,
    backupDir,
    backupRoot: backup.backupRoot,
    prunedBackupDirs: backup.prunedBackupDirs,
    prunedBackupDirCount: backup.prunedBackupDirs.length,
    backupKeepCount: BACKUP_KEEP_COUNT,
    startedAt,
    finishedAt: nowMs(),
    message: `repaired session visibility: rollout=${rolloutChanges.length}, sqlite=${sqliteUpdate.total}, session_index=${sessionIndexUpdate.updated}`,
  };
}
