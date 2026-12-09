export function table(headers) {
  const grid = document.createElement('table');
  const head = grid.createTHead().insertRow();
  for (const label of headers) {
    const cell = document.createElement('th');
    cell.textContent = label;
    cell.scope = 'col';
    head.append(cell);
  }
  return grid;
}

export function addCells(row, values) {
  for (const value of values) {
    const cell = row.insertCell();
    cell.append(value instanceof Node ? value : String(value ?? '—'));
  }
}
