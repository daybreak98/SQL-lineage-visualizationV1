import type { Position, RecordRow } from './contract';
import { submittedSqlHash, type EvidenceSnapshot } from './evidenceBundle';
import { createSQLPositionIndex } from './sqlPositionIndex';

type Range = [number, number];
type Slice = { original: Range | null; rendered: Range };
export type TemplateRenderContext = { receipt_id: string; original_sql: string; parameters: Record<string, boolean>; mappings: Slice[] };
type Index = ReturnType<typeof createSQLPositionIndex>;
const object = (value: unknown): Record<string, unknown> =>
  value && typeof value === 'object' && !Array.isArray(value) ? value as Record<string, unknown> : {};
const exact = (value: Record<string, unknown>, keys: string[]) =>
  Object.keys(value).length === keys.length && keys.every(key => Object.prototype.hasOwnProperty.call(value, key));
const same = (a: Position, b: unknown) => a.start === object(b).start && a.end === object(b).end;

function span(value: unknown, index: Index): Position | null {
  const { start, end } = object(value);
  const at = typeof start === 'number' && typeof end === 'number' ? { start, end } : null;
  return index.valid(at) ? at : null;
}
export function parseTemplateRenderContext(json: string, renderedSql: string): TemplateRenderContext {
  const data = object(JSON.parse(json));
  const { receipt_id, original_sql, parameters, mappings } = data;
  const keys = Object.keys(object(parameters));
  if (!exact(data, ['receipt_id', 'original_sql', 'parameters', 'mappings']) ||
      typeof receipt_id !== 'string' || !receipt_id.trim() || receipt_id.length > 128 ||
      typeof original_sql !== 'string' || !original_sql || [...original_sql].length > 16384 ||
      [...renderedSql].length > 16384 || keys.length !== 1 || !/^[A-Za-z_][A-Za-z0-9_]{0,63}$/.test(keys[0]) ||
      typeof object(parameters)[keys[0]] !== 'boolean' || !Array.isArray(mappings) || !mappings.length || mappings.length > 3) {
    throw new Error('回执包格式不符；仍可直接分析渲染 SQL。');
  }
  const indexes = [createSQLPositionIndex(original_sql), createSQLPositionIndex(renderedSql)];
  function pair(value: unknown, index: Index): Range {
    if (Array.isArray(value) && value.length === 2 && span({ start: value[0], end: value[1] }, index)) return [value[0], value[1]];
    throw new Error('回执与当前文件的区间不匹配；仍可直接分析渲染 SQL。');
  }
  return { receipt_id, original_sql, parameters: { [keys[0]]: object(parameters)[keys[0]] as boolean },
    mappings: mappings.map(value => {
      const row = object(value);
      if (!exact(row, ['original', 'rendered'])) throw new Error('回执包映射格式不符。');
      return { original: row.original === null ? null : pair(row.original, indexes[0]), rendered: pair(row.rendered, indexes[1]) };
    }) };
}

export type TemplateOrigin = {
  sql: string; index: Index; anchors: { row: RecordRow; useIndex: number; path: Position; call: Position }[];
};

export async function verifyTemplateOrigin(snapshot: EvidenceSnapshot): Promise<TemplateOrigin | null> {
  const context = snapshot.request.template_render_context;
  if (!context || snapshot.request.dialect !== 'spark') return null;
  const raw = object(snapshot.rawResponse), receipt = object(raw.template_render_receipt), coverage = object(raw.coverage);
  const entries = Object.entries(context.parameters);
  if (receipt.version !== 1 || receipt.status !== 'ORIGIN_MAP_VERIFIED' || receipt.scope !== 'COORDINATES_ONLY' ||
      receipt.receipt_id !== context.receipt_id || receipt.rowset_verified !== false || receipt.pruning_authorized !== false ||
      entries.length !== 1 || receipt.parameter !== entries[0][0] || receipt.branch_value !== entries[0][1] ||
      !Array.isArray(raw.uses) || !Array.isArray(receipt.anchors) || !receipt.anchors.length || receipt.anchors.length > 16 ||
      coverage.parsed !== true || coverage.partial === true || coverage.dialect !== 'spark') return null;
  // Keys in normalized mapping rows are already in the server's canonical (sorted) order.
  const digests = await Promise.all([context.original_sql, snapshot.request.sql, JSON.stringify(context.mappings)]
    .map(value => submittedSqlHash(value))).catch(() => null);
  if (!digests || digests[0] !== receipt.original_sql_sha256 || digests[1] !== receipt.rendered_sql_sha256 ||
      digests[1] !== coverage.sql_sha256 || digests[2] !== receipt.map_sha256) return null;
  const index = createSQLPositionIndex(context.original_sql), rendered = createSQLPositionIndex(snapshot.request.sql);
  const mappings = context.mappings;
  function checked(value: unknown, position: unknown) {
    const pair = object(value), old = span(pair.original, index), current = span(pair.rendered, rendered);
    if (!old || !current || !same(current, position)) return null;
    if (!mappings.some(row => {
      if (!row.original || row.rendered[0] > current.start || row.rendered[1] < current.end) return false;
      const delta = row.original[0] - row.rendered[0];
      return old.start === current.start + delta && old.end === current.end + delta && old.end <= row.original[1];
    })) return null;
    const excerpt = index.excerpt(old)?.match;
    return excerpt && excerpt === rendered.excerpt(current)?.match ? old : null;
  }
  const anchors: TemplateOrigin['anchors'] = [];
  const rows = receipt.anchors.map(object);
  for (const anchor of rows) {
    const i = anchor.use_index;
    if (typeof i !== 'number' || !Number.isSafeInteger(i) || i < 0 || i >= raw.uses.length ||
        rows.filter(other => other.use_index === i).length !== 1) continue;
    const row = raw.uses[i] as RecordRow | undefined;
    if (!row || row.kind !== 'EXTRACT') continue;
    const path = checked(anchor.path, row.json_path_position), call = checked(anchor.call, row.position);
    if (path && call) anchors.push({ row, useIndex: i, path, call });
  }
  return anchors.length ? { sql: context.original_sql, index, anchors } : null;
}
