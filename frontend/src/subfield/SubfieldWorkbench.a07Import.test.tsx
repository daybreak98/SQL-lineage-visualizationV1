import { fireEvent, render, screen, within } from '@testing-library/react';
import { expect, it, vi } from 'vitest';
import { analyzeSubfieldSql } from '../api/client';
import type { Position } from './contract';
import type { createSQLPositionIndex } from './sqlPositionIndex';
import fixture from './a07Import.fixture.json';
import SubfieldWorkbench from './SubfieldWorkbench';

vi.mock('../api/client', () => ({ analyzeSubfieldSql: vi.fn() }));
vi.mock('./SubfieldEditor', () => ({ default: ({ sql, setSql, locate, positionIndex }: {
  sql: string; setSql: (sql: string) => void; locate: Position | null;
  positionIndex: ReturnType<typeof createSQLPositionIndex> | null;
}) => <><textarea aria-label="输入 SQL" value={sql} onChange={event => setSql(event.target.value)} />
  {locate && <output data-testid="a07-anchor">{positionIndex?.excerpt(locate)?.match}</output>}</> }));

it('keeps the template on cancel and only analyzes the confirmed rendered file', async () => {
  const mock = vi.mocked(analyzeSubfieldSql)
    .mockResolvedValueOnce(fixture.template.response).mockResolvedValueOnce(fixture.rendered.response);
  render(<SubfieldWorkbench />);
  const submit = () => fireEvent.click(screen.getByRole('button', { name: '分析 SQL' }));
  fireEvent.click(screen.getByRole('button', { name: '编辑 SQL 原文' }));
  fireEvent.change(await screen.findByRole('textbox', { name: '输入 SQL' }), { target: { value: fixture.template.sql } });
  submit();
  const panel = within(await screen.findByRole('region', { name: '需提供已渲染 SQL' }));
  const fileInput = screen.getByLabelText('选择 SQL 文件', { selector: 'input' });
  const pick = vi.spyOn(fileInput, 'click').mockImplementation(() => {});
  const open = () => fireEvent.click(panel.getByRole('button', { name: '打开已渲染 SQL' }));
  expect(panel.getByRole('button', { name: '打开已渲染 SQL' })).toHaveClass('btn-primary');
  open();
  expect(pick).toHaveBeenCalledTimes(1);
  fireEvent.change(fileInput, { target: { files: [] } });
  expect(screen.getByRole('region', { name: '需提供已渲染 SQL' })).toBeVisible();
  const choose = () => fireEvent.change(fileInput, {
    target: { files: [new File([fixture.rendered.sql], 'rendered.sql', { type: 'text/plain' })] },
  });
  open(); choose();
  fireEvent.click(await screen.findByRole('button', { name: '取消打开' }));
  expect(screen.getByRole('region', { name: '需提供已渲染 SQL' })).toBeVisible();
  expect(mock).toHaveBeenCalledTimes(1);
  open(); choose();
  fireEvent.click(await screen.findByRole('button', { name: '替换当前 SQL 草稿' }));
  expect(await screen.findByRole('textbox', { name: '输入 SQL' })).toHaveValue(fixture.rendered.sql);
  expect(screen.queryByRole('region', { name: '需提供已渲染 SQL' })).not.toBeInTheDocument();
  expect(mock).toHaveBeenCalledTimes(1);
  submit();
  expect(await screen.findByText(/未核验与原模板的对应关系/)).toBeVisible();
  expect(mock.mock.lastCall?.[0]).toEqual({ sql: fixture.rendered.sql, dialect: 'spark' });
  fireEvent.click(await screen.findByRole('button', { name: '定位读取证据' }));
  expect(await screen.findByTestId('a07-anchor')).toHaveTextContent(/^'\$\.primary'$/);
  expect(screen.queryByRole('button', { name: /定位.*原模板/ })).not.toBeInTheDocument();
});
