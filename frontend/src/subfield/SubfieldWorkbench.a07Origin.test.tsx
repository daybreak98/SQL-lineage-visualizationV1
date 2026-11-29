import { act, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { expect, it, vi } from 'vitest';
import { analyzeSubfieldSql } from '../api/client';
import type { Position } from './contract';
import { createSQLPositionIndex } from './sqlPositionIndex';
import fixture from './a07Origin.fixture.json';
import SubfieldWorkbench from './SubfieldWorkbench';

vi.mock('../api/client', () => ({ analyzeSubfieldSql: vi.fn() }));
vi.mock('./SubfieldEditor', () => ({ default: ({ sql, setSql, locate, positionIndex, readOnly }: {
  sql: string; setSql: (sql: string) => void; locate: Position | null; readOnly?: boolean;
  positionIndex: ReturnType<typeof createSQLPositionIndex> | null;
}) => <><textarea aria-label={readOnly ? '原模板 SQL' : '输入 SQL'} value={sql} readOnly={readOnly}
    onChange={event => setSql(event.target.value)} />
  {locate && <output data-testid={readOnly ? 'original-anchor' : 'rendered-anchor'}>
    {positionIndex?.excerpt(locate)?.match}</output>}</> }));

it('opens a verified original occurrence from the real author receipt and withdraws it without losing rendered SQL', async () => {
  const accepted = fixture.body;
  const {
    template_render_receipt: _receipt,
    ...facts
  } = accepted;
  const mock = vi.mocked(analyzeSubfieldSql).mockResolvedValueOnce(accepted).mockResolvedValueOnce(facts);
  render(<SubfieldWorkbench />);
  fireEvent.click(screen.getByRole('button', { name: '编辑 SQL 原文' }));
  fireEvent.change(await screen.findByRole('textbox', { name: '输入 SQL' }), { target: { value: fixture.request.sql } });
  const context = fixture.request.template_render_context;
  fireEvent.change(screen.getByLabelText('选择渲染回执包'), {
    target: { files: [new File([JSON.stringify(context)], 'receipt.json', { type: 'application/json' })] },
  });
  await screen.findByText(/已关联回执包/);
  const analyze = () => fireEvent.click(screen.getByRole('button', { name: '分析 SQL' }));
  analyze();
  const view = await screen.findByRole('button', { name: /查看原模板/ });
  expect(mock.mock.calls[0][0]).toEqual(fixture.request);
  fireEvent.click(view);
  const original = within(await screen.findByRole('region', { name: '原模板（只读）' }));
  expect(await original.findByRole('textbox', { name: '原模板 SQL' })).toHaveValue(context.original_sql);
  expect(original.getByTestId('original-anchor')).toHaveTextContent(/^'\$\.open'$/);
  const hash = await crypto.subtle.digest('SHA-256', new TextEncoder().encode(fixture.request.sql));
  let finishHash!: (value: ArrayBuffer) => void;
  const delayedHash = new Promise<ArrayBuffer>(resolve => { finishHash = resolve; });
  const digest = vi.spyOn(crypto.subtle, 'digest').mockReturnValueOnce(delayedHash);
  const blobUrl = vi.fn(() => 'blob:blocked-template');
  const click = vi.spyOn(HTMLAnchorElement.prototype, 'click').mockImplementation(() => {});
  vi.stubGlobal('URL', new Proxy(URL, { get(target, key, receiver) {
    if (key === 'createObjectURL') return blobUrl;
    if (key === 'revokeObjectURL') return () => {};
    return Reflect.get(target, key, receiver);
  } }));
  try {
    fireEvent.click(screen.getByText('分析来源与证据下载'));
    fireEvent.click(screen.getByRole('button', { name: '下载证据（JSON）' }));
    await waitFor(() => expect(digest).toHaveBeenCalledTimes(1));
    fireEvent.click(screen.getByRole('button', { name: '撤回渲染回执' }));
    await act(async () => finishHash(hash));
    expect(blobUrl).not.toHaveBeenCalled();
    expect(click).not.toHaveBeenCalled();
  } finally {
    vi.unstubAllGlobals(); digest.mockRestore(); click.mockRestore();
  }
  expect(screen.queryByRole('button', { name: /查看原模板/ })).not.toBeInTheDocument();
  expect(screen.queryByRole('region', { name: '原模板（只读）' })).not.toBeInTheDocument();
  fireEvent.click(screen.getByRole('button', { name: '定位读取证据' }));
  expect(await screen.findByTestId('rendered-anchor')).toHaveTextContent(/^'\$\.open'$/);
  analyze();
  await screen.findByRole('button', { name: '定位读取证据' });
  expect(mock.mock.lastCall?.[0]).toEqual({ sql: fixture.request.sql, dialect: 'spark' });
  expect(screen.queryByRole('button', { name: /查看原模板/ })).not.toBeInTheDocument();

  const mixed = createSQLPositionIndex('-- 😀\r\nSELECT 1');
  expect(mixed.editorPosition(4)).toEqual({ lineNumber: 1, column: 6 });
  expect(mixed.editorPosition(6)).toEqual({ lineNumber: 2, column: 1 });
});
