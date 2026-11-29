import type { Position } from './contract';
import type { createSQLPositionIndex } from './sqlPositionIndex';

type Index = ReturnType<typeof createSQLPositionIndex>;
const record = (value: unknown): Record<string, unknown> =>
  value && typeof value === 'object' && !Array.isArray(value) ? value as Record<string, unknown> : {};
const records = (value: unknown) => Array.isArray(value) ? value.map(record) : [];
const text = (value: unknown, fallback: string) => typeof value === 'string' && value.trim() ? value : fallback;
const status = (value: unknown) => value === 'STATIC_SCOPE_CLOSED' ? '静态范围已确认' : '待确认';
const reasons: Record<string, string> = {
  JSON_PATH_UNRESOLVED: 'JSON 路径无法静态确定',
  TARGET_LAYOUT_UNVERIFIED: '目标列顺序未核实',
  OUTPUT_ALIGNMENT_UNVERIFIED: '查询输出与目标列未能对齐',
  WRITE_FORM_UNVERIFIED: '写入形式未核实',
  ROW_OPERATOR_UNVERIFIED: '行处理方式未核实',
  PROJECTION_ROW_EFFECT_UNVERIFIED: '输出表达式对选行的影响未核实',
  PRIOR_STATEMENT_EFFECT_UNVERIFIED: '前序语句影响未核实',
  WRITE_SCOPE_RESPONSE_BUDGET_EXCEEDED: '本次回件未能列全写入证据',
};

export default function EtlWriteScope({ receipt, index, locate }: {
  receipt: unknown; index: Index; locate: (position: Position) => void;
}) {
  const scope = record(record(receipt).etl_write_scope);
  if (scope.version !== 'etl-write-scope:1') return null;
  const writes = records(scope.writes);
  const why = (reason: unknown, fallback: string) =>
    typeof reason === 'string' && Object.prototype.hasOwnProperty.call(reasons, reason) ? reasons[reason] : fallback;
  function action(label: string, value: unknown) {
    const { start, end } = record(value);
    const span = typeof start === 'number' && typeof end === 'number' ? { start, end } : null;
    return index.valid(span) ? <button type="button" className="btn" onClick={() => locate(span)}>{label}</button> : null;
  }
  function missing(part: Record<string, unknown>, label: string) {
    return records(part.gaps).map((gap, i) => <p key={i} className="j-scope">
      {why(gap.reason, '此处依赖尚未核实')} {action(label, gap.position)}
    </p>);
  }

  return <section className="j-task-summary" aria-label="完整 ETL 写入范围">
    <h2 className="j-task-heading">完整 ETL 写入范围</h2>
    <p className="j-scope">只核对提交的 SQL，未验证运行结果。</p>
    {scope.statement_census !== 'PARSED' && <p className="j-scope">{why(scope.reason, '写入清单可能不完整')}</p>}
    {writes.map((write, i) => {
      const statement = typeof write.statement === 'number' && Number.isSafeInteger(write.statement) ? write.statement : null;
      const branch = typeof write.branch === 'number' && write.branch > 1 ? ` · 分支 ${write.branch}` : '';
      const title = `${statement === null ? '语句编号未提供' : `第 ${statement} 条语句`}${branch} · ${text(write.target, '目标表待确认')}`;
      const control = record(write.control);
      const columns = records(write.columns);
      return <article key={i} aria-label={title} className="j-path-result">
        <h3 className="j-inline-note">{title} {action('定位写入目标', write.target_position)}</h3>
        {write.status !== 'STATIC_SCOPE_CLOSED' && write.reason !== 'VALUE_OR_CONTROL_NOT_CLOSED' &&
          <p className="j-scope">{why(write.reason, '此写入的范围尚未核实')}</p>}
        {columns.length > 0 ? <ul>{columns.map((column, col) => {
          const value = record(column.value);
          return <li key={col}>
            <span>{text(column.name, '目标列待确认')} · 取值：{status(value.status)}</span>
            {' '}{action('定位目标列', column.position)}
            {missing(value, '定位取值缺口')}
          </li>;
        })}</ul> : <p className="j-scope">目标列待确认</p>}
        <p className="j-scope">选行：{status(control.status)}</p>
        {missing(control, '定位选行缺口')}
      </article>;
    })}
  </section>;
}
