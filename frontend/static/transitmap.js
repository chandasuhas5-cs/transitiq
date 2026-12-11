/* TRANSITIQ map module: real GTFS stops & route shapes on OpenStreetMap, schedule-based SIMULATED buses.
   Reads only from the TRANSITIQ API (same origin). All API strings are HTML-escaped before rendering. */
(function () {
  'use strict';
  const REDUCED = window.matchMedia && window.matchMedia('(prefers-reduced-motion: reduce)').matches;
  const CROWD = { Low: '#34d399', Moderate: '#eab308', High: '#f97316', Extreme: '#f05252' };
  const esc = (s) => String(s ?? '').replace(/[&<>"']/g, (c) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));
  const getJSON = async (url) => { const r = await fetch(url, { credentials: 'same-origin' }); if (!r.ok) throw new Error(url + ' ' + r.status); return r.json(); };
  const levelFromLoad = (lf) => lf == null ? null : lf > 1.05 ? 'Extreme' : lf > 0.9 ? 'High' : lf > 0.6 ? 'Moderate' : 'Low';
  let cfgPromise = null;
  let stopsPromise = null;
  const config = () => (cfgPromise ||= getJSON('/api/config/map'));
  const stops = () => (stopsPromise ||= getJSON('/api/stops').then((d) => d.stops));

  function emit(name, detail) { try { window.emitEvent && window.emitEvent(name, detail); } catch (e) { /* not on a NiceGUI page */ } }

  function cumulative(coords) {
    const acc = [0];
    for (let i = 1; i < coords.length; i++) {
      const [a, b] = [coords[i - 1], coords[i]];
      const dx = (b[1] - a[1]) * Math.cos(((a[0] + b[0]) / 2) * Math.PI / 180), dy = b[0] - a[0];
      acc.push(acc[i - 1] + Math.hypot(dx, dy));
    }
    return acc;
  }
  function pointAt(coords, cum, f) {
    const total = cum[cum.length - 1] || 1, target = Math.max(0, Math.min(1, f)) * total;
    let lo = 0, hi = cum.length - 1;
    while (lo < hi - 1) { const mid = (lo + hi) >> 1; if (cum[mid] < target) lo = mid; else hi = mid; }
    const seg = cum[hi] - cum[lo] || 1, t = (target - cum[lo]) / seg;
    return [coords[lo][0] + (coords[hi][0] - coords[lo][0]) * t, coords[lo][1] + (coords[hi][1] - coords[lo][1]) * t];
  }
  function fractionAt(timeline, nowSec) {
    if (nowSec <= timeline[0][0]) return timeline[0][1];
    for (let i = 1; i < timeline.length; i++) {
      const [t1, f1] = timeline[i];
      if (nowSec <= t1) { const [t0, f0] = timeline[i - 1]; return f0 + (f1 - f0) * ((nowSec - t0) / Math.max(1, t1 - t0)); }
    }
    return null; // trip finished
  }

  class TransitMap {
    constructor(el, opts) {
      this.el = el; this.opts = Object.assign({ mode: 'full', crowd: true }, opts || {});
      this.routeLayer = null; this.vehicleLayer = null; this.anim = null; this.stopMarkers = new Map();
      this.crowd = { stop_load: {}, stop_reports: {} };
    }

    async init() {
      const cfg = await config();
      const preview = this.opts.mode === 'preview';
      this.map = L.map(this.el, { zoomControl: !preview, scrollWheelZoom: !preview, preferCanvas: true, attributionControl: true });
      L.tileLayer(cfg.tile_url, { maxZoom: 19, attribution: cfg.attribution + ' | Transit data: HDBRTS GTFS via Reclaim Chennai' }).addTo(this.map);
      const b = cfg.bounds;
      this.map.fitBounds([[b.south, b.west], [b.north, b.east]], { padding: [16, 16] });
      if (preview) return this.initPreview();
      this.addLegend();
      if (this.opts.crowd) await this.refreshCrowd();
      await this.renderStops();
      if (this.opts.crowd) this.crowdTimer = setInterval(() => this.refreshCrowd().then(() => this.recolorStops()), 60000);
    }

    addLegend() {
      const legend = L.control({ position: 'bottomleft' });
      legend.onAdd = () => {
        const d = L.DomUtil.create('div', 'tiq-legend');
        d.innerHTML = '<b>Crowding (estimated)</b><br>' + Object.entries(CROWD).map(([k, c]) => `<i style="background:${c}"></i>${k}`).join('<br>') +
          '<br><i style="background:#22d3ee"></i>Stop, no estimate<br><span style="color:#f5b83d">&#9632;</span> Bus position: SIMULATED';
        return d;
      };
      legend.addTo(this.map);
    }

    async refreshCrowd() { try { this.crowd = await getJSON('/api/crowd'); } catch (e) { /* keep last */ } }

    stopColor(id) {
      const rep = this.crowd.stop_reports && this.crowd.stop_reports[id];
      const lvl = rep && rep.level ? rep.level : levelFromLoad(this.crowd.stop_load && this.crowd.stop_load[id]);
      return lvl ? CROWD[lvl] : '#22d3ee';
    }

    async renderStops() {
      const list = await stops();
      const cluster = L.markerClusterGroup({ chunkedLoading: true, showCoverageOnHover: false, maxClusterRadius: 45, disableClusteringAtZoom: 16 });
      for (const s of list) {
        const m = L.circleMarker([s.lat, s.lon], { radius: 6, weight: 2, color: '#0a1020', fillColor: this.stopColor(s.stop_id), fillOpacity: 0.95 });
        m.bindTooltip(esc(s.name), { direction: 'top', offset: [0, -4] });
        m.on('click', () => this.openStop(s, m));
        this.stopMarkers.set(s.stop_id, m);
        cluster.addLayer(m);
      }
      this.cluster = cluster;
      this.map.addLayer(cluster);
    }

    recolorStops() { for (const [id, m] of this.stopMarkers) m.setStyle({ fillColor: this.stopColor(id) }); }

    async openStop(s, marker) {
      emit('tiq_stop', { stop_id: s.stop_id, name: s.name });
      marker.bindPopup('<div class="tiq-skeleton" style="height:90px"></div>', { maxWidth: 320 }).openPopup();
      try {
        const d = await getJSON('/api/stops/' + encodeURIComponent(s.stop_id));
        const crowd = d.crowd ? `<span class="tiq-crowd ${esc(d.crowd.level)}">${esc(d.crowd.level)}</span> <span class="tiq-chip user">${d.crowd.reports} report(s)</span>` : '<span class="tiq-muted">No recent crowd reports</span>';
        const routes = d.routes.slice(0, 18).map((r) => `<span class="tiq-pop-route" data-route="${esc(r.route_id)}" title="${esc(r.long_name)}">${esc(r.short_name)}</span>`).join('') + (d.routes.length > 18 ? ` +${d.routes.length - 18}` : '');
        const arr = d.arrivals.length ? d.arrivals.slice(0, 4).map((a) => `<div>${esc(a.time)} &middot; <b>${esc(a.short_name)}</b> <span class="tiq-muted">${esc(a.headsign)}</span></div>`).join('') : '<span class="tiq-muted">No more scheduled departures today</span>';
        const latest = (d.latest_reports || []).slice(0, 3).map((r) => `<div class="tiq-muted">${esc(r.crowd_level)}${r.passenger_count != null ? ' (~' + esc(r.passenger_count) + ' people)' : ''} &middot; ${esc(new Date(r.reported_at).toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' }))}</div>`).join('');
        marker.setPopupContent(`<h4>${esc(d.name)}</h4><div class="tiq-muted" style="font-size:11px">Stop ID ${esc(d.stop_id)} <span class="tiq-chip real">REAL GTFS</span></div>
          <div style="margin-top:8px">${crowd}</div>${latest}
          <div style="margin-top:8px">Est. waiting: <b>${esc(d.waiting_estimate.waiting)}</b> <span class="tiq-chip est">ESTIMATED</span></div>
          <div style="margin-top:8px"><b>Next scheduled</b> <span class="tiq-chip real">GTFS</span>${arr}</div>
          <div style="margin-top:8px"><b>Routes</b><br>${routes}</div>`);
        const el = marker.getPopup().getElement();
        el && el.querySelectorAll('[data-route]').forEach((x) => x.addEventListener('click', () => { this.showRoute(x.dataset.route); emit('tiq_route', { route_id: x.dataset.route }); }));
      } catch (e) {
        marker.setPopupContent('<span class="tiq-muted">Could not load stop details.</span>');
      }
    }

    focusStop(stopId) {
      const m = this.stopMarkers.get(stopId);
      if (!m) return;
      this.cluster.zoomToShowLayer(m, () => { this.map.setView(m.getLatLng(), Math.max(this.map.getZoom(), 16)); m.fire('click'); });
    }

    clearRoute() {
      if (this.routeLayer) this.map.removeLayer(this.routeLayer);
      if (this.vehicleLayer) this.map.removeLayer(this.vehicleLayer);
      if (this.anim) { clearInterval(this.anim); this.anim = null; }
      if (this.vehRefresh) { clearInterval(this.vehRefresh); this.vehRefresh = null; }
      this.routeLayer = this.vehicleLayer = null;
    }

    async showRoute(routeId, fit = true) {
      this.clearRoute();
      const [veh, rs] = await Promise.all([getJSON(`/api/routes/${encodeURIComponent(routeId)}/vehicles`), getJSON(`/api/routes/${encodeURIComponent(routeId)}/stops`)]);
      const coords = veh.geometry;
      if (!coords.length) return;
      this.routeLayer = L.layerGroup([
        L.polyline(coords, { color: '#0a1020', weight: 8, opacity: 0.8 }),
        L.polyline(coords, { color: '#22d3ee', weight: 4, opacity: 0.95 }),
        ...rs.stops.map((s, i) => L.circleMarker([s.lat, s.lon], { radius: i === 0 || i === rs.stops.length - 1 ? 6 : 3.5, color: '#22d3ee', weight: 2, fillColor: '#0a1020', fillOpacity: 1 })
          .bindTooltip(`${esc(s.name)}`)),
      ]).addTo(this.map);
      if (fit) this.map.fitBounds(L.latLngBounds(coords), { padding: [30, 30] });
      this.startVehicles(routeId, veh);
      this.vehRefresh = setInterval(async () => { try { this.startVehicles(routeId, await getJSON(`/api/routes/${encodeURIComponent(routeId)}/vehicles`)); } catch (e) { } }, 60000);
      return veh.vehicles.length;
    }

    startVehicles(routeId, veh) {
      if (this.vehicleLayer) this.map.removeLayer(this.vehicleLayer);
      if (this.anim) clearInterval(this.anim);
      const coords = veh.geometry, cum = cumulative(coords), t0 = performance.now(), base = veh.now_sec;
      this.vehicleLayer = L.layerGroup().addTo(this.map);
      const markers = veh.vehicles.map((v) => {
        const icon = L.divIcon({ className: '', html: `<div class="tiq-bus">BUS<br><span style="font-weight:500">SIM</span></div>`, iconSize: [30, 26], iconAnchor: [15, 13] });
        const m = L.marker(coords[0], { icon, keyboard: false }).bindPopup(
          `<h4>${esc(v.vehicle_id)}</h4><div>Route ${esc(routeId)} &middot; ${esc(v.headsign)}</div><div>Capacity: 60 (assumed)</div>` +
          `<div style="margin-top:6px"><span class="tiq-chip sim">SIMULATED</span> Position derived from the GTFS timetable &mdash; not live GPS.</div>`);
        return { v, m, on: false };
      });
      const tick = () => {
        const now = base + (performance.now() - t0) / 1000;
        for (const x of markers) {
          const f = fractionAt(x.v.timeline, now);
          if (f == null) { if (x.on) { this.vehicleLayer.removeLayer(x.m); x.on = false; } continue; }
          x.m.setLatLng(pointAt(coords, cum, f));
          if (!x.on) { this.vehicleLayer.addLayer(x.m); x.on = true; }
        }
      };
      tick();
      this.anim = setInterval(tick, REDUCED ? 5000 : 250);
    }

    async initPreview() {
      // Landing-page preview: a handful of busy real routes with their simulated buses.
      try {
        const data = await getJSON('/api/routes?limit=700');
        const busy = data.routes.filter((r) => r.trip_count > 0).sort((a, b) => b.trip_count - a.trip_count).slice(0, 10);
        const colors = ['#22d3ee', '#14b8a6', '#38bdf8', '#2dd4bf', '#67e8f9'];
        this.previewLayers = [];
        for (const [i, r] of busy.entries()) {
          const veh = await getJSON(`/api/routes/${encodeURIComponent(r.route_id)}/vehicles`);
          if (!veh.geometry.length) continue;
          L.polyline(veh.geometry, { color: colors[i % colors.length], weight: 3, opacity: 0.75 }).addTo(this.map);
          const coords = veh.geometry, cum = cumulative(coords), t0 = performance.now();
          const dots = veh.vehicles.map((v) => ({ v, m: L.circleMarker(coords[0], { radius: 5, color: '#0a1020', weight: 2, fillColor: '#f5b83d', fillOpacity: 1 }) }));
          const tick = () => {
            const now = veh.now_sec + (performance.now() - t0) / 1000;
            for (const d of dots) { const f = fractionAt(d.v.timeline, now); if (f == null) { d.m.remove(); continue; } d.m.setLatLng(pointAt(coords, cum, f)); if (!this.map.hasLayer(d.m)) d.m.addTo(this.map); }
          };
          tick(); setInterval(tick, REDUCED ? 5000 : 300);
        }
      } catch (e) { console.warn('preview unavailable', e); }
    }
  }

  window.TIQ = {
    maps: {},
    async mount(elId, opts) {
      const el = document.getElementById(elId);
      if (!el || !window.L) return;
      if (this.maps[elId]) { this.maps[elId].map.invalidateSize(); return; }
      const tm = new TransitMap(el, opts);
      this.maps[elId] = tm;
      await tm.init();
      new ResizeObserver(() => tm.map && tm.map.invalidateSize()).observe(el);
    },
    showRoute(elId, routeId) { const m = this.maps[elId]; return m ? m.showRoute(routeId) : null; },
    clearRoute(elId) { const m = this.maps[elId]; if (m) m.clearRoute(); },
    focusStop(elId, stopId) { const m = this.maps[elId]; if (m) m.focusStop(stopId); },
    refreshCrowd(elId) { const m = this.maps[elId]; if (m) m.refreshCrowd().then(() => m.recolorStops()); },
    countUp(root) {
      (root || document).querySelectorAll('[data-count-to]').forEach((el) => {
        const to = parseFloat(el.dataset.countTo), dec = parseInt(el.dataset.dec || '0', 10), suf = el.dataset.suffix || '';
        if (REDUCED || !isFinite(to)) { el.textContent = to.toLocaleString(undefined, { maximumFractionDigits: dec }) + suf; return; }
        const t0 = performance.now(), dur = 900;
        const step = (t) => { const p = Math.min(1, (t - t0) / dur), e = 1 - Math.pow(1 - p, 3);
          el.textContent = (to * e).toLocaleString(undefined, { minimumFractionDigits: dec, maximumFractionDigits: dec }) + suf;
          if (p < 1) requestAnimationFrame(step); };
        requestAnimationFrame(step);
      });
    },
  };
})();
