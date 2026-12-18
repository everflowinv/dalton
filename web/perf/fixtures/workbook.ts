/**
 * A deterministic workbook for the Excel preview scenario, built in the test
 * process with exceljs (already a web dependency, the same library the viewer
 * parses with: web/src/pages/ChatAgent/components/viewers/excel/parse.ts).
 *
 * Mixes what readCell formats differently: text, numbers under a number
 * format, dates, percentages and formulas with a cached result (the viewer
 * shows the cached value; an uncached formula draws as "not calculated").
 * The viewer previews at most MAX_PREVIEW_ROWS (500) rows and 200 columns,
 * but exceljs loads the whole sheet first, so `rows` beyond 500 still costs
 * parse time.
 */
import ExcelJS from 'exceljs';

const TICKERS = ['NVDA', 'AAPL', 'MSFT', 'AMZN', 'TSLA', 'META', 'GOOGL', 'AMD', 'TSM', 'AVGO'];

export async function buildWorkbook(rows = 2000, cols = 20): Promise<Buffer> {
  const wb = new ExcelJS.Workbook();
  const ws = wb.addWorksheet('Prices');
  const header = ['Ticker', 'Date', 'Close', 'Volume', 'Return', ...Array.from({ length: Math.max(0, cols - 6) }, (_, i) => `Factor ${i + 1}`), 'Signal'];
  ws.addRow(header);
  ws.getRow(1).font = { bold: true };
  ws.columns.forEach((col, i) => { col.width = i === 0 ? 14 : 12; });
  const day0 = Date.UTC(2019, 0, 2);
  for (let r = 0; r < rows; r++) {
    const close = 100 + ((r * 7919) % 5000) / 37;
    const values: (string | number | Date | ExcelJS.CellFormulaValue)[] = [
      `${TICKERS[r % TICKERS.length]} long description ${r + 1}`,
      new Date(day0 + r * 86_400_000),
      close,
      ((r * 104729) % 9_000_000) + 100_000,
      (((r * 31) % 200) - 100) / 1000,
    ];
    for (let f = 0; f < cols - 6; f++) values.push(((r + 1) * (f + 3) * 2654435761 % 10_000) / 100);
    const excelRow = r + 2;
    values.push({ formula: `C${excelRow}*E${excelRow}`, result: close * ((((r * 31) % 200) - 100) / 1000) });
    ws.addRow(values);
  }
  ws.getColumn(2).numFmt = 'yyyy-mm-dd';
  ws.getColumn(3).numFmt = '#,##0.00';
  ws.getColumn(4).numFmt = '#,##0';
  ws.getColumn(5).numFmt = '0.00%';
  const out = await wb.xlsx.writeBuffer();
  return Buffer.from(out as ArrayBuffer);
}
