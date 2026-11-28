(() => {
  'use strict';
  const steps = document.getElementById('setup-steps');
  if (!steps) return;
  const resolution = new URL(location.href).searchParams.get('connection');
  const outcomes = {
    mismatch:'You signed in to a different Vinted account. Try again with the username shown here.',
    expired:'This sign-in link has expired. Start again from this step.',
    conflict:'That Vinted account is already linked to a Finder account. Check which account you signed in to.',
    cancelled:'You left Vinted before finishing. Use this step when you’re ready.',
    unavailable:'Finder couldn’t confirm your Vinted sign-in. Try again from this step later.'
  };
  let feedback = Object.hasOwn(outcomes, resolution) ? outcomes[resolution] : '';
  function showFeedback(text) {
    feedback = text;
    document.getElementById('vinted-feedback').textContent = text;
  }
  showFeedback(feedback);
  let checking = false;
  let previousFragment;
  let starting = false;
  async function refresh() {
    if (document.hidden || checking || starting || document.getElementById('setup').hidden) return;
    checking = true;
    try {
      const response = await fetch('/setup/steps', {credentials:'same-origin', cache:'no-store'});
      if (response.headers.get('X-Finder-Access') === 'paused') { location.replace('/account/paused'); return; }
      if (response.ok && !response.redirected) {
        const html = (await response.text()).trim();
        if (!starting && html !== previousFragment) {
          previousFragment = html;
          const openHelp = [...steps.querySelectorAll('details[open] summary')].map(el => el.textContent);
          steps.innerHTML = html;
          for (const help of steps.querySelectorAll('details')) {
            help.open = openHelp.includes(help.querySelector('summary').textContent);
          }
          showFeedback(feedback);
        }
      }
    } catch { /* The existing steps remain available offline. */ }
    finally { checking = false; }
  }
  window.addEventListener('focus', refresh);
  window.addEventListener('pageshow', event => {
    if (event.persisted) { showFeedback(''); refresh(); }
  });
  window.addEventListener('hashchange', refresh);
  document.addEventListener('visibilitychange', refresh);
  steps.addEventListener('click', async event => {
    const control = event.target.closest('[data-setup-connect]');
    if (!control || starting) return;
    starting = true;
    control.disabled = true;
    showFeedback('Opening Vinted…');
    try {
      const response = await fetch('/api/connection/start', {
        method:'POST', credentials:'same-origin', headers:{'Content-Type':'application/json',
          'X-CSRF-Token':document.querySelector('meta[name="csrf-token"]').content},
        body:JSON.stringify({reconnect:control.dataset.renew === 'yes'})
      });
      if (response.status === 401) { location.assign('/setup/vinted'); return; }
      if (response.headers.get('X-Finder-Access') === 'paused') { location.assign('/account/paused'); return; }
      const data = await response.json();
      if (!response.ok) throw new Error(data.error || 'The connection could not start.');
      location.assign(data.authorization_url);
    } catch (error) { showFeedback(error.message || 'Finder couldn’t open Vinted. Try again.'); }
    finally { starting = false; control.disabled = false; }
  });

  const fields = [...document.querySelectorAll('details[data-filter]')];
  const scopes = JSON.parse(document.getElementById('category-size-groups').textContent);
  const sizes = document.querySelector('details[data-filter="sizes"]');
  const categories = document.querySelector('details[data-filter="categories"]');
  function applicableSizes() {
    const chosen = [...categories.querySelectorAll('input:checked')].map(box => box.value);
    const unrestricted = !chosen.length || chosen.some(value => !Object.hasOwn(scopes, value));
    const groups = new Set(chosen.flatMap(value => scopes[value] || []));
    for (const group of sizes.querySelectorAll('fieldset')) {
      const previouslyChosen = group.querySelector('input:checked') !== null;
      group.hidden = !(unrestricted || groups.has(group.dataset.choiceGroup) || previouslyChosen);
    }
    sizes.querySelector('[data-no-sizes]').hidden = unrestricted || groups.size > 0;
  }
  applicableSizes();
  function update(field) {
    applicableSizes();
    const values = [...field.querySelectorAll('input:checked')].map(input => input.value);
    field.querySelector('summary span').textContent = values.length ? values.join(', ') : 'All ' + field.dataset.filter;
  }
  for (const field of fields) {
    field.addEventListener('change', () => update(field));
    field.querySelector('[data-finish-filter]').addEventListener('click', () => {
      field.open = false;
      field.querySelector('summary').focus();
    });
    field.querySelector('[data-clear-filter]').addEventListener('click', () => {
      for (const input of field.querySelectorAll('input:checked')) input.checked = false;
      update(field);
    });
    field.addEventListener('toggle', () => {
      if (field.open) for (const other of fields) if (other !== field) other.open = false;
    });
    field.addEventListener('keydown', event => {
      if (event.key === 'Escape') { field.open = false; field.querySelector('summary').focus(); }
    });
  }
  document.addEventListener('click', event => {
    for (const field of fields) if (field.open && !field.contains(event.target)) field.open = false;
  });
})();
