import { fireEvent, render, screen, within } from '@testing-library/react';
import { afterEach, expect, it, vi } from 'vitest';
import { analyzeSubfieldSql } from '../api/client';
import SubfieldWorkbench from './SubfieldWorkbench';

vi.mock('../api/client', () => ({ analyzeSubfieldSql: vi.fn() }));
vi.mock('./SubfieldEditor', () => ({ default: ({ sql, setSql }: {
  sql: string; setSql: (value: string) => void;
}) => <textarea aria-label="输入 SQL" value={sql} onChange={event => setSql(event.target.value)} /> }));
afterEach(() => vi.mocked(analyzeSubfieldSql).mockReset());

const sql = "SELECT get_json_object(e.payload, '$.used') AS present,\n  get_json_object(e.payload, '$.nested.id') AS nested FROM demo.events e";
const input = { source: 'demo.events', column: 'payload', path: '$.used', path_tokens: [{ kind: 'key', value: 'used' }] };
const analysis = {
  uses: [{ ...input, kind: 'EXTRACT', role: 'VALUE' }], unknowns: [],
  mappings: [
    { root: true, statement: 1, scope: '1:1', slot: 1, output: 'present', inputs: [input] },
    { root: true, statement: 1, scope: '1:1', slot: 2, output: 'nested', inputs: [] },
  ],
};
const target = { source: input.source, column: input.column };
const schemas = { 'demo.events': {
  columns: ['payload'], complete: true, version: 'fixture-v1', evidence: '同版测试列与键目录',
  json_paths: { payload: ['$.used', '$.spare', '$.maybe'] },
} };
const oldReview = { candidate_assessment: { entries: [
  { ...target, key: 'nested', status: 'NOT_OBSERVED_NEEDS_VALIDATION' },
] } };

async function ready(sourceSchemas?: object) {
  const api = vi.mocked(analyzeSubfieldSql).mockResolvedValueOnce(analysis);
  render(<SubfieldWorkbench />);
  fireEvent.click(screen.getByRole('button', { name: '编辑 SQL 原文' }));
  fireEvent.change(await screen.findByRole('textbox', { name: '输入 SQL' }), { target: { value: sql } });
  if (sourceSchemas) {
    fireEvent.change(screen.getByLabelText('源列清单 JSON'), { target: { value: JSON.stringify(sourceSchemas) } });
  }
  fireEvent.click(screen.getByRole('button', { name: '分析 SQL' }));
  await screen.findByText(/服务结果 ·/);
  return api;
}

function check() {
  fireEvent.click(screen.getByRole('button', { name: '检查整份 SQL' }));
}

it('sends the nested path for the whole SQL, not the selected review scope or a scoped pruning hint', async () => {
  const api = await ready();
  api.mockResolvedValueOnce({
    ...analysis, review: oldReview,
    pruning: {
      entries: [{ ...target, path: '$.nested.id', status: 'UNKNOWN', reason: '还缺完整的键目录。',
        evidence: [{ path: '$', line: 2, reason: 'dynamic_json_key' }],
        gaps: ['NO_KEY_INVENTORY', 'DYNAMIC_PATH'], scoped_status: 'PRUNE' }],
      targets: [{ ...target, decision_scope: 'EXPLICIT_PATHS', inventory_complete: false, note: '只检查了点名路径。' }],
    },
  });
  fireEvent.click(screen.getByText(/^检查范围：/));
  fireEvent.click(screen.getByRole('checkbox', { name: /nested/ }));
  fireEvent.change(screen.getByRole('textbox', { name: 'JSON 路径' }), { target: { value: '$.nested.id' } });
  check();

  expect(api).toHaveBeenLastCalledWith({ sql, dialect: 'spark', pruning_targets: [{ ...target, paths: ['$.nested.id'] }] });
  const result = within(await screen.findByRole('region', { name: '整份 SQL 的正式剪枝结果' }));
  expect(result.getByText('不确定')).toBeInTheDocument();
  expect(result.getByText('还缺完整的键目录。')).toBeInTheDocument();
  expect(result.getByText(/缺少完整 JSON 键清单/)).toBeInTheDocument();
  expect(result.getByText(/JSON 路径要到运行时才能确定/)).toBeInTheDocument();
  expect(result.getByRole('list', { name: '待核对的 SQL 位置' })).toHaveTextContent('SQL 第 2 行');
  expect(result.getByText(/只检查了点名路径/)).toBeInTheDocument();
  expect(result.getByText(/检查范围：点名路径/)).toBeInTheDocument();
  expect(result.queryByText('可剪', { exact: true })).not.toBeInTheDocument();
  expect(result.queryByText(/在所选范围未观察到/)).not.toBeInTheDocument();
  fireEvent.change(screen.getByRole('textbox', { name: 'JSON 路径' }), { target: { value: '$.next' } });
  expect(screen.queryByRole('region', { name: '整份 SQL 的正式剪枝结果' })).not.toBeInTheDocument();
});

it('uses the existing source metadata when no path is named and renders all formal states with SQL evidence', async () => {
  const api = await ready(schemas);
  api.mockResolvedValueOnce({ pruning: { entries: [
    { ...target, path: '$.used', status: 'KEEP', reason: '进入最终结果。', evidence: [
      { path: '$.used', line: 1, reason: 'final_projection' },
    ] },
    { ...target, path: '$.spare', status: 'PRUNE', reason: '该键不影响最终结果。', evidence: [] },
    { ...target, path: '$.maybe', status: 'UNKNOWN', reason: '依赖尚未核实。', evidence: [] },
  ], targets: [{ ...target, decision_scope: 'COMPLETE_KEY_INVENTORY', inventory_complete: true, note: null }] } });
  check();
  expect(api).toHaveBeenLastCalledWith({ sql, dialect: 'spark', source_schemas: schemas, pruning_targets: [target] });
  const result = within(await screen.findByRole('region', { name: '整份 SQL 的正式剪枝结果' }));
  for (const label of ['不可剪', '可剪', '不确定']) expect(result.getByText(label, { exact: true })).toBeInTheDocument();
  expect(result.getByText('进入最终结果。')).toBeInTheDocument();
  expect(result.getByText(/检查范围：完整 JSON 键目录/)).toBeInTheDocument();
  expect(result.getByText(/SQL 第 1 行.*进入输出/)).toBeInTheDocument();
});

it('reports no formal result rather than interpreting an old review as pruning', async () => {
  const api = await ready();
  api.mockResolvedValueOnce({ ...analysis, review: oldReview });
  check();
  expect(await screen.findByText('服务未返回正式剪枝结果。')).toBeInTheDocument();
  expect(screen.queryByRole('region', { name: '整份 SQL 的正式剪枝结果' })).not.toBeInTheDocument();
});
