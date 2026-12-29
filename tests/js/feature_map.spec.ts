import { test, expect, type Page } from '@playwright/test';
import { execFileSync } from 'node:child_process';

/**
 * Right-click map popup behavioral spec (R4.1, for #79).
 *
 * Proves the `feature-map.js` `contextmenu` -> lat/lon popup handler
 * (src/kayak/web/static/feature-map.js:503, `L.DomEvent.on(map.getContainer(),
 * 'contextmenu', ...)`) actually fires: a right-click on the Leaflet
 * map container opens an `.latlon-popup` (:538) containing the
 * formatted coordinate string (:509-511) and a Copy button (:520).
 *
 * **Why a /description.php route, not /map.html:** the handler is
 * loaded only by *detail* pages (description_detail.php:84-88 emits the
 * `leaflet.js` + `feature-map.js` script tags when `$has_map`), NOT by
 * the static /map.html (which loads map.js). description.php is a
 * *dynamic* page (queries the DB live), so a reach seeded AFTER the
 * one-time global-setup boot via `sqliteExec` IS served on the next
 * request.
 *
 * **Why a Put-in coordinate is load-bearing:** a coords-less reach
 * renders no map. A *start* coordinate alone lights it up --
 * description_detail.php:464-468 puts `latitude_start`/`longitude_start`
 * into `$map_points['Put-in']`; :506 (`count($map_points) >= 1`) ->
 * :509 `gm_render_map()` emits `#feature-map` (gauge_map.php:120),
 * which Leaflet upgrades to `.leaflet-container`. No geom needed.
 *
 * **Clipboard:** we assert the Copy button exists + the coordinate
 * text, NOT a clipboard *paste* -- reading the clipboard needs a
 * `clipboard-read` permission grant the harness doesn't set up, and
 * the handler's writeText (:522-535) degrades gracefully anyway.
 *
 * Shares the one global-setup PHP server with smoke/editor specs;
 * uses a Date.now() stamp so re-runs against the same DB never collide.
 */

const DB_PATH = (() => {
  const p = process.env.KAYAK_TEST_DBPATH;
  if (!p) throw new Error('KAYAK_TEST_DBPATH not set — global-setup must run first');
  return p;
})();

/** Run one or more SQL statements via the sqlite3 CLI against the test DB. */
function sqliteExec(sql: string): string {
  return execFileSync('sqlite3', ['-bail', DB_PATH], {
    input: sql,
    encoding: 'utf8',
  });
}

/**
 * Insert a reach carrying a Put-in coordinate (and no_show=0 so it's
 * publicly visible) and return the new id. Every reach column except
 * `id` is nullable or has `server_default 0`, so this minimal shape
 * inserts and renders the map.
 */
function seedReachWithPutin(name: string): number {
  const out = sqliteExec(`
    INSERT INTO reach (name, sort_name, display_name, river,
                       latitude_start, longitude_start, no_show)
      VALUES ('${name}', '${name.toLowerCase()}', '${name}', 'Test River',
              44.06, -121.31, 0);
    SELECT last_insert_rowid();
  `);
  return parseInt(out.trim(), 10);
}

test('right-click on the reach map opens a lat/lon popup with a Copy button', async ({ page }) => {
  const stamp = Date.now();
  const reachId = seedReachWithPutin(`R4.1 Map ${stamp}`);
  expect(reachId).toBeGreaterThan(0); // seed sanity

  // description.php is dynamic, so the just-seeded reach is served.
  const resp = await page.goto(`/description.php?id=${reachId}`);
  expect(resp?.status()).toBe(200);

  // Leaflet upgrades #feature-map into .leaflet-container once
  // feature-map.js runs its init — its presence confirms the map
  // (and thus the contextmenu listener) constructed.
  await page.waitForSelector('.leaflet-container');

  // Right-click the map. feature-map.js:503 listens via
  // L.DomEvent.on(container, 'contextmenu', ...) (a native listener on
  // the container), so a bubbled contextmenu fires it regardless of the
  // exact hit-tested child element.
  await page.locator('.leaflet-container').click({ button: 'right' });

  // The popup opens with the formatted coordinate string + Copy button.
  const popup = page.locator('.latlon-popup');
  await expect(popup).toBeVisible();
  // A "<lat>, <lon>" pair, each toFixed(6) (feature-map.js:509-511);
  // \d+\.\d+ matches a decimal-degree coordinate regardless of value.
  await expect(popup).toContainText(/-?\d+\.\d+/);
  await expect(popup.getByRole('button', { name: 'Copy' })).toBeVisible();
});

/**
 * Marker label placement (`placeLabels()` in feature-map.js).
 *
 * Labels default to the right of their dot. When markers are close together
 * (a gauge at the put-in, say) they must move to separate sides, at the
 * default zoom and after zooming either way.
 */
type LatLon = [number, number];

/** Seed a visible reach with a gauge and both endpoints; return its id. */
function seedReachWithGauge(name: string, gauge: LatLon, putIn: LatLon, takeOut: LatLon): number {
  const out = sqliteExec(`
    INSERT INTO gauge (name, latitude, longitude)
      VALUES ('${name}', ${gauge[0]}, ${gauge[1]});
    INSERT INTO reach (name, sort_name, display_name, river, gauge_id,
                       latitude_start, longitude_start,
                       latitude_end, longitude_end, no_show)
      VALUES ('${name}', '${name.toLowerCase()}', '${name}', 'Test River',
              last_insert_rowid(), ${putIn[0]}, ${putIn[1]},
              ${takeOut[0]}, ${takeOut[1]}, 0);
    SELECT last_insert_rowid();
  `);
  return parseInt(out.trim(), 10);
}

/** Side of its dot each label is on, plus every overlap, as rendered. */
async function labelLayout(page: Page) {
  return page.locator('.leaflet-container').evaluate((el) => {
    // biome-ignore lint/suspicious/noExplicitAny: Leaflet is untyped here
    const map = (el as any)._kayakMap;
    const origin = el.getBoundingClientRect();
    const sides: Record<string, string> = {};
    const boxes: { name: string; l: number; r: number; t: number; b: number }[] = [];
    // biome-ignore lint/suspicious/noExplicitAny: Leaflet is untyped here
    map.eachLayer((layer: any) => {
      const tip = layer.getTooltip?.();
      if (!tip) return;
      const name = tip.getContent();
      const c = map.latLngToContainerPoint(layer.getLatLng());
      const x = c.x + origin.left + el.clientLeft;
      const y = c.y + origin.top + el.clientTop;
      const box = tip.getElement().getBoundingClientRect();
      if (box.left > x) sides[name] = 'right';
      else if (box.right < x) sides[name] = 'left';
      else sides[name] = box.top > y ? 'bottom' : 'top';
      boxes.push({ name, l: box.left, r: box.right, t: box.top, b: box.bottom });
      boxes.push({ name: `${name} dot`, l: x - 6, r: x + 6, t: y - 6, b: y + 6 });
    });
    const overlaps: string[] = [];
    boxes.forEach((a, i) => {
      for (const b of boxes.slice(i + 1)) {
        if (a.name.endsWith(' dot') && b.name.endsWith(' dot')) continue;
        // 1px of slack: Leaflet rounds label positions to whole pixels.
        if (a.l + 1 < b.r && b.l + 1 < a.r && a.t + 1 < b.b && b.t + 1 < a.b) {
          overlaps.push(`${a.name} / ${b.name}`);
        }
      }
    });
    return { sides, overlaps, zoom: map.getZoom() };
  });
}

/** Click a zoom button and wait for the animated zoom to finish. */
async function zoom(page: Page, direction: 'in' | 'out') {
  await page.locator('.leaflet-container').evaluate((el) => {
    // biome-ignore lint/suspicious/noExplicitAny: Leaflet is untyped here
    (el as any)._kayakMap.once('zoomend', () => el.setAttribute('data-zoomed', '1'));
  });
  await page.locator(`.leaflet-control-zoom-${direction}`).click();
  await expect(page.locator('.leaflet-container[data-zoomed]')).toBeVisible();
  await page.locator('.leaflet-container').evaluate((el) => el.removeAttribute('data-zoomed'));
}

test('map labels stay clear of each other when the gauge is at the put-in', async ({ page }) => {
  // Sheep Creek's real coordinates: gauge and put-in about 12 m apart.
  const id = seedReachWithGauge(
    `Labels near ${Date.now()}`,
    [42.24139, -115.75861],
    [42.24145, -115.75874],
    [42.49821, -115.59701],
  );
  await page.goto(`/description.php?id=${id}`);
  await page.waitForSelector('.map-label');

  const start = await labelLayout(page);
  expect(start.overlaps).toEqual([]);
  // The gauge label is the one that gives way.
  expect(start.sides).toEqual({ Gauge: 'left', 'Put-in': 'right', 'Take-out': 'right' });

  await zoom(page, 'in');
  expect((await labelLayout(page)).overlaps).toEqual([]);
  await zoom(page, 'out');
  expect(await labelLayout(page)).toEqual(start);
});

test('map labels are re-placed as zooming brings markers together', async ({ page }) => {
  // All three points are well apart at the default zoom and crowd each other
  // further out, so this fails unless placement reruns on zoom.
  const id = seedReachWithGauge(
    `Labels far ${Date.now()}`,
    [44.03, -121.3],
    [44.06, -121.35],
    [44.0, -121.25],
  );
  await page.goto(`/description.php?id=${id}`);
  await page.waitForSelector('.map-label');

  const start = await labelLayout(page);
  expect(start.overlaps).toEqual([]);
  expect(start.sides).toEqual({ Gauge: 'right', 'Put-in': 'right', 'Take-out': 'right' });

  for (let i = 0; i < 4; i++) {
    await zoom(page, 'out');
    const now = await labelLayout(page);
    expect(now.overlaps, `at zoom ${now.zoom}`).toEqual([]);
  }
  expect((await labelLayout(page)).sides).not.toEqual(start.sides);
});
