(() => {
  const field = document.getElementById('history-filter');
  const status = document.getElementById('history-count');
  const rows = [...document.querySelectorAll('.history-list details')].map(row => ({
    row, text: row.querySelector('summary span:nth-child(2)').textContent.toLowerCase()
  }));
  field.addEventListener('input', () => {
    const term = field.value.trim().toLowerCase();
    const id = term.replace(/^#/, '');
    let count = 0;
    for (const item of rows) {
      item.row.hidden = item.row.dataset.id !== id && !item.text.includes(term);
      if (!item.row.hidden) count++;
    }
    status.textContent = term ? `Showing ${count} of ${rows.length} searches` : '';
  });
})();
