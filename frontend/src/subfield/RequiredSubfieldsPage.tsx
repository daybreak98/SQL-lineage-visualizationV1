import { useState, type FormEvent } from 'react';
import { analyzeSubfieldSql } from '../api/client';
import { readPruning } from './PruningResults';
import './required-subfields.css';

type Target = { source: string; column: string };
type UdfDraft = { name: string; field: string; paths: string };
const statuses = { KEEP: '不可剪', PRUNE: '可剪', UNKNOWN: '不确定' } as const;
type PathCheck = { path: string; status: keyof typeof statuses | null };
const emptyUdf = (): UdfDraft => ({ name: '', field: '', paths: '' });

function normalizePath(text: string) {
  const value = text.trim();
  return value.startsWith('$') ? value : /^[.\[]/.test(value) ? '$' + value : '$.' + value;
}
type RequiredResult = {
  table: string;
  field: string;
  required_subfields: string[];
  recall: { hits: number; labels: number; rate: number } | null;
  path_check?: PathCheck;
  coverage: { checked: number; candidates: number; rate: number | null };
};

const percent = new Intl.NumberFormat('zh-CN', { style: 'percent', maximumFractionDigits: 1 });

// Match keys and array slots, not their display spelling. A quoted dot stays part of the key.
function pathIdentity(path: string): string {
  if (!path.startsWith('$')) return 'raw:' + path;
  const token = /\.([\p{L}\p{N}_]+)|\[(0|[1-9]\d*)\]|\[("(?:[^"\\]|\\.)*")\]|\['((?:[^'\\]|\\['\\])*)'\]|(::json)/uy;
  const steps: [string, string][] = [];
  let cursor = 1;
  while (cursor < path.length) {
    token.lastIndex = cursor;
    const part = token.exec(path);
    if (!part) return 'raw:' + path;
    cursor = token.lastIndex;
    if (part[1] !== undefined) steps.push(['key', part[1]]);
    else if (part[2] !== undefined) steps.push(['index', part[2]]);
    else if (part[3] !== undefined) {
      try { steps.push(['key', JSON.parse(part[3]) as string]); }
      catch { return 'raw:' + path; }
    } else if (part[4] !== undefined) steps.push(['key', part[4].replace(/\\(['\\])/g, '$1')]);
    else steps.push(['reparse', '']);
  }
  return JSON.stringify(steps);
}

function readResult(response: unknown, target: Target): Omit<RequiredResult, 'recall'> | null {
  const pruning = readPruning(response);
  if (!pruning) return null;
  const matches = (row: Record<string, unknown>) => row.source === target.source && row.column === target.column;
  const summary = pruning.targets.find(matches);
  if (!summary) return null;

  const verdicts = new Map<string, string>();
  for (const row of pruning.entries.filter(matches)) {
    const previous = verdicts.get(row.path);
    verdicts.set(row.path, previous && previous !== row.status ? 'UNKNOWN' : row.status);
  }
  const declared = typeof summary.candidate_count === 'number' && Number.isSafeInteger(summary.candidate_count)
    ? summary.candidate_count : 0;
  const candidates = Math.max(declared, verdicts.size);
  const checked = [...verdicts.values()].filter(status => status !== 'UNKNOWN').length;
  return {
    table: target.source,
    field: target.column,
    required_subfields: [...verdicts].filter(([, status]) => status === 'KEEP').map(([path]) => path),
    coverage: { checked, candidates, rate: candidates ? checked / candidates : null },
  };
}

export default function RequiredSubfieldsPage() {
  const [sql, setSql] = useState('');
  const [dialect, setDialect] = useState('spark');
  const [source, setSource] = useState('');
  const [column, setColumn] = useState('');
  const [path, setPath] = useState('');
  const [annotations, setAnnotations] = useState('');
  const [udfs, setUdfs] = useState<UdfDraft[]>([emptyUdf()]);
  const [queryResult, setResult] = useState<Omit<RequiredResult, 'recall'> | null>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  const [copyStatus, setCopyStatus] = useState('');
  const canSubmit = Boolean(sql.trim() && source.trim() && column.trim());
  const labels = new Set(annotations.split(/\r?\n/).map(line => line.trim()).filter(Boolean).map(pathIdentity));
  const confirmed = new Set(queryResult?.required_subfields.map(pathIdentity));
  const hits = [...labels].filter(path => confirmed.has(path)).length;
  const result: RequiredResult | null = queryResult && {
    ...queryResult,
    recall: labels.size ? { hits, labels: labels.size, rate: hits / labels.size } : null,
  };

  function clearResult() {
    setResult(null);
    setError('');
    setCopyStatus('');
  }

  function updateUdf(index: number, prop: keyof UdfDraft, value: string) {
    setUdfs(rows => rows.map((row, i) => i === index ? { ...row, [prop]: value } : row));
    clearResult();
  }

  async function query(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (!canSubmit || busy) return;
    clearResult();
    const filledUdfs = udfs.filter(row => row.name.trim() && row.field.trim());
    const udfUsage = filledUdfs.map(row => ({
      name: row.name.trim(),
      field: row.field.trim(),
      paths: [...new Set(row.paths.split(/\r?\n/).map(s => s.trim()).filter(Boolean).map(normalizePath))],
    }));
    const request = { sql, dialect, ...(udfUsage.length ? { udf_field_usage: udfUsage } : {}) };
    const target = { source: source.trim(), column: column.trim() };
    setBusy(true);
    try {
      const response = await analyzeSubfieldSql({ ...request, pruning_targets: [target] });
      const next = readResult(response, target);
      if (!next) {
        setError('未获得查询结果，请重试。');
        return;
      }
      if (path.trim()) {
        const candidate = normalizePath(path);
        let status: PathCheck['status'] = null;
        try {
          const direct = await analyzeSubfieldSql({ ...request, pruning_targets: [{ ...target, paths: [candidate] }] });
          const row = readPruning(direct)?.entries.find(item =>
            item.source === target.source && item.column === target.column && item.path === candidate
          );
          status = row?.status ?? null;
        } catch {
          // A failed optional check does not erase the completed list.
        }
        next.path_check = { path: candidate, status };
      }
      setResult(next);
    } catch {
      setError('无法完成查询。请检查输入后重试。');
    } finally {
      setBusy(false);
    }
  }

  async function copyResult() {
    if (!result) return;
    try {
      await navigator.clipboard.writeText(JSON.stringify(result, null, 2));
      setCopyStatus('已复制');
    } catch {
      setCopyStatus('未能复制');
    }
  }

  return <div className="required-fields">
    <h1>亚字段血缘查询</h1>
    <div className="required-fields__layout">
      <form className="required-fields__form" aria-label="查询条件" onSubmit={query}>
        <fieldset disabled={busy}>
          <div className="required-fields__editor-header">
            <label htmlFor="required-etl">ETL SQL</label>
            <select aria-label="SQL 方言" value={dialect} onChange={event => { setDialect(event.target.value); clearResult(); }}>
              <option value="spark">Spark SQL</option>
              <option value="hive">Hive SQL</option>
            </select>
          </div>
          <textarea id="required-etl" value={sql} required spellCheck={false} placeholder="粘贴 ETL SQL"
            onChange={event => { setSql(event.target.value); clearResult(); }} />
          <div className="required-fields__target">
            <label htmlFor="required-table">表名
              <input id="required-table" value={source} required spellCheck={false} placeholder="库名.表名"
                onChange={event => { setSource(event.target.value); clearResult(); }} />
            </label>
            <label htmlFor="required-column">JSON 字段
              <input id="required-column" value={column} required spellCheck={false} placeholder="字段名"
                onChange={event => { setColumn(event.target.value); clearResult(); }} />
            </label>
          </div>
          <label className="required-fields__path-input" htmlFor="required-path">待判定亚字段（选填）
            <input id="required-path" value={path} spellCheck={false} placeholder="例如 $.event.id"
              onChange={event => { setPath(event.target.value); clearResult(); }} />
          </label>
          <details className="required-fields__udfs">
            <summary>UDF 字段（选填）</summary>
            {udfs.map((row, index) => <div className="required-fields__udf-row" key={index}>
              <div className="required-fields__target">
                <label>UDF 名称
                  <input value={row.name} spellCheck={false} placeholder="函数名"
                    onChange={event => updateUdf(index, 'name', event.target.value)} />
                </label>
                <label>使用的字段
                  <input value={row.field} spellCheck={false} placeholder="字段名"
                    onChange={event => updateUdf(index, 'field', event.target.value)} />
                </label>
              </div>
              <label>使用的亚字段
                <textarea className="required-fields__udf-paths" value={row.paths} spellCheck={false}
                  placeholder="每行一个，例如 $.event.id" onChange={event => updateUdf(index, 'paths', event.target.value)} />
              </label>
              {udfs.length > 1 && <button type="button" onClick={() => {
                setUdfs(rows => rows.filter((_, i) => i !== index)); clearResult();
              }}>移除</button>}
            </div>)}
            <button type="button" onClick={() => setUdfs(rows => [...rows, emptyUdf()])}>添加 UDF 字段</button>
          </details>
          <details className="required-fields__udfs">
            <summary>评测（选填）</summary>
            <label className="required-fields__udf-row">人工确认的不可剪路径
              <textarea className="required-fields__udf-paths" value={annotations} spellCheck={false}
                placeholder="每行一个，例如 $.event.id" onChange={event => {
                  setAnnotations(event.target.value);
                  setCopyStatus('');
                }} />
            </label>
          </details>
          <div className="required-fields__actions">
            <button type="submit" className="required-fields__submit" disabled={!canSubmit || busy}>
              {busy ? '查询中…' : '查询'}
            </button>
            {!!error && <span role="alert">{error}</span>}
          </div>
        </fieldset>
      </form>

      <section className="required-fields__results" aria-labelledby="required-result-heading" aria-busy={busy} aria-live="polite">
        <div className="required-fields__result-header">
          <h2 id="required-result-heading">不可剪的亚字段</h2>
          {result && <button type="button" className="required-fields__copy" onClick={copyResult}>
            {copyStatus || '复制结果'}
          </button>}
        </div>
        {result ? <>
          <dl className="required-fields__metrics">
            <div><dt>召回率</dt><dd>{result.recall ? percent.format(result.recall.rate) : '未评测'}</dd>
              {result.recall && <dd className="required-fields__count">命中 / 标注：{result.recall.hits} / {result.recall.labels}</dd>}
            </div>
            <div><dt>判定覆盖率</dt><dd>{result.coverage.rate === null ? '—' : percent.format(result.coverage.rate)}</dd>
              {result.coverage.candidates > 0 && <dd className="required-fields__count">
                {result.coverage.checked} / {result.coverage.candidates}
              </dd>}
            </div>
          </dl>
          {result.path_check && <div className="required-fields__path-check">
            <code>{result.path_check.path}</code>
            <strong data-status={result.path_check.status ?? 'unavailable'}>
              {result.path_check.status ? statuses[result.path_check.status] : '未取得结果'}
            </strong>
          </div>}
          {result.required_subfields.length > 0 ? <ul className="required-fields__paths">
            {result.required_subfields.map(path => <li key={path}>
              {path === '$' ? '整个字段' : <code>{path}</code>}
            </li>)}
          </ul> : <p className="required-fields__empty">未确认有不可剪的亚字段</p>}
        </> : <p className="required-fields__empty">{busy ? '正在查询…' : '暂无结果'}</p>}
      </section>
    </div>
  </div>;
}
