/** XR's real browser plugin replaces the in-box home branding and saves live appearance choices. */
import { cp, mkdir, mkdtemp, rm, writeFile } from 'node:fs/promises'
import { tmpdir } from 'node:os'
import { join } from 'node:path'
import { fileURLToPath } from 'node:url'
import { chromium, type Browser } from 'playwright'
import { expect, it, onTestFinished } from 'vitest'
import { launchWebScaffold, type WebScaffold } from './scaffold.ts'
import { connectFreshWorkspace, newEnglishPage } from './support.ts'

const xrBrand = fileURLToPath(new URL('../../../contrib/xr-agent-plugin/packages/xr-brand/', import.meta.url))
const artifacts = fileURLToPath(new URL('../../../.artifacts/xr-brand/', import.meta.url))

it('replaces the whale, configures the home through Plugins and keeps the draft controls usable', async () => {
  const dir = await mkdtemp(join(tmpdir(), 'xr-brand-web-'))
  const resources: { scaffold?: WebScaffold; browser?: Browser } = {}
  onTestFinished(async () => {
    try { await resources.browser?.close() } finally {
      try { await resources.scaffold?.close() } finally { await rm(dir, { force: true, recursive: true }) }
    }
  })
  const bundled = join(dir, 'node_modules', '@x2robot', 'xr-brand')
  await mkdir(join(dir, 'node_modules', '@x2robot'), { recursive: true })
  await cp(xrBrand, bundled, { recursive: true })
  await writeFile(join(dir, 'package.json'), JSON.stringify({
    name: '@x2robot/xr-app', version: '1.0.0', dependencies: { '@x2robot/xr-brand': '*' },
    dsh: { bundle: { patch: './cordis.patch.yml' } },
  }))
  await writeFile(join(dir, 'cordis.patch.yml'), '- insert:\n    - id: xr-brand\n      name: "@x2robot/xr-brand"\n')
  const scaffold = await launchWebScaffold({ publicMount: { prefix: '/xxrh/' }, profile: { packages: [{ dir, enabled: true }] } })
  resources.scaffold = scaffold
  const browser = await chromium.launch()
  resources.browser = browser
  const page = await newEnglishPage(browser)
  await page.goto(scaffold.authenticatedUrl)
  await connectFreshWorkspace(page, scaffold.workspaceCwd)
  const headline = page.locator('[data-xr-hero-headline]')
  const badge = page.locator('[data-xr-hero-badge]')
  const robot = page.locator('[data-xr-home-robot]')
  const official = page.locator('[data-home-whale]')
  const composer = page.locator('[data-composer-input]')
  const liveAnimations = () => robot.evaluate(el => el.getAnimations().filter(animation => animation.playState === 'running').length)
  await expect.poll(() => headline.textContent()).toBe('Make the world a dependent variable')
  expect(await badge.textContent()).toBe('Preview')
  expect(await official.count()).toBe(0)
  await expect.poll(() => robot.evaluate((img: HTMLImageElement) => img.naturalWidth)).toBeGreaterThan(0)
  const imagePath = await robot.evaluate((img: HTMLImageElement) => new URL(img.src).pathname)
  expect(imagePath).toMatch(/^\/xxrh\/plugins\/@x2robot\/xr-brand\/assets\/home-robot-[a-f0-9]{12}\.webp$/i)
  expect(await robot.evaluate(el => getComputedStyle(el).opacity)).toBe('0.13')
  expect(await robot.evaluate(el => getComputedStyle(el).pointerEvents)).toBe('none')
  const card = (await page.locator('[data-composer-card]').boundingBox())!
  const surface = (await page.locator('[data-conversation-content]').boundingBox())!
  const blank = { x: surface.x + 12, y: card.y + card.height / 2 }
  await composer.fill('Draft stays here')
  await composer.click()
  expect(await liveAnimations()).toBe(0)
  await page.mouse.click(blank.x, blank.y)
  await expect.poll(liveAnimations).toBe(1)
  expect(await composer.innerText()).toBe('Draft stays here')
  await page.emulateMedia({ reducedMotion: 'reduce' })
  await expect.poll(liveAnimations).toBe(0)
  await page.mouse.click(blank.x, blank.y)
  expect(await liveAnimations()).toBe(0)
  await page.emulateMedia({ reducedMotion: 'no-preference' })

  await mkdir(artifacts, { recursive: true })
  const capture = await mkdtemp(join(artifacts, 'run-'))
  await composer.fill('')
  await page.screenshot({ path: join(capture, 'home.png'), animations: 'disabled' })
  const settings = scaffold.ctx.get('settings')!
  await settings.update('ui-theme', { preference: 'dark' })
  await expect.poll(() => page.locator('body').getAttribute('data-ds-dark-theme')).toBe('')
  await settings.update('xr-brand', { heroHeadline: 'A longer headline for the narrow XR Conversation home' })
  await expect.poll(() => headline.textContent()).toBe('A longer headline for the narrow XR Conversation home')
  const desktop = page.viewportSize()!
  await page.setViewportSize({ width: 390, height: 740 })
  const drawer = page.locator('[data-sidebar-drawer]')
  await drawer.waitFor({ state: 'attached' })
  if (await drawer.getAttribute('data-sidebar-collapsed') !== 'true') {
    await drawer.getByRole('button', { name: 'Collapse sidebar', exact: true }).click()
  }
  await expect.poll(() => drawer.getAttribute('data-sidebar-collapsed')).toBe('true')
  const heading = (await headline.boundingBox())!
  expect(heading.x).toBeGreaterThanOrEqual(0)
  expect(heading.x + heading.width).toBeLessThanOrEqual(390)
  await page.screenshot({ path: join(capture, 'home-narrow-dark.png'), animations: 'disabled' })
  await page.setViewportSize(desktop)
  await settings.update('ui-theme', { preference: 'light' })
  await expect.poll(() => page.locator('body').getAttribute('data-ds-dark-theme')).toBeNull()

  await page.getByRole('button', { name: 'Plugins', exact: true }).click()
  const bundle = page.locator('[data-plugin-package="@x2robot/xr-app"]')
  await bundle.getByRole('button', { name: /^View / }).click()
  await page.locator('[data-plugin-detail="@x2robot/xr-app"]').getByRole('button', { name: /^Configure XR settings$/ }).click()
  const row = page.locator('[data-plugin-row-detail="@x2robot/xr-app#xr-brand"]')
  await row.locator('#xrcf-heroHeadline').fill('A new XR home')
  await row.locator('#xrcf-heroBadgeText').fill('Lab')
  await row.locator('#xrcf-heroBackground').selectOption('static')
  await row.locator('#xrcf-heroBackgroundUrl').fill(`${imagePath}?custom=1`)
  await row.locator('#xrcf-heroBackgroundOpacity').fill('9')
  await row.getByRole('button', { name: 'Save', exact: true }).click()
  await row.getByText('Saved; applies live', { exact: false }).waitFor()
  await page.screenshot({ path: join(capture, 'settings.png') })
  await page.getByRole('button', { name: 'New session', exact: true }).filter({ hasText: 'New Session' }).click()
  await expect.poll(() => headline.textContent()).toBe('A new XR home')
  expect(await badge.textContent()).toBe('Lab')
  expect(await robot.getAttribute('src')).toContain('?custom=1')
  expect(await robot.evaluate(el => getComputedStyle(el).opacity)).toBe('0.09')
  await page.mouse.click(blank.x, blank.y)
  expect(await liveAnimations()).toBe(0)

  await settings.update('xr-brand', { heroShowBadge: false, heroBackground: 'off', heroHeadline: '', slogan: 'Inherited XR slogan' })
  await expect.poll(() => headline.textContent()).toBe('Inherited XR slogan')
  expect(await badge.count()).toBe(0)
  expect(await robot.count()).toBe(0)
  expect(await official.count()).toBe(0)
  await page.reload()
  await expect.poll(() => headline.textContent()).toBe('Inherited XR slogan')
  expect(await robot.count()).toBe(0)
  expect(await official.count()).toBe(0)
  const result = await scaffold.ctx.pluginManager.setBundleEnabled('@x2robot/xr-app', false)
  expect(result.application).toBe('applied')
  await official.waitFor()
  expect(await headline.count()).toBe(0)
})
