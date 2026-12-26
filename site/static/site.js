const trace = document.querySelector('#trace');
if (trace) {
  const controls = trace.querySelector('.switch');
  controls.hidden = false;
  controls.addEventListener('click', event => {
    const mode = event.target.dataset.mode;
    if (!mode) return;
    trace.dataset.mode = mode;
    for (const button of controls.querySelectorAll('button')) {
      button.setAttribute('aria-pressed', button.dataset.mode === mode);
    }
  });
}

if (navigator.clipboard) {
  for (const block of document.querySelectorAll('pre > code')) {
    const button = document.createElement('button');
    button.className = 'copy';
    button.textContent = 'Copy';
    button.onclick = async () => {
      try {
        await navigator.clipboard.writeText(block.textContent);
        button.textContent = 'Copied';
      } catch {
        button.textContent = 'Select manually';
      }
      setTimeout(() => button.textContent = 'Copy', 2000);
    };
    block.parentNode.before(button);
  }
}

const search = document.querySelector('.search');
if (search) {
  const browse = document.querySelector('.browse');
  const mobile = matchMedia('(max-width: 850px)');
  const syncMenu = () => browse.open = !mobile.matches;
  mobile.addEventListener('change', syncMenu);
  syncMenu();
  const input = search.querySelector('input');
  const results = document.querySelector('#results');
  let index;
  search.hidden = false;

  function showMatches() {
    const query = input.value.trim().toLowerCase();
    results.hidden = !query;
    results.replaceChildren();
    if (!query) return;
    if (!index) {
      results.textContent = 'Loading…';
      return;
    }
    const matches = index.filter(row => row.body.includes(query) || row.name.includes(query))
      .sort((a, b) => Number(b.name.includes(query)) - Number(a.name.includes(query)));
    for (const row of matches) {
      const link = document.createElement('a');
      link.href = row.url;
      link.textContent = row.title;
      const detail = document.createElement('small');
      const start = Math.max(0, row.body.indexOf(query) - 36);
      detail.textContent = row.text.slice(start, start + 104) + '…';
      link.append(detail);
      results.append(link);
    }
    if (!matches.length) results.textContent = 'No matching pages.';
  }

  input.addEventListener('input', showMatches);
  input.addEventListener('focus', async () => {
    if (index) return showMatches();
    try {
      const response = await fetch(input.dataset.index);
      if (!response.ok) throw new Error();
      index = (await response.json()).map(row => ({
        ...row, name: row.title.toLowerCase(), body: row.text.toLowerCase()
      }));
      showMatches();
    } catch {
      results.hidden = false;
      results.textContent = 'Search unavailable. Browse the topics below.';
    }
  });
  search.addEventListener('keydown', event => {
    if (event.key === 'Escape') {
      input.value = '';
      input.focus();
      results.hidden = true;
    }
  });
  document.addEventListener('click', event => {
    if (!search.contains(event.target)) results.hidden = true;
  });
}
