import { request } from './api.js';
document.getElementById('refresh-runs')?.addEventListener('click', async (event) => {
  const button = event.currentTarget;
  const url = new URL(button.dataset.url, window.location.origin);
  url.searchParams.set('ai_offset', button.dataset.aiOffset);
  url.searchParams.set('ai_limit', button.dataset.aiLimit);
  url.searchParams.set('rule_offset', button.dataset.ruleOffset);
  url.searchParams.set('rule_limit', button.dataset.ruleLimit);
  url.searchParams.set('generation_offset', button.dataset.generationOffset);
  url.searchParams.set('generation_limit', button.dataset.generationLimit);
  const result = await request(url);
  if (!result) return;
  // Keep each independently paginated list in place; change only visible statuses.
  document.querySelectorAll('[data-run-id]').forEach((badge) => {
    const run = result[badge.dataset.runKind]?.find(
      (row) => row.id === Number(badge.dataset.runId),
    );
    if (run) {
      badge.textContent = run.status;
      badge.className = `badge text-bg-${run.status === 'Completed' ? 'success' : run.status === 'Failed' ? 'danger' : 'warning'}`;
    }
  });
});
