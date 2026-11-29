import { fireEvent, render, screen, within } from '@testing-library/react';
import { expect, it, vi } from 'vitest';
import { analyzeSubfieldSql } from '../api/client';
import type { Position } from './contract';
import type { createSQLPositionIndex } from './sqlPositionIndex';
import fixture from './etlWriteScope.fixture.json';
import SubfieldWorkbench from './SubfieldWorkbench';

vi.mock('../api/client', () => ({ analyzeSubfieldSql: vi.fn() }));
vi.mock('./SubfieldEditor', () => ({ default: ({ sql, setSql, locate, positionIndex }: {
  sql: string; setSql: (sql: string) => void; locate: Position | null;
  positionIndex: ReturnType<typeof createSQLPositionIndex> | null;
}) => <><textarea aria-label="输入 SQL" value={sql} onChange={event => setSql(event.target.value)} />
  {locate && <output data-testid="etl-anchor" data-start={locate.start}>{positionIndex?.excerpt(locate)?.match}</output>}</> }));

it('uses the default receipt, keeps same-table writes separate, and locates the first write control gap', async () => {
  const { etl_write_scope: _writeScope, ...ordinary } = fixture.response;
  const mock = vi.mocked(analyzeSubfieldSql).mockResolvedValueOnce(fixture.response)
    .mockResolvedValueOnce(ordinary);
  render(<SubfieldWorkbench />);
  fireEvent.click(screen.getByRole('button', { name: '编辑 SQL 原文' }));
  fireEvent.change(await screen.findByRole('textbox', { name: '输入 SQL' }), { target: { value: fixture.request.sql } });
  const analyze = () => fireEvent.click(screen.getByRole('button', { name: '分析 SQL' }));
  analyze();
  const panel = within(await screen.findByRole('region', { name: '完整 ETL 写入范围' }));
  expect(mock.mock.calls[0][0]).toEqual(fixture.request);
  const first = within(panel.getByRole('article', { name: /第 1 条语句.*demo\.sink/ }));
  const next = within(panel.getByRole('article', { name: /第 2 条语句.*demo\.sink/ }));
  expect(first.getByText(/tier.*取值：静态范围已确认/)).toBeVisible();
  expect(first.getByText('选行：待确认')).toBeVisible();
  expect(next.getByText('选行：静态范围已确认')).toBeVisible();
  fireEvent.click(first.getByRole('button', { name: '定位选行缺口' }));
  const anchor = await screen.findByTestId('etl-anchor');
  expect(anchor).toHaveTextContent(/^get_json_object$/);
  expect(anchor).toHaveAttribute('data-start', String(fixture.response.etl_write_scope.writes[0].control.gaps[0].position.start));
  analyze();
  await screen.findByRole('region', { name: '本次核查结论' });
  expect(screen.queryByRole('region', { name: '完整 ETL 写入范围' })).not.toBeInTheDocument();
});
