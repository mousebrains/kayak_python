// Leaflet initialiser for gauge + reach detail pages.
//
// Reads an element with id="feature-map" (or legacy id="reach-map") carrying:
//   data-points       JSON object {Label: "lat,lon", ...} — labelled markers.
//   data-track        JSON array [[lat,lon], ...] — river polyline, or null.
//   data-track-color  CSS colour for the polyline (default #2196F3).
//   data-reach-tracks JSON array [{id, name, points: [[lat,lon],...]}, ...]
//                     — clickable per-reach polylines, each opens a popup
//                     linking to /description.php?id=<id>. Used on the
//                     gauge page; omitted on reach pages.
//   data-site-config-url
//                     — generated site-config.json URL (map default extent +
//                     map overlay layer defs). Fetched after first paint;
//                     each layer's GeoJSON URL lives inside it. Layers default OFF
//                     and lazy-fetch their GeoJSON on first toggle, so an untoggled
//                     page incurs zero overlay bandwidth. Empty/failed fetch → no
//                     overlays.
//
// The overlay layer DATA (presentation + popup links) now lives in the shared
// site-config.json (S3d), so it is no longer duplicated here. The popup HTML
// builders (shapes, escaping) are still duplicated from static/map.js — both
// consumers are small enough that extracting them isn't worth the plumbing yet;
// if a third consumer appears, extract to static/map-overlay-layers.js.
(function () {
  'use strict';
  function esc(s) {
    // HTML-escape for text AND quoted-attribute contexts. The previous
    // textContent->innerHTML trick does not escape quotes, so a value in a
    // "..." attribute could break out and inject attributes (hardening
    // review 2026-11-27).
    return String(s == null ? '' : s).replace(/[&<>"']/g, function (c) {
      return {
        '&': '&amp;',
        '<': '&lt;',
        '>': '&gt;',
        '"': '&quot;',
        "'": '&#39;',
      }[c];
    });
  }
  function fmtAge(ms) {
    if (ms < 0) return '';
    if (ms < 60000) return 'just now';
    if (ms < 3600000) return Math.round(ms / 60000) + ' min ago';
    if (ms < 86400000) return Math.round(ms / 3600000) + ' hr ago';
    return Math.round(ms / 86400000) + ' days ago';
  }
  const el =
    document.getElementById('feature-map') ||
    document.getElementById('reach-map');
  if (!el) return;
  const pts = JSON.parse(el.dataset.points);
  const track = el.dataset.track ? JSON.parse(el.dataset.track) : null;
  const trackColor = el.dataset.trackColor || '#2196F3';
  const reachTracks = el.dataset.reachTracks
    ? JSON.parse(el.dataset.reachTracks)
    : [];
  const map = L.map(el);
  const street = L.tileLayer(
    'https://{s}.tile.openstreetmap.org/{z}/{x}/{y}.png',
    {
      attribution: 'OpenStreetMap',
      maxZoom: 19,
    },
  );
  const topo = L.tileLayer('https://{s}.tile.opentopomap.org/{z}/{x}/{y}.png', {
    attribution: 'OpenTopoMap',
    maxZoom: 17,
  });
  const satellite = L.tileLayer(
    'https://server.arcgisonline.com/ArcGIS/rest/services/World_Imagery/MapServer/tile/{z}/{y}/{x}',
    {
      attribution: 'Esri',
      maxZoom: 19,
    },
  );
  topo.addTo(map);

  // Map overlays — see header comment. Layer presentation + popup links come
  // from the generated site-config.json (S3d, data-site-config-url), no longer
  // hardcoded here. Layers default OFF and lazy-fetch their GeoJSON on first
  // toggle, so an untoggled page incurs zero overlay bandwidth. bounds[] below is
  // intentionally NOT updated with map overlay markers — toggling on must not
  // pan/zoom the map.
  const MAP_OVERLAY_CANVAS_RENDERER = L.canvas();
  const MAP_OVERLAY_HIT_RADIUS = 14;
  // Popup template key → engine-owned builder (HTML stays engine-side, escaped).
  const POPUP_BUILDERS = {
    obstructions: obstructionPopup,
    dams: damPopup,
    access: accessPopup,
  };
  let MAP_OVERLAY_LAYER_DEFS = [];
  const mapOverlayLayers = {};
  const mapOverlayUrls = {};
  const mapOverlayLoaded = {};

  // Base map control built immediately (overlays added once the config resolves —
  // first paint never waits on it). Keep the control ref so addOverlay can append.
  const layersControl = L.control
    .layers(
      { Topo: topo, Street: street, Satellite: satellite },
      {},
      { collapsed: true },
    )
    .addTo(map);
  L.control.scale({ imperial: true, metric: false }).addTo(map);

  // Fetch the map config, then register each overlay layer (default OFF). An empty
  // attr / failed fetch → no overlays (graceful); the base map already rendered.
  const siteConfigUrl = el.dataset.siteConfigUrl || '';
  if (siteConfigUrl) {
    fetch(siteConfigUrl)
      .then(function (r) {
        if (!r.ok) throw new Error('site-config ' + r.status);
        return r.json();
      })
      .then(function (cfg) {
        const layers = cfg && Array.isArray(cfg.layers) ? cfg.layers : [];
        MAP_OVERLAY_LAYER_DEFS = layers
          .filter(function (l) {
            return POPUP_BUILDERS[l.popup] && l.url;
          })
          .map(function (l) {
            return {
              key: l.key,
              label: l.label,
              color: l.color,
              shape: l.shape,
              size: l.size,
              zIndex: l.zIndex,
              url: l.url,
              popupFn: POPUP_BUILDERS[l.popup],
              popupLink: l.popupLink || '',
            };
          });
        MAP_OVERLAY_LAYER_DEFS.forEach(function (d) {
          mapOverlayUrls[d.key] = d.url;
          mapOverlayLayers[d.key] = L.layerGroup();
          const swatch =
            '<span style="display:inline-block;width:10px;height:10px;border-radius:2px;background:' +
            d.color +
            ';border:1px solid rgba(0,0,0,.15);margin-right:6px;vertical-align:middle"></span>';
          layersControl.addOverlay(mapOverlayLayers[d.key], swatch + d.label);
        });
      })
      .catch(function (err) {
        console.warn('site-config fetch failed:', err);
      });
  }

  // Lazy-fetch on first toggle. Markers stream in after the layer is
  // already on the map; the brief "empty layer for a second" gap is
  // fine on a typical connection. A failed fetch resets mapOverlayLoaded so
  // a re-toggle retries instead of permanently 404'ing.
  map.on('overlayadd', function (e) {
    for (const key in mapOverlayLayers) {
      if (e.layer === mapOverlayLayers[key] && !mapOverlayLoaded[key]) {
        mapOverlayLoaded[key] = true;
        const def = MAP_OVERLAY_LAYER_DEFS.filter(function (d) {
          return d.key === key;
        })[0];
        fetch(mapOverlayUrls[key])
          .then(function (r) {
            if (!r.ok) throw new Error('map-overlay ' + key + ' ' + r.status);
            return r.json();
          })
          .then(function (data) {
            populateMapOverlayLayer(mapOverlayLayers[key], data, def);
          })
          .catch(function (err) {
            console.warn('map-overlay ' + key + ' fetch failed:', err);
            mapOverlayLoaded[key] = false;
          });
        break;
      }
    }
  });

  function populateMapOverlayLayer(lg, data, def) {
    const features = data?.features || [];
    for (let i = 0; i < features.length; i++) {
      const f = features[i];
      const coords = f.geometry?.coordinates;
      if (!coords || coords.length < 2) continue;
      const ll = L.latLng(coords[1], coords[0]);
      const props = f.properties || {};
      if (def.shape === 'circle') {
        L.circleMarker(ll, {
          renderer: MAP_OVERLAY_CANVAS_RENDERER,
          radius: def.size,
          fillColor: def.color,
          color: '#222',
          weight: 1,
          fillOpacity: 0.85,
          interactive: false,
        }).addTo(lg);
        const hit = L.circleMarker(ll, {
          renderer: MAP_OVERLAY_CANVAS_RENDERER,
          radius: MAP_OVERLAY_HIT_RADIUS,
          opacity: 0,
          fillOpacity: 0,
          interactive: true,
        }).addTo(lg);
        hit.bindPopup(def.popupFn.bind(null, props, def.popupLink));
      } else {
        const marker = L.marker(ll, {
          icon: makeShapeIcon(def.shape, def.size, def.color),
          zIndexOffset: def.zIndex || 0,
          keyboard: false,
        }).addTo(lg);
        marker.bindPopup(def.popupFn.bind(null, props, def.popupLink));
      }
    }
  }

  function makeShapeIcon(shape, size, color) {
    const box = 28;
    const c = box / 2;
    const half = size / 2;
    let pts = '';
    if (shape === 'triangle') {
      const halfW = half * 0.866;
      pts =
        c +
        ',' +
        (c - half) +
        ' ' +
        (c + halfW) +
        ',' +
        (c + half * 0.5) +
        ' ' +
        (c - halfW) +
        ',' +
        (c + half * 0.5);
    } else if (shape === 'diamond') {
      pts =
        c +
        ',' +
        (c - half) +
        ' ' +
        (c + half) +
        ',' +
        c +
        ' ' +
        c +
        ',' +
        (c + half) +
        ' ' +
        (c - half) +
        ',' +
        c;
    }
    const svg =
      '<svg width="' +
      box +
      '" height="' +
      box +
      '" viewBox="0 0 ' +
      box +
      ' ' +
      box +
      '" xmlns="http://www.w3.org/2000/svg">' +
      '<polygon points="' +
      pts +
      '" fill="' +
      color +
      '" stroke="#222" stroke-width="1" stroke-linejoin="round"/>' +
      '</svg>';
    return L.divIcon({
      className: 'map-overlay-icon map-overlay-icon--' + shape,
      html: svg,
      iconSize: [box, box],
      iconAnchor: [c, c],
      popupAnchor: [0, -half],
    });
  }

  function obstructionPopup(p, linkUrl) {
    const title = esc(p.obslocation || p.waterbody || 'Obstruction');
    const sub = [p.waterbody, p.waterbodysec]
      .filter(Boolean)
      .map(esc)
      .join(' · ');
    const desc = esc(p.obsdescript || '');
    const ageMs = p.recordtime ? Date.now() - Number(p.recordtime) : -1;
    const age =
      ageMs >= 0
        ? '<span class="rp-time">' + esc(fmtAge(ageMs)) + '</span>'
        : '';
    let html =
      '<a class="reach-popup" href="' +
      esc(linkUrl) +
      '" target="_blank" rel="noopener">' +
      '<div class="rp-name">' +
      title +
      '</div>';
    if (sub) html += '<div class="rp-sub">' + sub + '</div>';
    if (desc) html += '<div class="rp-reading">' + desc + '</div>';
    if (age) html += '<div class="rp-footer">' + age + '</div>';
    html += '</a>';
    return html;
  }

  function damPopup(p, linkUrl) {
    const title = esc(p.damname || 'Dam');
    const sub = esc(p.waterbody || '');
    const sizeBits = [];
    if (p.damheight) sizeBits.push(p.damheight + ' ft tall');
    if (p.damwidth) sizeBits.push(p.damwidth + ' ft wide');
    const portage = esc(p.portagedesc || p.navigate || '');
    let html =
      '<a class="reach-popup" href="' +
      esc(linkUrl) +
      '" target="_blank" rel="noopener">' +
      '<div class="rp-name">' +
      title +
      '</div>';
    if (sub) html += '<div class="rp-sub">' + sub + '</div>';
    if (sizeBits.length)
      html += '<div class="rp-reading">' + esc(sizeBits.join(' · ')) + '</div>';
    if (portage) html += '<div class="rp-sub">' + portage + '</div>';
    html += '</a>';
    return html;
  }

  function accessPopup(p, linkUrl) {
    const title = esc(p.name || 'Access site');
    const sub = esc(p.waterway_name || '');
    const facility = esc(
      [p.facility_type, p.launch_type].filter(Boolean).join(' · '),
    );
    let html =
      '<a class="reach-popup" href="' +
      esc(linkUrl) +
      '" target="_blank" rel="noopener">' +
      '<div class="rp-name">' +
      title +
      '</div>';
    if (sub) html += '<div class="rp-sub">' + sub + '</div>';
    if (facility) html += '<div class="rp-reading">' + facility + '</div>';
    html += '</a>';
    return html;
  }
  const bounds = [];
  const labelled = []; // markers in label-placement order; see placeLabels()
  // Gauge marker = the site brand color, read from the (already brand-resolved,
  // dark-mode-aware) CSS custom property so the map matches the theme — single
  // source, no hardcoded brand hex (S3d, deferred from S3a-3). Put-in/Take-out
  // stay semantic green/red. Fallback covers a stylesheet that hasn't loaded.
  const PRIMARY =
    getComputedStyle(document.documentElement)
      .getPropertyValue('--c-primary')
      .trim() || '#1b5591';
  const colors = {
    'Put-in': '#1a7a1a',
    Gauge: PRIMARY,
    'Take-out': '#b30000',
  };
  const gaugeId = parseInt(el.dataset.gaugeId || '0', 10);
  const gaugeH = el.dataset.gaugeH || '';
  for (const k in pts) {
    const c = pts[k].split(',');
    const ll = [parseFloat(c[0]), parseFloat(c[1])];
    const color = colors[k] || PRIMARY;
    const dot = L.circleMarker(ll, {
      radius: 6,
      fillColor: color,
      color: '#222',
      weight: 1,
      fillOpacity: 0.95,
    }).addTo(map);
    dot.bindTooltip(k, {
      permanent: true,
      direction: 'right',
      offset: [6, 0],
      className: 'map-label',
      interactive: true,
    });
    // Gauge goes last so its label is the one that gives way.
    if (k === 'Gauge') labelled.push(dot);
    else labelled.unshift(dot);
    bounds.push(ll);
    (function (lat, lon, label) {
      const onClick = function () {
        if (label === 'Gauge' && gaugeId) {
          window.location.href = '/gauge.php?h=' + gaugeH;
        } else {
          window.open(
            'https://www.google.com/maps?q=' + lat + ',' + lon,
            '_blank',
          );
        }
      };
      dot.on('click', onClick);
      const tt = dot.getTooltip();
      if (tt) tt.on('click', onClick);
    })(ll[0], ll[1], k);
  }
  if (track) {
    L.polyline(track, { color: trackColor, weight: 6, opacity: 0.6 }).addTo(
      map,
    );
    track.forEach(function (p) {
      bounds.push(p);
    });
    // Connect put-in/take-out markers to trace endpoints with dashed lines
    const dash = { color: '#666', weight: 2, opacity: 0.6, dashArray: '6,6' };
    if (pts['Put-in']) {
      const pi = pts['Put-in'].split(',');
      const piLL = [parseFloat(pi[0]), parseFloat(pi[1])];
      L.polyline([piLL, track[0]], dash).addTo(map);
    }
    if (pts['Take-out']) {
      const to = pts['Take-out'].split(',');
      const toLL = [parseFloat(to[0]), parseFloat(to[1])];
      L.polyline([track[track.length - 1], toLL], dash).addTo(map);
    }
  }
  // Per-reach clickable polylines for the gauge page. Coloured by status
  // (low/okay/high), with a dark casing for contrast and a fat invisible
  // hit polyline so finger taps register reliably on touch devices.
  // Mirrors the styling and hover behaviour of the main /map.html.
  if (reachTracks.length) {
    const COLORS = {
      low: '#ff6d00',
      okay: '#76ff03',
      high: '#ff1744',
      unknown: '#00b0ff',
    };
    const REST_LINE = { weight: 4, opacity: 1.0 };
    const HOVER_LINE = { weight: 7, opacity: 1.0 };
    const REST_CASING = {
      color: '#1a1a1a',
      weight: 5,
      opacity: 0.5,
      lineJoin: 'round',
      lineCap: 'round',
      interactive: false,
    };
    const HOVER_CASING = { weight: 9 };
    // Casings render below the colored line so bringToFront on hover doesn't
    // disrupt mouseout (same pane trick used on /map.html).
    map.createPane('reach-casings');
    map.getPane('reach-casings').style.zIndex = '400';
    map.getPane('reach-casings').style.pointerEvents = 'none';
    map.createPane('reaches');
    map.getPane('reaches').style.zIndex = '410';
    map.createPane('reach-hits');
    map.getPane('reach-hits').style.zIndex = '420';

    reachTracks.forEach(function (rt) {
      const color = COLORS[rt.status] || COLORS.unknown;
      const visible = L.polyline(rt.points, {
        color: color,
        weight: REST_LINE.weight,
        opacity: REST_LINE.opacity,
        lineJoin: 'round',
        lineCap: 'round',
        pane: 'reaches',
      }).addTo(map);
      const casing = L.polyline(
        rt.points,
        Object.assign({}, REST_CASING, { pane: 'reach-casings' }),
      ).addTo(map);
      const hit = L.polyline(rt.points, {
        weight: 18,
        opacity: 0,
        interactive: true,
        pane: 'reach-hits',
        lineCap: 'round',
        lineJoin: 'round',
      }).addTo(map);

      const html =
        '<a class="reach-popup" href="/description.php?h=' +
        rt.h +
        '">' +
        '<div class="rp-name">' +
        esc(rt.name) +
        '</div>' +
        (rt.location
          ? '<div class="rp-loc">' + esc(rt.location) + '</div>'
          : '') +
        (rt.classes
          ? '<div class="rp-cls">Class ' + esc(rt.classes) + '</div>'
          : '') +
        '</a>';
      hit.bindPopup(html);

      hit.on('mouseover', function () {
        visible.setStyle(HOVER_LINE);
        casing.setStyle(HOVER_CASING);
        visible.bringToFront();
      });
      hit.on('mouseout', function () {
        visible.setStyle(REST_LINE);
        casing.setStyle({ weight: REST_CASING.weight });
      });
      rt.points.forEach(function (p) {
        bounds.push(p);
      });
    });
  }

  if (bounds.length > 1) {
    map.fitBounds(bounds, { padding: [40, 40] });
  } else if (bounds.length === 1) {
    map.setView(bounds[0], 13);
  }

  // Expose the map instance on the element so siblings (e.g.
  // static/gradient-profile.js) can drop a hover marker. Convention
  // only — no other code in the project should poke at this.
  el._kayakMap = map;

  // Right-click anywhere on the map pops up the cursor lat/lon with
  // a Copy button. Left-click already routes through marker handlers
  // (which open Google Maps), so contextmenu is the natural channel
  // for grabbing an arbitrary on-channel waypoint during reach-coord
  // refinement.
  //
  // Listen on the container DOM via L.DomEvent.on (a thin wrapper over
  // addEventListener), not map.on('contextmenu'): Leaflet only fires
  // its synthetic contextmenu — and only then runs preventDefault — on
  // hit-tested targets that have a listener, so right-clicks landing
  // on tile <img>s, controls, or unlistening marker icons bypass the
  // Leaflet path entirely and Chrome's native menu still shows. A
  // native listener on the container fires for every contextmenu that
  // bubbles up, and preventDefault always lands on the original event.
  //
  // CSP-safe: createElement + textContent + addEventListener throughout
  // (no innerHTML for the popup content, no inline on* attrs).
  L.DomEvent.on(map.getContainer(), 'contextmenu', function (ev) {
    L.DomEvent.preventDefault(ev);
    L.DomEvent.stopPropagation(ev);
    const latlng = map.containerPointToLatLng(
      map.mouseEventToContainerPoint(ev),
    );
    const lat = latlng.lat.toFixed(6);
    const lng = latlng.lng.toFixed(6);
    const coords = lat + ', ' + lng;
    const wrap = document.createElement('div');
    const code = document.createElement('code');
    code.textContent = coords;
    code.style.fontSize = '13px';
    code.style.userSelect = 'all';
    code.style.marginRight = '8px';
    const btn = document.createElement('button');
    btn.type = 'button';
    btn.textContent = 'Copy';
    btn.style.cursor = 'pointer';
    btn.addEventListener('click', function () {
      if (navigator.clipboard?.writeText) {
        navigator.clipboard.writeText(coords).then(
          function () {
            btn.textContent = 'Copied';
          },
          function () {
            btn.textContent = 'Copy failed';
          },
        );
      } else {
        btn.textContent = 'Clipboard unavailable';
      }
    });
    wrap.appendChild(code);
    wrap.appendChild(btn);
    L.popup({ className: 'latlon-popup' })
      .setLatLng(latlng)
      .setContent(wrap)
      .openOn(map);
  });

  // Keep the marker labels off each other. All labels start on the right (the
  // bindTooltip call above); when markers sit close together, each one in turn
  // takes the first side that is clear of the other dots and of the labels
  // already placed, or the side with the least overlap if none is clear.
  //
  // The pixel spacing between markers changes with zoom but not with panning,
  // so zoomend is the only event needed. Every run starts from scratch, so a
  // given zoom level always gets the same layout.
  //
  // Leaflet has no setter for a tooltip's direction. It rereads both options
  // each time it positions the tooltip (true in 1.9.4 and 2.0.0-beta.6), so
  // changing them and calling update() is enough. It mirrors the offset only
  // for direction 'auto', hence an explicit offset per side.
  //
  // Keep this last: if it ever throws, the labels stay on the right and the
  // rest of the map still works.
  const LABEL_OFFSET = 6;
  const LABEL_GAP = LABEL_OFFSET + 6; // plus Leaflet's 6px tooltip margin
  const DOT_RADIUS = 7; // circleMarker radius + stroke
  const LABEL_SIDES = [
    { direction: 'right', x: 1, y: 0 },
    { direction: 'left', x: -1, y: 0 },
    { direction: 'bottom', x: 0, y: 1 },
    { direction: 'top', x: 0, y: -1 },
  ];
  function boxAround(x, y, halfW, halfH) {
    return {
      left: x - halfW,
      right: x + halfW,
      top: y - halfH,
      bottom: y + halfH,
    };
  }
  function overlapArea(a, b) {
    const w = Math.min(a.right, b.right) - Math.max(a.left, b.left);
    const h = Math.min(a.bottom, b.bottom) - Math.max(a.top, b.top);
    return w > 0 && h > 0 ? w * h : 0;
  }
  function placeLabels() {
    const centers = labelled.map(function (dot) {
      return map.latLngToLayerPoint(dot.getLatLng());
    });
    const dots = centers.map(function (c) {
      return boxAround(c.x, c.y, DOT_RADIUS, DOT_RADIUS);
    });
    const placed = [];
    labelled.forEach(function (dot, i) {
      const tooltip = dot.getTooltip();
      const halfW = tooltip.getElement().offsetWidth / 2;
      const halfH = tooltip.getElement().offsetHeight / 2;
      const obstacles = placed.concat(
        dots.filter(function (_, j) {
          return j !== i;
        }),
      );
      let best = null;
      LABEL_SIDES.forEach(function (side) {
        const box = boxAround(
          centers[i].x + side.x * (LABEL_GAP + halfW),
          centers[i].y + side.y * (LABEL_GAP + halfH),
          halfW,
          halfH,
        );
        const overlap = obstacles.reduce(function (sum, o) {
          return sum + overlapArea(box, o);
        }, 0);
        if (!best || overlap < best.overlap) best = { side, box, overlap };
      });
      placed.push(best.box);
      if (tooltip.options.direction !== best.side.direction) {
        tooltip.options.direction = best.side.direction;
        tooltip.options.offset = [
          best.side.x * LABEL_OFFSET,
          best.side.y * LABEL_OFFSET,
        ];
        tooltip.update();
      }
    });
  }
  if (labelled.length > 1) {
    map.on('zoomend', placeLabels);
    placeLabels();
  }
})();
