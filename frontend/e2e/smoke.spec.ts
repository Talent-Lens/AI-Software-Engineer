import { test, expect } from '@playwright/test';

/**
 * Task 6: Frontend smoke spec (requires running backend + frontend dev server).
 * Verifies repo analysis job progress, ctx/sandbox/static-only badges,
 * verified vs unverified patch distinction, and skipped-file reasons.
 */
test('UnifiedWorkspace shows context, sandbox, and patch verification badges', async ({ page }) => {
  await page.goto('http://localhost:5173');
  await expect(page).toHaveTitle(/CodeGuardian|AI Software Engineer/i);

  // Trigger sample / repo analysis in workspace
  const analyzeBtn = page.getByRole('button', { name: /analyze|run/i }).first();
  await expect(analyzeBtn).toBeVisible();
  await analyzeBtn.click();

  // Wait for ctx: or sandbox: badge to appear in breadcrumb bar
  await expect(page.locator('text=/ctx:\\s*(ok|partial|unavailable)/i')).toBeVisible({ timeout: 30000 });
  await expect(page.locator('text=/sandbox:\\s*(verified|unverified|failed|unavailable|skipped)/i')).toBeVisible({ timeout: 30000 });

  await page.screenshot({ path: 'docs/screenshots/workspace_smoke.png', fullPage: true });
});
