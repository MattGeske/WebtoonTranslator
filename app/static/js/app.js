import { apiFetch, proxyImgUrl, showToast } from "./api.js";
import { renderReaderView } from "./reader.js";
import { openNaverLoginModal } from "./vnc_modal.js";

const mainEl = document.getElementById("app-main");
const headerEl = document.getElementById("app-header");
const authPillBtn = document.getElementById("auth-pill-btn");
const authPillLabel = document.getElementById("auth-pill-label");
const themeToggleBtn = document.getElementById("theme-toggle-btn");
const themeIcon = document.getElementById("theme-icon");
const versionBadgeEl = document.getElementById("app-version-badge");

let activeCleanup = null;

function escapeHtml(str) {
  return String(str ?? "")
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;")
    .replace(/'/g, "&#39;");
}

function hasKorean(str) {
  return /[\uAC00-\uD7A3\u1100-\u11FF\u3130-\u318F]/.test(String(str || ""));
}

function isUiTranslateEnabled() {
  return localStorage.getItem("wt_translate_ui") !== "false";
}

function setUiTranslateEnabled(enabled) {
  localStorage.setItem("wt_translate_ui", enabled ? "true" : "false");
}

async function loadAppVersion() {
  if (!versionBadgeEl) return;
  try {
    const health = await apiFetch("/api/health");
    if (health && health.version) {
      versionBadgeEl.textContent = `v${health.version}`;
      versionBadgeEl.title = `WebtoonLAN v${health.version}`;
    }
  } catch {
    // Keep static fallback version badge
  }
}

async function translateTextsProgressive(
  texts,
  { onBatch, isCancelled, onStatus } = {}
) {
  const unique = [];
  const seen = new Set();
  for (const raw of texts || []) {
    const s = String(raw || "").trim();
    if (s && hasKorean(s) && !seen.has(s)) {
      seen.add(s);
      unique.push(s);
    }
  }
  if (!unique.length) {
    if (onStatus) onStatus({ done: 0, total: 0, idle: true });
    return { needsApiKey: false, translatedCount: 0 };
  }

  const chunks = [];
  chunks.push(unique.slice(0, 32));
  for (let i = 32; i < unique.length; i += 60) {
    chunks.push(unique.slice(i, i + 60));
  }

  let processed = 0;
  let totalTranslated = 0;
  for (const chunk of chunks) {
    if (isCancelled && isCancelled()) {
      return { cancelled: true, translatedCount: totalTranslated };
    }
    if (onStatus) {
      onStatus({ done: processed, total: unique.length, needsApiKey: false, error: null });
    }
    let res;
    try {
      res = await apiFetch("/api/translate/batch", {
        method: "POST",
        body: { texts: chunk },
      });
    } catch (err) {
      if (onStatus) onStatus({ done: processed, total: unique.length, error: err.message });
      return { error: err.message, translatedCount: totalTranslated };
    }

    if (isCancelled && isCancelled()) {
      return { cancelled: true, translatedCount: totalTranslated };
    }

    if (res && res.translations && onBatch) {
      onBatch(res.translations);
    }
    if (res && res.needs_api_key) {
      if (onStatus) {
        onStatus({ done: processed, total: unique.length, needsApiKey: true, error: null });
      }
      return { needsApiKey: true, translatedCount: totalTranslated };
    }
    if (res && res.error) {
      if (onStatus) {
        onStatus({ done: processed, total: unique.length, error: res.error });
      }
      return { error: res.error, translatedCount: totalTranslated };
    }

    processed += chunk.length;
    totalTranslated += Number((res && res.translated_count) || 0);
  }

  if (onStatus) {
    onStatus({ done: unique.length, total: unique.length, idle: true });
  }
  return { needsApiKey: false, translatedCount: totalTranslated };
}

function initTheme() {
  const saved = localStorage.getItem("wt_theme") || "dark";
  document.documentElement.setAttribute("data-theme", saved);
  themeIcon.textContent = saved === "light" ? "☾" : "☀";
}

themeToggleBtn.addEventListener("click", () => {
  const cur = document.documentElement.getAttribute("data-theme") || "dark";
  const next = cur === "dark" ? "light" : "dark";
  document.documentElement.setAttribute("data-theme", next);
  localStorage.setItem("wt_theme", next);
  themeIcon.textContent = next === "light" ? "☾" : "☀";
});

export async function refreshAuthPill() {
  try {
    const st = await apiFetch("/api/auth/status");
    if (st.connected) {
      authPillBtn.classList.add("connected");
      authPillLabel.textContent = "Naver: Connected";
    } else {
      authPillBtn.classList.remove("connected");
      authPillLabel.textContent = "Naver: Not Connected";
    }
    return st;
  } catch {
    authPillLabel.textContent = "Naver: Offline";
    return { connected: false };
  }
}

authPillBtn.addEventListener("click", () => {
  openNaverLoginModal({
    onConnected: () => {
      refreshAuthPill();
      if (window.location.pathname === "/settings") {
        route();
      }
    },
  });
});

function scrollToTop() {
  try {
    window.scrollTo({ top: 0, left: 0, behavior: "instant" });
  } catch {
    window.scrollTo(0, 0);
  }
  document.documentElement.scrollTop = 0;
  document.body.scrollTop = 0;
}

export function navigate(path) {
  if (window.location.pathname !== path) {
    window.history.pushState({}, "", path);
  }
  scrollToTop();
  route();
}

window.addEventListener("popstate", () => route());

document.addEventListener("click", (e) => {
  const anchor = e.target.closest("a[data-link]");
  if (!anchor) return;
  const href = anchor.getAttribute("href");
  if (!href || href.startsWith("http")) return;
  e.preventDefault();
  navigate(href);
});

function setActiveNav(name) {
  document.querySelectorAll(".nav-link").forEach((el) => {
    el.classList.toggle("active", el.dataset.nav === name);
  });
}

// ---- Library View ----

async function renderLibrary() {
  setActiveNav("library");
  mainEl.innerHTML = `
    <div class="page-header">
      <div>
        <h1 class="page-title">Your Webtoon Library</h1>
        <p class="page-subtitle">Paste a Naver Webtoon link or title ID to start reading in English.</p>
      </div>
    </div>

    <form id="add-series-form" class="add-form">
      <input
        id="add-series-input"
        class="input"
        type="text"
        placeholder="https://comic.naver.com/webtoon/list?titleId=183559  or  183559"
        required
      >
      <button class="btn btn-primary" type="submit">Add Webtoon</button>
    </form>

    <div id="library-grid" class="series-grid"></div>
  `;

  const grid = document.getElementById("library-grid");
  const form = document.getElementById("add-series-form");
  const input = document.getElementById("add-series-input");

  async function loadSeries() {
    const data = await apiFetch("/api/library");
    const list = data.series || [];
    if (!list.length) {
      grid.innerHTML = `
        <div class="card empty-state" style="grid-column:1 / -1;">
          <h2>No webtoons added yet</h2>
          <p>Paste a Naver Webtoon URL above, or open <a href="/browse" data-link style="color:var(--accent);font-weight:600;">Browse Naver</a> to explore series.</p>
        </div>
      `;
      return;
    }

    grid.innerHTML = "";
    for (const s of list) {
      const card = document.createElement("article");
      card.className = "card series-card";
      const readNo = s.last_read_no;
      const readLabel = readNo ? `Continue Ep. ${readNo}` : "Episodes";
      const readHref = readNo ? `/read/${s.title_id}/${readNo}` : `/series/${s.title_id}`;

      card.innerHTML = `
        <a href="/series/${s.title_id}" class="series-thumb-wrap" data-link>
          <img class="series-thumb" src="${proxyImgUrl(s.thumbnail_url)}" alt="${s.title_en || s.title_ko}" loading="lazy">
          ${readNo ? `<span class="series-badge">Ep. ${readNo}</span>` : ""}
        </a>
        <div class="series-body">
          <a href="/series/${s.title_id}" data-link>
            <h3 class="series-title">${s.title_en || s.title_ko}</h3>
          </a>
          <div class="series-ko">${s.title_ko}</div>
          <div class="series-author">${s.author || ""}</div>
          <div class="series-actions">
            <a href="${readHref}" class="btn btn-primary btn-sm" data-link>${readLabel}</a>
            <button class="btn btn-danger btn-sm remove-btn" type="button" title="Remove from library">✕</button>
          </div>
        </div>
      `;

      card.querySelector(".remove-btn").onclick = async () => {
        try {
          await apiFetch(`/api/library/${s.title_id}`, { method: "DELETE" });
          showToast(`Removed ${s.title_en || s.title_ko}`, "info");
          loadSeries();
        } catch (err) {
          showToast(err.message, "error");
        }
      };

      grid.appendChild(card);
    }
  }

  form.addEventListener("submit", async (e) => {
    e.preventDefault();
    const raw = input.value.trim();
    if (!raw) return;
    const btn = form.querySelector("button[type='submit']");
    btn.disabled = true;
    btn.textContent = "Adding...";
    try {
      const res = await apiFetch("/api/library", {
        method: "POST",
        body: { input: raw },
      });
      input.value = "";
      showToast(`Added ${res.series.title_en || res.series.title_ko}`, "success");
      if (res.episode_no) {
        navigate(`/read/${res.series.title_id}/${res.episode_no}`);
      } else {
        await loadSeries();
      }
    } catch (err) {
      showToast(err.message, "error");
    } finally {
      btn.disabled = false;
      btn.textContent = "Add Webtoon";
    }
  });

  await loadSeries();
}

// ---- Browse Naver View ----

function renderBrowse() {
  setActiveNav("browse");
  const dayNames = ["SUNDAY", "MONDAY", "TUESDAY", "WEDNESDAY", "THURSDAY", "FRIDAY", "SATURDAY"];
  let selectedDay = dayNames[new Date().getDay()];
  let disposed = false;
  let browseSeq = 0;
  let currentItems = [];
  let cardRefs = [];
  const translatedMap = new Map();

  mainEl.innerHTML = `
    <div class="page-header">
      <div>
        <h1 class="page-title">Browse Naver Webtoon</h1>
        <p class="page-subtitle">Search Korean or English titles, or browse weekly updates from Naver.</p>
      </div>
      <div class="browse-controls">
        <button id="browse-translate-toggle" class="btn btn-secondary btn-sm translate-toggle" type="button"></button>
        <span id="browse-translate-status" class="translate-status"></span>
      </div>
    </div>

    <form id="browse-search-form" class="add-form">
      <input id="browse-search-input" class="input" type="text" placeholder="Search webtoon title or author in English or Korean (e.g. Tower of God, 신의 탑)...">
      <button class="btn btn-primary" type="submit">Search</button>
      <button id="browse-reset-btn" class="btn btn-secondary hidden" type="button">Weekly List</button>
    </form>

    <div id="browse-search-hint" class="search-hint-bar hidden"></div>
    <div id="weekday-tabs" class="weekday-tabs"></div>
    <div id="browse-grid" class="series-grid"></div>
  `;

  const tabsEl = document.getElementById("weekday-tabs");
  const gridEl = document.getElementById("browse-grid");
  const formEl = document.getElementById("browse-search-form");
  const inputEl = document.getElementById("browse-search-input");
  const resetBtn = document.getElementById("browse-reset-btn");
  const searchHintEl = document.getElementById("browse-search-hint");
  const translateBtn = document.getElementById("browse-translate-toggle");
  const statusEl = document.getElementById("browse-translate-status");

  const orderedDays = ["MONDAY", "TUESDAY", "WEDNESDAY", "THURSDAY", "FRIDAY", "SATURDAY", "SUNDAY"];

  function syncToggleBtn() {
    const enabled = isUiTranslateEnabled();
    translateBtn.textContent = enabled ? "Translate: ON" : "Translate: OFF";
    translateBtn.classList.toggle("active", enabled);
    translateBtn.setAttribute("aria-pressed", enabled ? "true" : "false");
  }

  function applyCardTranslations() {
    const enabled = isUiTranslateEnabled();
    for (const ref of cardRefs) {
      const koTitle = ref.item.title_name || "";
      const enTitle = translatedMap.get(koTitle) || ref.item.title_en || "";
      if (enabled && enTitle && enTitle !== koTitle) {
        ref.titleEl.textContent = enTitle;
        ref.koEl.textContent = koTitle;
        ref.koEl.classList.remove("hidden");
      } else {
        ref.titleEl.textContent = koTitle;
        ref.koEl.textContent = "";
        ref.koEl.classList.add("hidden");
      }

      const koAuthor = ref.item.author || "";
      const enAuthor = translatedMap.get(koAuthor) || ref.item.author_en || "";
      ref.authorEl.textContent = enabled && enAuthor ? enAuthor : koAuthor;

      if (ref.synopsisEl) {
        const koSyn = ref.item.synopsis || "";
        const enSyn = translatedMap.get(koSyn) || ref.item.synopsis_en || "";
        ref.synopsisEl.textContent = enabled && enSyn ? enSyn : koSyn;
      }
    }
  }

  async function translateCurrentItems(seq) {
    if (disposed || seq !== browseSeq) return;
    if (!isUiTranslateEnabled() || !currentItems.length) {
      statusEl.textContent = "";
      return;
    }

    const texts = [];
    for (const item of currentItems) {
      if (item.title_name && hasKorean(item.title_name) && !translatedMap.has(item.title_name)) {
        texts.push(item.title_name);
      }
    }
    for (const item of currentItems) {
      if (item.author && hasKorean(item.author) && !translatedMap.has(item.author)) {
        texts.push(item.author);
      }
      if (item.synopsis && hasKorean(item.synopsis) && !translatedMap.has(item.synopsis)) {
        texts.push(item.synopsis);
      }
    }

    if (!texts.length) {
      statusEl.textContent = "";
      return;
    }

    await translateTextsProgressive(texts, {
      isCancelled: () => disposed || seq !== browseSeq || !isUiTranslateEnabled(),
      onBatch: (translations) => {
        for (const [k, v] of Object.entries(translations || {})) {
          if (v && String(v).trim()) {
            translatedMap.set(k, String(v).trim());
          }
        }
        applyCardTranslations();
      },
      onStatus: (st) => {
        if (disposed || seq !== browseSeq) return;
        if (st.needsApiKey) {
          statusEl.textContent = "Add a Gemini or Google Translate API key in Settings to translate titles";
        } else if (st.error) {
          statusEl.textContent = `Translation error: ${st.error}`;
        } else if (st.idle || st.total === 0) {
          statusEl.textContent = "";
        } else {
          statusEl.textContent = `Translating titles (${st.done}/${st.total})...`;
        }
      },
    });
  }

  function renderCards(items) {
    currentItems = items || [];
    cardRefs = [];

    for (const item of currentItems) {
      if (item.title_name && item.title_en) translatedMap.set(item.title_name, item.title_en);
      if (item.author && item.author_en) translatedMap.set(item.author, item.author_en);
      if (item.synopsis && item.synopsis_en) translatedMap.set(item.synopsis, item.synopsis_en);
    }

    if (!currentItems.length) {
      gridEl.innerHTML = `<div class="card empty-state" style="grid-column:1 / -1;"><p>No titles found.</p></div>`;
      statusEl.textContent = "";
      return;
    }

    gridEl.innerHTML = "";
    for (const item of currentItems) {
      const card = document.createElement("article");
      card.className = "card series-card";
      const hasSynopsis = Boolean(item.synopsis);
      const safeTitleAttr = escapeHtml(item.title_en || item.title_name);
      card.innerHTML = `
        <a href="/series/${item.title_id}" class="series-thumb-wrap" data-link>
          <img class="series-thumb" src="${proxyImgUrl(item.thumbnail_url)}" alt="${safeTitleAttr}" loading="lazy">
          ${item.adult ? `<span class="series-badge">18+</span>` : item.up ? `<span class="series-badge">UP</span>` : ""}
        </a>
        <div class="series-body">
          <a href="/series/${item.title_id}" data-link>
            <h3 class="series-title"></h3>
          </a>
          <div class="series-ko hidden"></div>
          <div class="series-author"></div>
          ${hasSynopsis ? `<div class="series-synopsis-preview"></div>` : ""}
          <div class="series-actions">
            <button class="btn btn-primary btn-sm add-btn" type="button">+ Library</button>
            <a href="/series/${item.title_id}" class="btn btn-secondary btn-sm" data-link>Open</a>
          </div>
        </div>
      `;

      const titleEl = card.querySelector(".series-title");
      const koEl = card.querySelector(".series-ko");
      const authorEl = card.querySelector(".series-author");
      const synopsisEl = hasSynopsis ? card.querySelector(".series-synopsis-preview") : null;
      cardRefs.push({ item, titleEl, koEl, authorEl, synopsisEl });

      card.querySelector(".add-btn").onclick = async (ev) => {
        const b = ev.currentTarget;
        b.disabled = true;
        try {
          await apiFetch("/api/library", {
            method: "POST",
            body: { input: String(item.title_id) },
          });
          b.textContent = "Added ✓";
          const displayTitle =
            (isUiTranslateEnabled() && (translatedMap.get(item.title_name) || item.title_en)) ||
            item.title_name;
          showToast(`Added ${displayTitle} to library`, "success");
        } catch (err) {
          b.disabled = false;
          showToast(err.message, "error");
        }
      };
      gridEl.appendChild(card);
    }

    applyCardTranslations();
  }

  async function loadWeekday(day) {
    selectedDay = day;
    const seq = ++browseSeq;
    renderTabs();
    searchHintEl.classList.add("hidden");
    statusEl.textContent = "";
    gridEl.innerHTML = `<div class="empty-state" style="grid-column:1 / -1;">Loading ${escapeHtml(day)}...</div>`;
    try {
      const res = await apiFetch(`/api/naver/weekday?day=${day}`);
      if (disposed || seq !== browseSeq) return;
      renderCards((res.days && res.days[day]) || []);
      translateCurrentItems(seq);
    } catch (err) {
      if (disposed || seq !== browseSeq) return;
      gridEl.innerHTML = `<div class="empty-state" style="grid-column:1 / -1;">Failed to load: ${escapeHtml(err.message)}</div>`;
    }
  }

  function renderTabs() {
    tabsEl.innerHTML = "";
    for (const d of orderedDays) {
      const btn = document.createElement("button");
      btn.type = "button";
      btn.className = `tab-btn ${d === selectedDay ? "active" : ""}`;
      btn.textContent = d.slice(0, 3);
      btn.onclick = () => {
        resetBtn.classList.add("hidden");
        tabsEl.classList.remove("hidden");
        loadWeekday(d);
      };
      tabsEl.appendChild(btn);
    }
  }

  translateBtn.onclick = () => {
    const next = !isUiTranslateEnabled();
    setUiTranslateEnabled(next);
    syncToggleBtn();
    applyCardTranslations();
    if (next) {
      translateCurrentItems(++browseSeq);
    } else {
      browseSeq += 1;
      statusEl.textContent = "";
    }
  };

  formEl.addEventListener("submit", async (e) => {
    e.preventDefault();
    const q = inputEl.value.trim();
    if (!q) return;
    const seq = ++browseSeq;
    tabsEl.classList.add("hidden");
    resetBtn.classList.remove("hidden");
    searchHintEl.classList.add("hidden");
    statusEl.textContent = "";
    gridEl.innerHTML = `<div class="empty-state" style="grid-column:1 / -1;">Searching Naver...</div>`;
    try {
      const res = await apiFetch(`/api/naver/search?q=${encodeURIComponent(q)}`);
      if (disposed || seq !== browseSeq) return;
      const items = res.results || [];
      if (res.translated_query_ko) {
        searchHintEl.innerHTML = `Searched Naver for "<strong>${escapeHtml(q)}</strong>" and Korean "<strong>${escapeHtml(res.translated_query_ko)}</strong>" (${items.length} results)`;
        searchHintEl.classList.remove("hidden");
      } else {
        searchHintEl.classList.add("hidden");
      }
      renderCards(items);
      translateCurrentItems(seq);
    } catch (err) {
      if (disposed || seq !== browseSeq) return;
      showToast(err.message, "error");
      gridEl.innerHTML = `<div class="empty-state" style="grid-column:1 / -1;">Search failed: ${escapeHtml(err.message)}</div>`;
    }
  });

  resetBtn.onclick = () => {
    inputEl.value = "";
    resetBtn.classList.add("hidden");
    searchHintEl.classList.add("hidden");
    tabsEl.classList.remove("hidden");
    loadWeekday(selectedDay);
  };

  syncToggleBtn();
  loadWeekday(selectedDay);

  return () => {
    disposed = true;
    browseSeq += 1;
  };
}

// ---- Series View ----

function renderSeries(titleId) {
  setActiveNav("library");
  let page = 1;
  let sort = "DESC";
  let disposed = false;
  let epSeq = 0;

  mainEl.innerHTML = `<div class="empty-state">Loading series...</div>`;

  (async () => {
    let seriesData;
    try {
      const res = await apiFetch(`/api/naver/series/${titleId}`);
      if (disposed) return;
      seriesData = res.series;
    } catch (err) {
      if (disposed) return;
      mainEl.innerHTML = `<div class="card empty-state"><h2>Unable to load series</h2><p>${escapeHtml(err.message)}</p></div>`;
      return;
    }

    const seriesTransMap = new Map();
    if (seriesData.title_ko && seriesData.title_en && seriesData.title_en !== seriesData.title_ko) {
      seriesTransMap.set(seriesData.title_ko, seriesData.title_en);
    }
    if (seriesData.author && seriesData.author_en && seriesData.author_en !== seriesData.author) {
      seriesTransMap.set(seriesData.author, seriesData.author_en);
    }
    if (
      seriesData.synopsis_ko &&
      seriesData.synopsis_en &&
      seriesData.synopsis_en !== seriesData.synopsis_ko
    ) {
      seriesTransMap.set(seriesData.synopsis_ko, seriesData.synopsis_en);
    }

    const continueHref = seriesData.last_read_no
      ? `/read/${titleId}/${seriesData.last_read_no}`
      : null;

    mainEl.innerHTML = `
      <div class="card series-hero">
        <img class="series-hero-img" src="${proxyImgUrl(seriesData.thumbnail_url)}" alt="${escapeHtml(seriesData.title_en || seriesData.title_ko)}">
        <div class="series-hero-meta">
          <h1 id="series-hero-title"></h1>
          <div id="series-hero-sub" class="series-hero-ko"></div>
          <p id="series-hero-synopsis" class="series-synopsis"></p>
          <div class="hero-controls">
            ${continueHref ? `<a href="${continueHref}" class="btn btn-primary" data-link>Continue Ep. ${seriesData.last_read_no}</a>` : `<button id="start-ep1-btn" class="btn btn-primary" type="button">Read First Episode</button>`}
            <button id="prefetch-btn" class="btn btn-secondary" type="button">Pre-translate Next 3</button>
            ${seriesData.in_library ? "" : `<button id="save-lib-btn" class="btn btn-secondary" type="button">+ Add to Library</button>`}
          </div>
        </div>
      </div>

      <div class="series-panels">
        <section class="card panel-section">
          <div class="panel-header">
            <h2>Episodes</h2>
            <div style="display:flex;gap:0.45rem;align-items:center;flex-wrap:wrap;">
              <button id="series-translate-toggle" class="btn btn-secondary btn-sm translate-toggle" type="button"></button>
              <button id="sort-toggle-btn" class="btn btn-secondary btn-sm" type="button">Newest First</button>
            </div>
          </div>
          <div id="episode-list" class="episode-list"></div>
          <div id="ep-pagination" class="pagination-bar"></div>
        </section>

        <aside class="card panel-section">
          <div class="panel-header">
            <h2>Series Glossary</h2>
            <button id="add-glossary-row" class="btn btn-secondary btn-sm" type="button">+ Term</button>
          </div>
          <p class="settings-desc">Map Korean character names or terms to keep Gemini translations consistent across chapters.</p>
          <div id="glossary-rows" class="glossary-rows"></div>
          <button id="save-glossary-btn" class="btn btn-primary btn-sm" type="button">Save Glossary</button>
        </aside>
      </div>
    `;

    const heroTitleEl = document.getElementById("series-hero-title");
    const heroSubEl = document.getElementById("series-hero-sub");
    const heroSynEl = document.getElementById("series-hero-synopsis");
    const epListEl = document.getElementById("episode-list");
    const pagEl = document.getElementById("ep-pagination");
    const sortBtn = document.getElementById("sort-toggle-btn");
    const seriesTranslateBtn = document.getElementById("series-translate-toggle");
    const glossaryRowsEl = document.getElementById("glossary-rows");
    let epRefs = [];

    function syncSeriesToggle() {
      const enabled = isUiTranslateEnabled();
      seriesTranslateBtn.textContent = enabled ? "Translate: ON" : "Translate: OFF";
      seriesTranslateBtn.classList.toggle("active", enabled);
      seriesTranslateBtn.setAttribute("aria-pressed", enabled ? "true" : "false");
    }

    function applySeriesTranslations() {
      const enabled = isUiTranslateEnabled();
      const koTitle = seriesData.title_ko || "";
      const enTitle = seriesTransMap.get(koTitle) || "";
      const koAuthor = seriesData.author || "";
      const enAuthor = seriesTransMap.get(koAuthor) || "";
      const koSyn = seriesData.synopsis_ko || "";
      const enSyn = seriesTransMap.get(koSyn) || "";

      heroTitleEl.textContent = enabled && enTitle ? enTitle : koTitle;
      const authorText = (enabled && enAuthor ? enAuthor : koAuthor) || "Unknown";
      heroSubEl.textContent = `${koTitle} · ${authorText}`;
      heroSynEl.textContent = enabled && enSyn ? enSyn : koSyn;

      for (const ref of epRefs) {
        const koSub = ref.ep.subtitle || "";
        const enSub = seriesTransMap.get(koSub) || ref.ep.subtitle_en || "";
        ref.nameEl.textContent = enabled && enSub ? enSub : koSub;
      }
    }

    async function translateHeroIfNeeded() {
      if (disposed || !isUiTranslateEnabled()) return;
      const texts = [];
      for (const field of [seriesData.title_ko, seriesData.author, seriesData.synopsis_ko]) {
        if (field && hasKorean(field) && !seriesTransMap.has(field)) {
          texts.push(field);
        }
      }
      if (!texts.length) return;
      await translateTextsProgressive(texts, {
        isCancelled: () => disposed || !isUiTranslateEnabled(),
        onBatch: (translations) => {
          for (const [k, v] of Object.entries(translations || {})) {
            if (v && String(v).trim()) {
              seriesTransMap.set(k, String(v).trim());
            }
          }
          applySeriesTranslations();
        },
      });
    }

    function appendGlossaryRow(ko = "", en = "") {
      const row = document.createElement("div");
      row.className = "glossary-row";
      row.innerHTML = `
        <input class="input g-ko" type="text" placeholder="Korean (밤)" value="${escapeHtml(ko)}">
        <input class="input g-en" type="text" placeholder="English (Bam)" value="${escapeHtml(en)}">
        <button class="btn btn-secondary btn-sm g-del" type="button">✕</button>
      `;
      row.querySelector(".g-del").onclick = () => row.remove();
      glossaryRowsEl.appendChild(row);
    }

    const initialGlossary = seriesData.glossary || {};
    const entries = Object.entries(initialGlossary);
    if (entries.length) {
      entries.forEach(([k, v]) => appendGlossaryRow(k, v));
    } else {
      appendGlossaryRow("", "");
    }

    document.getElementById("add-glossary-row").onclick = () => appendGlossaryRow("", "");

    document.getElementById("save-glossary-btn").onclick = async () => {
      const glossary = {};
      glossaryRowsEl.querySelectorAll(".glossary-row").forEach((row) => {
        const k = row.querySelector(".g-ko").value.trim();
        const v = row.querySelector(".g-en").value.trim();
        if (k && v) glossary[k] = v;
      });
      try {
        await apiFetch(`/api/library/${titleId}/glossary`, {
          method: "PUT",
          body: { glossary },
        });
        showToast("Glossary saved! Use 'Re-translate' inside any cached chapter to apply.", "success");
      } catch (err) {
        showToast(err.message, "error");
      }
    };

    const saveLibBtn = document.getElementById("save-lib-btn");
    if (saveLibBtn) {
      saveLibBtn.onclick = async () => {
        saveLibBtn.disabled = true;
        try {
          await apiFetch("/api/library", { method: "POST", body: { input: String(titleId) } });
          saveLibBtn.textContent = "In Library ✓";
          showToast("Saved to library", "success");
        } catch (err) {
          saveLibBtn.disabled = false;
          showToast(err.message, "error");
        }
      };
    }

    document.getElementById("prefetch-btn").onclick = async () => {
      try {
        const res = await apiFetch(`/api/series/${titleId}/prefetch`, {
          method: "POST",
          body: { from_no: seriesData.last_read_no || null, count: 3 },
        });
        const nos = (res.queued || []).map((q) => q.no).join(", ");
        showToast(`Queued pre-translation for episodes: ${nos}`, "success");
      } catch (err) {
        showToast(err.message, "error");
      }
    };

    async function translateEpisodesIfNeeded(mySeq) {
      if (disposed || mySeq !== epSeq || !isUiTranslateEnabled()) return;
      const missing = [];
      for (const ref of epRefs) {
        const sub = ref.ep.subtitle || "";
        if (sub && hasKorean(sub) && !seriesTransMap.has(sub)) {
          missing.push(sub);
        }
      }
      if (!missing.length) return;
      await translateTextsProgressive(missing, {
        isCancelled: () => disposed || mySeq !== epSeq || !isUiTranslateEnabled(),
        onBatch: (translations) => {
          for (const [k, v] of Object.entries(translations || {})) {
            if (v && String(v).trim()) {
              seriesTransMap.set(k, String(v).trim());
            }
          }
          applySeriesTranslations();
        },
      });
    }

    async function loadEpisodes() {
      const mySeq = ++epSeq;
      epRefs = [];
      epListEl.innerHTML = `<div class="empty-state">Loading episodes...</div>`;
      try {
        const res = await apiFetch(`/api/naver/series/${titleId}/episodes?page=${page}&sort=${sort}`);
        if (disposed || mySeq !== epSeq) return;
        const eps = res.episodes || [];
        const pinfo = res.page_info || {};

        epListEl.innerHTML = "";
        for (const ep of eps) {
          if (ep.subtitle && ep.subtitle_en && ep.subtitle_en !== ep.subtitle) {
            seriesTransMap.set(ep.subtitle, ep.subtitle_en);
          }

          const row = document.createElement("a");
          row.href = `/read/${titleId}/${ep.no}`;
          row.setAttribute("data-link", "");
          row.className = "episode-row";

          let badge = "";
          if (ep.charge) {
            badge = `<span class="status-tag locked">Preview / Paid</span>`;
          } else if (ep.local_status === "ready") {
            badge = `<span class="status-tag ready">Translated</span>`;
          }

          row.innerHTML = `
            <img class="episode-thumb" src="${proxyImgUrl(ep.thumbnail_url)}" alt="" loading="lazy">
            <div class="episode-info">
              <div class="episode-name"></div>
              <div class="episode-sub">
                <span>#${ep.no} · ${escapeHtml(ep.subtitle)}</span>
                <span>${escapeHtml(ep.service_date)}</span>
              </div>
            </div>
            ${badge}
          `;
          const nameEl = row.querySelector(".episode-name");
          epRefs.push({ ep, nameEl });
          epListEl.appendChild(row);
        }

        applySeriesTranslations();

        pagEl.innerHTML = `
          <button id="ep-prev-page" class="btn btn-secondary btn-sm" ${pinfo.page <= 1 ? "disabled" : ""}>← Newer/Prev</button>
          <span style="font-size:0.84rem;color:var(--text-secondary);">Page ${pinfo.page || page} of ${pinfo.total_pages || 1}</span>
          <button id="ep-next-page" class="btn btn-secondary btn-sm" ${!pinfo.next_page ? "disabled" : ""}>Older/Next →</button>
        `;
        const prevBtn = document.getElementById("ep-prev-page");
        const nextBtn = document.getElementById("ep-next-page");
        if (prevBtn) prevBtn.onclick = () => { page = Math.max(1, page - 1); loadEpisodes(); };
        if (nextBtn) nextBtn.onclick = () => { page = page + 1; loadEpisodes(); };

        translateEpisodesIfNeeded(mySeq);
      } catch (err) {
        if (disposed || mySeq !== epSeq) return;
        epListEl.innerHTML = `<div class="empty-state">${escapeHtml(err.message)}</div>`;
      }
    }

    seriesTranslateBtn.onclick = () => {
      const next = !isUiTranslateEnabled();
      setUiTranslateEnabled(next);
      syncSeriesToggle();
      applySeriesTranslations();
      if (next) {
        translateHeroIfNeeded();
        translateEpisodesIfNeeded(++epSeq);
      } else {
        epSeq += 1;
      }
    };

    sortBtn.onclick = () => {
      sort = sort === "DESC" ? "ASC" : "DESC";
      sortBtn.textContent = sort === "DESC" ? "Newest First" : "Oldest First";
      page = 1;
      loadEpisodes();
    };

    const startEp1Btn = document.getElementById("start-ep1-btn");
    if (startEp1Btn) {
      startEp1Btn.onclick = () => navigate(`/read/${titleId}/1`);
    }

    syncSeriesToggle();
    applySeriesTranslations();
    translateHeroIfNeeded();
    await loadEpisodes();
  })();

  return () => {
    disposed = true;
    epSeq += 1;
  };
}

// ---- Settings View ----

async function renderSettings() {
  setActiveNav("settings");
  mainEl.innerHTML = `<div class="empty-state">Loading settings...</div>`;

  const [auth, cfg] = await Promise.all([
    apiFetch("/api/auth/status"),
    apiFetch("/api/settings"),
  ]);

  const usageRows = Object.entries(cfg.usage || {})
    .map(
      ([prov, u]) => `
        <tr>
          <td>${escapeHtml(prov)}</td>
          <td>${u.units || 0}</td>
          <td>${(u.chars || 0).toLocaleString()}</td>
          <td>${(u.input_tokens || 0).toLocaleString()} / ${(u.output_tokens || 0).toLocaleString()}</td>
        </tr>
      `
    )
    .join("");

  mainEl.innerHTML = `
    <div class="page-header">
      <div>
        <h1 class="page-title">Settings & Usage</h1>
        <p class="page-subtitle">Version v${escapeHtml(cfg.version || "")} · Configure Naver login, OCR engine, translation keys, and local cache limits.</p>
      </div>
    </div>

    <div class="settings-grid">
      <section class="card settings-card">
        <h2>Naver Webtoon Account</h2>
        <p class="settings-desc">
          Needed only for age-restricted or account-gated episodes. Free chapters work without logging in.
        </p>

        <div style="display:flex;align-items:center;justify-content:space-between;gap:0.75rem;margin-bottom:1rem;flex-wrap:wrap;">
          <span>Status: <strong style="color:${auth.connected ? "var(--accent)" : "var(--text-secondary)"}">${auth.connected ? `Connected (${auth.cookie_count} cookies)` : "Not connected"}</strong></span>
          <div style="display:flex;gap:0.5rem;">
            <button id="settings-vnc-login" class="btn btn-primary btn-sm" type="button">Connect via Browser</button>
            ${auth.connected ? `<button id="settings-logout-btn" class="btn btn-danger btn-sm" type="button">Disconnect</button>` : ""}
          </div>
        </div>

        <details>
          <summary style="cursor:pointer;font-size:0.86rem;color:var(--text-secondary);margin-bottom:0.75rem;">
            Manual Cookie Paste Fallback (NID_AUT / NID_SES)
          </summary>
          <form id="manual-cookie-form">
            <div class="field">
              <label for="nid-aut">NID_AUT</label>
              <input id="nid-aut" class="input" type="password" placeholder="Paste NID_AUT cookie value">
            </div>
            <div class="field">
              <label for="nid-ses">NID_SES</label>
              <input id="nid-ses" class="input" type="password" placeholder="Paste NID_SES cookie value">
            </div>
            <button class="btn btn-secondary btn-sm" type="submit">Save Manual Cookies</button>
          </form>
        </details>
      </section>

      <section class="card settings-card">
        <h2>OCR & Translation Pipeline</h2>
        <p class="settings-desc">
          Defaults are tuned for low-cost heavy reading: local RapidOCR ($0) + Gemini Flash-Lite.
        </p>

        <form id="pipeline-settings-form">
          <div class="field">
            <label for="ocr-provider">OCR Provider</label>
            <select id="ocr-provider" class="select">
              <option value="rapidocr" ${cfg.ocr_provider === "rapidocr" ? "selected" : ""}>RapidOCR (Local ONNX · $0 unlimited)</option>
              <option value="hybrid" ${cfg.ocr_provider === "hybrid" ? "selected" : ""}>Hybrid (Cloud Vision up to monthly cap, then RapidOCR)</option>
              <option value="google_vision" ${cfg.ocr_provider === "google_vision" ? "selected" : ""}>Google Cloud Vision (Best accuracy · 1k imgs/mo free)</option>
            </select>
            <span class="field-hint">Tip: Hybrid/Google Cloud Vision offloads OCR to the cloud (~5–10s/episode) with 1,000 free stitched images/month (~50 episodes).</span>
          </div>

          <div class="field">
            <label for="translator-provider">Translation Provider</label>
            <select id="translator-provider" class="select">
              <option value="gemini" ${cfg.translator_provider === "gemini" ? "selected" : ""}>Gemini Batch Dialogue (Recommended)</option>
              <option value="google_translate" ${cfg.translator_provider === "google_translate" ? "selected" : ""}>Google Cloud Translate v2 (500k chars/mo free)</option>
            </select>
          </div>

          <div class="field">
            <label for="gemini-model">Gemini Model</label>
            <input id="gemini-model" class="input" type="text" value="${cfg.gemini_model || "gemini-3.5-flash-lite"}">
            <span class="field-hint">Default: gemini-3.5-flash-lite (fastest, lowest cost). Gemini 4 models (e.g. gemini-4-hydrogen) automatically use low thinking.</span>
          </div>

          <div class="field">
            <label for="gemini-key">Gemini API Key ${cfg.has_gemini_key ? "✓ (saved)" : ""}</label>
            <input id="gemini-key" class="input" type="password" placeholder="${cfg.has_gemini_key ? "Leave blank to keep existing key" : "AIza..."}">
          </div>

          <div class="field">
            <label for="vision-key">Google Cloud Vision API Key ${cfg.has_vision_key || cfg.has_service_account ? "✓ (configured)" : ""}</label>
            <input id="vision-key" class="input" type="password" placeholder="${cfg.has_vision_key ? "Leave blank to keep existing key" : "Optional for Hybrid / Vision OCR"}">
          </div>

          <div class="field">
            <label for="translate-key">Google Cloud Translate API Key ${cfg.has_translate_key || cfg.has_service_account ? "✓ (configured)" : ""}</label>
            <input id="translate-key" class="input" type="password" placeholder="${cfg.has_translate_key ? "Leave blank to keep existing key" : "Optional if using Gemini"}">
          </div>

          <div style="display:grid;grid-template-columns:repeat(3,1fr);gap:0.6rem;">
            <div class="field">
              <label for="vision-cap">Vision Cap</label>
              <input id="vision-cap" class="input" type="number" min="0" value="${cfg.vision_monthly_cap}">
            </div>
            <div class="field">
              <label for="prefetch-count">Prefetch</label>
              <input id="prefetch-count" class="input" type="number" min="0" max="5" value="${cfg.prefetch_count}">
            </div>
            <div class="field">
              <label for="max-cache">Cache (MB)</label>
              <input id="max-cache" class="input" type="number" min="100" value="${cfg.max_cache_mb}">
            </div>
          </div>

          <div style="display:flex;gap:0.6rem;flex-wrap:wrap;align-items:center;">
            <button class="btn btn-primary" type="submit">Save Settings</button>
            <button id="test-translator-btn" class="btn btn-secondary" type="button">Test Translation Key</button>
          </div>
          <div id="test-translator-status" class="field-hint" style="margin-top:0.55rem;"></div>
        </form>
      </section>

      <section class="card settings-card">
        <h2>Monthly Usage & Disk Cache</h2>
        <p class="settings-desc">
          Estimated API cost this month: <strong>$${Number(cfg.estimated_cost_usd || 0).toFixed(4)}</strong>
          · Disk cache: <strong>${cfg.cache_size_mb} MB</strong> / ${cfg.max_cache_mb} MB
        </p>

        <table class="usage-table">
          <thead>
            <tr>
              <th>Provider</th>
              <th>Calls/Units</th>
              <th>Chars</th>
              <th>Tokens (In / Out)</th>
            </tr>
          </thead>
          <tbody>
            ${usageRows || `<tr><td colspan="4" style="color:var(--text-muted);">No API calls recorded this month yet.</td></tr>`}
          </tbody>
        </table>

        <div style="margin-top:1.1rem;">
          <button id="clear-cache-btn" class="btn btn-danger btn-sm" type="button">Clear Cached Episodes</button>
        </div>
      </section>
    </div>
  `;

  document.getElementById("settings-vnc-login").onclick = () => {
    openNaverLoginModal({
      onConnected: () => {
        refreshAuthPill();
        renderSettings();
      },
    });
  };

  const logoutBtn = document.getElementById("settings-logout-btn");
  if (logoutBtn) {
    logoutBtn.onclick = async () => {
      await apiFetch("/api/auth/cookies", { method: "DELETE" });
      showToast("Naver cookies cleared.", "info");
      refreshAuthPill();
      renderSettings();
    };
  }

  document.getElementById("manual-cookie-form").addEventListener("submit", async (e) => {
    e.preventDefault();
    const nid_aut = document.getElementById("nid-aut").value.trim();
    const nid_ses = document.getElementById("nid-ses").value.trim();
    try {
      await apiFetch("/api/auth/cookies", {
        method: "POST",
        body: { nid_aut, nid_ses },
      });
      showToast("Manual cookies encrypted and saved.", "success");
      refreshAuthPill();
      renderSettings();
    } catch (err) {
      showToast(err.message, "error");
    }
  });

  function collectSettingsPayload() {
    const body = {
      ocr_provider: document.getElementById("ocr-provider").value,
      translator_provider: document.getElementById("translator-provider").value,
      gemini_model: document.getElementById("gemini-model").value.trim(),
      vision_monthly_cap: Number(document.getElementById("vision-cap").value),
      prefetch_count: Number(document.getElementById("prefetch-count").value),
      max_cache_mb: Number(document.getElementById("max-cache").value),
    };
    const gKey = document.getElementById("gemini-key").value.trim();
    const vKey = document.getElementById("vision-key").value.trim();
    const tKey = document.getElementById("translate-key").value.trim();
    if (gKey) body.gemini_api_key = gKey;
    if (vKey) body.google_vision_api_key = vKey;
    if (tKey) body.google_translate_api_key = tKey;
    return body;
  }

  document.getElementById("pipeline-settings-form").addEventListener("submit", async (e) => {
    e.preventDefault();
    try {
      await apiFetch("/api/settings", { method: "PUT", body: collectSettingsPayload() });
      showToast("Settings saved!", "success");
      renderSettings();
    } catch (err) {
      showToast(err.message, "error");
    }
  });

  document.getElementById("test-translator-btn").onclick = async () => {
    const btn = document.getElementById("test-translator-btn");
    const statusEl = document.getElementById("test-translator-status");
    btn.disabled = true;
    statusEl.style.color = "var(--text-secondary)";
    statusEl.textContent = "Saving & testing translation key...";
    try {
      await apiFetch("/api/settings", { method: "PUT", body: collectSettingsPayload() });
      const res = await apiFetch("/api/settings/test-translator", { method: "POST" });
      if (res.ok) {
        statusEl.style.color = "var(--accent)";
        statusEl.textContent = `✓ Working (${res.provider}): "안녕하세요" → "${res.sample_en}"`;
        showToast("Translation key verified!", "success");
      } else {
        statusEl.style.color = "var(--danger)";
        statusEl.textContent = `✕ Failed: ${res.error || "Unknown error"}`;
        showToast(res.error || "Translation test failed.", "error");
      }
    } catch (err) {
      statusEl.style.color = "var(--danger)";
      statusEl.textContent = `✕ Error: ${err.message}`;
      showToast(err.message, "error");
    } finally {
      btn.disabled = false;
    }
  };

  document.getElementById("clear-cache-btn").onclick = async () => {
    await apiFetch("/api/cache/clear", { method: "POST" });
    showToast("Cleared cached episode images and translations.", "info");
    renderSettings();
  };
}

// ---- Router ----

function route() {
  if (activeCleanup) {
    activeCleanup();
    activeCleanup = null;
  }

  const path = window.location.pathname;
  const readMatch = path.match(/^\/read\/(\d+)\/(\d+)/);
  const seriesMatch = path.match(/^\/series\/(\d+)/);

  if (readMatch) {
    headerEl.classList.add("reader-hidden");
    mainEl.classList.add("reader-mode");
    scrollToTop();
    activeCleanup = renderReaderView(mainEl, {
      titleId: Number(readMatch[1]),
      no: Number(readMatch[2]),
      navigate,
      refreshAuthPill,
    });
    return;
  }

  headerEl.classList.remove("reader-hidden");
  mainEl.classList.remove("reader-mode");

  if (seriesMatch) {
    activeCleanup = renderSeries(Number(seriesMatch[1]));
  } else if (path === "/browse") {
    activeCleanup = renderBrowse();
  } else if (path === "/settings") {
    renderSettings();
  } else {
    renderLibrary();
  }
}

if ("scrollRestoration" in window.history) {
  window.history.scrollRestoration = "manual";
}

initTheme();
refreshAuthPill();
loadAppVersion();
route();
