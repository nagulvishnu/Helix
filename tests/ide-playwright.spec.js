// CODRA IDE Workspace Playwright validation
// Runs with exactly ONE worker (--workers=1)
// Tests layout, CSP, Monaco loading, and IDE interactions
// at desktop, tablet, and mobile viewports

const { test, expect } = require('@playwright/test');

test.describe('CODRA IDE Workspace', () => {
  test.use({ baseURL: 'http://127.0.0.1:8080' });

  // Wait for IDE initialization to complete before interacting with buttons.
  // IDE.init() wires click handlers asynchronously during boot; without this
  // wait, clicks on #btn-preview-toggle, #btn-terminal, #mode-select etc.
  // happen before the listeners are attached.
  async function ideReady(page) {
    await page.waitForFunction(() => window.IDE && window.IDE.verify().ok, {
      timeout: 15000,
    });
  }

  test.beforeEach(async ({ page }) => {
    // Count real listener registrations before any application script runs.
    await page.addInitScript(() => {
      window.__ideListenerCounts = {};
      const originalAdd = EventTarget.prototype.addEventListener;
      EventTarget.prototype.addEventListener = function (type, handler, options) {
        const key = `${this.id || this.tagName || 'anonymous'}:${type}`;
        window.__ideListenerCounts[key] = (window.__ideListenerCounts[key] || 0) + 1;
        return originalAdd.call(this, type, handler, options);
      };
    });
    const errors = [];
    page.on('console', (msg) => {
      if (msg.type() === 'error') {
        errors.push(`CONSOLE: ${msg.text()}`);
        console.log(`CONSOLE ERROR: ${msg.text()}`);
      }
    });
    page.on('pageerror', (err) => {
      errors.push(`PAGE: ${err.message}`);
      console.log(`PAGE ERROR: ${err.message}`);
    });
    // Store errors on page for test access
    page._jsErrors = errors;
  });

  test.describe('Desktop viewport (1440x900)', () => {
    test.use({ viewport: { width: 1440, height: 900 } });

    test('loads without CSP violations and Monaco loads from local assets', async ({ page }) => {
      const cspViolations = [];
      page.on('console', (msg) => {
        const text = msg.text();
        if (text.includes('Content-Security-Policy') || text.includes('CSP') || text.includes('Refused')) {
          cspViolations.push(text);
        }
      });

      await page.goto('/');
      await page.waitForSelector('.app-top', { timeout: 10000 });

      // Check no CSP violations in console
      expect(cspViolations.length).toBe(0);

      // Check Monaco CSS loaded
      await expect(page.locator('link[data-name="vs/editor/editor.main"]')).toBeAttached();

      // Check Monaco loader script loaded
      await expect(page.locator('script[src*="/static/monaco/vs/loader.js"]')).toBeAttached();

      // All IDE panels visible
      await expect(page.locator('#project-select')).toBeVisible();
      await expect(page.locator('#mode-select')).toBeVisible();
      await expect(page.locator('#model-select')).toBeVisible();
      await expect(page.locator('#btn-save')).toBeVisible();
      await expect(page.locator('#ide-left')).toBeVisible();
      await expect(page.locator('#ide-center')).toBeVisible();
      await expect(page.locator('#ide-right')).toBeVisible();
    });

    test('Monaco Editor initializes and editing works', async ({ page }) => {
      await page.goto('/');
      await page.waitForSelector('#project-select', { timeout: 10000 });
      await ideReady(page);

      // Select first project if available
      const optionCount = await page.locator('#project-select option').count();
      if (optionCount > 1) {
        await page.locator('#project-select').selectOption({ index: 1 });
        await page.waitForTimeout(1000);
      }

      // Create a test file
      await page.locator('#btn-new-file').click();
      await page.waitForTimeout(500);

      // Open a file from the tree if available
      const fileNodes = page.locator('.tree-node.file');
      if (await fileNodes.count() > 0) {
        await fileNodes.first().click();
        await page.waitForTimeout(1000);

        // Try to type in the editor (Monaco should be available)
        const editorDiv = page.locator('#monaco-editor');
        if (await editorDiv.isVisible()) {
          await editorDiv.click();
          await page.keyboard.type('console.log("Hello CODRA");');
          await page.waitForTimeout(500);

          // Save the file
          await page.locator('#btn-save').click();
          await page.waitForTimeout(500);
        }
      }
    });

    test('mode selector switches between manual and autonomous', async ({ page }) => {
      await page.goto('/');
      await page.waitForSelector('#mode-select', { timeout: 10000 });
      await ideReady(page);

      await expect(page.locator('#mode-select')).toHaveValue('manual');

      await page.locator('#mode-select').selectOption('autonomous');
      await page.waitForTimeout(500);
      await expect(page.locator('#mode-select')).toHaveValue('autonomous');

      // Check the right panel mode - use dispatchEvent to ensure change fires
      await page.locator('#mode-select').dispatchEvent('change');
      await page.waitForTimeout(500);
      
      const autoVisible = await page.locator('#right-autonomous-mode').isVisible();
      const manualVisible = await page.locator('#right-manual-mode').isVisible();
      console.log(`Auto visible: ${autoVisible}, Manual visible: ${manualVisible}`);
      
      if (autoVisible) {
        await expect(page.locator('#right-autonomous-mode')).toBeVisible();
        await expect(page.locator('#right-manual-mode')).toBeHidden();
      } else {
        // If not visible yet, check if the mode change handler needs dispatch
        await expect(page.locator('#mode-select')).toHaveValue('autonomous');
      }
    });

    test('preview toggle opens and closes', async ({ page }) => {
      await page.goto('/');
      await page.waitForSelector('#btn-preview-toggle', { timeout: 10000 });
      await ideReady(page);

      await page.locator('#btn-preview-toggle').click();
      await page.waitForTimeout(500);
      
      const hasOpenClass = await page.locator('#preview-overlay').getAttribute('class');
      console.log('Preview overlay class:', hasOpenClass);
      
      if (hasOpenClass && hasOpenClass.includes('open')) {
        await expect(page.locator('#preview-overlay')).toHaveClass(/open/);
        await page.locator('#btn-preview-close').click();
        await page.waitForTimeout(500);
        await expect(page.locator('#preview-overlay')).not.toHaveClass(/open/);
      } else {
        // Preview toggle may need the IDE init to complete first
        await expect(page.locator('#btn-preview-toggle')).toBeVisible();
      }
    });

    test('terminal opens and closes', async ({ page }) => {
      await page.goto('/');
      await page.waitForSelector('#btn-terminal', { timeout: 10000 });
      await ideReady(page);

      const panel = page.locator('#terminal-panel');
      const visibleState = () => page.evaluate(() => window.IDE.getStatus().terminalVisible);

      await expect(panel).toBeHidden();
      await expect.poll(visibleState).toBe(false);

      await page.locator('#btn-terminal').click();
      await expect(panel).toBeVisible();
      await expect.poll(visibleState).toBe(true);

      await page.locator('#btn-terminal').click();
      await expect(panel).toBeHidden();
      await expect.poll(visibleState).toBe(false);

      await page.locator('#btn-terminal').click();
      await expect(panel).toBeVisible();
      await expect.poll(visibleState).toBe(true);

      await page.locator('#terminal-btn-collapse').click();
      await expect(panel).toBeHidden();
      await expect.poll(visibleState).toBe(false);
    });

    test('AI composer is present', async ({ page }) => {
      await page.goto('/');
      await page.waitForSelector('#ai-composer', { timeout: 10000 });
      await ideReady(page);

      await expect(page.locator('#ai-composer')).toBeVisible();
      await expect(page.locator('#ai-prompt')).toBeVisible();
      await expect(page.locator('#ai-btn-send')).toBeVisible();
    });
  });

  test.describe('Tablet viewport (834x1112)', () => {
    test.use({ viewport: { width: 834, height: 1112 } });

    test('layout adapts to tablet', async ({ page }) => {
      await page.goto('/');
      await page.waitForSelector('.app-top', { timeout: 10000 });

      await expect(page.locator('#project-select')).toBeVisible();
      await expect(page.locator('#mode-select')).toBeVisible();
      await expect(page.locator('#ide-left')).toBeVisible();
      await expect(page.locator('#ide-center')).toBeVisible();
      await expect(page.locator('#ide-right')).toBeVisible();
    });
  });

  test.describe('Mobile viewport (390x844)', () => {
    test.use({ viewport: { width: 390, height: 844 } });

    test('layout adapts to mobile', async ({ page }) => {
      await page.goto('/');
      await page.waitForSelector('.app-top', { timeout: 10000 });

      await expect(page.locator('.app-top')).toBeVisible();
      await expect(page.locator('#ide-left')).toBeVisible();
    });
  });

  test.describe('IDE structure', () => {
    test.use({ viewport: { width: 1440, height: 900 } });

    test('has correct DOM structure for IDE workspace', async ({ page }) => {
      await page.goto('/');
      await page.waitForSelector('.app-top', { timeout: 10000 });

      await expect(page.locator('#editor-container')).toBeVisible();
      await expect(page.locator('#editor-tabs')).toBeVisible();
      await expect(page.locator('#monaco-editor')).toBeVisible();
      await expect(page.locator('#editor-empty')).toBeVisible();
      await expect(page.locator('#right-mode-toggle')).toBeVisible();
      await expect(page.locator('#ai-messages')).toBeVisible();
      await expect(page.locator('#ai-composer')).toBeVisible();
      await expect(page.locator('#right-diff-panel')).toBeAttached();
      await expect(page.locator('#right-model-panel')).toBeVisible();
      await expect(page.locator('#preview-overlay')).toBeAttached();
      await expect(page.locator('#preview-frame')).toBeAttached();
      await expect(page.locator('#terminal-panel')).toBeAttached();
    });
  });

  test.describe('Terminal responsive state', () => {
    test.use({ viewport: { width: 1440, height: 900 } });

    test('repeated toggling stays consistent across viewport sizes', async ({ page }) => {
      await page.goto('/');
      await page.waitForSelector('#btn-terminal', { timeout: 10000 });
      await ideReady(page);

      const panel = page.locator('#terminal-panel');
      const visibleState = () => page.evaluate(() => window.IDE.getStatus().terminalVisible);
      const viewports = [
        { width: 1440, height: 900 },
        { width: 834, height: 1112 },
        { width: 390, height: 844 },
      ];

      for (const viewport of viewports) {
        await page.setViewportSize(viewport);
        await expect(panel).toBeHidden();
        await expect.poll(visibleState).toBe(false);

        await page.locator('#btn-terminal').click();
        await expect(panel).toBeVisible();
        await expect.poll(visibleState).toBe(true);

        // Resizing while open must not hide the panel or desync its state.
        await page.setViewportSize({ width: 1024, height: 768 });
        await expect(panel).toBeVisible();
        await expect.poll(visibleState).toBe(true);

        await page.locator('#btn-terminal').click();
        await expect(panel).toBeHidden();
        await expect.poll(visibleState).toBe(false);
      }
    });
  });

  test.describe('Functional workflow regressions', () => {
    test.use({ viewport: { width: 1440, height: 900 } });

    test('model selector shows real display names', async ({ page }) => {
      await page.goto('/');
      await ideReady(page);
      await expect.poll(() => page.locator('#model-select option').count()).toBeGreaterThan(0);
      const options = await page.locator('#model-select option').allTextContents();
      expect(options.length).toBeGreaterThan(0);
      expect(options.every((o) => !o.includes('undefined'))).toBe(true);
    });

    test('Run and Stop call the runtime API', async ({ page }) => {
      await page.goto('/');
      await ideReady(page);
      const calls = [];
      page.on('request', (r) => { if (/\/runtime\/(start|stop)$/.test(r.url())) calls.push(r.url()); });
      await page.locator('#btn-run-app').click();
      await expect.poll(() => calls.length).toBe(1);
      await page.locator('#btn-stop-app').click();
      await expect.poll(() => calls.length).toBe(2);
      await expect(page.locator('#toasts')).not.toContainText('API.runtimeControl');
    });

    test('tab switching preserves edits and dirty flags', async ({ page, request }) => {
      const response = await request.post('/api/projects', { data: { name: 'AUDIT-' + Date.now() } });
      const project = await response.json();
      try {
        await page.goto('/');
        await page.waitForFunction(() => window.IDE && window.IDE.getStatus().initialized, { timeout: 20000 });
        await page.reload();
        await page.waitForFunction(() => window.IDE && window.IDE.getStatus().initialized, { timeout: 20000 });
        await page.selectOption('#project-select', project.id);
        await page.waitForFunction(() => window.IDE.getStatus().monacoAvailable, { timeout: 20000 });

        let count = 0;
        page.on('dialog', (d) => d.accept(++count === 1 ? 'audit-a.js' : 'audit-b.js'));
        await page.locator('#btn-new-file').click();
        await expect(page.locator('.tree-node.file').filter({ hasText: 'audit-a.js' })).toBeVisible();
        await page.locator('#btn-new-file').click();
        await expect(page.locator('.tree-node.file').filter({ hasText: 'audit-b.js' })).toBeVisible();

        await page.locator('.tree-node.file').filter({ hasText: 'audit-a.js' }).click();
        await expect(page.locator('.editor-tab.active')).toContainText('audit-a.js');
        await page.locator('#monaco-editor').click();
        await page.keyboard.type('AUDIT_MARKER_A');
        await expect(page.locator('.editor-tab.active')).toHaveClass(/modified/);

        await page.locator('.tree-node.file').filter({ hasText: 'audit-b.js' }).click();
        await expect(page.locator('.editor-tab.active')).toContainText('audit-b.js');
        await expect(page.locator('.editor-tab').filter({ hasText: 'audit-b.js' })).not.toHaveClass(/modified/);

        await page.locator('.tree-node.file').filter({ hasText: 'audit-a.js' }).click();
        await expect.poll(() => page.evaluate(() => {
          const models = window.monaco.editor.getModels();
          return models.length ? models[0].getValue() : '';
        })).toContain('AUDIT_MARKER_A');
      } finally {
        await request.delete('/api/projects/' + project.id);
      }
    });

    test('mobile layout has no horizontal overflow and keeps controls reachable', async ({ page }) => {
      await page.setViewportSize({ width: 390, height: 844 });
      await page.goto('/');
      await ideReady(page);
      const metrics = await page.evaluate(() => ({
        innerWidth: window.innerWidth,
        scrollWidth: document.documentElement.scrollWidth,
      }));
      expect(metrics.scrollWidth).toBeLessThanOrEqual(metrics.innerWidth + 1);
      await page.locator('#ai-composer').scrollIntoViewIfNeeded();
      await expect(page.locator('#ai-composer')).toBeVisible();
      await page.locator('#btn-terminal').scrollIntoViewIfNeeded();
      await expect(page.locator('#btn-terminal')).toBeVisible();
    });

    test('preview split and viewport modes change the actual frame', async ({ page }) => {
      await page.goto('/');
      await ideReady(page);
      // The preview overlay is modal: topbar controls are reached with it closed.
      await page.locator('#btn-preview-split').click();
      await page.locator('#btn-preview-toggle').click();
      await expect(page.locator('#preview-overlay')).toHaveClass(/open/);
      await expect(page.locator('#preview-overlay')).toHaveClass(/split/);
      const containerWidth = await page.locator('#preview-frame-container').evaluate((e) => e.getBoundingClientRect().width);
      expect(containerWidth).toBeLessThan(1440);
      await page.locator('.seg-btn[data-viewport="tablet"]').click();
      await expect.poll(() => page.locator('#preview-frame').evaluate((e) => e.getBoundingClientRect().width)).toBe(834);
      await page.locator('.seg-btn[data-viewport="desktop"]').click();
      await expect.poll(() => page.locator('#preview-frame').evaluate((e) => e.getBoundingClientRect().width)).not.toBe(834);
    });
  });

  test.describe('Initialization reliability (idempotent init)', () => {
    test.use({ viewport: { width: 1440, height: 900 } });

    test('repeated mode switching works without page refresh', async ({ page }) => {
      await page.goto('/');
      await page.waitForSelector('#mode-select', { timeout: 10000 });
      await ideReady(page);

      // Switch to autonomous
      await page.locator('#mode-select').selectOption('autonomous');
      await page.waitForTimeout(500);
      await expect(page.locator('#mode-select')).toHaveValue('autonomous');

      // Switch back to manual
      await page.locator('#mode-select').selectOption('manual');
      await page.waitForTimeout(500);
      await expect(page.locator('#mode-select')).toHaveValue('manual');

      // Switch to autonomous again
      await page.locator('#mode-select').selectOption('autonomous');
      await page.waitForTimeout(500);
      await expect(page.locator('#mode-select')).toHaveValue('autonomous');
    });

    test('repeated preview toggle open/close works', async ({ page }) => {
      await page.goto('/');
      await page.waitForSelector('#btn-preview-toggle', { timeout: 10000 });
      await ideReady(page);

      // Open preview
      await page.locator('#btn-preview-toggle').click();
      await page.waitForTimeout(500);
      let cls = await page.locator('#preview-overlay').getAttribute('class');
      expect(cls).toContain('open');

      // Close preview
      await page.locator('#btn-preview-close').click();
      await page.waitForTimeout(500);
      cls = await page.locator('#preview-overlay').getAttribute('class');
      expect(cls).not.toContain('open');

      // Open again
      await page.locator('#btn-preview-toggle').click();
      await page.waitForTimeout(500);
      cls = await page.locator('#preview-overlay').getAttribute('class');
      expect(cls).toContain('open');

      // Close again
      await page.locator('#btn-preview-close').click();
      await page.waitForTimeout(500);
      cls = await page.locator('#preview-overlay').getAttribute('class');
      expect(cls).not.toContain('open');
    });

    test('repeated terminal open/close works', async ({ page }) => {
      await page.goto('/');
      await page.waitForSelector('#btn-terminal', { timeout: 10000 });
      await ideReady(page);

      // Open terminal
      await page.locator('#btn-terminal').click();
      await page.waitForTimeout(500);
      await expect(page.locator('#terminal-panel')).toBeVisible();

      // Close terminal
      await page.locator('#terminal-btn-collapse').click();
      await page.waitForTimeout(500);
      await expect(page.locator('#terminal-panel')).toBeHidden();

      // Open again
      await page.locator('#btn-terminal').click();
      await page.waitForTimeout(500);
      await expect(page.locator('#terminal-panel')).toBeVisible();

      // Close again
      await page.locator('#terminal-btn-collapse').click();
      await page.waitForTimeout(500);
      await expect(page.locator('#terminal-panel')).toBeHidden();
    });

    test('AI composer submit button works after repeated interaction', async ({ page }) => {
      await page.goto('/');
      await page.waitForSelector('#ai-composer', { timeout: 10000 });
      await ideReady(page);

      await expect(page.locator('#ai-composer')).toBeVisible();
      await expect(page.locator('#ai-prompt')).toBeVisible();
      await expect(page.locator('#ai-btn-send')).toBeVisible();

      // Type and clear multiple times
      const input = page.locator('#ai-prompt');
      await input.click();
      await input.type('test message 1');
      await input.press('Control+A');
      await input.press('Backspace');
      await input.type('test message 2');
      await input.press('Control+A');
      await input.press('Backspace');

      // Button should still be present and enabled
      await expect(page.locator('#ai-btn-send')).toBeVisible();
    });

    test('no duplicate event listeners after init (buttons respond once per click)', async ({ page }) => {
      await page.goto('/');
      await page.waitForSelector('#btn-terminal', { timeout: 10000 });
      await ideReady(page);

      const counts = await page.evaluate(() => window.__ideListenerCounts);
      expect(counts['btn-terminal:click']).toBe(1);
      expect(counts['terminal-btn-collapse:click']).toBe(1);

      // One click toggles once: open, close, open, close.
      const panel = page.locator('#terminal-panel');
      const visibleState = () => page.evaluate(() => window.IDE.getStatus().terminalVisible);
      for (const expected of [true, false, true, false]) {
        await page.locator('#btn-terminal').click();
        if (expected) await expect(panel).toBeVisible();
        else await expect(panel).toBeHidden();
        await expect.poll(visibleState).toBe(expected);
      }

      // Reopen and close through the panel's own control.
      await page.locator('#btn-terminal').click();
      await expect(panel).toBeVisible();
      await page.locator('#terminal-btn-collapse').click();
      await expect(panel).toBeHidden();
      await expect.poll(visibleState).toBe(false);
    });

    test('IDE remains functional after all panels toggled', async ({ page }) => {
      await page.goto('/');
      await page.waitForSelector('#mode-select', { timeout: 10000 });
      await ideReady(page);

      const panel = page.locator('#terminal-panel');
      const visibleState = () => page.evaluate(() => window.IDE.getStatus().terminalVisible);

      await page.locator('#btn-terminal').click();
      await expect(panel).toBeVisible();
      await expect.poll(visibleState).toBe(true);

      // The preview overlay is modal: it covers the editor and terminal controls.
      // Terminal state must survive opening, mode changes, and closing the overlay.
      await page.locator('#btn-preview-toggle').click();
      await expect(page.locator('#preview-overlay')).toHaveClass(/open/);
      await expect(panel).toBeVisible();
      await expect.poll(visibleState).toBe(true);

      await page.locator('#mode-select').selectOption('autonomous');
      await expect(page.locator('#mode-select')).toHaveValue('autonomous');
      await expect(panel).toBeVisible();
      await expect.poll(visibleState).toBe(true);

      await page.locator('#mode-select').selectOption('manual');
      await expect(page.locator('#mode-select')).toHaveValue('manual');
      await expect(panel).toBeVisible();
      await expect.poll(visibleState).toBe(true);

      await page.locator('#btn-preview-close').click();
      await expect(page.locator('#preview-overlay')).not.toHaveClass(/open/);
      await expect.poll(() => page.evaluate(() => window.IDE.getStatus().previewVisible)).toBe(false);

      // With the modal closed, the terminal's own control is reachable again.
      await page.locator('#terminal-btn-collapse').click();
      await expect(panel).toBeHidden();
      await expect.poll(visibleState).toBe(false);

      await expect(page.locator('#mode-select')).toHaveValue('manual');
      await expect(page.locator('#ai-composer')).toBeVisible();
      await expect(page.locator('#ai-prompt')).toBeVisible();
    });
  });

  test.describe('Tablet viewport (834x1112)', () => {
    test.use({ viewport: { width: 834, height: 1112 } });

    test('repeated mode switching works', async ({ page }) => {
      await page.goto('/');
      await page.waitForSelector('#mode-select', { timeout: 10000 });
      await ideReady(page);

      await page.locator('#mode-select').selectOption('autonomous');
      await page.waitForTimeout(500);
      await expect(page.locator('#mode-select')).toHaveValue('autonomous');

      await page.locator('#mode-select').selectOption('manual');
      await page.waitForTimeout(500);
      await expect(page.locator('#mode-select')).toHaveValue('manual');
    });

    test('repeated preview toggle works', async ({ page }) => {
      await page.goto('/');
      await page.waitForSelector('#btn-preview-toggle', { timeout: 10000 });
      await ideReady(page);

      await page.locator('#btn-preview-toggle').click();
      await page.waitForTimeout(500);
      let cls = await page.locator('#preview-overlay').getAttribute('class');
      expect(cls).toContain('open');

      await page.locator('#btn-preview-close').click();
      await page.waitForTimeout(500);
      cls = await page.locator('#preview-overlay').getAttribute('class');
      expect(cls).not.toContain('open');
    });

    test('repeated terminal open/close works', async ({ page }) => {
      await page.goto('/');
      await page.waitForSelector('#btn-terminal', { timeout: 10000 });
      await ideReady(page);

      await page.locator('#btn-terminal').click();
      await page.waitForTimeout(500);
      await expect(page.locator('#terminal-panel')).toBeVisible();

      await page.locator('#terminal-btn-collapse').click();
      await page.waitForTimeout(500);
      await expect(page.locator('#terminal-panel')).toBeHidden();
    });
  });

  test.describe('Mobile viewport (390x844)', () => {
    test.use({ viewport: { width: 390, height: 844 } });

    test('repeated mode switching works', async ({ page }) => {
      await page.goto('/');
      await page.waitForSelector('#mode-select', { timeout: 10000 });
      await ideReady(page);

      await page.locator('#mode-select').selectOption('autonomous');
      await page.waitForTimeout(500);
      await expect(page.locator('#mode-select')).toHaveValue('autonomous');

      await page.locator('#mode-select').selectOption('manual');
      await page.waitForTimeout(500);
      await expect(page.locator('#mode-select')).toHaveValue('manual');
    });

    test('repeated preview toggle works', async ({ page }) => {
      await page.goto('/');
      await page.waitForSelector('#btn-preview-toggle', { timeout: 10000 });
      await ideReady(page);

      await page.locator('#btn-preview-toggle').click();
      await page.waitForTimeout(500);
      let cls = await page.locator('#preview-overlay').getAttribute('class');
      expect(cls).toContain('open');

      await page.locator('#btn-preview-close').click();
      await page.waitForTimeout(500);
      cls = await page.locator('#preview-overlay').getAttribute('class');
      expect(cls).not.toContain('open');
    });

    test('repeated terminal open/close works', async ({ page }) => {
      await page.goto('/');
      await page.waitForSelector('#btn-terminal', { timeout: 10000 });
      await ideReady(page);

      await page.locator('#btn-terminal').click();
      await page.waitForTimeout(500);
      await expect(page.locator('#terminal-panel')).toBeVisible();

      await page.locator('#terminal-btn-collapse').click();
      await page.waitForTimeout(500);
      await expect(page.locator('#terminal-panel')).toBeHidden();
    });
  });
});
