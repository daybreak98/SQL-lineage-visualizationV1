const verdictLabels = { KEEP: '不可剪', PRUNE: '可剪', UNKNOWN: '不确定' } as const;
type Verdict = keyof typeof verdictLabels;
type RecordValue = Record<string, unknown>;
type Entry = RecordValue & { source: string; column: string; path: string; status: Verdict };
export type PruningResult = { entries: Entry[]; targets: RecordValue[] };

const gapLabels: Record<string, string> = {
  NO_KEY_INVENTORY: '缺少完整 JSON 键清单',
  PATH_NOT_IN_KEY_INVENTORY: '该路径不在已核对的键目录中',
  WHOLE_UDF_UNRESOLVED: '缺少自定义函数的依赖说明',
  DOWNSTREAM_NOT_TRACED: '尚未追清后续查询如何使用该路径',
  DYNAMIC_PATH: 'JSON 路径要到运行时才能确定，请确认实际取哪些键',
  INVALID_CANDIDATE_PATH: '请改用具体键名或数组下标',
  JSON_SHAPE_UNVERIFIED: '请核对 JSON 的结构和解析方式',
  SOURCE_BINDING_UNRESOLVED: '请核对引用的源表、列及同版列目录',
  OUTPUT_SLOT_UNRESOLVED: '请核对最终输出引用的列',
  OUTPUT_STATEMENT_UNSUPPORTED: '请提供实际生成结果的完整查询',
  SUBQUERY_SOURCE_UNRESOLVED: '请核对子查询读取的源表和列',
  ACTIVE_VIEW_DEFINITION_UNVERIFIED: '请补实际生效的视图定义',
  TEMP_VIEW_BINDING_UNVERIFIED: '请核对实际生效的临时视图及会话设置',
  SESSION_SETTING_UNVERIFIED: '请核对该引擎版本中生效的会话设置',
  PATH_LITERAL_UNVERIFIED: '请核对引擎如何解释这条 JSON 路径',
  SQL_VALUE_DEPENDENCY_UNVERIFIED: '还不能追清这条路径是否影响最终结果',
  ANALYSIS_INCOMPLETE: '请核对实际生效的完整 SQL',
};
const scopeLabels: Record<string, string> = {
  EXPLICIT_PATHS: '点名路径',
  COMPLETE_KEY_INVENTORY: '完整 JSON 键目录',
  OBSERVED_PATHS: '仅服务找到的键',
};
const evidenceLabels: Record<string, string> = {
  final_projection: '影响值进入输出',
  dynamic_json_key: '此处使用运行时才确定的键',
  where_control: '影响哪些记录通过筛选',
  join_control: '影响哪些记录能联接',
  group_control: '影响分组',
  having_control: '影响哪些分组保留',
  order_control: '影响排序或选取记录',
  lateral_row_control: '影响展开的记录数',
  table_generator_row_control: '影响展开的记录数',
};

function isRecord(value: unknown): value is RecordValue {
  return value !== null && typeof value === 'object' && !Array.isArray(value);
}

function records(value: unknown): RecordValue[] {
  return Array.isArray(value) ? value.filter(isRecord) : [];
}

export function readPruning(response: unknown): PruningResult | null {
  const block = isRecord(response) ? response.pruning : null;
  if (!isRecord(block) || !Array.isArray(block.entries)) return null;
  const entries: Entry[] = [];
  for (const row of block.entries) {
    if (!isRecord(row) || typeof row.source !== 'string' || typeof row.column !== 'string' || typeof row.path !== 'string'
        || (row.status !== 'KEEP' && row.status !== 'PRUNE' && row.status !== 'UNKNOWN')) return null;
    entries.push(row as Entry);
  }
  return { entries, targets: records(block.targets) };
}

export default function PruningResults({ result }: { result: PruningResult }) {
  return <section className="j-path-result" aria-label="整份 SQL 的正式剪枝结果" aria-live="polite">
    <h3>整份 SQL 的正式剪枝结果</h3>
    {result.targets.map(({ source, column, decision_scope, note }, index) => {
      const scope = typeof decision_scope === 'string' ? scopeLabels[decision_scope] : undefined;
      const detail = typeof note === 'string' ? note : '';
      return (scope || detail) && <p className="j-scope" key={index}>
        {typeof source === 'string' && typeof column === 'string' && <>{source} · {column}：</>}
        {scope && <span>检查范围：{scope}</span>}
        {detail && <span>{detail}</span>}
      </p>;
    })}
    {!result.entries.length && <p>没有返回可检查的路径；不代表整列可剪。</p>}
    {result.entries.map(row => {
      const evidence = records(row.evidence);
      const gaps = Array.isArray(row.gaps) ? row.gaps.filter((gap): gap is string => typeof gap === 'string') : [];
      return <article className="j-path-result" key={JSON.stringify([row.source, row.column, row.path])}>
        <p><strong>{verdictLabels[row.status]}</strong> · <code>{row.source} · {row.column} · {row.path}</code></p>
        {typeof row.reason === 'string' && <p>{row.reason}</p>}
        {gaps.length > 0 && <p>还缺：{gaps.map(gap => gapLabels[gap] ?? gap).join('；')}</p>}
        {row.status === 'UNKNOWN' && evidence.length > 0 &&
          <p className="j-scope">以下 SQL 位置还需要核对，不是已确认的读取。</p>}
        {evidence.length > 0 && <ul aria-label={row.status === 'UNKNOWN' ? '待核对的 SQL 位置' : 'SQL 证据'}>
          {evidence.map(({ line, path, reason }, index) =>
          <li key={index}>
            {typeof line === 'number' && Number.isInteger(line) && line > 0 ? 'SQL 第 ' + line + ' 行' : '位置未记录'}
            {typeof path === 'string' && <> · <code>{path}</code></>}
            {typeof reason === 'string' && <> · {evidenceLabels[reason] ?? reason}</>}
          </li>)}</ul>}
      </article>;
    })}
  </section>;
}
