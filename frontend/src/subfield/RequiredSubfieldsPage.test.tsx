import { fireEvent, render, screen, within } from '@testing-library/react';
import { afterEach, expect, it, vi } from 'vitest';
import { analyzeSubfieldSql } from '../api/client';
import RequiredSubfieldsPage from './RequiredSubfieldsPage';

vi.mock('../api/client', () => ({ analyzeSubfieldSql: vi.fn() }));
afterEach(() => vi.mocked(analyzeSubfieldSql).mockReset());

const sql = "SELECT get_json_object(payload, '$.event.id') FROM demo.events";
const target = { source: 'demo.events', column: 'payload' };

function submit() {
  fireEvent.change(screen.getByLabelText('ETL SQL'), { target: { value: sql } });
  fireEvent.change(screen.getByLabelText('表名'), { target: { value: target.source } });
  fireEvent.change(screen.getByLabelText('JSON 字段'), { target: { value: target.column } });
  fireEvent.click(screen.getByRole('button', { name: '查询' }));
}

it('lists only confirmed required paths for the queried field and returns scoped metrics', async () => {
  vi.mocked(analyzeSubfieldSql).mockResolvedValueOnce({ pruning: { entries: [
    { ...target, path: '$.event.id', status: 'KEEP', reason: 'internal path evidence' },
    { ...target, path: '$.event.id', status: 'KEEP' },
    { ...target, path: '$.unused', status: 'PRUNE' },
    { ...target, path: '$.maybe', status: 'UNKNOWN' },
    { source: 'demo.other', column: 'payload', path: '$.elsewhere', status: 'KEEP' },
  ], targets: [{ ...target, candidate_count: 3 }] } });
  render(<RequiredSubfieldsPage />);
  submit();
  const result = await screen.findByRole('region', { name: '不可剪的亚字段' });
  expect(analyzeSubfieldSql).toHaveBeenCalledWith({ sql, dialect: 'spark', pruning_targets: [target] });
  expect(within(result).getByText('$.event.id')).toBeInTheDocument();
  expect(within(result).queryByText(/unused|maybe|elsewhere|internal path evidence/)).not.toBeInTheDocument();
  expect(within(result).getByText('66.7%')).toBeInTheDocument();
  expect(within(result).getByText('2 / 3')).toBeInTheDocument();
  expect(within(result).getByText('未评测')).toBeInTheDocument();
});

it('does not present zero results as zero-percent recall or coverage', async () => {
  vi.mocked(analyzeSubfieldSql).mockResolvedValueOnce({ pruning: { entries: [], targets: [{ ...target, candidate_count: 0 }] } });
  render(<RequiredSubfieldsPage />);
  submit();
  const result = await screen.findByRole('region', { name: '不可剪的亚字段' });
  expect(within(result).getByText('未确认有不可剪的亚字段')).toBeInTheDocument();
  expect(within(result).getByText('—')).toBeInTheDocument();
  expect(within(result).getByText('未评测')).toBeInTheDocument();
});

it('checks an optional path separately and supplies optional UDF field use to both requests', async () => {
  const api = vi.mocked(analyzeSubfieldSql);
  api.mockResolvedValueOnce({ pruning: { entries: [
    { ...target, path: '$.event.id', status: 'KEEP' },
  ], targets: [{ ...target, candidate_count: 1 }] } });
  api.mockResolvedValueOnce({ pruning: { entries: [
    { ...target, path: '$.spare', status: 'PRUNE' },
  ], targets: [{ ...target, candidate_count: 1 }] } });
  render(<RequiredSubfieldsPage />);
  fireEvent.change(screen.getByLabelText('待判定亚字段（选填）'), { target: { value: 'spare' } });
  fireEvent.click(screen.getByText('UDF 字段（选填）'));
  fireEvent.change(screen.getByLabelText('UDF 名称'), { target: { value: 'vendor.process' } });
  fireEvent.change(screen.getByLabelText('使用的字段'), { target: { value: 'payload' } });
  fireEvent.change(screen.getByLabelText('使用的亚字段'), { target: { value: 'event.id\n$.event.type' } });
  submit();

  expect(await screen.findByText('可剪')).toBeInTheDocument();
  expect(screen.getByText('$.spare')).toBeInTheDocument();
  expect(screen.getByText('$.event.id')).toBeInTheDocument();
  const udf_field_usage = [{ name: 'vendor.process', field: 'payload', paths: ['$.event.id', '$.event.type'] }];
  expect(api).toHaveBeenNthCalledWith(1, { sql, dialect: 'spark', pruning_targets: [target], udf_field_usage });
  expect(api).toHaveBeenNthCalledWith(2, { sql, dialect: 'spark', pruning_targets: [{ ...target, paths: ['$.spare'] }], udf_field_usage });
});


it('evaluates only exact confirmed paths against distinct nonblank local labels', async () => {
  const api = vi.mocked(analyzeSubfieldSql);
  api.mockResolvedValueOnce({ pruning: {
    entries: [
      { ...target, path: '$.event.id', status: 'KEEP' },
      { ...target, path: '$.event.type', status: 'UNKNOWN' },
    ],
    targets: [{ ...target, candidate_count: 2 }],
  } });
  render(<RequiredSubfieldsPage />);
  fireEvent.click(screen.getByText('评测（选填）'));
  fireEvent.change(screen.getByLabelText('人工确认的不可剪路径'), {
    target: { value: ' $.event.id \r\n\r\n$.event.id\n$["event"]["id"]\n$.event.type\n$["event.id"]' },
  });
  submit();

  const result = within(await screen.findByRole('region', { name: '不可剪的亚字段' }));
  expect(result.getByText('33.3%')).toBeInTheDocument();
  expect(result.getByText('命中 / 标注：1 / 3')).toBeInTheDocument();
  expect(result.getByText('50%')).toBeInTheDocument();
  expect(api).toHaveBeenCalledTimes(1);
  expect(api).toHaveBeenCalledWith({ sql, dialect: 'spark', pruning_targets: [target] });

  const writeText = vi.fn().mockResolvedValue(undefined);
  const saved = Object.getOwnPropertyDescriptor(navigator, 'clipboard');
  Object.defineProperty(navigator, 'clipboard', { value: { writeText }, configurable: true });
  try {
    fireEvent.click(result.getByRole('button', { name: '复制结果' }));
    expect(await result.findByRole('button', { name: '已复制' })).toBeInTheDocument();
    expect(JSON.parse(writeText.mock.calls[0][0]).recall).toEqual({ hits: 1, labels: 3, rate: 1 / 3 });
    fireEvent.change(screen.getByLabelText('人工确认的不可剪路径'), { target: { value: '$["event"]["id"]' } });
    expect(result.getByText('100%')).toBeInTheDocument();
    expect(api).toHaveBeenCalledTimes(1);
  } finally {
    if (saved) Object.defineProperty(navigator, 'clipboard', saved);
    else Reflect.deleteProperty(navigator, 'clipboard');
  }
});

it('displays 0% when a nonempty label set has no confirmed exact hit', async () => {
  vi.mocked(analyzeSubfieldSql).mockResolvedValueOnce({ pruning: {
    entries: [{ ...target, path: '$.event.Id', status: 'KEEP' }],
    targets: [{ ...target, candidate_count: 1 }],
  } });
  render(<RequiredSubfieldsPage />);
  fireEvent.click(screen.getByText('评测（选填）'));
  fireEvent.change(screen.getByLabelText('人工确认的不可剪路径'), { target: { value: '$.event.id' } });
  submit();
  const result = within(await screen.findByRole('region', { name: '不可剪的亚字段' }));
  expect(result.getByText('0%')).toBeInTheDocument();
  expect(result.getByText('命中 / 标注：0 / 1')).toBeInTheDocument();
  expect(result.getByText('100%')).toBeInTheDocument();
});

it('counts equivalent spellings once, keeps the first spelling and preserves missing candidates', async () => {
  const api = vi.mocked(analyzeSubfieldSql);
  api.mockResolvedValueOnce({ pruning: {
    entries: [
      { ...target, path: '$["a"]["b"]', status: 'KEEP' },
      { ...target, path: '$.a.b', status: 'KEEP' },
      { ...target, path: '$.a.b', status: 'KEEP' },
      { ...target, path: '$["a.b"]', status: 'KEEP' },
      { ...target, path: '$.a::json.b', status: 'KEEP' },
      { ...target, path: '$.a[0]', status: 'KEEP' },
      { ...target, path: '$.a["0"]', status: 'KEEP' },
    ],
    targets: [{ ...target, candidate_count: 7 }],
  } });
  api.mockResolvedValueOnce({ pruning: {
    entries: [{ ...target, path: '$["a"]["b"]', status: 'KEEP' }],
    targets: [{ ...target, candidate_count: 1 }],
  } });
  render(<RequiredSubfieldsPage />);
  fireEvent.change(screen.getByLabelText('待判定亚字段（选填）'), { target: { value: 'a.b' } });
  submit();
  expect(await screen.findByText('不可剪')).toBeInTheDocument();
  const list = within(screen.getByRole('list'));
  expect(list.getAllByRole('listitem')).toHaveLength(5);
  expect(list.getByText('$["a"]["b"]')).toBeInTheDocument();
  expect(list.queryByText('$.a.b')).not.toBeInTheDocument();
  expect(screen.getByText('5 / 6')).toBeInTheDocument();
  expect(screen.getByText('83.3%')).toBeInTheDocument();
  expect(screen.queryByText(/待核对路径/)).not.toBeInTheDocument();
  expect(api).toHaveBeenCalledTimes(2);
});

it('separates unresolved entries, merges evidence and checks conflicting aliases conservatively', async () => {
  const api = vi.mocked(analyzeSubfieldSql);
  const conflict = [
    { ...target, path: '$.x', status: 'KEEP', evidence: [{ line: 7 }] },
    { ...target, path: '$["x"]', status: 'PRUNE', evidence: [{ line: 3 }] },
  ];
  api.mockResolvedValueOnce({ pruning: {
    entries: [
      ...conflict,
      { ...target, path: '$.b', status: 'UNKNOWN', reason: '需核对函数', evidence: [{ line: 4 }, { line: 4 }, { line: -2 }] },
      { ...target, path: '$["b"]', status: 'UNKNOWN', reason: '需核对函数', evidence: [{ line: 6 }] },
      { ...target, path: '$.ok', status: 'KEEP' },
      { ...target, column: 'other', path: '$.ok', status: 'UNKNOWN', reason: '另一列' },
    ],
    targets: [{ ...target, candidate_count: 5 }],
  } });
  api.mockResolvedValueOnce({ pruning: { entries: conflict, targets: [{ ...target, candidate_count: 2 }] } });
  render(<RequiredSubfieldsPage />);
  fireEvent.change(screen.getByLabelText('待判定亚字段（选填）'), { target: { value: '$.x' } });
  submit();
  expect(await screen.findByText('不确定')).toBeInTheDocument();
  const region = screen.getByRole('region', { name: '不可剪的亚字段' });
  expect(within(region).getByText('1 / 3')).toBeInTheDocument();
  expect(within(region).queryByText('$.b')).not.toBeInTheDocument();
  const summary = screen.getByText('待核对路径（2）');
  expect(region).not.toContainElement(summary);
  fireEvent.click(summary);
  expect(screen.getByText('需核对函数')).toBeVisible();
  expect(screen.getByText('SQL 第 4、6 行')).toBeVisible();
  expect(screen.queryByText('另一列')).not.toBeInTheDocument();
  const writeText = vi.fn().mockResolvedValue(undefined);
  const saved = Object.getOwnPropertyDescriptor(navigator, 'clipboard');
  Object.defineProperty(navigator, 'clipboard', { value: { writeText }, configurable: true });
  try {
    fireEvent.click(screen.getByRole('button', { name: '复制结果' }));
    expect(await screen.findByText('已复制')).toBeInTheDocument();
    expect(JSON.parse(writeText.mock.calls[0][0])).toMatchObject({
      required_subfields: ['$.ok'],
      pending_subfields: [
        { path: '$.x', reason: expect.stringContaining('冲突'), lines: [3, 7] },
        { path: '$.b', reason: '需核对函数', lines: [4, 6] },
      ],
      path_check: { path: '$.x', status: 'UNKNOWN' },
    });
  } finally {
    if (saved) Object.defineProperty(navigator, 'clipboard', saved);
    else Reflect.deleteProperty(navigator, 'clipboard');
  }
});
